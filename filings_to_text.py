"""
filings_to_text.py
==================
Convert raw SEC EDGAR filing HTML (8-K / 10-K / 10-Q) into clean plain text and
augment the manifest with `clean_path` and `char_count`.

After this step all five FinMultiHop sources (8-K, 10-K, 10-Q, transcripts,
reports) share the same shape: clean .txt + a manifest row pointing to it.

What it does per filing:
  * 10-K / 10-Q: convert the primary document.
  * 8-K: convert the primary document AND its exhibits (the EX-99.x press
    release is where the earnings content lives), concatenated into one text
    file per filing with a small separator between parts.

HTML handling tuned for SEC filings:
  * strips <script>/<style>/<head> and inline-XBRL plumbing (ix:header,
    ix:hidden, ix:references/resources) and display:none nodes;
  * inline-XBRL VALUES are preserved (the visible numbers come through);
  * financial TABLES are converted to pipe-delimited lines so the figures stay
    aligned and readable (critical for financial QA);
  * whitespace is normalised.

Output layout (under --out-dir, default = the manifest's base dir):
    intermediate/<TICKER>/<form>__<filing_date>__<accession>.txt
    final/manifest_text.csv     (original columns + clean_path + char_count)

Run:
    python filings_to_text.py --manifest data/8k/final/manifest.csv
    python filings_to_text.py --manifest data/10k/final/manifest.csv
    python filings_to_text.py --manifest data/10q/final/manifest.csv
"""

import argparse
import csv
import logging
import os
import re

from bs4 import BeautifulSoup

log = logging.getLogger("filings_to_text")

HTML_EXT = {".htm", ".html"}
TEXT_EXT = {".txt"}
IX_PLUMBING = ("ix:header", "ix:hidden", "ix:references", "ix:resources")


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #

def setup_logging(out_dir):
    os.makedirs(out_dir, exist_ok=True)
    log.setLevel(logging.INFO)
    log.handlers.clear()
    fmt = logging.Formatter("%(asctime)s  %(levelname)-7s  %(message)s",
                            datefmt="%Y-%m-%d %H:%M:%S")
    for h in (logging.FileHandler(os.path.join(out_dir, "to_text.log"), encoding="utf-8"),
              logging.StreamHandler()):
        h.setFormatter(fmt)
        log.addHandler(h)


# --------------------------------------------------------------------------- #
# HTML -> text
# --------------------------------------------------------------------------- #

def _table_to_text(soup, table):
    """Render a <table> as pipe-delimited lines, keeping non-empty cells."""
    lines = []
    for tr in table.find_all("tr"):
        cells = []
        for cell in tr.find_all(["td", "th"]):
            txt = re.sub(r"\s+", " ", cell.get_text(" ", strip=True)).strip()
            if txt:
                cells.append(txt)
        if cells:
            lines.append(" | ".join(cells))
    return soup.new_string("\n" + "\n".join(lines) + "\n")


BLOCK_TAGS = ["p", "div", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6",
              "section", "article", "hr", "ul", "ol", "caption", "blockquote"]


def html_to_text(html):
    """Convert a single filing HTML string to clean text."""
    soup = BeautifulSoup(html, "lxml")

    # drop non-content elements
    for tag in soup(["script", "style", "head", "title", "meta", "link", "noscript"]):
        tag.decompose()

    # drop inline-XBRL plumbing (hidden context blob) but KEEP visible values
    for tag in soup.find_all(True):
        if (tag.name or "").lower() in IX_PLUMBING:
            tag.decompose()

    # drop display:none nodes (hidden XBRL facts, layout spacers)
    for tag in soup.find_all(style=re.compile(r"display\s*:\s*none", re.I)):
        tag.decompose()

    # unwrap remaining inline iXBRL tags so tagged values stay inside the
    # sentence instead of each breaking onto its own line
    for tag in soup.find_all(True):
        if (tag.name or "").lower().startswith("ix:"):
            tag.unwrap()

    # <br> -> explicit newline
    for br in soup.find_all("br"):
        br.replace_with("\n")

    # tables -> pipe-delimited text (handled before block-newline pass)
    for table in soup.find_all("table"):
        table.replace_with(_table_to_text(soup, table))

    # newline after each block element; inline tags (span/b/a/font) stay in-flow
    for tag in soup.find_all(BLOCK_TAGS):
        tag.append("\n")

    text = soup.get_text()  # no separator: inline text flows, blocks already broken

    # normalise whitespace
    text = text.replace("\xa0", " ")            # non-breaking spaces
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _read_file_text(path):
    """Return clean text for one HTML/TXT file, or '' if unreadable."""
    ext = os.path.splitext(path)[1].lower()
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            raw = fh.read()
    except OSError as exc:
        log.warning("    cannot read %s (%s)", path, exc)
        return ""
    if ext in HTML_EXT:
        return html_to_text(raw)
    if ext in TEXT_EXT:
        return raw.strip()
    return ""


