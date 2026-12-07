"""12-dim tissue biomechanical encoder, tensile decay matching, and stabilized LogSumExp."""

from __future__ import annotations

import math

from surgical_suture_recall.suture_spec_lexer.contracts import (
    ABSORBABLE_FAMILIES,
    NeedlePointType,
    ParsedSutureQuery,
    SutureMaterialFamily,
    SutureSpecRecord,
)
from surgical_suture_recall.tissue_vector_recall.contracts import (
    DenseRecallHit,
    DenseRecallResult,
    TissueProfileVector,
    TissueVectorConfig,
)

# Per-polymer biomechanical priors:
# (monofilament, knot_security, hydrolysis_stability, low_reactivity, deep_fascia, subcuticular)
POLYMER_PRIORS: dict[SutureMaterialFamily, tuple[float, float, float, float, float, float]] = {
    SutureMaterialFamily.PGA: (0.20, 0.90, 0.35, 0.62, 0.78, 0.30),
    SutureMaterialFamily.PGLA: (0.25, 0.92, 0.45, 0.68, 0.88, 0.35),
    SutureMaterialFamily.PDS: (0.95, 0.72, 0.85, 0.88, 0.95, 0.45),
    SutureMaterialFamily.MONOCRYL: (0.95, 0.76, 0.32, 0.92, 0.40, 0.96),
    SutureMaterialFamily.NYLON: (0.92, 0.65, 0.98, 0.90, 0.35, 0.70),
    SutureMaterialFamily.POLYPROPYLENE: (0.98, 0.62, 1.00, 0.98, 0.75, 0.60),
    SutureMaterialFamily.SILK: (0.10, 0.96, 0.70, 0.30, 0.40, 0.15),
}

USP_FINENESS_MAP: dict[str, float] = {
    "10-0": 1.00,
    "9-0": 0.95,
    "8-0": 0.90,
    "7-0": 0.85,
    "6-0": 0.80,
    "5-0": 0.72,
    "4-0": 0.65,
    "3-0": 0.52,
    "2-0": 0.40,
    "0": 0.28,
    "1": 0.18,
    "2": 0.10,
}


def stabilized_logsumexp(logits: list[float] | tuple[float, ...], temperature: float = 1.0) -> float:
    """Compute temperature-scaled log(sum(exp(x / tau))) without overflow or underflow."""
    if not logits:
        return float("-inf")
    tau = max(1e-9, float(temperature))
    scaled = [float(x) / tau for x in logits]
    max_val = max(scaled)
    if math.isinf(max_val):
        return max_val
    acc = sum(math.exp(v - max_val) for v in scaled)
    return max_val + math.log(max(acc, 1e-300))


def stabilized_softmax(logits: list[float] | tuple[float, ...], temperature: float = 1.0) -> tuple[float, ...]:
    """Compute numerically stable softmax probabilities from arbitrary-scale logits."""
    if not logits:
        return ()
    tau = max(1e-9, float(temperature))
    lse = stabilized_logsumexp(logits, temperature=tau)
    probs = [math.exp((float(x) / tau) - lse) for x in logits]
    total = sum(probs)
    if total <= 0.0:
        uniform = 1.0 / len(logits)
        return tuple(uniform for _ in logits)
    return tuple(p / total for p in probs)


def l2_normalize(vec: list[float]) -> tuple[float, ...]:
    """Normalize vector to unit Euclidean norm with zero-norm protection."""
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        return tuple(0.0 for _ in vec)
    return tuple(v / norm for v in vec)


