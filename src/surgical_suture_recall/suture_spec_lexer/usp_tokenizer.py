"""USP gauge parser, bilingual polymer alias canonicalizer, and needle lexer."""

from __future__ import annotations

import re
import unicodedata

from surgical_suture_recall.core import compute_sha256_json
from surgical_suture_recall.suture_spec_lexer.contracts import (
    ABSORBABLE_FAMILIES,
    LexerDiagnostic,
    NeedlePointType,
    ParsedSutureQuery,
    SutureMaterialFamily,
)

USP_TO_METRIC_EP: dict[str, str] = {
    "10-0": "0.2",
    "9-0": "0.3",
    "8-0": "0.4",
    "7-0": "0.5",
    "6-0": "0.7",
    "5-0": "1.0",
    "4-0": "1.5",
    "3-0": "2.0",
    "2-0": "3.0",
    "0": "3.5",
    "1": "4.0",
    "2": "5.0",
}

MATERIAL_ALIASES: tuple[tuple[str, SutureMaterialFamily], ...] = (
    ("polyglactin", SutureMaterialFamily.PGLA),
    ("聚乙丙交酯", SutureMaterialFamily.PGLA),
    ("vicryl", SutureMaterialFamily.PGLA),
    ("维乔", SutureMaterialFamily.PGLA),
    ("pgla", SutureMaterialFamily.PGLA),
    ("polyglycolic", SutureMaterialFamily.PGA),
    ("聚乙醇酸", SutureMaterialFamily.PGA),
    ("dexon", SutureMaterialFamily.PGA),
    ("pga", SutureMaterialFamily.PGA),
    ("polydioxanone", SutureMaterialFamily.PDS),
    ("聚对二氧环己酮", SutureMaterialFamily.PDS),
    ("普迪思", SutureMaterialFamily.PDS),
    ("pds", SutureMaterialFamily.PDS),
    ("poliglecaprone", SutureMaterialFamily.MONOCRYL),
    ("单乔", SutureMaterialFamily.MONOCRYL),
    ("monocryl", SutureMaterialFamily.MONOCRYL),
    ("polypropylene", SutureMaterialFamily.POLYPROPYLENE),
    ("聚丙烯", SutureMaterialFamily.POLYPROPYLENE),
    ("普理灵", SutureMaterialFamily.POLYPROPYLENE),
    ("prolene", SutureMaterialFamily.POLYPROPYLENE),
    ("nylon", SutureMaterialFamily.NYLON),
    ("尼龙", SutureMaterialFamily.NYLON),
    ("ethilon", SutureMaterialFamily.NYLON),
    ("silk", SutureMaterialFamily.SILK),
    ("丝线", SutureMaterialFamily.SILK),
)

NEEDLE_POINT_ALIASES: tuple[tuple[str, NeedlePointType], ...] = (
    ("reverse_cutting", NeedlePointType.REVERSE_CUTTING),
    ("reverse cutting", NeedlePointType.REVERSE_CUTTING),
    ("反角针", NeedlePointType.REVERSE_CUTTING),
    ("反三角", NeedlePointType.REVERSE_CUTTING),
    ("conventional cutting", NeedlePointType.CONVENTIONAL_CUTTING),
    ("正角针", NeedlePointType.CONVENTIONAL_CUTTING),
    ("角针", NeedlePointType.REVERSE_CUTTING),
    ("taper", NeedlePointType.TAPER),
    ("圆针", NeedlePointType.TAPER),
    ("钝尖", NeedlePointType.BLUNT),
    ("blunt", NeedlePointType.BLUNT),
    ("铲针", NeedlePointType.SPATULA),
    ("spatula", NeedlePointType.SPATULA),
)

CURVATURE_RE = re.compile(r"(?<!\d)(1/2|3/8|5/8|1/4)(?!\d)")
USP_ZERO_DASH_RE = re.compile(r"(?<!\d)(10|[1-9])\s*[-－_/]\s*0(?!\d)")
USP_SINGLE_NUM_RE = re.compile(r"(?<![\d\-/])([012])\s*(?:号|#|usp)?(?![\d\-/])", re.I)
NEEDLE_MM_RE = re.compile(r"(\d+(?:\.\d+)?)\s*mm\b", re.I)
RETENTION_RANGE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[-~到至]\s*(\d+(?:\.\d+)?)\s*(?:天|日|d|days?)\s*(?:张力|维持|吸收)?", re.I)
RETENTION_SINGLE_RE = re.compile(r"(?:张力|维持|吸收|半衰期)?\s*(\d+(?:\.\d+)?)\s*(?:天|日|d|days?)\s*(?:张力|维持|吸收)?", re.I)
TOKEN_SPLIT_RE = re.compile(r"[a-z0-9]+(?:[/-][a-z0-9]+)*|[\u4e00-\u9fa5]{2,4}")


def normalize_clinical_text(raw_text: str) -> str:
    """Apply NFKC width folding, dash unification, and whitespace collapsing."""
    folded = unicodedata.normalize("NFKC", raw_text or "")
    folded = folded.replace("－", "-").replace("—", "-").replace("／", "/")
    folded = re.sub(r"\s+", " ", folded).strip()
    return folded


