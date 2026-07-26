import asyncio
import os
import random
import re
from typing import Awaitable, Callable, Optional
from urllib.parse import urlencode, urljoin, urlparse, urlsplit

from playwright.async_api import async_playwright
from playwright_stealth import Stealth

import database
import filter_store
from ai_analyzer import AIServiceError, VacancyAnalysis, analyze_vacancy, generate_cover_letter
from config import HH_HEADLESS, SEARCH_AREA, SEARCH_QUERIES, TARGET_RESUME_NAME
from vacancy_rules import (
    SalaryData,
    VacancyData,
    VacancyDiscoveryBatch,
    VacancyDiscoveryFailure,
    is_salary_eligible,
)


STATE_FILE = os.path.join(os.path.dirname(__file__), "state.json")
_CONFIG_SEARCH_QUERIES = tuple(SEARCH_QUERIES)

DESCRIPTION_SELECTOR = 'div[data-qa="vacancy-description"]'
EMPLOYER_SELECTOR = '[data-qa="vacancy-company-name"]'
SALARY_SELECTOR = '[data-qa="vacancy-salary"]'
LOCATION_SELECTORS = (
    '[data-qa="vacancy-view-raw-address"]',
    '[data-qa="vacancy-view-location"]',
)
WORK_FORMAT_SELECTORS = (
    '[data-qa="vacancy-view-employment-mode"]',
    '[data-qa="vacancy-view-work-format"]',
    '[data-qa="work-format"]',
)
RESPONSE_LINK_SELECTOR = 'a[data-qa="vacancy-response-link-top"]'
RESUME_SELECTOR = (
    '[data-qa="vacancy-response-resume-selector"], '
    '[data-qa*="resume-select"], [data-qa*="resume-selector"], '
    '[data-qa="resume-title"]'
)
LETTER_TOGGLE_SELECTOR = '[data-qa="vacancy-response-letter-toggle"]'
LETTER_INPUT_SELECTOR = 'textarea[data-qa="vacancy-response-popup-form-letter-input"]'
SUBMIT_SELECTOR = 'button[data-qa*="vacancy-response-submit"]:visible'
SUCCESS_SELECTOR = '[data-qa="vacancy-response-success"]'
ALREADY_RESPONDED_SELECTOR = 'text="Вы уже откликнулись"'
RESUME_DIALOG_SELECTOR = '[role="dialog"], [data-qa*="resume-select"]'
UNAVAILABLE_SELECTORS = (
    '[data-qa="vacancy-not-found"]',
    'text="Вакансия в архиве"',
    'text="Вакансия не найдена"',
)
CAPTCHA_SELECTORS = (
    '[data-qa*="captcha"]',
    '[class*="captcha"]',
    'iframe[src*="captcha"]',
    'input[name*="captcha"]',
    'text="Введите код с картинки"',
    'text="Подтвердите, что вы не робот"',
)
COOKIE_DISMISS_SELECTORS = (
    'button:has-text("Понятно")',
    'button:has-text("Принять")',
)


class HHSubmissionError(RuntimeError):
    """HH did not confirm an approved application submission."""


class HHDiscoveryError(RuntimeError):
    """HH discovery failed without authorizing any response action."""


class HHCaptchaDetected(HHDiscoveryError):
    """Positive HH CAPTCHA UI evidence was observed."""


class HHReauthenticationRequired(HHDiscoveryError):
    """Positive HH login UI evidence was observed."""


class HHVacancyUnavailable(HHDiscoveryError):
    """HH positively reports that this vacancy no longer exists."""


class HHVacancyInvalid(HHDiscoveryError):
    """HH returned vacancy data that violates a durable safety bound."""


def build_search_url(query: str) -> str:
    """Return the approved Moscow-only HH search URL without junior filters."""
    params = urlencode(
        {"text": query, "order_by": "publication_time", "area": SEARCH_AREA}
    )
    return f"https://hh.ru/search/vacancy?{params}"


def build_profile_search_url(query: str, area_id: str) -> str:
    """Build only an HH vacancy search URL from immutable profile values."""

    if not isinstance(query, str) or not query.strip() or len(query) > 200:
        raise ValueError("search query is invalid")
    if not isinstance(area_id, str) or not area_id.isdecimal():
        raise ValueError("HH area id is invalid")
    return "https://hh.ru/search/vacancy?%s" % urlencode(
        {
            "text": " ".join(query.split()),
            "order_by": "publication_time",
            "area": area_id,
        }
    )


