"""
FastAPI app — no n8n, no external queue.

A single background thread polls the INPUT Google Sheet on an interval. For any
row where `trigger` is truthy and `status` is not running/done, it:
    1. marks the row "running"
    2. builds queries from keyword + area + zip_codes
    3. scrapes Google Maps (Playwright) + enriches emails/socials
    4. de-duplicates against what's already in the OUTPUT sheet
    5. appends new leads to the OUTPUT sheet
    6. marks the row "done" (with a lead count), or "error"

Endpoints:
    GET  /            -> health + current job state
    GET  /status      -> same as above (json)
    POST /trigger     -> force an immediate scan now (e.g. from Apps Script onEdit)
    POST /scrape      -> ad-hoc scrape without the sheet trigger (writes to output sheet)
"""

import time
import uuid
import threading
import traceback
from datetime import datetime

from fastapi import FastAPI
from pydantic import BaseModel

from config import settings
from scraper import scrape_queries
from sheets import Sheets, dedup_key

app = FastAPI(title="Leads Scraper")

STATE = {
    "running": False,
    "current": None,      # {"row", "keyword", "queries", "found", "message"}
    "last_run": None,
    "last_error": None,
    "processed": 0,
}
_LOCK = threading.Lock()
_WAKE = threading.Event()   # set to force an immediate poll
_STOP = threading.Event()


def _build_queries(keyword: str, area: str, zip_codes: str) -> list:
    keyword, area = keyword.strip(), area.strip()
    zips = [z.strip() for z in (zip_codes or "").replace(";", ",").split(",") if z.strip()]
    base = f"{keyword} in {area}".strip()
    if not zips:
        return [base] if keyword else []
    return [f"{base} {z}".strip() for z in zips]


def _process_row(sheets: Sheets, row: dict, col_map: dict):
    job_id = uuid.uuid4().hex[:8]
    queries = _build_queries(row["keyword"], row["area"], row["zip_codes"])
    if not queries:
        sheets.set_status(row["row"], col_map, "error", job_id=job_id,
                          error="No keyword/area to build a query.")
        return

    sheets.set_status(row["row"], col_map, "running", job_id=job_id)
    with _LOCK:
        STATE["current"] = {"row": row["row"], "keyword": row["keyword"],
                            "queries": queries, "found": 0, "message": "starting"}

    seen = sheets.existing_dedup_keys()   # cross-run de-dup against output sheet
    fresh = []

    def on_lead(lead):
        key = dedup_key(lead)
        if key in seen:
            return
        seen.add(key)
        fresh.append(lead)
        with _LOCK:
            STATE["current"]["found"] = len(fresh)

    def progress(msg):
        with _LOCK:
            if STATE["current"]:
                STATE["current"]["message"] = msg

    try:
        scrape_queries(
            queries,
            max_results=settings.max_results,
            scrape_emails=settings.scrape_emails,
            headless=settings.headless,
            slow_mode=settings.slow_mode,
            default_cc=settings.default_cc,
            on_lead=on_lead,
            progress=progress,
        )
        sheets.append_leads(fresh)
        sheets.set_status(row["row"], col_map, "done", job_id=job_id,
                          result_count=len(fresh))
    except Exception as e:
        # Capture the FULL traceback (file + line number), not just str(e),
        # so the exact failing line is visible in /status on the next run.
        tb = traceback.format_exc()
        sheets.set_status(row["row"], col_map, "error", job_id=job_id,
                          result_count=len(fresh), error=str(e)[:400])
        # still save whatever was collected before the error
        if fresh:
            try:
                sheets.append_leads(fresh)
            except Exception:
                pass
        with _LOCK:
            STATE["last_error"] = tb


def _poll_loop():
    while not _STOP.is_set():
        try:
            sheets = Sheets()
            pending, col_map = sheets.pending_rows()
            for row in pending:
                if _STOP.is_set():
                    break
                with _LOCK:
                    STATE["running"] = True
                _process_row(sheets, row, col_map)
                with _LOCK:
                    STATE["processed"] += 1
                    STATE["last_run"] = datetime.now().isoformat(timespec="seconds")
        except Exception as e:
            with _LOCK:
                STATE["last_error"] = str(e)
        finally:
            with _LOCK:
                STATE["running"] = False
                STATE["current"] = None
        # sleep until the next interval OR until /trigger wakes us
        _WAKE.wait(timeout=settings.poll_interval)
        _WAKE.clear()


@app.on_event("startup")
def _startup():
    if settings.auto_poll:
        threading.Thread(target=_poll_loop, daemon=True).start()


@app.on_event("shutdown")
def _shutdown():
    _STOP.set()
    _WAKE.set()


# --- endpoints -------------------------------------------------------------

@app.get("/")
@app.get("/status")
def status():
    with _LOCK:
        return dict(STATE)


@app.post("/trigger")
def trigger():
    """Force an immediate scan of the input sheet (Apps Script onEdit can call this)."""
    _WAKE.set()
    return {"ok": True, "message": "scan queued"}


class ScrapeBody(BaseModel):
    keyword: str
    area: str = ""
    zip_codes: str = ""


@app.post("/scrape")
def scrape(body: ScrapeBody):
    """Ad-hoc scrape (no sheet trigger needed). Writes results to the output sheet."""
    queries = _build_queries(body.keyword, body.area, body.zip_codes)
    if not queries:
        return {"ok": False, "error": "keyword is required"}

    def run():
        sheets = Sheets()
        seen = sheets.existing_dedup_keys()
        fresh = []

        def on_lead(lead):
            key = dedup_key(lead)
            if key in seen:
                return
            seen.add(key)
            fresh.append(lead)

        try:
            scrape_queries(queries, max_results=settings.max_results,
                           scrape_emails=settings.scrape_emails,
                           headless=settings.headless, slow_mode=settings.slow_mode,
                           default_cc=settings.default_cc, on_lead=on_lead)
            sheets.append_leads(fresh)
        except Exception as e:
            with _LOCK:
                STATE["last_error"] = str(e)

    threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "queries": queries, "message": "scrape started; results will appear in the output sheet"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host=settings.host, port=settings.port, workers=1)
