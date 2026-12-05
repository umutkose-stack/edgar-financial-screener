"""
SEC EDGAR XBRL Financial ETL Pipeline (Public U.S. SEC Corporate Filings).

Fetches official US-GAAP company facts from the U.S. SEC EDGAR API
(https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json), resolves multi-tag
accounting transitions (e.g., ASC 606), deduplicates amended/comparative filings
by latest filing date, de-cumulates YTD and 10-K periods into standalone quarters
using same-tag accounting consistency, enforces strict period alignment across
TTM and balance-sheet ratios, ranks fundamentally similar peers, and exports
JSON + Excel-safe CSV datasets.

Zero external Python dependencies (Python 3.10+ standard library only).
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
ALLOWED_FORMS = {"10-K", "10-Q", "10-K/A", "10-Q/A"}
MIN_DELAY_SECONDS = 0.15
TICKER_RE = re.compile(r"^[A-Z0-9._-]{1,12}$")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
DISALLOWED_DOMAINS = {"example.com", "example.org", "example.net", "test.com", "invalid", "localhost"}

# Priority-ordered US-GAAP tag lists for multi-year continuity across taxonomy updates.
DURATION_TAGS: dict[str, list[str]] = {
    "revenue": [
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "RegulatedAndUnregulatedOperatingRevenue",
    ],
    "operating_income": [
        "OperatingIncomeLoss",
    ],
    "pretax_income": [
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
    ],
    "net_income": [
        "NetIncomeLoss",
        "ProfitLoss",
    ],
    "operating_cf": [
        "NetCashProvidedByUsedInOperatingActivities",
    ],
    "capex": [
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PaymentsToAcquireProductiveAssets",
        "PaymentsToAcquireOtherPropertyPlantAndEquipment",
        "PaymentsToAcquirePropertyPlantAndEquipmentAndIntangibleAssets",
    ],
}

INSTANT_TAGS: dict[str, list[str]] = {
    "assets": ["Assets"],
    "equity": [
        "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    ],
    "cash": [
        "CashAndCashEquivalentsAtCarryingValue",
        "CashCashEquivalentsAndShortTermInvestments",
    ],
    "long_term_debt": [
        "LongTermDebtNoncurrent",
        "LongTermDebt",
        "LongTermDebtAndCapitalLeaseObligations",
    ],
}

PEER_FEATURES = [
    "op_margin",
    "net_margin",
    "fcf_margin",
    "roe",
    "rev_growth_yoy",
    "debt_to_equity",
]


def parse_iso_date(value: str | None) -> dt.date | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return dt.date.fromisoformat(value[:10])
    except ValueError:
        return None


def safe_round(value: float | None, digits: int = 2) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(float(value), digits)


def sanitize_csv_cell(value: Any) -> Any:
    """
    Prevent spreadsheet formula injection and embedded record breaks on string cells.
    Numeric values remain native numbers for clean spreadsheet typing.
    """
    if isinstance(value, str):
        cleaned = value.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
        stripped = cleaned.lstrip(" \t")
        if (cleaned and cleaned[0] in ("=", "+", "-", "@", "\t")) or (
            stripped and stripped[0] in ("=", "+", "-", "@")
        ):
            return "'" + cleaned
        return cleaned
    return value


def calendar_quarter_label(end_date: dt.date) -> str:
    # Shift early-January 52/53-week fiscal closes (Jan 1-7) back to Q4 of the prior year
    # to avoid duplicate Q1 labels on retailers/tech companies with 52/53-week calendars.
    effective = end_date - dt.timedelta(days=7) if (end_date.month == 1 and end_date.day <= 7) else end_date
    quarter = (effective.month - 1) // 3 + 1
    return f"{effective.year}-Q{quarter}"


def validate_ticker(ticker: str) -> str:
    tk = str(ticker or "").strip().upper()
    if not TICKER_RE.match(tk):
        raise ValueError(f"Invalid ticker symbol: {ticker!r}")
    return tk


def validate_user_agent(ua: str | None) -> str:
    if not ua or len(ua.strip()) < 12:
        raise SystemExit(
            "SEC EDGAR Fair Access requires a descriptive User-Agent with a reachable contact email.\n"
            "Pass --user-agent \"AppName/1.0 (real-contact@your-domain.tld)\" or set SEC_USER_AGENT."
        )
    cleaned = ua.strip()
    match = EMAIL_RE.search(cleaned)
    if not match:
        raise SystemExit("SEC EDGAR User-Agent must include a valid contact email address.")
    email = match.group(0).lower()
    domain = match.group(1).lower()
    if (
        domain in DISALLOWED_DOMAINS
        or domain.startswith("example.")
        or ".example." in domain
        or any(domain.endswith("." + d) for d in DISALLOWED_DOMAINS)
        or "noreply" in email
        or "no-reply" in email
    ):
        raise SystemExit(
            f"SEC EDGAR Fair Access rejects placeholder or noreply contact addresses ({email}). "
            "Provide a reachable contact email via --user-agent or SEC_USER_AGENT."
        )
    return cleaned


def _retry_after_seconds(headers: Any, default_wait: float) -> float:
    try:
        raw = headers.get("Retry-After") if headers else None
        if raw is not None:
            parsed = float(raw)
            if math.isfinite(parsed) and parsed > 0:
                return max(MIN_DELAY_SECONDS, min(parsed, 30.0))
    except (TypeError, ValueError):
        pass
    return max(MIN_DELAY_SECONDS, default_wait)


def fetch_company_facts(
    cik: str,
    user_agent: str,
    timeout: int = 25,
    max_retries: int = 3,
) -> dict[str, Any]:
    cik10 = str(cik).strip().zfill(10)
    url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json"
    headers = {
        "User-Agent": user_agent,
        "Accept": "application/json",
    }
    last_err: Exception | None = None
    for attempt in range(max_retries):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                time.sleep(_retry_after_seconds(exc.headers, 1.0 * (2**attempt)))
                continue
            raise
        except (urllib.error.URLError, TimeoutError) as exc:
            last_err = exc
            if attempt < max_retries - 1:
                time.sleep(1.0 * (2**attempt))
                continue
            raise
    raise RuntimeError(f"Failed to fetch SEC facts for CIK {cik10}: {last_err}")


def extract_duration_facts(
    us_gaap: dict[str, Any],
    tag_list: list[str],
) -> list[dict[str, Any]]:
    """
    Collect USD duration facts across priority-ordered US-GAAP tags.
    For each unique (start, end) period, prefer the latest filed date so amendments
    and restatements override prior filings, breaking ties by tag priority.
    """
    best_by_period: dict[tuple[dt.date, dt.date], tuple[str, int, dict[str, Any]]] = {}
    for priority, tag in enumerate(tag_list):
        tag_obj = us_gaap.get(tag)
        if not isinstance(tag_obj, dict):
            continue
        entries = tag_obj.get("units", {}).get("USD") or []
        for item in entries:
            form = item.get("form")
            if form not in ALLOWED_FORMS:
                continue
            start_d = parse_iso_date(item.get("start"))
            end_d = parse_iso_date(item.get("end"))
            val = item.get("val")
            if start_d is None or end_d is None or end_d <= start_d:
                continue
            if not isinstance(val, (int, float)) or not math.isfinite(val):
                continue
            filed = str(item.get("filed") or "")
            key = (start_d, end_d)
            cand_rank = (filed, -priority)
            prev = best_by_period.get(key)
            if prev is None or cand_rank > (prev[0], prev[1]):
                record = {
                    "start": start_d,
                    "end": end_d,
                    "days": (end_d - start_d).days,
                    "val": float(val),
                    "filed": filed,
                    "form": form,
                    "tag": tag,
                    "derived": False,
                }
                best_by_period[key] = (filed, -priority, record)
    return [entry[2] for entry in best_by_period.values()]


def extract_instant_facts(
    us_gaap: dict[str, Any],
    tag_list: list[str],
) -> dict[dt.date, dict[str, Any]]:
    """Collect USD instant balance-sheet facts keyed by period end date."""
    best_by_end: dict[dt.date, tuple[str, int, dict[str, Any]]] = {}
    for priority, tag in enumerate(tag_list):
        tag_obj = us_gaap.get(tag)
        if not isinstance(tag_obj, dict):
            continue
        entries = tag_obj.get("units", {}).get("USD") or []
        for item in entries:
            form = item.get("form")
            if form not in ALLOWED_FORMS:
                continue
            end_d = parse_iso_date(item.get("end"))
            val = item.get("val")
            if end_d is None or not isinstance(val, (int, float)) or not math.isfinite(val):
                continue
            filed = str(item.get("filed") or "")
            cand_rank = (filed, -priority)
            prev = best_by_end.get(end_d)
            if prev is None or cand_rank > (prev[0], prev[1]):
                best_by_end[end_d] = (
                    filed,
                    -priority,
                    {
                        "end": end_d,
                        "val": float(val),
                        "filed": filed,
                        "form": form,
                        "tag": tag,
                    },
                )
    return {end_d: entry[2] for end_d, entry in best_by_end.items()}


def _find_matching_period(
    candidates: list[dict[str, Any]],
    target_start: dt.date,
    target_end_min: dt.date | None = None,
    target_end_max: dt.date | None = None,
    required_tag: str | None = None,
    start_tol_days: int = 7,
) -> dict[str, Any] | None:
    matched = []
    for c in candidates:
        if required_tag is not None and c["tag"] != required_tag:
            continue
        if abs((c["start"] - target_start).days) > start_tol_days:
            continue
        if target_end_min is not None and c["end"] < target_end_min:
            continue
        if target_end_max is not None and c["end"] > target_end_max:
            continue
        matched.append(c)
    if not matched:
        return None
    matched.sort(key=lambda r: (r["end"], r["filed"]), reverse=True)
    return matched[0]


def _find_quarter_near(quarters: dict[dt.date, dict[str, Any]], target_end: dt.date, tol_days: int = 10) -> dt.date | None:
    for q_end in quarters:
        if abs((q_end - target_end).days) <= tol_days:
            return q_end
    return None


def _maybe_insert_derived(quarters: dict[dt.date, dict[str, Any]], candidate: dict[str, Any]) -> None:
    """
    Insert a derived standalone quarter if no direct quarter exists near that end date,
    or if a strictly newer restated filing supersedes an older direct entry with matching span.
    """
    existing_end = _find_quarter_near(quarters, candidate["end"])
    if existing_end is None:
        quarters[candidate["end"]] = candidate
        return
    existing = quarters[existing_end]
    # Only supersede an existing entry if the derived filing is strictly newer
    # and represents the exact same quarter span (within ±5 days).
    if (
        candidate["filed"] > existing["filed"]
        and abs((candidate["start"] - existing["start"]).days) <= 5
        and abs((candidate["end"] - existing["end"]).days) <= 5
    ):
        del quarters[existing_end]
        quarters[candidate["end"]] = candidate


def decumulate_quarters(facts: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Reconstruct discrete standalone quarters (~70-112 days) from direct 10-Q quarters,
    6M/9M YTD cumulative reports, and 10-K annual reports (Q4 = 12M - 9M).
    Requires same-tag pairing when subtracting YTD/annual cumulative values to avoid
    cross-tag accounting scope mismatches.
    """
    direct_q: dict[dt.date, dict[str, Any]] = {}
    ytd_6m: list[dict[str, Any]] = []
    ytd_9m: list[dict[str, Any]] = []
    annuals_by_end: dict[dt.date, dict[str, Any]] = {}

    for f in facts:
        days = f["days"]
        if 70 <= days <= 112:
            prev = direct_q.get(f["end"])
            if prev is None or f["filed"] > prev["filed"]:
                direct_q[f["end"]] = f
        elif 160 <= days <= 205:
            ytd_6m.append(f)
        elif 250 <= days <= 295:
            ytd_9m.append(f)
        elif 340 <= days <= 385:
            prev = annuals_by_end.get(f["end"])
            if prev is None or f["filed"] > prev["filed"]:
                annuals_by_end[f["end"]] = f

    quarters = dict(direct_q)
    q_direct_list = list(direct_q.values())

    # Reconstruct Q2 = 6M - Q1 (same US-GAAP tag).
    for p6 in ytd_6m:
        q1 = _find_matching_period(
            q_direct_list,
            target_start=p6["start"],
            target_end_min=p6["end"] - dt.timedelta(days=115),
            target_end_max=p6["end"] - dt.timedelta(days=70),
            required_tag=p6["tag"],
        )
        if q1 is not None:
            q2_start = q1["end"] + dt.timedelta(days=1)
            _maybe_insert_derived(
                quarters,
                {
                    "start": q2_start,
                    "end": p6["end"],
                    "days": (p6["end"] - q2_start).days,
                    "val": p6["val"] - q1["val"],
                    "filed": max(p6["filed"], q1["filed"]),
                    "form": p6["form"],
                    "tag": p6["tag"],
                    "derived": True,
                },
            )

    # Reconstruct Q3 = 9M - 6M, or fallback Q3 = 9M - Q1 - Q2 when 6M is absent (same US-GAAP tag).
    for p9 in ytd_9m:
        p6 = _find_matching_period(
            ytd_6m,
            target_start=p9["start"],
            target_end_min=p9["end"] - dt.timedelta(days=115),
            target_end_max=p9["end"] - dt.timedelta(days=70),
            required_tag=p9["tag"],
        )
        if p6 is not None:
            q3_start = p6["end"] + dt.timedelta(days=1)
            _maybe_insert_derived(
                quarters,
                {
                    "start": q3_start,
                    "end": p9["end"],
                    "days": (p9["end"] - q3_start).days,
                    "val": p9["val"] - p6["val"],
                    "filed": max(p9["filed"], p6["filed"]),
                    "form": p9["form"],
                    "tag": p9["tag"],
                    "derived": True,
                },
            )
            continue

        # Fallback: 9M - Q1 - Q2 if both standalone Q1 and Q2 exist for the same tag
        q1 = _find_matching_period(
            q_direct_list,
            target_start=p9["start"],
            target_end_min=p9["start"] + dt.timedelta(days=70),
            target_end_max=p9["start"] + dt.timedelta(days=115),
            required_tag=p9["tag"],
        )
        if q1 is not None:
            q2 = _find_matching_period(
                list(quarters.values()),
                target_start=q1["end"] + dt.timedelta(days=1),
                target_end_min=p9["end"] - dt.timedelta(days=115),
                target_end_max=p9["end"] - dt.timedelta(days=70),
                required_tag=p9["tag"],
            )
            if q2 is not None:
                q3_start = q2["end"] + dt.timedelta(days=1)
                _maybe_insert_derived(
                    quarters,
                    {
                        "start": q3_start,
                        "end": p9["end"],
                        "days": (p9["end"] - q3_start).days,
                        "val": p9["val"] - q1["val"] - q2["val"],
                        "filed": max(p9["filed"], q1["filed"], q2["filed"]),
                        "form": p9["form"],
                        "tag": p9["tag"],
                        "derived": True,
                    },
                )

    # Reconstruct Q4 = 12M (10-K) - 9M YTD (same US-GAAP tag).
    for ann in annuals_by_end.values():
        p9 = _find_matching_period(
            ytd_9m,
            target_start=ann["start"],
            target_end_min=ann["end"] - dt.timedelta(days=115),
            target_end_max=ann["end"] - dt.timedelta(days=70),
            required_tag=ann["tag"],
        )
        if p9 is not None:
            q4_start = p9["end"] + dt.timedelta(days=1)
            _maybe_insert_derived(
                quarters,
                {
                    "start": q4_start,
                    "end": ann["end"],
                    "days": (ann["end"] - q4_start).days,
                    "val": ann["val"] - p9["val"],
                    "filed": max(ann["filed"], p9["filed"]),
                    "form": ann["form"],
                    "tag": ann["tag"],
                    "derived": True,
                },
            )

    quarters_sorted = sorted(quarters.values(), key=lambda r: r["end"])
    annuals_sorted = sorted(annuals_by_end.values(), key=lambda r: r["end"])
    return quarters_sorted, annuals_sorted


