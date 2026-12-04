"""Prescription revision (改方复审) domain contracts and pure reuse-planning logic.

The core safety rule implemented here:

* Old prescription recall confirmations are matched to new-version clauses by
  **herb identity** (resolved base herb / canonical piece), never by line
  ordinal. A revision that swaps two lines and rewrites one processing form
  must not cause ``old_confirmations[line_index]`` to be strung onto the wrong
  new clause (the TRAP-57 line-index cross-wiring failure).
* Every matched confirmation is judged still-applicable (``REUSED``) only when
  the resolved piece and the full compatibility basis fingerprint are unchanged;
  otherwise the clause is ``RECHECKED`` and the new pipeline re-runs recall and
  the contraindication arbitration on the current basis.
* Clauses with no old counterpart are ``NEW``; old confirmations without a new
  clause are reported as ``REMOVED``.
"""

from __future__ import annotations

from typing import Any

# Match strategies (identity keys, in priority order).
MATCH_BASE_HERB = "BASE_HERB_IDENTITY"
MATCH_CANONICAL = "CANONICAL_NAME"
MATCH_FAMILY_BASE = "FAMILY_AND_PARSER_BASE"
MATCH_CLAUSE_TERM = "CLAUSE_TERM"
MATCH_NONE = "NO_IDENTITY_MATCH"

# Applicability verdicts for one new clause against the old confirmation set.
APPLY_REUSED = "REUSED"
APPLY_RECHECKED = "RECHECKED"
APPLY_NEW = "NEW"
APPLY_REMOVED = "REMOVED"

CHAIN_RULE_ONE_SUCCESSOR = "ONE_SUCCESSOR_PER_SOURCE_REVIEW"

# Compatibility-basis fields whose change forces a fresh re-audit.
BASIS_PIECE_FIELDS = (
    "piece_code",
    "canonical_name",
    "base_herb",
    "processing_method",
    "family_tag",
    "pregnancy_risk",
)
BASIS_CONTEXT_FIELDS = (
    "edition",
    "revision_code",
    "revision_digest",
    "policy_digest",
    "rules_digest",
    "patient_flags",
)


def build_clause_basis(piece: Any, context: dict[str, Any]) -> dict[str, Any]:
    """Snapshot the exact piece + adjudication context that drives a 配伍 ruling."""
    return {
        "piece_code": getattr(piece, "piece_code", ""),
        "canonical_name": getattr(piece, "canonical_name", ""),
        "base_herb": getattr(piece, "base_herb", ""),
        "processing_method": getattr(piece, "processing_method", ""),
        "family_tag": getattr(piece, "family_tag", ""),
        "pregnancy_risk": getattr(piece, "pregnancy_risk", ""),
        "edition": context.get("edition", ""),
        "revision_code": context.get("revision_code", ""),
        "revision_digest": context.get("revision_digest", ""),
        "policy_digest": context.get("policy_digest", ""),
        "rules_digest": context.get("rules_digest", ""),
        "patient_flags": sorted(str(f) for f in context.get("patient_flags", [])),
    }


def build_confirmation_records(
    parsed: Any,
    expansion: Any,
    recall: Any,
    context: dict[str, Any],
) -> list[dict[str, Any]]:
    """Project the top recalled hit of every parsed clause into persistable confirmation rows."""
    top_hit_by_term: dict[str, Any] = {}
    for hit in recall.hits:
        top_hit_by_term.setdefault(hit.clause_term, hit)

    records: list[dict[str, Any]] = []
    for line_index, (clause, plan) in enumerate(zip(parsed.clauses, expansion.plans)):
        hit = top_hit_by_term.get(plan.input_term)
        if hit is None:
            continue
        piece = hit.piece
        basis = build_clause_basis(piece, context)
        records.append(
            {
                "line_index": line_index,
                "clause_term": clause.herb_term,
                "raw_span": clause.raw_span,
                "char_begin": clause.char_begin,
                "char_end": clause.char_end,
                "base_name": clause.base_name,
                "processing_prefix": clause.processing_prefix,
                "inferred_method": plan.processing_method,
                "dosage_grams": plan.dosage_grams,
                "piece_code": piece.piece_code,
                "canonical_name": piece.canonical_name,
                "base_herb": piece.base_herb,
                "processing_method": piece.processing_method,
                "family_tag": piece.family_tag,
                "pregnancy_risk": piece.pregnancy_risk,
                "term_bm25": hit.term_bm25,
                "processing_fit": hit.processing_fit,
                "property_overlap": hit.property_overlap,
                "lexical_coverage": hit.lexical_coverage,
                "basis": basis,
            }
        )
    return records


