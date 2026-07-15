"""
Google Maps lead scraper (sync Playwright).

scrape_queries(queries, ...) opens Google Maps, scrolls each search's result
feed, opens every listing to pull Name / Phone / Website / Address / Rating,
then crawls each business website for a public email, a decision-maker name,
and social links. Returns a flat list of lead dicts across all queries.

This is your original scraper.py logic, packaged as one entrypoint.
"""

import re
import time
import random
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FutureTimeout
from urllib.parse import quote_plus, unquote
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

# Hard per-site ceiling for Phase 2 website enrichment. extract_contacts already
# caps each HTTP request at 8s, but a chain of up to 6 slow-but-responsive pages
# could otherwise tie up a worker for ~48s. This bounds the whole per-site chain.
PER_SITE_TIMEOUT = 30

# Shared empty-contacts shape, used whenever enrichment is skipped or fails.
BLANK_CONTACTS = {"email": "", "emails": [], "contact_name": "", "contact_title": "",
                  "facebook": "", "instagram": "", "linkedin": ""}

# --- email helpers ---------------------------------------------------------

EMAIL_RE = re.compile(r"[a-zA-Z0-9._+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
OBFUSCATED_RE = re.compile(
    r"([a-zA-Z0-9._+\-]+)\s*(?:\[at\]|\(at\)|\{at\}|\sat\s)\s*"
    r"([a-zA-Z0-9.\-]+)\s*(?:\[dot\]|\(dot\)|\{dot\}|\sdot\s)\s*([a-zA-Z]{2,})",
    re.IGNORECASE)

EMAIL_BLOCKLIST = (
    "example.com", "domain.com", "yourdomain", "email.com", "your@", "name@",
    "sentry.io", "sentry-next", "wixpress.com", "@2x", ".png", ".jpg", ".jpeg",
    ".gif", ".webp", ".svg", "user@", "info@example",
)
CONTACT_PATHS = ("", "/contact", "/contact-us", "/contact-us/", "/about", "/about-us")
CRAWL_PATHS = (
    "", "/about", "/about-us", "/team", "/our-team", "/contact", "/contact-us",
    "/leadership", "/management", "/company", "/who-we-are",
)
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}
GENERIC_LOCALPARTS = (
    "info", "contact", "hello", "support", "admin", "office", "sales", "hr",
    "career", "careers", "jobs", "noreply", "no-reply", "mail", "help", "team",
    "marketing", "service", "services", "enquiry", "enquiries", "inquiry",
    "general", "hi", "ask", "booking", "order", "orders", "accounts",
)
DECISION_TITLES = (
    "Chief Executive Officer", "Managing Director", "Managing Partner",
    "Co-Founder", "Co Founder", "Cofounder", "Founder & CEO", "Founder and CEO",
    "Founder", "Proprietor", "Chairman", "President", "Owner", "CEO", "COO",
    "CTO", "CMO", "Director",
)
NAME_TOKEN = r"(?:Md\.?|Mr\.?|Mrs\.?|Ms\.?|Dr\.?|[A-Z][a-zA-Z]+|[A-Z]\.)"
NAME_RE = re.compile(NAME_TOKEN + r"(?:\s+" + NAME_TOKEN + r"){1,3}")
NAME_STOP = {
    "our", "the", "we", "about", "team", "read", "more", "home", "meet",
    "services", "service", "contact", "company", "limited", "ltd", "agency",
    "digital", "marketing", "solutions", "solution", "best", "get", "free",
    "call", "now", "view", "all", "privacy", "policy", "terms", "founder",
    "ceo", "owner", "director", "managing", "chief", "executive", "officer",
    "co", "cofounder", "chairman", "president", "proprietor", "welcome",
    "message", "story", "vision", "mission", "why", "choose", "us", "what",
    "institute", "technical", "technology", "technologies", "request", "support",
    "academy", "school", "university", "college", "bank", "inc", "bd",
    "bangladesh", "dhaka", "group", "foundation", "association", "society",
    "network", "media", "studio", "lab", "labs", "hub", "center", "centre",
    "world", "global", "online", "web", "it", "software", "systems", "system",
    "industries", "enterprise", "enterprises", "corporation",
    "consultancy", "consultant", "consultants", "ventures", "partners",
}


def _deobfuscated_emails(text):
    return [f"{m.group(1)}@{m.group(2)}.{m.group(3)}".lower()
            for m in OBFUSCATED_RE.finditer(text or "")]


def _clean_emails(text):
    try:
        text = unquote(text or "")
    except Exception:
        text = text or ""
    found = []
    for raw in EMAIL_RE.findall(text):
        e = raw.strip().strip(".").lower()
        if any(bad in e for bad in EMAIL_BLOCKLIST):
            continue
        if e not in found:
            found.append(e)
    return found


