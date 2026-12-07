"""Public service facade for suture specification lexing and catalog enrichment."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from surgical_suture_recall.suture_spec_lexer.contracts import (
    ParsedSutureQuery,
    SutureSpecRecord,
)
from surgical_suture_recall.suture_spec_lexer.usp_tokenizer import (
    parse_suture_query_text,
    tokenize_bilingual_terms,
)


class SutureSpecLexerService:
    """Normalizes clinical queries and enriches catalog records with sparse field tokens."""

    def parse_query(self, raw_query: str) -> ParsedSutureQuery:
        """Parse a clinical suture requisition string into structured specification fields."""
        return parse_suture_query_text(raw_query)

    def normalize_catalog_item(self, raw_item: dict[str, Any]) -> SutureSpecRecord:
        """Convert raw JSON suture item into a SutureSpecRecord with tokenized fields."""
        record = SutureSpecRecord.from_raw_dict(raw_item)
        fields = self.extract_record_fields(record)
        return replace(record, sparse_fields=fields)

    def normalize_catalog(self, raw_items: list[dict[str, Any]]) -> list[SutureSpecRecord]:
        """Batch-normalize catalog records while preserving deterministic order."""
        return [self.normalize_catalog_item(item) for item in raw_items]

    def extract_record_fields(self, record: SutureSpecRecord) -> dict[str, tuple[str, ...]]:
        """Build field-indexed sparse token lists for downstream BM25+ matching."""
        mm_int = int(round(record.needle_length_mm))
        needle_tokens = (
            record.needle_curvature.lower(),
            record.needle_point.value.lower(),
            f"{mm_int}mm",
            f"{record.needle_length_mm:g}mm",
        )
        absorbable_tok = "absorbable" if record.absorbable else "non_absorbable"
        material_tokens = (
            record.material_family.value.lower(),
            absorbable_tok,
        )
        usp_tokens = (
            record.usp_gauge.lower(),
            f"ep_{record.metric_ep}",
        )
        indication_tokens = tokenize_bilingual_terms(f"{record.product_name} {record.indications}")
        sku_tokens = (record.sku_id.lower(), record.lot_no.lower())
        return {
            "usp_gauge": usp_tokens,
            "material_family": material_tokens,
            "needle_geometry": needle_tokens,
            "clinical_indication": indication_tokens,
            "sku_code": sku_tokens,
        }

    def extract_query_fields(self, parsed: ParsedSutureQuery) -> dict[str, tuple[str, ...]]:
        """Project a ParsedSutureQuery into the same field schema as catalog records."""
        usp_tokens: list[str] = []
        if parsed.usp_gauge:
            usp_tokens.append(parsed.usp_gauge.lower())
        if parsed.metric_ep:
            usp_tokens.append(f"ep_{parsed.metric_ep}")

        material_tokens: list[str] = []
        if parsed.material_family is not None:
            material_tokens.append(parsed.material_family.value.lower())
        if parsed.absorbable_intent is not None:
            material_tokens.append("absorbable" if parsed.absorbable_intent else "non_absorbable")

        needle_tokens: list[str] = []
        if parsed.needle_curvature:
            needle_tokens.append(parsed.needle_curvature.lower())
        if parsed.needle_point is not None:
            needle_tokens.append(parsed.needle_point.value.lower())
        if parsed.needle_length_mm is not None:
            mm_int = int(round(parsed.needle_length_mm))
            needle_tokens.append(f"{mm_int}mm")
            if f"{parsed.needle_length_mm:g}mm" not in needle_tokens:
                needle_tokens.append(f"{parsed.needle_length_mm:g}mm")

        return {
            "usp_gauge": tuple(usp_tokens),
            "material_family": tuple(material_tokens),
            "needle_geometry": tuple(needle_tokens),
            "clinical_indication": parsed.indication_tokens,
            "sku_code": (),
        }
