"""Persistence and orchestration for batch prescription revision submissions.

Enforces the revision-chain invariants:

* A stable ``submission_id`` is the idempotency key: retrying an interrupted
  submission (same key) replays the stored 审单 and never writes a second audit.
* ``revision_chains.source_review_id`` is ``UNIQUE``: one old review version can
  be the predecessor of at most one accepted revision (``ONE_SUCCESSOR_PER_SOURCE_REVIEW``).
  A concurrent/duplicate second link is rejected with ``CHAIN_ALREADY_LINKED``.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, TYPE_CHECKING

from herb_decoction_query.decoction_vault import (
    DecoctionVault,
    compute_canonical_sha256,
    compute_chain_id,
)
from herb_decoction_query.prescription_revision.contracts import CHAIN_RULE_ONE_SUCCESSOR

if TYPE_CHECKING:
    from herb_decoction_query.workflow import PrescriptionScreeningWorkflow


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_submission(doc: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize one revision submission; derive a content key when absent."""
    sub = dict(doc or {})
    raw_text = str(sub.get("raw_text", "")).strip()
    if not raw_text:
        raise ValueError("revision submission requires non-empty 'raw_text'")
    sub["raw_text"] = raw_text
    flags = sub.get("patient_flags") or []
    if not isinstance(flags, list):
        raise ValueError("patient_flags must be a list")
    sub["patient_flags"] = [str(f).strip().upper() for f in flags if str(f).strip()]
    sub["preferred_method"] = str(sub.get("preferred_method", "") or "").strip()
    sub["batch_id"] = str(sub.get("batch_id", "") or "")
    sub["source_review_id"] = str(sub.get("source_review_id", "") or "")
    sub["source_rx_id"] = str(sub.get("source_rx_id", "") or "")
    sub["rx_id"] = str(sub.get("rx_id", "") or sub["source_rx_id"] or "RX-REV")
    sub["change_note"] = str(sub.get("change_note", "") or "")
    sub["edition"] = str(sub.get("edition", "CHP_2025"))
    if not sub.get("submission_id"):
        sub["submission_id"] = (
            "SUB-DERIVED-"
            + compute_canonical_sha256(
                {
                    "source_review_id": sub["source_review_id"],
                    "source_rx_id": sub["source_rx_id"],
                    "raw_text": sub["raw_text"],
                    "patient_flags": sub["patient_flags"],
                    "preferred_method": sub["preferred_method"],
                }
            )[:16].upper()
        )
    sub["request_hash"] = compute_canonical_sha256(
        {
            "submission_id": sub["submission_id"],
            "batch_id": sub["batch_id"],
            "source_review_id": sub["source_review_id"],
            "source_rx_id": sub["source_rx_id"],
            "rx_id": sub["rx_id"],
            "raw_text": sub["raw_text"],
            "patient_flags": sub["patient_flags"],
            "preferred_method": sub["preferred_method"],
            "edition": sub["edition"],
        }
    )
    return sub


