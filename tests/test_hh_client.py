import sys
import types
from dataclasses import replace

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
    def __init__(self, *, visible=False, text="", href=None, items=None, on_click=None):
        self.visible = visible
        self.text = text
        self.href = href
        self.items = items or []
        self.on_click = on_click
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
        self, *, has_resume=True, has_resume_selector=True, has_success=True, unavailable=False
    ):
        self.has_resume = has_resume
        self.has_resume_selector = has_resume_selector
        self.has_success = has_success
        self.unavailable = unavailable
        self.response_open = False
        self.success = False
        self.submit = FakeLocator(visible=True, on_click=self._submitted)
        self.letter = FakeLocator(visible=True)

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
            return FakeLocator(visible=self.has_resume_selector)
        if selector == f'text="{hh_client.TARGET_RESUME_NAME}"':
            return FakeLocator(visible=self.has_resume, text=hh_client.TARGET_RESUME_NAME)
        if selector == "textarea":
            return self.letter
        if "vacancy-response-submit" in selector:
            return self.submit
        if "vacancy-response-success" in selector:
            return FakeLocator(visible=self.success and self.has_success)
        if "Вы уже откликнулись" in selector:
            return FakeLocator()
        return FakeLocator()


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
async def test_collection_does_not_turn_analysis_failure_into_permanent_filter(
    monkeypatch, isolated_db
):
    client = HHClient()
    client.page = DiscoveryPage()
    client.context = DiscoveryContext(VacancyPage())

    async def unavailable_model(_title, _description):
        raise RuntimeError("AI unavailable")

    monkeypatch.setattr(hh_client, "SEARCH_QUERIES", ["National KAM"])
    monkeypatch.setattr(hh_client, "analyze_vacancy", unavailable_model)

    with pytest.raises(RuntimeError, match="AI unavailable"):
        await client.collect_vacancies(lambda _record: None)

    assert database.get_vacancy("42") is None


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