def _top_hit_by_term(recall: Any) -> dict[str, Any]:
    top: dict[str, Any] = {}
    for hit in recall.hits:
        top.setdefault(hit.clause_term, hit)
    return top


def identity_match_score(new_clause: Any, new_plan: Any, new_hit: Any | None, old: dict[str, Any]) -> tuple[int, str]:
    """Score an identity match between a new clause and an old confirmation.

    Line ordinal is deliberately absent: order swaps must not affect matching.
    """
    new_piece = getattr(new_hit, "piece", None) if new_hit is not None else None
    new_base = getattr(new_piece, "base_herb", "") if new_piece is not None else ""
    new_family = getattr(new_piece, "family_tag", "") if new_piece is not None else ""
    new_canon = getattr(new_piece, "canonical_name", "") if new_piece is not None else ""
    if not new_canon:
        new_canon = getattr(new_plan, "canonical_term", "") or ""

    old_base = str(old.get("base_herb", ""))
    old_family = str(old.get("family_tag", ""))
    old_canon = str(old.get("canonical_name", ""))
    old_term = str(old.get("clause_term", ""))

    if new_base and old_base and new_base == old_base:
        return 100, MATCH_BASE_HERB
    if new_canon and old_canon and new_canon == old_canon:
        return 95, MATCH_CANONICAL
    parser_base = str(getattr(new_clause, "base_name", "") or "")
    if new_family and old_family == new_family and parser_base and parser_base == str(old.get("base_name", "")):
        return 70, MATCH_FAMILY_BASE
    if getattr(new_clause, "herb_term", "") and new_clause.herb_term == old_term:
        return 60, MATCH_CLAUSE_TERM
    return 0, MATCH_NONE


def compare_basis(old_basis: dict[str, Any], new_basis: dict[str, Any]) -> list[dict[str, str]]:
    """Return the compatibility-basis fields that changed between two versions."""
    changes: list[dict[str, str]] = []
    for field in BASIS_PIECE_FIELDS + BASIS_CONTEXT_FIELDS:
        old_val = old_basis.get(field, "")
        new_val = new_basis.get(field, "")
        if field == "patient_flags":
            old_cmp = sorted(str(v) for v in (old_val or []))
            new_cmp = sorted(str(v) for v in (new_val or []))
        else:
            old_cmp = "" if old_val is None else str(old_val)
            new_cmp = "" if new_val is None else str(new_val)
        if old_cmp != new_cmp:
            changes.append({"field": field, "old": str(old_val), "new": str(new_val)})
    return changes


def build_piece_guard_basis(guard_assessment: Any) -> dict[str, list[dict[str, Any]]]:
    """Map every recalled piece code to the arbitration targets/rules that touched it."""
    mapping: dict[str, list[dict[str, Any]]] = {}
    for report in getattr(guard_assessment, "conflict_reports", ()):
        payload = report.as_payload()
        target_view = {
            "target_key": payload["target_key"],
            "final_action": payload["final_action"],
            "winning_rule": payload["winning_rule"],
            "overridden_rule_ids": [item["rule_id"] for item in payload["overridden_rules"]],
            "multi_rule_conflict": payload["multi_rule_conflict"],
        }
        for code in payload.get("piece_codes", []):
            mapping.setdefault(code, []).append(target_view)
    return mapping


