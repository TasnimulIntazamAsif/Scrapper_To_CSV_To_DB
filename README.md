# Leads Scraper — Google Sheets triggered (FastAPI)

A FastAPI service that watches an **input Google Sheet**, scrapes Google Maps for
each triggered row, enriches emails / decision-maker / socials from business
websites, and appends the results to an **output Google Sheet**. No n8n, no
queue, no external services — one FastAPI process with a background poller.

## How it works

```
Input sheet (poll every N sec)
   -> row has trigger=TRUE and status not running/done
   -> build queries from keyword + area + zip_codes
   -> scrape Google Maps + crawl websites (Playwright)
   -> de-dup against output sheet
   -> append new leads to output sheet
   -> mark input row "done" (with lead count)
```

## Sheet layout

### Input sheet (tab name = `INPUT_TAB`)

Header row 1 (names are case-insensitive, any order). Only `keyword`, `area`,
`trigger`, `status` are required; the rest are written back by the service.

| keyword  | area          | zip_codes  | trigger | status | job_id | result_count | error | updated_at |
|----------|---------------|------------|---------|--------|--------|--------------|-------|------------|
| Pet shop | Uttara, Dhaka | 1230, 1231 | TRUE    |        |        |              |       |            |

- `trigger`: TRUE / yes / 1 / a ticked checkbox = the row is eligible.
- `status`: leave blank; the service sets `running` -> `done` / `error`.
- One row fans out to one query per zip code (or a single query if no zips).

### Output sheet (tab name = `OUTPUT_TAB`)

Auto-created with this header if missing; one row per lead:

`name, contact_name, contact_title, phone, phone_intl, whatsapp, email, emails,
website, facebook, instagram, linkedin, rating, reviews, category, address,
source_query, scraped_at`

## Setup

1. **Service account** — Google Cloud Console -> create a service account ->
   create a JSON key -> save it as `service_account.json` in this folder.
   Enable the **Google Sheets API** for the project.
2. **Share the sheets** — open `service_account.json`, copy `client_email`,
   and share BOTH sheets with that email as **Editor**.
3. **Config** — `cp .env.example .env` and fill in the sheet IDs.
4. **Install**
   ```bash
   python -m venv venv && source venv/bin/activate
   pip install -r requirements.txt
   python -m playwright install chromium
   ```
5. **Run**
   ```bash
   python main.py        # or: uvicorn main:app --workers 1
   ```

The poller starts automatically. Tick `trigger` on a row and within
`POLL_INTERVAL` seconds it starts; the output sheet fills and the row flips to
`done`.

## Endpoints

| Method | Path       | Purpose                                                        |
|--------|------------|----------------------------------------------------------------|
| GET    | `/status`  | Current job state, last run, last error, processed count.      |
| POST   | `/trigger` | Force an immediate scan now (call from Apps Script `onEdit`).   |
| POST   | `/scrape`  | Ad-hoc scrape `{keyword, area, zip_codes}` -> output sheet.     |

### Optional: instant trigger via Apps Script

Instead of waiting for the poll interval, add this to the input sheet
(Extensions -> Apps Script) so ticking `trigger` fires instantly:

```javascript
function onEdit(e) {
  // fire only when the trigger column is edited
  UrlFetchApp.fetch("http://YOUR_SERVER:8000/trigger", { method: "post" });
}
```

## Notes

- Runs `--workers 1` on purpose: the poller and its in-memory state live in one
  process. Don't scale workers without adding a real queue.
- The scraper's outbound IP is whatever host runs this — Google may block a
  datacenter IP under load. Handle egress (residential/proxy) as you see fit;
  no app code depends on it.
- `SLOW_MODE=true` adds bigger random delays to reduce block risk.
```
