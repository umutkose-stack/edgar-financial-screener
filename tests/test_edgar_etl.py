"""Offline unit tests for SEC EDGAR XBRL ETL, de-cumulation, peer similarity, CSV safety, and quality gates."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import check_data  # noqa: E402
import fetch_edgar  # noqa: E402


def _fact(start: str, end: str, val: float, filed: str = "2025-02-01", form: str = "10-Q") -> dict:
    return {"start": start, "end": end, "val": val, "filed": filed, "form": form}


def _instant(end: str, val: float, filed: str = "2025-02-01", form: str = "10-K") -> dict:
    return {"end": end, "val": val, "filed": filed, "form": form}


class TestEdgarETL(unittest.TestCase):
    def test_multi_tag_asc606_transition_and_amendment_precedence(self) -> None:
        us_gaap = {
            "SalesRevenueNet": {
                "units": {
                    "USD": [
                        _fact("2023-01-01", "2023-03-31", 100.0, filed="2023-05-01", form="10-Q"),
                        _fact("2024-01-01", "2024-03-31", 110.0, filed="2024-05-01", form="10-Q"),
                    ]
                }
            },
            "RevenueFromContractWithCustomerExcludingAssessedTax": {
                "units": {
                    "USD": [
                        _fact("2024-01-01", "2024-03-31", 120.0, filed="2024-05-01", form="10-Q"),
                        _fact("2024-01-01", "2024-03-31", 125.0, filed="2024-08-15", form="10-Q/A"),
                    ]
                }
            },
        }
        facts = fetch_edgar.extract_duration_facts(us_gaap, fetch_edgar.DURATION_TAGS["revenue"])
        by_end = {f["end"].isoformat(): f for f in facts}
        self.assertEqual(by_end["2023-03-31"]["val"], 100.0)
        self.assertEqual(by_end["2024-03-31"]["val"], 125.0)
        self.assertEqual(by_end["2024-03-31"]["form"], "10-Q/A")

    def test_q2_q3_q4_decumulation_from_ytd_and_10k(self) -> None:
        us_gaap = {
            "NetCashProvidedByUsedInOperatingActivities": {
                "units": {
                    "USD": [
                        _fact("2024-01-01", "2024-03-31", 10.0, filed="2024-05-01", form="10-Q"),
                        _fact("2024-01-01", "2024-06-30", 25.0, filed="2024-08-01", form="10-Q"),
                        _fact("2024-01-01", "2024-09-30", 42.0, filed="2024-11-01", form="10-Q"),
                        _fact("2024-01-01", "2024-12-31", 60.0, filed="2025-02-10", form="10-K"),
                    ]
                }
            }
        }
        facts = fetch_edgar.extract_duration_facts(us_gaap, fetch_edgar.DURATION_TAGS["operating_cf"])
        quarters, annuals = fetch_edgar.decumulate_quarters(facts)
        self.assertEqual(len(annuals), 1)
        self.assertEqual([q["end"].isoformat() for q in quarters], ["2024-03-31", "2024-06-30", "2024-09-30", "2024-12-31"])
        self.assertEqual([q["val"] for q in quarters], [10.0, 15.0, 17.0, 18.0])
        self.assertFalse(quarters[0]["derived"])
        self.assertTrue(all(q["derived"] for q in quarters[1:]))

    def test_q3_fallback_without_6m_uses_q1_and_q2(self) -> None:
        us_gaap = {
            "Revenues": {
                "units": {
                    "USD": [
                        _fact("2024-01-01", "2024-03-31", 100.0, filed="2024-05-01", form="10-Q"),
                        _fact("2024-04-01", "2024-06-30", 110.0, filed="2024-08-01", form="10-Q"),
                        _fact("2024-01-01", "2024-09-30", 335.0, filed="2024-11-01", form="10-Q"),
                    ]
                }
            }
        }
        facts = fetch_edgar.extract_duration_facts(us_gaap, ["Revenues"])
        quarters, _ = fetch_edgar.decumulate_quarters(facts)
        by_end = {q["end"].isoformat(): q for q in quarters}
        self.assertIn("2024-09-30", by_end)
        self.assertEqual(by_end["2024-09-30"]["val"], 125.0)

    def test_ttm_and_yoy_growth_over_eight_quarters(self) -> None:
        rev_entries = [
            _fact("2023-01-01", "2023-03-31", 100.0),
            _fact("2023-04-01", "2023-06-30", 100.0),
            _fact("2023-07-01", "2023-09-30", 100.0),
            _fact("2023-10-01", "2023-12-31", 100.0),
            _fact("2024-01-01", "2024-03-31", 120.0),
            _fact("2024-04-01", "2024-06-30", 120.0),
            _fact("2024-07-01", "2024-09-30", 120.0),
            _fact("2024-10-01", "2024-12-31", 120.0),
        ]
        op_entries = [_fact(e["start"], e["end"], e["val"] * 0.25) for e in rev_entries]
        ni_entries = [_fact(e["start"], e["end"], e["val"] * 0.20) for e in rev_entries]
        ocf_entries = [_fact(e["start"], e["end"], e["val"] * 0.30) for e in rev_entries]
        capex_entries = [_fact(e["start"], e["end"], e["val"] * 0.05) for e in rev_entries]

        raw = {
            "entityName": "Acme Corp.",
            "facts": {
                "us-gaap": {
                    "Revenues": {"units": {"USD": rev_entries}},
                    "OperatingIncomeLoss": {"units": {"USD": op_entries}},
                    "NetIncomeLoss": {"units": {"USD": ni_entries}},
                    "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": ocf_entries}},
                    "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": capex_entries}},
                    "Assets": {"units": {"USD": [_instant("2024-12-31", 1000.0)]}},
                    "StockholdersEquity": {
                        "units": {"USD": [_instant("2023-12-31", 300.0), _instant("2024-12-31", 500.0)]}
                    },
                    "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [_instant("2024-12-31", 200.0)]}},
                    "LongTermDebtNoncurrent": {"units": {"USD": [_instant("2024-12-31", 100.0)]}},
                }
            },
        }
        meta = {"ticker": "ACME", "cik": "0000000001", "name": "Acme Corp.", "sector": "Technology"}
        summary, detail = fetch_edgar.build_company_dataset(meta, raw)
        self.assertEqual(summary["ttm_basis"], "4Q")
        self.assertEqual(summary["roe_basis"], "avg_equity")
        self.assertEqual(summary["revenue_ttm"], 480.0)
        self.assertEqual(summary["rev_growth_yoy"], 20.0)
        self.assertEqual(summary["op_margin"], 25.0)
        self.assertEqual(summary["net_margin"], 20.0)
        self.assertEqual(summary["fcf_margin"], 25.0)
        self.assertEqual(summary["roe"], 24.0)
        self.assertEqual(summary["debt_to_equity"], 0.2)
        self.assertEqual(summary["cash_to_debt"], 2.0)
        self.assertEqual(len(detail["quarters"]), 8)

    def test_misaligned_metric_and_stale_balance_sheet_return_none(self) -> None:
        # Revenue has 4 consecutive 2024 quarters, but NetIncome only has stale 2022 10-K
        # and StockholdersEquity is only from 2022 -> must NOT mix 2022 into 2024 TTM!
        raw = {
            "entityName": "Mismatch Inc",
            "facts": {
                "us-gaap": {
                    "Revenues": {
                        "units": {
                            "USD": [
                                _fact("2024-01-01", "2024-03-31", 100.0),
                                _fact("2024-04-01", "2024-06-30", 100.0),
                                _fact("2024-07-01", "2024-09-30", 100.0),
                                _fact("2024-10-01", "2024-12-31", 100.0),
                            ]
                        }
                    },
                    "NetIncomeLoss": {
                        "units": {"USD": [_fact("2022-01-01", "2022-12-31", 80.0, form="10-K")]}
                    },
                    "StockholdersEquity": {
                        "units": {"USD": [_instant("2022-12-31", 400.0)]}
                    },
                }
            },
        }
        meta = {"ticker": "MSM", "cik": "0000000010", "name": "Mismatch Inc", "sector": "Tech"}
        summary, _ = fetch_edgar.build_company_dataset(meta, raw)
        self.assertEqual(summary["ttm_basis"], "4Q")
        self.assertEqual(summary["revenue_ttm"], 400.0)
        self.assertIsNone(summary["net_income_ttm"])
        self.assertIsNone(summary["net_margin"])
        self.assertIsNone(summary["equity"])
        self.assertIsNone(summary["roe"])

    def test_signed_capex_adjustment_preserves_quarter_to_ttm_fcf_identity(self) -> None:
        # Quarter 4 has a -5.0 CapEx refund/adjustment -> sum(4Q FCF) must equal TTM FCF.
        quarters = [
            ("2024-01-01", "2024-03-31", 100.0, 30.0, 10.0),
            ("2024-04-01", "2024-06-30", 100.0, 30.0, 10.0),
            ("2024-07-01", "2024-09-30", 100.0, 30.0, 10.0),
            ("2024-10-01", "2024-12-31", 100.0, 30.0, -5.0),
        ]
        raw = {
            "entityName": "CapexSign Co",
            "facts": {
                "us-gaap": {
                    "Revenues": {"units": {"USD": [_fact(s, e, r) for s, e, r, _, _ in quarters]}},
                    "NetCashProvidedByUsedInOperatingActivities": {
                        "units": {"USD": [_fact(s, e, o) for s, e, _, o, _ in quarters]}
                    },
                    "PaymentsToAcquirePropertyPlantAndEquipment": {
                        "units": {"USD": [_fact(s, e, c) for s, e, _, _, c in quarters]}
                    },
                }
            },
        }
        meta = {"ticker": "CSG", "cik": "0000000011", "name": "CapexSign Co", "sector": "Industrials"}
        summary, detail = fetch_edgar.build_company_dataset(meta, raw)
        q_fcf_sum = sum(q["free_cash_flow"] for q in detail["quarters"])
        self.assertEqual(summary["fcf_ttm"], 95.0)
        self.assertEqual(q_fcf_sum, summary["fcf_ttm"])

    def test_non_consecutive_quarter_gap_falls_back_to_10k(self) -> None:
        raw = {
            "entityName": "Gap Inc Demo",
            "facts": {
                "us-gaap": {
                    "Revenues": {
                        "units": {
                            "USD": [
                                _fact("2023-01-01", "2023-03-31", 50.0),
                                _fact("2024-01-01", "2024-03-31", 60.0),
                                _fact("2024-04-01", "2024-06-30", 60.0),
                                _fact("2024-07-01", "2024-09-30", 60.0),
                                _fact("2024-01-01", "2024-12-31", 250.0, form="10-K"),
                            ]
                        }
                    }
                }
            },
        }
        meta = {"ticker": "GAP", "cik": "0000000002", "name": "Gap Demo", "sector": "Retail"}
        summary, _ = fetch_edgar.build_company_dataset(meta, raw)
        self.assertEqual(summary["ttm_basis"], "10-K")
        self.assertEqual(summary["revenue_ttm"], 250.0)

    def test_yoy_gap_between_prior_and_current_4q_returns_none(self) -> None:
        # 2022 quarters + 2024 quarters (2023 missing) -> must NOT compute YoY across a 1-year gap
        rev = [
            _fact("2022-01-01", "2022-03-31", 80.0),
            _fact("2022-04-01", "2022-06-30", 80.0),
            _fact("2022-07-01", "2022-09-30", 80.0),
            _fact("2022-10-01", "2022-12-31", 80.0),
            _fact("2024-01-01", "2024-03-31", 100.0),
            _fact("2024-04-01", "2024-06-30", 100.0),
            _fact("2024-07-01", "2024-09-30", 100.0),
            _fact("2024-10-01", "2024-12-31", 100.0),
        ]
        raw = {"entityName": "YoyGap", "facts": {"us-gaap": {"Revenues": {"units": {"USD": rev}}}}}
        meta = {"ticker": "YOY", "cik": "0000000012", "name": "YoyGap", "sector": "Tech"}
        summary, _ = fetch_edgar.build_company_dataset(meta, raw)
        self.assertEqual(summary["ttm_basis"], "4Q")
        self.assertIsNone(summary["rev_growth_yoy"])

    def test_negative_equity_returns_none_for_roe_and_debt_to_equity(self) -> None:
        raw = {
            "entityName": "NegEq Corp",
            "facts": {
                "us-gaap": {
                    "Revenues": {"units": {"USD": [_fact("2024-01-01", "2024-12-31", 500.0, form="10-K")]}},
                    "NetIncomeLoss": {"units": {"USD": [_fact("2024-01-01", "2024-12-31", -50.0, form="10-K")]}},
                    "StockholdersEquity": {"units": {"USD": [_instant("2024-12-31", -100.0)]}},
                    "LongTermDebtNoncurrent": {"units": {"USD": [_instant("2024-12-31", 300.0)]}},
                }
            },
        }
        meta = {"ticker": "NEG", "cik": "0000000003", "name": "NegEq Corp", "sector": "Consumer"}
        summary, _ = fetch_edgar.build_company_dataset(meta, raw)
        self.assertIsNone(summary["roe"])
        self.assertIsNone(summary["debt_to_equity"])

    def test_53_week_early_january_close_maps_to_prior_q4(self) -> None:
        import datetime as dt
        self.assertEqual(fetch_edgar.calendar_quarter_label(dt.date(2025, 1, 3)), "2024-Q4")
        self.assertEqual(fetch_edgar.calendar_quarter_label(dt.date(2025, 3, 29)), "2025-Q1")

    def test_peer_similarity_ranks_matching_profile_highest(self) -> None:
        companies = [
            {"ticker": "A", "name": "Alpha", "sector": "Tech", "op_margin": 35.0, "net_margin": 28.0, "fcf_margin": 30.0, "roe": 40.0, "rev_growth_yoy": 18.0, "debt_to_equity": 0.4},
            {"ticker": "B", "name": "Beta", "sector": "Tech", "op_margin": 34.0, "net_margin": 27.0, "fcf_margin": 29.0, "roe": 38.0, "rev_growth_yoy": 17.0, "debt_to_equity": 0.45},
            {"ticker": "C", "name": "Gamma", "sector": "Retail", "op_margin": 5.0, "net_margin": 3.0, "fcf_margin": 2.0, "roe": 12.0, "rev_growth_yoy": 4.0, "debt_to_equity": 2.5},
            {"ticker": "D", "name": "Delta", "sector": "Energy", "op_margin": 14.0, "net_margin": 10.0, "fcf_margin": 8.0, "roe": 15.0, "rev_growth_yoy": -2.0, "debt_to_equity": 0.8},
        ]
        fetch_edgar.compute_peer_similarity(companies, top_k=2)
        a_peers = companies[0]["peers"]
        self.assertEqual(a_peers[0]["ticker"], "B")
        self.assertGreater(a_peers[0]["score"], 0.95)
        self.assertLess(a_peers[-1]["score"], a_peers[0]["score"])

    def test_csv_formula_injection_and_cr_lf_sanitization(self) -> None:
        self.assertEqual(fetch_edgar.sanitize_csv_cell("=CMD()"), "'=CMD()")
        self.assertEqual(fetch_edgar.sanitize_csv_cell("+1+1"), "'+1+1")
        self.assertEqual(fetch_edgar.sanitize_csv_cell("@SUM(A1)"), "'@SUM(A1)")
        self.assertEqual(fetch_edgar.sanitize_csv_cell("Line1\r=EVIL()"), "Line1 =EVIL()")
        self.assertEqual(fetch_edgar.sanitize_csv_cell("\r=1+1"), "' =1+1")
        self.assertEqual(fetch_edgar.sanitize_csv_cell("Line1\n+EVIL()"), "Line1 +EVIL()")
        self.assertEqual(fetch_edgar.sanitize_csv_cell("Apple Inc."), "Apple Inc.")
        self.assertEqual(fetch_edgar.sanitize_csv_cell(-12.5), -12.5)

    def test_validate_user_agent_rejects_placeholders_and_noreply(self) -> None:
        with self.assertRaises(SystemExit):
            fetch_edgar.validate_user_agent("Demo/1.0 (bot@example.org)")
        with self.assertRaises(SystemExit):
            fetch_edgar.validate_user_agent("Demo/1.0 (bot@example.io)")
        with self.assertRaises(SystemExit):
            fetch_edgar.validate_user_agent("Demo/1.0 (user@users.noreply.github.com)")
        self.assertGreaterEqual(fetch_edgar._retry_after_seconds({"Retry-After": "0.01"}, 0.01), fetch_edgar.MIN_DELAY_SECONDS)
        self.assertEqual(
            fetch_edgar.validate_user_agent("ResearchTool/1.0 (analyst@university.edu)"),
            "ResearchTool/1.0 (analyst@university.edu)",
        )

    def test_check_data_pass_warn_and_systemic_block(self) -> None:
        old = {
            "companies": [
                {"ticker": f"T{i}", "last_period_end": "2025-09-30", "revenue_ttm": 100e9, "op_margin": 25.0}
                for i in range(10)
            ]
        }
        new_ok = {
            "companies": [
                {"ticker": f"T{i}", "last_period_end": "2025-12-31", "revenue_ttm": 105e9, "op_margin": 25.5}
                for i in range(10)
            ]
        }
        self.assertEqual(check_data.evaluate_dataset(new_ok, old)["status"], "pass")

        # 1 out of 10 companies with revenue jump (10% <= 20%) -> warn
        new_warn = json.loads(json.dumps(old))
        new_warn["companies"][0]["revenue_ttm"] = 300e9
        res_warn = check_data.evaluate_dataset(new_warn, old)
        self.assertEqual(res_warn["status"], "warn")
        self.assertEqual(res_warn["warnings"][0]["kind"], "revenue_jump")

        # 3 out of 10 companies with extreme margins (30% > 20%) -> systemic BLOCK
        new_sys = json.loads(json.dumps(old))
        for i in range(3):
            new_sys["companies"][i]["op_margin"] = 120.0
        res_sys = check_data.evaluate_dataset(new_sys, old)
        self.assertEqual(res_sys["status"], "blocked")

    def test_check_data_blocks_on_initial_missing_fields_and_cross_file_mismatch(self) -> None:
        bad_initial = {
            "companies": [
                {"ticker": "BAD1", "last_period_end": None, "revenue_ttm": None},
            ]
        }
        self.assertEqual(check_data.evaluate_dataset(bad_initial, None)["status"], "blocked")

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "companies").mkdir()
            valid = {"companies": [{"ticker": "AAPL", "last_period_end": "2025-12-31", "revenue_ttm": 400e9, "op_margin": 30.0}]}
            # Missing companies/AAPL.json and screener_export.csv -> blocked
            res = check_data.evaluate_dataset(valid, None, data_dir=d)
            self.assertEqual(res["status"], "blocked")

            # Add matching detail JSON and CSV -> passes
            (d / "companies" / "AAPL.json").write_text(
                json.dumps({"ticker": "AAPL", "last_period_end": "2025-12-31", "revenue_ttm": 400e9}),
                encoding="utf-8",
            )
            fetch_edgar.write_csv_export(valid["companies"], d / "screener_export.csv")
            res2 = check_data.evaluate_dataset(valid, None, data_dir=d)
            self.assertEqual(res2["status"], "pass")

            # Corrupt detail JSON ticker -> blocked
            (d / "companies" / "AAPL.json").write_text(json.dumps({"ticker": "WRONG"}), encoding="utf-8")
            self.assertEqual(check_data.evaluate_dataset(valid, None, data_dir=d)["status"], "blocked")

            # Invalid date format -> blocked
            bad_date = {"companies": [{"ticker": "AAPL", "last_period_end": "2025-99-99", "revenue_ttm": 400e9}]}
            self.assertEqual(check_data.evaluate_dataset(bad_date, None)["status"], "blocked")

    def test_non_10k_10q_forms_ignored(self) -> None:
        us_gaap = {
            "Revenues": {
                "units": {
                    "USD": [
                        _fact("2024-01-01", "2024-03-31", 999.0, form="8-K"),
                        _fact("2024-01-01", "2024-03-31", 100.0, form="10-Q"),
                    ]
                }
            }
        }
        facts = fetch_edgar.extract_duration_facts(us_gaap, ["Revenues"])
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0]["val"], 100.0)


if __name__ == "__main__":
    unittest.main()
