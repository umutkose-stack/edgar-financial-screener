# EDGAR Financial Screener — SEC XBRL ETL & Interactive Analytics

An end-to-end, zero-dependency Python ETL pipeline, staging-validated CI data quality gate, and interactive static financial screener built on **publicly available U.S. SEC EDGAR XBRL filings** (`10-K` and `10-Q` Company Facts API).

**[Live Interactive Screener →](https://umutkose-stack.github.io/edgar-financial-screener/)**

![EDGAR Financial Screener Overview](docs/edgar-screener-overview.png)
![EDGAR Company Deep Dive & Peer Similarity](docs/edgar-screener-detail.png)

## Engineering Highlights

- **Public SEC Data & Zero External Runtime Dependencies:** Pulls directly from the official U.S. SEC EDGAR XBRL API (`https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json`) using **only Python 3.10+ standard library** (`urllib`, `json`, `csv`, `unittest`). No proprietary market data redistribution, no paid API keys, no external JS CDNs.
- **Multi-Tag US-GAAP Normalization & Amendment Precedence (`scripts/fetch_edgar.py`):** Resolves accounting taxonomy transitions (e.g., ASC 606 `SalesRevenueNet` → `RevenueFromContractWithCustomerExcludingAssessedTax`) across priority-ordered tag lists while giving precedence to the latest `filed` date so restated `10-K/A` and `10-Q/A` filings override earlier entries.
- **Same-Tag Quarterly De-Cumulation & Strict Period Alignment:** Reconstructs missing discrete quarters from cumulative YTD/annual reports (`Q2 = 6M − Q1`, `Q3 = 9M − 6M` or `9M − Q1 − Q2`, `Q4 = 10-K − 9M`) using matching US-GAAP tags, validates 4-quarter and 8-quarter contiguity, and requires exact period alignment across TTM income/cash-flow and balance-sheet snapshots so ratios never mix mismatched fiscal dates.
- **Staging-Validated CI Data Quality Gate (`scripts/check_data.py` & `.github/workflows/update-edgar.yml`):** Fetches into `data_staging/`, validates schema, uniqueness, cross-file consistency (`summary.json`, `companies/*.json`, `screener_export.csv`), missing-field thresholds, and systemic anomaly ratios (`>20%` flagged -> hard block) before atomically replacing `data/`.
- **Z-Score Cosine Peer Similarity:** Standardizes fundamental ratios across the tracked universe to rank the top 3 fundamentally closest peers for any selected company.
- **Excel-Safe CSV Export & Editorial Zero-Server UI (`index.html`):** Multi-rule screener, strategy presets, custom SVG quarterly bar charts, dark/light theme, and UTF-8 BOM CSV export with spreadsheet formula-injection and embedded line-break protection.

## Quick Start

```bash
# 1. Run offline unit tests (16 tests, zero network calls)
python -X utf8 -m unittest discover -s tests -v

# 2. Fetch fresh SEC EDGAR XBRL filings (SEC Fair Access requires a reachable contact email)
python -X utf8 scripts/fetch_edgar.py --user-agent "MyResearchApp/1.0 (your-real-contact@your-domain.tld)"

# 3. Run data quality gate
python -X utf8 scripts/check_data.py --fail-on-block

# 4. Serve the interactive screener locally
python -m http.server 8000
# Open http://localhost:8000
```

> **GitHub Actions Setup:** Add a repository variable `SEC_USER_AGENT` (Settings → Secrets and variables → Actions → Variables) with a descriptive identifier and reachable contact email per [SEC Fair Access](https://www.sec.gov/about/developer-resources).

## Disclaimer & License

- **Data Provenance:** All corporate financial figures are extracted from publicly available U.S. Securities and Exchange Commission (SEC) EDGAR corporate filings. Provided strictly for engineering demonstration and research — not investment advice.
- **License:** MIT — see [LICENSE](LICENSE).
