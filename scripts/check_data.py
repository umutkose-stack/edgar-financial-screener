"""
Automated Rollback-Safe Data Quality Gate for EDGAR Financial Screener.

Validates a candidate dataset directory (summary.json + companies/*.json + screener_export.csv)
both standalone (schema, completeness, duplicate tickers, systemic anomaly ratio, cross-file
integrity) and against the previous published baseline (--previous or git HEAD:data/summary.json).

Two severity levels:
  - blocked: Dataset fails hard integrity/completeness/systemic checks -> reject publication.
  - warn:    Dataset is healthy overall, but isolated company anomalies are surfaced.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import os
import subprocess
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"

MIN_COUNT_RATIO = 0.90
MAX_MISSING_REV_RATIO = 0.20
MAX_MISSING_PERIOD_RATIO = 0.20
MAX_MISSING_REV_JUMP = 0.15
MAX_FAILED_RATIO = 0.20
MAX_PERIOD_REGRESS_RATIO = 0.10
MAX_ANOMALY_RATIO = 0.20
REVENUE_JUMP_FACTOR = 2.0

NUMERIC_FIELDS = (
    "revenue_ttm",
    "operating_income_ttm",
    "net_income_ttm",
    "ocf_ttm",
    "fcf_ttm",
    "op_margin",
    "net_margin",
    "fcf_margin",
    "roe",
    "rev_growth_yoy",
    "debt_to_equity",
    "cash_to_debt",
)


EXPECTED_CSV_HEADERS = [
    "ticker",
    "name",
    "sector",
    "last_period",
    "last_period_end",
    "ttm_basis",
    "revenue_ttm",
    "operating_income_ttm",
    "net_income_ttm",
    "fcf_ttm",
    "op_margin",
    "net_margin",
    "fcf_margin",
    "roe",
    "rev_growth_yoy",
    "debt_to_equity",
    "cash_to_debt",
    "assets",
    "equity",
    "cash",
    "long_term_debt",
]


def _is_valid_iso_date(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        dt.date.fromisoformat(value)
        return True
    except ValueError:
        return False


def _missing_fraction(rows: list[dict[str, Any]], key: str) -> float:
    if not rows:
        return 1.0
    return sum(1 for r in rows if r.get(key) is None) / len(rows)


def evaluate_dataset(
    new: dict[str, Any],
    old: dict[str, Any] | None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    blocks: list[str] = []
    warnings: list[dict[str, str]] = []
    notes: list[str] = []

    new_rows = new.get("companies") or []
    old_rows = (old or {}).get("companies") or []
    failed_list = new.get("failed") or []

    if not new_rows:
        blocks.append("No companies were fetched in the new dataset.")
        return {
            "checked_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
            "status": "blocked",
            "blocks": blocks,
            "warnings": warnings,
            "notes": notes,
            "stats": {"company_count": 0, "failed_count": len(failed_list), "warning_count": 0, "block_count": len(blocks)},
        }

    # --- Standalone schema, uniqueness, completeness, and cross-artifact checks ---
    seen_tickers: set[str] = set()
    duplicate_tickers: list[str] = []
    non_finite_found = 0
    flagged_tickers: set[str] = set()

    for row in new_rows:
        ticker = row.get("ticker")
        if not isinstance(ticker, str) or not ticker:
            blocks.append("Encountered company record with missing ticker.")
            continue
        if ticker in seen_tickers:
            duplicate_tickers.append(ticker)
        seen_tickers.add(ticker)

        lpe = row.get("last_period_end")
        if lpe is not None and not _is_valid_iso_date(lpe):
            blocks.append(f"{ticker}: invalid last_period_end date format ({lpe!r}).")

        for nf in NUMERIC_FIELDS:
            v = row.get(nf)
            if v is not None and (not isinstance(v, (int, float)) or not math.isfinite(v)):
                non_finite_found += 1

        op_m = row.get("op_margin")
        if op_m is not None and (op_m > 95.0 or op_m < -100.0):
            flagged_tickers.add(ticker)
            warnings.append(
                {
                    "ticker": ticker,
                    "kind": "extreme_margin",
                    "text": f"Operating margin out of expected bounds ({op_m:.1f}%).",
                }
            )
        if row.get("operating_income_proxy"):
            notes.append(f"{ticker}: Pre-tax income used as operating income proxy (no OperatingIncomeLoss XBRL tag).")

    if duplicate_tickers:
        blocks.append(f"Duplicate tickers in summary.json: {sorted(set(duplicate_tickers))}.")
    if non_finite_found:
        blocks.append(f"Found {non_finite_found} non-finite numeric value(s) in summary.json.")

    total_attempted = len(new_rows) + len(failed_list)
    if total_attempted > 0 and (len(failed_list) / total_attempted) > MAX_FAILED_RATIO:
        blocks.append(f"Fetch failure rate too high: {len(failed_list)}/{total_attempted} companies failed.")

    miss_rev = _missing_fraction(new_rows, "revenue_ttm")
    if miss_rev > MAX_MISSING_REV_RATIO:
        blocks.append(f"Missing TTM revenue fraction is too high ({miss_rev*100:.1f}% > {MAX_MISSING_REV_RATIO*100:.0f}%).")

    miss_period = _missing_fraction(new_rows, "last_period_end")
    if miss_period > MAX_MISSING_PERIOD_RATIO:
        blocks.append(f"Missing filing period end fraction is too high ({miss_period*100:.1f}% > {MAX_MISSING_PERIOD_RATIO*100:.0f}%).")

    if data_dir is not None:
        companies_dir = data_dir / "companies"
        summary_by_tk = {r["ticker"]: r for r in new_rows if isinstance(r.get("ticker"), str)}
        missing_details = []
        corrupt_details = []
        for t in sorted(seen_tickers):
            p = companies_dir / f"{t}.json"
            if not p.is_file():
                missing_details.append(t)
                continue
            try:
                detail = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(detail, dict) or detail.get("ticker") != t:
                    corrupt_details.append(f"{t} (ticker mismatch)")
                elif detail.get("last_period_end") != summary_by_tk[t].get("last_period_end"):
                    corrupt_details.append(f"{t} (period mismatch)")
                elif detail.get("revenue_ttm") != summary_by_tk[t].get("revenue_ttm"):
                    corrupt_details.append(f"{t} (revenue mismatch)")
            except Exception:  # noqa: BLE001
                corrupt_details.append(f"{t} (invalid JSON)")
        if missing_details:
            blocks.append(f"Missing per-company detail JSON file(s): {missing_details[:5]}.")
        if corrupt_details:
            blocks.append(f"Invalid per-company detail JSON file(s): {corrupt_details[:5]}.")

        csv_path = data_dir / "screener_export.csv"
        if not csv_path.is_file():
            blocks.append("Missing screener_export.csv in dataset directory.")
        else:
            with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
                csv_rows = list(csv.reader(fh))
            if not csv_rows or csv_rows[0] != EXPECTED_CSV_HEADERS:
                blocks.append("CSV header mismatch in screener_export.csv.")
            else:
                bad_col_rows = [i for i, r in enumerate(csv_rows[1:], start=2) if len(r) != len(EXPECTED_CSV_HEADERS)]
                csv_tickers = [r[0] for r in csv_rows[1:] if r]
                if bad_col_rows:
                    blocks.append(f"CSV malformed column count at line(s): {bad_col_rows[:5]}.")
                elif len(csv_rows) - 1 != len(new_rows) or set(csv_tickers) != seen_tickers:
                    blocks.append(
                        f"CSV content mismatch: screener_export.csv tickers do not match summary.json ({len(csv_tickers)} vs {len(seen_tickers)})."
                    )

    # --- Baseline diff checks ---
    if not old_rows:
        notes.append("Initial baseline run — no previous published dataset to compare against.")
    else:
        if len(new_rows) < MIN_COUNT_RATIO * len(old_rows):
            blocks.append(f"Company count dropped from {len(old_rows)} to {len(new_rows)} (< 90% threshold).")

        miss_old = _missing_fraction(old_rows, "revenue_ttm")
        if miss_rev - miss_old > MAX_MISSING_REV_JUMP:
            blocks.append(
                f"Missing TTM revenue fraction jumped from {miss_old*100:.1f}% to {miss_rev*100:.1f}%."
            )

        old_by_ticker = {r["ticker"]: r for r in old_rows if "ticker" in r}
        for missing_t in sorted(set(old_by_ticker) - seen_tickers):
            flagged_tickers.add(missing_t)
            warnings.append(
                {
                    "ticker": missing_t,
                    "kind": "missing_company",
                    "text": "Present in previous baseline but missing from the latest run.",
                }
            )

        regressed = 0
        for row in new_rows:
            ticker = row.get("ticker")
            prev = old_by_ticker.get(ticker)
            if not prev:
                continue
            new_end = row.get("last_period_end")
            old_end = prev.get("last_period_end")
            if new_end and old_end and new_end < old_end:
                regressed += 1
                flagged_tickers.add(ticker)
                warnings.append(
                    {
                        "ticker": ticker,
                        "kind": "period_regression",
                        "text": f"Latest filing period regressed ({old_end} -> {new_end}).",
                    }
                )
            elif new_end and old_end and new_end == old_end:
                r_new = row.get("revenue_ttm")
                r_old = prev.get("revenue_ttm")
                if (
                    isinstance(r_new, (int, float))
                    and isinstance(r_old, (int, float))
                    and math.isfinite(r_new)
                    and math.isfinite(r_old)
                    and r_new > 0
                    and r_old > 0
                ):
                    ratio = max(r_new / r_old, r_old / r_new)
                    if ratio > REVENUE_JUMP_FACTOR:
                        flagged_tickers.add(ticker)
                        warnings.append(
                            {
                                "ticker": ticker,
                                "kind": "revenue_jump",
                                "text": (
                                    f"Same-period TTM revenue shifted by {ratio:.2f}x "
                                    f"(${r_old/1e9:.2f}B -> ${r_new/1e9:.2f}B)."
                                ),
                            }
                        )

        if regressed / len(new_rows) > MAX_PERIOD_REGRESS_RATIO:
            blocks.append(f"{regressed}/{len(new_rows)} companies regressed to an older filing period.")

    # Systemic anomaly threshold: if >20% of companies triggered anomalies, block publication
    if len(flagged_tickers) / len(new_rows) > MAX_ANOMALY_RATIO:
        blocks.append(
            f"Systemic anomaly rate exceeded threshold: {len(flagged_tickers)}/{len(new_rows)} companies flagged."
        )

    status = "blocked" if blocks else ("warn" if warnings else "pass")
    return {
        "checked_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
        "status": status,
        "blocks": blocks,
        "warnings": warnings,
        "notes": notes,
        "stats": {
            "company_count": len(new_rows),
            "failed_count": len(failed_list),
            "warning_count": len(warnings),
            "block_count": len(blocks),
        },
    }


def load_previous_summary(previous_path: str | None) -> tuple[dict[str, Any] | None, str | None]:
    """
    Returns (summary_dict_or_None, error_message_or_None).
    An explicit --previous file that fails to parse returns an error instead of silently
    falling back to initial-baseline mode.
    """
    if previous_path:
        p = Path(previous_path)
        if not p.exists():
            return None, None
        try:
            parsed = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(parsed, dict) or not isinstance(parsed.get("companies"), list):
                return None, f"Previous baseline {p} is missing a valid 'companies' list."
            return parsed, None
        except Exception as exc:  # noqa: BLE001
            return None, f"Failed to parse explicit previous baseline {p}: {exc}"
    try:
        raw = subprocess.check_output(
            ["git", "-C", str(ROOT), "show", "HEAD:data/summary.json"],
            stderr=subprocess.DEVNULL,
        )
        return json.loads(raw.decode("utf-8")), None
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None, None
    except Exception as exc:  # noqa: BLE001
        return None, f"Failed to decode git HEAD baseline data/summary.json: {exc}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate SEC EDGAR dataset before publishing.")
    parser.add_argument("--current", default=str(DATA_DIR / "summary.json"))
    parser.add_argument("--previous", default=None)
    parser.add_argument("--out", default=str(DATA_DIR / "data_check.json"))
    parser.add_argument("--fail-on-block", action="store_true")
    args = parser.parse_args(argv)

    current_path = Path(args.current)
    try:
        current = json.loads(current_path.read_text(encoding="utf-8")) if current_path.exists() else {}
    except Exception as exc:  # noqa: BLE001
        current = {}
        parse_err = f"Failed to parse candidate summary {current_path}: {exc}"
    else:
        parse_err = None

    previous, prev_err = load_previous_summary(args.previous)
    report = evaluate_dataset(current, previous, data_dir=current_path.parent)
    if parse_err:
        report["blocks"].insert(0, parse_err)
        report["status"] = "blocked"
        report["stats"]["block_count"] = len(report["blocks"])
    if prev_err:
        report["blocks"].append(prev_err)
        report["status"] = "blocked"
        report["stats"]["block_count"] = len(report["blocks"])

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with Path(gh_out).open("a", encoding="utf-8") as fh:
            fh.write(f"blocked={'true' if report['status'] == 'blocked' else 'false'}\n")
            fh.write(f"status={report['status']}\n")

    print(
        f"Data check status: {report['status'].upper()} "
        f"(companies={report['stats']['company_count']}, "
        f"warnings={len(report['warnings'])}, blocks={len(report['blocks'])})"
    )
    if report["status"] == "blocked" and args.fail_on_block:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