def _best_email(emails):
    if not emails:
        return ""
    for e in emails:
        local = e.split("@", 1)[0]
        if not any(local == g or local.startswith(g + ".") for g in GENERIC_LOCALPARTS):
            return e
    return emails[0]


def _valid_name(cand):
    tokens = cand.split()
    if len(tokens) < 2 or all(len(t.strip(".")) <= 2 for t in tokens):
        return False
    return not any(t.strip(".").lower() in NAME_STOP for t in tokens)


def _name_in(snippet, prefer):
    matches = [m.group(0).strip() for m in NAME_RE.finditer(snippet)]
    matches = [m for m in matches if _valid_name(m)]
    if not matches:
        return ""
    return matches[0] if prefer == "start" else matches[-1]


def _canon_title(title):
    t = title.lower()
    if "chief executive" in t or t == "ceo":
        return "CEO"
    if "co" in t and "founder" in t:
        return "Co-Founder"
    if "founder" in t:
        return "Founder"
    if "managing director" in t:
        return "Managing Director"
    return title


def find_decision_maker(text):
    text = re.sub(r"\s+", " ", text or "")
    for title in DECISION_TITLES:
        pattern = re.compile(r"\b" + re.escape(title) + r"\b", re.IGNORECASE)
        for m in pattern.finditer(text):
            name = _name_in(text[m.end(): m.end() + 18], "start") or \
                   _name_in(text[max(0, m.start() - 18): m.start()], "end")
            if name:
                return name, _canon_title(title)
    return "", ""


def _pick_socials(soup, found):
    for a in soup.select("a[href]"):
        h = (a.get("href") or "").strip()
        low = h.lower()
        clean = h.split("?")[0]
        if "facebook.com" in low and not found.get("facebook"):
            if not any(x in low for x in ("/sharer", "/share", "plugins", "intent", "/tr?", "login", "dialog")):
                found["facebook"] = clean
        elif "instagram.com" in low and not found.get("instagram"):
            if "/p/" not in low and "sharer" not in low and "accounts" not in low:
                found["instagram"] = clean
        elif "linkedin.com" in low and not found.get("linkedin"):
            if any(x in low for x in ("/company/", "/in/", "/school/")):
                found["linkedin"] = clean
    return found


def extract_contacts(website, timeout=8, max_pages=6):
    blank = {"email": "", "emails": [], "contact_name": "", "contact_title": "",
             "facebook": "", "instagram": "", "linkedin": ""}
    if not website:
        return blank
    base = website.rstrip("/")
    all_emails, dm_name, dm_title, socials = [], "", "", {}
    for path in CRAWL_PATHS[:max_pages]:
        url = base + path if path else base
        try:
            r = requests.get(url, headers=BROWSER_HEADERS, timeout=timeout)
        except requests.RequestException:
            continue
        if r.status_code >= 400:
            continue
        html = r.text
        for e in _clean_emails(html):
            if e not in all_emails:
                all_emails.append(e)
        try:
            soup = BeautifulSoup(html, "html.parser")
            for a in soup.select('a[href^="mailto:"]'):
                href = a.get("href", "")[7:].split("?")[0]
                for e in _clean_emails(href):
                    if e not in all_emails:
                        all_emails.append(e)
            text = soup.get_text(" ", strip=True)
            _pick_socials(soup, socials)
        except Exception:
            text = html
        for e in _deobfuscated_emails(text):
            if e not in all_emails:
                all_emails.append(e)
        if not dm_name:
            dm_name, dm_title = find_decision_maker(text)
    return {
        "email": _best_email(all_emails), "emails": all_emails,
        "contact_name": dm_name, "contact_title": dm_title,
        "facebook": socials.get("facebook", ""),
        "instagram": socials.get("instagram", ""),
        "linkedin": socials.get("linkedin", ""),
    }


# --- phone -----------------------------------------------------------------

def normalize_phone(raw, default_cc="880"):
    if not raw:
        return "", ""
    default_cc = str(default_cc)  # env may deliver this as an int
    digits = re.sub(r"[^\d+]", "", raw)
    if digits.startswith("+"):
        digits = digits[1:]
    elif digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("0") and len(digits) == 11:
        digits = default_cc + digits[1:]
    elif len(digits) == 10 and digits.startswith("1"):
        digits = default_cc + digits
    if len(digits) < 11 or len(digits) > 15:
        return "", ""
    return digits, "https://wa.me/" + digits


# --- google maps -----------------------------------------------------------

