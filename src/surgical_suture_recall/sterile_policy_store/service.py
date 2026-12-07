"""Public service facade for sterile policy versioning and downstream invalidation."""

from __future__ import annotations

from pathlib import Path

from surgical_suture_recall.core import SterileSQLiteStore
from surgical_suture_recall.sterile_policy_store.contracts import (
    AuditSinkProtocol,
    CacheInvalidatable,
    PolicyPublishRequest,
    PolicyPublishResult,
    SterilePolicySnapshot,
)
from surgical_suture_recall.sterile_policy_store.sterile_wal import SterilePolicyWALRepository


class SterilePolicyService:
    """Manages EtO sterilization policy versions and propagates cache invalidations."""

    def __init__(
        self,
        db_store: SterileSQLiteStore,
        snapshot_dir: Path | None = None,
        default_policy_id: str = "CSSD-ETO-POLICY-2026",
    ) -> None:
        self._repo = SterilePolicyWALRepository(db_store=db_store, snapshot_dir=snapshot_dir)
        self._default_policy_id = default_policy_id
        self._cache_targets: dict[str, CacheInvalidatable] = {}
        self._audit_sink: AuditSinkProtocol | None = None

    def register_cache_target(self, module_name: str, target: CacheInvalidatable) -> None:
        """Register a downstream cached module to invalidate on policy version publish."""
        self._cache_targets[module_name] = target

    def set_audit_sink(self, sink: AuditSinkProtocol) -> None:
        """Attach audit ledger sink for policy propagation logging."""
        self._audit_sink = sink

    def publish_policy(self, request: PolicyPublishRequest) -> PolicyPublishResult:
        """Commit new policy version with optimistic lock and propagate invalidations."""
        snapshot, snapshot_file = self._repo.commit_policy(request)

        invalidated_modules: dict[str, int] = {}
        for mod_name, target in self._cache_targets.items():
            evicted = int(target.invalidate_for_policy(snapshot.version, snapshot.policy_hash))
            invalidated_modules[mod_name] = evicted

        if invalidated_modules:
            self._repo.record_invalidation_logs(
                policy_id=snapshot.policy_id,
                version=snapshot.version,
                policy_hash=snapshot.policy_hash,
                invalidated_modules=invalidated_modules,
            )

        audit_entry_id: str | None = None
        if self._audit_sink is not None:
            audit_entry_id = self._audit_sink.record_policy_propagation(
                policy_id=snapshot.policy_id,
                policy_version=snapshot.version,
                policy_hash=snapshot.policy_hash,
                invalidated_modules=invalidated_modules,
                overlap_count=len(snapshot.overlaps),
            )

        return PolicyPublishResult(
            snapshot=snapshot,
            invalidated_modules=invalidated_modules,
            audit_entry_id=audit_entry_id,
            snapshot_file=snapshot_file,
        )

    def get_active_snapshot(self, policy_id: str | None = None) -> SterilePolicySnapshot | None:
        """Return currently active SterilePolicySnapshot, or None if uninitialized."""
        return self._repo.fetch_active_snapshot(policy_id or self._default_policy_id)

    def ensure_baseline_policy(self, baseline_payload: dict) -> SterilePolicySnapshot:
        """Initialize policy v1 if store is empty, otherwise return existing active policy."""
        req = PolicyPublishRequest.from_dict(baseline_payload)
        existing = self.get_active_snapshot(req.policy_id)
        if existing is not None:
            return existing
        return self.publish_policy(req).snapshot
