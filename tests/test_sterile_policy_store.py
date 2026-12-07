"""Independent unit tests for M6 sterile_policy_store."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from surgical_suture_recall.core import InvalidIntervalError, StaleVersionError, SterileSQLiteStore
from surgical_suture_recall.sterile_policy_store import (
    EtORecallRule,
    PolicyPublishRequest,
    SterilePolicyService,
)


class _DummyCacheTarget:
    def __init__(self) -> None:
        self.calls: list[tuple[int, str]] = []

    def invalidate_for_policy(self, policy_version: int, policy_hash: str) -> int:
        self.calls.append((policy_version, policy_hash))
        return 3


class _DummyAuditSink:
    def __init__(self) -> None:
        self.records: list[tuple[str, int, str, dict[str, int], int]] = []

    def record_policy_propagation(
        self,
        policy_id: str,
        policy_version: int,
        policy_hash: str,
        invalidated_modules: dict[str, int],
        overlap_count: int,
    ) -> str:
        self.records.append((policy_id, policy_version, policy_hash, invalidated_modules, overlap_count))
        return "AUD-DUMMY-1"


class TestSterilePolicyStore(unittest.TestCase):
    """Tests for SQLite WAL policy versioning, , , and propagation."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_store = SterileSQLiteStore(self.tmp_dir / "policy.sqlite3")
        self.service = SterilePolicyService(self.db_store, snapshot_dir=self.tmp_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _rule(self, rid: str, start: str, end: str, prio: int = 80) -> EtORecallRule:
        return EtORecallRule(
            rule_id=rid,
            rule_type="DEPT_ALLOCATION_BLOCK",
            priority=prio,
            lot_no="ETO-202604-A01",
            material_family="PGLA",
            department="GENERAL_SURGERY",
            effective_from=start,
            effective_to=end,
            action="BAN",
            reason="测试规则",
        )

    def test_initial_publish_increments_version_and_writes_snapshot(self) -> None:
        req = PolicyPublishRequest(
            policy_id="POL-01",
            expected_version=0,
            max_eto_residual_ppm=10.0,
            default_shelf_life_days=730,
            rules=(self._rule("R-1", "2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z"),),
        )
        res = self.service.publish_policy(req)
        self.assertEqual(res.snapshot.version, 1)
        self.assertTrue(Path(res.snapshot_file).is_file())
        fetched = self.service.get_active_snapshot("POL-01")
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched.policy_hash, res.snapshot.policy_hash)

    def test_stale_version_rejected_without_overwrite(self) -> None:
        """Stale expected_version raises StaleVersionError and preserves active v2."""
        r1 = PolicyPublishRequest("POL-26", 0, 10.0, 730, ())
        r2 = PolicyPublishRequest("POL-26", 1, 8.0, 730, ())
        self.service.publish_policy(r1)
        v2 = self.service.publish_policy(r2)
        self.assertEqual(v2.snapshot.version, 2)

        stale = PolicyPublishRequest("POL-26", 1, 99.0, 365, ())
        with self.assertRaises(StaleVersionError):
            self.service.publish_policy(stale)

        active = self.service.get_active_snapshot("POL-26")
        self.assertEqual(active.version, 2)
        self.assertEqual(active.max_eto_residual_ppm, 8.0)

    def test_overlapping_effective_windows_detected_and_adjacent_allowed(self) -> None:
        """Overlapping [from, to) rules emit WindowOverlapWarning; adjacent [t1,t2)+[t2,t3) do not."""
        adjacent_req = PolicyPublishRequest(
            policy_id="POL-ADJ",
            expected_version=0,
            max_eto_residual_ppm=10.0,
            default_shelf_life_days=730,
            rules=(
                self._rule("R-ADJ-1", "2026-01-01T00:00:00Z", "2026-06-01T00:00:00Z"),
                self._rule("R-ADJ-2", "2026-06-01T00:00:00Z", "2026-12-01T00:00:00Z"),
            ),
        )
        adj_res = self.service.publish_policy(adjacent_req)
        self.assertEqual(len(adj_res.snapshot.overlaps), 0)

        overlap_req = PolicyPublishRequest(
            policy_id="POL-OVL",
            expected_version=0,
            max_eto_residual_ppm=10.0,
            default_shelf_life_days=730,
            rules=(
                self._rule("R-OVL-1", "2026-01-01T00:00:00Z", "2026-07-01T00:00:00Z"),
                self._rule("R-OVL-2", "2026-06-15T00:00:00Z", "2026-12-01T00:00:00Z"),
            ),
        )
        ovl_res = self.service.publish_policy(overlap_req)
        self.assertEqual(len(ovl_res.snapshot.overlaps), 1)
        self.assertEqual(ovl_res.snapshot.overlaps[0].overlap_start, "2026-06-15T00:00:00Z")
        self.assertEqual(ovl_res.snapshot.overlaps[0].overlap_end, "2026-07-01T00:00:00Z")

    def test_policy_publish_propagates_to_registered_caches_and_audit_sink(self) -> None:
        gate_target = _DummyCacheTarget()
        ips_target = _DummyCacheTarget()
        bm25_target = _DummyCacheTarget()
        audit_sink = _DummyAuditSink()
        self.service.register_cache_target("eto_sterile_ban_gate", gate_target)
        self.service.register_cache_target("suture_ips_calibrator", ips_target)
        self.service.register_cache_target("needle_bm25_recall", bm25_target)
        self.service.set_audit_sink(audit_sink)

        res = self.service.publish_policy(PolicyPublishRequest("POL-PROP", 0, 10.0, 730, ()))
        self.assertEqual(len(gate_target.calls), 1)
        self.assertEqual(len(ips_target.calls), 1)
        self.assertEqual(len(bm25_target.calls), 1)
        self.assertEqual(res.audit_entry_id, "AUD-DUMMY-1")
        self.assertEqual(len(audit_sink.records), 1)

    def test_invalid_reversed_interval_rejected(self) -> None:
        bad_req = PolicyPublishRequest(
            policy_id="POL-BAD",
            expected_version=0,
            max_eto_residual_ppm=10.0,
            default_shelf_life_days=730,
            rules=(self._rule("R-BAD", "2026-06-01T00:00:00Z", "2026-06-01T00:00:00Z"),),
        )
        with self.assertRaises(InvalidIntervalError):
            self.service.publish_policy(bad_req)

    def test_ensure_baseline_policy_is_idempotent(self) -> None:
        payload = {
            "policy_id": "POL-IDEMP",
            "expected_version": 0,
            "max_eto_residual_ppm": 10.0,
            "default_shelf_life_days": 730,
            "rules": [],
        }
        first = self.service.ensure_baseline_policy(payload)
        second = self.service.ensure_baseline_policy(payload)
        self.assertEqual(first.version, 1)
        self.assertEqual(second.version, 1)
        self.assertEqual(first.policy_hash, second.policy_hash)


if __name__ == "__main__":
    unittest.main()
