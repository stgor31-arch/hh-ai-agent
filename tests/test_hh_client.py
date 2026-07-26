import asyncio
import sys
import types
from dataclasses import replace
from types import SimpleNamespace

import pytest


if "playwright.async_api" not in sys.modules:
    playwright = types.ModuleType("playwright")
    playwright_async_api = types.ModuleType("playwright.async_api")
    playwright_async_api.async_playwright = None
    sys.modules["playwright"] = playwright
    sys.modules["playwright.async_api"] = playwright_async_api

if "playwright_stealth" not in sys.modules:
    playwright_stealth = types.ModuleType("playwright_stealth")
    playwright_stealth.Stealth = object
    sys.modules["playwright_stealth"] = playwright_stealth

if "aiohttp" not in sys.modules:
    try:
        import aiohttp  # noqa: F401
    except ImportError:
        aiohttp = types.ModuleType("aiohttp")
        aiohttp.ClientError = OSError
        aiohttp.ClientTimeout = object
        aiohttp.ClientSession = object
        sys.modules["aiohttp"] = aiohttp

if "dotenv" not in sys.modules:
    dotenv = types.ModuleType("dotenv")
    dotenv.load_dotenv = lambda: None
    sys.modules["dotenv"] = dotenv

import database
import hh_client
from hh_client import HHClient, build_search_url


class FakeLocator:
    def __init__(
        self, *, visible=False, text="", href=None, items=None, on_click=None, children=None
    ):
        self.visible = visible
        self.text = text
        self.href = href
        self.items = items or []
        self.on_click = on_click
        self.children = children or {}
        self.clicks = 0
        self.filled = None

    @property
    def first(self):
        return self

    async def all(self):
        return self.items

    async def count(self):
        return len(self.items) if self.items else int(self.visible)

    async def is_visible(self):
        return self.visible

    async def inner_text(self):
        return self.text

    async def get_attribute(self, name):
        return self.href if name == "href" else None

    def locator(self, selector):
        return self.children.get(selector, FakeLocator())

    async def click(self):
        self.clicks += 1
        if self.on_click:
            self.on_click()

    async def fill(self, text):
        self.filled = text

    async def wait_for(self, **_kwargs):
        if not self.visible:
            raise RuntimeError("not visible")


class DiscoveryPage:
    def __init__(self):
        self.urls = []
        self.search_link = FakeLocator(
            visible=True,
            text="National KAM",
            href="https://hh.ru/vacancy/42?from=search",
        )

    async def goto(self, url):
        self.urls.append(url)

    def locator(self, selector):
        assert "vacancy-response-submit" not in selector
        if selector == 'a[data-qa="serp-item__title"]':
            return FakeLocator(items=[self.search_link])
        if selector == 'a[data-qa="pager-next"]':
            return FakeLocator()
        return FakeLocator()


class VacancyPage:
    def __init__(self):
        self.urls = []

    async def goto(self, url):
        self.urls.append(url)

    async def close(self):
        pass

    def locator(self, selector):
        assert "vacancy-response-submit" not in selector
        values = {
            'div[data-qa="vacancy-description"]': FakeLocator(visible=True, text="JBP and federal retail"),
            '[data-qa="vacancy-company-name"]': FakeLocator(visible=True, text="Example LLC"),
            '[data-qa="vacancy-salary"]': FakeLocator(visible=True, text="от 300 000 ₽"),
            '[data-qa="vacancy-view-raw-address"]': FakeLocator(visible=True, text="Москва"),
        }
        return values.get(selector, FakeLocator())


class DiscoveryContext:
    def __init__(self, detail_page):
        self.detail_page = detail_page

    async def new_page(self):
        return self.detail_page