def _safe_vacancy_url(value: str) -> tuple[str, str]:
    """Accept only canonical public hh.ru numeric vacancy URLs."""

    if not isinstance(value, str) or len(value) > 2048:
        raise HHDiscoveryError("HH vacancy URL is invalid")
    absolute = urljoin("https://hh.ru/", value)
    try:
        parts = urlsplit(absolute)
        port = parts.port
    except ValueError as exc:
        raise HHDiscoveryError("HH vacancy URL is invalid") from exc
    if (
        parts.scheme != "https"
        or parts.hostname != "hh.ru"
        or parts.username is not None
        or parts.password is not None
        or port not in (None, 443)
    ):
        raise HHDiscoveryError("HH vacancy URL is outside the allowed origin")
    match = re.fullmatch(r"/vacancy/([0-9]{1,32})/?", parts.path)
    if match is None:
        raise HHDiscoveryError("HH vacancy URL path is invalid")
    job_id = match.group(1)
    return job_id, "https://hh.ru/vacancy/%s" % job_id


def _allowed_hh_url(value: str) -> bool:
    try:
        parts = urlsplit(value)
        port = parts.port
    except (TypeError, ValueError):
        return False
    host = (parts.hostname or "").casefold()
    return (
        parts.scheme == "https"
        and (host == "hh.ru" or host.endswith(".hh.ru"))
        and parts.username is None
        and parts.password is None
        and port in (None, 443)
    )


async def _install_navigation_guard(page) -> None:
    """Abort a redirect/navigation to a non-HH origin before it is requested."""

    route_method = getattr(page, "route", None)
    if route_method is None:
        return

    async def guard(route, request):
        try:
            navigation = request.is_navigation_request()
        except Exception:
            navigation = True
        if navigation and not _allowed_hh_url(request.url):
            await route.abort()
            return
        await route.continue_()

    await route_method("**/*", guard)


def _assert_hh_page(page) -> None:
    value = getattr(page, "url", None)
    if not _allowed_hh_url(value):
        raise HHVacancyInvalid("HH navigation left the allowed origin")


def _vacancy_id(url: str) -> Optional[str]:
    match = re.search(r"/vacancy/(\d+)", urlparse(url).path)
    return match.group(1) if match else None


def _number(value: Optional[str]) -> Optional[int]:
    if value is None:
        return None
    digits = re.sub(r"\D", "", value)
    return int(digits) if digits else None


def _parse_salary_text(display: str) -> Optional[SalaryData]:
    normalized = " ".join(display.replace("\xa0", " ").split())
    if not normalized:
        return None

    numbers = [int(value.replace(" ", "")) for value in re.findall(r"\d[\d\s]*", normalized)]
    currency = "RUB" if any(token in normalized.lower() for token in ("₽", "руб", "rur")) else None
    if "$" in normalized or "usd" in normalized.lower():
        currency = "USD"
    if "€" in normalized or "eur" in normalized.lower():
        currency = "EUR"
    if not numbers:
        return SalaryData(None, None, currency, normalized, _salary_period(normalized))

    lowered = normalized.lower()
    if len(numbers) >= 2:
        lower, upper = numbers[0], numbers[1]
    elif "до" in lowered:
        lower, upper = None, numbers[0]
    elif "от" in lowered:
        lower, upper = numbers[0], None
    else:
        lower = upper = numbers[0]
    return SalaryData(lower, upper, currency, normalized, _salary_period(normalized))


def _salary_period(display: str) -> str:
    lowered = display.lower()
    if any(marker in lowered for marker in ("в час", "за час", "в день", "за день", "в смен", "за смен", "в неделю", "в год", "за год", "per hour", "per day", "per shift", "per week", "per year")):
        return "unknown"
    return "monthly"


async def _is_visible(locator) -> bool:
    try:
        return await locator.is_visible()
    except Exception:
        return False


async def _goto(page, url: str, timeout: int = 20000) -> None:
    """Navigate after DOM readiness; retain compatibility with test doubles."""
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
    except TypeError:
        await page.goto(url)


