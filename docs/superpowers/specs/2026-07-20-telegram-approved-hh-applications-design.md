# Telegram-approved HH applications

## Goal

Adapt the existing HH.ru agent for Stanislav Gorodilov. The agent must search for relevant Moscow vacancies, prepare a tailored cover letter, and send each vacancy to Telegram for a decision. It must submit an HH.ru application only after Stanislav explicitly presses the approval button for that vacancy.

## Candidate profile

The matching and cover-letter context is based on `CV Gorodilov short.pdf`:

- Stanislav Gorodilov, 18+ years in sales, key-account development, commercial negotiations, cross-functional projects, and field-team management.
- More than 15 years in international FMCG companies: Mars and Royal Canin, with earlier experience at JTI and Pepsi.
- National and federal retail clients, including Lenta, Auchan, Chetyre Lapy, and Zoozavr.
- Joint Business Planning, assortment and shelf management, trade investments, promotions, commercial models, category initiatives, and sales analytics.
- Leadership of annual negotiations, trade-marketing budgets, commercial proposals, business cases, and cross-functional work with Sales, Trade Marketing, Category, Finance, and Supply.
- Evidence to use selectively in letters: more than 40% annual client sales growth during 2023-2025; 3% trade-investment reduction in 2025 while expanding the shelf; more than 150 million rubles annual trade-marketing budget and more than 170 activities per year; management of a regional unit of up to 180 people.
- Target level: senior key-account and commercial leadership roles.
- Russian native; English Intermediate.

The exact HH resume selector text is:

`Старший менеджер по работе с ключевыми клиентами`

## Search scope

Run separate searches for these roles:

1. National KAM
2. Group KAM
3. Head of Key Accounts
4. Commercial Development Manager
5. Руководитель отдела по работе с ключевыми клиентами
6. Старший менеджер по работе с ключевыми клиентами
7. Директор по продажам
8. Заместитель директора по продажам

Use HH search area `1` (Moscow). Do not add a separate Russia-wide or remote-only search in this version. Do not force the existing `noExperience` or `between1And3` experience filters because they conflict with the candidate's senior profile.

## Salary policy

The target minimum is 290,000 RUB.

- Include a vacancy when no salary is published.
- Include a vacancy when its published upper bound is at least 290,000 RUB.
- Exclude a vacancy only when a published upper bound is below 290,000 RUB.
- Treat gross/net and payment-period wording as visible context in the Telegram card; do not invent a conversion when HH does not provide enough structured information.

Salary filtering is a local safeguard after the vacancy is opened. Search results may contain vacancies without salary information.

## Workflow and states

Each vacancy has one durable state in SQLite:

- `discovered`: found but not yet fully evaluated;
- `pending`: suitable, letter generated, Telegram approval message sent;
- `approved`: the authorized Telegram user approved submission;
- `submitted`: HH confirmed that the application action completed;
- `rejected`: the user chose to skip it;
- `filtered`: the vacancy failed relevance or salary rules;
- `failed`: approval or submission could not complete, with an error suitable for retry or diagnosis.

The vacancy ID is the idempotency key. Repeated searches, repeated Telegram callbacks, and process restarts must not create a second application or duplicate approval card.

## Telegram interaction

For every `pending` vacancy, send one card containing:

- vacancy title and employer;
- salary as displayed by HH, or `Зарплата не указана`;
- Moscow location/work-format details when available;
- a short relevance explanation grounded in the candidate profile;
- the generated Russian cover letter;
- a direct HH vacancy link;
- inline buttons `✅ Отправить отклик` and `❌ Пропустить`.

Only callbacks from `TG_USER_ID` are authorized. A callback must be acknowledged immediately. The message buttons and status text must be updated after a decision so the user can see that it was processed.

`❌ Пропустить` changes the state to `rejected` and never opens the response flow.

`✅ Отправить отклик` changes the state to `approved`, queues submission, reopens the vacancy, checks that it is still available, chooses the exact configured resume when a selector is present, fills the stored cover letter, and submits once. On success it changes the state to `submitted` and sends confirmation. On failure it changes the state to `failed` and sends a concise error without claiming success.

