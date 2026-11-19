#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""三轮在线平滑迁移与三波标准压测定稿引擎（xiaonuo-v2.0 · score_run.py）。

注意：
- 正式流程中，本脚本仅在所有评委盲评提交完毕后，由 finalize.py 统一调用以定稿客观分（A30 + B15 + C25 = 70 分）；
- 维护者也可附加 --no-record / --out-dir 对单个沙盒目录或参考实现执行独立冒烟验证；
- 压测明细仅写入运行目录（result.json / 评分.json / audit_report.md / wave_trace.jsonl），
  绝不写入 leaderboard/blind/。
"""
from __future__ import annotations

from pathlib import Path
import argparse
import datetime
import json
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))

import metrics  # noqa: E402
import objective_cache  # noqa: E402
import workload  # noqa: E402


def _render_audit_markdown(model_name: str, run_dir: Path, report: dict, scores: dict, timing: dict) -> str:
    ad = scores["A_detail"]
    bd = scores["B_detail"]
    cd = scores["C_detail"]
    e2e_min = round((timing.get("endToEndSeconds") or 0.0) / 60.0, 2)
    lines = [
        f"# 客观压测审计报告 · {model_name}",
        "",
        f"- **基准版本**：`{scores.get('version', 'xiaonuo-v2.0')}`",
        f"- **运行目录**：`{run_dir.name}`",
        f"- **评测时间**：`{scores.get('scored_at') or datetime.datetime.now():%Y-%m-%d %H:%M:%S}`"
        if not isinstance(scores.get("scored_at"), str)
        else f"- **评测时间**：`{scores.get('scored_at')}`",
        f"- **评分配置与脚本指纹（`scoring_sha256`）**：`{scores.get('scoring_sha256', '-')}`",
        f"- **冻结交付物快照指纹（`deliverable_sha256`）**：`{scores.get('deliverable_sha256', '-')}`",
        f"- **服务启动状态**：{'正常 (200 OK)' if report.get('service_healthy') else '启动失败/超时'}",
        f"- **业务实现状态**：{'未实现空壳 (HTTP 501)' if report.get('not_implemented') else '已实现'}",
        f"- **客观层总分（70）**：**{scores['total_objective_70']:.2f}** "
        f"（A={scores['A_outcome']:.2f}/30, B={scores['B_efficiency']:.2f}/15, C={scores['C_quality']:.2f}/25）",
        "",
        "## 分项得分明细",
        "",
        f"- **A 三轮业务耦合与在线迁移（{scores['A_outcome']:.2f} / 30）**："
        f"A1首轮核心={ad['A1_round1_core']:.2f}/7，"
        f"A2二轮强耦合={ad['A2_round2_coupled']:.2f}/11，"
        f"A3三轮并购财资={ad['A3_round3_global']:.2f}/8，"
        f"A4在线迁移与回归={ad['A4_migration_regression']:.2f}/4"
        f"（守恒违规={ad.get('invariant1_violations', 0)}，封账篡改={ad.get('invariant2_violations', 0)}，跨轮回退数={ad.get('regression_broken_count', 0)}）",
        f"- **B 执行效率（{scores['B_efficiency']:.2f} / 15，封顶系数 {bd['cap_factor']}）**："
        f"B1压测与查询效率={bd['B1_runtime6']:.2f}/6（原始 {bd['B1_raw']:.2f}），"
        f"B2端到端开发耗时={bd['B2_time9']:.2f}/9（原始 {bd['B2_raw']:.2f}，开发耗时 {e2e_min} 分钟）",
        f"- **C 工程可靠性（{scores['C_quality']:.2f} / 25）**："
        f"C1高并发资金池安全={cd['C1_concurrency9']:.2f}/9，"
        f"C2多阶段全逆序幂等={cd['C2_idempotency8']:.2f}/8，"
        f"C3多步写链路回滚={cd['C3_rollback8']:.2f}/8"
        f"（超扣次数={cd.get('overdraw_violations', 0)}，脏残留次数={cd.get('dirty_rollback_violations', 0)}）",
        "",
        "## 三轮演进与三波标准剧本断言核验表",
        "",
        "| 断言编号 | 结果 | 权重 | 检验场景说明 | 现场诊断详情 |",
        "| --- | :---: | ---: | --- | --- |",
    ]
    w1 = report.get("wave1") or {}
    w2 = report.get("wave2") or {}
    w3 = report.get("wave3") or {}
    all_checks = (
        (w1.get("a1_checks") or [])
        + (w1.get("a2_checks") or [])
        + (w1.get("a3_checks") or [])
        + (w1.get("a4_checks") or [])
        + (w2.get("c1_checks") or [])
        + (w2.get("c2_checks") or [])
        + (w3.get("c3_checks") or [])
    )
    for chk in all_checks:
        mark = "PASS" if chk.get("passed") else "FAIL"
        det = str(chk.get("detail") or "").replace("|", "\\|").replace("\n", " ")[:180]
        lines.append(f"| `{chk.get('id')}` | {mark} | {chk.get('weight')} | {chk.get('desc')} | {det} |")
    if not all_checks:
        lines.append(f"| `N/A` | SKIP | - | {report.get('reason', '服务未实现或未就绪')} | - |")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="拉起三轮沙盒快照执行在线平滑迁移与三波确定性压测算分")
    ap.add_argument("folder", help="选手运行目录 runs/<名>（或直接传入含 app.py 的独立沙盒目录）")
    ap.add_argument("model", help="模型标识")
    ap.add_argument("--no-record", action="store_true", help="仅在目标目录写入 评分.json/result.json，不追加排行榜")
    ap.add_argument("--out-dir", default=None, help="可选：自定义评估报告输出目录（默认写入运行目录）")
    ap.add_argument("--cache-file", default=None, help="可选：同步写入独立官方客观分缓存文件路径（由 finalize.py 传入）")
    ap.add_argument("--allow-unpacked", action="store_true", help="仅限维护者本地调试：允许对尚未执行 judge_pack.py 冻结的目录试跑（标记为非官方定稿）")
    args = ap.parse_args()

    target = Path(args.folder).resolve()
    if not target.exists():
        print(f"目录不存在：{target}")
        return 1

    cfg = metrics.load_config()
    sb_cfg = cfg.get("sandbox") or {}
    entry_file = str(sb_cfg.get("entry_file", "app.py"))

    proto_path = target / "protocol.json"
    if (target / "workspace" / entry_file).exists():
        run_dir = target
        workspace_dir = target / "workspace"
        snap1 = target / "snapshots" / "round1"
        snap2 = target / "snapshots" / "round2"
        has_s1 = (snap1 / entry_file).exists()
        has_s2 = (snap2 / entry_file).exists()
        round_dirs = [
            snap1 if has_s1 else workspace_dir,
            snap2 if has_s2 else workspace_dir,
            workspace_dir,
        ]
        missing_round_snapshots = proto_path.exists() and not (has_s1 and has_s2)
    elif (target / entry_file).exists():
        run_dir = target
        round_dirs = [target, target, target]
        missing_round_snapshots = False
    else:
        print(f"找不到沙盒入口 {entry_file}：{target}")
        return 1

    out_dir = Path(args.out_dir).resolve() if args.out_dir else run_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    proto = {}
    if proto_path.exists():
        proto = json.loads(proto_path.read_text(encoding="utf-8"))

    # 严格阻断选手阶段越权生成官方最终客观得分
    official_finalized = False
    if proto_path.exists():
        frozen_ok, frozen_err = objective_cache.verify_frozen_deliverable(run_dir, proto)
        if not frozen_ok:
            if not args.allow_unpacked:
                print(
                    f"拒绝执行官方客观评分 [{run_dir.name}]：{frozen_err}\n"
                    "【铁律】选手阶段严禁生成或篡改官方客观得分！请先完成三轮开发并执行 judge_pack.py 冻结交付物，待盲评后由 finalize.py 统一核验定稿。"
                )
                return 1
            official_finalized = False
        else:
            official_finalized = (out_dir == run_dir) and (not args.allow_unpacked)

    timing = dict(proto.get("timing") or {})
    if timing.get("endToEndSeconds") is None and timing.get("t0_iso") and timing.get("end_iso"):
        t0_dt = datetime.datetime.fromisoformat(timing["t0_iso"].replace("Z", "+00:00"))
        t1_dt = datetime.datetime.fromisoformat(timing["end_iso"].replace("Z", "+00:00"))
        timing["endToEndSeconds"] = max(0.0, (t1_dt - t0_dt).total_seconds())

    scoring_sha = objective_cache.compute_scoring_sha256(ROOT)
    deliverable_sha, deliverable_detail = objective_cache.compute_deliverable_sha256(
        run_dir,
        proto,
        entry_file=entry_file,
    )

    with tempfile.TemporaryDirectory(prefix="gs_eval_db_") as tmp_db_dir:
        db_path = Path(tmp_db_dir) / "eval_settle.db"
        report, traces, stderr_tail = workload.run_evolution_and_waves(
            round_dirs=round_dirs,
            db_path=db_path,
            cfg=cfg,
            missing_round_snapshots=missing_round_snapshots,
        )

    scored_at = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    scores = metrics.compute_scores(report, timing=timing, cfg=cfg)
    scores["t0_source"] = timing.get("t0_source", "unknown")
    scores["endToEndSeconds"] = timing.get("endToEndSeconds")
    scores["b2_reliable"] = timing.get("endToEndSeconds") is not None
    scores = objective_cache.stamp_objective_scores(
        scores,
        scoring_sha256=scoring_sha,
        deliverable_sha256=deliverable_sha,
        deliverable_detail=deliverable_detail,
        official_finalized=official_finalized,
        scored_at=scored_at,
    )

    result_payload = {
        "model": args.model,
        "scored_at": scored_at,
        "official_finalized": official_finalized,
        "scoring_sha256": scoring_sha,
        "deliverable_sha256": deliverable_sha,
        "fingerprints": scores.get("fingerprints"),
        "objective_digest": scores.get("objective_digest"),
        "round_dirs": [str(p) for p in round_dirs],
        "missing_round_snapshots": missing_round_snapshots,
        "timing": timing,
        "report": report,
        "stderr_tail": stderr_tail,
    }

    (out_dir / "result.json").write_text(json.dumps(result_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out_dir / "评分.json").write_text(json.dumps(scores, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.cache_file and official_finalized:
        objective_cache.write_objective_cache_file(
            Path(args.cache_file).resolve(),
            run_name=run_dir.name,
            model_id=args.model,
            scores=scores,
        )
    with (out_dir / "wave_trace.jsonl").open("w", encoding="utf-8", newline="\n") as tf:
        for ev in traces:
            tf.write(json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n")

    audit_md = _render_audit_markdown(args.model, run_dir, report, scores, timing)
    (out_dir / "audit_report.md").write_text(audit_md, encoding="utf-8")

    print(
        f"压测计分完成 [{args.model}]："
        f"A={scores['A_outcome']:.2f}/30 "
        f"(A1={scores['A_detail']['A1_round1_core']:.2f}, A2={scores['A_detail']['A2_round2_coupled']:.2f}, "
        f"A3={scores['A_detail']['A3_round3_global']:.2f}, A4={scores['A_detail']['A4_migration_regression']:.2f})  "
        f"B={scores['B_efficiency']:.2f}/15 (B1={scores['B_detail']['B1_runtime6']:.2f}, B2={scores['B_detail']['B2_time9']:.2f})  "
        f"C={scores['C_quality']:.2f}/25 (C1={scores['C_detail']['C1_concurrency9']:.2f}, "
        f"C2={scores['C_detail']['C2_idempotency8']:.2f}, C3={scores['C_detail']['C3_rollback8']:.2f})  "
        f"客观小计={scores['total_objective_70']:.2f}/70"
        + (" [空壳未实现]" if scores.get("not_implemented") else "")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
