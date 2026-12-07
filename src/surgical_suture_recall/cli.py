"""Command-line interface for surgical suture recall and EtO sterile gate checks."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from surgical_suture_recall.core import SutureRecallError
from surgical_suture_recall.pipeline import SutureProcurementPipeline


def build_parser() -> argparse.ArgumentParser:
    """Create structured argparse CLI parser."""
    parser = argparse.ArgumentParser(
        prog="surgical-suture-recall",
        description="Hospital absorbable suture multi-way recall and EtO sterilization ban linkage CLI.",
    )
    parser.add_argument("--db-path", default=None, help="Optional SQLite WAL database path.")
    parser.add_argument("--config", default=None, help="Optional JSON policy configuration path.")
    parser.add_argument("--data-dir", default=None, help="Optional sample_data directory path.")

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="Run full sample catalog demo, policy v2 propagation, and eval.")
    sub.add_parser("degraded", help="Run boundary, overlap, stale lock, empty-set, and extreme-logit checks.")

    search_p = sub.add_parser("search", help="Run clinical suture query and return eligible & banned lists.")
    search_p.add_argument("--query", required=True, help="Clinical suture specification query string.")
    search_p.add_argument("--department", default="GENERAL_SURGERY", help="Hospital department code.")
    search_p.add_argument("--timestamp", default=None, help="UTC ISO-8601 check timestamp.")
    search_p.add_argument("--top-k", type=int, default=5, help="Maximum eligible recommendations.")

    eval_p = sub.add_parser("evaluate", help="Evaluate benchmark clinical queries.")
    eval_p.add_argument("--top-k", type=int, default=5, help="Cutoff k for NDCG@k and Recall@k.")

    pub_p = sub.add_parser("publish-policy", help="Publish a policy JSON payload file with optimistic locking.")
    pub_p.add_argument("--payload-file", required=True, help="Path to JSON PolicyPublishRequest file.")

    audit_p = sub.add_parser("audit-log", help="Display recent SQLite WAL audit ledger entries.")
    audit_p.add_argument("--limit", type=int, default=10, help="Maximum entries to return.")

    pos_p = sub.add_parser(
        "positive-report",
        help="Ingest a late BI positive report JSON file and issue a warehouse recall order.",
    )
    pos_p.add_argument("--payload-file", required=True, help="Path to late positive report JSON.")

    orders_p = sub.add_parser("recall-orders", help="List warehouse recall orders from positive reports.")
    orders_p.add_argument("--limit", type=int, default=10, help="Maximum orders to return.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    pipeline = SutureProcurementPipeline(
        db_path=args.db_path,
        config_path=args.config,
        data_dir=args.data_dir,
    )
    try:
        if args.command == "demo":
            out = pipeline.run_demo()
        elif args.command == "degraded":
            out = pipeline.run_degraded()
        elif args.command == "search":
            out = pipeline.recommend(
                query_text=args.query,
                department=args.department,
                check_timestamp=args.timestamp,
                top_k=args.top_k,
            )
        elif args.command == "evaluate":
            out = pipeline.evaluate_benchmark(top_k=args.top_k)
        elif args.command == "publish-policy":
            with open(args.payload_file, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            res = pipeline.publish_policy_payload(payload)
            out = {
                "policy_id": res.snapshot.policy_id,
                "version": res.snapshot.version,
                "policy_hash": res.snapshot.policy_hash,
                "invalidated_modules": res.invalidated_modules,
                "audit_entry_id": res.audit_entry_id,
                "snapshot_file": res.snapshot_file,
            }
        elif args.command == "audit-log":
            out = {"entries": pipeline.audit.list_audit_entries(limit=args.limit)}
        elif args.command == "positive-report":
            with open(args.payload_file, "r", encoding="utf-8") as handle:
                report_payload = json.load(handle)
            out = pipeline.ingest_late_positive_report(report_payload)
        elif args.command == "recall-orders":
            out = {"recall_orders": pipeline.list_recall_orders(limit=args.limit)}
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2

        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except SutureRecallError as exc:
        err_obj = {"error": exc.code, "message": exc.message, "details": exc.details}
        print(json.dumps(err_obj, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
