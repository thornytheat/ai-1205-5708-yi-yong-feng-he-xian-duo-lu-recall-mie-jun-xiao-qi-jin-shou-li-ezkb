"""Public contracts for EtO sterile policy storage, optimistic locking, and propagation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class EtORecallRule:
    """Single EtO sterilization recall, residual limit, or departmental allocation rule."""

    rule_id: str
    rule_type: str
    priority: int
    lot_no: str | None
    material_family: str | None
    department: str | None
    effective_from: str
    effective_to: str
    action: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize rule into a canonical JSON-compatible dict."""
        return {
            "rule_id": self.rule_id,
            "rule_type": self.rule_type,
            "priority": self.priority,
            "lot_no": self.lot_no,
            "material_family": self.material_family,
            "department": self.department,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "action": self.action,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EtORecallRule:
        """Deserialize rule from dictionary with normalized optional scope fields."""
        return cls(
            rule_id=str(raw["rule_id"]),
            rule_type=str(raw["rule_type"]).upper(),
            priority=int(raw["priority"]),
            lot_no=str(raw["lot_no"]) if raw.get("lot_no") else None,
            material_family=str(raw["material_family"]).upper() if raw.get("material_family") else None,
            department=str(raw["department"]).upper() if raw.get("department") else None,
            effective_from=str(raw["effective_from"]),
            effective_to=str(raw["effective_to"]),
            action=str(raw.get("action", "BAN")).upper(),
            reason=str(raw.get("reason", "")),
        )


@dataclass(frozen=True)
class WindowOverlapWarning:
    """Recorded when two rules targeting the same scope have overlapping [from, to) intervals."""

    rule_a: str
    rule_b: str
    scope_key: str
    overlap_start: str
    overlap_end: str


@dataclass(frozen=True)
class SterilePolicySnapshot:
    """Immutable published policy state shared with gate, recall, calibrator, and audit."""

    policy_id: str
    version: int
    policy_hash: str
    max_eto_residual_ppm: float
    default_shelf_life_days: int
    rules: tuple[EtORecallRule, ...]
    overlaps: tuple[WindowOverlapWarning, ...] = ()
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize snapshot to JSON-compatible dictionary."""
        return {
            "policy_id": self.policy_id,
            "version": self.version,
            "policy_hash": self.policy_hash,
            "max_eto_residual_ppm": self.max_eto_residual_ppm,
            "default_shelf_life_days": self.default_shelf_life_days,
            "rules": [r.to_dict() for r in self.rules],
            "overlaps": [
                {
                    "rule_a": o.rule_a,
                    "rule_b": o.rule_b,
                    "scope_key": o.scope_key,
                    "overlap_start": o.overlap_start,
                    "overlap_end": o.overlap_end,
                }
                for o in self.overlaps
            ],
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class PolicyPublishRequest:
    """Optimistic-locked mutation payload for publishing a new EtO policy version."""

    policy_id: str
    expected_version: int
    max_eto_residual_ppm: float
    default_shelf_life_days: int
    rules: tuple[EtORecallRule, ...]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PolicyPublishRequest:
        """Parse a policy publish dictionary payload."""
        rules = tuple(EtORecallRule.from_dict(r) for r in raw.get("rules", []))
        return cls(
            policy_id=str(raw["policy_id"]),
            expected_version=int(raw["expected_version"]),
            max_eto_residual_ppm=float(raw["max_eto_residual_ppm"]),
            default_shelf_life_days=int(raw["default_shelf_life_days"]),
            rules=rules,
        )


@dataclass(frozen=True)
class PolicyPublishResult:
    """Result returned after committing policy version and propagating cache invalidations."""

    snapshot: SterilePolicySnapshot
    invalidated_modules: dict[str, int] = field(default_factory=dict)
    audit_entry_id: str | None = None
    snapshot_file: str | None = None


class CacheInvalidatable(Protocol):
    """Protocol implemented by downstream cached modules for policy-change invalidation."""

    def invalidate_for_policy(self, policy_version: int, policy_hash: str) -> int:
        """Purge stale cache entries and return count of invalidated items."""


class AuditSinkProtocol(Protocol):
    """Protocol implemented by audit ledger service to log policy propagations."""

    def record_policy_propagation(
        self,
        policy_id: str,
        policy_version: int,
        policy_hash: str,
        invalidated_modules: dict[str, int],
        overlap_count: int,
    ) -> str:
        """Persist a policy propagation audit entry and return its entry ID."""