async def _captcha_visible(page) -> bool:
    """Return true only when HH exposes an explicit CAPTCHA control."""
    for selector in CAPTCHA_SELECTORS:
        if await _is_visible(page.locator(selector).first):
            return True
    return False


async def _dismiss_cookie_banner(page) -> None:
    """Dismiss the common HH cookie banner when it is present."""
    for selector in COOKIE_DISMISS_SELECTORS:
        control = page.locator(selector).first
        if await _is_visible(control):
            try:
                await control.click()
            except Exception:
                pass
            return


async def _visible_text(page, selector: str, fallback: str = "") -> str:
    locator = page.locator(selector).first
    if not await _is_visible(locator):
        return fallback
    try:
        text = await locator.inner_text()
    except Exception:
        return fallback
    return " ".join(text.split()) or fallback


async def _exact_control_text(locator) -> str:
    """Read the selected control value/text without accepting unrelated page text."""
    try:
        value = await locator.get_attribute("value")
    except Exception:
        value = None
    if value:
        return " ".join(value.split())
    try:
        text = await locator.inner_text()
    except Exception:
        return ""
    return " ".join(text.split())


async def _find_visible_exact_text(page, selector: str, expected: str):
    for locator in await page.locator(selector).all():
        if await _is_visible(locator) and await _exact_control_text(locator) == expected:
            return locator
    return None


