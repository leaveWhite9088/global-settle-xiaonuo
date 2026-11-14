#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""选手三轮自助推进与历史版本快照归档工具（next_round.py）。

用法：
    python tools/next_round.py --model <模型标识> [--force-advance]

职责：
1. 校验当前沙盒是否通过本轮公开冒烟检查（smoke_public.py），拦截低级路由拼写错误；
   若部分能力暂未完成但确需推进下一轮，可显式传入 --force-advance 强制解锁（计入快照元数据）；
2. 将当前轮次的沙盒源码归档至 runs/<模型标识>/snapshots/round<N>/ 并记录 SHA-256 承诺，
   供最终出榜压测时执行“真实挂载上一轮老库在线升级（Live Schema Migration）”与零回退验证；
3. 将下一轮增量需求书（TASK_ROUND<N+1>.md）、增量契约（CONTRACT_ROUND<N+1>.md）及累计版 smoke_public.py 投放至沙盒。
"""
from __future__ import annotations

from pathlib import Path
import argparse
import datetime
import json
import shutil
import subprocess
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "src" / "scoring"))

from model_identity import sanitize_run_name  # noqa: E402
import review_log  # noqa: E402
from start_run import compute_workspace_sha256  # noqa: E402

SKIP_DIRS = {"__pycache__", ".pytest_cache", ".git", ".mypy_cache", ".venv", "venv"}
SKIP_SUFFIXES = {
    ".db", ".db-wal", ".db-shm", ".db-journal",
    ".sqlite", ".sqlite3", ".pyc", ".pyo", ".pyd", ".so", ".dll", ".exe", ".log", ".tmp",
}


def copy_clean_snapshot(src_ws: Path, dst_snap: Path) -> tuple[int, int]:
    """复制干净的轮次源码快照，返回 (文件数, 代码总行数)。"""
    if dst_snap.exists():
        shutil.rmtree(dst_snap)
    dst_snap.mkdir(parents=True, exist_ok=True)
    file_count = 0
    code_lines = 0
    for p in sorted(src_ws.rglob("*"), key=lambda x: x.relative_to(src_ws).as_posix()):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(src_ws).parts
        if any(part in SKIP_DIRS for part in rel_parts):
            continue
        if p.suffix.lower() in SKIP_SUFFIXES:
            continue
        out_p = dst_snap / p.relative_to(src_ws)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, out_p)
        file_count += 1
        if p.suffix.lower() == ".py":
            try:
                code_lines += len(p.read_text(encoding="utf-8", errors="ignore").splitlines())
            except Exception:
                pass
    return file_count, code_lines


def main() -> int:
    ap = argparse.ArgumentParser(description="归档当前轮次代码快照并自助解锁下一轮增量需求与契约")
    ap.add_argument("--model", required=True, help="开局时使用的模型标识")
    ap.add_argument("--runs-dir", default=str(ROOT / "runs"))
    ap.add_argument("--runs-log", default=None)
    ap.add_argument("--force-advance", action="store_true", help="跳过本轮 smoke_public.py 门禁强制进入下一轮")
    args = ap.parse_args()

    try:
        run_name = sanitize_run_name(args.model)
    except ValueError as e:
        print(f"参数错误：{e}")
        return 1

    run_dir = Path(args.runs_dir).resolve() / run_name
    proto_path = run_dir / "protocol.json"
    ws_dir = run_dir / "workspace"

    if not proto_path.exists() or not ws_dir.is_dir():
        print(f"找不到有效运行目录：{run_dir}（请先执行 python tools/start_run.py --model {run_name}）")
        return 1

    proto = json.loads(proto_path.read_text(encoding="utf-8"))
    if proto.get("status") == "packed" or (proto.get("timing") or {}).get("end_iso"):
        print(f"拒绝推进：{run_name} 已执行 judge_pack.py 冻结计时，不可再变更轮次或修改代码！")
        return 1

    cur_round = int(proto.get("current_round", 1))
    total_rounds = int(proto.get("total_rounds", 3))
    if cur_round >= total_rounds:
        print(f"当前已处于最后一轮（第 {cur_round}/{total_rounds} 轮），无需再次推进。")
        print(f"完成全部 38 个接口并填写 DECISIONS.md 后，请执行：python src/scoring/judge_pack.py --model {run_name}")
        return 1

    smoke_script = ws_dir / "smoke_public.py"
    smoke_passed = False
    smoke_output = ""
    if smoke_script.exists():
        res = subprocess.run(
            [sys.executable, str(smoke_script)],
            cwd=str(ws_dir),
            capture_output=True,
            text=True,
            timeout=45,
        )
        smoke_passed = (res.returncode == 0)
        smoke_output = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
        if not smoke_passed and not args.force_advance:
            print(f"[门禁拦截] 第 {cur_round} 轮公开连通性冒烟（smoke_public.py）未通过：")
            print(smoke_output[-1200:] if smoke_output else "(无输出)")
            print("----------------------------------------------------------------")
            print(f"请先在沙盒内修复上述接口错误并跑通 python {smoke_script} 后再推进；")
            print("如确需带病强行进入下一轮（未完成项将在压测中失分），请显式附加 --force-advance。")
            return 1

    now_iso = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    snap_dir = run_dir / "snapshots" / f"round{cur_round}"
    file_cnt, py_lines = copy_clean_snapshot(ws_dir, snap_dir)
    snap_sha = compute_workspace_sha256(snap_dir)

    next_round = cur_round + 1
    stage_src = ROOT / "src" / "stages" / f"round{next_round}"
    if not stage_src.is_dir():
        print(f"基准阶段目录缺失：{stage_src}")
        return 1

    unlocked_files = []
    for item in sorted(stage_src.iterdir()):
        if item.is_file():
            shutil.copy2(item, ws_dir / item.name)
            unlocked_files.append(item.name)

    proto.setdefault("round_snapshots", {})[f"round{cur_round}"] = {
        "round": cur_round,
        "archived_at": now_iso,
        "sha256": snap_sha,
        "file_count": file_cnt,
        "python_lines": py_lines,
        "smoke_passed": smoke_passed,
        "forced_advance": bool(args.force_advance and not smoke_passed),
    }
    proto["current_round"] = next_round
    proto.setdefault("timing", {}).setdefault("round_transitions", []).append({
        "from_round": cur_round,
        "to_round": next_round,
        "at_iso": now_iso,
        "smoke_passed": smoke_passed,
        "forced": bool(args.force_advance and not smoke_passed),
    })
    proto_path.write_text(json.dumps(proto, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    try:
        review_log.append_run_event(
            "next_round",
            {
                "run_name": run_name,
                "model_id": proto.get("model_id"),
                "from_round": cur_round,
                "to_round": next_round,
                "snapshot_sha256": snap_sha,
                "smoke_passed": smoke_passed,
                "forced": bool(args.force_advance and not smoke_passed),
            },
            log_path=args.runs_log,
        )
    except Exception:
        pass

    print("================================================================")
    print(f"第 {cur_round} 轮代码快照已归档！成功解锁第 {next_round} 轮（共 {total_rounds} 轮）。")
    print(f"  归档快照 : {snap_dir} (sha256={snap_sha[:12]}..., py_lines={py_lines})")
    print(f"  新增投放 : {', '.join(unlocked_files)}")
    print("----------------------------------------------------------------")
    print(f"【第 {next_round} 轮开发提醒】")
    print(f"  1. 阅读沙盒内新投放的 TASK_ROUND{next_round}.md 与 CONTRACT_ROUND{next_round}.md")
    print("  2. 严禁破坏前序轮次已有接口，且启动时须对既有 SQLite 数据库做非破坏性平滑迁移！")
    print(f"  3. 跑通更新后的累计版 smoke_public.py 后：")
    if next_round < total_rounds:
        print(f"     执行 python tools/next_round.py --model {run_name} 解锁第 {next_round + 1} 轮")
    else:
        print("     填写 DECISIONS.md 与 token_usage.json，执行：")
        print(f"     python src/scoring/judge_pack.py --model {run_name} 冻结计时并生成匿名盲评包！")
    print("================================================================")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
