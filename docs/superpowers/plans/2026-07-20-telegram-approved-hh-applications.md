# Telegram-approved HH Applications Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a Moscow HH.ru vacancy collector that prepares candidate-specific letters and submits an application exactly once only after Stanislav approves it through Telegram.

**Architecture:** Keep Playwright as the HH adapter and aiogram as the Telegram adapter, but separate discovery from submission through a durable SQLite queue. Put deterministic vacancy and salary rules in a small pure-Python module; let the LLM handle semantic suitability and letter drafting, while guarded database transitions enforce authorization and idempotency.

**Tech Stack:** Python 3.9+, asyncio, Playwright, aiogram 3, aiohttp, SQLite, pytest, pytest-asyncio, local Ollama.

## Global Constraints

- Search only HH area `1` (Moscow) using the eight approved queries.
- Use exact HH resume selector text `Старший менеджер по работе с ключевыми клиентами`.
- Include vacancies with no published salary and vacancies whose published upper bound is at least 290,000 RUB; reject only a published upper bound below 290,000 RUB.
- Never submit an HH response before an authorized Telegram approval.
- Use the vacancy ID as the idempotency key across searches, callbacks, restarts, and concurrent processing.
- Generated letters are Russian, fact-grounded, signed `Станислав Городилов`, and contain no developer, VisionForge, GitHub, or Евгений claims.
- A missing credential, unavailable required service, failed model call, missing resume selection, or unconfirmed HH response must fail closed.
- Never log Telegram tokens or HH cookies.

---

## File map

- Create `vacancy_rules.py`: immutable vacancy metadata and deterministic salary eligibility.
- Create `tests/conftest.py`: isolated temporary SQLite fixture.
- Create `tests/test_vacancy_rules.py`: salary policy tests.
- Create `tests/test_database.py`: queue state and idempotency tests.
- Create `tests/test_ai_analyzer.py`: prompt and fail-closed model tests.
- Create `tests/test_tg_bot.py`: authorization and callback decision tests.
- Create `tests/test_hh_client.py`: search URL and approval-gated submission tests with fakes.
- Create `tests/test_main.py`: startup validation and orchestration tests.
- Modify `config.py`: Stanislav profile, queries, area, salary, and startup settings.
- Modify `database.py`: durable queue records and guarded transitions.
- Modify `ai_analyzer.py`: commercial-role prompts and explicit model errors.
- Modify `tg_bot.py`: pending cards and inline approval/rejection callbacks.
- Modify `hh_client.py`: collect-only search plus separately invoked approved submission.
- Modify `main.py`: validation and concurrent bot/search/submission loops.
- Modify `requirements.txt`: test dependencies.
- Modify `.gitignore`: generated CAPTCHA/PDF-test artifacts and RTF credential-file protection.
- Modify `README.md`: safe setup, approval flow, and first-run instructions.

---

### Task 1: Candidate configuration and deterministic vacancy rules

**Files:**
- Create: `vacancy_rules.py`
- Create: `tests/test_vacancy_rules.py`
- Modify: `config.py:15-45`
- Modify: `requirements.txt`

**Interfaces:**
- Produces: `VacancyData`, `SalaryData`, `is_salary_eligible(salary, minimum_rub) -> bool`, `SEARCH_AREA`, `MIN_SALARY_RUB`, and candidate-specific configuration.
- Consumes: no earlier task interfaces.

- [ ] **Step 1: Add pytest dependencies and write failing salary/configuration tests**

```python
# tests/test_vacancy_rules.py
from config import MIN_SALARY_RUB, SEARCH_AREA, SEARCH_QUERIES, TARGET_RESUME_NAME
from vacancy_rules import SalaryData, is_salary_eligible


def test_candidate_search_configuration():
    assert SEARCH_AREA == 1
    assert MIN_SALARY_RUB == 290_000
    assert TARGET_RESUME_NAME == "Старший менеджер по работе с ключевыми клиентами"
    assert SEARCH_QUERIES == [
        "National KAM", "Group KAM", "Head of Key Accounts",
        "Commercial Development Manager",
        "Руководитель отдела по работе с ключевыми клиентами",
        "Старший менеджер по работе с ключевыми клиентами",
        "Директор по продажам", "Заместитель директора по продажам",
    ]


def test_salary_policy_uses_published_upper_bound():
    assert is_salary_eligible(None, 290_000)
    assert not is_salary_eligible(SalaryData(None, 289_999, "RUR", "до 289 999 ₽"), 290_000)
    assert is_salary_eligible(SalaryData(None, 290_000, "RUR", "до 290 000 ₽"), 290_000)
    assert is_salary_eligible(SalaryData(300_000, None, "RUR", "от 300 000 ₽"), 290_000)
    assert is_salary_eligible(SalaryData(250_000, None, "RUR", "от 250 000 ₽"), 290_000)


def test_unknown_currency_or_period_is_not_invented():
    assert is_salary_eligible(SalaryData(None, 4_000, "USD", "до 4 000 $"), 290_000)
```

