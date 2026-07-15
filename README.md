
# Leads Scraper — Google Sheets triggered (FastAPI)

A FastAPI service that watches an **input Google Sheet**, scrapes Google Maps for
each triggered row, enriches emails / decision-maker / socials from business
websites, and UPSERTs each lead into a **Postgres `lead_bank`** the instant it is
finalized. No n8n, no queue, no external services — one FastAPI process with a
background poller. Mirroring to an output Google Sheet is optional
(`WRITE_TO_SHEET`).

## How it works......

```
Input sheet (poll every N sec)          <- trigger, unchanged
   -> row has trigger=TRUE and status not running/done
   -> build queries from keyword + area + zip_codes
   -> Maps scrape (sequential, one browser)      <- Phase 1
        -> each business -> enrichment pool (concurrent)   <- Phase 2
             -> as each crawl completes: finalize -> UPSERT into lead_bank
                (dedup by DB UNIQUE(dedup_key); `found` counter ticks live)
   -> mark input row "done" (with lead count)
```

Leads are persisted **one at a time, as they finalize** — a crash mid-job never
loses what was already scraped, and dedup is enforced by the database rather than
by pre-reading rows. Re-scraping a business enriches missing fields (prefer
non-empty) instead of inserting a duplicate.

## Lead bank (Postgres)

Set `DATABASE_URL` to a Postgres instance. The `lead_bank` table is created on
first run (`CREATE TABLE IF NOT EXISTS`), keyed by a UNIQUE `dedup_key`
(website domain -> phone -> name+address, in that order). `scraped_at` is the
first-seen time; `updated_at` bumps on every re-scrape.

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
| POST   | `/sync`    | Append `lead_bank` rows missing from the output sheet (new rows only) -> `{"appended": N}`. |

### Optional: instant trigger via Apps Script

Instead of waiting for the poll interval, add this to the input sheet
(Extensions -> Apps Script) so ticking `trigger` fires instantly:

```javascript
function onEdit(e) {
  // fire only when the trigger column is edited
  UrlFetchApp.fetch("http://YOUR_SERVER:8000/trigger", { method: "post" });
}
```

### Optional: "Sync DB → Sheet" button via Apps Script

Add a drawing/button on the output sheet and assign it this one-liner (Extensions
-> Apps Script) to append any `lead_bank` rows missing from the sheet on click:

```javascript
function syncFromDb() { UrlFetchApp.fetch("http://YOUR_SERVER:8000/sync", { method: "post" }); }
```

## Notes

- Runs `--workers 1` on purpose: the poller and its in-memory state live in one
  process. Don't scale workers without adding a real queue.
- The scraper's outbound IP is whatever host runs this — Google may block a
  datacenter IP under load. Handle egress (residential/proxy) as you see fit;
  no app code depends on it.
- `SLOW_MODE=true` adds bigger random delays to reduce block risk.

