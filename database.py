import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


DB_PATH = os.path.join(os.path.dirname(__file__), "agent.db")


@dataclass(frozen=True)
class VacancyRecord:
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


_VACANCY_COLUMNS = (
    "job_id,title,url,employer,salary_text,location,description,relevance,"
    "cover_letter,status,error"
)
_VACANCY_STORAGE_COLUMNS = (
    "job_id,title,url,employer,salary_text,location,description,relevance,"
    "cover_letter,status,error,telegram_chat_id,telegram_message_id,"
    "telegram_status_pending,telegram_status_chat_id,telegram_status_message_id,"
    "notification_pending,notification_text,delivery_cursor,"
    "created_at,updated_at"
)
_ALLOWED_STATUSES = (
    "discovered",
    "pending",
    "approved",
    "submitting",
    "submitted",
    "rejected",
    "filtered",
    "failed",
)


def backup_legacy_database(source, destination) -> Path:
    """Create a verified, no-clobber SQLite backup before migration."""

    source_path = Path(source).resolve()
    destination_path = Path(destination).resolve()
    if not source_path.is_file():
        raise FileNotFoundError(str(source_path))
    if source_path == destination_path:
        raise ValueError("backup destination must differ from source")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(destination_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    try:
        with sqlite3.connect(source_path) as source_connection:
            with sqlite3.connect(destination_path) as destination_connection:
                source_connection.backup(destination_connection)
                result = destination_connection.execute("PRAGMA integrity_check").fetchone()
                if result is None or result[0] != "ok":
                    raise RuntimeError("legacy backup integrity check failed")
    except BaseException:
        destination_path.unlink(missing_ok=True)
        raise
    return destination_path


def _create_vacancies_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS vacancies (
            job_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            url TEXT NOT NULL,
            employer TEXT NOT NULL,
            salary_text TEXT NOT NULL,
            location TEXT NOT NULL,
            description TEXT NOT NULL,
            relevance TEXT NOT NULL,
            cover_letter TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN (
                'discovered', 'pending', 'approved', 'submitting', 'submitted',
                'rejected', 'filtered', 'failed'
            )),
            error TEXT,
            telegram_chat_id TEXT,
            telegram_message_id INTEGER,
            telegram_status_pending TEXT,
            telegram_status_chat_id TEXT,
            telegram_status_message_id INTEGER,
            notification_pending INTEGER NOT NULL DEFAULT 0,
            notification_text TEXT,
            delivery_cursor INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )


def _has_status_check(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='vacancies'"
    ).fetchone()
    if row is None or row[0] is None:
        return False
    normalized = " ".join(row[0].upper().split())
    required_columns = set(_VACANCY_STORAGE_COLUMNS.split(","))
    actual_columns = {item[1] for item in conn.execute("PRAGMA table_info(vacancies)")}
    status_literals = r",\s*".join(f"'{status.upper()}'" for status in _ALLOWED_STATUSES)
    exact_check = re.search(
        rf"CHECK\s*\(\s*STATUS\s+IN\s*\(\s*{status_literals}\s*\)\s*\)",
        normalized,
    )
    return (
        exact_check is not None
        and len(re.findall(r"\bCHECK\b", normalized)) == 1
        and required_columns == actual_columns
    )


