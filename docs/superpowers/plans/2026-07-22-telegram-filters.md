# Telegram Filters Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Make vacancy filters inspectable and editable from Telegram, and block obviously irrelevant job titles before AI analysis.

**Architecture:** Add a small JSON-backed filter store with validated defaults. `hh_client` reads the store for every search and applies a deterministic title gate before salary/AI processing. `tg_bot` exposes owner-only `/filters` and callback/text handlers for edits.

**Tech Stack:** Python, aiogram, sqlite3, JSON, pytest.

## Global Constraints

- Never send an HH response automatically; `HH_SUBMISSIONS_ENABLED` remains off by default.
- Never expose Telegram credentials in messages or logs.
- Reject irrelevant titles deterministically before calling AI.

### Task 1: Filter store and title gate

**Files:** Create `filter_store.py`; modify `hh_client.py`; test `tests/test_filter_store.py`, `tests/test_hh_client.py`.

- [ ] Write failing tests for defaults, persistence, invalid edits, and titles containing `электрик`/`маркетолог` being rejected while `директор по продажам` is accepted.
- [ ] Run the focused tests and observe failure.
- [ ] Implement validated JSON storage, default queries/salary/allow-deny markers, and `is_title_relevant`.
- [ ] Read filter values at search time and mark rejected discoveries as `filtered` with reason `role: title`.
- [ ] Run focused tests and then the full suite.

### Task 2: Telegram filter controls

**Files:** Modify `tg_bot.py`; test `tests/test_tg_bot.py`.

- [ ] Add owner-only `/filters` rendering current values and inline actions.
- [ ] Add callback handlers for reset/remove query and a guarded text-input state for add query/set salary.
- [ ] Add tests for access control and rendering of active values.
- [ ] Run Telegram tests and full suite.

### Task 3: Runtime verification

**Files:** No source changes.

- [ ] Start the safe agent with submissions disabled.
- [ ] Request `/filters` and verify the displayed configuration.
- [ ] Confirm a search cycle records irrelevant titles as `filtered` and sends no approval card.