Append `pytest` and `pytest-asyncio` to `requirements.txt`.

- [ ] **Step 2: Run the tests and verify the missing module failure**

Run: `python -m pytest tests/test_vacancy_rules.py -v`

Expected: FAIL with `ModuleNotFoundError: No module named 'vacancy_rules'`.

- [ ] **Step 3: Implement candidate configuration and pure salary policy**

```python
# vacancy_rules.py
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class SalaryData:
    lower: Optional[int]
    upper: Optional[int]
    currency: Optional[str]
    display: str


@dataclass(frozen=True)
class VacancyData:
    job_id: str
    title: str
    url: str
    employer: str
    salary: Optional[SalaryData]
    location: str
    description: str


def is_salary_eligible(salary: Optional[SalaryData], minimum_rub: int) -> bool:
    if salary is None or salary.currency not in (None, "RUR", "RUB"):
        return True
    if salary.upper is not None:
        return salary.upper >= minimum_rub
    return True
```

Replace `config.py` search settings with `SEARCH_AREA = 1`, `MIN_SALARY_RUB = 290_000`, the exact eight-query list, exact resume name, and a factual multiline `MY_RESUME_SUMMARY` matching the approved design. Add `SEARCH_INTERVAL_SECONDS = int(os.getenv("SEARCH_INTERVAL_SECONDS", "1800"))`.

- [ ] **Step 4: Run focused tests**

Run: `python -m pytest tests/test_vacancy_rules.py -v`

Expected: 3 passed.

- [ ] **Step 5: Commit**

```bash
git add config.py vacancy_rules.py requirements.txt tests/test_vacancy_rules.py
git commit -m "feat: configure Stanislav vacancy search rules"
```

---

### Task 2: Durable approval queue and guarded transitions

**Files:**
- Create: `tests/conftest.py`
- Create: `tests/test_database.py`
- Modify: `database.py:1-62`

**Interfaces:**
- Consumes: `VacancyData` from `vacancy_rules.py`.
- Produces: `VacancyRecord`, `save_pending_vacancy(...) -> bool`, `save_filtered_vacancy(job_id, title, url, reason) -> bool`, `get_vacancy(job_id) -> Optional[VacancyRecord]`, `record_decision(job_id, decision) -> bool`, `claim_approved_vacancy(job_id) -> bool`, `list_approved_vacancies() -> list[VacancyRecord]`, `set_telegram_message(job_id, chat_id, message_id) -> None`, `mark_submitted(job_id) -> None`, and `mark_failed(job_id, error) -> None`.

- [ ] **Step 1: Write failing queue and concurrency tests**

```python
# tests/conftest.py
import pytest
import database


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    path = tmp_path / "agent.db"
    monkeypatch.setattr(database, "DB_PATH", str(path))
    database.init_db()
    return path
```

```python
# tests/test_database.py
import database


def pending():
    return dict(job_id="42", title="National KAM", url="https://hh.ru/vacancy/42",
                employer="Example", salary_text="Зарплата не указана", location="Москва",
                description="JBP", relevance="Опыт JBP", cover_letter="Письмо")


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
```

- [ ] **Step 2: Run tests and verify missing API failures**

Run: `python -m pytest tests/test_database.py -v`

Expected: FAIL because `save_pending_vacancy` and related functions do not exist.

- [ ] **Step 3: Implement schema migration and atomic transitions**

Add a `vacancies` table with `job_id TEXT PRIMARY KEY`, metadata/letter columns, `status TEXT NOT NULL`, `error TEXT`, `telegram_chat_id TEXT`, `telegram_message_id INTEGER`, and timestamps. Define:

```python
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


def record_decision(job_id: str, decision: str) -> bool:
    if decision not in {"approved", "rejected"}:
        raise ValueError("Unsupported decision")
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "UPDATE vacancies SET status=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE job_id=? AND status='pending'", (decision, job_id)
        )
        return cursor.rowcount == 1


def claim_approved_vacancy(job_id: str) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "UPDATE vacancies SET status='submitting', updated_at=CURRENT_TIMESTAMP "
            "WHERE job_id=? AND status='approved'", (job_id,)
        )
        return cursor.rowcount == 1


def list_approved_vacancies() -> list[VacancyRecord]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        return [VacancyRecord(**dict(row)) for row in conn.execute(
            "SELECT job_id,title,url,employer,salary_text,location,description,relevance,"
            "cover_letter,status,error FROM vacancies WHERE status='approved' ORDER BY created_at"
        )]


def set_telegram_message(job_id: str, chat_id: str, message_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE vacancies SET telegram_chat_id=?, telegram_message_id=? WHERE job_id=? AND status='pending'",
            (chat_id, message_id, job_id),
        )


def mark_submitted(job_id: str) -> None:
    _transition(job_id, "submitting", "submitted", error=None)


def mark_failed(job_id: str, error: str) -> None:
    _transition(job_id, "submitting", "failed", error=error[:1000])
```

Use `INSERT OR IGNORE` for new `pending` rows and for minimal `filtered` rows created by `save_filtered_vacancy`; both make the job ID durable. Keep legacy chat functions temporarily for compatibility; discovery checks the new table rather than `applied_jobs`.

- [ ] **Step 4: Run database tests**

Run: `python -m pytest tests/test_database.py -v`

Expected: 3 passed.

- [ ] **Step 5: Commit**

```bash
git add database.py tests/conftest.py tests/test_database.py
git commit -m "feat: add durable vacancy approval queue"
```

---

### Task 3: Fact-grounded commercial AI analysis

**Files:**
- Create: `tests/test_ai_analyzer.py`
- Modify: `ai_analyzer.py:1-97`

**Interfaces:**
- Consumes: `MY_RESUME_SUMMARY`, `OLLAMA_URL`, and `OLLAMA_MODEL` from `config.py`.
- Produces: `AIServiceError`, `analyze_vacancy(title, description) -> VacancyAnalysis`, and `generate_cover_letter(title, description) -> str`.

- [ ] **Step 1: Write failing prompt and failure tests**

```python
# tests/test_ai_analyzer.py
import pytest
import ai_analyzer


def test_cover_letter_prompt_has_correct_identity():
    prompt = ai_analyzer.build_cover_letter_prompt("National KAM", "JBP и сети")
    assert "Станислав Городилов" in prompt
    assert "VisionForge" not in prompt
    assert "Евгений" not in prompt
    assert "не придумывай" in prompt.lower()


def test_analysis_prompt_targets_commercial_leadership():
    prompt = ai_analyzer.build_analysis_prompt("Директор по продажам", "FMCG")
    assert "ключев" in prompt.lower()
    assert "commercial" in prompt.lower()
    assert "написанием кода" not in prompt.lower()


@pytest.mark.asyncio
async def test_model_failure_raises_instead_of_creating_fallback(monkeypatch):
    async def fail(*args, **kwargs):
        raise OSError("offline")
    monkeypatch.setattr(ai_analyzer, "_call_ollama", fail)
    with pytest.raises(ai_analyzer.AIServiceError):
        await ai_analyzer.generate_cover_letter("National KAM", "JBP")
```

- [ ] **Step 2: Run tests and verify missing builder failures**

Run: `python -m pytest tests/test_ai_analyzer.py -v`

Expected: FAIL because prompt builders and `AIServiceError` do not exist.

- [ ] **Step 3: Implement strict prompts and structured analysis**

```python
@dataclass(frozen=True)
class VacancyAnalysis:
    suitable: bool
    reason: str


class AIServiceError(RuntimeError):
    pass


async def analyze_vacancy(title: str, description: str) -> VacancyAnalysis:
    raw = await _call_ollama(build_analysis_prompt(title, description))
    try:
        data = json.loads(raw)
        return VacancyAnalysis(bool(data["suitable"]), str(data["reason"]).strip())
    except (ValueError, KeyError, TypeError) as exc:
        raise AIServiceError("Некорректный ответ модели при анализе вакансии") from exc
```

