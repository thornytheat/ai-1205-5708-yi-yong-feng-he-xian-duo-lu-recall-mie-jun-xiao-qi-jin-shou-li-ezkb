"""EtO sterile lot interval checks, rule priority resolution, and cache."""

from __future__ import annotations

from datetime import datetime, timedelta

from surgical_suture_recall.core import (
    InvalidIntervalError,
    IsolationSnapshot,
    ReasonCode,
    parse_utc_timestamp,
)
from surgical_suture_recall.eto_sterile_ban_gate.contracts import (
    BanDecision,
    GateEvaluationBatch,
    LotIsolationView,
    RuleConflictTrace,
    SterileLotWindow,
)
from surgical_suture_recall.sterile_policy_store.contracts import (
    EtORecallRule,
    SterilePolicySnapshot,
)
from surgical_suture_recall.suture_spec_lexer.contracts import SutureSpecRecord

INTRINSIC_RULE_PRIORITIES: dict[str, int] = {
    ReasonCode.BI_FAILURE_RECALL.value: 100,
    ReasonCode.POSITIVE_LOT_ISOLATION.value: 100,
    ReasonCode.ETO_RESIDUAL_OVERLIMIT.value: 90,
    ReasonCode.LOT_EXPIRED_BOUNDARY.value: 85,
    ReasonCode.LOT_NOT_YET_STERILIZED.value: 85,
    ReasonCode.PACKAGING_BREACH_HOLD.value: 70,
    ReasonCode.DEPT_ALLOCATION_BLOCK.value: 50,
}


def evaluate_half_open_lot_window(
    lot_no: str,
    sterile_at: str,
    declared_expires_at: str,
    check_ts: datetime,
    shelf_life_days: int,
) -> SterileLotWindow:
    """Evaluate half-open [sterile_at, effective_expires_at) sterile lot validity."""
    start_dt = parse_utc_timestamp(sterile_at)
    declared_end_dt = parse_utc_timestamp(declared_expires_at)
    if declared_end_dt <= start_dt:
        raise InvalidIntervalError(sterile_at, declared_expires_at, f"lot={lot_no}")

    policy_end_dt = start_dt + timedelta(days=max(1, int(shelf_life_days)))
    effective_end_dt = min(declared_end_dt, policy_end_dt)
    effective_end_iso = effective_end_dt.isoformat().replace("+00:00", "Z")

    if check_ts < start_dt:
        return SterileLotWindow(
            lot_no=lot_no,
            sterile_at=sterile_at,
            declared_expires_at=declared_expires_at,
            effective_expires_at=effective_end_iso,
            in_window=False,
            boundary_reason=ReasonCode.LOT_NOT_YET_STERILIZED.value,
        )
    if check_ts >= effective_end_dt:
        return SterileLotWindow(
            lot_no=lot_no,
            sterile_at=sterile_at,
            declared_expires_at=declared_expires_at,
            effective_expires_at=effective_end_iso,
            in_window=False,
            boundary_reason=ReasonCode.LOT_EXPIRED_BOUNDARY.value,
        )
    return SterileLotWindow(
        lot_no=lot_no,
        sterile_at=sterile_at,
        declared_expires_at=declared_expires_at,
        effective_expires_at=effective_end_iso,
        in_window=True,
        boundary_reason=ReasonCode.ELIGIBLE_ACTIVE.value,
    )


def find_overlapping_active_rules(
    matched_rules: list[EtORecallRule],
) -> tuple[str, ...]:
    """Detect overlapping [effective_from, effective_to) windows among matched rules."""
    overlaps: list[str] = []
    ordered = sorted(matched_rules, key=lambda r: (r.effective_from, r.effective_to, r.rule_id))
    for i in range(len(ordered)):
        r1 = ordered[i]
        s1 = parse_utc_timestamp(r1.effective_from)
        e1 = parse_utc_timestamp(r1.effective_to)
        for j in range(i + 1, len(ordered)):
            r2 = ordered[j]
            s2 = parse_utc_timestamp(r2.effective_from)
            e2 = parse_utc_timestamp(r2.effective_to)
            if max(s1, s2) < min(e1, e2):
                overlaps.append(f"{r1.rule_id}<->{r2.rule_id}")
    return tuple(overlaps)


