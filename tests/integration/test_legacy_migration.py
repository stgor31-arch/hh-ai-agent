import sqlite3

import pytest

import database
from app.enums import UserState, VacancyState
from app.migrate_legacy import (
    LegacyMigrationConfig,
    legacy_trial_counters,
    merge_trial_counters,
    require_migratable_user_state,
    legacy_vacancy_state,
    migrate_legacy,
    main,
    read_legacy_snapshot,
)


def _legacy_database(path):
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE vacancies (
                job_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                employer TEXT NOT NULL,
                salary_text TEXT NOT NULL,
                location TEXT NOT NULL,
                description TEXT NOT NULL,
                relevance TEXT NOT NULL,
                cover_letter TEXT NOT NULL,
                status TEXT NOT NULL,
                error TEXT,
                telegram_message_id INTEGER,
                created_at TEXT,
                updated_at TEXT
            );
            INSERT INTO vacancies VALUES
                ('1', 'One', 'https://hh.ru/vacancy/1', 'A', '', 'Москва',
                 'secret description', 'good fit', 'private letter', 'submitted',
                 NULL, 10, '2026-01-01 10:00:00', '2026-01-01 11:00:00'),
                ('2', 'Two', 'https://hh.ru/vacancy/2', 'B', '', 'Москва',
                 'description', 'fit', 'letter', 'rejected', NULL, 11,
                 '2026-01-02 10:00:00', '2026-01-02 11:00:00');
            """
        )


def test_legacy_snapshot_is_bounded_deterministic_and_terminal_safe(tmp_path):
    path = tmp_path / "agent.db"
    _legacy_database(path)

    first = read_legacy_snapshot(path)
    second = read_legacy_snapshot(path)

    assert first == second
    assert first.unique_vacancy_count == 2
    assert [row.status for row in first.vacancies] == ["submitted", "rejected"]
    assert first.source_sha256 == second.source_sha256


def test_legacy_snapshot_requires_existing_read_only_sqlite(tmp_path):
    with pytest.raises(FileNotFoundError):
        read_legacy_snapshot(tmp_path / "missing.db")


def test_legacy_snapshot_rejects_unsupported_status(tmp_path):
    path = tmp_path / "agent.db"
    _legacy_database(path)
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE vacancies SET status='queued' WHERE job_id='1'")

    with pytest.raises(ValueError, match="unsupported legacy vacancy status"):
        read_legacy_snapshot(path)


def test_terminal_states_are_preserved_and_interrupted_submit_is_not_requeued():
    assert legacy_vacancy_state("submitted") is VacancyState.SUBMITTED
    assert legacy_vacancy_state("rejected") is VacancyState.REJECTED
    assert legacy_vacancy_state("submitting") is VacancyState.FAILED


def test_legacy_activity_cannot_reset_three_card_trial(tmp_path):
    path = tmp_path / "agent.db"
    _legacy_database(path)
    snapshot = read_legacy_snapshot(path)

    assert legacy_trial_counters(snapshot) == (2, 1)
    assert merge_trial_counters(3, 2, snapshot) == (3, 2)


def test_suspended_or_deleted_owner_cannot_receive_legacy_import():
    require_migratable_user_state(UserState.READY)
    with pytest.raises(PermissionError):
        require_migratable_user_state(UserState.SUSPENDED)
    with pytest.raises(PermissionError):
        require_migratable_user_state(UserState.DELETED)


def test_migration_config_requires_explicit_owner_and_bounded_search_values():
    with pytest.raises(ValueError, match="owner Telegram"):
        LegacyMigrationConfig(owner_telegram_id=0, queries=("sales",))
    with pytest.raises(ValueError, match="queries"):
        LegacyMigrationConfig(owner_telegram_id=1, queries=())
    config = LegacyMigrationConfig(owner_telegram_id=1, queries=("  sales  ",))
    assert config.queries == ("sales",)


@pytest.mark.asyncio
async def test_dry_run_never_opens_destination_database(tmp_path):
    path = tmp_path / "agent.db"
    _legacy_database(path)

    def forbidden_session_factory():
        raise AssertionError("dry-run opened the destination database")

    result = await migrate_legacy(
        path,
        forbidden_session_factory,
        LegacyMigrationConfig(owner_telegram_id=127956843, queries=("sales",)),
        dry_run=True,
    )

    assert result.dry_run is True
    assert result.unique_vacancies == 2
    assert result.inserted_vacancies == 0


def test_cli_defaults_to_dry_run_and_requires_explicit_apply(tmp_path, capsys):
    path = tmp_path / "agent.db"
    _legacy_database(path)

    assert main(["--sqlite", str(path), "--owner-telegram-id", "127956843"]) == 0
    output = capsys.readouterr().out
    assert '"dry_run": true' in output
    assert "secret description" not in output
    assert "private letter" not in output


def test_legacy_backup_is_verified_and_never_overwrites(tmp_path):
    source = tmp_path / "agent.db"
    destination = tmp_path / "backup" / "agent-before-migration.db"
    _legacy_database(source)

    database.backup_legacy_database(source, destination)

    source_snapshot = read_legacy_snapshot(source)
    backup_snapshot = read_legacy_snapshot(destination)
    assert backup_snapshot.unique_vacancy_count == 2
    assert backup_snapshot.source_sha256 == source_snapshot.source_sha256
    with pytest.raises(FileExistsError):
        database.backup_legacy_database(source, destination)


def test_live_cli_requires_both_sqlite_and_postgres_backup_evidence(tmp_path):
    path = tmp_path / "agent.db"
    _legacy_database(path)

    with pytest.raises(SystemExit, match="backup"):
        main(
            [
                "--sqlite",
                str(path),
                "--owner-telegram-id",
                "127956843",
                "--apply",
            ]
        )
