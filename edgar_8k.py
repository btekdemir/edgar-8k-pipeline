"""
edgar_8k.py
===========
Collect 8-K filings (and their EX-99.x exhibits) for a list of US tickers from
SEC EDGAR, and write a structured manifest for downstream integration into
FinStreamAI.

This module is fully self-contained and uses only public, free SEC endpoints
(no API key, no Capital IQ). Configuration lives in ``config.yaml`` so that no
parameters are hardcoded in the business logic.

See README.md for the full documentation (data source, endpoints, auth, rate
limits, output schema, update frequency, and how to run).
"""

import csv
import json
import logging
import os
import time

import requests
import yaml

# --------------------------------------------------------------------------- #
# Constants (SEC endpoints and conventions -- these are stable, not user config)
# --------------------------------------------------------------------------- #

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
SEC_SUBMISSIONS_PAGE_URL = "https://data.sec.gov/submissions/{name}"
SEC_FILING_DIR_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/"
SEC_FILING_INDEX_URL = SEC_FILING_DIR_URL + "index.json"

EARNINGS_ITEM = "2.02"          # Item 2.02 = Results of Operations / Financial Condition
# EX-99.x exhibits hold the press-release / key content. The index.json `type`
# field is unreliable (icon names), so we detect these by filename instead.

log = logging.getLogger("edgar_8k")


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

def load_config(path="config.yaml"):
    """Load and validate the YAML configuration file."""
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
    log.handlers.clear()  # avoid duplicate handlers on re-run (e.g. in a notebook)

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
    """Build a requests session with the SEC-required User-Agent header.

    Note: the email is sent publicly in every request's User-Agent (SEC fair
    access policy). It is NOT a secret credential.
    """
    session = requests.Session()
    session.headers.update({
        "User-Agent": f"University of Edinburgh MSc research ({email})",
        "Accept-Encoding": "gzip, deflate",
    })
    return session


def _get_json(session, url, pause):
    """GET a URL, respecting the rate limit, and return parsed JSON."""
    time.sleep(pause)
    resp = session.get(url, timeout=30)
    resp.raise_for_status()
    return resp.json()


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
    """Zip EDGAR's parallel arrays into a list of per-filing dicts."""
    keys = ["accessionNumber", "filingDate", "form", "primaryDocument", "items"]
    cols = {k: block.get(k, []) for k in keys}
    n = len(cols["accessionNumber"])
    return [
        {k: (cols[k][i] if i < len(cols[k]) else "") for k in keys}
        for i in range(n)
    ]


def filter_8k(rows, since=None, earnings_only=False):
    """Keep only 8-K filings, optionally on/after `since` and/or earnings-only."""
    out = []
    for row in rows:
        if row["form"] != "8-K":
            continue
        if since and row["filingDate"] < since:
            continue
        if earnings_only and EARNINGS_ITEM not in row.get("items", ""):
            continue
        out.append(row)
    return out


# --------------------------------------------------------------------------- #
# Document & exhibit URLs
# --------------------------------------------------------------------------- #

def _acc_nodash(accession_number):
    return accession_number.replace("-", "")


def doc_url(cik, accession_number, document):
    """Public URL of a single document inside a filing."""
    return SEC_FILING_DIR_URL.format(
        cik=cik, acc=_acc_nodash(accession_number)) + document


def select_exhibits(items, cik, acc_nodash):
    """From a filing index's item list, select the EX-99.x exhibit documents.

    NOTE: EDGAR's directory index.json `type` field only holds the listing
    icon name (e.g. 'text.gif'), NOT the document type -- so EX-99.x exhibits
    are identified by their FILENAME instead (e.g. 'aapl-...xex991.htm',
    'dex991.htm', 'exhibit99-1.htm'). Pure function (no network) so it can be
    unit-tested offline.
    """
    exhibits = []
    for it in items:
        name = it.get("name") or ""
        flat = name.lower().replace("-", "").replace("_", "")
        if "ex99" in flat or "exhibit99" in flat:
            exhibits.append({
                "type": "EX-99",
                "name": name,
                "url": SEC_FILING_DIR_URL.format(cik=cik, acc=acc_nodash) + name,
            })
    return exhibits


def fetch_exhibits(session, cik, accession_number, pause):
    """Fetch the filing index and return its EX-99.x exhibits (may be empty)."""
    acc = _acc_nodash(accession_number)
    try:
        data = _get_json(
            session, SEC_FILING_INDEX_URL.format(cik=cik, acc=acc), pause)
    except requests.RequestException as exc:
        log.warning("    could not read filing index for %s (%s)",
                    accession_number, exc)
        return []
    items = data.get("directory", {}).get("item", [])
    return select_exhibits(items, cik, acc)


# --------------------------------------------------------------------------- #
# Download (with resume)
# --------------------------------------------------------------------------- #

