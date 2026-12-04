"""SQLite WAL prescription screening audit ledger and atomic JSON snapshot exporter."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from herb_decoction_query.contraindication_guard.contracts import GuardAssessment
from herb_decoction_query.decoction_vault import (
    DecoctionVault,
    compute_canonical_sha256,
    compute_confirmation_id,
    persist_json_atomically,
)
from herb_decoction_query.dosage_ranker.contracts import RankingBatchResult
from herb_decoction_query.prescription_audit.contracts import (
    PrescriptionAuditEntry,
    VaultSnapshotReceipt,
)
from herb_decoction_query.processing_expander.contracts import PrescriptionExpansionResult


class PrescriptionAuditLedger:
    """Persists prescription screening verdicts linked to active pharmacopoeia revision hashes."""

    def __init__(self, vault: DecoctionVault, snapshot_folder: str | Path) -> None:
        self._vault = vault
        self._snapshot_folder = Path(snapshot_folder)
        self._snapshot_folder.mkdir(parents=True, exist_ok=True)

    def _utc_now(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def record_review(
        self,
        rx_id: str,
        raw_prescription: str,
        expansion: PrescriptionExpansionResult,
        guard: GuardAssessment,
        ranking: RankingBatchResult,
        span_checks: list[dict[str, Any]],
        review_id: str | None = None,
        clause_confirmations: list[dict[str, Any]] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> PrescriptionAuditEntry:
        audited_at = self._utc_now()
        if review_id:
            final_review_id = review_id
        else:
            seed = compute_canonical_sha256(
                {
                    "rx_id": rx_id,
                    "raw": raw_prescription,
                    "revision_digest": expansion.revision_digest,
                    "policy_digest": expansion.policy_digest,
                    "audited_at": audited_at,
                }
            )
            final_review_id = f"AUD-{seed[:14].upper()}"
        verdict = "OOD_REJECTED" if ranking.calibration.ood_rejected else guard.overall_verdict
        entry = PrescriptionAuditEntry(
            review_id=final_review_id,
            rx_id=rx_id,
            raw_prescription=raw_prescription,
            edition=expansion.edition,
            revision_code=expansion.revision_code,
            revision_digest=expansion.revision_digest,
            policy_digest=expansion.policy_digest,
            verdict=verdict,
            ood_rejected=ranking.calibration.ood_rejected,
            blocked_codes=list(guard.blocked_piece_codes),
            top_piece_codes=[item.piece.piece_code for item in ranking.items[:6]],
            span_checks=span_checks,
            audited_at=audited_at,
            extra=extra,
        )
        body_str = json.dumps(entry.as_payload(), ensure_ascii=False, sort_keys=True)
        confirmation_rows = list(clause_confirmations or [])

        def _insert(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT OR REPLACE INTO prescription_reviews (
                    review_id, rx_id, raw_prescription, edition, revision_code,
                    revision_digest, policy_digest, verdict, ood_rejected, body_json, audited_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.review_id,
                    entry.rx_id,
                    entry.raw_prescription,
                    entry.edition,
                    entry.revision_code,
                    entry.revision_digest,
                    entry.policy_digest,
                    entry.verdict,
                    1 if entry.ood_rejected else 0,
                    body_str,
                    entry.audited_at,
                ),
            )
            for rec in confirmation_rows:
                piece_code = str(rec["piece_code"])
                line_index = int(rec["line_index"])
                clause_term = str(rec["clause_term"])
                confirmation_id = compute_confirmation_id(
                    entry.review_id, line_index, clause_term, piece_code
                )
                basis = rec.get("basis") or {}
                conn.execute(
                    """
                    INSERT OR REPLACE INTO herb_confirmations (
                        confirmation_id, review_id, rx_id, line_index, clause_term,
                        raw_span, char_begin, char_end, base_name, processing_prefix,
                        inferred_method, dosage_grams, piece_code, canonical_name,
                        base_herb, processing_method, family_tag, pregnancy_risk,
                        term_bm25, processing_fit, property_overlap, lexical_coverage,
                        basis_fingerprint, basis_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        confirmation_id,
                        entry.review_id,
                        entry.rx_id,
                        line_index,
                        clause_term,
                        str(rec.get("raw_span", "")),
                        int(rec.get("char_begin", -1)),
                        int(rec.get("char_end", -1)),
                        str(rec.get("base_name", "")),
                        str(rec.get("processing_prefix", "")),
                        str(rec.get("inferred_method", "")),
                        rec.get("dosage_grams"),
                        piece_code,
                        str(rec.get("canonical_name", "")),
                        str(rec.get("base_herb", "")),
                        str(rec.get("processing_method", "")),
                        str(rec.get("family_tag", "")),
                        str(rec.get("pregnancy_risk", "")),
                        float(rec.get("term_bm25", 0.0)),
                        float(rec.get("processing_fit", 0.0)),
                        float(rec.get("property_overlap", 0.0)),
                        float(rec.get("lexical_coverage", 0.0)),
                        str(rec.get("basis_fingerprint") or compute_canonical_sha256(basis)),
                        json.dumps(basis, ensure_ascii=False, sort_keys=True),
                        audited_at,
                    ),
                )

        self._vault.run_in_tx(_insert)
        return entry

    def fetch_entry(self, review_id: str) -> dict[str, Any] | None:
        def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT body_json FROM prescription_reviews WHERE review_id = ?",
                (review_id,),
            ).fetchone()
            return json.loads(row["body_json"]) if row else None

        return self._vault.run_in_tx(_query)

    def list_entries(self, revision_code: str = "", limit: int = 100) -> list[dict[str, Any]]:
        def _query(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            if revision_code:
                rows = conn.execute(
                    """
                    SELECT body_json FROM prescription_reviews
                    WHERE revision_code = ?
                    ORDER BY audited_at DESC, review_id DESC
                    LIMIT ?
                    """,
                    (revision_code, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT body_json FROM prescription_reviews
                    ORDER BY audited_at DESC, review_id DESC
                    LIMIT ?
                    """,
                    (int(limit),),
                ).fetchall()
            return [json.loads(r["body_json"]) for r in rows]

        return self._vault.run_in_tx(_query)

    def write_atomic_snapshot(
        self,
        edition: str,
        revision_code: str,
        revision_digest: str,
        policy_digest: str,
        filename: str = "prescription_audit_snapshot.json",
    ) -> VaultSnapshotReceipt:
        entries = self.list_entries(limit=500)
        blocked_reviews = sum(1 for e in entries if e.get("verdict") == "BLOCKED")
        ood_reviews = sum(1 for e in entries if e.get("ood_rejected"))
        payload = {
            "edition": edition,
            "revision_code": revision_code,
            "revision_digest": revision_digest,
            "policy_digest": policy_digest,
            "entry_count": len(entries),
            "blocked_reviews": blocked_reviews,
            "ood_reviews": ood_reviews,
            "entries": entries,
        }
        seal = compute_canonical_sha256(payload)
        written_at = self._utc_now()
        document = {"sha256_seal": seal, "written_at": written_at, "payload": payload}
        out_file = persist_json_atomically(self._snapshot_folder / filename, document)
        return VaultSnapshotReceipt(
            file_path=str(out_file),
            entry_count=len(entries),
            sha256_seal=seal,
            written_at=written_at,
        )

    def verify_snapshot_file(self, filename: str = "prescription_audit_snapshot.json") -> dict[str, Any]:
        path = self._snapshot_folder / filename
        doc = json.loads(path.read_text(encoding="utf-8"))
        recomputed = compute_canonical_sha256(doc.get("payload", {}))
        doc["seal_verified"] = bool(doc.get("sha256_seal") and doc.get("sha256_seal") == recomputed)
        return doc
