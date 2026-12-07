"""End-to-end integration tests for pipeline, CLI, HTTP dispatch, and cross-module propagation."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from surgical_suture_recall.cli import main as cli_main
from surgical_suture_recall.core import ReasonCode
from surgical_suture_recall.pipeline import SutureProcurementPipeline
from surgical_suture_recall.server import create_app


class TestPipelineEndToEnd(unittest.TestCase):
    """End-to-end regression tests across all 7 modules, CLI, and HTTP API."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "e2e.sqlite3"
        self.pipeline = SutureProcurementPipeline(db_path=self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cross_module_policy_publish_invalidates_three_caches_and_audits(self) -> None:
        """Publishing policy v2 invalidates M4, M5, M2 caches and records to M7 audit ledger."""
        _ = self.pipeline.recommend(
            query_text="4-0 PGLA 3/8弧 反角针 16mm 可吸收",
            department="PLASTIC_SURGERY",
            top_k=5,
            query_id="E2E-WARM",
        )
        self.assertGreater(self.pipeline.bm25.cache_stats().cached_entries, 0)
        self.assertGreater(self.pipeline.sterile_gate.cached_size, 0)
        self.assertGreater(self.pipeline.ips_calibrator.cached_size, 0)

        events = self.pipeline._policy_events
        v2_payload = dict(events["policy_update_v2"])
        v2_payload["expected_version"] = self.pipeline.active_policy.version
        pub_res = self.pipeline.publish_policy_payload(v2_payload)

        self.assertEqual(pub_res.snapshot.version, 2)
        self.assertIn("eto_sterile_ban_gate", pub_res.invalidated_modules)
        self.assertIn("suture_ips_calibrator", pub_res.invalidated_modules)
        self.assertIn("needle_bm25_recall", pub_res.invalidated_modules)
        self.assertGreater(pub_res.invalidated_modules["eto_sterile_ban_gate"], 0)
        self.assertGreater(pub_res.invalidated_modules["needle_bm25_recall"], 0)
        self.assertGreater(pub_res.invalidated_modules["suture_ips_calibrator"], 0)
        self.assertIsNotNone(pub_res.audit_entry_id)

        after = self.pipeline.recommend(
            query_text="4-0 PGLA 3/8弧 反角针 16mm 可吸收",
            department="PLASTIC_SURGERY",
            top_k=5,
            query_id="E2E-AFTER-V2",
        )
        self.assertEqual(after["diagnostics"]["bm25_cache_status"], ReasonCode.CACHE_MISS.value)
        eligible_skus = {item["sku_id"] for item in after["eligible_procurement_list"]}
        banned_skus = {item["sku_id"]: item["primary_reason_code"] for item in after["banned_lot_manifest"]}
        self.assertNotIn("SUT-PGLA-40-38RC16-A", eligible_skus)
        self.assertEqual(banned_skus.get("SUT-PGLA-40-38RC16-A"), ReasonCode.DEPT_ALLOCATION_BLOCK.value)

    def test_benchmark_evaluation_zero_ban_leakage_and_empty_queries_safe(self) -> None:
        bench = self.pipeline.evaluate_benchmark(top_k=5)
        summary = bench["summary"]
        self.assertEqual(summary["total_queries"], 8)
        self.assertEqual(summary["empty_relevant_count"], 2)
        self.assertEqual(summary["valid_query_count"], 6)
        self.assertEqual(summary["max_ban_leakage_rate"], 0.0)
        self.assertGreater(summary["macro_valid_ndcg"], 0.75)

    def test_cli_demo_and_degraded_subcommands(self) -> None:
        buf_demo = io.StringIO()
        with redirect_stdout(buf_demo):
            rc_demo = cli_main(["--db-path", str(self.tmp_dir / "cli_demo.sqlite3"), "demo"])
        self.assertEqual(rc_demo, 0)
        demo_json = json.loads(buf_demo.getvalue())
        self.assertEqual(demo_json["mode"], "demo")
        self.assertEqual(demo_json["benchmark"]["max_ban_leakage_rate"], 0.0)

        buf_deg = io.StringIO()
        with redirect_stdout(buf_deg):
            rc_deg = cli_main(["--db-path", str(self.tmp_dir / "cli_deg.sqlite3"), "degraded"])
        self.assertEqual(rc_deg, 0)
        deg_json = json.loads(buf_deg.getvalue())
        self.assertEqual(deg_json["boundary_expiry_guard_23"]["reason_code"], ReasonCode.LOT_EXPIRED_BOUNDARY.value)
        self.assertEqual(deg_json["stale_version_guard_26"]["code"], ReasonCode.STALE_POLICY_VERSION.value)
        self.assertEqual(deg_json["empty_relevant_guard_43"]["status_code"], ReasonCode.EMPTY_RELEVANT_SET.value)

    def test_http_dispatch_routes_and_stale_conflict_409(self) -> None:
        app = create_app(db_path=self.tmp_dir / "http.sqlite3")
        st_health, health = app.dispatch("GET", "/healthz")
        self.assertEqual(st_health, 200)
        self.assertEqual(health["status"], "ok")

        st_routes, routes = app.dispatch("GET", "/routes")
        self.assertEqual(st_routes, 200)
        self.assertGreaterEqual(len(routes["routes"]), 10)

        st_rec, rec = app.dispatch(
            "POST",
            "/api/v1/suture/recommend",
            {"query": "2-0 PGLA 1/2弧 圆针 26mm", "department": "GENERAL_SURGERY", "top_k": 5},
        )
        self.assertEqual(st_rec, 200)
        self.assertGreater(len(rec["eligible_procurement_list"]), 0)
        self.assertGreater(len(rec["banned_lot_manifest"]), 0)

        # Stale expected_version=0 when v1 is already active -> HTTP 409 CONFLICT
        st_conflict, err = app.dispatch(
            "POST",
            "/api/v1/suture/policy/publish",
            {
                "policy_id": "CSSD-ETO-POLICY-2026",
                "expected_version": 0,
                "max_eto_residual_ppm": 9.0,
                "default_shelf_life_days": 730,
                "rules": [],
            },
        )
        self.assertEqual(st_conflict, 409)
        self.assertEqual(err["error"], ReasonCode.STALE_POLICY_VERSION.value)

    def test_http_per_module_endpoints_smoke(self) -> None:
        app = create_app(db_path=self.tmp_dir / "http_mods.sqlite3")
        for method, path, body in (
            ("POST", "/api/v1/suture/lex", {"query": "3-0 维乔 22mm"}),
            ("POST", "/api/v1/suture/recall/bm25", {"query": "3-0 维乔 22mm", "top_k": 5}),
            ("POST", "/api/v1/suture/recall/tissue", {"query": "3-0 维乔 22mm", "top_k": 5}),
            ("POST", "/api/v1/suture/gate/evaluate", {"department": "GENERAL_SURGERY"}),
            ("POST", "/api/v1/suture/rank/calibrate", {"query": "3-0 维乔 22mm", "top_k": 3}),
            ("GET", "/api/v1/suture/policy", None),
            ("POST", "/api/v1/suture/audit/evaluate", {"top_k": 5}),
            ("GET", "/api/v1/suture/audit/ledger?limit=5", None),
        ):
            status, _ = app.dispatch(method, path, body)
            self.assertEqual(status, 200, msg=f"{method} {path} returned {status}")

    def test_tail_high_quality_suture_promoted_over_low_quality_bias(self) -> None:
        res = self.pipeline.recommend(
            query_text="腹腔深部筋膜 可吸收 2-0 PGLA 1/2弧 圆针 26mm 需21天张力维持",
            department="GENERAL_SURGERY",
            top_k=5,
        )
        eligible = res["eligible_procurement_list"]
        eligible_ids = [item["sku_id"] for item in eligible]
        # BI-failed head lot SUT-PGLA-20-12T26-B must NEVER be in eligible
        self.assertNotIn("SUT-PGLA-20-12T26-B", eligible_ids)
        # Tail item at catalog rank 18 must surface in top-2 after IPS debiasing
        self.assertIn("SUT-PGLA-20-12T26-TAIL", eligible_ids[:2])


if __name__ == "__main__":
    unittest.main()
