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

    import sqlite3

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