## HH browser behavior

On the first run, Chromium is visible because no `state.json` exists. The user signs in manually and presses Enter in the terminal. The session is then stored in `state.json`.

After authentication, the search loop may collect and send pending cards, but it must not submit any application without an approval callback. Subsequent runs may be headless when the saved state is valid.

If the saved HH session is invalid, stop the work loop, remove only the invalid `state.json`, and instruct the user to restart for visible authentication. CAPTCHA handling remains available, but a CAPTCHA must not bypass the approval requirement.

## AI behavior

Replace the existing software-developer prompt, IT exclusions, GitHub/VisionForge claims, and `Евгений` signature. Generated letters must:

- be in Russian;
- be concise and specific to the vacancy;
- use only facts present in the candidate profile;
- select two or three relevant achievements rather than paste every metric into every letter;
- avoid invented technologies, employers, results, salary claims, or language fluency;
- end with `Станислав Городилов`;
- contain only the letter text.

The suitability prompt must target commercial leadership and senior key-account roles rather than software development. Deterministic checks handle salary and duplicate state; the model handles semantic role relevance.

## Error handling and safety

- Missing Telegram credentials, placeholder values, unavailable Ollama, missing Playwright browser, or database migration failure must prevent the production loop from starting.
- A model failure must not produce a generic application automatically. Mark the vacancy `failed`; a later explicit retry may regenerate its analysis and letter.
- Do not mark a vacancy submitted until the post-click page state confirms the HH response action completed.
- If the configured resume cannot be identified where a choice is required, do not submit.
- Database transitions must be atomic enough to prevent two callbacks from submitting the same vacancy concurrently.
- Logs must not print Telegram tokens, HH cookies, or other secrets.
- Preserve `state.json`, `.env`, the SQLite database, and CAPTCHA images outside source control.

## Components to change

- `config.py`: candidate-specific queries, resume title, salary threshold, Moscow area, and profile summary.
- `ai_analyzer.py`: commercial-role suitability and Stanislav-specific cover-letter prompts; no automatic fallback letter.
- `database.py`: durable vacancy queue, decision states, stored letter and vacancy metadata, and guarded transitions.
- `tg_bot.py`: approval/rejection callback handlers and inline buttons restricted to the configured user.
- `hh_client.py`: collection separated from submission, salary extraction, Moscow search parameters, approved-item submission, resume verification, and success confirmation.
- `main.py`: startup validation and concurrent search/submission processing without automatic response clicks.
- Tests: salary decisions, state transitions/idempotency, callback authorization, and confirmation-gated submission behavior.
- `README.md`: candidate-neutral setup and the new approval workflow.

## Verification and acceptance criteria

The change is accepted when all of the following are demonstrated:

1. Static configuration contains the eight approved searches, area `1`, minimum salary 290,000 RUB, and the exact resume title.
2. Unit tests cover salary edge cases: missing salary, maximum below threshold, maximum equal to threshold, and maximum above threshold.
3. Unit tests prove that discovery alone cannot call the HH submission path.
4. Unit tests prove that unauthorized, rejected, repeated, and concurrent callbacks cannot submit.
5. A dry-run or mocked integration check shows a vacancy card with both Telegram buttons and a stored cover letter.
6. First interactive launch opens a visible Chromium window when `state.json` is absent and saves authentication only after manual login.
7. A controlled approved vacancy is submitted once and reflected as `submitted`; a rejected vacancy is never submitted.
8. The original developer profile, VisionForge/GitHub claims, IT-only suitability rules, Saint Petersburg/Russia search modes, and automatic submission behavior are absent from the active workflow.

## Out of scope

- Batch approval of multiple vacancies.
- Multiple Telegram approvers.
- Automatic salary normalization across currencies or non-monthly periods.
- Russia-wide and remote-only search modes.
- Deployment as a persistent operating-system service.
- Automatic replies to employer chat messages.
