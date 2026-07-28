"""
edgar_10q.py
============
Collect 10-Q quarterly report filings for a list of US tickers from SEC EDGAR,
and write a structured manifest for downstream integration into FinStreamAI.

This is the quarterly-report counterpart to edgar_10k.py and shares the same
config.yaml, conventions, logging, resume, and retry/backoff behaviour. It uses
only public, free SEC endpoints (no API key, no Capital IQ).

Key differences from the 10-K collector:
  * Filters on form '10-Q' (optionally '10-Q/A' amendments).
  * A 10-Q is filed for the first three fiscal quarters only; the fourth
    quarter is covered by the annual 10-K. Expect ~3 per company per year.
  * Collects the PRIMARY document only. For a 10-Q the primary document IS the
    content (condensed financials, MD&A, risk-factor updates); the exhibits are
    mostly boilerplate (EX-31/32 certifications), so they are not downloaded.
  * Records `report_date` (fiscal period end) and `fiscal_year`, which are the
    keys for cross-source / cross-quarter alignment.

See README.md for the full documentation.
"""

import csv
import json
import logging
import os
import time

import requests
import yaml

# --------------------------------------------------------------------------- #
# Constants (stable SEC endpoints, not user config)
# --------------------------------------------------------------------------- #

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
SEC_SUBMISSIONS_PAGE_URL = "https://data.sec.gov/submissions/{name}"
SEC_FILING_DIR_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/"

QUARTERLY_FORMS = {"10-Q"}           # base quarterly report form
AMENDMENT_FORMS = {"10-Q/A"}        # amended quarterly report

log = logging.getLogger("edgar_10q")


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

def load_config(path="config.yaml"):
    """Load and validate the YAML configuration file (shared with edgar_8k)."""
    with open(path, "r", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)

    email = cfg.get("sec", {}).get("contact_email", "")
    if not email or "@" not in email or email.startswith("REPLACE_WITH"):
        raise ValueError(
            "Set a real sec.contact_email in config.yaml -- SEC requires a "
            "valid contact email in the User-Agent header."
        )
    return cfg


def setup_logging(base_dir):
    """Configure logging to both the console and a file under base_dir."""
    os.makedirs(base_dir, exist_ok=True)
    log_path = os.path.join(base_dir, "collection.log")

    log.setLevel(logging.INFO)
    log.handlers.clear()

    fmt = logging.Formatter("%(asctime)s  %(levelname)-7s  %(message)s",
                            datefmt="%Y-%m-%d %H:%M:%S")
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(fmt)
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(fmt)

    log.addHandler(file_handler)
    log.addHandler(stream_handler)
    log.info("Logging to %s", log_path)


# --------------------------------------------------------------------------- #
# SEC client
# --------------------------------------------------------------------------- #

def make_session(email):
    """Build a requests session with the SEC-required User-Agent header."""
    session = requests.Session()
    session.headers.update({
        "User-Agent": f"University of Edinburgh MSc research ({email})",
        "Accept-Encoding": "gzip, deflate",
    })
    return session


TRANSIENT_STATUS = {502, 503, 504}  # SEC may return these under load -> retry


def _get_with_retry(session, url, pause, timeout=60, retries=3):
    """GET with exponential backoff on transient SEC errors (502/503/504)."""
    last_exc = None
    for attempt in range(retries):
        time.sleep(pause)
        try:
            resp = session.get(url, timeout=timeout)
            if resp.status_code in TRANSIENT_STATUS:
                raise requests.HTTPError(f"{resp.status_code} transient", response=resp)
            resp.raise_for_status()
            return resp
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < retries - 1:
                backoff = pause * (2 ** (attempt + 1)) + 0.5
                log.info("    transient error, retry %d/%d in %.1fs",
                         attempt + 1, retries - 1, backoff)
                time.sleep(backoff)
    raise last_exc