class SubmissionPage:
    def __init__(
        self,
        *,
        has_resume=True,
        has_resume_selector=True,
        has_success=True,
        unavailable=False,
        selected_resume=None,
        selection_updates_control=True,
        has_unscoped_resume_text=False,
    ):
        self.has_resume = has_resume
        self.has_resume_selector = has_resume_selector
        self.has_success = has_success
        self.unavailable = unavailable
        self.response_open = False
        self.success = False
        self.submit = FakeLocator(visible=True, on_click=self._submitted)
        self.letter = FakeLocator(visible=True)
        self.resume_control = FakeLocator(
            visible=has_resume_selector,
            text=selected_resume or hh_client.TARGET_RESUME_NAME,
        )
        self.resume_choice = FakeLocator(
            visible=has_resume,
            text=hh_client.TARGET_RESUME_NAME,
            on_click=(
                lambda: setattr(self.resume_control, "text", hh_client.TARGET_RESUME_NAME)
                if selection_updates_control
                else None
            ),
        )
        self.resume_control.children[
            f'text="{hh_client.TARGET_RESUME_NAME}"'
        ] = self.resume_choice
        self.unscoped_resume = FakeLocator(
            visible=has_unscoped_resume_text,
            text=hh_client.TARGET_RESUME_NAME,
        )

    def _submitted(self):
        self.success = True

    async def goto(self, _url):
        pass

    def locator(self, selector):
        if selector == 'div[data-qa="vacancy-description"]':
            return FakeLocator(visible=not self.unavailable, text="description")
        if "vacancy-not-found" in selector or "Вакансия в архиве" in selector:
            return FakeLocator(visible=self.unavailable)
        if selector == 'a[data-qa="vacancy-response-link-top"]':
            return FakeLocator(visible=True, on_click=lambda: setattr(self, "response_open", True))
        if "resume-select" in selector or "resume-selector" in selector:
            return self.resume_control
        if selector == f'text="{hh_client.TARGET_RESUME_NAME}"':
            return self.unscoped_resume
        if selector == "textarea":
            return self.letter
        if "vacancy-response-submit" in selector:
            return self.submit
        if "vacancy-response-success" in selector:
            return FakeLocator(visible=self.success and self.has_success)
        if "Вы уже откликнулись" in selector:
            return FakeLocator()
        return FakeLocator()


class InterleavingPage(SubmissionPage):
    def __init__(self):
        super().__init__()
        self.search_started = asyncio.Event()
        self.release_search = asyncio.Event()
        self.urls = []

    async def goto(self, url):
        self.urls.append(url)
        if "/search/vacancy" in url:
            self.search_started.set()
            await self.release_search.wait()

    def locator(self, selector):
        if selector == 'a[data-qa="serp-item__title"]':
            return FakeLocator(items=[])
        if selector == 'a[data-qa="pager-next"]':
            return FakeLocator()
        return super().locator(selector)


def pending(job_id="42"):
    return dict(
        job_id=job_id,
        title="National KAM",
        url=f"https://hh.ru/vacancy/{job_id}",
        employer="Example",
        salary_text="от 300 000 ₽",
        location="Москва",
        description="JBP",
        relevance="Опыт JBP",
        cover_letter="Письмо",
    )


def test_search_url_is_moscow_without_junior_experience_filters():
    url = build_search_url("National KAM")
    assert "area=1" in url
    assert "experience=" not in url
    assert "text=National+KAM" in url


def test_profile_search_url_accepts_generic_area_77_and_rejects_injection():
    url = hh_client.build_profile_search_url("generic manager", "77")
    assert "area=77" in url
    assert "text=generic+manager" in url
    with pytest.raises(ValueError):
        hh_client.build_profile_search_url("manager", "77&host=127.0.0.1")


def test_worker_vacancy_url_parser_is_exact_and_ssrf_safe():
    assert hh_client._safe_vacancy_url(
        "https://hh.ru/vacancy/123?from=serp"
    ) == ("123", "https://hh.ru/vacancy/123")
    for value in (
        "http://hh.ru/vacancy/123",
        "https://hh.ru@127.0.0.1/vacancy/123",
        "https://evil.example/vacancy/123",
        "https://hh.ru.evil.example/vacancy/123",
        "https://hh.ru/vacancy/not-a-number",
    ):
        with pytest.raises(hh_client.HHDiscoveryError):
            hh_client._safe_vacancy_url(value)


@pytest.mark.asyncio
async def test_discovery_facade_has_no_submission_capability():
    client = hh_client.HHDiscoveryClient(
        context=object(), search_values=object()
    )
    assert hasattr(client, "discover")
    assert not hasattr(client, "submit_approved")
    assert not hasattr(client, "process_approved")
    assert not hasattr(client, "_submit_in_browser")


