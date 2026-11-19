#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""角色隔离与防篡改审计工具（isolation_audit.py · xiaonuo-v2.0）。

核查五项核心隔离纪律：
1. 仓库核心压测、阶段契约与计分脚本哈希是否与开局 protocol.json 记录的 env_commit 一致；
2. 各轮归档快照（snapshots/round1..3）哈希是否与 protocol.json 记录的 sha256 一致；
3. 选手打包冻结 t1 后的终局沙盒源码哈希是否与 code_sha256 一致（防打完卡后偷偷补改代码）；
4. 临时草稿目录 draft/ 是否已按规定清空；
5. 匿名盲评包 leaderboard/blind/<pack_id>/ 是否彻底脱敏（零模型真名泄露、零客观分数/墙钟耗时泄露、零数据库残留）。
"""
from __future__ import annotations

from pathlib import Path
import argparse
import json
import re
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "src" / "scoring"))

import objective_cache  # noqa: E402
from start_run import compute_env_commit, compute_workspace_sha256  # noqa: E402

FORBIDDEN_BLIND_FILES = {
    "评分.json",
    "result.json",
    "protocol.json",
    "wave_trace.jsonl",
    "audit_report.md",
    "token_usage.json",
}
FORBIDDEN_BLIND_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm"}
FORBIDDEN_SCORE_KEYWORDS = (
    "A_outcome",
    "B_efficiency",
    "C_quality",
    "total_objective_70",
    "A1_round1_core",
    "A4_migration_regression",
    "endToEndSeconds",
    "objective_digest",
)


def audit_isolation(
    runs_dir: Path | None = None,
    blind_dir: Path | None = None,
    blind_maps_dir: Path | None = None,
    draft_dir: Path | None = None,
    objective_cache_dir: Path | None = None,
) -> dict:
    runs_dir = (runs_dir or (ROOT / "runs")).resolve()
    blind_dir = (blind_dir or (ROOT / "leaderboard" / "blind")).resolve()
    blind_maps_dir = (blind_maps_dir or (ROOT / "leaderboard" / "blind-maps")).resolve()
    draft_dir = (draft_dir or (ROOT / "draft")).resolve()
    objective_cache_dir = (objective_cache_dir or (blind_dir.parent / "objective-cache")).resolve()

    issues: list[str] = []
    current_env = compute_env_commit(ROOT)
    current_task_commit = objective_cache.compute_task_commit(ROOT)

    # 1. 检查 draft/ 是否清空
    if draft_dir.exists():
        leftovers = [str(p.relative_to(draft_dir)) for p in draft_dir.rglob("*") if p.is_file()]
        if leftovers:
            issues.append(f"draft/ 目录未清空，残留文件: {leftovers[:5]}")

    # 2. 检查每个 run 的环境承诺、各轮快照哈希、t1 代码冻结承诺与客观分防篡改隔离
    checked_runs = 0
    if runs_dir.exists():
        for rdir in sorted(runs_dir.iterdir()):
            proto_path = rdir / "protocol.json"
            if not rdir.is_dir() or not proto_path.exists():
                continue
            checked_runs += 1
            proto = json.loads(proto_path.read_text(encoding="utf-8"))
            is_packed = (proto.get("status") == "packed") or bool((proto.get("timing") or {}).get("end_iso"))

            recorded_env = proto.get("env_commit")
            recorded_task = proto.get("task_commit")
            if not is_packed:
                if recorded_env and recorded_env != current_env:
                    issues.append(f"运行 {rdir.name}（进行中）的 env_commit 与当前仓库评分脚本哈希不一致（疑似中途修改评测脚本）")
            elif recorded_task and recorded_task != current_task_commit:
                issues.append(f"运行 {rdir.name} 的 task_commit 与当前仓库题目契约不一致（疑似改动阶段契约）")

            for rkey, smeta in (proto.get("round_snapshots") or {}).items():
                expected_snap_sha = (smeta or {}).get("sha256")
                snap_path = rdir / "snapshots" / rkey
                if expected_snap_sha:
                    if not snap_path.is_dir():
                        issues.append(f"运行 {rdir.name} 缺失已登记的轮次快照目录: snapshots/{rkey}")
                    else:
                        actual_snap_sha = compute_workspace_sha256(snap_path)
                        if actual_snap_sha != expected_snap_sha:
                            issues.append(f"运行 {rdir.name} 的轮次快照 snapshots/{rkey} 哈希不匹配（疑似事后篡改历史轮次代码）")

            frozen_sha = proto.get("code_sha256")
            ws = rdir / "workspace"
            if ws.exists():
                ws_forged = [
                    p.relative_to(ws).as_posix()
                    for p in ws.rglob("*")
                    if p.is_file() and p.name in ("评分.json", "result.json", "audit_report.md", "wave_trace.jsonl")
                ]
                if ws_forged:
                    issues.append(f"运行 {rdir.name}/workspace 内混入违禁评分文件: {ws_forged}")
            if frozen_sha and ws.exists():
                actual_sha = compute_workspace_sha256(ws)
                if actual_sha != frozen_sha:
                    issues.append(f"运行 {rdir.name} 在打包冻结 t1 后沙盒代码发生变动（code_sha256 不匹配）")

            run_score_path = rdir / "评分.json"
            run_result_path = rdir / "result.json"
            if not is_packed and (run_score_path.exists() or run_result_path.exists()):
                issues.append(f"运行 {rdir.name} 尚未执行 judge_pack 冻结交付物却已存在评分结果文件（严禁选手阶段预生成官方得分）")
            elif is_packed and run_score_path.exists():
                try:
                    run_sc = json.loads(run_score_path.read_text(encoding="utf-8"))
                except Exception as e:
                    issues.append(f"运行 {rdir.name}/评分.json JSON 损坏: {e}")
                    run_sc = None
                if isinstance(run_sc, dict) and (
                    run_sc.get("official_finalized")
                    or "objective_digest" in run_sc
                    or "scoring_sha256" in run_sc
                    or objective_cache.FORBIDDEN_BLIND_KEYS.intersection(run_sc.keys())
                ):
                    ok_sc, err_sc = objective_cache.verify_objective_record(run_sc, proto=proto)
                    if not ok_sc:
                        issues.append(f"运行 {rdir.name}/评分.json 校验失败: {err_sc}")

            cache_file = objective_cache_dir / f"{rdir.name}.json"
            if cache_file.exists():
                if not is_packed:
                    issues.append(f"运行 {rdir.name} 尚未冻结却已存在官方客观分缓存文件: {cache_file.name}")
                else:
                    try:
                        cobj = json.loads(cache_file.read_text(encoding="utf-8"))
                        cscores = (cobj or {}).get("scores")
                        ok_c, err_c = objective_cache.verify_objective_record(cscores, proto=proto)
                        if not ok_c:
                            issues.append(f"官方客观分缓存 {cache_file.name} 校验失败: {err_c}")
                        elif run_score_path.exists():
                            run_sc2 = json.loads(run_score_path.read_text(encoding="utf-8"))
                            if (
                                isinstance(run_sc2, dict)
                                and run_sc2.get("official_finalized")
                                and run_sc2.get("scoring_sha256") == cscores.get("scoring_sha256")
                                and run_sc2.get("deliverable_sha256") == cscores.get("deliverable_sha256")
                                and run_sc2.get("objective_digest") != cscores.get("objective_digest")
                            ):
                                issues.append(f"运行 {rdir.name}/评分.json 与官方客观分缓存摘要不一致（疑似篡改客观得分）")
                    except Exception as e:
                        issues.append(f"官方客观分缓存 {cache_file.name} 解析失败: {e}")

    # 3. 检查匿名盲评包是否泄露模型身份或客观得分
    checked_packs = 0
    map_by_pack: dict[str, dict] = {}
    if blind_maps_dir.exists():
        for mf in blind_maps_dir.glob("*.blind-map.json"):
            try:
                bm = json.loads(mf.read_text(encoding="utf-8"))
                if bm.get("pack_id"):
                    map_by_pack[bm["pack_id"]] = bm
            except Exception:
                continue

    if blind_dir.exists():
        for pdir in sorted(blind_dir.iterdir()):
            if not pdir.is_dir():
                continue
            has_files = any(f.is_file() for f in pdir.rglob("*"))
            if not has_files:
                continue
            checked_packs += 1
            pid = pdir.name
            bm = map_by_pack.get(pid) or {}
            secret_tokens = set()
            for tok in (bm.get("model"), bm.get("model_id")):
                if tok and len(str(tok).strip()) >= 3:
                    secret_tokens.add(str(tok).strip())
            for cmeta in (bm.get("cases") or {}).values():
                rname = (cmeta or {}).get("run")
                if rname and len(str(rname).strip()) >= 3:
                    secret_tokens.add(str(rname).strip())

            for f in pdir.rglob("*"):
                if not f.is_file():
                    continue
                if f.name in FORBIDDEN_BLIND_FILES or f.suffix.lower() in FORBIDDEN_BLIND_SUFFIXES:
                    issues.append(f"盲评包 {pid} 混入违禁文件（客观成绩或数据库）: {f.relative_to(pdir)}")
                    continue
                try:
                    content = f.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    continue
                for tok in secret_tokens:
                    if re.search(re.escape(tok), content, flags=re.IGNORECASE):
                        issues.append(f"盲评包 {pid}/{f.relative_to(pdir)} 泄露模型或运行身份标识: {tok!r}")
                for score_kw in FORBIDDEN_SCORE_KEYWORDS:
                    if score_kw in content:
                        issues.append(f"盲评包 {pid}/{f.relative_to(pdir)} 疑似混入客观分或计时字段: {score_kw}")

    return {
        "ok": len(issues) == 0,
        "checked_runs": checked_runs,
        "checked_packs": checked_packs,
        "issues": issues,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="执行基准隔离、轮次快照完整性、代码冻结与盲评包脱敏审计")
    ap.add_argument("--runs-dir", default=None)
    ap.add_argument("--blind-dir", default=None)
    ap.add_argument("--blind-maps-dir", default=None)
    ap.add_argument("--draft-dir", default=None)
    ap.add_argument("--objective-cache-dir", default=None)
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    rep = audit_isolation(
        runs_dir=Path(args.runs_dir) if args.runs_dir else None,
        blind_dir=Path(args.blind_dir) if args.blind_dir else None,
        blind_maps_dir=Path(args.blind_maps_dir) if args.blind_maps_dir else None,
        draft_dir=Path(args.draft_dir) if args.draft_dir else None,
        objective_cache_dir=Path(args.objective_cache_dir) if args.objective_cache_dir else None,
    )
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0 if rep["ok"] or not args.strict else 1

    print(f"隔离与脱敏审计：检查运行目录 {rep['checked_runs']} 个，盲评包 {rep['checked_packs']} 个")
    if rep["ok"]:
        print("OK：未发现脚本篡改、轮次快照损坏、代码冻结点后改动、草稿残留或盲评身份/客观分泄露。")
        return 0
    for iss in rep["issues"]:
        print("  !! " + iss)
    return 1 if args.strict else 0


if __name__ == "__main__":
    raise SystemExit(main())