def build_reuse_plan(
    old_confirmations: list[dict[str, Any]],
    parsed: Any,
    expansion: Any,
    recall: Any,
    guard_assessment: Any | None,
    new_context: dict[str, Any],
    source_entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Decide, per new clause, which old confirmation still applies and why.

    Returns a JSON-serializable plan with ``decisions`` (one per new clause),
    ``removed`` (old clauses absent from the new version), and ``summary``.
    """
    top_new = _top_hit_by_term(recall)
    piece_guard = build_piece_guard_basis(guard_assessment) if guard_assessment is not None else {}

    # Score every new-clause x old-confirmation identity pair and assign one-to-one.
    pair_candidates: list[tuple[int, int, int, str]] = []
    for new_index, (clause, plan) in enumerate(zip(parsed.clauses, expansion.plans)):
        hit = top_new.get(plan.input_term)
        for old_index, old in enumerate(old_confirmations):
            score, strategy = identity_match_score(clause, plan, hit, old)
            if score > 0:
                pair_candidates.append((score, new_index, old_index, strategy))
    pair_candidates.sort(key=lambda item: (-item[0], item[1], item[2], item[3]))

    assigned_old: dict[int, int] = {}
    used_old: set[int] = set()
    match_strategy: dict[int, str] = {}
    match_score: dict[int, int] = {}
    for score, new_index, old_index, strategy in pair_candidates:
        if new_index in assigned_old or old_index in used_old:
            continue
        assigned_old[new_index] = old_index
        used_old.add(old_index)
        match_strategy[new_index] = strategy
        match_score[new_index] = score

    decisions: list[dict[str, Any]] = []
    for new_index, (clause, plan) in enumerate(zip(parsed.clauses, expansion.plans)):
        hit = top_new.get(plan.input_term)
        new_basis = build_clause_basis(hit.piece if hit is not None else None, new_context)
        dose_old: float | None = None
        dose_new = plan.dosage_grams

        if new_index not in assigned_old:
            decisions.append(
                {
                    "new_line_index": new_index,
                    "new_clause_term": clause.herb_term,
                    "new_raw_span": clause.raw_span,
                    "new_char_begin": clause.char_begin,
                    "new_char_end": clause.char_end,
                    "dosage_grams": dose_new,
                    "matched": False,
                    "match_strategy": MATCH_NONE,
                    "match_score": 0,
                    "old_line_index": None,
                    "old_clause_term": None,
                    "old_confirmation_id": None,
                    "applicability": APPLY_NEW,
                    "basis_changed": True,
                    "basis_changes": [],
                    "non_basis_changes": [],
                    "identity_key": _identity_key_for(new_basis, clause),
                    "old_basis": None,
                    "current_basis": _current_basis_view(
                        new_index, clause, plan, hit, new_basis, piece_guard
                    ),
                    "decision_reason": "新版新增饮片行，无旧方确认可沿用，已走完整召回与配伍审查",
                }
            )
            continue

        old_index = assigned_old[new_index]
        old = old_confirmations[old_index]
        old_basis = dict(old.get("basis") or {})
        changes = compare_basis(old_basis, new_basis)
        non_basis: list[dict[str, Any]] = []
        dose_old = old.get("dosage_grams")
        if dose_old != dose_new and not (dose_old is None and dose_new is None):
            non_basis.append(
                {"field": "dosage_grams", "old": dose_old, "new": dose_new, "note": "剂量调整不改变配伍族属依据"}
            )

        basis_changed = bool(changes)
        applicability = APPLY_RECHECKED if basis_changed else APPLY_REUSED
        if basis_changed:
            reason = "身份匹配到旧方同一饮片，但炮制写法/确认饮片或裁决上下文变化，旧确认不再直接适用，已按新版依据重新召回并复审"
        else:
            reason = "身份键一致且饮片与配伍依据指纹未变，旧方核对确认继续沿用（行序变化不影响身份匹配）"

        decisions.append(
            {
                "new_line_index": new_index,
                "new_clause_term": clause.herb_term,
                "new_raw_span": clause.raw_span,
                "new_char_begin": clause.char_begin,
                "new_char_end": clause.char_end,
                "dosage_grams": dose_new,
                "matched": True,
                "match_strategy": match_strategy.get(new_index, MATCH_NONE),
                "match_score": match_score.get(new_index, 0),
                "old_line_index": int(old["line_index"]),
                "old_clause_term": old.get("clause_term", ""),
                "old_confirmation_id": old.get("confirmation_id", ""),
                "applicability": applicability,
                "basis_changed": basis_changed,
                "basis_changes": changes,
                "non_basis_changes": non_basis,
                "identity_key": _identity_key_for(new_basis, clause),
                "old_basis": old_basis,
                "current_basis": _current_basis_view(
                    new_index, clause, plan, hit, new_basis, piece_guard
                ),
                "decision_reason": reason,
            }
        )

    removed: list[dict[str, Any]] = []
    for old_index, old in enumerate(old_confirmations):
        if old_index in used_old:
            continue
        removed.append(
            {
                "old_line_index": int(old["line_index"]),
                "old_clause_term": old.get("clause_term", ""),
                "confirmation_id": old.get("confirmation_id", ""),
                "piece_code": old.get("piece_code", ""),
                "canonical_name": old.get("canonical_name", ""),
                "base_herb": old.get("base_herb", ""),
                "family_tag": old.get("family_tag", ""),
                "reason": "新版方中已无同一身份饮片行",
            }
        )

    summary = {
        "new_clause_count": len(decisions),
        "old_confirmation_count": len(old_confirmations),
        "reused": sum(1 for d in decisions if d["applicability"] == APPLY_REUSED),
        "rechecked": sum(1 for d in decisions if d["applicability"] == APPLY_RECHECKED),
        "new": sum(1 for d in decisions if d["applicability"] == APPLY_NEW),
        "removed": len(removed),
        "line_index_used_as_join_key": False,
        "join_key": "herb_identity(base_herb/canonical) + compatibility_basis_fingerprint",
    }
    return {"summary": summary, "decisions": decisions, "removed": removed}


def _identity_key_for(new_basis: dict[str, Any], clause: Any) -> str:
    base = new_basis.get("base_herb") or ""
    if base:
        return f"base_herb:{base}"
    canon = new_basis.get("canonical_name") or ""
    if canon:
        return f"canonical:{canon}"
    return f"term:{getattr(clause, 'herb_term', '')}"


def _current_basis_view(
    new_index: int,
    clause: Any,
    plan: Any,
    hit: Any | None,
    new_basis: dict[str, Any],
    piece_guard: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    piece_code = new_basis.get("piece_code", "")
    view: dict[str, Any] = {
        "line_index": new_index,
        "clause_term": getattr(clause, "herb_term", ""),
        "input_processing_method": getattr(plan, "processing_method", ""),
        "piece": {
            "piece_code": piece_code,
            "canonical_name": new_basis.get("canonical_name", ""),
            "base_herb": new_basis.get("base_herb", ""),
            "processing_method": new_basis.get("processing_method", ""),
            "family_tag": new_basis.get("family_tag", ""),
            "pregnancy_risk": new_basis.get("pregnancy_risk", ""),
        },
        "retrieval_scores": None,
        "guard_targets": piece_guard.get(piece_code, []) if piece_code else [],
        "fired_rule_ids": sorted(
            {
                w["winning_rule"]["rule_id"]
                for w in piece_guard.get(piece_code, [])
                if w.get("winning_rule")
            }
            | {
                rid
                for w in piece_guard.get(piece_code, [])
                for rid in w.get("overridden_rule_ids", [])
            }
        ),
        "basis_fingerprint": compute_basis_fingerprint(new_basis),
    }
    if hit is not None:
        view["retrieval_scores"] = {
            "term_bm25": round(float(hit.term_bm25), 6),
            "processing_fit": round(float(hit.processing_fit), 6),
            "property_overlap": round(float(hit.property_overlap), 6),
            "lexical_coverage": round(float(hit.lexical_coverage), 6),
        }
    return view


def compute_basis_fingerprint(basis: dict[str, Any]) -> str:
    from herb_decoction_query.decoction_vault import compute_canonical_sha256

    return compute_canonical_sha256(basis)