def download(session, url, dest_path, pause):
    """Download a document to dest_path. Skips if already present (resume).

    Returns the dest_path on success, or "" on failure.
    """
    if os.path.exists(dest_path) and os.path.getsize(dest_path) > 0:
        log.info("    skip (exists): %s", os.path.basename(dest_path))
        return dest_path
    try:
        time.sleep(pause)
        resp = session.get(url, timeout=60)
        resp.raise_for_status()
    except requests.RequestException as exc:
        log.warning("    download failed: %s (%s)", url, exc)
        return ""
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    with open(dest_path, "wb") as fh:
        fh.write(resp.content)
    return dest_path


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

def _paths(base_dir):
    """Return the raw / intermediate / final sub-directories under base_dir."""
    return {
        "raw": os.path.join(base_dir, "raw"),
        "intermediate": os.path.join(base_dir, "intermediate"),
        "final": os.path.join(base_dir, "final"),
    }


def collect(tickers, email, base_dir, since=None, earnings_only=False,
            fetch_exhibits_flag=True, download_docs=True, pause=0.15):
    """Run the full 8-K collection and write a manifest.

    Layout written under base_dir:
        raw/<TICKER>/...           downloaded 8-K bodies and EX-99.x exhibits
        intermediate/              reserved for the text-cleaning stage (next phase)
        final/manifest.json|csv    the catalog (the structured output schema)

    Returns the list of manifest rows.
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

        eights = filter_8k(rows, since=since, earnings_only=earnings_only)
        log.info("[%s] CIK %d: %d matching 8-K filings", ticker, cik, len(eights))

        for row in eights:
            record = _process_filing(
                session, ticker, cik, row, paths["raw"],
                fetch_exhibits_flag, download_docs, pause)
            manifest.append(record)

        # Write the manifest after each ticker so progress survives interruption.
        _write_manifest(manifest, paths["final"])

    log.info("Done. %d filings recorded under %s", len(manifest), paths["final"])
    return manifest


def _process_filing(session, ticker, cik, row, raw_dir, fetch_exhibits_flag,
                    download_docs, pause):
    """Build the manifest record for one 8-K (and download its files)."""
    accession = row["accessionNumber"]
    items = row.get("items", "")
    record = {
        "ticker": ticker,
        "cik": cik,
        "form": row["form"],
        "filing_date": row["filingDate"],
        "items": items,
        "is_earnings": EARNINGS_ITEM in items,
        "accession": accession,
        "filing_index_url": SEC_FILING_DIR_URL.format(
            cik=cik, acc=_acc_nodash(accession)),
        "primary_url": doc_url(cik, accession, row["primaryDocument"]),
        "primary_path": "",
        "exhibits": [],
    }

    ticker_dir = os.path.join(raw_dir, ticker)

    if download_docs and row["primaryDocument"]:
        fname = f"{row['filingDate']}_{accession}_{row['primaryDocument']}"
        record["primary_path"] = download(
            session, record["primary_url"], os.path.join(ticker_dir, fname), pause)

    if fetch_exhibits_flag:
        for ex in fetch_exhibits(session, cik, accession, pause):
            ex_record = {"type": ex["type"], "url": ex["url"], "path": ""}
            if download_docs:
                fname = f"{row['filingDate']}_{accession}_{ex['name']}"
                ex_record["path"] = download(
                    session, ex["url"], os.path.join(ticker_dir, fname), pause)
            record["exhibits"].append(ex_record)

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

    fields = ["ticker", "cik", "form", "filing_date", "items", "is_earnings",
              "accession", "filing_index_url", "primary_url", "primary_path",
              "exhibit_count", "exhibit_types", "exhibit_paths"]
    with open(os.path.join(final_dir, "manifest.csv"), "w", newline="",
              encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for rec in manifest:
            ex = rec.get("exhibits", [])
            writer.writerow({
                "ticker": rec["ticker"],
                "cik": rec["cik"],
                "form": rec["form"],
                "filing_date": rec["filing_date"],
                "items": rec["items"],
                "is_earnings": rec["is_earnings"],
                "accession": rec["accession"],
                "filing_index_url": rec["filing_index_url"],
                "primary_url": rec["primary_url"],
                "primary_path": rec["primary_path"],
                "exhibit_count": len(ex),
                "exhibit_types": ";".join(e["type"] for e in ex),
                "exhibit_paths": ";".join(e["path"] for e in ex if e["path"]),
            })


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

def run(config_path="config.yaml"):
    """Load config, set up logging, and run the collection."""
    cfg = load_config(config_path)
    base_dir = cfg["storage"]["base_dir"]
    setup_logging(base_dir)

    sec = cfg["sec"]
    coll = cfg["collection"]
    return collect(
        tickers=coll["tickers"],
        email=sec["contact_email"],
        base_dir=base_dir,
        since=coll.get("since"),
        earnings_only=coll.get("earnings_only", False),
        fetch_exhibits_flag=coll.get("fetch_exhibits", True),
        download_docs=coll.get("download_docs", True),
        pause=sec.get("request_pause_seconds", 0.15),
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Collect 8-K filings from SEC EDGAR.")
    parser.add_argument("--config", default="config.yaml",
                        help="Path to the YAML config file (default: config.yaml).")
    args = parser.parse_args()
    run(args.config)