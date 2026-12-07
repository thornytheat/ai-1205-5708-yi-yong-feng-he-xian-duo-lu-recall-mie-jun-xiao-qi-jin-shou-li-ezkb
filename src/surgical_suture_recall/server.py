"""Standard-library ThreadingHTTPServer API and port-free dispatch router."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from surgical_suture_recall.core import StaleVersionError, SutureRecallError
from surgical_suture_recall.pipeline import SutureProcurementPipeline
from surgical_suture_recall.suture_recall_audit import QueryEvalCase


class SutureAPIApp:
    """Pure-Python HTTP route dispatcher supporting direct unit testing and ThreadingHTTPServer."""

    ROUTES: tuple[dict[str, str], ...] = (
        {"method": "GET", "path": "/healthz", "module": "core", "desc": "Liveness and active policy check"},
        {"method": "GET", "path": "/routes", "module": "core", "desc": "Registered API route inventory"},
        {"method": "POST", "path": "/api/v1/suture/lex", "module": "M1 suture_spec_lexer", "desc": "Parse clinical suture query"},
        {"method": "POST", "path": "/api/v1/suture/recall/bm25", "module": "M2 needle_bm25_recall", "desc": "Field-weighted BM25+ sparse recall"},
        {"method": "POST", "path": "/api/v1/suture/recall/tissue", "module": "M3 tissue_vector_recall", "desc": "12-dim dense tissue & tensile recall"},
        {"method": "POST", "path": "/api/v1/suture/gate/evaluate", "module": "M4 eto_sterile_ban_gate", "desc": "Evaluate EtO lot validity & ban rules"},
        {"method": "POST", "path": "/api/v1/suture/rank/calibrate", "module": "M5 suture_ips_calibrator", "desc": "Multi-way fusion & IPS debiasing"},
        {"method": "GET", "path": "/api/v1/suture/policy", "module": "M6 sterile_policy_store", "desc": "Inspect active EtO sterile policy"},
        {"method": "POST", "path": "/api/v1/suture/policy/publish", "module": "M6 sterile_policy_store", "desc": "Publish optimistic-locked policy version"},
        {"method": "POST", "path": "/api/v1/suture/audit/evaluate", "module": "M7 suture_recall_audit", "desc": "Run safe NDCG/Recall@k benchmark"},
        {"method": "GET", "path": "/api/v1/suture/audit/ledger", "module": "M7 suture_recall_audit", "desc": "Query SQLite WAL audit ledger"},
        {"method": "POST", "path": "/api/v1/suture/recall/positive-report", "module": "M7 suture_recall_audit", "desc": "Ingest late positive report & issue recall order"},
        {"method": "GET", "path": "/api/v1/suture/recall/orders", "module": "M7 suture_recall_audit", "desc": "List warehouse recall orders"},
        {"method": "POST", "path": "/api/v1/suture/recommend", "module": "pipeline", "desc": "End-to-end eligible & banned lists"},
    )

    def __init__(self, pipeline: SutureProcurementPipeline | None = None) -> None:
        self.pipeline = pipeline or SutureProcurementPipeline()

    def dispatch(
        self,
        method: str,
        raw_path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Route an HTTP request synchronously and return (status_code, json_body)."""
        parsed_url = urlparse(raw_path)
        path = parsed_url.path.rstrip("/") or "/"
        qparams = parse_qs(parsed_url.query)
        verb = method.upper()
        body = payload or {}

        try:
            if verb == "GET" and path == "/healthz":
                snap = self.pipeline.active_policy
                return HTTPStatus.OK, {
                    "status": "ok",
                    "catalog_size": len(self.pipeline.records),
                    "policy_id": snap.policy_id,
                    "policy_version": snap.version,
                    "policy_hash": snap.policy_hash,
                }
            if verb == "GET" and path == "/routes":
                return HTTPStatus.OK, {"routes": list(self.ROUTES)}
            if verb == "POST" and path == "/api/v1/suture/lex":
                parsed = self.pipeline.lexer.parse_query(str(body.get("query", "")))
                return HTTPStatus.OK, {
                    "normalized_query": parsed.normalized_query,
                    "usp_gauge": parsed.usp_gauge,
                    "metric_ep": parsed.metric_ep,
                    "material_family": parsed.material_family.value if parsed.material_family else None,
                    "absorbable_intent": parsed.absorbable_intent,
                    "needle_curvature": parsed.needle_curvature,
                    "needle_point": parsed.needle_point.value if parsed.needle_point else None,
                    "needle_length_mm": parsed.needle_length_mm,
                    "target_retention_days": parsed.target_retention_days,
                    "canonical_signature": parsed.canonical_signature,
                    "warnings": list(parsed.diagnostic.warnings),
                }
            if verb == "POST" and path == "/api/v1/suture/recall/bm25":
                parsed = self.pipeline.lexer.parse_query(str(body.get("query", "")))
                q_fields = self.pipeline.lexer.extract_query_fields(parsed)
                snap = self.pipeline.active_policy
                res = self.pipeline.bm25.recall(
                    parsed_query=parsed,
                    query_fields=q_fields,
                    top_k=int(body.get("top_k", 10)),
                    policy_version=snap.version,
                    policy_hash=snap.policy_hash,
                )
                return HTTPStatus.OK, asdict(res)
            if verb == "POST" and path == "/api/v1/suture/recall/tissue":
                parsed = self.pipeline.lexer.parse_query(str(body.get("query", "")))
                res = self.pipeline.tissue_vec.recall(
                    parsed_query=parsed,
                    top_k=int(body.get("top_k", 10)),
                )
                return HTTPStatus.OK, asdict(res)
            if verb == "POST" and path == "/api/v1/suture/gate/evaluate":
                snap = self.pipeline.active_policy
                ts = str(body.get("check_timestamp") or "2026-10-15T08:00:00Z")
                dept = str(body.get("department") or "GENERAL_SURGERY")
                batch = self.pipeline.sterile_gate.evaluate_candidates(
                    records=self.pipeline.records,
                    policy=snap,
                    check_timestamp=ts,
                    department=dept,
                )
                return HTTPStatus.OK, {
                    "policy_version": batch.policy_version,
                    "policy_hash": batch.policy_hash,
                    "eligible_skus": list(batch.eligible_skus),
                    "banned_skus": list(batch.banned_skus),
                    "overlap_conflicts": list(batch.overlap_conflicts),
                    "decisions": {k: asdict(v) for k, v in batch.decisions.items()},
                }
            if verb == "POST" and path == "/api/v1/suture/rank/calibrate":
                parsed = self.pipeline.lexer.parse_query(str(body.get("query", "")))
                q_fields = self.pipeline.lexer.extract_query_fields(parsed)
                snap = self.pipeline.active_policy
                bm25_res = self.pipeline.bm25.recall(
                    parsed, q_fields, top_k=16, policy_version=snap.version, policy_hash=snap.policy_hash
                )
                dense_res = self.pipeline.tissue_vec.recall(parsed, top_k=16)
                gate = self.pipeline.sterile_gate.evaluate_candidates(
                    self.pipeline.records,
                    snap,
                    check_timestamp=str(body.get("check_timestamp") or "2026-10-15T08:00:00Z"),
                    department=str(body.get("department") or "GENERAL_SURGERY"),
                )
                cal = self.pipeline.ips_calibrator.calibrate_and_fuse(
                    query_signature=parsed.canonical_signature,
                    records_by_sku=self.pipeline.records_by_sku,
                    bm25_hits=bm25_res.hits,
                    dense_hits=dense_res.hits,
                    ban_decisions=gate.decisions,
                    policy_version=snap.version,
                    policy_hash=snap.policy_hash,
                    top_k=int(body.get("top_k", 5)),
                )
                return HTTPStatus.OK, asdict(cal)
            if verb == "GET" and path == "/api/v1/suture/policy":
                return HTTPStatus.OK, self.pipeline.active_policy.to_dict()
            if verb == "POST" and path == "/api/v1/suture/policy/publish":
                pub = self.pipeline.publish_policy_payload(body)
                return HTTPStatus.OK, {
                    "snapshot": pub.snapshot.to_dict(),
                    "invalidated_modules": pub.invalidated_modules,
                    "audit_entry_id": pub.audit_entry_id,
                    "snapshot_file": pub.snapshot_file,
                }
            if verb == "POST" and path == "/api/v1/suture/audit/evaluate":
                raw_cases = body.get("cases")
                if raw_cases is not None:
                    cases = [
                        QueryEvalCase(
                            query_id=str(c["query_id"]),
                            ranked_skus=tuple(c.get("ranked_skus", ())),
                            relevant_skus=tuple(c.get("relevant_skus", ())),
                            banned_skus=tuple(c.get("banned_skus", ())),
                            k=int(c.get("k", 5)),
                        )
                        for c in raw_cases
                    ]
                    return HTTPStatus.OK, asdict(self.pipeline.audit.evaluate_batch(cases))
                return HTTPStatus.OK, self.pipeline.evaluate_benchmark(top_k=int(body.get("top_k", 5)))
            if verb == "GET" and path == "/api/v1/suture/audit/ledger":
                limit = int(qparams.get("limit", ["20"])[0])
                return HTTPStatus.OK, {"entries": self.pipeline.audit.list_audit_entries(limit=limit)}
            if verb == "POST" and path == "/api/v1/suture/recall/positive-report":
                return HTTPStatus.OK, self.pipeline.ingest_late_positive_report(body)
            if verb == "GET" and path == "/api/v1/suture/recall/orders":
                report_id = qparams.get("report_id", [None])[0]
                if report_id:
                    order = self.pipeline.audit.recall_order_for_report(report_id)
                    if order is None:
                        return HTTPStatus.NOT_FOUND, {
                            "error": "RECALL_ORDER_NOT_FOUND",
                            "message": f"No recall order recorded for report {report_id}",
                        }
                    return HTTPStatus.OK, {"recall_order": order}
                limit = int(qparams.get("limit", ["20"])[0])
                return HTTPStatus.OK, {"recall_orders": self.pipeline.list_recall_orders(limit=limit)}
            if verb == "POST" and path == "/api/v1/suture/recommend":
                res = self.pipeline.recommend(
                    query_text=str(body.get("query", "")),
                    department=str(body.get("department", "GENERAL_SURGERY")),
                    check_timestamp=body.get("check_timestamp"),
                    top_k=int(body.get("top_k", 5)),
                    query_id=str(body.get("query_id", "API-REQ")),
                )
                return HTTPStatus.OK, res
            return HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "message": f"Unknown route {verb} {path}"}
        except StaleVersionError as exc:
            return HTTPStatus.CONFLICT, {"error": exc.code, "message": exc.message, "details": exc.details}
        except SutureRecallError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": exc.code, "message": exc.message, "details": exc.details}
        except (KeyError, TypeError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": "INVALID_REQUEST", "message": str(exc)}


def create_app(
    db_path: str | Path | None = None,
    config_path: str | Path | None = None,
    data_dir: str | Path | None = None,
) -> SutureAPIApp:
    """Construct a SutureAPIApp backed by a configured SutureProcurementPipeline."""
    pipeline = SutureProcurementPipeline(db_path=db_path, config_path=config_path, data_dir=data_dir)
    return SutureAPIApp(pipeline=pipeline)


def run_server(host: str = "0.0.0.0", port: int = 8000, app: SutureAPIApp | None = None) -> None:
    """Start standard-library ThreadingHTTPServer exposing JSON suture API routes."""
    api_app = app or create_app()

    class RequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
            encoded = json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:  # noqa: N802
            status_code, body = api_app.dispatch("GET", self.path, None)
            self._send_json(status_code, body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw_bytes = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw_bytes.decode("utf-8"))
            except json.JSONDecodeError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_JSON", "message": str(exc)})
                return
            status_code, body = api_app.dispatch("POST", self.path, payload)
            self._send_json(status_code, body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer((host, port), RequestHandler)
    try:
        server.serve_forever()
    finally:
        server.server_close()


def main() -> int:
    """CLI entrypoint for launching the HTTP server."""
    parser = argparse.ArgumentParser(description="Surgical Suture Recall HTTP API server.")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    run_server(host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