`build_analysis_prompt` requires JSON with `suitable` and `reason`, targets senior key-account/commercial leadership, and rejects unrelated industries/functions only when experience is not transferable. `build_cover_letter_prompt` selects two or three relevant facts, prohibits invention, requires Russian, and signs `Станислав Городилов`. `_call_ollama` uses `aiohttp.ClientTimeout(total=30)`, raises on non-2xx, and converts all transport/empty-response failures to `AIServiceError`. Remove the generic fallback letter and quote-stripping that corrupts punctuation.

- [ ] **Step 4: Run AI unit tests**

Run: `python -m pytest tests/test_ai_analyzer.py -v`

Expected: 3 passed.

- [ ] **Step 5: Commit**

```bash
git add ai_analyzer.py tests/test_ai_analyzer.py
git commit -m "feat: tailor vacancy analysis to commercial leadership"
```

---

### Task 4: Telegram cards and authorized decisions

**Files:**
- Create: `tests/test_tg_bot.py`
- Modify: `tg_bot.py:1-64`

**Interfaces:**
- Consumes: `VacancyRecord`, `record_decision`, and `set_telegram_message` from `database.py`.
- Produces: `build_vacancy_card(record) -> tuple[str, InlineKeyboardMarkup]`, `send_vacancy_for_approval(record)`, and callback data `vacancy:approve:<job_id>` / `vacancy:reject:<job_id>`.

- [ ] **Step 1: Write failing card and callback tests**

```python
# tests/test_tg_bot.py
from types import SimpleNamespace
import pytest
import database
import tg_bot


def test_card_contains_decision_buttons(isolated_db):
    database.save_pending_vacancy(job_id="42", title="National KAM", url="https://hh.ru/vacancy/42",
        employer="Example", salary_text="Зарплата не указана", location="Москва",
        description="JBP", relevance="Релевантный опыт JBP", cover_letter="Письмо")
    text, markup = tg_bot.build_vacancy_card(database.get_vacancy("42"))
    assert "National KAM" in text
    assert [b.callback_data for b in markup.inline_keyboard[0]] == [
        "vacancy:approve:42", "vacancy:reject:42"]


@pytest.mark.asyncio
async def test_unauthorized_callback_cannot_decide(isolated_db, monkeypatch):
    database.save_pending_vacancy(job_id="42", title="National KAM", url="u", employer="e",
        salary_text="s", location="Москва", description="d", relevance="r", cover_letter="l")
    callback = SimpleNamespace(from_user=SimpleNamespace(id=999), data="vacancy:approve:42",
        answer=lambda *a, **k: _done())
    await tg_bot.handle_vacancy_decision(callback)
    assert database.get_vacancy("42").status == "pending"
```

Define `_done()` in the test as an async no-op. Add an authorized approval test asserting `approved`, and a repeated callback test asserting no state change.

- [ ] **Step 2: Run tests and verify missing callback API failures**

Run: `python -m pytest tests/test_tg_bot.py -v`

Expected: FAIL because `build_vacancy_card` and the callback handler do not exist.

- [ ] **Step 3: Implement escaped cards, buttons, and guarded callbacks**

```python
def approval_keyboard(job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[                  
        InlineKeyboardButton(text="✅ Отправить отклик", callback_data=f"vacancy:approve:{job_id}"),
        InlineKeyboardButton(text="❌ Пропустить", callback_data=f"vacancy:reject:{job_id}"),
    ]])


@dp.callback_query(F.data.startswith("vacancy:"))
async def handle_vacancy_decision(callback: CallbackQuery):
    if str(callback.from_user.id) != str(TG_USER_ID):
        await callback.answer("Нет доступа", show_alert=True)
        return
    _, action, job_id = callback.data.split(":", 2)
    decision = {"approve": "approved", "reject": "rejected"}.get(action)
    if decision is None or not database.record_decision(job_id, decision):
        await callback.answer("Решение уже обработано", show_alert=True)
        return
    await callback.answer("Отклик поставлен в очередь" if decision == "approved" else "Вакансия пропущена")
    await callback.message.edit_reply_markup(reply_markup=None)
```

Escape every HH/AI string with `html.escape`; keep Telegram messages under 4096 characters by sending the card and cover letter as separate messages when necessary. Store Telegram chat/message identifiers after successful send.

- [ ] **Step 4: Run Telegram tests**

Run: `python -m pytest tests/test_tg_bot.py -v`

Expected: all tests pass.

- [ ] **Step 5: Commit**

```bash
git add tg_bot.py tests/test_tg_bot.py
git commit -m "feat: add Telegram vacancy approval controls"
```

