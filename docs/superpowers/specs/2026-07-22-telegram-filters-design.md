# Telegram filter control design

The bot will expose `/filters` to the configured owner. It will show the active
search queries, minimum monthly salary, allowed role markers, and blocked title
markers. Inline buttons will support adding/removing search queries, changing
the minimum salary, and restoring defaults. Changes are stored in a local
`filters.json` beside the database and are read on each search cycle, so no
restart is required.

Vacancies pass a deterministic title gate before AI analysis: a title must
contain an allowed commercial/sales marker and must not contain a blocked
marker such as electrician or marketing. Existing salary and AI checks remain
unchanged. Only `TG_USER_ID` can view or edit filters; submissions remain
disabled until explicitly enabled in the environment.