def _migrate_vacancies_status_constraint(conn: sqlite3.Connection) -> None:
    placeholders = ", ".join("?" for _ in _ALLOWED_STATUSES)
    conn.execute("BEGIN IMMEDIATE")
    try:
        legacy_columns = {item[1] for item in conn.execute("PRAGMA table_info(vacancies)")}
        if "error" in legacy_columns:
            conn.execute(
                "UPDATE vacancies SET status='failed', error=COALESCE(error, 'Legacy queued state requires review') "
                "WHERE status='queued'"
            )
        else:
            conn.execute("UPDATE vacancies SET status='failed' WHERE status='queued'")
        invalid_statuses = conn.execute(
            f"SELECT DISTINCT status FROM vacancies WHERE status NOT IN ({placeholders}) "
            "OR status IS NULL",
            _ALLOWED_STATUSES,
        ).fetchall()
        if invalid_statuses:
            values = ", ".join(str(row[0]) for row in invalid_statuses)
            raise ValueError(
                f"Cannot migrate vacancies with unsupported statuses: {values}"
            )
        conn.execute("ALTER TABLE vacancies RENAME TO vacancies_unconstrained")
        _create_vacancies_table(conn)
        source_columns = {
            item[1]
            for item in conn.execute("PRAGMA table_info(vacancies_unconstrained)")
        }
        expressions = []
        for column in _VACANCY_STORAGE_COLUMNS.split(","):
            if column in source_columns:
                expressions.append(f'"{column}"')
            elif column in {"created_at", "updated_at"}:
                expressions.append("CURRENT_TIMESTAMP")
            elif column == "error" or column.startswith("telegram_"):
                expressions.append("NULL")
            elif column in {"notification_pending", "delivery_cursor"}:
                expressions.append("0")
            elif column == "notification_text":
                expressions.append("NULL")
            else:
                expressions.append("''")
        conn.execute(
            f"INSERT INTO vacancies ({_VACANCY_STORAGE_COLUMNS}) "
            f"SELECT {', '.join(expressions)} FROM vacancies_unconstrained"
        )
        conn.execute("DROP TABLE vacancies_unconstrained")
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()


def _ensure_vacancies_table(conn: sqlite3.Connection) -> None:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vacancies'"
    ).fetchone()
    if exists is None:
        _create_vacancies_table(conn)
    elif not _has_status_check(conn):
        _migrate_vacancies_status_constraint(conn)


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        # Таблица для откликнутых вакансий оставлена для обратной совместимости.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS applied_jobs (
                id TEXT PRIMARY KEY,
                title TEXT,
                url TEXT,
                applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_messages (
                msg_id TEXT PRIMARY KEY,
                chat_id TEXT,
                text TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        _ensure_vacancies_table(conn)
        conn.execute(
            """
            INSERT OR IGNORE INTO vacancies (
                job_id, title, url, employer, salary_text, location, description,
                relevance, cover_letter, status
            )
            SELECT id, COALESCE(title, ''), COALESCE(url, ''), '', '', '', '', '', '', 'submitted'
            FROM applied_jobs
            """
        )


def save_pending_vacancy(
    job_id: str,
    title: str,
    url: str,
    employer: str,
    salary_text: str,
    location: str,
    description: str,
    relevance: str,
    cover_letter: str,
) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO vacancies (
                job_id, title, url, employer, salary_text, location, description,
                relevance, cover_letter, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
            """,
            (
                job_id,
                title,
                url,
                employer,
                salary_text,
                location,
                description,
                relevance,
                cover_letter,
            ),
        )
        return cursor.rowcount == 1


def save_discovered_vacancy(
    job_id: str, title: str, url: str, employer: str, salary_text: str,
    location: str, description: str,
) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            """INSERT OR IGNORE INTO vacancies (
                job_id, title, url, employer, salary_text, location, description,
                relevance, cover_letter, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, '', '', 'discovered')
            ON CONFLICT(job_id) DO UPDATE SET
                title=excluded.title, url=excluded.url, employer=excluded.employer,
                salary_text=excluded.salary_text, location=excluded.location,
                description=excluded.description, error=NULL, updated_at=CURRENT_TIMESTAMP
            WHERE vacancies.status='discovered'""",
            (job_id, title, url, employer, salary_text, location, description),
        )
        return cursor.rowcount == 1


def finalize_discovery(job_id: str, relevance: str, cover_letter: str) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "UPDATE vacancies SET relevance=?, cover_letter=?, status='pending', "
            "error=NULL, updated_at=CURRENT_TIMESTAMP WHERE job_id=? AND status='discovered'",
            (relevance, cover_letter, job_id),
        )
        return cursor.rowcount == 1


def mark_discovery_failed(job_id: str, error: str) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "UPDATE vacancies SET status='failed', error=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE job_id=? AND status='discovered'",
            (error[:1000], job_id),
        )
        return cursor.rowcount == 1


def mark_discovered_filtered(job_id: str, reason: str) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "UPDATE vacancies SET status='filtered', error=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE job_id=? AND status IN ('discovered', 'pending')",
            (reason[:1000], job_id),
        )
        return cursor.rowcount == 1


def retry_failed_discovery(job_id: str) -> bool:
    """Guarded retry path for AI failures that never reached an approval card."""
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "UPDATE vacancies SET status='discovered', error=NULL, updated_at=CURRENT_TIMESTAMP "
            "WHERE job_id=? AND status='failed' AND error LIKE 'AI:%'",
            (job_id,),
        )
        return cursor.rowcount == 1


def save_filtered_vacancy(job_id: str, title: str, url: str, reason: str) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO vacancies (
                job_id, title, url, employer, salary_text, location, description,
                relevance, cover_letter, status, error
            ) VALUES (?, ?, ?, '', '', '', '', '', '', 'filtered', ?)
            """,
            (job_id, title, url, reason[:1000]),
        )
        return cursor.rowcount == 1


def get_vacancy(job_id: str) -> Optional[VacancyRecord]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            f"SELECT {_VACANCY_COLUMNS} FROM vacancies WHERE job_id=?", (job_id,)
        ).fetchone()
        return VacancyRecord(**dict(row)) if row else None