---

### Task 5: Separate HH discovery from approved submission

**Files:**
- Create: `tests/test_hh_client.py`
- Modify: `hh_client.py:1-331`

**Interfaces:**
- Consumes: configuration from Task 1, queue from Task 2, analysis from Task 3, and `send_vacancy_for_approval` callback from Task 4.
- Produces: `build_search_url(query) -> str`, `HHClient.collect_vacancies(send_approval)`, `HHClient.submit_approved(record) -> None`, and `HHSubmissionError`.

- [ ] **Step 1: Write failing URL and approval-gate tests**

```python
# tests/test_hh_client.py
import pytest
import database
from hh_client import HHClient, build_search_url


def test_search_url_is_moscow_without_junior_experience_filters():
    url = build_search_url("National KAM")
    assert "area=1" in url
    assert "experience=" not in url
    assert "text=National+KAM" in url


@pytest.mark.asyncio
async def test_nonapproved_record_cannot_submit(isolated_db):
    database.save_pending_vacancy(job_id="42", title="National KAM", url="u", employer="e",
        salary_text="s", location="Москва", description="d", relevance="r", cover_letter="l")
    client = HHClient()
    with pytest.raises(PermissionError):
        await client.submit_approved(database.get_vacancy("42"))
```

Add fake-Page tests proving collection calls `save_pending_vacancy` and `send_approval` but never locates or clicks `vacancy-response-submit`. Add a submission fake that exposes the configured resume, textarea, submit button, and a post-click success marker; assert one click and `submitted`. Add variants for missing resume and absent success marker asserting `failed`.

- [ ] **Step 2: Run tests and verify missing separated methods**

Run: `python -m pytest tests/test_hh_client.py -v`

Expected: FAIL because `build_search_url`, `collect_vacancies`, and `submit_approved` do not exist.

- [ ] **Step 3: Implement URL construction, metadata parsing, and collect-only flow**

```python
def build_search_url(query: str) -> str:
    params = urlencode({"text": query, "order_by": "publication_time", "area": SEARCH_AREA})
    return f"https://hh.ru/search/vacancy?{params}"


async def collect_vacancies(self, send_approval):
    for query in SEARCH_QUERIES:
        await self.page.goto(build_search_url(query))
        # Extract stable links, open each unseen vacancy, parse metadata,
        # apply is_salary_eligible and analyze_vacancy, generate the letter,
        # persist pending first, then call send_approval exactly once.
```

Implement explicit selectors for vacancy description, employer, salary, and location with safe fallbacks. Parse structured salary values when HH exposes them; preserve display text. Store salary/AI exclusions through `save_filtered_vacancy` so they are not repeatedly analyzed. Replace `search_and_apply`; discovery must contain no response-button selector or submit click.

- [ ] **Step 4: Implement fail-closed approved submission**

`submit_approved` must accept only a record already atomically claimed into `submitting`. It opens the stored URL, confirms the vacancy exists, opens the response flow, verifies the exact configured resume wherever a selector is shown, fills the stored letter, clicks one visible submit button, and waits for an HH success marker or already-responded state. Only then call `mark_submitted`; otherwise call `mark_failed` and raise `HHSubmissionError`.

```python
async def process_approved(self, job_id: str) -> bool:
    if not database.claim_approved_vacancy(job_id):
        return False
    record = database.get_vacancy(job_id)
    try:
        await self.submit_approved(record)
    except Exception as exc:
        database.mark_failed(job_id, str(exc))
        raise
    database.mark_submitted(job_id)
    return True
```

- [ ] **Step 5: Run HH adapter tests**

Run: `python -m pytest tests/test_hh_client.py -v`

Expected: all tests pass, including zero submit clicks during discovery and one click after approval.

- [ ] **Step 6: Commit**

```bash
git add hh_client.py tests/test_hh_client.py
git commit -m "feat: gate HH submissions on Telegram approval"
```

---

### Task 6: Safe orchestration, documentation, and end-to-end verification

**Files:**
- Create: `tests/test_main.py`
- Modify: `main.py:1-51`
- Modify: `.gitignore`
- Modify: `README.md`

**Interfaces:**
- Consumes: `HHClient.collect_vacancies`, `HHClient.process_approved`, `database.list_approved_vacancies`, `tg_bot.start_bot`, and `tg_bot.send_vacancy_for_approval`.
- Produces: `validate_startup()`, `search_loop(client)`, `submission_loop(client)`, and the production `main()` entrypoint.