JS_EXTRACT_DETAIL = r"""
() => {
  const pick = (sel) => document.querySelector(sel);
  const name = pick('h1.DUwDvf')?.textContent?.trim() || '';
  const website = pick('a[data-item-id="authority"]')?.href || '';
  let phone = '';
  const phoneEl = pick('button[data-item-id^="phone:tel:"]');
  if (phoneEl) phone = phoneEl.getAttribute('data-item-id').replace('phone:tel:', '');
  let address = '';
  const addrEl = pick('button[data-item-id="address"]');
  if (addrEl) address = (addrEl.getAttribute('aria-label') || '').replace(/^[^:：]*[:：]\s*/, '').trim();
  let category = '';
  const catEl = pick('button[jsaction*="category"]');
  if (catEl) category = catEl.textContent.trim();
  let rating = '', reviews = '';
  const rNode = pick('span.MW4etd');
  if (rNode) rating = (rNode.textContent || '').trim().replace(',', '.');
  const cNode = pick('span.UY7F9');
  if (cNode) { const cm = (cNode.textContent || '').match(/([0-9][0-9,]*)/); if (cm) reviews = cm[1].replace(/,/g, ''); }
  if (!rating || !reviews) {
    const rEl = pick('div.F7nice');
    if (rEl) {
      const txt = rEl.textContent || '';
      const rm = txt.match(/([0-9]+[.,][0-9]+)/); if (rm) rating = rm[1].replace(',', '.');
      const cm = txt.match(/([0-9][0-9,]*)\s*review/i) || txt.match(/\(([0-9,]+)\)/);
      if (cm && !reviews) reviews = cm[1].replace(/,/g, '');
    }
  }
  return { name, website, phone, address, category, rating, reviews };
}
"""

END_OF_LIST_TEXT = "You've reached the end of the list"
_BN_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


def _bn2en(s):
    return (s or "").translate(_BN_DIGITS)


def _maybe_accept_consent(page):
    for label in ("Accept all", "I agree", "Accept", "Reject all"):
        try:
            btn = page.get_by_role("button", name=label)
            if btn.count() > 0:
                btn.first.click(timeout=3000)
                page.wait_for_timeout(1000)
                return
        except Exception:
            continue


def _finalize(detail, contacts, default_cc, source_query="", area=""):
    """Merge already-crawled `contacts` onto a raw Maps `detail` (main thread)."""
    website = detail.get("website", "") or ""
    contacts = contacts or BLANK_CONTACTS
    phone = _bn2en(detail.get("phone", "") or "")
    phone_intl, whatsapp = normalize_phone(phone, default_cc)
    return {
        "name": detail.get("name", "") or "", "phone": phone,
        "phone_intl": phone_intl, "whatsapp": whatsapp, "website": website,
        "email": contacts["email"], "emails": contacts["emails"],
        "contact_name": contacts["contact_name"], "contact_title": contacts["contact_title"],
        "facebook": contacts["facebook"], "instagram": contacts["instagram"],
        "linkedin": contacts["linkedin"], "address": detail.get("address", "") or "",
        "category": detail.get("category", "") or "",
        "rating": _bn2en(detail.get("rating", "") or ""),
        "reviews": _bn2en(detail.get("reviews", "") or ""),
        "source_query": source_query,
        "area": area,
    }


def _enrich_site(website):
    """Pure Phase-2 worker: crawl one website, return its contacts dict.

    Runs inside the thread pool. Must NOT touch results, on_lead, dedup, or any
    shared counter — input (website) -> crawl -> return contacts, nothing else.
    Any failure blanks only this one site, exactly like the serial version.
    """
    try:
        return extract_contacts(website)
    except Exception:
        return dict(BLANK_CONTACTS)


def _emit(lead, results, on_lead):
    """Finalize side-effect: record and stream one lead (main thread)."""
    results.append(lead)
    if on_lead:
        on_lead(lead)