def extract_and_decumulate_metric(
    us_gaap: dict[str, Any],
    tag_list: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    De-cumulate each US-GAAP tag independently first so a newer tag never erases
    a same-tag YTD/10-K partner needed for subtraction, then merge across
    priority-ordered tags by (start, end) with latest filed date winning.
    """
    merged_q: dict[dt.date, tuple[str, int, dict[str, Any]]] = {}
    merged_a: dict[dt.date, tuple[str, int, dict[str, Any]]] = {}
    for priority, tag in enumerate(tag_list):
        tag_facts = extract_duration_facts(us_gaap, [tag])
        if not tag_facts:
            continue
        q_list, a_list = decumulate_quarters(tag_facts)
        for q in q_list:
            cand = (q["filed"], -priority, q)
            prev = merged_q.get(q["end"])
            if prev is None or (cand[0], cand[1]) > (prev[0], prev[1]):
                merged_q[q["end"]] = cand
        for a in a_list:
            cand = (a["filed"], -priority, a)
            prev = merged_a.get(a["end"])
            if prev is None or (cand[0], cand[1]) > (prev[0], prev[1]):
                merged_a[a["end"]] = cand
    q_sorted = sorted((v[2] for v in merged_q.values()), key=lambda r: r["end"])
    a_sorted = sorted((v[2] for v in merged_a.values()), key=lambda r: r["end"])
    return q_sorted, a_sorted


def are_consecutive_quarters(window: list[dict[str, Any]], expected_len: int) -> bool:
    """Verify that N quarters form a contiguous calendar chain without overlaps or multi-day gaps."""
    if len(window) != expected_len:
        return False
    for i in range(1, expected_len):
        gap = (window[i]["start"] - window[i - 1]["end"]).days
        if gap < 0 or gap > 3:
            return False
    total_span = (window[-1]["end"] - window[0]["start"]).days
    min_days = int(expected_len * 84)
    max_days = int(expected_len * 98)
    return min_days <= total_span <= max_days


def _match_by_span(
    series: list[dict[str, Any]],
    target_start: dt.date,
    target_end: dt.date,
    tol_days: int = 3,
) -> dict[str, Any] | None:
    best = None
    best_dist = 10**9
    for item in series:
        ds = abs((item["start"] - target_start).days)
        de = abs((item["end"] - target_end).days)
        if ds <= tol_days and de <= tol_days and (ds + de) < best_dist:
            best = item
            best_dist = ds + de
    return best


def _match_instant_by_end(
    series: dict[dt.date, dict[str, Any]],
    target_end: dt.date,
    tol_days: int = 5,
) -> dict[str, Any] | None:
    best = None
    best_dist = tol_days + 1
    for d, item in series.items():
        dist = abs((d - target_end).days)
        if dist <= tol_days and dist < best_dist:
            best = item
            best_dist = dist
    return best


def _sum_aligned_ttm(
    series_q: list[dict[str, Any]],
    series_a: list[dict[str, Any]],
    anchor_quarters: list[dict[str, Any]],
    anchor_annual: dict[str, Any] | None,
    use_4q: bool,
) -> float | None:
    """
    Sum the metric over the exact same period window as the revenue anchor.
    Returns None if misaligned rather than mixing different fiscal periods.
    """
    if use_4q and len(anchor_quarters) == 4:
        matched = [_match_by_span(series_q, q["start"], q["end"]) for q in anchor_quarters]
        if all(m is not None for m in matched):
            return sum(m["val"] for m in matched if m is not None)
        return None
    if not use_4q and anchor_annual is not None:
        m = _match_by_span(series_a, anchor_annual["start"], anchor_annual["end"])
        return m["val"] if m is not None else None
    return None


def build_company_dataset(meta: dict[str, str], raw_facts: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Transform raw SEC EDGAR companyfacts JSON into:
      1) summary_record (for screener table)
      2) detail_record  (for per-company JSON file with quarterly & annual history)
    """
    ticker = validate_ticker(meta["ticker"])
    us_gaap = raw_facts.get("facts", {}).get("us-gaap", {})
    entity_name = raw_facts.get("entityName") or meta["name"]
    cik10 = str(meta["cik"]).zfill(10)

    duration_q: dict[str, list[dict[str, Any]]] = {}
    duration_a: dict[str, list[dict[str, Any]]] = {}
    for metric, tags in DURATION_TAGS.items():
        q_list, a_list = extract_and_decumulate_metric(us_gaap, tags)
        duration_q[metric] = q_list
        duration_a[metric] = a_list

    # Handle companies without explicit OperatingIncomeLoss tag transparently
    op_income_proxy = False
    if not duration_q["operating_income"] and not duration_a["operating_income"]:
        duration_q["operating_income"] = duration_q["pretax_income"]
        duration_a["operating_income"] = duration_a["pretax_income"]
        if duration_q["operating_income"] or duration_a["operating_income"]:
            op_income_proxy = True

    instants: dict[str, dict[dt.date, dict[str, Any]]] = {
        metric: extract_instant_facts(us_gaap, tags)
        for metric, tags in INSTANT_TAGS.items()
    }

    rev_q = duration_q["revenue"]
    rev_a = duration_a["revenue"]

    use_4q = len(rev_q) >= 4 and are_consecutive_quarters(rev_q[-4:], 4)
    ttm_basis = "4Q" if use_4q else ("10-K" if rev_a else "none")
    anchor_q = rev_q[-4:] if use_4q else []
    anchor_a = rev_a[-1] if (not use_4q and rev_a) else None

    revenue_ttm = _sum_aligned_ttm(rev_q, rev_a, anchor_q, anchor_a, use_4q)
    op_inc_ttm = _sum_aligned_ttm(duration_q["operating_income"], duration_a["operating_income"], anchor_q, anchor_a, use_4q)
    net_inc_ttm = _sum_aligned_ttm(duration_q["net_income"], duration_a["net_income"], anchor_q, anchor_a, use_4q)
    ocf_ttm = _sum_aligned_ttm(duration_q["operating_cf"], duration_a["operating_cf"], anchor_q, anchor_a, use_4q)
    capex_ttm = _sum_aligned_ttm(duration_q["capex"], duration_a["capex"], anchor_q, anchor_a, use_4q)
    # In US-GAAP, PaymentsToAcquire... is reported as a positive cash outflow; keep raw sign.
    # When using 4Q TTM, sum rounded per-quarter FCFs so exported sum(4Q FCF) == TTM FCF exactly.
    if use_4q and len(anchor_q) == 4:
        q_fcfs = []
        for q in anchor_q:
            om = _match_by_span(duration_q["operating_cf"], q["start"], q["end"])
            cm = _match_by_span(duration_q["capex"], q["start"], q["end"])
            if om is None or cm is None:
                q_fcfs = []
                break
            q_fcfs.append(safe_round(om["val"] - cm["val"], 0))
        fcf_ttm = float(sum(q_fcfs)) if len(q_fcfs) == 4 and all(v is not None for v in q_fcfs) else None
    else:
        fcf_ttm = (ocf_ttm - capex_ttm) if (ocf_ttm is not None and capex_ttm is not None) else None

    # YoY Revenue growth strictly matching the active TTM basis
    rev_growth_yoy = None
    if use_4q:
        if len(rev_q) >= 8 and are_consecutive_quarters(rev_q[-8:], 8):
            prior_rev = sum(q["val"] for q in rev_q[-8:-4])
            if prior_rev > 0 and revenue_ttm is not None:
                rev_growth_yoy = (revenue_ttm / prior_rev - 1.0) * 100.0
    elif len(rev_a) >= 2:
        gap_days = (rev_a[-1]["start"] - rev_a[-2]["end"]).days
        if -5 <= gap_days <= 10 and rev_a[-2]["val"] > 0:
            rev_growth_yoy = (rev_a[-1]["val"] / rev_a[-2]["val"] - 1.0) * 100.0

    if use_4q:
        last_period_date = rev_q[-1]["end"]
        last_filed = rev_q[-1]["filed"]
        last_form = rev_q[-1]["form"]
    elif anchor_a is not None:
        last_period_date = anchor_a["end"]
        last_filed = anchor_a["filed"]
        last_form = anchor_a["form"]
    else:
        last_period_date = None
        last_filed = None
        last_form = None

    def aligned_instant_val(metric: str) -> float | None:
        if last_period_date is None:
            return None
        near = _match_instant_by_end(instants[metric], last_period_date, tol_days=5)
        return near["val"] if near is not None else None

    assets_latest = aligned_instant_val("assets")
    equity_latest = aligned_instant_val("equity")
    cash_latest = aligned_instant_val("cash")
    debt_latest = aligned_instant_val("long_term_debt")

    # Average equity over ~1 year for ROE when both endpoints are positive; otherwise ending equity.
    avg_equity = None
    roe_basis = None
    if equity_latest is not None and equity_latest > 0 and last_period_date is not None:
        prior_eq = _match_instant_by_end(
            instants["equity"],
            last_period_date - dt.timedelta(days=365),
            tol_days=45,
        )
        if prior_eq is not None and prior_eq["val"] > 0:
            avg_equity = 0.5 * (equity_latest + prior_eq["val"])
            roe_basis = "avg_equity"
        else:
            avg_equity = equity_latest
            roe_basis = "ending_equity"

    op_margin = (op_inc_ttm / revenue_ttm * 100.0) if (op_inc_ttm is not None and revenue_ttm and revenue_ttm > 0) else None
    net_margin = (net_inc_ttm / revenue_ttm * 100.0) if (net_inc_ttm is not None and revenue_ttm and revenue_ttm > 0) else None
    fcf_margin = (fcf_ttm / revenue_ttm * 100.0) if (fcf_ttm is not None and revenue_ttm and revenue_ttm > 0) else None
    roe = (net_inc_ttm / avg_equity * 100.0) if (net_inc_ttm is not None and avg_equity and avg_equity > 0) else None
    debt_to_equity = (debt_latest / equity_latest) if (debt_latest is not None and equity_latest and equity_latest > 0) else None
    cash_to_debt = (cash_latest / debt_latest) if (cash_latest is not None and debt_latest and debt_latest > 0) else None

    # Build up to 12 most recent quarterly rows strictly matched by (start, end)
    quarters_out = []
    for q in rev_q[-12:]:
        start_d, end_d = q["start"], q["end"]
        op_m = _match_by_span(duration_q["operating_income"], start_d, end_d)
        ni_m = _match_by_span(duration_q["net_income"], start_d, end_d)
        ocf_m = _match_by_span(duration_q["operating_cf"], start_d, end_d)
        cap_m = _match_by_span(duration_q["capex"], start_d, end_d)
        fcf_v = (ocf_m["val"] - cap_m["val"]) if (ocf_m is not None and cap_m is not None) else None
        eq_m = _match_instant_by_end(instants["equity"], end_d, tol_days=15)
        quarters_out.append(
            {
                "period": calendar_quarter_label(end_d),
                "start": start_d.isoformat(),
                "end": end_d.isoformat(),
                "filed": q["filed"],
                "form": q["form"],
                "derived": q["derived"],
                "revenue": safe_round(q["val"], 0),
                "operating_income": safe_round(op_m["val"], 0) if op_m else None,
                "net_income": safe_round(ni_m["val"], 0) if ni_m else None,
                "operating_cf": safe_round(ocf_m["val"], 0) if ocf_m else None,
                "capex": safe_round(cap_m["val"], 0) if cap_m else None,
                "free_cash_flow": safe_round(fcf_v, 0) if fcf_v is not None else None,
                "equity": safe_round(eq_m["val"], 0) if eq_m else None,
            }
        )

    # Build up to 5 most recent annual 10-K rows strictly matched by (start, end)
    annuals_out = []
    for a in rev_a[-5:]:
        start_d, end_d = a["start"], a["end"]
        op_m = _match_by_span(duration_a["operating_income"], start_d, end_d)
        ni_m = _match_by_span(duration_a["net_income"], start_d, end_d)
        ocf_m = _match_by_span(duration_a["operating_cf"], start_d, end_d)
        cap_m = _match_by_span(duration_a["capex"], start_d, end_d)
        fcf_v = (ocf_m["val"] - cap_m["val"]) if (ocf_m is not None and cap_m is not None) else None
        fy_year = end_d.year - 1 if end_d.month == 1 and end_d.day <= 7 else end_d.year
        annuals_out.append(
            {
                "fiscal_year": f"FY{fy_year}",
                "start": start_d.isoformat(),
                "end": end_d.isoformat(),
                "filed": a["filed"],
                "form": a["form"],
                "revenue": safe_round(a["val"], 0),
                "operating_income": safe_round(op_m["val"], 0) if op_m else None,
                "net_income": safe_round(ni_m["val"], 0) if ni_m else None,
                "operating_cf": safe_round(ocf_m["val"], 0) if ocf_m else None,
                "capex": safe_round(cap_m["val"], 0) if cap_m else None,
                "free_cash_flow": safe_round(fcf_v, 0) if fcf_v is not None else None,
            }
        )

    sec_url = f"https://www.sec.gov/edgar/browse/?CIK={cik10}"

    summary_record = {
        "ticker": ticker,
        "cik": cik10,
        "name": meta["name"],
        "sec_entity_name": entity_name,
        "sector": meta["sector"],
        "last_period": calendar_quarter_label(last_period_date) if last_period_date else None,
        "last_period_end": last_period_date.isoformat() if last_period_date else None,
        "last_filed": last_filed,
        "last_form": last_form,
        "ttm_basis": ttm_basis,
        "roe_basis": roe_basis,
        "operating_income_proxy": op_income_proxy,
        "revenue_ttm": safe_round(revenue_ttm, 0),
        "operating_income_ttm": safe_round(op_inc_ttm, 0),
        "net_income_ttm": safe_round(net_inc_ttm, 0),
        "ocf_ttm": safe_round(ocf_ttm, 0),
        "fcf_ttm": safe_round(fcf_ttm, 0),
        "op_margin": safe_round(op_margin, 2),
        "net_margin": safe_round(net_margin, 2),
        "fcf_margin": safe_round(fcf_margin, 2),
        "roe": safe_round(roe, 2),
        "rev_growth_yoy": safe_round(rev_growth_yoy, 2),
        "debt_to_equity": safe_round(debt_to_equity, 2),
        "cash_to_debt": safe_round(cash_to_debt, 2),
        "assets": safe_round(assets_latest, 0),
        "equity": safe_round(equity_latest, 0),
        "cash": safe_round(cash_latest, 0),
        "long_term_debt": safe_round(debt_latest, 0),
        "sec_url": sec_url,
        "peers": [],
    }

    detail_record = {
        **summary_record,
        "quarters": quarters_out,
        "annuals": annuals_out,
    }
    return summary_record, detail_record


def compute_peer_similarity(companies: list[dict[str, Any]], top_k: int = 3) -> None:
    """
    Standardize key fundamental ratios (z-score clipped to [-3, 3]) and attach top-k
    cosine-similar peers to each company record in place.
    """
    stats: dict[str, tuple[float, float]] = {}
    for feat in PEER_FEATURES:
        vals = [c[feat] for c in companies if isinstance(c.get(feat), (int, float)) and math.isfinite(c[feat])]
        if len(vals) < 2:
            stats[feat] = (0.0, 1.0)
            continue
        mean = sum(vals) / len(vals)
        var = sum((v - mean) ** 2 for v in vals) / len(vals)
        std = math.sqrt(var) if var > 1e-12 else 1.0
        stats[feat] = (mean, std)

    vectors: dict[str, dict[str, float]] = {}
    for c in companies:
        vec: dict[str, float] = {}
        for feat in PEER_FEATURES:
            v = c.get(feat)
            if isinstance(v, (int, float)) and math.isfinite(v):
                mean, std = stats[feat]
                z = (v - mean) / std
                vec[feat] = max(-3.0, min(3.0, z))
        vectors[c["ticker"]] = vec

    for c in companies:
        t1 = c["ticker"]
        v1 = vectors[t1]
        scored = []
        for other in companies:
            t2 = other["ticker"]
            if t1 == t2:
                continue
            v2 = vectors[t2]
            common = [k for k in v1 if k in v2]
            if len(common) < 4:
                continue
            dot = sum(v1[k] * v2[k] for k in common)
            n1 = math.sqrt(sum(v1[k] ** 2 for k in common))
            n2 = math.sqrt(sum(v2[k] ** 2 for k in common))
            if n1 <= 1e-9 or n2 <= 1e-9:
                continue
            sim = dot / (n1 * n2)
            scored.append(
                {
                    "ticker": t2,
                    "name": other["name"],
                    "sector": other["sector"],
                    "score": round(sim, 3),
                }
            )
        scored.sort(key=lambda item: item["score"], reverse=True)
        c["peers"] = scored[:top_k]


def write_csv_export(companies: list[dict[str, Any]], path: Path) -> None:
    fields = [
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
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(fields)
        for c in companies:
            writer.writerow([sanitize_csv_cell(c.get(f)) for f in fields])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch public SEC EDGAR XBRL financials.")
    parser.add_argument("--watchlist", default=str(ROOT / "watchlist.json"))
    parser.add_argument("--out-dir", default=str(ROOT / "data"))
    parser.add_argument("--user-agent", default=os.environ.get("SEC_USER_AGENT"))
    parser.add_argument("--tickers", nargs="*", help="Optional subset of tickers to fetch")
    parser.add_argument("--delay", type=float, default=0.22, help="Throttle delay between requests (min 0.15s)")
    args = parser.parse_args(argv)

    user_agent = validate_user_agent(args.user_agent)
    delay = max(MIN_DELAY_SECONDS, float(args.delay))

    watchlist = json.loads(Path(args.watchlist).read_text(encoding="utf-8"))
    if args.tickers:
        wanted = {validate_ticker(t) for t in args.tickers}
        watchlist = [w for w in watchlist if validate_ticker(w["ticker"]) in wanted]

    out_dir = Path(args.out_dir)
    companies_dir = out_dir / "companies"
    companies_dir.mkdir(parents=True, exist_ok=True)

    summaries: list[dict[str, Any]] = []
    details: dict[str, dict[str, Any]] = {}
    failed: list[dict[str, str]] = []

    for idx, meta in enumerate(watchlist):
        ticker = validate_ticker(meta["ticker"])
        try:
            raw = fetch_company_facts(meta["cik"], user_agent=user_agent)
            summary_rec, detail_rec = build_company_dataset(meta, raw)
            summaries.append(summary_rec)
            details[ticker] = detail_rec
            rev_str = f"${summary_rec['revenue_ttm']/1e9:.1f}B" if summary_rec["revenue_ttm"] is not None else "N/A"
            print(
                f"[{idx + 1}/{len(watchlist)}] {ticker}: OK "
                f"({summary_rec['last_period']}, TTM={summary_rec['ttm_basis']}, Rev={rev_str})"
            )
        except Exception as exc:  # noqa: BLE001
            failed.append({"ticker": ticker, "error": str(exc)})
            print(f"[{idx + 1}/{len(watchlist)}] {ticker}: FAILED ({exc})", file=sys.stderr)
        if idx < len(watchlist) - 1:
            time.sleep(delay)

    compute_peer_similarity(summaries, top_k=3)

    # Remove stale company JSON files not present in this fresh run
    active_files = {f"{rec['ticker']}.json" for rec in summaries}
    for existing in companies_dir.glob("*.json"):
        if existing.name not in active_files:
            existing.unlink(missing_ok=True)

    for rec in summaries:
        details[rec["ticker"]]["peers"] = rec["peers"]
        (companies_dir / f"{rec['ticker']}.json").write_text(
            json.dumps(details[rec["ticker"]], indent=2),
            encoding="utf-8",
        )

    summary_payload = {
        "generated_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
        "source": "U.S. SEC EDGAR XBRL Company Facts API (Public SEC Filings)",
        "company_count": len(summaries),
        "failed": failed,
        "companies": summaries,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary_payload, indent=2), encoding="utf-8")
    write_csv_export(summaries, out_dir / "screener_export.csv")
    print(f"Saved {len(summaries)} companies ({len(failed)} failed) to {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