- [ ] **Step 1: Write failing startup and orchestration tests**

```python
# tests/test_main.py
import pytest
import main


def test_placeholder_telegram_configuration_is_rejected(monkeypatch):
    monkeypatch.setattr(main, "TG_BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
    monkeypatch.setattr(main, "TG_USER_ID", "YOUR_USER_ID_HERE")
    with pytest.raises(RuntimeError, match="Telegram"):
        main.validate_startup()


@pytest.mark.asyncio
async def test_search_loop_only_collects(monkeypatch):
    calls = []
    class Client:
        async def collect_vacancies(self, callback): calls.append("collect")
    async def stop_after_first(_): raise asyncio.CancelledError
    monkeypatch.setattr(main.asyncio, "sleep", stop_after_first)
    with pytest.raises(asyncio.CancelledError):
        await main.search_loop(Client())
    assert calls == ["collect"]
```

Add a submission-loop test with an approved queue record and a fake client asserting `process_approved(job_id)` is called; add a pending-record test asserting it is not called.

- [ ] **Step 2: Run tests and verify missing validation/orchestration failures**

Run: `python -m pytest tests/test_main.py -v`

Expected: FAIL because `validate_startup`, `search_loop`, and `submission_loop` do not exist.

- [ ] **Step 3: Implement fail-fast validation and independent loops**

```python
def validate_startup() -> None:
    if not TG_BOT_TOKEN or TG_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        raise RuntimeError("Telegram bot token is not configured")
    if not str(TG_USER_ID).isdigit():
        raise RuntimeError("Telegram user ID is not configured")


async def search_loop(client: HHClient):
    while True:
        await client.collect_vacancies(send_vacancy_for_approval)
        await asyncio.sleep(SEARCH_INTERVAL_SECONDS)


async def submission_loop(client: HHClient):
    while True:
        for record in database.list_approved_vacancies():
            try:
                await client.process_approved(record.job_id)
                await send_notification(f"✅ Отклик отправлен: {html.escape(record.title)}")
            except Exception as exc:
                await send_notification(f"❌ Не удалось отправить отклик: {html.escape(record.title)}")
        await asyncio.sleep(2)
```

Initialize the database and browser before starting bot/search/submission tasks. Retain first-run visible authentication and session persistence. Remove automatic employer-chat checking from this version because it is out of scope. Ensure all tasks cancel and the browser/bot session closes on shutdown.

- [ ] **Step 4: Protect generated and secret-bearing files and update README**

Add `.env.rtf`, `captcha.png`, and `tmp/` to `.gitignore`. Explain that secrets belong in a plain `.env` (not RTF), list the exact first-run login flow, document Moscow and 290,000 RUB rules, explain Telegram buttons/statuses, warn that automated HH usage may violate platform terms, and state that a confirmation click is required for every response.

- [ ] **Step 5: Run the complete automated verification**

Run: `python -m pytest -v`

Expected: all tests pass.

Run: `python -m compileall -q config.py vacancy_rules.py database.py ai_analyzer.py tg_bot.py hh_client.py main.py`

Expected: exit code 0 and no output.

Run: `rg -n "VisionForge|fikstt2|Евгений|Backend-разработчик|area=2|area=113|vacancy-response-submit" config.py ai_analyzer.py main.py`

Expected: no matches. The submit selector may exist only inside the explicitly approved submission method in `hh_client.py`.

- [ ] **Step 6: Run a mocked approval demonstration**

Run: `python -m pytest tests/test_tg_bot.py tests/test_hh_client.py -v`

Expected: a pending card contains both buttons; rejected/unauthorized/repeated callbacks submit zero times; one approved callback causes exactly one confirmed submit.

- [ ] **Step 7: Commit**

```bash
git add main.py .gitignore README.md tests/test_main.py
git commit -m "docs: document safe HH approval workflow"
```

---

## Manual production gate

After every automated test passes, inspect only whether `.env` exists and contains non-placeholder variable names without printing their values. Verify Ollama and Chromium availability. Then run `python main.py` interactively: complete HH login in the visible browser, press Enter, and confirm that the first suitable vacancy is sent to Telegram without an HH response. Use a deliberately selected vacancy for one manual approval, verify a single HH application and `submitted` database state, and leave all other vacancies pending or rejected. Do not perform this gate until the user is present for HH authorization and explicitly approves the controlled real submission.
