import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

import database


def pending():
    return dict(
        job_id="42",
        title="National KAM",
        url="https://hh.ru/vacancy/42",
        employer="Example",
        salary_text="Зарплата не указана",
        location="Москва",
        description="JBP",
        relevance="Опыт JBP",
        cover_letter="Письмо",
    )


def test_queue_is_idempotent_and_rejection_cannot_be_claimed(isolated_db):
    assert database.save_pending_vacancy(**pending())
    assert not database.save_pending_vacancy(**pending())
    assert database.record_decision("42", "rejected")
    assert not database.claim_approved_vacancy("42")


def test_approved_vacancy_can_be_claimed_once(isolated_db):
    database.save_pending_vacancy(**pending())
    assert database.record_decision("42", "approved")
    assert database.claim_approved_vacancy("42")
    assert not database.claim_approved_vacancy("42")
    assert database.get_vacancy("42").status == "submitting"


def test_repeated_decision_does_not_change_terminal_state(isolated_db):
    database.save_pending_vacancy(**pending())
    database.record_decision("42", "rejected")
    assert not database.record_decision("42", "approved")
    assert database.get_vacancy("42").status == "rejected"


def test_filtered_vacancy_is_durable_and_not_pending(isolated_db):
    assert database.save_filtered_vacancy("43", "Too junior", "https://hh.ru/vacancy/43", "salary")
    assert not database.save_filtered_vacancy("43", "Too junior", "https://hh.ru/vacancy/43", "salary")
    record = database.get_vacancy("43")
    assert record is not None
    assert record.status == "filtered"
    assert record.error == "salary"


def test_telegram_metadata_is_stored_only_for_pending_record(isolated_db):
    database.save_pending_vacancy(**pending())
    database.set_telegram_message("42", "123", 456)
    database.record_decision("42", "approved")
    database.set_telegram_message("42", "changed", 789)

    with sqlite3.connect(isolated_db) as conn:
        row = conn.execute(
            "SELECT telegram_chat_id, telegram_message_id FROM vacancies WHERE job_id='42'"
        ).fetchone()
    assert row == ("123", 456)


def test_submitting_record_reaches_submitted_or_failed_terminal_state(isolated_db):
    database.save_pending_vacancy(**pending())
    database.record_decision("42", "approved")
    database.claim_approved_vacancy("42")
    database.mark_submitted("42")
    database.mark_failed("42", "must not overwrite submitted")

    record = database.get_vacancy("42")
    assert record is not None
    assert record.status == "submitted"
    assert record.error is None


def test_connection_closed_submission_can_be_requeued_safely(isolated_db):
    database.save_pending_vacancy(**pending())
    database.record_decision("42", "approved")
    database.claim_approved_vacancy("42")
    database.mark_failed("42", "Page.goto: Connection closed while reading from the driver")

    assert database.retry_connection_closed_submissions() == 1
    assert database.get_vacancy("42").status == "approved"


def test_schema_rejects_invalid_vacancy_status(isolated_db):
    database.save_pending_vacancy(**pending())

    with sqlite3.connect(isolated_db) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE vacancies SET status='invalid' WHERE job_id='42'")


def test_concurrent_claims_allow_exactly_one_submitter(isolated_db):
    database.save_pending_vacancy(**pending())
    database.record_decision("42", "approved")

    with ThreadPoolExecutor(max_workers=8) as executor:
        claims = list(executor.map(lambda _: database.claim_approved_vacancy("42"), range(8)))

    assert claims.count(True) == 1
    assert database.get_vacancy("42").status == "submitting"


