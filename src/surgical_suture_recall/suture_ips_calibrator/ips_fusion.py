"""Welford Z-score, RRF fusion, IPS exposure debiasing, and LogSumExp."""

from __future__ import annotations

import math
from collections import OrderedDict

from surgical_suture_recall.core import ReasonCode, compute_sha256_json
from surgical_suture_recall.eto_sterile_ban_gate.contracts import BanDecision
from surgical_suture_recall.needle_bm25_recall.contracts import BM25Hit
from surgical_suture_recall.suture_ips_calibrator.contracts import (
    CalibratedSutureRank,
    CalibrationDiagnostics,
    CalibrationResult,
    ExcludedBannedItem,
    IPSConfig,
)
from surgical_suture_recall.suture_spec_lexer.contracts import SutureSpecRecord
from surgical_suture_recall.tissue_vector_recall.contracts import DenseRecallHit


def welford_zscores(values: list[float]) -> list[float]:
    """Compute numerically stable Z-scores via Welford single-pass mean/variance."""
    n = len(values)
    if n == 0:
        return []
    mean = 0.0
    m2 = 0.0
    for idx, val in enumerate(values, start=1):
        delta = val - mean
        mean += delta / idx
        delta2 = val - mean
        m2 += delta * delta2
    variance = m2 / n if n > 0 else 0.0
    if variance <= 1e-18:
        return [0.0 for _ in values]
    std = math.sqrt(variance)
    return [(v - mean) / std for v in values]


def stable_logsumexp_list(logits: list[float], temperature: float = 1.0) -> float:
    """Compute log(sum(exp(x / tau))) with max-shift stability for extreme logits."""
    if not logits:
        return float("-inf")
    tau = max(1e-9, float(temperature))
    scaled = [float(x) / tau for x in logits]
    m = max(scaled)
    if math.isinf(m):
        return m
    total = sum(math.exp(v - m) for v in scaled)
    return m + math.log(max(total, 1e-300))


def stable_softmax_and_entropy(logits: list[float], temperature: float = 1.0) -> tuple[float, list[float], float]:
    """Return (logsumexp, probabilities, Shannon entropy) without overflow or NaN."""
    if not logits:
        return float("-inf"), [], 0.0
    tau = max(1e-9, float(temperature))
    lse = stable_logsumexp_list(logits, temperature=tau)
    probs = [math.exp((float(x) / tau) - lse) for x in logits]
    s = sum(probs)
    if s <= 0.0 or not math.isfinite(s):
        u = 1.0 / len(logits)
        probs = [u for _ in logits]
    else:
        probs = [p / s for p in probs]
    entropy = -sum(p * math.log(max(p, 1e-300)) for p in probs if p > 0.0)
    return lse, probs, entropy


def compute_ips_propensity(exposure_rank: int, cfg: IPSConfig) -> tuple[float, float]:
    """Compute position propensity p_pos(r) and clipped inverse propensity weight w_r."""
    r = max(1, int(exposure_rank))
    raw_propensity = 1.0 / (1.0 + cfg.propensity_alpha * math.log1p(r - 1))
    propensity = max(cfg.propensity_min, min(1.0, raw_propensity))
    ips_weight = min(cfg.max_ips_weight, 1.0 / propensity)
    return propensity, ips_weight