def record_decision(job_id: str, decision: str) -> bool:
    if decision not in {"approved", "rejected"}:
        raise ValueError("Unsupported decision")
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "UPDATE vacancies SET status=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE job_id=? AND status='pending'",
            (decision, job_id),
        )
        return cursor.rowcount == 1


def claim_approved_vacancy(job_id: str) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "UPDATE vacancies SET status='submitting', updated_at=CURRENT_TIMESTAMP "
            "WHERE job_id=? AND status='approved'",
            (job_id,),
        )
        return cursor.rowcount == 1


def list_approved_vacancies() -> list[VacancyRecord]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"SELECT {_VACANCY_COLUMNS} FROM vacancies "
            "WHERE status='approved' ORDER BY created_at"
        )
        return [VacancyRecord(**dict(row)) for row in rows]


def list_submitting_vacancies() -> list[VacancyRecord]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"SELECT {_VACANCY_COLUMNS} FROM vacancies WHERE status='submitting' ORDER BY updated_at"
        )
        return [VacancyRecord(**dict(row)) for row in rows]


def list_pending_vacancies_without_telegram() -> list[VacancyRecord]:
    """Return approval cards that were saved but never acknowledged by Telegram."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"SELECT {_VACANCY_COLUMNS} FROM vacancies "
            "WHERE status='pending' AND (telegram_message_id IS NULL OR delivery_cursor=-1) ORDER BY created_at"
        )
        return [VacancyRecord(**dict(row)) for row in rows]


def list_pending_vacancies() -> list[VacancyRecord]:
    """Return all vacancies awaiting the owner's Telegram decision."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"SELECT {_VACANCY_COLUMNS} FROM vacancies WHERE status='pending' ORDER BY created_at"
        ).fetchall()
        return [VacancyRecord(**dict(row)) for row in rows]


def set_telegram_message(job_id: str, chat_id: str, message_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE vacancies SET telegram_chat_id=?, telegram_message_id=?, "
            "updated_at=CURRENT_TIMESTAMP WHERE job_id=? AND status='pending'",
            (chat_id, message_id, job_id),
        )


def get_telegram_message(job_id: str) -> Optional[tuple[str, int]]:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT telegram_chat_id, telegram_message_id FROM vacancies WHERE job_id=?", (job_id,)
        ).fetchone()
        return (row[0], row[1]) if row and row[0] is not None and row[1] is not None else None


def mark_telegram_status_pending(
    job_id: str, status: str, chat_id: str, message_id: int
) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE vacancies SET telegram_status_pending=?, telegram_status_chat_id=?, "
            "telegram_status_message_id=?, updated_at=CURRENT_TIMESTAMP WHERE job_id=?",
            (status, str(chat_id), message_id, job_id),
        )


def clear_telegram_status_pending(job_id: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE vacancies SET telegram_status_pending=NULL, telegram_status_chat_id=NULL, "
            "telegram_status_message_id=NULL, updated_at=CURRENT_TIMESTAMP WHERE job_id=?",
            (job_id,),
        )


def has_telegram_status_pending(job_id: str) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT 1 FROM vacancies WHERE job_id=? AND telegram_status_pending IS NOT NULL",
            (job_id,),
        ).fetchone() is not None