class WorkerSearchPage:
    def __init__(self, links=(), *, next_visible=False):
        self.url = "https://hh.ru/search/vacancy"
        self.links = [
            FakeLocator(visible=True, text=title, href=url)
            for title, url in links
        ]
        self.next = FakeLocator(visible=next_visible)
        self.closed = False

    async def goto(self, url, **_kwargs):
        self.url = url

    async def close(self):
        self.closed = True

    def locator(self, selector):
        if selector == 'a[data-qa="serp-item__title"]':
            return FakeLocator(items=self.links)
        if selector == 'a[data-qa="pager-next"]':
            return self.next
        return FakeLocator()


class WorkerDetailPage(VacancyPage):
    def __init__(self, *, fail=False):
        super().__init__()
        self.url = "https://hh.ru/vacancy/1"
        self.fail = fail
        self.closed = False

    async def goto(self, url, **_kwargs):
        self.url = url
        if self.fail:
            raise OSError("detail connection failed")

    async def close(self):
        self.closed = True

    def locator(self, selector):
        if selector == '[data-qa="vacancy-view-work-format"]':
            return FakeLocator(visible=True, text="Удаленная работа")
        return super().locator(selector)


class WorkerDiscoveryContext:
    def __init__(self, pages):
        self.pages = list(pages)

    async def new_page(self):
        return self.pages.pop(0)


class NoopStealth:
    async def apply_stealth_async(self, _page):
        return None


def worker_values():
    return SimpleNamespace(queries=("manager",), hh_area_id="77")


@pytest.mark.asyncio
async def test_worker_discovery_keeps_good_records_and_reports_one_bad_vacancy(
    monkeypatch,
):
    search = WorkerSearchPage(
        [
            ("Good manager", "https://hh.ru/vacancy/41"),
            ("Broken manager", "https://hh.ru/vacancy/42"),
        ]
    )
    good = WorkerDetailPage()
    bad = WorkerDetailPage(fail=True)
    paced = []

    async def request_gate():
        paced.append(True)

    monkeypatch.setattr(hh_client, "Stealth", NoopStealth)
    client = HHClient(
        context=WorkerDiscoveryContext([search, good, bad]),
        search_values=worker_values(),
        request_gate=request_gate,
    )

    result = await client.discover()

    assert [record.job_id for record in result.records] == ["41"]
    assert result.records[0].work_format == "remote"
    assert [(failure.job_id, failure.failure_code) for failure in result.failures] == [
        ("42", "hh_detail_transport")
    ]
    assert len(paced) == 3
    assert search.closed and good.closed and bad.closed


@pytest.mark.asyncio
async def test_worker_discovery_does_not_click_an_unused_sixth_page(monkeypatch):
    search = WorkerSearchPage(next_visible=True)
    paced = []

    async def request_gate():
        paced.append(True)

    monkeypatch.setattr(hh_client, "Stealth", NoopStealth)
    client = HHClient(
        context=WorkerDiscoveryContext([search]),
        search_values=worker_values(),
        request_gate=request_gate,
    )

    result = await client.discover()

    assert result.records == ()
    assert search.next.clicks == 4
    assert len(paced) == 5


@pytest.mark.asyncio
async def test_nonapproved_record_cannot_submit(isolated_db):
    database.save_pending_vacancy(**pending())
    client = HHClient()
    with pytest.raises(PermissionError):
        await client.submit_approved(database.get_vacancy("42"))


@pytest.mark.asyncio
async def test_forged_submitting_record_cannot_bypass_database_claim(isolated_db):
    database.save_pending_vacancy(**pending())
    forged = replace(database.get_vacancy("42"), status="submitting")
    client = HHClient()
    client.page = SubmissionPage()

    with pytest.raises(PermissionError):
        await client.submit_approved(forged)

    assert client.page.submit.clicks == 0
    assert database.get_vacancy("42").status == "pending"


