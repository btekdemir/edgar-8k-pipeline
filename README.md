# SEC EDGAR 8-K Collection Pipeline

Collects **8-K filings** (and their `EX-99.x` exhibits) for a configurable list
of US tickers from SEC EDGAR, and writes a structured **manifest** for
integration into FinStreamAI.

Part of the FinMultiHop data-collection effort (US side). Fully public and
free — **no API key, no Capital IQ**.

---

## Data source

| | |
|---|---|
| **Provider** | U.S. Securities and Exchange Commission (SEC), EDGAR |
| **Coverage** | 8-K "current report" filings for US public companies |
| **Cost** | Free, public |
| **Authentication** | None. SEC requires only a descriptive `User-Agent` header containing a real contact email (sent publicly; not a secret). |

### API endpoints used

1. **Ticker → CIK map** — `https://www.sec.gov/files/company_tickers.json`
2. **Company filings** — `https://data.sec.gov/submissions/CIK##########.json`
   (older filings paginate under `filings.files`)
3. **Filing index** (to find exhibits) —
   `https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/index.json`
4. **Documents** —
   `https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/{document}`

### Rate limits

SEC fair-access policy allows roughly **10 requests/second** and requires a
valid contact email in the `User-Agent`. The pipeline sleeps
`request_pause_seconds` (default `0.15`) between every request to stay well
under the limit. Exceeding it can get your IP throttled.

### Update frequency

8-Ks are filed on an event-driven basis (no fixed schedule). For ongoing
updates, re-run the pipeline periodically (e.g. daily) — it **resumes
gracefully**, skipping documents already on disk and only fetching new ones.

---

## Output schema

Written to `<base_dir>/final/`:

- **`manifest.json`** — full nested records (includes the per-filing exhibit list)
- **`manifest.csv`** — the same data flattened for quick inspection

Per-filing record (`manifest.json`):

| field | description |
|---|---|
| `ticker` | Company ticker |
| `cik` | SEC Central Index Key |
| `form` | Always `8-K` |
| `filing_date` | Filing date (`YYYY-MM-DD`) |
| `items` | 8-K item codes, e.g. `2.02,9.01` |
| `is_earnings` | `true` if Item 2.02 (earnings) is present |
| `accession` | SEC accession number |
| `filing_index_url` | URL of the filing folder |
| `primary_url` / `primary_path` | URL and local path of the 8-K body |
| `exhibits` | List of `{type, url, path}` for each `EX-99.x` exhibit |

In `manifest.csv` the exhibit list is flattened to `exhibit_count`,
`exhibit_types` and `exhibit_paths` (semicolon-separated).

---

## Data storage layout

```
<base_dir>/
├── raw/<TICKER>/...        # downloaded 8-K bodies + EX-99.x exhibits (raw HTML)
├── intermediate/          # reserved for the text-cleaning stage (next phase)
└── final/
    ├── manifest.json
    └── manifest.csv
```

Raw documents are retained so preprocessing can be re-run without
re-collecting from SEC.

---

## How to run (from a clean clone)

```bash
git clone <repo-url>
cd edgar-8k-pipeline

python -m venv .venv && source .venv/bin/activate   # optional
pip install -r requirements.txt

# 1. Copy the config template and set sec.contact_email to your real email.
cp config.example.yaml config.yaml

# 2. Run:
python edgar_8k.py --config config.yaml
python edgar_10k.py --config config.yaml
python edgar_10q.py --config config.yaml
python filings_to_text.py --manifest data/8k/final/manifest.csv
```

`config.yaml` is gitignored (it can hold personal values like your contact
email); edit `config.example.yaml` if you want to change a default that
should ship with the repo.

Output appears under `./data/8k/`, `./data/10k/`, `./data/10q/` (configurable
via `storage.base_dir`, `storage.base_dir_10k`, `storage.base_dir_10q`). See
`metadata.yaml` for the full data-source / output / storage documentation.

### Running inside a notebook / Colab

`argparse` does not work in notebooks, so call the function directly instead of
running the file as a script:

```python
from edgar_8k import collect

manifest = collect(
    tickers=["AAPL", "MSFT", "NVDA"],
    email="you@ed.ac.uk",
    base_dir="./data/8k",
    since="2018-01-01",
    fetch_exhibits_flag=True,
    download_docs=True,
)
```

---

## Configuration

All parameters live in `config.yaml` (nothing is hardcoded in the logic):
contact email, request pause, ticker list, `since` date, `earnings_only`,
`fetch_exhibits`, `download_docs`, and `base_dir`. See the comments in that
file.

## Logging

Progress and failures are logged to the console and to
`<base_dir>/collection.log`.

## Resumption capability

The pipeline resumes gracefully after an interruption without a separate
checkpoint file, via **idempotent writes**:

- `download()` (in each `edgar_*.py`) checks whether the destination file
  already exists and is non-empty before hitting the network, and skips it if
  so. Re-running the script after a crash, a `Ctrl-C`, or simply the next day
  therefore only fetches documents that are not already on disk.
- The manifest (`final/manifest.json` / `.csv`) is rewritten **after each
  ticker** (not just at the end), so progress is never lost mid-run, and a
  full re-run always reflects the current true state of everything collected
  so far -- there is nothing to "merge" or reconcile.
- Because there is no `since` bookkeeping between runs (the filter is always
  applied fresh against the SEC API), the same command can be re-run on a
  schedule (e.g. daily) to pick up newly filed 8-Ks/10-Ks/10-Qs and it will
  behave identically to a first run, just faster (most files already skip).

## Limitations

- The 8-K **body** is often a short cover page; the substantive content
  (earnings releases, deal announcements) lives in the `EX-99.x` exhibits,
  which is why `fetch_exhibits` is on by default.
- Downloaded files are **raw HTML**; `filings_to_text.py` performs the text
  extraction / cleaning stage, writing to `intermediate/` and
  `final/manifest_text.csv`.
- Every re-run re-fetches each ticker's **full filing history** from SEC
  (paginated `submissions` JSON) before filtering by `since` and skipping
  existing downloads -- this is correct and safe, but means request volume
  grows slowly over time as filing history accumulates, not just with new
  filings.
- Dependencies are intentionally minimal (`requests`, `PyYAML`,
  `beautifulsoup4`). Verify these versions are compatible with the
  FinStreamAI environment (Python 3.8 / Airflow 2.8.1 / PySpark 3.5.1) before
  integration.
- `data/` is not yet migrated to external storage (see `metadata.yaml` ->
  `storage_policy`); this must happen before submitting to the
  finstream-integration repo.