def _get_json(session, url, pause):
    """GET a URL (with retry), respecting the rate limit, and return JSON."""
    return _get_with_retry(session, url, pause, timeout=30).json()


# --------------------------------------------------------------------------- #
# Filing discovery
# --------------------------------------------------------------------------- #

def load_cik_map(session, pause):
    """Return a dict mapping uppercase ticker -> integer CIK."""
    data = _get_json(session, SEC_TICKERS_URL, pause)
    return {entry["ticker"].upper(): int(entry["cik_str"]) for entry in data.values()}


def fetch_filings(session, cik, pause):
    """Return all filings for a CIK as a list of per-filing dicts.

    The most recent ~1000 filings are inline under filings.recent; older ones
    are paginated under filings.files (each a separate JSON page).
    """
    data = _get_json(session, SEC_SUBMISSIONS_URL.format(cik=cik), pause)
    rows = _rows_from_block(data["filings"]["recent"])
    for page in data["filings"].get("files", []):
        page_data = _get_json(
            session, SEC_SUBMISSIONS_PAGE_URL.format(name=page["name"]), pause)
        rows.extend(_rows_from_block(page_data))
    return rows


def _rows_from_block(block):
    """Zip EDGAR's parallel arrays into a list of per-filing dicts.

    Includes `reportDate` (fiscal period end), which the 8-K collector does not
    need but is essential here for fiscal-year alignment.
    """
    keys = ["accessionNumber", "filingDate", "reportDate", "form", "primaryDocument"]
    cols = {k: block.get(k, []) for k in keys}
    n = len(cols["accessionNumber"])
    return [
        {k: (cols[k][i] if i < len(cols[k]) else "") for k in keys}
        for i in range(n)
    ]


def filter_10q(rows, since=None, include_amendments=False):
    """Keep only 10-Q filings, optionally on/after `since`.

    If include_amendments is True, 10-Q/A (amended quarterly reports) are kept too.
    """
    wanted = set(QUARTERLY_FORMS)
    if include_amendments:
        wanted |= AMENDMENT_FORMS
    out = []
    for row in rows:
        if row["form"] not in wanted:
            continue
        if since and row["filingDate"] < since:
            continue
        out.append(row)
    return out


# --------------------------------------------------------------------------- #
# Document URLs
# --------------------------------------------------------------------------- #

def _acc_nodash(accession_number):
    return accession_number.replace("-", "")


def doc_url(cik, accession_number, document):
    """Public URL of a single document inside a filing."""
    return SEC_FILING_DIR_URL.format(
        cik=cik, acc=_acc_nodash(accession_number)) + document


# --------------------------------------------------------------------------- #
# Download (with resume)
# --------------------------------------------------------------------------- #

def download(session, url, dest_path, pause):
    """Download a document to dest_path. Skips if already present (resume)."""
    if os.path.exists(dest_path) and os.path.getsize(dest_path) > 0:
        log.info("    skip (exists): %s", os.path.basename(dest_path))
        return dest_path
    try:
        resp = _get_with_retry(session, url, pause, timeout=120)  # generous timeout for large docs
    except requests.RequestException as exc:
        log.warning("    download failed: %s (%s)", url, exc)
        return ""
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    with open(dest_path, "wb") as fh:
        fh.write(resp.content)
    log.info("    downloaded: %s", os.path.basename(dest_path))
    return dest_path


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

def _paths(base_dir):
    return {
        "raw": os.path.join(base_dir, "raw"),
        "intermediate": os.path.join(base_dir, "intermediate"),
        "final": os.path.join(base_dir, "final"),
    }


