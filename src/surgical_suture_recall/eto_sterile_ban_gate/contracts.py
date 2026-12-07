"""Public contracts for EtO sterilization lot validity and ban gate decisions."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from surgical_suture_recall.core.isolation_registry import IsolationSnapshot


@dataclass(frozen=True)
class SterileLotWindow:
    """Half-open sterilization validity window [sterile_at, effective_expires_at)."""

    lot_no: str
    sterile_at: str
    declared_expires_at: str
    effective_expires_at: str
    in_window: bool
    boundary_reason: str


@dataclass(frozen=True)
class RuleConflictTrace:
    """Deterministic priority resolution trace when multiple rules match a suture lot."""

    winning_rule_id: str
    winning_rule_type: str
    winning_priority: int
    candidate_rule_ids: tuple[str, ...]
    overlap_warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class BanDecision:
    """Per-SKU eligibility or ban verdict produced by the EtO sterile gate."""

    sku_id: str
    lot_no: str
    is_banned: bool
    primary_reason_code: str
    reason_detail: str
    lot_window: SterileLotWindow
    conflict_trace: RuleConflictTrace | None = None
    all_reason_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class GateEvaluationBatch:
    """Aggregated sterile gate verdicts partitioned into eligible vs banned manifests."""

    policy_version: int
    policy_hash: str
    check_timestamp: str
    department: str
    cache_hits: int
    cache_misses: int
    eligible_skus: tuple[str, ...] = ()
    banned_skus: tuple[str, ...] = ()
    decisions: dict[str, BanDecision] = field(default_factory=dict)
    overlap_conflicts: tuple[str, ...] = ()


class LotIsolationView(Protocol):
    """Read-only view of active late-positive-report lot isolations."""

    def snapshot(self) -> IsolationSnapshot:
        """Return a consistent snapshot of isolation generation and active isolations."""
