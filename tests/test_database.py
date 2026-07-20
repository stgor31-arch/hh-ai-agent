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