@pytest.mark.asyncio
async def test_collection_persists_and_sends_approval_without_submission(monkeypatch, isolated_db):
    search_page = DiscoveryPage()
    detail_page = VacancyPage()
    client = HHClient()
    client.page = search_page
    client.context = DiscoveryContext(detail_page)

    async def suitable(_title, _description):
        return hh_client.VacancyAnalysis(True, "Есть релевантный опыт")

    async def letter(_title, _description):
        return "Письмо"

    delivered = []

    async def send_approval(record):
        delivered.append(record)

    monkeypatch.setattr(hh_client, "SEARCH_QUERIES", ["National KAM"])
    monkeypatch.setattr(hh_client, "analyze_vacancy", suitable)
    monkeypatch.setattr(hh_client, "generate_cover_letter", letter)

    await client.collect_vacancies(send_approval)

    record = database.get_vacancy("42")
    assert record is not None
    assert record.status == "pending"
    assert delivered == [record]
    assert search_page.urls == [build_search_url("National KAM")]


@pytest.mark.asyncio
async def test_collection_persists_ai_failure_for_guarded_retry(
    monkeypatch, isolated_db
):
    client = HHClient()
    client.page = DiscoveryPage()
    client.context = DiscoveryContext(VacancyPage())

    async def unavailable_model(_title, _description):
        raise hh_client.AIServiceError("AI unavailable")

    monkeypatch.setattr(hh_client, "SEARCH_QUERIES", ["National KAM"])
    monkeypatch.setattr(hh_client, "analyze_vacancy", unavailable_model)

    await client.collect_vacancies(lambda _record: None)

    record = database.get_vacancy("42")
    assert record.status == "failed"
    assert record.error.startswith("AI:")
    assert database.retry_failed_discovery("42")
    assert database.get_vacancy("42").status == "discovered"


@pytest.mark.asyncio
async def test_approved_submission_uses_configured_resume_once_and_marks_submitted(isolated_db):
    database.save_pending_vacancy(**pending())
    client = HHClient()
    client.page = SubmissionPage()

    assert await client.process_approved("42") is False
    assert database.record_decision("42", "approved")
    assert await client.process_approved("42") is True

    assert client.page.submit.clicks == 1
    assert client.page.letter.filled == "Письмо"
    assert database.get_vacancy("42").status == "submitted"


@pytest.mark.asyncio
async def test_connection_closed_restarts_browser_and_retries_submission(isolated_db, monkeypatch):
    database.save_pending_vacancy(**pending())
    assert database.record_decision("42", "approved")
    client = HHClient()
    client.page = SubmissionPage()
    attempts = 0

    async def submit(_record):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise hh_client.HHSubmissionError("Page.goto: Connection closed while reading from the driver")

    restarted = []

    async def restart():
        restarted.append(True)

    monkeypatch.setattr(client, "_submit_in_browser", submit)
    monkeypatch.setattr(client, "_restart_browser_session", restart)

    assert await client.process_approved("42")
    assert attempts == 2
    assert restarted == [True]
    assert database.get_vacancy("42").status == "submitted"


@pytest.mark.asyncio
async def test_missing_configured_resume_marks_approved_submission_failed(isolated_db):
    database.save_pending_vacancy(**pending())
    assert database.record_decision("42", "approved")
    client = HHClient()
    client.page = SubmissionPage(has_resume=False)

    with pytest.raises(hh_client.HHSubmissionError, match="resume"):
        await client.process_approved("42")

    assert client.page.submit.clicks == 0
    assert database.get_vacancy("42").status == "failed"


@pytest.mark.asyncio
async def test_missing_resume_selector_without_exact_resume_evidence_fails_closed(isolated_db):
    database.save_pending_vacancy(**pending())
    assert database.record_decision("42", "approved")
    client = HHClient()
    client.page = SubmissionPage(has_resume=False, has_resume_selector=False)

    with pytest.raises(hh_client.HHSubmissionError, match="resume"):
        await client.process_approved("42")

    assert client.page.submit.clicks == 0
    assert database.get_vacancy("42").status == "failed"


