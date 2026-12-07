"""Public data contracts for suture USP specification lexing and normalization."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class SutureMaterialFamily(StrEnum):
    """Canonical absorbable and non-absorbable surgical suture polymers."""

    PGA = "PGA"
    PGLA = "PGLA"
    PDS = "PDS"
    MONOCRYL = "MONOCRYL"
    NYLON = "NYLON"
    POLYPROPYLENE = "POLYPROPYLENE"
    SILK = "SILK"


class NeedlePointType(StrEnum):
    """Canonical surgical needle tip cross-sectional geometry."""

    TAPER = "TAPER"
    REVERSE_CUTTING = "REVERSE_CUTTING"
    CONVENTIONAL_CUTTING = "CONVENTIONAL_CUTTING"
    BLUNT = "BLUNT"
    SPATULA = "SPATULA"


ABSORBABLE_FAMILIES: frozenset[SutureMaterialFamily] = frozenset(
    {
        SutureMaterialFamily.PGA,
        SutureMaterialFamily.PGLA,
        SutureMaterialFamily.PDS,
        SutureMaterialFamily.MONOCRYL,
    }
)


@dataclass(frozen=True)
class LexerDiagnostic:
    """Normalization and ambiguity diagnostic emitted during query parsing."""

    normalized_text: str
    matched_usp_alias: str | None
    matched_material_alias: str | None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class ParsedSutureQuery:
    """Structured clinical procurement query representation produced by M1."""

    raw_query: str
    normalized_query: str
    usp_gauge: str | None
    metric_ep: str | None
    material_family: SutureMaterialFamily | None
    absorbable_intent: bool | None
    needle_curvature: str | None
    needle_point: NeedlePointType | None
    needle_length_mm: float | None
    target_retention_days: float | None
    indication_tokens: tuple[str, ...]
    canonical_signature: str
    diagnostic: LexerDiagnostic


@dataclass(frozen=True)
class SutureSpecRecord:
    """Normalized catalog SKU record shared with recall and sterile gate modules."""

    sku_id: str
    lot_no: str
    product_name: str
    material_family: SutureMaterialFamily
    absorbable: bool
    usp_gauge: str
    metric_ep: str
    needle_curvature: str
    needle_point: NeedlePointType
    needle_length_mm: float
    thread_length_cm: int
    tensile_half_life_days: float
    complete_absorption_days: int
    sterile_at: str
    expires_at: str
    eto_residual_ppm: float
    bi_status: str
    package_integrity: str
    exposure_rank: int
    historical_clicks: int
    historical_impressions: int
    unit_cost_cny: float
    departments: tuple[str, ...]
    indications: str
    sparse_fields: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @classmethod
    def from_raw_dict(cls, item: dict[str, Any]) -> SutureSpecRecord:
        """Construct a validated SutureSpecRecord from raw JSON dictionary."""
        family = SutureMaterialFamily(str(item["material_family"]).upper())
        point = NeedlePointType(str(item["needle_point"]).upper())
        return cls(
            sku_id=str(item["sku_id"]),
            lot_no=str(item["lot_no"]),
            product_name=str(item["product_name"]),
            material_family=family,
            absorbable=bool(item["absorbable"]),
            usp_gauge=str(item["usp_gauge"]),
            metric_ep=str(item["metric_ep"]),
            needle_curvature=str(item["needle_curvature"]),
            needle_point=point,
            needle_length_mm=float(item["needle_length_mm"]),
            thread_length_cm=int(item["thread_length_cm"]),
            tensile_half_life_days=float(item["tensile_half_life_days"]),
            complete_absorption_days=int(item["complete_absorption_days"]),
            sterile_at=str(item["sterile_at"]),
            expires_at=str(item["expires_at"]),
            eto_residual_ppm=float(item["eto_residual_ppm"]),
            bi_status=str(item["bi_status"]).upper(),
            package_integrity=str(item["package_integrity"]).upper(),
            exposure_rank=int(item["exposure_rank"]),
            historical_clicks=int(item["historical_clicks"]),
            historical_impressions=int(item["historical_impressions"]),
            unit_cost_cny=float(item["unit_cost_cny"]),
            departments=tuple(str(d).upper() for d in item.get("departments", ())),
            indications=str(item.get("indications", "")),
        )