def _rule_matches_record(
    rule: EtORecallRule,
    record: SutureSpecRecord,
    department: str,
    check_ts: datetime,
) -> bool:
    start_dt = parse_utc_timestamp(rule.effective_from)
    end_dt = parse_utc_timestamp(rule.effective_to)
    if not (start_dt <= check_ts < end_dt):
        return False
    if rule.lot_no is not None and rule.lot_no != record.lot_no:
        return False
    if rule.material_family is not None and rule.material_family != record.material_family.value:
        return False
    if rule.department is not None and rule.department != department.upper():
        return False
    return True


class EtOSterileGuard:
    """Deterministic sterile ban gate with priority resolution and policy-bound cache."""

    def __init__(self, isolation_view: LotIsolationView | None = None) -> None:
        self._isolation_view = isolation_view
        self._active_version: int = 0
        self._active_hash: str = ""
        self._decision_cache: dict[tuple[int, str, str, str, str, str, int], BanDecision] = {}
        self._policy_invalidations: int = 0

    def invalidate_for_policy(self, policy_version: int, policy_hash: str) -> int:
        """Purge cached lot gate verdicts when EtO sterilization policy changes."""
        if policy_version == self._active_version and policy_hash == self._active_hash:
            return 0
        evicted = len(self._decision_cache)
        self._decision_cache.clear()
        self._active_version = policy_version
        self._active_hash = policy_hash
        self._policy_invalidations += 1
        return evicted

    @property
    def policy_invalidations(self) -> int:
        """Return total number of policy-triggered cache invalidations."""
        return self._policy_invalidations

    @property
    def cached_size(self) -> int:
        """Return current number of cached BanDecision entries."""
        return len(self._decision_cache)

    def evaluate_single(
        self,
        record: SutureSpecRecord,
        policy: SterilePolicySnapshot,
        check_timestamp: str,
        department: str,
        isolation: IsolationSnapshot | None = None,
    ) -> tuple[BanDecision, bool]:
        """Evaluate a single suture SKU against lot metrics, interval, and policy rules."""
        if policy.version != self._active_version or policy.policy_hash != self._active_hash:
            self.invalidate_for_policy(policy.version, policy.policy_hash)

        if isolation is None and self._isolation_view is not None:
            isolation = self._isolation_view.snapshot()
        isolation_generation = isolation.generation if isolation is not None else 0

        dept_norm = (department or "GENERAL_SURGERY").upper()
        cache_key = (
            policy.version,
            policy.policy_hash,
            record.sku_id,
            record.lot_no,
            dept_norm,
            check_timestamp,
            isolation_generation,
        )
        cached = self._decision_cache.get(cache_key)
        if cached is not None:
            return cached, True

        check_dt = parse_utc_timestamp(check_timestamp)
        lot_window = evaluate_half_open_lot_window(
            lot_no=record.lot_no,
            sterile_at=record.sterile_at,
            declared_expires_at=record.expires_at,
            check_ts=check_dt,
            shelf_life_days=policy.default_shelf_life_days,
        )

        # Collect both intrinsic sterilization hazards and matching policy rules as uniform candidates.
        candidates: list[tuple[int, str, str, str]] = []
        if record.bi_status != "NEGATIVE":
            candidates.append(
                (
                    INTRINSIC_RULE_PRIORITIES[ReasonCode.BI_FAILURE_RECALL.value],
                    f"INTRINSIC-BI-{record.lot_no}",
                    ReasonCode.BI_FAILURE_RECALL.value,
                    f"生物指示剂状态异常({record.bi_status})，批号 {record.lot_no} 强制召回",
                )
            )
        if isolation is not None and record.lot_no in isolation.isolated_lot_nos_at(check_dt):
            candidates.append(
                (
                    INTRINSIC_RULE_PRIORITIES[ReasonCode.POSITIVE_LOT_ISOLATION.value],
                    f"POSITIVE-ISOLATION-{record.lot_no}",
                    ReasonCode.POSITIVE_LOT_ISOLATION.value,
                    f"迟到阳性报告隔离批号 {record.lot_no}，停发待核，禁止列为可采",
                )
            )
        if record.eto_residual_ppm > policy.max_eto_residual_ppm:
            candidates.append(
                (
                    INTRINSIC_RULE_PRIORITIES[ReasonCode.ETO_RESIDUAL_OVERLIMIT.value],
                    f"INTRINSIC-ETO-{record.lot_no}",
                    ReasonCode.ETO_RESIDUAL_OVERLIMIT.value,
                    f"EtO残留 {record.eto_residual_ppm}ppm 超过策略上限 {policy.max_eto_residual_ppm}ppm",
                )
            )
        if not lot_window.in_window:
            candidates.append(
                (
                    INTRINSIC_RULE_PRIORITIES[lot_window.boundary_reason],
                    f"INTRINSIC-EXPIRY-{record.lot_no}",
                    lot_window.boundary_reason,
                    f"批号效期半开区间 [{lot_window.sterile_at}, {lot_window.effective_expires_at}) 外",
                )
            )
        if record.package_integrity != "INTACT":
            candidates.append(
                (
                    INTRINSIC_RULE_PRIORITIES[ReasonCode.PACKAGING_BREACH_HOLD.value],
                    f"INTRINSIC-PKG-{record.lot_no}",
                    ReasonCode.PACKAGING_BREACH_HOLD.value,
                    f"无菌包装完整性异常({record.package_integrity})",
                )
            )

        matched_rules = [
            rule
            for rule in policy.rules
            if _rule_matches_record(rule, record, dept_norm, check_dt)
        ]
        overlap_warnings = find_overlapping_active_rules(matched_rules)
        for rule in matched_rules:
            if rule.action == "BAN":
                candidates.append((rule.priority, rule.rule_id, rule.rule_type, rule.reason))

        if not candidates:
            decision = BanDecision(
                sku_id=record.sku_id,
                lot_no=record.lot_no,
                is_banned=False,
                primary_reason_code=ReasonCode.ELIGIBLE_ACTIVE.value,
                reason_detail="无菌效期与生物指示剂核验通过，允许临床采购",
                lot_window=lot_window,
                conflict_trace=None,
                all_reason_codes=(ReasonCode.ELIGIBLE_ACTIVE.value,),
            )
        else:
            # Order-independent deterministic resolution: (-priority, rule_id)
            ordered = sorted(candidates, key=lambda item: (-item[0], item[1]))
            win_prio, win_id, win_type, win_reason = ordered[0]
            all_codes = tuple(dict.fromkeys(item[2] for item in ordered))
            trace = RuleConflictTrace(
                winning_rule_id=win_id,
                winning_rule_type=win_type,
                winning_priority=win_prio,
                candidate_rule_ids=tuple(item[1] for item in ordered),
                overlap_warnings=overlap_warnings,
            )
            decision = BanDecision(
                sku_id=record.sku_id,
                lot_no=record.lot_no,
                is_banned=True,
                primary_reason_code=win_type,
                reason_detail=win_reason,
                lot_window=lot_window,
                conflict_trace=trace,
                all_reason_codes=all_codes,
            )

        self._decision_cache[cache_key] = decision
        return decision, False

    def evaluate_batch(
        self,
        records: list[SutureSpecRecord],
        policy: SterilePolicySnapshot,
        check_timestamp: str,
        department: str,
    ) -> GateEvaluationBatch:
        """Evaluate all candidate sutures and partition into eligible vs banned SKU sets."""
        decisions: dict[str, BanDecision] = {}
        eligible: list[str] = []
        banned: list[str] = []
        overlaps: set[str] = {f"{o.rule_a}<->{o.rule_b}" for o in policy.overlaps}
        hits = 0
        misses = 0
        isolation = self._isolation_view.snapshot() if self._isolation_view is not None else None

        for record in records:
            decision, from_cache = self.evaluate_single(
                record=record,
                policy=policy,
                check_timestamp=check_timestamp,
                department=department,
                isolation=isolation,
            )
            if from_cache:
                hits += 1
            else:
                misses += 1
            decisions[record.sku_id] = decision
            if decision.is_banned:
                banned.append(record.sku_id)
            else:
                eligible.append(record.sku_id)
            if decision.conflict_trace:
                overlaps.update(decision.conflict_trace.overlap_warnings)

        return GateEvaluationBatch(
            policy_version=policy.version,
            policy_hash=policy.policy_hash,
            check_timestamp=check_timestamp,
            department=(department or "GENERAL_SURGERY").upper(),
            cache_hits=hits,
            cache_misses=misses,
            eligible_skus=tuple(eligible),
            banned_skus=tuple(banned),
            decisions=decisions,
            overlap_conflicts=tuple(sorted(overlaps)),
        )
