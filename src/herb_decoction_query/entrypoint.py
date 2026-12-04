"""Command-line entrypoint for TCM decoction piece screening, revisioning, dirty probes, and HTTP serving."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Callable, Sequence

from herb_decoction_query.api_gateway import create_gateway
from herb_decoction_query.workflow import PrescriptionScreeningWorkflow


def _resolve_defaults() -> dict[str, str]:
    root = Path(__file__).resolve().parents[2]
    return {
        "vault": os.environ.get("HERB_VAULT_FILE", str(root / "var" / "decoction_vault.sqlite3")),
        "policy": os.environ.get("HERB_POLICY_DIR", str(root / "configs")),
        "snaps": os.environ.get("HERB_SNAPSHOT_DIR", str(root / "var" / "snapshots")),
        "fixtures": os.environ.get("HERB_FIXTURE_DIR", str(root / "sample_data")),
    }


def _ensure_bootstrapped(wf: PrescriptionScreeningWorkflow, fixture_dir: str) -> None:
    stats = wf.vault.collect_inventory_stats()
    if stats.get("materia_catalog", 0) == 0 or stats.get("pharmacopoeia_revisions", 0) == 0:
        wf.bootstrap_fixtures(fixture_dir)


def _cmd_bootstrap(wf: PrescriptionScreeningWorkflow, args: argparse.Namespace) -> int:
    print(json.dumps(wf.bootstrap_fixtures(args.fixture_dir), ensure_ascii=False, indent=2))
    return 0


def _cmd_screen(wf: PrescriptionScreeningWorkflow, args: argparse.Namespace) -> int:
    if args.auto_bootstrap:
        _ensure_bootstrapped(wf, args.fixture_dir)
    flags = [f.strip() for f in args.patient_flags.split(",") if f.strip()] if args.patient_flags else []
    if args.based_on_review_id or args.based_on_rx_id:
        submission = {
            "submission_id": args.submission_id or "",
            "batch_id": args.batch_id or "",
            "source_review_id": args.based_on_review_id or "",
            "source_rx_id": args.based_on_rx_id or "",
            "rx_id": args.rx_id,
            "raw_text": args.prescription,
            "patient_flags": flags,
            "preferred_method": args.preferred_method,
        }
        result = wf.revisions.submit_submission(submission)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("accepted") else 2
    res = wf.screen_prescription(
        raw_text=args.prescription,
        rx_id=args.rx_id,
        patient_flags=flags,
        preferred_method=args.preferred_method,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_revision_batch(wf: PrescriptionScreeningWorkflow, args: argparse.Namespace) -> int:
    if args.auto_bootstrap:
        _ensure_bootstrapped(wf, args.fixture_dir)
    document = json.loads(Path(args.json_file).read_text(encoding="utf-8"))
    report = wf.revisions.submit_batch(document)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("rejected_count", 0) == 0 else 2


def _cmd_revision_chains(wf: PrescriptionScreeningWorkflow, args: argparse.Namespace) -> int:
    payload = {
        "chains": wf.revisions.list_chains(),
        "submissions": wf.revisions.list_submissions(args.batch_id or ""),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_revise_dict(wf: PrescriptionScreeningWorkflow, args: argparse.Namespace) -> int:
    raw_doc = json.loads(Path(args.json_file).read_text(encoding="utf-8"))
    target = raw_doc[args.key] if args.key else raw_doc
    outcome = wf.commit_revision_document(target)
    print(json.dumps(outcome, ensure_ascii=False, indent=2))
    return 0 if outcome["committed"] else 2


def _cmd_probe_dirty(wf: PrescriptionScreeningWorkflow, args: argparse.Namespace) -> int:
    _ensure_bootstrapped(wf, args.fixture_dir)
    report = wf.run_dirty_probe(args.fixture_dir)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _cmd_ledger_inspect(wf: PrescriptionScreeningWorkflow, args: argparse.Namespace) -> int:
    overview = wf.ledger_overview()
    if args.write_snapshot and overview.get("current_revision"):
        cur = overview["current_revision"]
        receipt = wf.audit.write_atomic_snapshot(
            edition=cur["edition"],
            revision_code=cur["revision_code"],
            revision_digest=cur["revision_digest"],
            policy_digest=wf.policy_digest,
        )
        overview["snapshot_receipt"] = receipt.as_payload()
    print(json.dumps(overview, ensure_ascii=False, indent=2))
    return 0


def _cmd_listen(wf: PrescriptionScreeningWorkflow, args: argparse.Namespace) -> int:
    _ensure_bootstrapped(wf, args.fixture_dir)
    srv = create_gateway(args.bind, args.port, wf)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


COMMAND_HANDLERS: dict[str, Callable[[PrescriptionScreeningWorkflow, argparse.Namespace], int]] = {
    "bootstrap": _cmd_bootstrap,
    "screen": _cmd_screen,
    "revision-batch": _cmd_revision_batch,
    "revision-chains": _cmd_revision_chains,
    "revise-dict": _cmd_revise_dict,
    "probe-dirty": _cmd_probe_dirty,
    "ledger-inspect": _cmd_ledger_inspect,
    "listen": _cmd_listen,
}


def create_cli_parser() -> argparse.ArgumentParser:
    defaults = _resolve_defaults()
    parser = argparse.ArgumentParser(
        prog="herb-decoction-query",
        description="TCM hospital decoction piece alias rewrite and contraindication screening CLI",
    )
    parser.add_argument("--vault-file", default=defaults["vault"], help="SQLite WAL vault file path")
    parser.add_argument("--policy-dir", default=defaults["policy"], help="JSON policy directory")
    parser.add_argument("--snapshot-dir", default=defaults["snaps"], help="Atomic snapshot output folder")

    sub = parser.add_subparsers(dest="action", required=True)

    p_boot = sub.add_parser("bootstrap", help="Load herb catalog, initial pharmacopoeia revision, and safety rules")
    p_boot.add_argument("--fixture-dir", default=defaults["fixtures"])

    p_scr = sub.add_parser("screen", help="Screen a raw TCM prescription text")
    p_scr.add_argument("--prescription", required=True, help="Raw prescription string with herb clauses")
    p_scr.add_argument("--rx-id", default="CLI-RX")
    p_scr.add_argument("--patient-flags", default="", help="Comma-separated patient flags, e.g. PREGNANT")
    p_scr.add_argument("--preferred-method", default="", help="Preferred processing method, e.g. 醋炙")
    p_scr.add_argument("--auto-bootstrap", action="store_true")
    p_scr.add_argument("--fixture-dir", default=defaults["fixtures"])
    p_scr.add_argument(
        "--based-on-review-id",
        default="",
        help="Old version audit review_id to chain this revision onto (改方接链)",
    )
    p_scr.add_argument(
        "--based-on-rx-id",
        default="",
        help="Old prescription rx_id whose latest audit is the predecessor version",
    )
    p_scr.add_argument(
        "--submission-id",
        default="",
        help="Idempotency key for this revision submission; retries with the same id add no audit",
    )
    p_scr.add_argument("--batch-id", default="", help="Batch id when this screen belongs to a simultaneous revision batch")

    p_batch = sub.add_parser(
        "revision-batch",
        help="Submit a simultaneous batch of revised prescriptions (改方批次) with identity-based confirmation reuse",
    )
    p_batch.add_argument("--json-file", required=True, help="Batch JSON with batch_id and submissions[]")
    p_batch.add_argument("--auto-bootstrap", action="store_true")
    p_batch.add_argument("--fixture-dir", default=defaults["fixtures"])

    p_chains = sub.add_parser("revision-chains", help="List revision chains and submission ledger")
    p_chains.add_argument("--batch-id", default="", help="Optional batch id filter")

    p_rev = sub.add_parser("revise-dict", help="Register a new pharmacopoeia revision JSON")
    p_rev.add_argument("--json-file", required=True)
    p_rev.add_argument("--key", default="")

    p_dirty = sub.add_parser("probe-dirty", help="Execute dirty-data stress probe (overlap, cycle, OOD, conflicts)")
    p_dirty.add_argument("--fixture-dir", default=defaults["fixtures"])

    p_insp = sub.add_parser("ledger-inspect", help="Inspect persisted vault state and optionally write snapshot")
    p_insp.add_argument("--write-snapshot", action="store_true")

    p_srv = sub.add_parser("listen", help="Serve HTTP JSON gateway via ThreadingHTTPServer")
    p_srv.add_argument("--bind", default=os.environ.get("HERB_LISTEN_HOST", "127.0.0.1"))
    p_srv.add_argument("--port", type=int, default=int(os.environ.get("HERB_LISTEN_PORT", "8000")))
    p_srv.add_argument("--fixture-dir", default=defaults["fixtures"])
    return parser


def run_cli(argv: Sequence[str] | None = None) -> int:
    parser = create_cli_parser()
    args = parser.parse_args(argv)
    workflow = PrescriptionScreeningWorkflow(
        vault_file=args.vault_file,
        policy_dir=args.policy_dir,
        snapshot_dir=args.snapshot_dir,
    )
    handler = COMMAND_HANDLERS[args.action]
    return handler(workflow, args)


if __name__ == "__main__":
    sys.exit(run_cli())
