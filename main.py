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
    POST /sync        -> append lead_bank rows missing from the OUTPUT sheet (new rows only)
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
from db import LeadBank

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
_SYNC_LOCK = threading.Lock()   # non-blocking guard so two /sync calls can't overlap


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
        STATE["current"] = {
            "row": row["row"], "keyword": row["keyword"], "queries": queries,
            "query_index": 0,               # current query (zip) number, 1-based
            "query_total": len(queries),    # total queries for this row
            "query_current": "",            # the query string in flight
            "scraped": 0,          # raw businesses scraped this run (pre-dedup)
            "found": 0,            # distinct dedup keys seen this run
            "new_rows": 0,         # actual DB INSERTs (xmax=0 from RETURNING)
            "failed": 0,           # upsert exceptions (kept, not swallowed)
            "no_key_skipped": 0,   # leads with no identifying signal (dropped)
            "message": "starting",
        }

    bank = None                # opened inside the try so a DB failure marks the row error
    seen = set()               # distinct dedup keys this run — drives the found counter
    fresh = []                 # only used when mirroring to the output sheet

    def on_lead(lead):
        # Each finalized lead lands here the moment its enrichment completes.
        # Raw scrape total: count EVERY business that reaches here, before any
        # dedup or upsert — includes duplicates and empty-key skips.
        with _LOCK:
            STATE["current"]["scraped"] += 1
        key = dedup_key(lead)
        if not key:
            # No phone, no name, no address — almost always a failed extraction.
            # Skip it rather than collapse every such lead onto one blank key.
            with _LOCK:
                STATE["current"]["no_key_skipped"] += 1
            return
        try:
            # UPSERT immediately; the DB's UNIQUE(dedup_key) does cross-run dedup.
            inserted = bank.upsert(lead)
        except Exception as e:
            with _LOCK:
                STATE["current"]["failed"] += 1
                STATE["last_error"] = f"db upsert: {e}"
            return
        with _LOCK:
            if inserted:
                STATE["current"]["new_rows"] += 1
            if key not in seen:    # ignore in-run repeats across queries/zips
                seen.add(key)
                STATE["current"]["found"] = len(seen)
                if settings.write_to_sheet:
                    fresh.append(lead)

    def progress(update):
        # `update` is either a plain status string (within-query message, e.g.
        # "(34/40) BusinessName") or a dict of structured across-query fields
        # (query_index/query_total/query_current) emitted at each query start.
        with _LOCK:
            if not STATE["current"]:
                return
            if isinstance(update, dict):
                STATE["current"].update(update)
            else:
                STATE["current"]["message"] = update

    # --- run the job (scrape + stream upserts) -----------------------------
    # Only the scrape/DB work lives in this try. The input-row status write-back
    # is deliberately kept OUT of it: a gspread hiccup on the final write must
    # never flip a successful job to "error" nor (if that write also fails) leave
    # the row wedged on "running" — which pending_rows() would then skip forever.
    job_error = None
    try:
        bank = LeadBank()   # connect + ensure table; failure -> job error
        scrape_queries(
            queries,
            max_results=settings.max_results,
            scrape_emails=settings.scrape_emails,
            headless=settings.headless,
            slow_mode=settings.slow_mode,
            default_cc=settings.default_cc,
            on_lead=on_lead,
            progress=progress,
            area=row["area"],   # stored on each lead (mirror's `area` column); not part of dedup_key
        )
    except Exception:
        # Full traceback (file + line) so the exact failing line shows in /status.
        # Leads collected before the failure are already persisted in the bank
        # (each was UPSERTed the instant it finalized) — nothing to re-save.
        job_error = traceback.format_exc()
        with _LOCK:
            STATE["last_error"] = job_error
    finally:
        if bank is not None:
            bank.close()

    # Mirror leads to the OUTPUT tab — this, and ONLY this, is gated by
    # WRITE_TO_SHEET. It never affects the status write-back below.
    if settings.write_to_sheet:
        try:
            sheets.append_leads(fresh)
        except Exception as e:
            with _LOCK:
                STATE["last_error"] = f"append_leads: {e}"

    # --- terminal status write-back: ALWAYS runs, regardless of WRITE_TO_SHEET,
    # isolated so a sheet error surfaces in /status instead of wedging the row.
    with _LOCK:
        cur = STATE["current"] or {}
        # result_count = actual new DB rows this run, INCLUDING 0 (a job where
        # every business was a duplicate). No `found` fallback: falling through
        # on new_rows==0 would write the distinct-keys count and inflate the
        # sheet's summed totals past the real DB row count.
        result_count = cur.get("new_rows", 0)
    status = "error" if job_error else "done"
    err_msg = job_error.strip().splitlines()[-1][:400] if job_error else ""
    try:
        sheets.set_status(row["row"], col_map, status, job_id=job_id,
                          result_count=result_count, error=err_msg)
    except Exception as e:
        with _LOCK:
            STATE["last_error"] = f"set_status({status}) failed: {e}"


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
        bank = None
        fresh = []

        def on_lead(lead):
            key = dedup_key(lead)
            if not key:
                # No identifying signal — skip rather than collapse onto a blank
                # key (mirrors the poller's on_lead; this ad-hoc path keeps no
                # per-run STATE["current"] counters).
                return
            try:
                bank.upsert(lead)
            except Exception as e:
                with _LOCK:
                    STATE["last_error"] = f"db upsert: {e}"
                return
            if settings.write_to_sheet:
                fresh.append(lead)

        try:
            bank = LeadBank()
            scrape_queries(queries, max_results=settings.max_results,
                           scrape_emails=settings.scrape_emails,
                           headless=settings.headless, slow_mode=settings.slow_mode,
                           default_cc=settings.default_cc, on_lead=on_lead,
                           area=body.area)
            sheets.append_leads(fresh)
        except Exception as e:
            with _LOCK:
                STATE["last_error"] = str(e)
        finally:
            if bank is not None:
                bank.close()

    threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "queries": queries, "message": "scrape started; results will appear in the output sheet"}


@app.post("/sync")
def sync():
    """Append lead_bank rows not yet in the OUTPUT sheet (new rows only).

    Read-lead_bank -> append-output-sheet only: it never touches the input sheet
    or the scraper. A non-blocking lock rejects a second click while one sync is
    in flight; any gspread/DB error is caught and returned rather than crashing.
    """
    if not _SYNC_LOCK.acquire(blocking=False):
        return {"appended": 0, "error": "a sync is already in progress"}
    bank = None
    try:
        bank = LeadBank()
        sheets = Sheets()
        appended = sheets.sync_from_db(bank)
        return {"appended": appended}
    except Exception as e:
        return {"appended": 0, "error": str(e)}
    finally:
        if bank is not None:
            bank.close()
        _SYNC_LOCK.release()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host=settings.host, port=settings.port, workers=1)
