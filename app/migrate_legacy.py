"""One-shot, idempotent migration from the legacy single-owner SQLite store."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sqlite3
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional, Sequence

from sqlalchemy import func, select

from app.enums import UserState, VacancyState
from app.models import AuditEvent, Resume, SearchProfile, SearchProfileVersion, User, Vacancy
from app.security import encrypt_bytes


SUPPORTED_LEGACY_STATUSES = frozenset(
    {
        "discovered",
        "pending",
        "approved",
        "submitting",
        "submitted",
        "rejected",
        "filtered",
        "failed",
    }
)
MAX_LEGACY_VACANCIES = 100_000
MIGRATION_NAMESPACE = uuid.UUID("edc8560e-19de-4c2a-9598-6c419dcb0614")
LEGACY_PAYLOAD_PURPOSE = "legacy-vacancy-v1"


@dataclass(frozen=True)
class LegacyMigrationConfig:
    owner_telegram_id: int
    queries: tuple[str, ...]
    target_resume_name: str = "Legacy resume — reconnect HH"
    hh_area_id: str = "1"
    hh_area_name: str = "Москва"
    minimum_salary_rub: Optional[int] = None
    include_without_salary: bool = True
    work_formats: tuple[str, ...] = ()

    def __post_init__(self):
        if isinstance(self.owner_telegram_id, bool) or self.owner_telegram_id <= 0:
            raise ValueError("owner Telegram ID must be positive")
        normalized = tuple(str(value).strip() for value in self.queries)
        if not normalized or any(not value or len(value) > 200 for value in normalized):
            raise ValueError("queries must contain bounded non-empty values")
        object.__setattr__(self, "queries", tuple(dict.fromkeys(normalized)))
        if self.minimum_salary_rub is not None and self.minimum_salary_rub <= 0:
            raise ValueError("minimum salary must be positive")


@dataclass(frozen=True)
class LegacyVacancy:
    job_id: str
    title: str
    url: str
    employer: str
    salary_text: str
    location: str
    description: str
    relevance: str
    cover_letter: str
    status: str
    error: Optional[str]
    telegram_message_id: Optional[int]
    created_at: Optional[str]
    updated_at: Optional[str]


@dataclass(frozen=True)
class LegacySnapshot:
    source_sha256: str
    vacancies: tuple[LegacyVacancy, ...]

    @property
    def unique_vacancy_count(self) -> int:
        return len(self.vacancies)


@dataclass(frozen=True)
class MigrationResult:
    dry_run: bool
    user_id: uuid.UUID
    source_sha256: str
    unique_vacancies: int
    inserted_vacancies: int


def legacy_vacancy_state(status: str) -> VacancyState:
    mapping = {
        "discovered": VacancyState.FOUND,
        "pending": VacancyState.DELIVERED,
        "approved": VacancyState.APPROVED,
        # Never let a legacy half-finished request enter a live submission queue.
        "submitting": VacancyState.FAILED,
        "submitted": VacancyState.SUBMITTED,
        "rejected": VacancyState.REJECTED,
        "filtered": VacancyState.FILTERED,
        "failed": VacancyState.FAILED,
    }
    try:
        return mapping[status]
    except KeyError as exc:
        raise ValueError("unsupported legacy vacancy status: %s" % status) from exc


def legacy_trial_counters(snapshot: LegacySnapshot) -> tuple[int, int]:
    delivered = sum(
        vacancy.status in {"pending", "approved", "submitting", "submitted", "rejected"}
        for vacancy in snapshot.vacancies
    )
    submitted = sum(vacancy.status == "submitted" for vacancy in snapshot.vacancies)
    return min(3, delivered), min(3, submitted)


def merge_trial_counters(
    current_cards: int, current_submissions: int, snapshot: LegacySnapshot
) -> tuple[int, int]:
    legacy_cards, legacy_submissions = legacy_trial_counters(snapshot)
    return max(current_cards, legacy_cards), max(current_submissions, legacy_submissions)


def require_migratable_user_state(state: UserState) -> None:
    if state in {UserState.SUSPENDED, UserState.DELETED}:
        raise PermissionError("legacy migration target is not eligible")


def _read_only_connection(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError(str(path))
    connection = sqlite3.connect("file:%s?mode=ro" % path.resolve(), uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _value(row: sqlite3.Row, column: str, default=None):
    return row[column] if column in row.keys() else default


def read_legacy_snapshot(sqlite_path) -> LegacySnapshot:
    """Read legacy data without creating or mutating the source database."""

    path = Path(sqlite_path)
    with _read_only_connection(path) as connection:
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vacancies'"
        ).fetchone()
        if table is None:
            raise ValueError("legacy vacancies table is missing")
        count = int(connection.execute("SELECT count(*) FROM vacancies").fetchone()[0])
        if count > MAX_LEGACY_VACANCIES:
            raise ValueError("legacy vacancy count exceeds migration limit")
        rows = connection.execute("SELECT * FROM vacancies ORDER BY job_id").fetchall()

    vacancies = []
    for row in rows:
        status = str(_value(row, "status", "")).strip().lower()
        if status not in SUPPORTED_LEGACY_STATUSES:
            raise ValueError("unsupported legacy vacancy status: %s" % status)
        job_id = str(_value(row, "job_id", "")).strip()
        if not job_id or len(job_id) > 128:
            raise ValueError("invalid legacy vacancy id")
        vacancies.append(
            LegacyVacancy(
                job_id=job_id,
                title=str(_value(row, "title", "") or "")[:255],
                url=str(_value(row, "url", "") or "")[:4096],
                employer=str(_value(row, "employer", "") or "")[:255],
                salary_text=str(_value(row, "salary_text", "") or "")[:1000],
                location=str(_value(row, "location", "") or "")[:1000],
                description=str(_value(row, "description", "") or "")[:100_000],
                relevance=str(_value(row, "relevance", "") or "")[:100_000],
                cover_letter=str(_value(row, "cover_letter", "") or "")[:100_000],
                status=status,
                error=(str(_value(row, "error"))[:1000] if _value(row, "error") else None),
                telegram_message_id=_value(row, "telegram_message_id"),
                created_at=_value(row, "created_at"),
                updated_at=_value(row, "updated_at"),
            )
        )
    canonical = json.dumps(
        [asdict(vacancy) for vacancy in vacancies],
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    source_sha256 = hashlib.sha256(canonical).hexdigest()
    return LegacySnapshot(source_sha256, tuple(vacancies))


def snapshot_report(snapshot: LegacySnapshot) -> dict:
    counts = {status: 0 for status in sorted(SUPPORTED_LEGACY_STATUSES)}
    for vacancy in snapshot.vacancies:
        counts[vacancy.status] += 1
    return {
        "source_sha256": snapshot.source_sha256,
        "unique_vacancies": snapshot.unique_vacancy_count,
        "statuses": counts,
    }


def _stable_uuid(kind: str, value: str) -> uuid.UUID:
    return uuid.uuid5(MIGRATION_NAMESPACE, "%s:%s" % (kind, value))


def _legacy_time(value: Optional[str]) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    normalized = str(value).strip().replace(" ", "T")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return datetime.now(timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


async def migrate_legacy(
    sqlite_path,
    session_factory,
    config: LegacyMigrationConfig,
    *,
    dry_run: bool = False,
    encryptor: Callable[..., str] = encrypt_bytes,
) -> MigrationResult:
    """Import one legacy owner without mutating SQLite or re-enqueueing work."""

    snapshot = read_legacy_snapshot(sqlite_path)
    stable_user_id = _stable_uuid("user", str(config.owner_telegram_id))
    if dry_run:
        return MigrationResult(
            True,
            stable_user_id,
            snapshot.source_sha256,
            snapshot.unique_vacancy_count,
            0,
        )

    inserted = 0
    async with session_factory() as session:
        async with session.begin():
            lock_key = config.owner_telegram_id & ((1 << 63) - 1)
            await session.execute(select(func.pg_advisory_xact_lock(lock_key)))
            user = await session.scalar(
                select(User).where(User.telegram_id == config.owner_telegram_id).with_for_update()
            )
            if user is None:
                trial_cards, trial_submissions = legacy_trial_counters(snapshot)
                user = User(
                    id=stable_user_id,
                    telegram_id=config.owner_telegram_id,
                    state=UserState.HH_PENDING,
                    launch_eligible=True,
                    trial_cards_delivered=trial_cards,
                    trial_responses_submitted=trial_submissions,
                )
                session.add(user)
                await session.flush()
            else:
                require_migratable_user_state(user.state)
                user.trial_cards_delivered, user.trial_responses_submitted = (
                    merge_trial_counters(
                        user.trial_cards_delivered,
                        user.trial_responses_submitted,
                        snapshot,
                    )
                )
            migrated_user_id = user.id

            resume_id = _stable_uuid("resume", str(user.id))
            resume = await session.get(Resume, resume_id)
            if resume is None:
                resume = Resume(
                    id=resume_id,
                    user_id=user.id,
                    hh_resume_id="legacy-reconnect-required",
                    title=config.target_resume_name[:255],
                )
                session.add(resume)
                await session.flush()

            profile_id = _stable_uuid("profile", str(user.id))
            version_id = _stable_uuid("profile-version", str(user.id))
            profile = await session.get(SearchProfile, profile_id)
            if profile is None:
                profile = SearchProfile(
                    id=profile_id,
                    user_id=user.id,
                    name="Legacy search settings",
                    # HH must be reconnected and the real resume reconciled first.
                    is_active=False,
                )
                session.add(profile)
                await session.flush()
            version = await session.get(SearchProfileVersion, version_id)
            if version is None:
                version = SearchProfileVersion(
                    id=version_id,
                    user_id=user.id,
                    profile_id=profile.id,
                    version=1,
                    queries=list(config.queries),
                    target_titles=list(config.queries),
                    hh_area_id=config.hh_area_id,
                    hh_area_name=config.hh_area_name,
                    minimum_salary_rub=config.minimum_salary_rub,
                    include_without_salary=config.include_without_salary,
                    work_formats=list(config.work_formats),
                    resume_id=resume.id,
                    additional_preferences="Imported from legacy settings; review before activation.",
                )
                session.add(version)
                await session.flush()
            if profile.current_version_id is None:
                profile.current_version_id = version.id

            existing_ids = set(
                await session.scalars(
                    select(Vacancy.hh_vacancy_id).where(
                        Vacancy.user_id == user.id,
                        Vacancy.resume_id == resume.id,
                    )
                )
            )
            for legacy in snapshot.vacancies:
                if legacy.job_id in existing_ids:
                    continue
                state = legacy_vacancy_state(legacy.status)
                occurred_at = _legacy_time(legacy.updated_at or legacy.created_at)
                payload = json.dumps(
                    {
                        "salary_text": legacy.salary_text,
                        "location": legacy.location,
                        "description": legacy.description,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ).encode("utf-8")
                vacancy = Vacancy(
                    id=_stable_uuid("vacancy", "%s:%s" % (user.id, legacy.job_id)),
                    user_id=user.id,
                    hh_vacancy_id=legacy.job_id,
                    resume_id=resume.id,
                    profile_version_id=version.id,
                    state=state,
                    title=legacy.title or None,
                    employer_name=legacy.employer or None,
                    hh_url=legacy.url or None,
                    extracted_data_encrypted=encryptor(
                        user.id, payload, purpose=LEGACY_PAYLOAD_PURPOSE
                    ),
                    evaluation_encrypted=(
                        encryptor(
                            user.id,
                            legacy.relevance.encode("utf-8"),
                            purpose=LEGACY_PAYLOAD_PURPOSE,
                        )
                        if legacy.relevance
                        else None
                    ),
                    letter_text_encrypted=(
                        encryptor(
                            user.id,
                            legacy.cover_letter.encode("utf-8"),
                            purpose=LEGACY_PAYLOAD_PURPOSE,
                        )
                        if legacy.cover_letter
                        else None
                    ),
                    found_at=_legacy_time(legacy.created_at),
                    delivered_at=(
                        occurred_at
                        if legacy.status in {"pending", "approved", "submitting", "submitted", "rejected"}
                        else None
                    ),
                    telegram_message_id=legacy.telegram_message_id,
                    decided_at=(
                        occurred_at
                        if legacy.status in {"approved", "submitting", "submitted", "rejected"}
                        else None
                    ),
                    filtered_at=occurred_at if legacy.status == "filtered" else None,
                    failure_code=(
                        "legacy_interrupted_submission"
                        if legacy.status == "submitting"
                        else "legacy_failure"
                        if legacy.status == "failed"
                        else None
                    ),
                    terminal_failure_at=(
                        occurred_at if legacy.status in {"submitting", "failed"} else None
                    ),
                )
                session.add(vacancy)
                inserted += 1

            audit_id = _stable_uuid("audit", "%s:%s" % (user.id, snapshot.source_sha256))
            if await session.get(AuditEvent, audit_id) is None:
                session.add(
                    AuditEvent(
                        id=audit_id,
                        user_id=user.id,
                        actor_user_id=user.id,
                        event_type="legacy_migration_completed",
                        entity_type="user",
                        entity_id=user.id,
                        correlation_id=snapshot.source_sha256[:32],
                        details={
                            "source_sha256": snapshot.source_sha256,
                            "unique_vacancies": snapshot.unique_vacancy_count,
                        },
                    )
                )

    return MigrationResult(
        False,
        migrated_user_id,
        snapshot.source_sha256,
        snapshot.unique_vacancy_count,
        inserted,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sqlite", required=True, type=Path)
    parser.add_argument("--owner-telegram-id", required=True, type=int)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="inspect only (default)")
    mode.add_argument("--apply", action="store_true", help="write to configured PostgreSQL")
    parser.add_argument("--sqlite-backup", type=Path)
    parser.add_argument("--postgres-backup-reference")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    if args.owner_telegram_id <= 0:
        raise SystemExit("--owner-telegram-id must be positive")
    if args.apply:
        if args.sqlite_backup is None or not args.sqlite_backup.is_file():
            raise SystemExit("live migration requires a verified SQLite backup")
        if not str(args.postgres_backup_reference or "").strip():
            raise SystemExit("live migration requires a PostgreSQL backup reference")
        if read_legacy_snapshot(args.sqlite_backup).source_sha256 != read_legacy_snapshot(
            args.sqlite
        ).source_sha256:
            raise SystemExit("SQLite backup does not match the migration source")
    from config import MIN_SALARY_RUB, SEARCH_AREA, SEARCH_QUERIES, TARGET_RESUME_NAME

    migration_config = LegacyMigrationConfig(
        owner_telegram_id=args.owner_telegram_id,
        queries=tuple(SEARCH_QUERIES),
        target_resume_name=TARGET_RESUME_NAME,
        hh_area_id=str(SEARCH_AREA),
        hh_area_name="Москва" if str(SEARCH_AREA) in {"1", "77"} else "Legacy area",
        minimum_salary_rub=MIN_SALARY_RUB,
        include_without_salary=True,
    )
    if args.apply:
        from app.db import async_session_factory

        result = asyncio.run(
            migrate_legacy(
                args.sqlite,
                async_session_factory,
                migration_config,
                dry_run=False,
            )
        )
        report = {
            "dry_run": False,
            "source_sha256": result.source_sha256,
            "unique_vacancies": result.unique_vacancies,
            "inserted_vacancies": result.inserted_vacancies,
            "user_id": str(result.user_id),
        }
    else:
        snapshot = read_legacy_snapshot(args.sqlite)
        report = snapshot_report(snapshot)
        report["dry_run"] = True
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