def _enrich_and_finalize(details, scrape_emails, default_cc, max_workers,
                         on_lead, progress, source_query="", area=""):
    """Phase 2 + merge, STREAMING: each business is finalized and handed to
    `on_lead` the instant its own enrichment finishes — not after the whole
    batch. Contacts are still reattached to the exact business that produced
    them (the future carries its own detail), so completion order never
    mismatches data. All merging, on_lead and dedup run on the main thread.

    Businesses with no website (or when emails are off) need no crawl, so they
    stream out immediately; the rest stream as their futures complete.
    """
    results = []

    # No enrichment needed: finalize straight from the Maps data.
    if not scrape_emails:
        for detail in details:
            _emit(_finalize(detail, None, default_cc, source_query, area), results, on_lead)
        return results

    with_site, no_site = [], []
    for detail in details:
        (with_site if (detail.get("website", "") or "").strip() else no_site).append(detail)

    # Website-less leads are already complete — emit them right away.
    for detail in no_site:
        _emit(_finalize(detail, None, default_cc, source_query, area), results, on_lead)

    if with_site:
        if progress:
            progress(f"enriching {len(with_site)} sites")
        workers = max(1, min(max_workers, len(with_site)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            fut_to_detail = {
                pool.submit(_enrich_site, detail["website"].strip()): detail
                for detail in with_site
            }
            for future in as_completed(fut_to_detail):
                detail = fut_to_detail[future]
                try:
                    contacts = future.result(timeout=PER_SITE_TIMEOUT)
                except (FutureTimeout, Exception):
                    contacts = dict(BLANK_CONTACTS)
                _emit(_finalize(detail, contacts, default_cc, source_query, area),
                      results, on_lead)
    return results


def _scrape_one(page, query, max_results, scrape_emails, slow_mode, default_cc,
                max_workers, on_lead, progress, query_index=1, query_total=1,
                area=""):
    def nap(base):
        lo = base * (2.2 if slow_mode else 1.0)
        time.sleep(random.uniform(lo, lo + (1.5 if slow_mode else 0.7)))

    # --- Phase 1: SEQUENTIAL Google Maps scraping (one browser, one page) ----
    # Collect raw detail dicts only; nothing touches websites here.
    details = []
    if progress:
        # Across-query progress: which query (zip) of the job we're starting.
        # A dict payload updates the structured STATE fields; the string below
        # is the usual within-query message.
        progress({"query_index": query_index, "query_total": query_total,
                  "query_current": query})
        progress(f"Opening Maps: {query}")
    page.goto(f"https://www.google.com/maps/search/{quote_plus(query)}?hl=en",
              timeout=60000, wait_until="domcontentloaded")
    _maybe_accept_consent(page)

    try:
        page.wait_for_selector('div[role="feed"]', timeout=20000)
    except PWTimeout:
        # Single-result fallback: Maps opened a detail page instead of a feed.
        if page.query_selector("h1.DUwDvf"):
            details.append(page.evaluate(JS_EXTRACT_DETAIL))
            return _enrich_and_finalize(details, scrape_emails, default_cc,
                                        max_workers, on_lead, progress, query, area)
        raise RuntimeError("Maps results did not load (captcha/block or empty).")

    feed = 'div[role="feed"]'
    last_count, stable = -1, 0
    while True:
        count = page.locator("a.hfpxzc").count()
        if progress:
            progress(f"{query} — {count} places")
        if page.get_by_text(END_OF_LIST_TEXT).count() > 0:
            break
        if max_results and count >= max_results:
            break
        if count == last_count:
            stable += 1
            if stable >= 5:
                break
        else:
            stable = 0
        last_count = count
        page.evaluate(f"document.querySelector('{feed}').scrollBy(0, 2500)")
        page.wait_for_timeout(1400)

    cards = page.locator("a.hfpxzc")
    total = min(cards.count(), max_results) if max_results else cards.count()
    places = [{"name": cards.nth(i).get_attribute("aria-label") or "",
               "url": cards.nth(i).get_attribute("href") or ""} for i in range(total)]

    for idx, place in enumerate(places, start=1):
        if not place["url"]:
            continue
        try:
            # Force English Maps text (categories etc.); append hl=en with the
            # right separator whether or not the place URL already has params.
            place_url = place["url"] + ("&hl=en" if "?" in place["url"] else "?hl=en")
            page.goto(place_url, timeout=45000, wait_until="domcontentloaded")
            page.wait_for_selector("h1.DUwDvf", timeout=12000)
            detail = page.evaluate(JS_EXTRACT_DETAIL)
        except Exception:
            detail = {"name": place["name"], "website": "", "phone": "",
                      "address": "", "category": ""}
        if not detail.get("name"):
            detail["name"] = place["name"]
        if progress:
            progress(f"({idx}/{len(places)}) {detail.get('name', '')}")
        details.append(detail)
        nap(0.6)

    # --- Phase 2: CONCURRENT website enrichment, streamed as each completes ---
    return _enrich_and_finalize(details, scrape_emails, default_cc,
                                max_workers, on_lead, progress, query, area)


def scrape_queries(queries, max_results=60, scrape_emails=True, headless=True,
                   slow_mode=False, default_cc="880", max_workers=10,
                   on_lead=None, progress=None, area=""):
    """Run every query in one browser session. Returns a flat list of leads.

    `area` is the input row's area (e.g. "Uttara, Dhaka"); it is carried onto
    every finalized lead so dedup_key can scope the name tier per-area instead
    of per-query (same business across zips of one area dedupes to one row).
    """
    all_results = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        context = browser.new_context(
            user_agent=BROWSER_HEADERS["User-Agent"], locale="en-US",
            viewport={"width": 1280, "height": 900})
        page = context.new_page()
        try:
            total_q = len(queries)
            for i, q in enumerate(queries, start=1):
                all_results.extend(_scrape_one(
                    page, q, max_results, scrape_emails, slow_mode,
                    default_cc, max_workers, on_lead, progress, i, total_q, area))
        finally:
            browser.close()
    return all_results
