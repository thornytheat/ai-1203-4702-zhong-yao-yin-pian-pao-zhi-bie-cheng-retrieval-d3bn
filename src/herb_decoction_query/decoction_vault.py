"""SQLite WAL vault and atomic JSON snapshot storage for hospital herb pharmacy records."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any, Callable, TypeVar


ResultT = TypeVar("ResultT")

DDL_BLOCKS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS pharmacopoeia_revisions (
        rev_seq INTEGER PRIMARY KEY AUTOINCREMENT,
        edition TEXT NOT NULL,
        revision_code TEXT NOT NULL UNIQUE,
        valid_from TEXT NOT NULL,
        valid_until TEXT NOT NULL,
        curator TEXT NOT NULL,
        lifecycle TEXT NOT NULL,
        overlap_marker TEXT NOT NULL DEFAULT '',
        revision_digest TEXT NOT NULL,
        committed_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS herb_alias_edges (
        edge_id INTEGER PRIMARY KEY AUTOINCREMENT,
        revision_code TEXT NOT NULL,
        alias_term TEXT NOT NULL,
        target_term TEXT NOT NULL,
        region_tag TEXT NOT NULL,
        official_code TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS herb_canonical_groups (
        group_id INTEGER PRIMARY KEY AUTOINCREMENT,
        revision_code TEXT NOT NULL,
        member_term TEXT NOT NULL,
        representative_term TEXT NOT NULL,
        official_code TEXT NOT NULL,
        UNIQUE(revision_code, member_term)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS materia_catalog (
        piece_code TEXT PRIMARY KEY,
        canonical_name TEXT NOT NULL,
        base_herb TEXT NOT NULL,
        processing_method TEXT NOT NULL,
        nature_flavor_json TEXT NOT NULL,
        meridians_json TEXT NOT NULL,
        family_tag TEXT NOT NULL,
        pregnancy_risk TEXT NOT NULL,
        dose_min_g REAL NOT NULL,
        dose_max_g REAL NOT NULL,
        local_aliases_json TEXT NOT NULL,
        dispense_rank INTEGER NOT NULL,
        monthly_dispenses INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS incompatibility_rules (
        rule_id TEXT PRIMARY KEY,
        category TEXT NOT NULL,
        herb_a TEXT NOT NULL,
        herb_b TEXT NOT NULL,
        patient_flag TEXT NOT NULL,
        action TEXT NOT NULL,
        rationale TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS prescription_reviews (
        review_id TEXT PRIMARY KEY,
        rx_id TEXT NOT NULL,
        raw_prescription TEXT NOT NULL,
        edition TEXT NOT NULL,
        revision_code TEXT NOT NULL,
        revision_digest TEXT NOT NULL,
        policy_digest TEXT NOT NULL,
        verdict TEXT NOT NULL,
        ood_rejected INTEGER NOT NULL,
        body_json TEXT NOT NULL,
        audited_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS herb_confirmations (
        confirmation_id TEXT PRIMARY KEY,
        review_id TEXT NOT NULL,
        rx_id TEXT NOT NULL,
        line_index INTEGER NOT NULL,
        clause_term TEXT NOT NULL,
        raw_span TEXT NOT NULL DEFAULT '',
        char_begin INTEGER NOT NULL DEFAULT -1,
        char_end INTEGER NOT NULL DEFAULT -1,
        base_name TEXT NOT NULL DEFAULT '',
        processing_prefix TEXT NOT NULL DEFAULT '',
        inferred_method TEXT NOT NULL DEFAULT '',
        dosage_grams REAL,
        piece_code TEXT NOT NULL,
        canonical_name TEXT NOT NULL,
        base_herb TEXT NOT NULL,
        processing_method TEXT NOT NULL,
        family_tag TEXT NOT NULL,
        pregnancy_risk TEXT NOT NULL DEFAULT '',
        term_bm25 REAL NOT NULL DEFAULT 0,
        processing_fit REAL NOT NULL DEFAULT 0,
        property_overlap REAL NOT NULL DEFAULT 0,
        lexical_coverage REAL NOT NULL DEFAULT 0,
        basis_fingerprint TEXT NOT NULL,
        basis_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS revision_submissions (
        submission_id TEXT PRIMARY KEY,
        batch_id TEXT NOT NULL DEFAULT '',
        request_hash TEXT NOT NULL DEFAULT '',
        source_review_id TEXT NOT NULL DEFAULT '',
        source_rx_id TEXT NOT NULL DEFAULT '',
        rx_id TEXT NOT NULL,
        raw_text TEXT NOT NULL,
        patient_flags_json TEXT NOT NULL DEFAULT '[]',
        preferred_method TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        reject_reason TEXT NOT NULL DEFAULT '',
        review_id TEXT NOT NULL DEFAULT '',
        chain_id TEXT NOT NULL DEFAULT '',
        request_json TEXT NOT NULL,
        result_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS revision_chains (
        chain_id TEXT PRIMARY KEY,
        source_review_id TEXT NOT NULL UNIQUE,
        source_rx_id TEXT NOT NULL DEFAULT '',
        submission_id TEXT NOT NULL UNIQUE,
        batch_id TEXT NOT NULL DEFAULT '',
        successor_review_id TEXT NOT NULL UNIQUE,
        successor_rx_id TEXT NOT NULL DEFAULT '',
        source_verdict TEXT NOT NULL DEFAULT '',
        successor_verdict TEXT NOT NULL DEFAULT '',
        reuse_summary_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
)


def compute_confirmation_id(
    review_id: str,
    line_index: int,
    clause_term: str,
    piece_code: str,
) -> str:
    """Deterministic confirmation id so crash retries re-insert the same row."""
    seed = compute_canonical_sha256(
        {
            "review_id": review_id,
            "line_index": int(line_index),
            "clause_term": clause_term,
            "piece_code": piece_code,
        }
    )
    return f"HCF-{seed[:16].upper()}"


def compute_revision_review_id(submission_id: str) -> str:
    """Deterministic audit review id bound to one revision submission (retry-safe)."""
    seed = compute_canonical_sha256({"revision_submission_id": submission_id})
    return f"AUD-{seed[:14].upper()}"


def compute_chain_id(source_review_id: str) -> str:
    """Deterministic chain id for one old review version."""
    seed = compute_canonical_sha256({"source_review_id": source_review_id})
    return f"CHAIN-{seed[:16].upper()}"


def compute_canonical_sha256(obj: Any) -> str:
    encoded = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def persist_json_atomically(destination: Path, document: dict[str, Any]) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="vault_snap_",
            suffix=".tmp",
            dir=str(destination.parent),
            delete=False,
        ) as stream:
            tmp_path = Path(stream.name)
            stream.write(serialized)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, destination)
        return destination
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


class DecoctionVault:
    """Encapsulates WAL-mode SQLite persistence for hospital herb pharmacopoeia and audits."""

    def __init__(self, vault_file: str | Path) -> None:
        self._vault_file = Path(vault_file)
        self._vault_file.parent.mkdir(parents=True, exist_ok=True)
        self._bootstrap_tables()

    @property
    def vault_file(self) -> Path:
        return self._vault_file

    def _open_connection(self) -> sqlite3.Connection:
        handle = sqlite3.connect(str(self._vault_file), timeout=20.0)
        handle.row_factory = sqlite3.Row
        handle.execute("PRAGMA journal_mode=WAL;")
        handle.execute("PRAGMA busy_timeout=5000;")
        handle.execute("PRAGMA synchronous=NORMAL;")
        return handle

    def run_in_tx(self, callback: Callable[[sqlite3.Connection], ResultT]) -> ResultT:
        conn = self._open_connection()
        try:
            output = callback(conn)
            conn.commit()
            return output
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _bootstrap_tables(self) -> None:
        def _create(conn: sqlite3.Connection) -> None:
            for ddl in DDL_BLOCKS:
                conn.execute(ddl)

        self.run_in_tx(_create)

    def read_wal_mode(self) -> str:
        def _probe(conn: sqlite3.Connection) -> str:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"

        return self.run_in_tx(_probe)

    def collect_inventory_stats(self) -> dict[str, int]:
        table_names = (
            "pharmacopoeia_revisions",
            "herb_alias_edges",
            "herb_canonical_groups",
            "materia_catalog",
            "incompatibility_rules",
            "prescription_reviews",
            "herb_confirmations",
            "revision_submissions",
            "revision_chains",
        )

        def _count(conn: sqlite3.Connection) -> dict[str, int]:
            summary: dict[str, int] = {}
            for name in table_names:
                row = conn.execute(f"SELECT COUNT(*) AS total FROM {name}").fetchone()
                summary[name] = int(row["total"]) if row else 0
            return summary

        return self.run_in_tx(_count)

    def read_policy_files(self, policy_dir: str | Path) -> tuple[dict[str, Any], dict[str, Any], str]:
        root = Path(policy_dir)
        rules_cfg = json.loads((root / "decoction_rules.json").read_text(encoding="utf-8"))
        calib_cfg = json.loads((root / "calibration_profile.json").read_text(encoding="utf-8"))
        digest = compute_canonical_sha256({"decoction_rules": rules_cfg, "calibration_profile": calib_cfg})
        return rules_cfg, calib_cfg, digest