def tokenize_bilingual_terms(text: str) -> tuple[str, ...]:
    """Tokenize mixed Chinese-English surgical specifications into clean terms."""
    lowered = normalize_clinical_text(text).lower()
    raw_tokens = TOKEN_SPLIT_RE.findall(lowered)
    seen: list[str] = []
    for tok in raw_tokens:
        if tok not in seen:
            seen.append(tok)
        if re.fullmatch(r"[\u4e00-\u9fa5]{3,4}", tok):
            for idx in range(len(tok) - 1):
                bi = tok[idx : idx + 2]
                if bi not in seen:
                    seen.append(bi)
    return tuple(seen)


def extract_usp_gauge(normalized: str) -> tuple[str | None, str | None, str | None]:
    """Extract canonical USP gauge, EP metric equivalent, and raw matched string."""
    match_dash = USP_ZERO_DASH_RE.search(normalized)
    if match_dash:
        gauge = f"{match_dash.group(1)}-0"
        return gauge, USP_TO_METRIC_EP.get(gauge), match_dash.group(0)

    cleaned_for_single = CURVATURE_RE.sub(" ", NEEDLE_MM_RE.sub(" ", normalized))
    cleaned_for_single = RETENTION_RANGE_RE.sub(" ", RETENTION_SINGLE_RE.sub(" ", cleaned_for_single))
    match_single = USP_SINGLE_NUM_RE.search(cleaned_for_single)
    if match_single:
        gauge = match_single.group(1)
        if gauge in USP_TO_METRIC_EP:
            return gauge, USP_TO_METRIC_EP[gauge], match_single.group(0)
    return None, None, None


def extract_material_family(normalized: str) -> tuple[SutureMaterialFamily | None, str | None]:
    """Match bilingual suture polymer aliases with longest-alias precedence."""
    lowered = normalized.lower()
    for alias, family in MATERIAL_ALIASES:
        if alias in lowered:
            return family, alias
    return None, None


def extract_absorbability_intent(
    normalized: str,
    material_family: SutureMaterialFamily | None,
    warnings: list[str],
) -> bool | None:
    """Resolve absorbable vs non-absorbable intent, flagging explicit conflicts."""
    lowered = normalized.lower()
    explicit_non = any(k in lowered for k in ("不可吸收", "不吸收", "non-absorbable", "nonabsorbable", "永久"))
    stripped = lowered.replace("不可吸收", " ").replace("不吸收", " ").replace("non-absorbable", " ").replace("nonabsorbable", " ")
    explicit_abs = any(k in stripped for k in ("可吸收", "快吸收", "慢吸收", "absorbable"))

    if explicit_non and explicit_abs:
        warnings.append("CONFLICTING_ABSORBABLE_INTENT")
        intent: bool | None = None
    elif explicit_non:
        intent = False
    elif explicit_abs:
        intent = True
    elif material_family is not None:
        intent = material_family in ABSORBABLE_FAMILIES
    else:
        intent = None

    if material_family is not None and intent is not None:
        family_is_abs = material_family in ABSORBABLE_FAMILIES
        if family_is_abs != intent:
            warnings.append(f"MATERIAL_ABSORBABILITY_MISMATCH:{material_family.value}")
    return intent


def parse_suture_query_text(raw_query: str) -> ParsedSutureQuery:
    """Parse clinical suture request into structured USP, needle, material, and retention fields."""
    normalized = normalize_clinical_text(raw_query)
    warnings: list[str] = []
    if not normalized:
        warnings.append("EMPTY_QUERY_TEXT")

    usp_gauge, metric_ep, matched_usp = extract_usp_gauge(normalized)
    material_family, matched_material = extract_material_family(normalized)
    absorbable_intent = extract_absorbability_intent(normalized, material_family, warnings)

    curv_match = CURVATURE_RE.search(normalized)
    needle_curvature = curv_match.group(1) if curv_match else None

    lowered = normalized.lower()
    needle_point: NeedlePointType | None = None
    for alias, pt in NEEDLE_POINT_ALIASES:
        if alias in lowered:
            needle_point = pt
            break

    mm_match = NEEDLE_MM_RE.search(normalized)
    needle_length_mm = float(mm_match.group(1)) if mm_match else None

    target_retention_days: float | None = None
    range_match = RETENTION_RANGE_RE.search(normalized)
    if range_match:
        low_d = float(range_match.group(1))
        high_d = float(range_match.group(2))
        target_retention_days = round((low_d + high_d) / 2.0, 2)
    else:
        single_match = RETENTION_SINGLE_RE.search(normalized)
        if single_match:
            target_retention_days = float(single_match.group(1))

    indication_tokens = tokenize_bilingual_terms(normalized)
    sig_payload = {
        "usp_gauge": usp_gauge,
        "material": material_family.value if material_family else None,
        "absorbable_intent": absorbable_intent,
        "curvature": needle_curvature,
        "point": needle_point.value if needle_point else None,
        "length_mm": needle_length_mm,
        "retention_days": target_retention_days,
        "tokens": indication_tokens,
    }
    canonical_signature = compute_sha256_json(sig_payload)[:16]
    return ParsedSutureQuery(
        raw_query=raw_query,
        normalized_query=normalized,
        usp_gauge=usp_gauge,
        metric_ep=metric_ep,
        material_family=material_family,
        absorbable_intent=absorbable_intent,
        needle_curvature=needle_curvature,
        needle_point=needle_point,
        needle_length_mm=needle_length_mm,
        target_retention_days=target_retention_days,
        indication_tokens=indication_tokens,
        canonical_signature=canonical_signature,
        diagnostic=LexerDiagnostic(
            normalized_text=normalized,
            matched_usp_alias=matched_usp,
            matched_material_alias=matched_material,
            warnings=tuple(warnings),
        ),
    )