class SutureIPSFusionEngine:
    """Fuses BM25+ sparse and dense tissue scores with IPS debiasing and policy-hash cache."""

    def __init__(self, config: IPSConfig | None = None, cache_capacity: int = 128) -> None:
        self._cfg = config or IPSConfig()
        self._cache_capacity = cache_capacity
        self._active_policy_version: int = 0
        self._active_policy_hash: str = ""
        self._cache: OrderedDict[tuple[int, str, str, int], CalibrationResult] = OrderedDict()
        self._policy_invalidations: int = 0

    @property
    def policy_invalidations(self) -> int:
        """Return total number of policy-change cache invalidations."""
        return self._policy_invalidations

    @property
    def cached_size(self) -> int:
        """Return current number of cached calibration outputs."""
        return len(self._cache)

    def invalidate_for_policy(self, policy_version: int, policy_hash: str) -> int:
        """Clear calibration cache when upstream EtO policy advances."""
        if policy_version == self._active_policy_version and policy_hash == self._active_policy_hash:
            return 0
        evicted = len(self._cache)
        self._cache.clear()
        self._active_policy_version = policy_version
        self._active_policy_hash = policy_hash
        self._policy_invalidations += 1
        return evicted

    def fuse_and_calibrate(
        self,
        query_signature: str,
        records_by_sku: dict[str, SutureSpecRecord],
        bm25_hits: tuple[BM25Hit, ...],
        dense_hits: tuple[DenseRecallHit, ...],
        ban_decisions: dict[str, BanDecision],
        policy_version: int,
        policy_hash: str,
        top_k: int,
    ) -> CalibrationResult:
        """Fuse sparse+dense channels, apply IPS debiasing, exclude banned lots, calibrate."""
        if policy_version != self._active_policy_version or policy_hash != self._active_policy_hash:
            self.invalidate_for_policy(policy_version, policy_hash)

        req_digest = compute_sha256_json(
            {
                "q": query_signature,
                "b": [(h.sku_id, round(h.raw_score, 6)) for h in bm25_hits],
                "d": [(h.sku_id, round(h.raw_logit, 6)) for h in dense_hits],
                "g": sorted((k, v.is_banned, v.primary_reason_code) for k, v in ban_decisions.items()),
            }
        )[:20]
        cache_key = (policy_version, policy_hash, req_digest, top_k)
        cached = self._cache.get(cache_key)
        if cached is not None:
            self._cache.move_to_end(cache_key)
            diag = CalibrationDiagnostics(
                policy_version=cached.diagnostics.policy_version,
                policy_hash=cached.diagnostics.policy_hash,
                cache_status=ReasonCode.CACHE_HIT.value,
                logsumexp_value=cached.diagnostics.logsumexp_value,
                entropy=cached.diagnostics.entropy,
                eligible_count=cached.diagnostics.eligible_count,
                banned_excluded_count=cached.diagnostics.banned_excluded_count,
                tail_items_promoted=cached.diagnostics.tail_items_promoted,
            )
            return CalibrationResult(
                eligible_ranked=cached.eligible_ranked,
                excluded_banned=cached.excluded_banned,
                diagnostics=diag,
            )

        bm25_map = {h.sku_id: h for h in bm25_hits}
        dense_map = {h.sku_id: h for h in dense_hits}
        candidate_skus = sorted(set(bm25_map) | set(dense_map))

        if not candidate_skus:
            empty_res = CalibrationResult(
                eligible_ranked=(),
                excluded_banned=(),
                diagnostics=CalibrationDiagnostics(
                    policy_version=policy_version,
                    policy_hash=policy_hash,
                    cache_status=ReasonCode.CACHE_MISS.value,
                    logsumexp_value=float("-inf"),
                    entropy=0.0,
                    eligible_count=0,
                    banned_excluded_count=0,
                    tail_items_promoted=0,
                ),
            )
            self._store_cache(cache_key, empty_res)
            return empty_res

        bm25_ordered = sorted(
            candidate_skus,
            key=lambda s: (-bm25_map[s].raw_score if s in bm25_map else 0.0, s),
        )
        dense_ordered = sorted(
            candidate_skus,
            key=lambda s: (-dense_map[s].raw_logit if s in dense_map else 1e9, s),
        )
        bm25_rank = {sku: idx for idx, sku in enumerate(bm25_ordered, start=1)}
        dense_rank = {sku: idx for idx, sku in enumerate(dense_ordered, start=1)}

        bm25_raw_vals = [bm25_map[sku].raw_score if sku in bm25_map else 0.0 for sku in candidate_skus]
        dense_raw_vals = [
            dense_map[sku].raw_logit if sku in dense_map else -1.0 for sku in candidate_skus
        ]
        bm25_z_list = welford_zscores(bm25_raw_vals)
        dense_z_list = welford_zscores(dense_raw_vals)

        cfg = self._cfg
        # Compute SNIPS normalization over candidate exposure weights
        raw_ips_weights: list[float] = []
        raw_ctrs: list[float] = []
        for sku in candidate_skus:
            rec = records_by_sku.get(sku)
            exp_rank = rec.exposure_rank if rec else 1
            _, ips_w = compute_ips_propensity(exp_rank, cfg)
            ctr = (
                (rec.historical_clicks + 1.0) / (rec.historical_impressions + 4.0)
                if rec
                else 0.25
            )
            raw_ips_weights.append(ips_w)
            raw_ctrs.append(ctr)

        mean_ips_w = max(1e-9, sum(raw_ips_weights) / len(raw_ips_weights))
        eligible_rows: list[dict] = []
        banned_rows: list[ExcludedBannedItem] = []

        for idx, sku in enumerate(candidate_skus):
            rec = records_by_sku.get(sku)
            lot_no = rec.lot_no if rec else (bm25_map[sku].lot_no if sku in bm25_map else "UNKNOWN")
            exp_rank = rec.exposure_rank if rec else 1
            ips_w = raw_ips_weights[idx]
            norm_ips_w = ips_w / mean_ips_w
            snips_ctr = raw_ctrs[idx] * norm_ips_w

            b_raw = bm25_raw_vals[idx]
            d_raw = dense_raw_vals[idx]
            b_z = bm25_z_list[idx]
            d_z = dense_z_list[idx]

            z_comb = cfg.bm25_channel_weight * b_z + cfg.dense_channel_weight * d_z
            rrf_val = (
                cfg.bm25_channel_weight / (cfg.rrf_k + bm25_rank[sku])
                + cfg.dense_channel_weight / (cfg.rrf_k + dense_rank[sku])
            ) * (cfg.rrf_k + 1)
            ips_bonus = cfg.ips_boost_strength * math.log1p(snips_ctr * 4.0) * (1.0 if exp_rank > 10 else 0.35)
            fused_score = cfg.zscore_weight * z_comb + cfg.rrf_weight * rrf_val + ips_bonus

            decision = ban_decisions.get(sku)
            if decision is not None and decision.is_banned:
                banned_rows.append(
                    ExcludedBannedItem(
                        sku_id=sku,
                        lot_no=lot_no,
                        primary_reason_code=decision.primary_reason_code,
                        reason_detail=decision.reason_detail,
                        pre_gate_fused_score=round(fused_score, 6),
                    )
                )
            else:
                eligible_rows.append(
                    {
                        "sku_id": sku,
                        "lot_no": lot_no,
                        "bm25_raw": b_raw,
                        "bm25_z": b_z,
                        "dense_raw": d_raw,
                        "dense_z": d_z,
                        "rrf_score": rrf_val,
                        "exposure_rank": exp_rank,
                        "ips_weight": ips_w,
                        "snips_ctr": snips_ctr,
                        "fused_score": fused_score,
                        "is_tail_boosted": exp_rank > 10 and ips_bonus > 0.12,
                    }
                )

        eligible_rows.sort(key=lambda r: (-r["fused_score"], r["sku_id"]))
        banned_rows.sort(key=lambda b: (-b.pre_gate_fused_score, b.sku_id))

        top_eligible = eligible_rows[:top_k]
        lse, probs, entropy = stable_softmax_and_entropy(
            [r["fused_score"] for r in top_eligible],
            temperature=cfg.softmax_temperature,
        )

        calibrated = tuple(
            CalibratedSutureRank(
                rank=idx,
                sku_id=row["sku_id"],
                lot_no=row["lot_no"],
                bm25_raw=round(row["bm25_raw"], 6),
                bm25_zscore=round(row["bm25_z"], 6),
                dense_raw=round(row["dense_raw"], 6),
                dense_zscore=round(row["dense_z"], 6),
                rrf_score=round(row["rrf_score"], 6),
                exposure_rank=row["exposure_rank"],
                ips_weight=round(row["ips_weight"], 6),
                snips_ctr=round(row["snips_ctr"], 6),
                fused_score=round(row["fused_score"], 6),
                calibrated_probability=round(prob, 6),
                is_tail_boosted=row["is_tail_boosted"],
            )
            for idx, (row, prob) in enumerate(zip(top_eligible, probs), start=1)
        )

        tail_promoted = sum(1 for item in calibrated if item.is_tail_boosted)
        result = CalibrationResult(
            eligible_ranked=calibrated,
            excluded_banned=tuple(banned_rows),
            diagnostics=CalibrationDiagnostics(
                policy_version=policy_version,
                policy_hash=policy_hash,
                cache_status=ReasonCode.CACHE_MISS.value,
                logsumexp_value=round(lse, 6) if math.isfinite(lse) else lse,
                entropy=round(entropy, 6),
                eligible_count=len(eligible_rows),
                banned_excluded_count=len(banned_rows),
                tail_items_promoted=tail_promoted,
            ),
        )
        self._store_cache(cache_key, result)
        return result

    def _store_cache(self, key: tuple[int, str, str, int], value: CalibrationResult) -> None:
        self._cache[key] = value
        while len(self._cache) > self._cache_capacity:
            self._cache.popitem(last=False)