class HHClient:
    def __init__(
        self, *, context=None, search_values=None, request_gate=None
    ):
        if (context is None) != (search_values is None):
            raise ValueError(
                "explicit discovery requires both context and immutable values"
            )
        self.playwright = None
        self.browser = None
        self.context = context
        self.search_values = search_values
        self._explicit_context = context is not None
        self.page = None
        self._page_lock = asyncio.Lock()
        self._request_gate = request_gate

    async def _pace_request(self):
        if self._request_gate is not None:
            await self._request_gate()

    async def start(self):
        if self._explicit_context:
            if self.page is None:
                self.page = await self.context.new_page()
                await Stealth().apply_stealth_async(self.page)
            return
        self.playwright = await async_playwright().start()
        headless = HH_HEADLESS
        self.browser = await self.playwright.chromium.launch(headless=headless)
        user_agent = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
        )
        if os.path.exists(STATE_FILE):
            self.context = await self.browser.new_context(
                storage_state=STATE_FILE, user_agent=user_agent
            )
        else:
            self.context = await self.browser.new_context(user_agent=user_agent)
        self.page = await self.context.new_page()
        await Stealth().apply_stealth_async(self.page)

    async def login_if_needed(self):
        try:
            await _goto(self.page, "https://hh.ru/", timeout=15000)
        except Exception as exc:
            if not os.path.exists(STATE_FILE):
                raise
            print(f"HH startup page timed out; checking the existing session: {exc}")
        login_link = self.page.locator('a:has-text("Войти")')
        login_button = self.page.locator('button:has-text("Войти")')
        if not await login_link.count() and not await login_button.count():
            return True

        if os.path.exists(STATE_FILE):
            os.remove(STATE_FILE)
            print("HH session is invalid; restart to authenticate in a visible browser.")
            return False

        print("Sign in to HH.ru in the opened browser, then press Enter here.")
        try:
            await asyncio.to_thread(input, "Press Enter after signing in: ")
            if await login_link.count() or await login_button.count():
                print("HH sign-in is still incomplete; session was not saved.")
                return False
            await self.context.storage_state(path=STATE_FILE)
            return True
        except Exception as exc:
            print(f"Could not save HH authentication state: {exc}")
            return False

    async def _wait_for_description(self, page, title: str) -> None:
        """Keep the existing human CAPTCHA workflow; never continue around it."""
        description = page.locator(DESCRIPTION_SELECTOR).first
        for _ in range(15):
            if await _is_visible(description):
                return
            await _dismiss_cookie_banner(page)
            for selector in UNAVAILABLE_SELECTORS:
                if await _is_visible(page.locator(selector).first):
                    raise HHSubmissionError("Vacancy is no longer available")
            if not await _captcha_visible(page):
                await asyncio.sleep(2)
                description = page.locator(DESCRIPTION_SELECTOR).first
                continue
            print(f"CAPTCHA or unavailable vacancy while opening: {title}")
            try:
                import tg_bot

                await page.screenshot(path="captcha.png")
                await tg_bot.send_captcha_request(
                    "captcha.png",
                    "HH requires CAPTCHA input. Send the visible text in this Telegram chat.",
                )
                await tg_bot.captcha_event.wait()
                solution = tg_bot.captcha_solution
                input_field = page.locator('input[type="text"]').first
                if not await _is_visible(input_field):
                    raise HHSubmissionError("CAPTCHA input is not available")
                await input_field.click()
                for char in solution:
                    if char == " ":
                        await asyncio.sleep(random.uniform(0.6, 1.5))
                    await input_field.type(char, delay=random.randint(150, 400))
                await input_field.press("Enter")
                await asyncio.sleep(3)
            except HHSubmissionError:
                raise
            except Exception as exc:
                raise HHSubmissionError("CAPTCHA could not be completed") from exc
            description = page.locator(DESCRIPTION_SELECTOR).first
        print(f"HH description did not load in time: {title}; continuing with available controls.")

    async def _extract_salary(self, page) -> tuple[Optional[SalaryData], str]:
        salary_locator = page.locator(SALARY_SELECTOR).first
        if not await _is_visible(salary_locator):
            return None, "Зарплата не указана"

        display = await _visible_text(page, SALARY_SELECTOR, "Зарплата не указана")
        if len(display) > 255:
            raise HHVacancyInvalid(
                "HH salary response exceeded the safe bound"
            )
        attributes = {}
        for name in ("data-salary-from", "data-salary-to", "data-salary-currency"):
            try:
                attributes[name] = await salary_locator.get_attribute(name)
            except Exception:
                attributes[name] = None
        if any(attributes.values()):
            return (
                SalaryData(
                    _number(attributes["data-salary-from"]),
                    _number(attributes["data-salary-to"]),
                    attributes["data-salary-currency"] or ("RUB" if "₽" in display or "руб" in display.lower() else None),
                    display,
                    _salary_period(display),
                ),
                display,
            )
        return _parse_salary_text(display), display

    async def _extract_location(self, page) -> str:
        for selector in LOCATION_SELECTORS:
            location = await _visible_text(page, selector)
            if location:
                return location
        return "Не указано"

    async def _extract_work_format(self, page) -> Optional[str]:
        for selector in WORK_FORMAT_SELECTORS:
            value = await _visible_text(page, selector)
            normalized = value.casefold()
            if "удален" in normalized or "remote" in normalized:
                return "remote"
            if "гибрид" in normalized or "hybrid" in normalized:
                return "hybrid"
            if (
                "офис" in normalized
                or "на месте" in normalized
                or "office" in normalized
            ):
                return "office"
        return None

    @staticmethod
    def _discovery_failure(job_id, title, safe_url, exc):
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            code = "hh_detail_timeout"
        elif isinstance(exc, OSError):
            code = "hh_detail_transport"
        elif isinstance(exc, HHVacancyUnavailable):
            code = "hh_detail_unavailable"
        elif isinstance(exc, HHVacancyInvalid):
            code = "hh_detail_invalid"
        elif isinstance(exc, HHDiscoveryError):
            code = "hh_detail_retryable"
        else:
            code = "hh_detail_failed"
        return VacancyDiscoveryFailure(job_id, title, safe_url, code)

    @staticmethod
    async def _bounded_visible_text(
        page, selector, fallback, *, maximum, required=False
    ):
        value = await _visible_text(page, selector, fallback)
        value = value.replace("\x00", "")
        if required and not value:
            raise HHDiscoveryError("required HH vacancy text is absent")
        if len(value) > maximum:
            raise HHVacancyInvalid(
                "HH vacancy response exceeded the safe bound"
            )
        return value

    @staticmethod
    async def _reauthentication_visible(page):
        for selector in (
            'form[action*="/account/login"]',
            'input[name="login"]',
            'input[name="username"]',
        ):
            if await _is_visible(page.locator(selector).first):
                return True
        try:
            path = urlsplit(page.url).path
        except (AttributeError, TypeError, ValueError):
            path = ""
        return path.startswith("/account/login")

    async def _wait_for_worker_description(self, page):
        description = page.locator(DESCRIPTION_SELECTOR).first
        for _ in range(5):
            if await _is_visible(description):
                return
            await _dismiss_cookie_banner(page)
            for selector in UNAVAILABLE_SELECTORS:
                if await _is_visible(page.locator(selector).first):
                    raise HHVacancyUnavailable("HH vacancy is unavailable")
            if await _captcha_visible(page):
                raise HHCaptchaDetected("HH requires user-completed CAPTCHA")
            if await self._reauthentication_visible(page):
                raise HHReauthenticationRequired(
                    "HH session requires user reauthentication"
                )
            await asyncio.sleep(1)
            description = page.locator(DESCRIPTION_SELECTOR).first
        # Absence alone is neither CAPTCHA nor reauthentication evidence.
        raise HHDiscoveryError("HH vacancy description did not load")

    async def discover(self):
        """Extract bounded records; no response/submission method is reachable here."""

        if not self._explicit_context or self.search_values is None:
            raise RuntimeError("discovery requires an explicit owner context")
        records = []
        failures = []
        search_page = await self.context.new_page()
        try:
            await _install_navigation_guard(search_page)
            await Stealth().apply_stealth_async(search_page)
            for query in self.search_values.queries:
                await self._pace_request()
                await _goto(
                    search_page,
                    build_profile_search_url(
                        query, self.search_values.hh_area_id
                    ),
                )
                _assert_hh_page(search_page)
                if await _captcha_visible(search_page):
                    raise HHCaptchaDetected(
                        "HH requires user-completed CAPTCHA"
                    )
                if await self._reauthentication_visible(search_page):
                    raise HHReauthenticationRequired(
                        "HH session requires user reauthentication"
                    )
                for _page_number in range(5):
                    locators = await search_page.locator(
                        'a[data-qa="serp-item__title"]'
                    ).all()
                    links = []
                    for locator in locators[:100]:
                        href = await locator.get_attribute("href")
                        title = " ".join((await locator.inner_text()).split())
                        if not href or not title or len(title) > 255:
                            continue
                        try:
                            job_id, safe_url = _safe_vacancy_url(href)
                        except HHDiscoveryError:
                            continue
                        links.append((job_id, title, safe_url))
                    for job_id, title, safe_url in links:
                        detail = None
                        try:
                            detail = await self.context.new_page()
                            await _install_navigation_guard(detail)
                            await self._pace_request()
                            await _goto(detail, safe_url)
                            _assert_hh_page(detail)
                            await self._wait_for_worker_description(detail)
                            description = await self._bounded_visible_text(
                                detail,
                                DESCRIPTION_SELECTOR,
                                "",
                                maximum=100_000,
                                required=True,
                            )
                            employer = await self._bounded_visible_text(
                                detail,
                                EMPLOYER_SELECTOR,
                                "Не указан",
                                maximum=255,
                            )
                            location = await self._extract_location(detail)
                            if len(location) > 500:
                                raise HHVacancyInvalid(
                                    "HH vacancy location exceeded the safe bound"
                                )
                            salary, _ = await self._extract_salary(detail)
                            work_format = await self._extract_work_format(detail)
                            records.append(
                                VacancyData(
                                    job_id=job_id,
                                    title=title,
                                    url=safe_url,
                                    employer=employer,
                                    salary=salary,
                                    location=location,
                                    description=description,
                                    work_format=work_format,
                                )
                            )
                        except asyncio.CancelledError:
                            raise
                        except (HHCaptchaDetected, HHReauthenticationRequired):
                            raise
                        except Exception as exc:
                            failures.append(
                                self._discovery_failure(
                                    job_id, title, safe_url, exc
                                )
                            )
                        finally:
                            if detail is not None:
                                try:
                                    await detail.close()
                                except Exception:
                                    pass
                    if _page_number == 4:
                        break
                    next_page = search_page.locator(
                        'a[data-qa="pager-next"]'
                    ).first
                    if not await _is_visible(next_page):
                        break
                    await self._pace_request()
                    await next_page.click()
        finally:
            try:
                await search_page.close()
            except Exception:
                pass
        return VacancyDiscoveryBatch(tuple(records), tuple(failures))
    async def collect_vacancies(
        self, send_approval: Callable[[database.VacancyRecord], Awaitable[None]]
    ) -> None:
        """Discover and queue suitable vacancies; this method never opens HH response UI."""
        if self.page is None or self.context is None:
            raise RuntimeError("HH client has not been started")

        await self._redeliver_pending(send_approval)
        await self._collect_search_results(send_approval)

    async def _redeliver_pending(
        self, send_approval: Callable[[database.VacancyRecord], Awaitable[None]]
    ) -> None:
        for record in database.list_pending_vacancies_without_telegram():
            if not filter_store.is_title_relevant(record.title):
                database.mark_discovered_filtered(record.job_id, f"role: {record.title}")
                continue
            await send_approval(record)

    async def _collect_search_results(
        self, send_approval: Callable[[database.VacancyRecord], Awaitable[None]]
    ) -> None:

        filters = filter_store.load_filters()
        # Keep the module-level name patchable for existing tests, while normal
        # runtime reads the Telegram-editable store on every cycle.
        queries = SEARCH_QUERIES if tuple(SEARCH_QUERIES) != _CONFIG_SEARCH_QUERIES else filters["search_queries"]
        for query in queries:
            async with self._page_lock:
                await _goto(self.page, build_search_url(query))
            while True:
                async with self._page_lock:
                    vacancies = await self.page.locator(
                        'a[data-qa="serp-item__title"]'
                    ).all()
                links = []
                for vacancy in vacancies:
                    href = await vacancy.get_attribute("href")
                    title = await vacancy.inner_text()
                    if href:
                        links.append((" ".join(title.split()), href))

                for title, href in links:
                    job_id = _vacancy_id(href)
                    if not job_id or database.is_job_applied(job_id):
                        continue
                    try:
                        await self._collect_vacancy(job_id, title, href, send_approval)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        error_text = f"{type(exc).__name__}: {exc}".lower()
                        if "timeout" not in error_text:
                            raise
                        print(f"Skipping timed-out vacancy {job_id}: {exc}")

                async with self._page_lock:
                    next_page = self.page.locator('a[data-qa="pager-next"]').first
                    if not await _is_visible(next_page):
                        break
                    await next_page.click()

    async def _collect_vacancy(
        self,
        job_id: str,
        title: str,
        url: str,
        send_approval: Callable[[database.VacancyRecord], Awaitable[None]],
    ) -> None:
        detail_page = await self.context.new_page()
        try:
            await _goto(detail_page, url)
            await self._wait_for_description(detail_page, title)
            description = await _visible_text(detail_page, DESCRIPTION_SELECTOR)
            employer = await _visible_text(detail_page, EMPLOYER_SELECTOR, "Не указан")
            location = await self._extract_location(detail_page)
            salary, salary_text = await self._extract_salary(detail_page)
            database.save_discovered_vacancy(
                job_id, title, url, employer, salary_text, location, description
            )
            filters = filter_store.load_filters()
            if not filter_store.is_title_relevant(title, filters):
                database.mark_discovered_filtered(job_id, f"role: {title}")
                return
            if not is_salary_eligible(salary, filters["min_salary_rub"]):
                database.mark_discovered_filtered(job_id, "salary")
                return

            try:
                analysis: VacancyAnalysis = await analyze_vacancy(title, description)
            except AIServiceError as exc:
                database.mark_discovery_failed(job_id, f"AI: {exc}")
                return
            if not analysis.suitable:
                database.mark_discovered_filtered(job_id, f"ai: {analysis.reason}")
                return

            try:
                cover_letter = await generate_cover_letter(title, description)
            except AIServiceError as exc:
                database.mark_discovery_failed(job_id, f"AI: {exc}")
                return
            persisted = database.finalize_discovery(job_id, analysis.reason, cover_letter)
            if persisted:
                record = database.get_vacancy(job_id)
                if record is not None:
                    await send_approval(record)
        finally:
            await detail_page.close()

    async def _response_confirmed(self, page) -> bool:
        for selector in (SUCCESS_SELECTOR, ALREADY_RESPONDED_SELECTOR):
            marker = page.locator(selector).first
            if await _is_visible(marker):
                return True
        return False

    async def _wait_for_response_confirmation(self, page) -> None:
        if await self._response_confirmed(page):
            return
        for selector in (SUCCESS_SELECTOR, ALREADY_RESPONDED_SELECTOR):
            marker = page.locator(selector).first
            try:
                await marker.wait_for(state="visible", timeout=5000)
                return
            except Exception:
                continue
        raise HHSubmissionError("HH did not confirm the application submission")

    async def submit_approved(self, record: database.VacancyRecord) -> None:
        """Submit one already-claimed record and fail closed on every uncertainty."""
        if record is None or record.status != "submitting":
            raise PermissionError("Only an atomically claimed approved vacancy can submit")
        persisted_record = database.get_vacancy(record.job_id)
        if persisted_record is None or persisted_record.status != "submitting":
            raise PermissionError("Vacancy is not currently claimed for submission")
        record = persisted_record
        if self.page is None:
            raise RuntimeError("HH client has not been started")

        try:
            async with self._page_lock:
                await self._submit_in_browser(record)
        except PermissionError:
            raise
        except Exception as exc:
            if "page.goto: connection closed" in str(exc).lower():
                try:
                    await self._restart_browser_session()
                    async with self._page_lock:
                        await self._submit_in_browser(record)
                    return
                except Exception as retry_exc:
                    exc = retry_exc
            error = exc if isinstance(exc, HHSubmissionError) else HHSubmissionError(str(exc))
            database.mark_failed(record.job_id, str(error))
            raise error

    async def _restart_browser_session(self) -> None:
        """Recreate Chromium after a driver disconnect, preserving state.json."""
        await self.stop()
        await self.start()
        if not await self.login_if_needed():
            raise HHSubmissionError("HH session could not be restored after browser restart")

    async def _submit_in_browser(self, record: database.VacancyRecord) -> None:
        await _goto(self.page, record.url)
        await self._wait_for_description(self.page, record.title)
        if await self._response_confirmed(self.page):
            return

        response_link = self.page.locator(RESPONSE_LINK_SELECTOR).first
        if not await _is_visible(response_link):
            raise HHSubmissionError("HH response flow is not available")
        await response_link.click()

        resume_selector = self.page.locator(RESUME_SELECTOR).first
        visible_resume = self.page.locator('[data-qa="resume-title"]:visible').first
        if await _is_visible(visible_resume):
            resume_selector = visible_resume
        if not await _is_visible(resume_selector):
            # HH periodically changes data-qa attributes. In the response
            # dialog the resume picker is still a visible button, while the
            # submit and cover-letter controls have stable visible labels.
            for picker_selector in (
                '[role="dialog"] button:visible',
                '[role="dialog"] [role="button"]:visible',
                '[role="dialog"] [role="combobox"]:visible',
                '[role="dialog"] [aria-haspopup="listbox"]:visible',
                '[data-qa*="vacancy-response"] button:visible',
                '[data-qa*="vacancy-response"] [role="button"]:visible',
            ):
                for candidate in await self.page.locator(picker_selector).all():
                    text = (await _exact_control_text(candidate)).lower()
                    if text and "отклик" not in text and "сопровод" not in text:
                        resume_selector = candidate
                        break
                if await _is_visible(resume_selector):
                    break
        if not await _is_visible(resume_selector):
            raise HHSubmissionError("Configured resume control is not available")
        await resume_selector.click()

        # HH renders the resume menu as a sibling popup, not as a child of the
        # selected resume control.  Prefer the exact visible text globally;
        # this is the same DOM contract used by the visible Chrome flow.
        try:
            configured_resume = self.page.get_by_text(
                TARGET_RESUME_NAME, exact=True
            ).first
        except AttributeError:
            configured_resume = None
        if not await _is_visible(configured_resume):
            configured_resume = await _find_visible_exact_text(
                self.page, '[data-qa="cell-text-content"]', TARGET_RESUME_NAME
            )
        if not await _is_visible(configured_resume):
            candidate_selector = f'text="{TARGET_RESUME_NAME}"'
            resume_dialog = self.page.locator(RESUME_DIALOG_SELECTOR).first
            if await _is_visible(resume_dialog):
                configured_resume = resume_dialog.locator(candidate_selector).first
        if not await _is_visible(configured_resume):
            configured_resume = self.page.locator(
                f'text="{TARGET_RESUME_NAME}"'
            ).first
        if not await _is_visible(configured_resume):
            try:
                print(
                    "Resume option not visible:",
                    self.page.url,
                    await _exact_control_text(resume_selector),
                    await self.page.locator('[data-qa="cell-text-content"]').all_inner_texts(),
                )
            except Exception:
                pass
            raise HHSubmissionError("Configured resume is not available")
        await configured_resume.click()
        if await _exact_control_text(resume_selector) != TARGET_RESUME_NAME:
            raise HHSubmissionError("Configured resume cannot be verified")

        letter_toggle = self.page.locator(LETTER_TOGGLE_SELECTOR).first
        if await _is_visible(letter_toggle):
            await letter_toggle.click()
            textarea = self.page.locator(LETTER_INPUT_SELECTOR).first
        else:
            textarea = self.page.locator("textarea").first
        try:
            await textarea.wait_for(state="visible", timeout=3000)
            await textarea.fill(record.cover_letter)
        except Exception as exc:
            raise HHSubmissionError("Cover-letter field is not available") from exc

        submit = self.page.locator(SUBMIT_SELECTOR).first
        if not await _is_visible(submit):
            raise HHSubmissionError("HH submit button is not available")
        await submit.click()
        await self._wait_for_response_confirmation(self.page)

    async def process_approved(self, job_id: str) -> bool:
        """Atomically claim an approved queue record and submit it at most once."""
        if not database.claim_approved_vacancy(job_id):
            return False
        record = database.get_vacancy(job_id)
        try:
            await self.submit_approved(record)
        except Exception as exc:
            database.mark_failed(job_id, str(exc))
            raise
        database.mark_submitted_with_notification(
            job_id, f"✅ Отклик отправлен: {record.title}"
        )
        return True

    async def reconcile_interrupted_submissions(self) -> None:
        """Resolve a restart-interrupted response without ever clicking submit again."""
        for record in database.list_submitting_vacancies():
            try:
                async with self._page_lock:
                    await _goto(self.page, record.url)
                    await self._wait_for_description(self.page, record.title)
                    confirmed = await self._response_confirmed(self.page)
            except Exception:
                confirmed = False
            if confirmed:
                database.mark_submitted(record.job_id)
            else:
                database.mark_failed(
                    record.job_id, "Interrupted submission requires manual review"
                )

    async def check_chats(self, send_notification_func):
        """Forward unread employer messages without affecting vacancy submission state."""
        await self.page.goto("https://hh.ru/applicant/negotiations")
        chat_cards = await self.page.locator(
            'div[data-qa="negotiations-item"]'
        ).filter(
            has=self.page.locator('span[data-qa="negotiations-item-badge"]')
        ).all()
        for chat_card in chat_cards:
            title_loc = chat_card.locator('a[data-qa="negotiations-item-vacancy-link"]')
            title = await _visible_text(chat_card, 'a[data-qa="negotiations-item-vacancy-link"]', "Неизвестно")
            chat_link = await title_loc.get_attribute("href")
            if not chat_link:
                continue
            chat_page = await self.context.new_page()
            try:
                await chat_page.goto(f"https://hh.ru{chat_link}")
                messages = await chat_page.locator('div[data-qa="chat-message-text"]').all()
                if not messages:
                    continue
                last_msg = await messages[-1].inner_text()
                msg_id = f"{chat_link}_{len(messages)}"
                if not database.is_message_processed(msg_id):
                    database.add_processed_message(msg_id, chat_link, last_msg)
                    await send_notification_func(
                        f"New HH message for {title}: {last_msg}\nhttps://hh.ru{chat_link}"
                    )
            finally:
                await chat_page.close()

    async def stop(self):
        if self._explicit_context:
            # The owner context lifecycle belongs exclusively to SearchService.
            self.page = None
            return
        if self.browser:
            try:
                await self.browser.close()
            except Exception:
                pass
        if self.playwright:
            try:
                await self.playwright.stop()
            except Exception:
                pass
        self.browser = None
        self.playwright = None
        self.context = None
        self.page = None


class HHDiscoveryClient:
    """Capability-narrow facade: the search worker has no submission API."""

    __slots__ = ("__client",)

    def __init__(self, *, context, search_values, request_gate=None):
        self.__client = HHClient(
            context=context,
            search_values=search_values,
            request_gate=request_gate,
        )

    async def discover(self):
        return await self.__client.discover()