def cosine_dot(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    """Inner product between two L2-normalized vectors clamped to [-1.0, 1.0]."""
    dot = sum(x * y for x, y in zip(a, b))
    return max(-1.0, min(1.0, dot))


def tensile_retention_at_day(half_life_days: float, day: float) -> float:
    """Compute remaining tensile strength fraction via first-order decay exp(-ln(2)*t/t_half)."""
    hl = max(0.5, float(half_life_days))
    t = max(0.0, float(day))
    return math.exp(-math.log(2.0) * (t / hl))


def encode_suture_vector(record: SutureSpecRecord) -> TissueProfileVector:
    """Project a normalized suture SKU into the 12-dim biomechanical vector space."""
    priors = POLYMER_PRIORS[record.material_family]
    mono, knot, hydro, low_react, deep_fascia, subcuticular = priors
    tensile_norm = min(1.0, math.log1p(record.tensile_half_life_days) / math.log1p(180.0))
    taper_aff = 1.0 if record.needle_point in {NeedlePointType.TAPER, NeedlePointType.BLUNT} else 0.15
    cut_aff = 1.0 if record.needle_point in {
        NeedlePointType.REVERSE_CUTTING,
        NeedlePointType.CONVENTIONAL_CUTTING,
    } else 0.15
    fineness = USP_FINENESS_MAP.get(record.usp_gauge, 0.5)
    length_norm = min(1.0, max(0.05, record.needle_length_mm / 50.0))

    raw = [
        1.0 if record.absorbable else 0.05,
        mono,
        knot,
        tensile_norm,
        hydro,
        low_react,
        taper_aff,
        cut_aff,
        fineness,
        length_norm,
        deep_fascia,
        subcuticular,
    ]
    return TissueProfileVector(
        sku_id=record.sku_id,
        values=l2_normalize(raw),
        tensile_half_life_days=record.tensile_half_life_days,
        absorbable=record.absorbable,
    )


def encode_query_vector(parsed: ParsedSutureQuery) -> TissueProfileVector:
    """Project a clinical query into the shared 12-dim biomechanical vector space."""
    text = parsed.normalized_query.lower()
    if parsed.material_family is not None:
        priors = POLYMER_PRIORS[parsed.material_family]
    else:
        is_cosmetic = any(k in text for k in ("真皮", "皮内", "美容", "整形", "皮肤"))
        is_deep = any(k in text for k in ("筋膜", "肌腱", "腹壁", "韧带", "深部", "吻合"))
        priors = (
            0.85 if is_cosmetic else 0.55,
            0.78 if is_deep else 0.72,
            0.75 if is_deep else 0.50,
            0.88 if is_cosmetic else 0.68,
            0.90 if is_deep else 0.45,
            0.92 if is_cosmetic else 0.40,
        )

    mono, knot, hydro, low_react, deep_fascia, subcuticular = priors
    target_days = parsed.target_retention_days or (45.0 if parsed.absorbable_intent is False else 21.0)
    tensile_norm = min(1.0, math.log1p(target_days) / math.log1p(180.0))

    if parsed.needle_point in {NeedlePointType.TAPER, NeedlePointType.BLUNT}:
        taper_aff, cut_aff = 1.0, 0.1
    elif parsed.needle_point in {
        NeedlePointType.REVERSE_CUTTING,
        NeedlePointType.CONVENTIONAL_CUTTING,
    }:
        taper_aff, cut_aff = 0.1, 1.0
    else:
        taper_aff, cut_aff = 0.55, 0.55

    fineness = USP_FINENESS_MAP.get(parsed.usp_gauge or "", 0.5)
    length_norm = min(1.0, max(0.05, (parsed.needle_length_mm or 24.0) / 50.0))
    abs_val = 1.0 if parsed.absorbable_intent is not False else 0.05
    if parsed.absorbable_intent is None and parsed.material_family is not None:
        abs_val = 1.0 if parsed.material_family in ABSORBABLE_FAMILIES else 0.05

    raw = [
        abs_val,
        mono,
        knot,
        tensile_norm,
        hydro,
        low_react,
        taper_aff,
        cut_aff,
        fineness,
        length_norm,
        deep_fascia,
        subcuticular,
    ]
    return TissueProfileVector(
        sku_id="__query__",
        values=l2_normalize(raw),
        tensile_half_life_days=target_days,
        absorbable=(parsed.absorbable_intent is not False),
    )


class TensileVectorIndex:
    """In-memory dense biomechanical ANN-style cosine + tensile decay scorer."""

    def __init__(self, config: TissueVectorConfig | None = None) -> None:
        self._cfg = config or TissueVectorConfig()
        self._records: dict[str, SutureSpecRecord] = {}
        self._vectors: dict[str, TissueProfileVector] = {}

    def index_records(self, records: list[SutureSpecRecord]) -> int:
        """Encode and store 12-dim vectors for all catalog sutures."""
        self._records = {r.sku_id: r for r in records}
        self._vectors = {r.sku_id: encode_suture_vector(r) for r in records}
        return len(self._vectors)

    def search(
        self,
        parsed_query: ParsedSutureQuery,
        top_k: int,
        temperature: float | None = None,
    ) -> DenseRecallResult:
        """Compute dense tissue similarity and tensile curve match with stabilized LogSumExp."""
        if not self._vectors:
            return DenseRecallResult(
                query_signature=parsed_query.canonical_signature,
                logsumexp_partition=float("-inf"),
                temperature=temperature or self._cfg.temperature,
                hits=(),
            )

        q_vec = encode_query_vector(parsed_query)
        target_day = parsed_query.target_retention_days or 21.0
        tau = temperature if temperature is not None else self._cfg.temperature

        scored_entries: list[tuple[SutureSpecRecord, float, float, float]] = []
        for sku_id, s_vec in self._vectors.items():
            record = self._records[sku_id]
            cos_sim = cosine_dot(q_vec.values, s_vec.values)
            if parsed_query.absorbable_intent is False and not record.absorbable:
                retention_match = 1.0
            elif parsed_query.absorbable_intent is True and not record.absorbable:
                retention_match = 0.05
            else:
                expected_ret = tensile_retention_at_day(target_day, target_day)
                actual_ret = tensile_retention_at_day(record.tensile_half_life_days, target_day)
                retention_match = max(0.0, 1.0 - abs(actual_ret - expected_ret))

            raw_logit = (
                self._cfg.cosine_weight * cos_sim
                + self._cfg.half_life_weight * retention_match
            )
            if (
                parsed_query.absorbable_intent is not None
                and parsed_query.absorbable_intent != record.absorbable
            ):
                raw_logit -= self._cfg.absorbability_mismatch_penalty

            scored_entries.append((record, cos_sim, retention_match, raw_logit))

        scored_entries.sort(key=lambda item: (-item[3], item[0].sku_id))
        logits = [item[3] for item in scored_entries]
        lse = stabilized_logsumexp(logits, temperature=tau)
        probs = stabilized_softmax(logits, temperature=tau)

        hits = [
            DenseRecallHit(
                sku_id=rec.sku_id,
                lot_no=rec.lot_no,
                cosine_similarity=round(cos_sim, 6),
                tensile_retention_match=round(ret_match, 6),
                raw_logit=round(raw_logit, 6),
                calibrated_affinity=round(prob, 6),
            )
            for (rec, cos_sim, ret_match, raw_logit), prob in zip(scored_entries, probs)
        ]
        return DenseRecallResult(
            query_signature=parsed_query.canonical_signature,
            logsumexp_partition=round(lse, 6),
            temperature=tau,
            hits=tuple(hits[:top_k]),
        )
