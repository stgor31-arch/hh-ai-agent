# HH.ru AI Agent — approval-only workflow

The repository now contains two explicitly selected runtimes:

- `APP_MODE=legacy python main.py` keeps the original single-owner workflow as
  a temporary pilot rollback path.
- `APP_MODE=multi_user python main.py` starts the tenant-isolated Telegram
  service. Production should use the separate Compose API/bot/worker commands.

Do not remove the legacy modules until two successful pilot weeks and a
separately approved cleanup. See [the pilot runbook](docs/pilot-runbook.md) for
migration, acceptance and rollback gates.

This project finds suitable HH.ru vacancies, prepares a cover letter with a
local Ollama model, and sends a review card to one Telegram account. It never
submits an HH.ru response automatically: every response needs a separate click
on the Telegram approval button.

> Automated use of HH.ru may violate the platform's terms. Use this project
> only at your own risk and review every vacancy and cover letter before
> approving it.

## Requirements

- Python 3.9 or newer
- [Ollama](https://ollama.com/) with the configured local model (default:
  `llama3`)
- Chromium installed for Playwright
- A Telegram bot token and the numeric Telegram user ID of the sole reviewer

Install dependencies and Chromium:

```bash
pip install -r requirements.txt
playwright install chromium
```

## Configuration

Create a **plain-text** `.env` file in the project root. Do not use Rich Text:
`.env.rtf` is ignored and is not read by the application.

```ini
TG_BOT_TOKEN="token from BotFather"
TG_USER_ID="your numeric Telegram user ID"
OLLAMA_URL="http://localhost:11434/api/generate"
OLLAMA_MODEL="llama3"
SEARCH_INTERVAL_SECONDS="1800"
```

Keep `.env`, `state.json`, CAPTCHA images, and generated databases out of
version control. The application rejects missing placeholder Telegram settings
or a non-numeric user ID before opening the HH.ru browser.

Edit `config.py` to set the exact HH.ru resume name, resume summary, and search
queries. The supplied search rules are intentionally limited to Moscow
(`SEARCH_AREA = 1`) and vacancies with a stated RUB/RUR upper salary of at least
290,000 RUB (`MIN_SALARY_RUB = 290_000`). The threshold is applied only where
HH explicitly gives a RUB/RUR upper bound; foreign, unknown, or missing salary
currency/period is left for manual review rather than converted or rejected.

## First run and login

1. Start the application with `python main.py`.
2. On the first run, Chromium opens visibly. Log in to HH.ru yourself,
   including any SMS or email confirmation.
3. Return to the terminal and press Enter only after the HH.ru account is
   fully signed in.
4. The session is saved to local `state.json`; later starts reuse it and run
   Chromium headlessly. If the session becomes invalid, remove no credentials
   manually: the application reports that sign-in must be repeated and opens a
   new visible login on the following run.

## Telegram review flow

For every suitable vacancy, the bot sends a card with title, employer, salary,
location, an excerpt, relevance explanation, link, and generated cover letter.
The card has two buttons:

- **✅ Отправить отклик** — changes the vacancy to `approved` and puts exactly
  that record into the submission queue.
- **❌ Пропустить** — changes it to `rejected`; no HH.ru response is sent.

After a decision, the card displays **Одобрено** or **Пропущено** and its
buttons are removed. Repeated, malformed, or unauthorized callbacks do
nothing. The application then claims each approved record atomically, submits
it once through HH.ru, verifies the HH.ru confirmation, and marks it
`submitted`; a failed confirmed submission is marked `failed`. A Telegram
notification reports the final outcome. Pending vacancies remain pending until
you explicitly choose a button.

The current version does not read or forward employer chats. It only discovers
vacancies and processes your explicit approval queue.

## Run and stop

```bash
python main.py
```

Use `Ctrl+C` to stop. The application cancels the Telegram, search, and
submission tasks and closes the browser and Telegram HTTP session.

## Tests

```bash
python -m pytest -v
python -m compileall -q config.py vacancy_rules.py database.py ai_analyzer.py tg_bot.py hh_client.py main.py
```

## Legacy migration

The migration is read-only by default and never creates a missing SQLite file:

```bash
python -m app.migrate_legacy --sqlite ./agent.db --owner-telegram-id 127956843
```

Before `--apply`, create and verify both SQLite and PostgreSQL backups. The live
command requires their explicit evidence and imports legacy settings as an
inactive version-1 profile. HH must be reconnected and the real resume reviewed
before the profile is activated. Terminal `submitted` and `rejected` vacancies
remain terminal; an interrupted `submitting` record becomes a terminal failure
and is never silently requeued.