class PrescriptionRevisionCoordinator:
    """Runs revision batches against the screening workflow and the revision ledger."""

    def __init__(self, workflow: "PrescriptionScreeningWorkflow") -> None:
        self.wf = workflow
        self.vault: DecoctionVault = workflow.vault
        self.audit = workflow.audit
        # Process-local serialization for check-then-link; the SQLite UNIQUE
        # constraint on revision_chains.source_review_id is the cross-process guard.
        import threading

        self._link_lock = threading.Lock()

    # ------------------------------------------------------------------ reads
    def load_confirmations(self, review_id: str) -> list[dict[str, Any]]:
        def _query(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(
                """
                SELECT * FROM herb_confirmations
                WHERE review_id = ?
                ORDER BY line_index ASC, confirmation_id ASC
                """,
                (review_id,),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                item["basis"] = json.loads(item.pop("basis_json", "{}") or "{}")
                result.append(item)
            return result

        return self.vault.run_in_tx(_query)

    def fetch_latest_review_for_rx(self, rx_id: str) -> dict[str, Any] | None:
        def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                """
                SELECT body_json FROM prescription_reviews
                WHERE rx_id = ?
                ORDER BY audited_at DESC, review_id DESC
                LIMIT 1
                """,
                (rx_id,),
            ).fetchone()
            return json.loads(row["body_json"]) if row else None

        return self.vault.run_in_tx(_query)

    def get_submission_record(self, submission_id: str) -> dict[str, Any] | None:
        def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT * FROM revision_submissions WHERE submission_id = ?",
                (submission_id,),
            ).fetchone()
            return dict(row) if row else None

        return self.vault.run_in_tx(_query)

    def find_chain_for_source(self, source_review_id: str) -> dict[str, Any] | None:
        def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT * FROM revision_chains WHERE source_review_id = ?",
                (source_review_id,),
            ).fetchone()
            if row is None:
                return None
            item = dict(row)
            item["reuse_summary"] = json.loads(item.pop("reuse_summary_json", "{}") or "{}")
            return item

        return self.vault.run_in_tx(_query)

    def list_chains(self) -> list[dict[str, Any]]:
        def _query(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(
                "SELECT * FROM revision_chains ORDER BY created_at ASC, chain_id ASC"
            ).fetchall()
            chains = []
            for row in rows:
                item = dict(row)
                item["reuse_summary"] = json.loads(item.pop("reuse_summary_json", "{}") or "{}")
                chains.append(item)
            return chains

        return self.vault.run_in_tx(_query)

    def list_submissions(self, batch_id: str = "") -> list[dict[str, Any]]:
        def _query(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            if batch_id:
                rows = conn.execute(
                    "SELECT * FROM revision_submissions WHERE batch_id = ? ORDER BY created_at ASC, submission_id ASC",
                    (batch_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM revision_submissions ORDER BY created_at ASC, submission_id ASC"
                ).fetchall()
            return [dict(row) for row in rows]

        return self.vault.run_in_tx(_query)

    # --------------------------------------------------------------- persistence
    def _insert_submission(
        self,
        conn: sqlite3.Connection,
        sub: dict[str, Any],
        status: str,
        reject_reason: str,
        result: dict[str, Any],
        review_id: str = "",
        chain_id: str = "",
    ) -> None:
        now = _utc_now()
        conn.execute(
            """
            INSERT OR REPLACE INTO revision_submissions (
                submission_id, batch_id, request_hash, source_review_id, source_rx_id,
                rx_id, raw_text, patient_flags_json, preferred_method, status,
                reject_reason, review_id, chain_id, request_json, result_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sub["submission_id"],
                sub.get("batch_id", ""),
                sub.get("request_hash", ""),
                sub.get("source_review_id", ""),
                sub.get("source_rx_id", ""),
                sub["rx_id"],
                sub["raw_text"],
                json.dumps(sub.get("patient_flags", []), ensure_ascii=False),
                sub.get("preferred_method", ""),
                status,
                reject_reason,
                review_id,
                chain_id,
                json.dumps(sub, ensure_ascii=False, sort_keys=True),
                json.dumps(result, ensure_ascii=False, sort_keys=True),
                now,
                now,
            ),
        )

    def _persist_rejection(self, sub: dict[str, Any], reason: str, result: dict[str, Any]) -> None:
        def _write(conn: sqlite3.Connection) -> None:
            self._insert_submission(conn, sub, "REJECTED", reason, result)

        self.vault.run_in_tx(_write)

    def _commit_accepted_link(
        self,
        sub: dict[str, Any],
        source_entry: dict[str, Any],
        result_payload: dict[str, Any],
    ) -> bool:
        """Atomically record the accepted submission and its unique chain link."""
        source_review_id = source_entry["review_id"]
        chain_id = compute_chain_id(source_review_id)
        review_id = result_payload["review_id"]
        reuse_summary = (result_payload.get("revision") or {}).get("reuse_summary", {})
        now = _utc_now()

        def _write(conn: sqlite3.Connection) -> None:
            self._insert_submission(
                conn,
                sub,
                "ACCEPTED",
                "",
                result_payload,
                review_id=review_id,
                chain_id=chain_id,
            )
            conn.execute(
                """
                INSERT INTO revision_chains (
                    chain_id, source_review_id, source_rx_id, submission_id, batch_id,
                    successor_review_id, successor_rx_id, source_verdict,
                    successor_verdict, reuse_summary_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chain_id,
                    source_review_id,
                    source_entry.get("rx_id", sub.get("source_rx_id", "")),
                    sub["submission_id"],
                    sub.get("batch_id", ""),
                    review_id,
                    sub["rx_id"],
                    source_entry.get("verdict", ""),
                    result_payload.get("verdict", ""),
                    json.dumps(reuse_summary, ensure_ascii=False, sort_keys=True),
                    now,
                ),
            )

        try:
            self.vault.run_in_tx(_write)
            return True
        except sqlite3.IntegrityError:
            return False

    # ------------------------------------------------------------------ actions
    def submit_submission(self, raw_submission: dict[str, Any]) -> dict[str, Any]:
        """Submit one revision; idempotent by ``submission_id`` and chain-cardinality safe."""
        sub = normalize_submission(raw_submission)
        sid = sub["submission_id"]

        existing = self.get_submission_record(sid)
        if existing is not None:
            if existing.get("request_hash") and existing["request_hash"] != sub["request_hash"]:
                return {
                    "accepted": False,
                    "replayed": False,
                    "status": "REJECTED",
                    "reason": "SUBMISSION_ID_CONTENT_MISMATCH",
                    "submission_id": sid,
                    "message": "同一 submission_id 携带了不同处方内容，拒绝覆盖既有提交",
                }
            stored_result = json.loads(existing.get("result_json") or "{}")
            stored_result["replayed"] = True
            stored_result["replay_submission_id"] = sid
            stored_result.setdefault("accepted", existing["status"] == "ACCEPTED")
            return stored_result

        with self._link_lock:
            # Re-check after acquiring the lock (a concurrent batch item may have linked).
            existing = self.get_submission_record(sid)
            if existing is not None:
                stored_result = json.loads(existing.get("result_json") or "{}")
                stored_result["replayed"] = True
                stored_result["replay_submission_id"] = sid
                stored_result.setdefault("accepted", existing["status"] == "ACCEPTED")
                return stored_result

            source_entry: dict[str, Any] | None = None
            if sub["source_review_id"]:
                source_entry = self.audit.fetch_entry(sub["source_review_id"])
                missing_reason = "SOURCE_REVIEW_NOT_FOUND"
            elif sub["source_rx_id"]:
                source_entry = self.fetch_latest_review_for_rx(sub["source_rx_id"])
                missing_reason = "SOURCE_REVIEW_NOT_FOUND"
            else:
                missing_reason = "SOURCE_REFERENCE_REQUIRED"

            if source_entry is None:
                result = {
                    "accepted": False,
                    "replayed": False,
                    "status": "REJECTED",
                    "reason": missing_reason,
                    "submission_id": sid,
                    "batch_id": sub.get("batch_id", ""),
                    "message": "找不到指定的旧版审单（source_review_id/source_rx_id），无法接链复审",
                }
                self._persist_rejection(sub, missing_reason, result)
                return result

            source_review_id = source_entry["review_id"]
            linked_chain = self.find_chain_for_source(source_review_id)
            if linked_chain is not None:
                reason = "CHAIN_ALREADY_LINKED"
                result = {
                    "accepted": False,
                    "replayed": False,
                    "status": "REJECTED",
                    "reason": reason,
                    "chain_rule": CHAIN_RULE_ONE_SUCCESSOR,
                    "submission_id": sid,
                    "batch_id": sub.get("batch_id", ""),
                    "source_review_id": source_review_id,
                    "existing_chain": linked_chain,
                    "message": "同一旧版审单只能接上一份改方；该旧版已有后继审单，本次提交不再新增审单",
                }
                self._persist_rejection(sub, reason, result)
                return result

            old_confirmations = self.load_confirmations(source_review_id)
            screen_result = self.wf.screen_revision_submission(
                sub, source_entry=source_entry, old_confirmations=old_confirmations
            )
            accepted_result = {
                "accepted": True,
                "replayed": False,
                "status": "ACCEPTED",
                "submission_id": sid,
                "batch_id": sub.get("batch_id", ""),
                **screen_result,
            }

            committed = self._commit_accepted_link(sub, source_entry, accepted_result)
            if not committed:
                linked_chain = self.find_chain_for_source(source_review_id)
                reason = "CHAIN_ALREADY_LINKED"
                result = {
                    "accepted": False,
                    "replayed": False,
                    "status": "REJECTED",
                    "reason": reason,
                    "chain_rule": CHAIN_RULE_ONE_SUCCESSOR,
                    "submission_id": sid,
                    "source_review_id": source_review_id,
                    "existing_chain": linked_chain,
                    "message": "并发提交竞争同一旧版接链，仅一份改方成功接链",
                }
                self._persist_rejection(sub, reason, result)
                return result

            return accepted_result

    def submit_batch(self, document: dict[str, Any]) -> dict[str, Any]:
        """Submit two (or more) revised prescriptions as one simultaneous batch."""
        if not isinstance(document, dict):
            raise ValueError("batch document must be a JSON object")
        items = document.get("submissions")
        if not isinstance(items, list) or not items:
            raise ValueError("batch document must contain a non-empty 'submissions' list")
        batch_id = str(document.get("batch_id", "") or "").strip()
        if not batch_id:
            batch_id = "BATCH-" + compute_canonical_sha256(
                [dict(item) for item in items]
            )[:12].upper()

        results: list[dict[str, Any]] = []
        for raw_item in items:
            if not isinstance(raw_item, dict):
                raise ValueError("each batch submission must be a JSON object")
            item = dict(raw_item)
            item.setdefault("batch_id", batch_id)
            results.append(self.submit_submission(item))

        replayed = sum(1 for r in results if r.get("replayed"))
        newly_accepted = sum(1 for r in results if not r.get("replayed") and r.get("accepted"))
        rejected = sum(1 for r in results if not r.get("replayed") and not r.get("accepted"))
        return {
            "batch_id": batch_id,
            "batch_replayed": bool(results) and all(bool(r.get("replayed")) for r in results),
            "submission_count": len(results),
            "accepted_count": newly_accepted,
            "rejected_count": rejected,
            "replayed_count": replayed,
            "chain_rule": CHAIN_RULE_ONE_SUCCESSOR,
            "results": results,
            "chains": self.list_chains(),
        }
