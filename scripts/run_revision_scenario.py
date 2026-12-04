#!/usr/bin/env python3
"""端到端驱动：在现有处方筛查入口上接着审两份改方，产出当前版本审单。

流程（对应任务约束）：
  1. 导入饮片库 / 现行药典修订 / 配伍规则（幂等 bootstrap）；
  2. 用现有 screen 入口审完 ward_prescriptions.jsonl 中的旧方，落库旧版审单与逐味检索确认；
  3. 一次性提交 sample_data/prescription_revision_batch.json 的两份改方（同批）；
     - 身份匹配沿用旧确认（抗行序调换 + 炮制写法变更，TRAP-57）；
     - 配伍依据变化的味重新召回并复审，当次依据写入审单 revision_review；
     - 同一旧版只能接一份后继（UNIQUE(source_review_id) + CHAIN_ALREADY_LINKED）；
  4. 原样重放同一批次模拟“中断后重试”，断言不新增审单；
  5. 追加同一旧版的重复接链探针，断言被拒且不产生审单；
  6. 新建 Workflow 重开 SQLite（模拟进程重启）再次重放，断言仍幂等；
  7. 导出带 SHA-256 封条的审计快照，并写 var/revision_scenario_report.json 与
     var/revision_audit_report.md（当前版本审单可读报告）。

仅依赖标准库；用法：
    PYTHONPATH=src python3 scripts/run_revision_scenario.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from herb_decoction_query.decoction_vault import persist_json_atomically  # noqa: E402
from herb_decoction_query.workflow import PrescriptionScreeningWorkflow  # noqa: E402


def _env_path(name: str, default: Path) -> Path:
    return Path(os.environ[name]) if os.environ.get(name) else default


def _load_ward_queue(fixture_dir: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in (fixture_dir / "ward_prescriptions.jsonl").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def _decision_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    return (result.get("revision") or {}).get("decisions", [])


def _render_markdown(report: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("# 改方复审当前版本审单报告")
    lines.append("")
    lines.append(f"- 批次号：`{report['batch']['batch_id']}`")
    lines.append(f"- 执行时间（UTC）：{report['generated_at']}")
    lines.append(f"- 现行药典：`{report['current_revision']['revision_code']}`"
                 f"（digest `{report['current_revision']['revision_digest'][:16]}…`）")
    lines.append(f"- 旧方审单 {report['old_review_count']} 份；改方审单 {report['revision_review_count']} 份")
    lines.append(f"- 批次结果：新接受 {report['batch']['accepted_count']}，"
                 f"拒绝 {report['batch']['rejected_count']}，重放 {report['batch']['replayed_count']}")
    lines.append(f"- 重试后审单总数不变：{report['counts']['reviews_after_retry']} 份；"
                 f"接链 {report['counts']['chains']} 条")
    lines.append("")
    lines.append("## 一、两份改方审单结论")
    lines.append("")
    lines.append("| 改方提交 | 新 rx_id | 审单号 | 裁决 | 旧版审单 | 沿用/重审 |")
    lines.append("|---|---|---|---|---|---|")
    for item in report["batch"]["results"]:
        if not item.get("accepted"):
            lines.append(f"| {item.get('submission_id')} | - | - | 拒绝：{item.get('reason')} | - | - |")
            continue
        summary = item["revision"]["reuse_summary"]
        lines.append(
            f"| {item['submission_id']} | {item['rx_id']} | `{item['review_id']}` | "
            f"**{item['verdict']}** | `{item['revision']['source_review_id']}` | "
            f"沿用 {summary['reused']} / 重审 {summary['rechecked']} / 新增 {summary['new']} |"
        )
    lines.append("")
    lines.append("## 二、逐味确认适用性与当次配伍依据（TRAP-57 身份匹配）")
    lines.append("")
    for item in report["batch"]["results"]:
        if not item.get("accepted"):
            continue
        lines.append(f"### {item['submission_id']}（{item['rx_id']}）→ {item['verdict']}")
        lines.append("")
        lines.append(f"新版原文：`{item['raw_text']}`")
        lines.append("")
        lines.append("| 新行号 | 新版饮片（行内词） | 匹配方式 | 旧行号 | 旧方词 | 判定 | 依据变化 | 当次确认饮片 / 族属 | 当次命中规则 |")
        lines.append("|---|---|---|---|---|---|---|---|---|")
        for d in _decision_rows(item):
            changes = "；".join(
                f"{c['field']}: {c['old']}→{c['new']}" for c in d.get("basis_changes", [])
            ) or "无"
            cb = d.get("current_basis") or {}
            piece = cb.get("piece") or {}
            rules = ", ".join(cb.get("fired_rule_ids", [])) or "—"
            lines.append(
                f"| {d['new_line_index']} | {d['new_clause_term']} | {d['match_strategy']} | "
                f"{d['old_line_index'] if d['old_line_index'] is not None else '—'} | "
                f"{d['old_clause_term'] or '—'} | **{d['applicability']}** | {changes} | "
                f"{piece.get('piece_code','')} {piece.get('canonical_name','')}（{piece.get('family_tag','')}） | {rules} |"
            )
        lines.append("")
        guard = item["contraindication"]
        lines.append("冲突裁决明细：")
        for rep in guard["conflict_reports"]:
            w = rep["winning_rule"]
            overridden = ", ".join(o["rule_id"] for o in rep["overridden_rules"]) or "无"
            lines.append(
                f"- `{rep['target_key']}` → 终局 `{rep['final_action']}`；"
                f"胜出规则 `{w['rule_id']}`（{w['category']}，优先级 {w['priority']}）；"
                f"被覆盖：{overridden}；涉及饮片：{', '.join(rep.get('piece_codes', []))}"
            )
        lines.append("")
    lines.append("## 三、链约束与幂等验证")
    lines.append("")
    probe = report["chain_conflict_probe"]
    lines.append(f"- 同一旧版重复接链探针 `{probe.get('submission_id')}`："
                 f"accepted={probe.get('accepted')}，reason=`{probe.get('reason')}`（符合“同一旧版只能接上一份”）。")
    lines.append(f"- 同批次原样重试：batch_replayed={report['retry_batch']['batch_replayed']}，"
                 f"replayed_count={report['retry_batch']['replayed_count']}，审单总数未增加。")
    lines.append(f"- 重启 Workflow 后再次重放：batch_replayed={report['restart_replay']['batch_replayed']}。")
    lines.append(f"- 接链条目：{len(report['chains'])} 条；快照封条校验：{report['snapshot']['seal_verified']}。")
    lines.append("")
    lines.append("> 本报告由 `scripts/run_revision_scenario.py` 依据 SQLite WAL 账本与原子快照自动生成；")
    lines.append("> 每份改方审单的完整 `revision_review`（含逐味 old_basis/current_basis 与规则依据）见")
    lines.append("> `var/decoction_vault.sqlite3` 的 `prescription_reviews.body_json` 与")
    lines.append("> `var/snapshots/prescription_audit_snapshot.json`。")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    vault_file = _env_path("HERB_VAULT_FILE", ROOT / "var" / "decoction_vault.sqlite3")
    policy_dir = _env_path("HERB_POLICY_DIR", ROOT / "configs")
    snapshot_dir = _env_path("HERB_SNAPSHOT_DIR", ROOT / "var" / "snapshots")
    fixture_dir = _env_path("HERB_FIXTURE_DIR", ROOT / "sample_data")
    report_dir = vault_file.parent

    wf = PrescriptionScreeningWorkflow(vault_file, policy_dir, snapshot_dir)
    boot = wf.bootstrap_fixtures(fixture_dir)

    # 1) 旧方队列：沿用既有 screen 入口逐份审完，确认结果落库（含 herb_confirmations）。
    ward = _load_ward_queue(fixture_dir)
    old_summaries: list[dict[str, Any]] = []
    for rx in ward:
        res = wf.screen_prescription(
            raw_text=rx["raw_text"],
            rx_id=rx["rx_id"],
            patient_flags=rx.get("patient_flags", []),
            preferred_method=rx.get("preferred_method", ""),
        )
        old_summaries.append(
            {
                "rx_id": rx["rx_id"],
                "review_id": res["review_id"],
                "verdict": res["verdict"],
                "raw_text": rx["raw_text"],
                "confirmation_count": len(wf.revisions.load_confirmations(res["review_id"])),
            }
        )

    reviews_before_batch = wf.vault.collect_inventory_stats()["prescription_reviews"]

    # 2) 两份改方同时提交。
    batch_doc = json.loads((fixture_dir / "prescription_revision_batch.json").read_text(encoding="utf-8"))
    batch = wf.revisions.submit_batch(batch_doc)
    if batch["accepted_count"] != 2 or batch["rejected_count"] != 0:
        raise RuntimeError(f"scenario batch expected 2 accepted, got {batch['accepted_count']}/{batch['rejected_count']}")

    reviews_after_batch = wf.vault.collect_inventory_stats()["prescription_reviews"]

    # 3) 中断重试：同一批次文档再提交一次（相同 submission_id 幂等键）。
    retry_batch = wf.revisions.submit_batch(batch_doc)
    reviews_after_retry = wf.vault.collect_inventory_stats()["prescription_reviews"]
    if not retry_batch["batch_replayed"] or retry_batch["replayed_count"] != 2:
        raise RuntimeError("retry batch was not fully replayed")
    if reviews_after_retry != reviews_after_batch:
        raise RuntimeError("retry created additional audit entries")

    # 4) 同一旧版重复接链探针（新 submission_id，指向已接链的 RX-1002 旧版）。
    probe = wf.revisions.submit_submission(
        {
            "submission_id": "SUB-PROBE-CHAIN-CONFLICT-RX1002",
            "batch_id": "BATCH-PROBE-CHAIN-CONFLICT",
            "source_rx_id": "RX-1002",
            "rx_id": "RX-1002-CHAIN-PROBE",
            "raw_text": "熟川乌３ｇ、法夏９ｇ、炙甘草６ｇ",
            "patient_flags": ["PREGNANT"],
            "preferred_method": "法制",
            "change_note": "同一旧版重复接链约束探针，预期 CHAIN_ALREADY_LINKED",
        }
    )
    if probe.get("accepted") or probe.get("reason") != "CHAIN_ALREADY_LINKED":
        raise RuntimeError(f"chain conflict probe unexpected: {probe.get('reason')}")
    reviews_after_probe = wf.vault.collect_inventory_stats()["prescription_reviews"]
    if reviews_after_probe != reviews_after_retry:
        raise RuntimeError("chain-conflict rejection created an audit entry")

    # 5) 重启恢复：新 Workflow 重开同一 SQLite 后重放批次。
    restarted = PrescriptionScreeningWorkflow(vault_file, policy_dir, snapshot_dir)
    restart_replay = restarted.revisions.submit_batch(batch_doc)
    if not restart_replay["batch_replayed"]:
        raise RuntimeError("post-restart replay was not idempotent")

    chains = restarted.revisions.list_chains()
    stats = restarted.vault.collect_inventory_stats()

    # 6) 原子快照（带 SHA-256 封条）。
    cur = restarted.registry.get_current_revision("CHP_2025")
    receipt = restarted.audit.write_atomic_snapshot(
        edition=cur.edition,
        revision_code=cur.revision_code,
        revision_digest=cur.revision_digest,
        policy_digest=restarted.policy_digest,
        filename="prescription_audit_snapshot.json",
    )
    seal_check = restarted.audit.verify_snapshot_file("prescription_audit_snapshot.json")

    from datetime import datetime, timezone

    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    report: dict[str, Any] = {
        "generated_at": generated_at,
        "vault_file": str(vault_file),
        "snapshot_file": receipt.file_path,
        "bootstrap": boot,
        "current_revision": {
            "edition": cur.edition,
            "revision_code": cur.revision_code,
            "revision_digest": cur.revision_digest,
            "policy_digest": restarted.policy_digest,
        },
        "old_reviews": old_summaries,
        "old_review_count": len(old_summaries),
        "revision_review_count": batch["accepted_count"],
        "batch": batch,
        "retry_batch": {
            "batch_id": retry_batch["batch_id"],
            "batch_replayed": retry_batch["batch_replayed"],
            "replayed_count": retry_batch["replayed_count"],
            "accepted_count": retry_batch["accepted_count"],
        },
        "chain_conflict_probe": {
            "submission_id": probe.get("submission_id"),
            "accepted": probe.get("accepted"),
            "reason": probe.get("reason"),
            "existing_chain_submission": (probe.get("existing_chain") or {}).get("submission_id"),
        },
        "restart_replay": {
            "batch_replayed": restart_replay["batch_replayed"],
            "replayed_count": restart_replay["replayed_count"],
        },
        "chains": chains,
        "counts": {
            "reviews_before_batch": reviews_before_batch,
            "reviews_after_batch": reviews_after_batch,
            "reviews_after_retry": reviews_after_retry,
            "reviews_after_probe": reviews_after_probe,
            "reviews_after_restart": stats["prescription_reviews"],
            "herb_confirmations": stats["herb_confirmations"],
            "submissions": stats["revision_submissions"],
            "chains": stats["revision_chains"],
        },
        "snapshot": {
            "file_path": receipt.file_path,
            "entry_count": receipt.entry_count,
            "sha256_seal": receipt.sha256_seal,
            "seal_verified": bool(seal_check.get("seal_verified")),
            "written_at": receipt.written_at,
        },
    }

    report_path = persist_json_atomically(report_dir / "revision_scenario_report.json", report)
    md_path = report_dir / "revision_audit_report.md"
    md_path.write_text(_render_markdown(report), encoding="utf-8")

    summary = {
        "report_json": str(report_path),
        "report_markdown": str(md_path),
        "snapshot": receipt.file_path,
        "old_reviews": [(o["rx_id"], o["verdict"]) for o in old_summaries],
        "revision_verdicts": [
            {"submission_id": r.get("submission_id"), "rx_id": r.get("rx_id"),
             "review_id": r.get("review_id"), "verdict": r.get("verdict"),
             "reuse": (r.get("revision") or {}).get("reuse_summary")}
            for r in batch["results"]
        ],
        "retry_idempotent": retry_batch["batch_replayed"],
        "chain_conflict_rejected": probe.get("reason") == "CHAIN_ALREADY_LINKED",
        "snapshot_seal_verified": bool(seal_check.get("seal_verified")),
        "counts": report["counts"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