def list_telegram_status_pending() -> list[tuple[VacancyRecord, str, str, int]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"SELECT {_VACANCY_COLUMNS}, telegram_status_pending, telegram_status_chat_id, "
            "telegram_status_message_id FROM vacancies "
            "WHERE telegram_status_pending IS NOT NULL ORDER BY updated_at"
        ).fetchall()
        return [
            (VacancyRecord(**{key: row[key] for key in _VACANCY_COLUMNS.split(',')}),
             row["telegram_status_pending"], row["telegram_status_chat_id"],
             row["telegram_status_message_id"])
            for row in rows
        ]


def queue_notification(job_id: str, text: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE vacancies SET notification_pending=1, notification_text=?, updated_at=CURRENT_TIMESTAMP WHERE job_id=?",
            (text[:4000], job_id),
        )


def list_pending_notifications() -> list[tuple[str, str]]:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT job_id, notification_text FROM vacancies WHERE notification_pending=1 ORDER BY updated_at"
        ).fetchall()


def clear_pending_notification(job_id: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE vacancies SET notification_pending=0, notification_text=NULL, updated_at=CURRENT_TIMESTAMP WHERE job_id=?",
            (job_id,),
        )


def get_delivery_cursor(job_id: str) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT delivery_cursor FROM vacancies WHERE job_id=?", (job_id,)).fetchone()
        return int(row[0]) if row and row[0] is not None else 0


def set_delivery_cursor(job_id: str, cursor: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE vacancies SET delivery_cursor=?, updated_at=CURRENT_TIMESTAMP WHERE job_id=? AND status='pending'",
            (cursor, job_id),
        )


def _transition(job_id: str, from_status: str, to_status: str, error: Optional[str]) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "UPDATE vacancies SET status=?, error=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE job_id=? AND status=?",
            (to_status, error, job_id, from_status),
        )
        return cursor.rowcount == 1


def mark_submitted(job_id: str) -> None:
    mark_submitted_with_notification(job_id, f"✅ Отклик отправлен: {job_id}")


def mark_submitted_with_notification(job_id: str, text: str) -> bool:
    """Commit the terminal HH outcome and its retryable notification together."""
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "UPDATE vacancies SET status='submitted', error=NULL, notification_pending=1, "
            "notification_text=?, updated_at=CURRENT_TIMESTAMP WHERE job_id=? AND status='submitting'",
            (text[:4000], job_id),
        )
        return cursor.rowcount == 1


def mark_failed(job_id: str, error: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE vacancies SET status='failed', error=?, notification_pending=1, notification_text=?, "
            "updated_at=CURRENT_TIMESTAMP WHERE job_id=? AND status='submitting'",
            (error[:1000], f"❌ Не удалось отправить отклик: {job_id}", job_id),
        )


def retry_connection_closed_submissions() -> int:
    """Requeue only failures that occurred before navigation completed."""
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "UPDATE vacancies SET status='approved', error=NULL, notification_pending=0, "
            "notification_text=NULL, updated_at=CURRENT_TIMESTAMP "
            "WHERE status='failed' AND error LIKE '%Connection closed%'"
        )
        return cursor.rowcount


def reconcile_interrupted_submissions() -> int:
    """Preserve interrupted submissions for manual review instead of retrying blindly."""
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "UPDATE vacancies SET status='failed', error=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE status='submitting'",
            ("Interrupted submission requires manual review",),
        )
        return cursor.rowcount


def is_job_applied(job_id: str) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT 1 FROM vacancies WHERE job_id = ? AND status != 'discovered'", (job_id,)
        ).fetchone() is not None


def add_applied_job(job_id: str, title: str, url: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO applied_jobs (id, title, url) VALUES (?, ?, ?)",
            (job_id, title, url),
        )


def is_message_processed(msg_id: str) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT 1 FROM chat_messages WHERE msg_id = ?", (msg_id,)
        ).fetchone() is not None


def add_processed_message(msg_id: str, chat_id: str, text: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO chat_messages (msg_id, chat_id, text) VALUES (?, ?, ?)",
            (msg_id, chat_id, text),
        )


if __name__ == "__main__":
    init_db()
    print("Database initialized.")
