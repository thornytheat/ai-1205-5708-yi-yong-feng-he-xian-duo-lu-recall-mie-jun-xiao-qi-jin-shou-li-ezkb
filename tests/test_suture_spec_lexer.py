"""Independent unit tests for M1 suture_spec_lexer."""

from __future__ import annotations

import unittest

from surgical_suture_recall.suture_spec_lexer import (
    NeedlePointType,
    SutureMaterialFamily,
    SutureSpecLexerService,
)


class TestSutureSpecLexer(unittest.TestCase):
    """Contract and edge-case tests for SutureSpecLexerService."""

    def setUp(self) -> None:
        self.lexer = SutureSpecLexerService()

    def test_standard_absorbable_query_parsing(self) -> None:
        parsed = self.lexer.parse_query(
            "腹腔深部筋膜 可吸收 2-0 PGLA 1/2弧 圆针 26mm 需21天张力维持"
        )
        self.assertEqual(parsed.usp_gauge, "2-0")
        self.assertEqual(parsed.metric_ep, "3.0")
        self.assertEqual(parsed.material_family, SutureMaterialFamily.PGLA)
        self.assertTrue(parsed.absorbable_intent)
        self.assertEqual(parsed.needle_curvature, "1/2")
        self.assertEqual(parsed.needle_point, NeedlePointType.TAPER)
        self.assertEqual(parsed.needle_length_mm, 26.0)
        self.assertEqual(parsed.target_retention_days, 21.0)
        self.assertEqual(parsed.diagnostic.warnings, ())

    def test_fullwidth_usp_and_bilingual_aliases(self) -> None:
        parsed = self.lexer.parse_query("３－０ 维乔 1/2圆 圆针 22mm 胃肠吻合")
        self.assertEqual(parsed.usp_gauge, "3-0")
        self.assertEqual(parsed.metric_ep, "2.0")
        self.assertEqual(parsed.material_family, SutureMaterialFamily.PGLA)
        self.assertTrue(parsed.absorbable_intent)
        self.assertEqual(parsed.needle_curvature, "1/2")
        self.assertEqual(parsed.needle_length_mm, 22.0)

    def test_single_digit_usp_gauge_without_mm_interference(self) -> None:
        parsed = self.lexer.parse_query("肌腱修复 0号 普迪思 1/2弧 圆针 36mm 60天张力")
        self.assertEqual(parsed.usp_gauge, "0")
        self.assertEqual(parsed.metric_ep, "3.5")
        self.assertEqual(parsed.material_family, SutureMaterialFamily.PDS)
        self.assertEqual(parsed.needle_length_mm, 36.0)
        self.assertEqual(parsed.target_retention_days, 60.0)

    def test_non_absorbable_intent_detection(self) -> None:
        parsed = self.lexer.parse_query("心血管吻合 4-0 普理灵 不可吸收 3/8弧 圆针 13mm")
        self.assertEqual(parsed.material_family, SutureMaterialFamily.POLYPROPYLENE)
        self.assertFalse(parsed.absorbable_intent)
        self.assertEqual(parsed.needle_curvature, "3/8")
        self.assertEqual(parsed.needle_point, NeedlePointType.TAPER)

    def test_material_absorbability_mismatch_warning(self) -> None:
        parsed = self.lexer.parse_query("2-0 尼龙 可吸收 3/8弧 反角针 24mm")
        self.assertEqual(parsed.material_family, SutureMaterialFamily.NYLON)
        self.assertTrue(parsed.absorbable_intent)
        self.assertIn("MATERIAL_ABSORBABILITY_MISMATCH:NYLON", parsed.diagnostic.warnings)

    def test_retention_day_range_midpoint_and_empty_query(self) -> None:
        ranged = self.lexer.parse_query("4-0 单乔 14-28天张力维持 16mm 反角针")
        self.assertEqual(ranged.material_family, SutureMaterialFamily.MONOCRYL)
        self.assertEqual(ranged.needle_point, NeedlePointType.REVERSE_CUTTING)
        self.assertEqual(ranged.target_retention_days, 21.0)

        empty = self.lexer.parse_query("   ")
        self.assertIn("EMPTY_QUERY_TEXT", empty.diagnostic.warnings)
        self.assertIsNone(empty.usp_gauge)

    def test_catalog_item_normalization_and_query_field_projection(self) -> None:
        record = self.lexer.normalize_catalog_item(
            {
                "sku_id": "SUT-TEST-1",
                "lot_no": "ETO-202601-T1",
                "product_name": "PGLA 缝线 2-0",
                "material_family": "pgla",
                "absorbable": True,
                "usp_gauge": "2-0",
                "metric_ep": "3.0",
                "needle_curvature": "1/2",
                "needle_point": "taper",
                "needle_length_mm": 26.0,
                "thread_length_cm": 75,
                "tensile_half_life_days": 21.0,
                "complete_absorption_days": 63,
                "sterile_at": "2026-01-01T00:00:00Z",
                "expires_at": "2028-01-01T00:00:00Z",
                "eto_residual_ppm": 2.0,
                "bi_status": "NEGATIVE",
                "package_integrity": "INTACT",
                "exposure_rank": 1,
                "historical_clicks": 10,
                "historical_impressions": 20,
                "unit_cost_cny": 55.0,
                "departments": ["general_surgery"],
                "indications": "腹腔深部筋膜",
            }
        )
        self.assertIn("2-0", record.sparse_fields["usp_gauge"])
        self.assertIn("26mm", record.sparse_fields["needle_geometry"])
        parsed = self.lexer.parse_query("2-0 PGLA 26mm")
        q_fields = self.lexer.extract_query_fields(parsed)
        self.assertEqual(q_fields["usp_gauge"], ("2-0", "ep_3.0"))


if __name__ == "__main__":
    unittest.main()