@pytest.mark.asyncio
async def test_unscoped_matching_resume_text_cannot_validate_wrong_selected_resume(isolated_db):
    database.save_pending_vacancy(**pending())
    assert database.record_decision("42", "approved")
    client = HHClient()
    client.page = SubmissionPage(
        selected_resume="Другое резюме",
        selection_updates_control=False,
        has_unscoped_resume_text=True,
    )

    with pytest.raises(hh_client.HHSubmissionError, match="resume"):
        await client.process_approved("42")

    assert client.page.submit.clicks == 0
    assert database.get_vacancy("42").status == "failed"


@pytest.mark.asyncio
async def test_collection_and_submission_cannot_interleave_shared_page_navigation(isolated_db):
    database.save_pending_vacancy(**pending(job_id="43"))
    assert database.record_decision("43", "approved")
    client = HHClient()
    client.page = InterleavingPage()
    client.context = object()

    collecting = asyncio.create_task(client.collect_vacancies(lambda _record: None))
    await client.page.search_started.wait()
    submitting = asyncio.create_task(client.process_approved("43"))
    await asyncio.sleep(0)

    assert client.page.urls == [build_search_url(hh_client.SEARCH_QUERIES[0])]
    client.page.release_search.set()
    await collecting
    assert await submitting is True
    assert "https://hh.ru/vacancy/43" in client.page.urls


@pytest.mark.asyncio
async def test_pending_vacancy_is_redelivered_after_telegram_callback_failure(
    monkeypatch, isolated_db
):
    client = HHClient()
    client.page = DiscoveryPage()
    client.context = DiscoveryContext(VacancyPage())

    async def suitable(_title, _description):
        return hh_client.VacancyAnalysis(True, "Есть релевантный опыт")

    async def letter(_title, _description):
        return "Письмо"

    async def telegram_unavailable(_record):
        raise RuntimeError("Telegram unavailable")

    delivered = []

    async def delivered_after_retry(record):
        delivered.append(record)

    monkeypatch.setattr(hh_client, "SEARCH_QUERIES", ["National KAM"])
    monkeypatch.setattr(hh_client, "analyze_vacancy", suitable)
    monkeypatch.setattr(hh_client, "generate_cover_letter", letter)

    with pytest.raises(RuntimeError, match="Telegram unavailable"):
        await client.collect_vacancies(telegram_unavailable)

    assert database.get_vacancy("42").status == "pending"
    await client.collect_vacancies(delivered_after_retry)
    assert delivered == [database.get_vacancy("42")]


@pytest.mark.asyncio
async def test_absent_hh_success_marker_marks_submission_failed(isolated_db):
    database.save_pending_vacancy(**pending())
    assert database.record_decision("42", "approved")
    client = HHClient()
    client.page = SubmissionPage(has_success=False)

    with pytest.raises(hh_client.HHSubmissionError, match="confirm"):
        await client.process_approved("42")

    assert client.page.submit.clicks == 1
    assert database.get_vacancy("42").status == "failed"


@pytest.mark.asyncio
async def test_unavailable_vacancy_fails_closed_without_captcha_or_submit(isolated_db):
    database.save_pending_vacancy(**pending())
    assert database.record_decision("42", "approved")
    client = HHClient()
    client.page = SubmissionPage(unavailable=True)

    with pytest.raises(hh_client.HHSubmissionError, match="available"):
        await client.process_approved("42")

    assert client.page.submit.clicks == 0
    assert database.get_vacancy("42").status == "failed"


@pytest.mark.asyncio
async def test_missing_description_without_captcha_is_not_reported_as_captcha():
    class Page:
        def locator(self, selector):
            return FakeLocator(visible=False)

    assert not await hh_client._captcha_visible(Page())


@pytest.mark.asyncio
async def test_worker_missing_description_is_not_promoted_to_captcha(monkeypatch):
    class Page:
        url = "https://hh.ru/vacancy/123"

        def locator(self, selector):
            return FakeLocator(visible=False)

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(hh_client.asyncio, "sleep", no_wait)
    client = HHClient(context=object(), search_values=object())

    with pytest.raises(
        hh_client.HHDiscoveryError, match="description did not load"
    ) as caught:
        await client._wait_for_worker_description(Page())

    assert not isinstance(caught.value, hh_client.HHCaptchaDetected)