def test_init_db_migrates_existing_vacancies_to_constrained_statuses(tmp_path, monkeypatch):
    path = tmp_path / "legacy-agent.db"
    storage_columns = (
        "job_id,title,url,employer,salary_text,location,description,relevance,"
        "cover_letter,status,error,telegram_chat_id,telegram_message_id,created_at,updated_at"
    )
    with sqlite3.connect(path) as conn:
        conn.execute(
            """
            CREATE TABLE vacancies (
                job_id TEXT PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL,
                employer TEXT NOT NULL, salary_text TEXT NOT NULL, location TEXT NOT NULL,
                description TEXT NOT NULL, relevance TEXT NOT NULL,
                cover_letter TEXT NOT NULL, status TEXT NOT NULL, error TEXT,
                telegram_chat_id TEXT, telegram_message_id INTEGER,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            INSERT INTO vacancies (
                job_id, title, url, employer, salary_text, location, description,
                relevance, cover_letter, status, error, telegram_chat_id,
                telegram_message_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "42", "National KAM", "https://hh.ru/vacancy/42", "Example",
                "Зарплата не указана", "Москва", "JBP", "Опыт JBP", "Письмо",
                "pending", None, "123", 456,
            ),
        )
        legacy_row = conn.execute(f"SELECT {storage_columns} FROM vacancies").fetchone()

    monkeypatch.setattr(database, "DB_PATH", str(path))
    database.init_db()

    with sqlite3.connect(path) as conn:
        row = conn.execute(f"SELECT {storage_columns} FROM vacancies").fetchone()
        assert row == legacy_row
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE vacancies SET status='invalid' WHERE job_id='42'")


def test_init_db_preserves_legacy_table_when_statuses_cannot_be_migrated(
    tmp_path, monkeypatch
):
    path = tmp_path / "invalid-legacy-agent.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE vacancies (job_id TEXT PRIMARY KEY, status TEXT NOT NULL)")
        conn.execute("INSERT INTO vacancies VALUES ('42', 'invalid')")

    monkeypatch.setattr(database, "DB_PATH", str(path))
    with pytest.raises(ValueError, match="unsupported statuses: invalid"):
        database.init_db()

    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT status FROM vacancies WHERE job_id='42'").fetchone() == (
            "invalid",
        )
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='vacancies_unconstrained'"
        ).fetchone() is None


def test_init_db_imports_legacy_applied_jobs_as_submitted(tmp_path, monkeypatch):
    path = tmp_path / "legacy-applied.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE applied_jobs (id TEXT PRIMARY KEY, title TEXT, url TEXT)")
        conn.execute(
            "INSERT INTO applied_jobs VALUES ('99', 'Already sent', 'https://hh.ru/vacancy/99')"
        )

    monkeypatch.setattr(database, "DB_PATH", str(path))
    database.init_db()

    assert database.is_job_applied("99")
    assert database.get_vacancy("99").status == "submitted"
    assert not database.save_pending_vacancy(**{**pending(), "job_id": "99"})


def test_init_db_rebuilds_incomplete_status_constraint_and_columns(tmp_path, monkeypatch):
    path = tmp_path / "incomplete-schema.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            """CREATE TABLE vacancies (
                job_id TEXT PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL,
                employer TEXT NOT NULL, salary_text TEXT NOT NULL, location TEXT NOT NULL,
                description TEXT NOT NULL, relevance TEXT NOT NULL, cover_letter TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending', 'approved', 'submitted')),
                error TEXT
            )"""
        )
        conn.execute(
            "INSERT INTO vacancies VALUES ('42','National KAM','https://hh.ru/vacancy/42',"
            "'Example','','Москва','JBP','reason','letter','pending',NULL)"
        )

    monkeypatch.setattr(database, "DB_PATH", str(path))
    database.init_db()

    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(vacancies)")}
        assert {"telegram_chat_id", "telegram_message_id", "updated_at"} <= columns
    assert database.claim_approved_vacancy("42") is False
    assert database.record_decision("42", "approved")
    assert database.claim_approved_vacancy("42")


def test_interrupted_submission_becomes_durable_manual_review(isolated_db):
    database.save_pending_vacancy(**pending())
    assert database.record_decision("42", "approved")
    assert database.claim_approved_vacancy("42")

    assert database.reconcile_interrupted_submissions() == 1
    record = database.get_vacancy("42")
    assert record.status == "failed"
    assert "manual review" in record.error


def test_failed_discovery_requires_explicit_guarded_retry(isolated_db):
    database.save_discovered_vacancy("42", "Title", "url", "e", "", "", "d")
    database.mark_discovery_failed("42", "AI: offline")
    assert database.is_job_applied("42")
    assert database.retry_failed_discovery("42")
    assert not database.is_job_applied("42")


def test_init_db_rebuilds_queued_extra_status_to_manual_review(tmp_path, monkeypatch):
    path = tmp_path / "queued-schema.db"
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE vacancies (
            job_id TEXT PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL, employer TEXT NOT NULL,
            salary_text TEXT NOT NULL, location TEXT NOT NULL, description TEXT NOT NULL,
            relevance TEXT NOT NULL, cover_letter TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('discovered','pending','approved','submitting','submitted','rejected','filtered','failed','queued')),
            error TEXT)""")
        conn.execute("INSERT INTO vacancies VALUES ('q','t','u','','','','','','','queued',NULL)")
    monkeypatch.setattr(database, "DB_PATH", str(path))
    database.init_db()
    record = database.get_vacancy("q")
    assert record.status == "failed"
    assert "queued" in record.error


def test_status_check_with_or_archived_is_not_accepted(tmp_path):
    path = tmp_path / "or-archived.db"
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE vacancies (
            job_id TEXT PRIMARY KEY, title TEXT, url TEXT, employer TEXT, salary_text TEXT,
            location TEXT, description TEXT, relevance TEXT, cover_letter TEXT,
            status TEXT CHECK(status IN ('discovered','pending','approved','submitting','submitted','rejected','filtered','failed') OR status='archived'))""")
        assert not database._has_status_check(conn)
