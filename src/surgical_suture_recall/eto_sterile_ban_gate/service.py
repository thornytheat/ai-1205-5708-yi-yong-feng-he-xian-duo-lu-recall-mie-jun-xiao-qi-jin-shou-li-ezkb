"""Public service facade for EtO sterile ban gate evaluation."""

from __future__ import annotations

from surgical_suture_recall.eto_sterile_ban_gate.contracts import (
    BanDecision,
    GateEvaluationBatch,
    LotIsolationView,
)
from surgical_suture_recall.eto_sterile_ban_gate.sterile_guard import EtOSterileGuard
from surgical_suture_recall.sterile_policy_store.contracts import SterilePolicySnapshot
from surgical_suture_recall.suture_spec_lexer.contracts import SutureSpecRecord


class EtOSterileBanService:
    """Evaluates EtO lot validity, BI recalls, residual limits, and policy rule conflicts."""

    def __init__(self, isolation_view: LotIsolationView | None = None) -> None:
        self._guard = EtOSterileGuard(isolation_view=isolation_view)

    def evaluate_candidates(
        self,
        records: list[SutureSpecRecord],
        policy: SterilePolicySnapshot,
        check_timestamp: str,
        department: str = "GENERAL_SURGERY",
    ) -> GateEvaluationBatch:
        """Evaluate candidate suture records against active EtO policy and sterile intervals."""
        return self._guard.evaluate_batch(
            records=records,
            policy=policy,
            check_timestamp=check_timestamp,
            department=department,
        )

    def evaluate_one(
        self,
        record: SutureSpecRecord,
        policy: SterilePolicySnapshot,
        check_timestamp: str,
        department: str = "GENERAL_SURGERY",
    ) -> BanDecision:
        """Evaluate a single suture SKU and return its BanDecision."""
        decision, _ = self._guard.evaluate_single(
            record=record,
            policy=policy,
            check_timestamp=check_timestamp,
            department=department,
        )
        return decision

    def invalidate_for_policy(self, policy_version: int, policy_hash: str) -> int:
        """Invalidate cached sterile gate decisions on policy version publish."""
        return self._guard.invalidate_for_policy(policy_version, policy_hash)

    @property
    def policy_invalidations(self) -> int:
        """Expose count of policy-driven gate cache invalidations."""
        return self._guard.policy_invalidations

    @property
    def cached_size(self) -> int:
        """Expose current number of cached sterile decisions."""
        return self._guard.cached_size