# --------------------------------------------------------------------------- #
# Manifest processing
# --------------------------------------------------------------------------- #

def _gather_paths(row):
    """Ordered list of source files for a filing: primary first, then exhibits."""
    paths = []
    primary = (row.get("primary_path") or "").strip()
    if primary:
        paths.append(primary)
    exhibits = (row.get("exhibit_paths") or "").strip()  # 8-K only; ';'-joined
    if exhibits:
        for ex in exhibits.split(";"):
            ex = ex.strip()
            if ex and os.path.splitext(ex)[1].lower() in (HTML_EXT | TEXT_EXT):
                paths.append(ex)
    return paths


def _safe(value):
    return re.sub(r"[^A-Za-z0-9._-]", "-", str(value))


def process(manifest_path, out_dir):
    inter_dir = os.path.join(out_dir, "intermediate")
    final_dir = os.path.join(out_dir, "final")
    for d in (inter_dir, final_dir):
        os.makedirs(d, exist_ok=True)

    with open(manifest_path, "r", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    if not rows:
        log.warning("empty manifest: %s", manifest_path)
        return []

    out_rows = []
    for row in rows:
        ticker = (row.get("ticker") or "UNKNOWN").strip()
        form = (row.get("form") or "filing").strip()
        date = (row.get("filing_date") or "").strip()
        acc = (row.get("accession") or "").strip()

        clean_name = f"{_safe(form)}__{_safe(date)}__{_safe(acc)}.txt"
        clean_path = os.path.join(inter_dir, ticker, clean_name)

        if os.path.exists(clean_path) and os.path.getsize(clean_path) > 0:
            with open(clean_path, "r", encoding="utf-8") as fh:
                char_count = len(fh.read())
            log.info("[%s] skip (done): %s", ticker, clean_name)
        else:
            paths = _gather_paths(row)
            if not paths:
                log.warning("[%s] no source files for %s %s", ticker, form, acc)
                row["clean_path"] = ""
                row["char_count"] = 0
                out_rows.append(row)
                continue

            parts = []
            for p in paths:
                txt = _read_file_text(p)
                if txt:
                    parts.append(f"[SOURCE: {os.path.basename(p)}]\n{txt}")
            if not parts:
                log.warning("[%s] no text extracted for %s %s", ticker, form, acc)
                row["clean_path"] = ""
                row["char_count"] = 0
                out_rows.append(row)
                continue

            combined = "\n\n".join(parts)
            os.makedirs(os.path.dirname(clean_path), exist_ok=True)
            with open(clean_path, "w", encoding="utf-8") as fh:
                fh.write(combined)
            char_count = len(combined)
            log.info("[%s] %s %s -> %d chars (%d file%s)", ticker, form, acc,
                     char_count, len(parts), "" if len(parts) == 1 else "s")

        row["clean_path"] = clean_path
        row["char_count"] = char_count
        out_rows.append(row)

    _write_manifest(out_rows, final_dir)
    done = sum(1 for r in out_rows if r.get("clean_path"))
    log.info("Done. %d/%d filings converted; manifest -> %s",
             done, len(out_rows), os.path.join(final_dir, "manifest_text.csv"))
    return out_rows


def _write_manifest(rows, final_dir):
    if not rows:
        return
    # original columns (from first row, minus the two we add) + clean_path/char_count
    base_fields = [k for k in rows[0].keys() if k not in ("clean_path", "char_count")]
    fields = base_fields + ["clean_path", "char_count"]
    out_path = os.path.join(final_dir, "manifest_text.csv")
    with open(out_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in fields})


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

def main():
    ap = argparse.ArgumentParser(
        description="Convert SEC filing HTML (8-K/10-K/10-Q) to clean text + augment manifest.")
    ap.add_argument("--manifest", required=True,
                    help="Path to the filing manifest CSV (e.g. data/8k/final/manifest.csv).")
    ap.add_argument("--out-dir", default=None,
                    help="Output base dir (default: the manifest's base dir, i.e. two levels up).")
    args = ap.parse_args()

    out_dir = args.out_dir or os.path.dirname(os.path.dirname(os.path.abspath(args.manifest)))
    setup_logging(out_dir)
    log.info("Converting filings from %s", args.manifest)
    process(args.manifest, out_dir)


if __name__ == "__main__":
    main()