def collect(tickers, email, base_dir, since=None, include_amendments=False,
            download_docs=True, pause=0.15):
    """Run the full 10-Q collection and write a manifest.

    Layout written under base_dir:
        raw/<TICKER>/...           downloaded 10-Q primary documents
        intermediate/              reserved for the text-cleaning stage (next phase)
        final/manifest.json|csv    the catalog (the structured output schema)
    """
    paths = _paths(base_dir)
    for p in paths.values():
        os.makedirs(p, exist_ok=True)

    session = make_session(email)
    log.info("Loading ticker -> CIK map ...")
    cik_map = load_cik_map(session, pause)

    manifest = []
    for ticker in tickers:
        ticker = ticker.upper()
        cik = cik_map.get(ticker)
        if cik is None:
            log.warning("[%s] not found in SEC ticker map -- skipping", ticker)
            continue

        try:
            rows = fetch_filings(session, cik, pause)
        except requests.RequestException as exc:
            log.warning("[%s] could not fetch filings (%s) -- skipping", ticker, exc)
            continue

        qs = filter_10q(rows, since=since, include_amendments=include_amendments)
        log.info("[%s] CIK %d: %d matching 10-Q filings", ticker, cik, len(qs))

        for row in qs:
            record = _process_filing(
                session, ticker, cik, row, paths["raw"], download_docs, pause)
            manifest.append(record)

        _write_manifest(manifest, paths["final"])  # resume-safe: save per ticker

    log.info("Done. %d filings recorded under %s", len(manifest), paths["final"])
    return manifest


def _process_filing(session, ticker, cik, row, raw_dir, download_docs, pause):
    """Build the manifest record for one 10-Q (and download its primary doc)."""
    accession = row["accessionNumber"]
    report_date = row.get("reportDate", "")
    record = {
        "ticker": ticker,
        "cik": cik,
        "form": row["form"],
        "filing_date": row["filingDate"],
        "report_date": report_date,                 # fiscal period end
        "fiscal_year": report_date[:4] if report_date else "",
        "accession": accession,
        "filing_index_url": SEC_FILING_DIR_URL.format(
            cik=cik, acc=_acc_nodash(accession)),
        "primary_url": doc_url(cik, accession, row["primaryDocument"]),
        "primary_path": "",
    }

    if download_docs and row["primaryDocument"]:
        ticker_dir = os.path.join(raw_dir, ticker)
        fname = f"{row['filingDate']}_{accession}_{row['primaryDocument']}"
        record["primary_path"] = download(
            session, record["primary_url"], os.path.join(ticker_dir, fname), pause)

    return record


# --------------------------------------------------------------------------- #
# Manifest output (the output schema)
# --------------------------------------------------------------------------- #

def _write_manifest(manifest, final_dir):
    """Write manifest.json (nested) and manifest.csv (flattened)."""
    os.makedirs(final_dir, exist_ok=True)

    with open(os.path.join(final_dir, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)

    if not manifest:
        return

    fields = ["ticker", "cik", "form", "filing_date", "report_date",
              "fiscal_year", "accession", "filing_index_url", "primary_url",
              "primary_path"]
    with open(os.path.join(final_dir, "manifest.csv"), "w", newline="",
              encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(manifest)


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

def run(config_path="config.yaml"):
    """Load config, set up logging, and run the 10-Q collection.

    Reuses the same config.yaml as edgar_8k.py. The only 10-Q-specific key is
    storage.base_dir_10q (defaults to ./data/10q) so the 8-K/10-K/10-Q outputs
    do not collide.
    """
    cfg = load_config(config_path)
    base_dir = cfg["storage"].get("base_dir_10q", "./data/10q")
    setup_logging(base_dir)

    sec = cfg["sec"]
    coll = cfg["collection"]
    return collect(
        tickers=coll["tickers"],
        email=sec["contact_email"],
        base_dir=base_dir,
        since=coll.get("since"),
        include_amendments=coll.get("include_amendments", False),
        download_docs=coll.get("download_docs", True),
        pause=sec.get("request_pause_seconds", 0.15),
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Collect 10-Q filings from SEC EDGAR.")
    parser.add_argument("--config", default="config.yaml",
                        help="Path to the YAML config file (default: config.yaml).")
    args = parser.parse_args()
    run(args.config)
