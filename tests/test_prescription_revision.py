"""Tests for 改方复审 (prescription revision re-audit):

* simultaneous two-revision batch and one-successor-per-old-version chain rule;
* idempotent retry after interruption (no duplicate 审单);
* identity-based confirmation reuse that survives line-order swaps and processing
  wording changes (TRAP-57 line-index cross-wiring regression);
* basis-change detection forcing re-audit with the current basis recorded in the
  audit entry;
* CLI and HTTP entry points for the revision flow.
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from herb_decoction_query.api_gateway import create_gateway
from herb_decoction_query.entrypoint import run_cli
from herb_decoction_query.workflow import PrescriptionScreeningWorkflow

REPO_ROOT = Path(__file__).resolve().parents[1]
POLICY_DIR = REPO_ROOT / "configs"
FIXTURE_DIR = REPO_ROOT / "sample_data"
BATCH_FIXTURE = FIXTURE_DIR / "prescription_revision_batch.json"

OLD_RX_1002_TEXT = "熟川乌３ｇ、法夏９ｇ、炙甘草６ｇ"
OLD_RX_1003_TEXT = "生晒参６ｇ、灵脂６ｇ"
R1_TEXT = "姜夏９ｇ、熟川乌３ｇ、炙甘草６ｇ"
R2_TEXT = "生晒参９ｇ、醋灵脂６ｇ"


class RevisionScenarioBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault_file = Path(self._tmp.name) / "revision_vault.sqlite3"
        self.snap_dir = Path(self._tmp.name) / "snaps"
        self.wf = PrescriptionScreeningWorkflow(self.vault_file, POLICY_DIR, self.snap_dir)
        boot = self.wf.bootstrap_fixtures(FIXTURE_DIR)
        self.assertEqual(boot["rules_loaded"], 6)
        self.old_1002 = self.wf.screen_prescription(
            OLD_RX_1002_TEXT,
            rx_id="RX-1002",
            patient_flags=["PREGNANT"],
            preferred_method="法制",
        )
        self.old_1003 = self.wf.screen_prescription(
            OLD_RX_1003_TEXT,
            rx_id="RX-1003",
            preferred_method="醋炙",
        )
        self.batch_doc = json.loads(BATCH_FIXTURE.read_text(encoding="utf-8"))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def submit_fixture_batch(self) -> dict:
        return self.wf.revisions.submit_batch(self.batch_doc)

    def decision(self, batch_result: dict, submission_id: str, clause_term: str) -> dict:
        result = next(r for r in batch_result["results"] if r["submission_id"] == submission_id)
        return next(d for d in result["revision"]["decisions"] if d["new_clause_term"] == clause_term)

    def revision_result(self, batch_result: dict, submission_id: str) -> dict:
        return next(r for r in batch_result["results"] if r["submission_id"] == submission_id)


class TestRevisionBatchAndChain(RevisionScenarioBase):
    def test_two_revisions_submitted_together_both_link_distinct_old_versions(self) -> None:
        batch = self.submit_fixture_batch()
        self.assertEqual(batch["submission_count"], 2)
        self.assertEqual(batch["accepted_count"], 2)
        self.assertEqual(batch["rejected_count"], 0)
        self.assertFalse(batch["batch_replayed"])

        chains = self.wf.revisions.list_chains()
        self.assertEqual(len(chains), 2)
        source_ids = {c["source_review_id"] for c in chains}
        self.assertEqual(source_ids, {self.old_1002["review_id"], self.old_1003["review_id"]})
        # Each old version links exactly one successor and every link is unique.
        self.assertEqual(len({c["successor_review_id"] for c in chains}), 2)

        entries = self.wf.audit.list_entries(limit=50)
        self.assertEqual(len(entries), 4)  # two old 审单 + two revision 审单
        r1 = self.revision_result(batch, "SUB-RX-1002-R1-20261204")
        r2 = self.revision_result(batch, "SUB-RX-1003-R2-20261204")
        self.assertEqual(r1["verdict"], "BLOCKED")
        self.assertEqual(r2["verdict"], "REVIEW_REQUIRED")

        persisted_r1 = self.wf.audit.fetch_entry(r1["review_id"])
        self.assertIsNotNone(persisted_r1)
        self.assertIn("revision_review", persisted_r1)
        self.assertEqual(persisted_r1["revision_review"]["submission_id"], "SUB-RX-1002-R1-20261204")
        self.assertEqual(persisted_r1["revision_review"]["source_review_id"], self.old_1002["review_id"])

    def test_same_old_version_can_link_only_one_successor(self) -> None:
        # The fixture batch already links RX-1002 to its R1 revision.
        self.submit_fixture_batch()
        revision_entries_before = [e for e in self.wf.audit.list_entries(limit=50) if "revision_review" in e]
        self.assertEqual(len(revision_entries_before), 2)

        # A second, different revision targeting the already-chained RX-1002 is rejected.
        duplicate = self.wf.revisions.submit_submission(
            {
                "submission_id": "SUB-DUP-RX1002-001",
                "batch_id": "BATCH-DUP-PROBE",
                "source_rx_id": "RX-1002",
                "rx_id": "RX-1002-DUP",
                "raw_text": OLD_RX_1002_TEXT,
                "patient_flags": ["PREGNANT"],
                "preferred_method": "法制",
            }
        )
        self.assertFalse(duplicate["accepted"])
        self.assertEqual(duplicate["reason"], "CHAIN_ALREADY_LINKED")
        self.assertIn("existing_chain", duplicate)
        chains_for_1002 = [c for c in self.wf.revisions.list_chains() if c["source_rx_id"] == "RX-1002"]
        self.assertEqual(len(chains_for_1002), 1)
        # The rejected duplicate created no additional audit entry.
        revision_entries_after = [e for e in self.wf.audit.list_entries(limit=50) if "revision_review" in e]
        self.assertEqual(len(revision_entries_after), 2)

    def test_two_same_source_submissions_in_one_batch_first_link_wins(self) -> None:
        doc = {
            "batch_id": "BATCH-SAME-SOURCE",
            "submissions": [
                {
                    "submission_id": "SUB-SAME-SOURCE-A",
                    "source_rx_id": "RX-1002",
                    "rx_id": "RX-1002-A",
                    "raw_text": R1_TEXT,
                    "patient_flags": ["PREGNANT"],
                    "preferred_method": "法制",
                },
                {
                    "submission_id": "SUB-SAME-SOURCE-B",
                    "source_rx_id": "RX-1002",
                    "rx_id": "RX-1002-B",
                    "raw_text": OLD_RX_1002_TEXT,
                    "patient_flags": ["PREGNANT"],
                    "preferred_method": "法制",
                },
            ],
        }
        batch = self.wf.revisions.submit_batch(doc)
        self.assertEqual(batch["accepted_count"], 1)
        self.assertEqual(batch["rejected_count"], 1)
        first = batch["results"][0]
        second = batch["results"][1]
        self.assertTrue(first["accepted"])
        self.assertFalse(second["accepted"])
        self.assertEqual(second["reason"], "CHAIN_ALREADY_LINKED")
        chains = [c for c in self.wf.revisions.list_chains() if c["source_review_id"] == self.old_1002["review_id"]]
        self.assertEqual(len(chains), 1)
        self.assertEqual(chains[0]["submission_id"], "SUB-SAME-SOURCE-A")
        # Only the winning revision produced a 审单.
        revision_entries = [e for e in self.wf.audit.list_entries(limit=50) if "revision_review" in e]
        self.assertEqual(len(revision_entries), 1)
        self.assertEqual(revision_entries[0]["rx_id"], "RX-1002-A")


class TestIdempotentRetry(RevisionScenarioBase):
    def test_retrying_same_batch_adds_no_audit(self) -> None:
        first = self.submit_fixture_batch()
        first_review_ids = [r["review_id"] for r in first["results"]]
        stats_after_first = self.wf.vault.collect_inventory_stats()
        self.assertEqual(stats_after_first["prescription_reviews"], 4)
        self.assertEqual(stats_after_first["revision_chains"], 2)

        # Simulate interrupted submission retry: identical batch document again.
        second = self.wf.revisions.submit_batch(self.batch_doc)
        self.assertTrue(second["batch_replayed"])
        self.assertEqual(second["replayed_count"], 2)
        self.assertEqual(second["accepted_count"], 0)
        stats_after_retry = self.wf.vault.collect_inventory_stats()
        self.assertEqual(stats_after_retry["prescription_reviews"], 4)
        self.assertEqual(stats_after_retry["revision_chains"], 2)
        self.assertEqual(
            [r["review_id"] for r in second["results"]],
            first_review_ids,
        )
        for result in second["results"]:
            self.assertTrue(result["replayed"])

    def test_retry_after_workflow_restart_still_idempotent(self) -> None:
        self.submit_fixture_batch()
        # Reopen the vault exactly like a process restart after an interruption.
        restarted = PrescriptionScreeningWorkflow(self.vault_file, POLICY_DIR, self.snap_dir)
        replayed = restarted.revisions.submit_batch(self.batch_doc)
        self.assertTrue(replayed["batch_replayed"])
        stats = restarted.vault.collect_inventory_stats()
        self.assertEqual(stats["prescription_reviews"], 4)
        self.assertEqual(stats["herb_confirmations"], 10)  # 3+2 old, 3+2 new

    def test_deterministic_review_id_rerecord_replaces_instead_of_duplicating(self) -> None:
        batch = self.submit_fixture_batch()
        r1 = self.revision_result(batch, "SUB-RX-1002-R1-20261204")
        old_confirmations = self.wf.revisions.load_confirmations(self.old_1002["review_id"])
        sub = next(s for s in self.batch_doc["submissions"] if s["submission_id"] == "SUB-RX-1002-R1-20261204")
        # Crash window: audit committed but submission ledger not yet written; retry re-runs the
        # deterministic revision screen with the same review id and confirmation ids.
        self.wf.screen_revision_submission(sub, source_entry=self.old_1002, old_confirmations=old_confirmations)
        stats = self.wf.vault.collect_inventory_stats()
        self.assertEqual(stats["prescription_reviews"], 4)
        self.assertEqual(stats["herb_confirmations"], 10)
        self.assertIsNotNone(self.wf.audit.fetch_entry(r1["review_id"]))


class TestIdentityReuseTrap57(RevisionScenarioBase):
    def test_swapped_lines_and_rewritten_processing_match_by_identity_not_index(self) -> None:
        batch = self.submit_fixture_batch()

        jiangxia = self.decision(batch, "SUB-RX-1002-R1-20261204", "姜夏")
        # The rewritten 半夏 line at new index 0 must bind the OLD 法夏 confirmation at old index 1,
        # never the old line-0 熟川乌 confirmation.
        self.assertTrue(jiangxia["matched"])
        self.assertEqual(jiangxia["match_strategy"], "BASE_HERB_IDENTITY")
        self.assertEqual(jiangxia["new_line_index"], 0)
        self.assertEqual(jiangxia["old_line_index"], 1)
        self.assertEqual(jiangxia["old_clause_term"], "法夏")
        self.assertEqual(jiangxia["identity_key"], "base_herb:半夏")
        self.assertEqual(jiangxia["applicability"], "RECHECKED")
        self.assertTrue(jiangxia["basis_changed"])
        changed_fields = {c["field"]: c for c in jiangxia["basis_changes"]}
        self.assertIn("piece_code", changed_fields)
        self.assertEqual(changed_fields["piece_code"]["old"], "CHP-0301-FBX")
        self.assertEqual(changed_fields["piece_code"]["new"], "CHP-0302-JBX")
        self.assertEqual(changed_fields["processing_method"]["old"], "法制")
        self.assertEqual(changed_fields["processing_method"]["new"], "姜炙")
        # Current basis recorded on the 审单 is the NEW 姜半夏 / 半夏族 basis with the 十八反 rule.
        self.assertEqual(jiangxia["current_basis"]["piece"]["piece_code"], "CHP-0302-JBX")
        self.assertEqual(jiangxia["current_basis"]["piece"]["family_tag"], "半夏族")
        self.assertIn("RULE-18F-02", jiangxia["current_basis"]["fired_rule_ids"])

        chuanwu = self.decision(batch, "SUB-RX-1002-R1-20261204", "熟川乌")
        self.assertEqual(chuanwu["new_line_index"], 1)
        self.assertEqual(chuanwu["old_line_index"], 0)  # moved from line 0 to line 1
        self.assertEqual(chuanwu["old_clause_term"], "熟川乌")
        self.assertEqual(chuanwu["applicability"], "REUSED")
        self.assertFalse(chuanwu["basis_changed"])
        self.assertEqual(chuanwu["current_basis"]["piece"]["piece_code"], "CHP-0401-ZCW")
        self.assertIn("RULE-PREG-01", chuanwu["current_basis"]["fired_rule_ids"])

        gancao = self.decision(batch, "SUB-RX-1002-R1-20261204", "炙甘草")
        self.assertEqual(gancao["old_line_index"], 2)
        self.assertEqual(gancao["applicability"], "REUSED")

        summary = self.revision_result(batch, "SUB-RX-1002-R1-20261204")["revision"]["reuse_summary"]
        self.assertEqual(summary["reused"], 2)
        self.assertEqual(summary["rechecked"], 1)
        self.assertFalse(summary["line_index_used_as_join_key"])

    def test_naive_line_index_carryover_would_misattribute_the_swapped_herb(self) -> None:
        """Regression guard for the TRAP-57 failure mode described in the task."""
        old_confirmations = self.wf.revisions.load_confirmations(self.old_1002["review_id"])
        old_by_index = sorted(old_confirmations, key=lambda c: c["line_index"])
        new_parsed = self.wf.parser.parse_prescription(R1_TEXT)

        # Forbidden naive strategy: string old confirmation[i] onto new clause[i].
        naive_attachment = {
            clause.herb_term: old_by_index[i]
            for i, clause in enumerate(new_parsed.clauses)
        }
        naive_jiangxia = naive_attachment["姜夏"]
        # New line 0 is 姜夏 (半夏), but index carry-over attaches old line 0 = 熟川乌/制川乌.
        self.assertEqual(naive_jiangxia["clause_term"], "熟川乌")
        self.assertEqual(naive_jiangxia["piece_code"], "CHP-0401-ZCW")
        self.assertEqual(naive_jiangxia["family_tag"], "乌头族")

        # The identity-based system instead binds 姜夏 to the 半夏 confirmation and still adjudicates
        # the real 乌头 + 半夏 eighteen-incompatibility on the new version.
        batch = self.submit_fixture_batch()
        r1 = self.revision_result(batch, "SUB-RX-1002-R1-20261204")
        self.assertEqual(r1["verdict"], "BLOCKED")
        pair_reports = [
            rep for rep in r1["contraindication"]["conflict_reports"]
            if rep["target_key"].startswith("PAIR:")
        ]
        self.assertEqual(len(pair_reports), 1)
        self.assertEqual(pair_reports[0]["target_key"], "PAIR:乌头族+半夏族")
        self.assertEqual(pair_reports[0]["winning_rule"]["rule_id"], "RULE-18F-02")
        self.assertEqual(pair_reports[0]["winning_rule"]["category"], "EIGHTEEN_INCOMPATIBLE")
        self.assertIn("CHP-0302-JBX", pair_reports[0]["piece_codes"])
        self.assertIn("CHP-0401-ZCW", pair_reports[0]["piece_codes"])

    def test_unchanged_identity_and_basis_reuses_confirmation_but_records_dose_change(self) -> None:
        batch = self.submit_fixture_batch()
        r2_shen = self.decision(batch, "SUB-RX-1003-R2-20261204", "生晒参")
        self.assertEqual(r2_shen["applicability"], "REUSED")
        self.assertFalse(r2_shen["basis_changed"])
        self.assertEqual(r2_shen["current_basis"]["piece"]["piece_code"], "CHP-0601-RS")
        dose_changes = [c for c in r2_shen["non_basis_changes"] if c["field"] == "dosage_grams"]
        self.assertEqual(len(dose_changes), 1)
        self.assertEqual(dose_changes[0]["old"], 6.0)
        self.assertEqual(dose_changes[0]["new"], 9.0)

        cuilingzhi = self.decision(batch, "SUB-RX-1003-R2-20261204", "醋灵脂")
        self.assertEqual(cuilingzhi["old_clause_term"], "灵脂")
        self.assertEqual(cuilingzhi["old_line_index"], 1)
        self.assertEqual(cuilingzhi["applicability"], "REUSED")
        self.assertEqual(cuilingzhi["current_basis"]["piece"]["piece_code"], "CHP-0602-WLZ")
        self.assertIn("RULE-19W-01", cuilingzhi["current_basis"]["fired_rule_ids"])
        self.assertEqual(
            self.revision_result(batch, "SUB-RX-1003-R2-20261204")["verdict"],
            "REVIEW_REQUIRED",
        )

    def test_context_basis_change_forces_recheck_and_records_current_basis(self) -> None:
        old_rx1001 = self.wf.screen_prescription(
            "🌿 醋元胡（醋炙）９ｇ、蜜甘草６ｇ、酒军６ｇ",
            rx_id="RX-1001",
            preferred_method="醋炙",
        )
        self.assertEqual(old_rx1001["verdict"], "APPROVED")
        result = self.wf.revisions.submit_submission(
            {
                "submission_id": "SUB-RX-1001-PREG-REV",
                "source_rx_id": "RX-1001",
                "rx_id": "RX-1001-R1",
                "raw_text": "🌿 醋元胡（醋炙）９ｇ、蜜甘草６ｇ、酒军６ｇ",
                "patient_flags": ["PREGNANT"],
                "preferred_method": "醋炙",
            }
        )
        self.assertTrue(result["accepted"])
        self.assertEqual(result["verdict"], "CAUTION_PASS")
        yanhusuo = next(d for d in result["revision"]["decisions"] if d["new_clause_term"] == "醋元胡")
        self.assertEqual(yanhusuo["applicability"], "RECHECKED")
        flagged = [c for c in yanhusuo["basis_changes"] if c["field"] == "patient_flags"]
        self.assertEqual(len(flagged), 1)
        self.assertEqual(flagged[0]["old"], "[]")
        self.assertIn("PREGNANT", flagged[0]["new"])
        self.assertIn("RULE-PREG-02", yanhusuo["current_basis"]["fired_rule_ids"])
        persisted = self.wf.audit.fetch_entry(result["review_id"])
        self.assertEqual(
            persisted["revision_review"]["context_basis"]["patient_flags"],
            ["PREGNANT"],
        )


class TestRevisionSnapshotAndInterfaces(RevisionScenarioBase):
    def test_atomic_snapshot_contains_revision_audit_basis_with_seal(self) -> None:
        batch = self.submit_fixture_batch()
        cur = self.wf.registry.get_current_revision("CHP_2025")
        receipt = self.wf.audit.write_atomic_snapshot(
            edition=cur.edition,
            revision_code=cur.revision_code,
            revision_digest=cur.revision_digest,
            policy_digest=self.wf.policy_digest,
            filename="prescription_audit_snapshot.json",
        )
        self.assertTrue(Path(receipt.file_path).is_file())
        verified = self.wf.audit.verify_snapshot_file("prescription_audit_snapshot.json")
        self.assertTrue(verified["seal_verified"])
        r1_id = self.revision_result(batch, "SUB-RX-1002-R1-20261204")["review_id"]
        entry = next(e for e in verified["payload"]["entries"] if e["review_id"] == r1_id)
        self.assertIn("revision_review", entry)
        self.assertEqual(entry["revision_review"]["reuse_summary"]["rechecked"], 1)

    def _exec_cli(self, *cli_args: str) -> tuple[int, dict]:
        out = io.StringIO()
        argv = [
            "--vault-file", str(self.vault_file),
            "--policy-dir", str(POLICY_DIR),
            "--snapshot-dir", str(self.snap_dir),
            *cli_args,
        ]
        with redirect_stdout(out):
            code = run_cli(argv)
        return code, json.loads(out.getvalue())

    def test_cli_revision_batch_retry_and_chain_conflict(self) -> None:
        # The base workflow already screened RX-1002/RX-1003 in this vault; the CLI shares the file.
        code, report = self._exec_cli("revision-batch", "--json-file", str(BATCH_FIXTURE))
        self.assertEqual(code, 0)
        self.assertEqual(report["accepted_count"], 2)

        code, replay = self._exec_cli("revision-batch", "--json-file", str(BATCH_FIXTURE))
        self.assertEqual(code, 0)
        self.assertTrue(replay["batch_replayed"])
        self.assertEqual(replay["replayed_count"], 2)

        code, chains = self._exec_cli("revision-chains")
        self.assertEqual(code, 0)
        self.assertEqual(len(chains["chains"]), 2)

        # Existing screen entry with revision flags enforces the same chain rule.
        code, conflict = self._exec_cli(
            "screen",
            "--prescription", OLD_RX_1002_TEXT,
            "--rx-id", "RX-1002-CLI-DUP",
            "--patient-flags", "PREGNANT",
            "--preferred-method", "法制",
            "--based-on-rx-id", "RX-1002",
            "--submission-id", "SUB-CLI-DUP-001",
        )
        self.assertEqual(code, 2)
        self.assertFalse(conflict["accepted"])
        self.assertEqual(conflict["reason"], "CHAIN_ALREADY_LINKED")

    def test_http_batch_and_single_conflict_endpoints(self) -> None:
        srv = create_gateway("127.0.0.1", 0, self.wf)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"

            def post(path: str, payload: dict) -> tuple[int, dict]:
                req = urllib.request.Request(
                    f"{base}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:  # type: ignore[attr-defined]
                    return exc.code, json.loads(exc.read().decode("utf-8"))

            status, batch = post("/v1/prescriptions/revisions/batch", self.batch_doc)
            self.assertEqual(status, 200)
            self.assertEqual(batch["accepted_count"], 2)

            with urllib.request.urlopen(f"{base}/v1/prescriptions/revisions/chains", timeout=5) as resp:
                chains_doc = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(len(chains_doc["chains"]), 2)

            status, conflict = post(
                "/v1/prescriptions/revisions",
                {
                    "submission_id": "SUB-HTTP-DUP-001",
                    "source_rx_id": "RX-1002",
                    "rx_id": "RX-1002-HTTP-DUP",
                    "raw_text": OLD_RX_1002_TEXT,
                    "patient_flags": ["PREGNANT"],
                    "preferred_method": "法制",
                },
            )
            self.assertEqual(status, 409)
            self.assertEqual(conflict["reason"], "CHAIN_ALREADY_LINKED")

            # Retrying the batch over HTTP is idempotent.
            status, replay = post("/v1/prescriptions/revisions/batch", self.batch_doc)
            self.assertEqual(status, 200)
            self.assertTrue(replay["batch_replayed"])

            # The original /v1/prescriptions/screen entry also accepts revision context and
            # replays the same submission id without creating another 审单.
            status, screen_replay = post(
                "/v1/prescriptions/screen",
                {
                    "raw_text": R1_TEXT,
                    "rx_id": "RX-1002-R1",
                    "patient_flags": ["PREGNANT"],
                    "preferred_method": "法制",
                    "based_on_rx_id": "RX-1002",
                    "idempotency_key": "SUB-RX-1002-R1-20261204",
                    "batch_id": "BATCH-WARD-20261204-REV-01",
                },
            )
            self.assertEqual(status, 200)
            self.assertTrue(screen_replay["replayed"])
            self.assertEqual(screen_replay["review_id"], "AUD-300A83B48A402E")
            stats = self.wf.vault.collect_inventory_stats()
            self.assertEqual(stats["prescription_reviews"], 4)
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