@pytest.mark.asyncio
async def test_missing_description_wait_is_bounded(monkeypatch):
    class Page:
        def locator(self, selector):
            return FakeLocator(visible=False)

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(hh_client.asyncio, "sleep", no_wait)
    client = HHClient()

    await client._wait_for_description(Page(), "National KAM")


@pytest.mark.asyncio
async def test_explicit_hh_captcha_is_detected():
    class Page:
        def locator(self, selector):
            return FakeLocator(visible="captcha" in selector)

    assert await hh_client._captcha_visible(Page())


@pytest.mark.asyncio
async def test_one_timed_out_vacancy_does_not_stop_search_results(monkeypatch, isolated_db):
    client = HHClient()
    client.page = DiscoveryPage()
    seen = []

    async def collect(job_id, title, href, _send):
        seen.append(job_id)
        if job_id == "42":
            raise TimeoutError("HH timeout")

    client._collect_vacancy = collect
    monkeypatch.setattr(hh_client, "SEARCH_QUERIES", ["National KAM"])
    client.page.search_link = FakeLocator(
        visible=True, text="First", href="https://hh.ru/vacancy/42"
    )
    client.page.search_link_2 = FakeLocator(
        visible=True, text="Second", href="https://hh.ru/vacancy/43"
    )
    client.page.locator = lambda selector: (
        FakeLocator(items=[client.page.search_link, client.page.search_link_2])
        if selector == 'a[data-qa="serp-item__title"]'
        else FakeLocator()
    )

    await client._collect_search_results(lambda _record: None)

    assert seen == ["42", "43"]


@pytest.mark.asyncio
async def test_first_login_does_not_save_state_until_hh_is_authenticated(monkeypatch, tmp_path):
    class LoginLocator:
        async def count(self):
            return 1

    class LoginPage:
        async def goto(self, _url):
            return None

        async def wait_for_load_state(self, _state):
            return None

        def locator(self, _selector):
            return LoginLocator()

    class Context:
        def __init__(self):
            self.saved = []

        async def storage_state(self, *, path):
            self.saved.append(path)

    client = HHClient()
    client.page = LoginPage()
    client.context = Context()
    state_file = tmp_path / "state.json"
    monkeypatch.setattr(hh_client, "STATE_FILE", str(state_file))

    async def entered(*_args, **_kwargs):
        return None

    monkeypatch.setattr(hh_client.asyncio, "to_thread", entered)

    assert not await client.login_if_needed()
    assert client.context.saved == []
    assert not state_file.exists()


@pytest.mark.asyncio
async def test_login_continues_after_hh_load_timeout_when_session_is_present(monkeypatch, tmp_path):
    class LoginPage:
        async def goto(self, _url):
            raise TimeoutError("HH load timeout")

        async def wait_for_load_state(self, _state):
            return None

        def locator(self, _selector):
            return LoginLocator(0)

    class LoginLocator:
        def __init__(self, count):
            self._count = count

        async def count(self):
            return self._count

    client = HHClient()
    client.page = LoginPage()
    state_file = tmp_path / "existing-hh-state.json"
    state_file.write_text("{}")
    monkeypatch.setattr(hh_client, "STATE_FILE", str(state_file))

    assert await client.login_if_needed()


@pytest.mark.asyncio
async def test_interrupted_submission_uses_hh_marker_without_duplicate_click(isolated_db):
    database.save_pending_vacancy(**pending())
    assert database.record_decision("42", "approved")
    assert database.claim_approved_vacancy("42")
    client = HHClient()
    client.page = SubmissionPage()
    client.page.success = True

    await client.reconcile_interrupted_submissions()

    assert database.get_vacancy("42").status == "submitted"
    assert client.page.submit.clicks == 0


@pytest.mark.asyncio
async def test_interrupted_submission_without_hh_marker_requires_manual_review(isolated_db):
    database.save_pending_vacancy(**pending())
    assert database.record_decision("42", "approved")
    assert database.claim_approved_vacancy("42")
    client = HHClient()
    client.page = SubmissionPage()

    await client.reconcile_interrupted_submissions()

    record = database.get_vacancy("42")
    assert record.status == "failed"
    assert "manual review" in record.error
    assert client.page.submit.clicks == 0
