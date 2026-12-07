"""Integration tests for late positive report intake, recall orders, and lot isolation."""

from __future__ import annotations

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from surgical_suture_recall.core import ReasonCode
from surgical_suture_recall.pipeline import SutureProcurementPipeline
from surgical_suture_recall.server import create_app

QUERY_PGLA_20 = "腹腔深部筋膜 可吸收 2-0 PGLA 1/2弧 圆针 26mm 需21天张力维持"
TARGET_SKU = "SUT-PGLA-20-12T26-A"
TARGET_LOT = "ETO-202604-A01"
CLEARED_LOT = "ETO-202604-S05"


class TestLatePositiveRecall(unittest.TestCase):
    """Late positive report -> adjudicated recall order -> isolation -> idempotent replay."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.pipeline = SutureProcurementPipeline(db_path=self.tmp_dir / "late_pos.sqlite3")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _eligible_skus(self, res: dict) -> set[str]:
        return {item["sku_id"] for item in res["eligible_procurement_list"]}

    def _banned_by_sku(self, res: dict) -> dict[str, str]:
        return {
            item["sku_id"]: item["primary_reason_code"] for item in res["banned_lot_manifest"]
        }

    def test_recall_order_issued_and_exact_lot_isolated_from_recommendations(self) -> None:
        before = self.pipeline.recommend(query_text=QUERY_PGLA_20, top_k=5, query_id="LP-BEFORE")
        self.assertIn(TARGET_SKU, self._eligible_skus(before))

        out = self.pipeline.ingest_late_positive_report(
            {
                "report_id": "RPT-EXACT-001",
                "lot_no": TARGET_LOT,
                "effective_from": "2026-10-01T00:00:00Z",
                "reported_at": "2026-12-07T09:00:00Z",
            }
        )
        order = out["recall_order"]
        self.assertFalse(order["idempotent_replay"])
        self.assertTrue(order["order_id"].startswith("RO-"))
        exact_lines = [
            lot for lot in order["adjudicated_lots"]
            if lot["lot_no"] == TARGET_LOT and lot["disposition"] == "RECALLED"
        ]
        self.assertEqual(len(exact_lines), 1)
        self.assertEqual(exact_lines[0]["scope_kind"], "EXACT_MATCH")
        self.assertIn(TARGET_SKU, exact_lines[0]["sku_ids"])
        self.assertTrue(Path(out["receipt_file"]).is_file())

        # Warehouse can list the order and the audit ledger holds an immutable copy.
        orders = self.pipeline.list_recall_orders()
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["report_id"], "RPT-EXACT-001")
        audit_kinds = [
            e["event_kind"] for e in self.pipeline.audit.list_audit_entries(limit=50)
        ]
        self.assertIn("POSITIVE_RECALL_ORDER", audit_kinds)

        # Concurrent recommendations must no longer list the isolated lot as eligible.
        after = self.pipeline.recommend(query_text=QUERY_PGLA_20, top_k=5, query_id="LP-AFTER")
        self.assertNotIn(TARGET_SKU, self._eligible_skus(after))
        self.assertEqual(
            self._banned_by_sku(after).get(TARGET_SKU),
            ReasonCode.POSITIVE_LOT_ISOLATION.value,
        )

    def test_scope_adjudication_prefix_suspects_and_verified_unrelated(self) -> None:
        out = self.pipeline.ingest_late_positive_report(
            {
                "report_id": "RPT-PREFIX-001",
                "lot_no": " eto-202604 ",
                "effective_from": "2026-10-01T00:00:00Z",
                "verified_unrelated_lot_nos": [CLEARED_LOT],
            }
        )
        lots = {lot["lot_no"]: lot for lot in out["recall_order"]["adjudicated_lots"]}
        # Fragment matches both ETO-202604 lots; only the unverified one is recalled.
        self.assertEqual(lots[TARGET_LOT]["disposition"], "RECALLED")
        self.assertEqual(lots[TARGET_LOT]["scope_kind"], "PREFIX_SUSPECT")
        self.assertEqual(lots[CLEARED_LOT]["disposition"], "EXCLUDED_VERIFIED_UNRELATED")
        self.assertEqual(
            out["recall_order"]["diagnostics"]["verified_unrelated_excluded_count"], 1
        )

        # Cleared lot stays available; recalled fragment lot is isolated.
        records = self.pipeline.records_by_sku
        policy = self.pipeline.active_policy
        cleared = self.pipeline.sterile_gate.evaluate_one(
            records["SUT-SILK-20-12T26-A"], policy, "2026-12-07T10:00:00Z", "GENERAL_SURGERY"
        )
        self.assertFalse(cleared.is_banned)
        suspect = self.pipeline.sterile_gate.evaluate_one(
            records[TARGET_SKU], policy, "2026-12-07T10:00:00Z", "GENERAL_SURGERY"
        )
        self.assertTrue(suspect.is_banned)
        self.assertEqual(suspect.primary_reason_code, ReasonCode.POSITIVE_LOT_ISOLATION.value)

    def test_backfilled_effective_date_traces_receipts_and_keeps_originals(self) -> None:
        run = self.pipeline.recommend(query_text=QUERY_PGLA_20, top_k=5, query_id="LP-TRACE-1")
        receipt_entry = run["diagnostics"]["audit_entry_id"]
        entries_before = self.pipeline.audit.list_audit_entries(limit=100)

        out = self.pipeline.ingest_late_positive_report(
            {
                "report_id": "RPT-TRACE-001",
                "lot_no": TARGET_LOT,
                "effective_from": "2026-01-01T00:00:00Z",
            }
        )
        traced = out["recall_order"]["recalled_receipts"]
        self.assertEqual([r["entry_id"] for r in traced], [receipt_entry])
        self.assertEqual(traced[0]["matched_lot_nos"], [TARGET_LOT])
        self.assertIn(TARGET_SKU, traced[0]["matched_sku_ids"])

        # Original receipts remain queryable and untouched in the audit ledger.
        entries_after = self.pipeline.audit.list_audit_entries(limit=100)
        self.assertEqual(len(entries_after), len(entries_before) + 1)
        original = [e for e in entries_after if e["entry_id"] == receipt_entry]
        self.assertEqual(len(original), 1)
        self.assertEqual(original[0]["event_kind"], "PROCUREMENT_RECOMMENDATION")
        self.assertIn(
            TARGET_SKU,
            [item["sku_id"] for item in original[0]["payload"]["eligible_procurement_list"]],
        )

        # A report effective only from the future traces no past receipts.
        future = self.pipeline.ingest_late_positive_report(
            {
                "report_id": "RPT-TRACE-FUTURE",
                "lot_no": "ETO-202607-A19",
                "effective_from": "2099-01-01T00:00:00Z",
            }
        )
        self.assertEqual(future["recall_order"]["recalled_receipts"], [])

    def test_retry_same_report_does_not_create_new_recall_order(self) -> None:
        payload = {
            "report_id": "RPT-RETRY-001",
            "lot_no": TARGET_LOT,
            "effective_from": "2026-10-01T00:00:00Z",
        }
        first = self.pipeline.ingest_late_positive_report(payload)
        gen_after_first = self.pipeline.isolation_registry.generation()
        second = self.pipeline.ingest_late_positive_report(dict(payload))

        self.assertFalse(first["recall_order"]["idempotent_replay"])
        self.assertTrue(second["recall_order"]["idempotent_replay"])
        self.assertEqual(
            first["recall_order"]["order_id"], second["recall_order"]["order_id"]
        )
        self.assertIsNone(second["receipt_file"])

        orders = self.pipeline.list_recall_orders()
        self.assertEqual(len(orders), 1)
        order_entries = [
            e
            for e in self.pipeline.audit.list_audit_entries(limit=100)
            if e["event_kind"] == "POSITIVE_RECALL_ORDER"
        ]
        self.assertEqual(len(order_entries), 1)
        self.assertEqual(
            len(self.pipeline.isolation_registry.isolations_of_report("RPT-RETRY-001")), 1
        )
        self.assertEqual(self.pipeline.isolation_registry.generation(), gen_after_first)

    def test_concurrent_recommendations_never_list_isolated_lot(self) -> None:
        # Warm gate/calibration caches with the lot eligible before isolation.
        warm = self.pipeline.recommend(query_text=QUERY_PGLA_20, top_k=5, query_id="LP-WARM")
        self.assertIn(TARGET_SKU, self._eligible_skus(warm))
        self.assertGreater(self.pipeline.sterile_gate.cached_size, 0)

        self.pipeline.ingest_late_positive_report(
            {
                "report_id": "RPT-CONC-001",
                "lot_no": TARGET_LOT,
                "effective_from": "2026-10-01T00:00:00Z",
            }
        )

        def _run(idx: int) -> dict:
            return self.pipeline.recommend(
                query_text=QUERY_PGLA_20, top_k=5, query_id=f"LP-CONC-{idx}"
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_run, range(16)))
        for res in results:
            self.assertNotIn(TARGET_SKU, self._eligible_skus(res))
            self.assertEqual(
                self._banned_by_sku(res).get(TARGET_SKU),
                ReasonCode.POSITIVE_LOT_ISOLATION.value,
            )

    def test_fragment_too_short_disables_prefix_expansion(self) -> None:
        out = self.pipeline.ingest_late_positive_report(
            {
                "report_id": "RPT-SHORT-001",
                "lot_no": "ETO",
                "effective_from": "2026-10-01T00:00:00Z",
            }
        )
        order = out["recall_order"]
        self.assertEqual(order["adjudicated_lots"], [])
        self.assertIn(
            "PREFIX_EXPANSION_DISABLED_FRAGMENT_TOO_SHORT",
            order["diagnostics"]["warnings"],
        )
        self.assertIn("NO_CATALOG_LOT_MATCHED", order["diagnostics"]["warnings"])

    def test_http_routes_for_positive_report_and_recall_orders(self) -> None:
        app = create_app(db_path=self.tmp_dir / "http_late_pos.sqlite3")
        st_rec, rec = app.dispatch(
            "POST",
            "/api/v1/suture/recommend",
            {"query": QUERY_PGLA_20, "department": "GENERAL_SURGERY", "top_k": 5},
        )
        self.assertEqual(st_rec, 200)
        self.assertIn(TARGET_SKU, {i["sku_id"] for i in rec["eligible_procurement_list"]})

        payload = {
            "report_id": "RPT-HTTP-001",
            "lot_no": TARGET_LOT,
            "effective_from": "2026-10-01T00:00:00Z",
        }
        st_new, created = app.dispatch("POST", "/api/v1/suture/recall/positive-report", payload)
        self.assertEqual(st_new, 200)
        self.assertFalse(created["recall_order"]["idempotent_replay"])

        st_replay, replayed = app.dispatch("POST", "/api/v1/suture/recall/positive-report", payload)
        self.assertEqual(st_replay, 200)
        self.assertTrue(replayed["recall_order"]["idempotent_replay"])
        self.assertEqual(
            created["recall_order"]["order_id"], replayed["recall_order"]["order_id"]
        )

        st_list, listed = app.dispatch("GET", "/api/v1/suture/recall/orders")
        self.assertEqual(st_list, 200)
        self.assertEqual(len(listed["recall_orders"]), 1)

        st_one, single = app.dispatch(
            "GET", "/api/v1/suture/recall/orders?report_id=RPT-HTTP-001"
        )
        self.assertEqual(st_one, 200)
        self.assertEqual(single["recall_order"]["report_id"], "RPT-HTTP-001")

        st_missing, _ = app.dispatch(
            "GET", "/api/v1/suture/recall/orders?report_id=RPT-UNKNOWN"
        )
        self.assertEqual(st_missing, 404)

        st_after, after = app.dispatch(
            "POST",
            "/api/v1/suture/recommend",
            {"query": QUERY_PGLA_20, "department": "GENERAL_SURGERY", "top_k": 5},
        )
        self.assertEqual(st_after, 200)
        self.assertNotIn(TARGET_SKU, {i["sku_id"] for i in after["eligible_procurement_list"]})


if __name__ == "__main__":
    unittest.main()