```
docker build -t leads-scraper .
docker run -d --name leads-scraper --env-file .env -e PORT=8000 -p 8002:8000 -v "${PWD}\service_account.json:/app/service_account.json:ro" leads-scraper
=======
# lead-scraper



## Getting started

To make it easy for you to get started with GitLab, here's a list of recommended next steps.

Already a pro? Just edit this README.md and make it your own. Want to make it easy? [Use the template at the bottom](#editing-this-readme)!

## Add your files

- [ ] [Create](https://docs.gitlab.com/ee/user/project/repository/web_editor.html#create-a-file) or [upload](https://docs.gitlab.com/ee/user/project/repository/web_editor.html#upload-a-file) files
- [ ] [Add files using the command line](https://docs.gitlab.com/ee/gitlab-basics/add-file.html#add-a-file-using-the-command-line) or push an existing Git repository with the following command:

```
cd existing_repo
git remote add origin https://gitlab.ibos.io/ai/lead-scraper.git
git branch -M main
git push -uf origin main
```

## Integrate with your tools

- [ ] [Set up project integrations](https://gitlab.ibos.io/ai/lead-scraper/-/settings/integrations)

## Collaborate with your team

- [ ] [Invite team members and collaborators](https://docs.gitlab.com/ee/user/project/members/)
- [ ] [Create a new merge request](https://docs.gitlab.com/ee/user/project/merge_requests/creating_merge_requests.html)
- [ ] [Automatically close issues from merge requests](https://docs.gitlab.com/ee/user/project/issues/managing_issues.html#closing-issues-automatically)
- [ ] [Enable merge request approvals](https://docs.gitlab.com/ee/user/project/merge_requests/approvals/)
- [ ] [Set auto-merge](https://docs.gitlab.com/ee/user/project/merge_requests/merge_when_pipeline_succeeds.html)

## Test and Deploy

Use the built-in continuous integration in GitLab.

- [ ] [Get started with GitLab CI/CD](https://docs.gitlab.com/ee/ci/quick_start/index.html)
- [ ] [Analyze your code for known vulnerabilities with Static Application Security Testing(SAST)](https://docs.gitlab.com/ee/user/application_security/sast/)
- [ ] [Deploy to Kubernetes, Amazon EC2, or Amazon ECS using Auto Deploy](https://docs.gitlab.com/ee/topics/autodevops/requirements.html)
- [ ] [Use pull-based deployments for improved Kubernetes management](https://docs.gitlab.com/ee/user/clusters/agent/)
- [ ] [Set up protected environments](https://docs.gitlab.com/ee/ci/environments/protected_environments.html)

***

# Editing this README

When you're ready to make this README your own, just edit this file and use the handy template below (or feel free to structure it however you want - this is just a starting point!). Thank you to [makeareadme.com](https://www.makeareadme.com/) for this template.

## Suggestions for a good README
Every project is different, so consider which of these sections apply to yours. The sections used in the template are suggestions for most open source projects. Also keep in mind that while a README can be too long and detailed, too long is better than too short. If you think your README is too long, consider utilizing another form of documentation rather than cutting out information.

## Name
Choose a self-explaining name for your project.

## Description
Let people know what your project can do specifically. Provide context and add a link to any reference visitors might be unfamiliar with. A list of Features or a Background subsection can also be added here. If there are alternatives to your project, this is a good place to list differentiating factors.

## Badges
On some READMEs, you may see small images that convey metadata, such as whether or not all the tests are passing for the project. You can use Shields to add some to your README. Many services also have instructions for adding a badge.

## Visuals
Depending on what you are making, it can be a good idea to include screenshots or even a video (you'll frequently see GIFs rather than actual videos). Tools like ttygif can help, but check out Asciinema for a more sophisticated method.

## Installation
Within a particular ecosystem, there may be a common way of installing things, such as using Yarn, NuGet, or Homebrew. However, consider the possibility that whoever is reading your README is a novice and would like more guidance. Listing specific steps helps remove ambiguity and gets people to using your project as quickly as possible. If it only runs in a specific context like a particular programming language version or operating system or has dependencies that have to be installed manually, also add a Requirements subsection.

## Usage
Use examples liberally, and show the expected output if you can. It's helpful to have inline the smallest example of usage that you can demonstrate, while providing links to more sophisticated examples if they are too long to reasonably include in the README.

## Support
Tell people where they can go to for help. It can be any combination of an issue tracker, a chat room, an email address, etc.

## Roadmap
If you have ideas for releases in the future, it is a good idea to list them in the README.

## Contributing
State if you are open to contributions and what your requirements are for accepting them.

For people who want to make changes to your project, it's helpful to have some documentation on how to get started. Perhaps there is a script that they should run or some environment variables that they need to set. Make these steps explicit. These instructions could also be useful to your future self.

You can also document commands to lint the code or run tests. These steps help to ensure high code quality and reduce the likelihood that the changes inadvertently break something. Having instructions for running tests is especially helpful if it requires external setup, such as starting a Selenium server for testing in a browser.

## Authors and acknowledgment
Show your appreciation to those who have contributed to the project.

## License
For open source projects, say how it is licensed.

## Project status
If you have run out of energy or time for your project, put a note at the top of the README saying that development has slowed down or stopped completely. Someone may choose to fork your project or volunteer to step in as a maintainer or owner, allowing your project to keep going. You can also make an explicit request for maintainers.

