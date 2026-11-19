#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""选手一键开局工具：记录起点时钟 t0、固化评测环境哈希承诺，并初始化第 1 轮独立沙盒。

用法：
    python tools/start_run.py --model <模型标识> [--t0 <ISO时间>] [--force]

本基准（xiaonuo-v2.0）采用三轮自助增量演进（12 + 16 + 10 = 38 个业务接口）：
  1. start_run.py 释放第 1 轮沙盒（TASK.md + CONTRACT.md + app.py/db.py）
  2. 完成第 1 轮后执行 tools/next_round.py --model <模型标识> 归档第 1 轮快照并解锁第 2 轮
  3. 完成第 2 轮后再次执行 tools/next_round.py --model <模型标识> 归档第 2 轮快照并解锁第 3 轮
  4. 完成第 3 轮并填写 DECISIONS.md 后执行 src/scoring/judge_pack.py --model <模型标识> 冻结计时交卷
"""
from __future__ import annotations

from pathlib import Path
import argparse
import datetime
import hashlib
import json
import shutil
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src" / "scoring"))

from model_identity import canonical_model_id, sanitize_run_name  # noqa: E402
from objective_cache import compute_task_commit  # noqa: E402
import review_log  # noqa: E402

PROTECTED_FILES = (
    "configs/benchmark.json",
    "tools/next_round.py",
    "src/sandbox_template/TASK.md",
    "src/sandbox_template/CONTRACT.md",
    "src/stages/round2/TASK_ROUND2.md",
    "src/stages/round2/CONTRACT_ROUND2.md",
    "src/stages/round3/TASK_ROUND3.md",
    "src/stages/round3/CONTRACT_ROUND3.md",
    "src/scoring/metrics.py",
    "src/scoring/workload.py",
    "src/scoring/score_run.py",
    "src/scoring/objective_cache.py",
    "src/scoring/judge_pack.py",
    "src/scoring/judge_submit.py",
    "src/scoring/finalize.py",
)


def compute_env_commit(root: Path = ROOT) -> str:
    """对核心评分、阶段契约与压测文件计算联合 SHA-256 承诺，防止比赛期间脚本或配置被篡改。"""
    h = hashlib.sha256()
    for rel in PROTECTED_FILES:
        p = root / rel
        h.update(rel.encode("utf-8") + b"\0")
        if p.exists():
            norm = p.read_bytes().replace(b"\r\n", b"\n")
            h.update(hashlib.sha256(norm).digest())
        else:
            h.update(b"MISSING")
    return h.hexdigest()


def compute_workspace_sha256(workspace_dir: Path) -> str:
    """对沙盒源码与说明文档计算确定性哈希（忽略 .db / __pycache__ / .pyc / 临时日志）。"""
    skip_dirs = {"__pycache__", ".pytest_cache", ".git", ".mypy_cache"}
    skip_suffixes = {
        ".db", ".db-wal", ".db-shm", ".db-journal",
        ".sqlite", ".sqlite3", ".pyc", ".pyo", ".log", ".tmp",
    }
    h = hashlib.sha256()
    files = []
    for p in workspace_dir.rglob("*"):
        if not p.is_file():
            continue
        if any(part in skip_dirs for part in p.relative_to(workspace_dir).parts):
            continue
        if p.suffix.lower() in skip_suffixes:
            continue
        files.append(p)
    for p in sorted(files, key=lambda x: x.relative_to(workspace_dir).as_posix()):
        rel = p.relative_to(workspace_dir).as_posix()
        norm = p.read_bytes().replace(b"\r\n", b"\n")
        h.update(rel.encode("utf-8") + b"\0" + hashlib.sha256(norm).digest() + b"\n")
    return h.hexdigest()


def _clear_dir_contents(target_dir: Path) -> None:
    if not target_dir.exists():
        return
    shutil.rmtree(target_dir, ignore_errors=True)
    if target_dir.exists():
        for p in sorted(target_dir.rglob("*"), reverse=True):
            try:
                if p.is_file() or p.is_symlink():
                    p.unlink()
                elif p.is_dir():
                    p.rmdir()
            except OSError:
                pass


def main() -> int:
    ap = argparse.ArgumentParser(description="初始化选手独立沙盒并启动三轮演进端到端计时")
    ap.add_argument("--model", required=True, help="运行标识或模型名称，如 deepseek-v4.1-flash")
    ap.add_argument("--t0", default=None, help="可选外部传入起始 ISO 时间戳；缺省自动取当前系统时间")
    ap.add_argument("--runs-dir", default=str(ROOT / "runs"), help="运行根目录（默认 runs/）")
    ap.add_argument("--runs-log", default=None, help="可选：自定义运行生命周期日志路径")
    ap.add_argument("--force", action="store_true", help="若同名运行目录已存在则强制清空重建")
    args = ap.parse_args()

    try:
        run_name = sanitize_run_name(args.model)
    except ValueError as e:
        print(f"开局失败：{e}")
        return 1

    model_id = canonical_model_id(run_name)
    runs_root = Path(args.runs_dir).resolve()
    run_dir = runs_root / run_name
    workspace_dir = run_dir / "workspace"
    template_dir = ROOT / "src" / "sandbox_template"

    if not template_dir.exists():
        print(f"找不到沙盒模板目录：{template_dir}")
        return 1

    if run_dir.exists():
        has_any_file = any(p.is_file() for p in run_dir.rglob("*"))
        if has_any_file and not args.force:
            print(f"运行目录已存在：{run_dir}")
            print("如需重开覆盖，请显式传入 --force；否则请直接继续在该目录的 workspace/ 中开发。")
            return 1
        _clear_dir_contents(run_dir)

    run_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(template_dir, workspace_dir, dirs_exist_ok=True)

    now_iso = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    if args.t0:
        try:
            datetime.datetime.fromisoformat(args.t0.replace("Z", "+00:00"))
        except ValueError as e:
            print(f"--t0 不是合法 ISO-8601 时间：{e}")
            return 1
        t0_iso = args.t0
        t0_source = "external"
    else:
        t0_iso = now_iso
        t0_source = "process"

    cfg = json.loads((ROOT / "configs" / "benchmark.json").read_text(encoding="utf-8"))
    total_rounds = int((cfg.get("rounds") or {}).get("total_rounds", 3))
    env_commit = compute_env_commit(ROOT)
    task_commit = compute_task_commit(ROOT)
    template_sha = compute_workspace_sha256(workspace_dir)

    protocol = {
        "schema_version": 2,
        "benchmark": cfg.get("name", "global-settle-xiaonuo"),
        "version": cfg.get("version", "xiaonuo-v2.0"),
        "run_name": run_name,
        "model_id": model_id,
        "status": "in_progress",
        "current_round": 1,
        "total_rounds": total_rounds,
        "env_commit": env_commit,
        "task_commit": task_commit,
        "template_sha256": template_sha,
        "code_sha256": None,
        "round_snapshots": {},
        "timing": {
            "t0_iso": t0_iso,
            "process_iso": now_iso,
            "t0_source": t0_source,
            "round_transitions": [],
            "end_iso": None,
            "endToEndSeconds": None,
        },
    }
    (run_dir / "protocol.json").write_text(json.dumps(protocol, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    token_template = {
        "input_tokens": None,
        "output_tokens": None,
        "total_tokens": None,
        "source": "self_report",
        "note": "收尾打包前请填入三轮累计 token 消耗；若宿主无法获取请保留 null 并说明原因",
    }
    (run_dir / "token_usage.json").write_text(
        json.dumps(token_template, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    try:
        review_log.append_run_event(
            "start",
            {
                "run_name": run_name,
                "model_id": model_id,
                "t0_iso": t0_iso,
                "t0_source": t0_source,
                "current_round": 1,
                "workspace": str(workspace_dir),
            },
            log_path=args.runs_log,
        )
    except Exception:
        pass

    print("================================================================")
    print("开局成功！三轮增量演进开发计时已启动（当前：第 1 轮 / 共 3 轮）。")
    print(f"  运行标识   : {run_name}（规范模型 ID: {model_id}）")
    print(f"  起点时间 t0: {t0_iso} (source={t0_source})")
    print(f"  专属沙盒   : {workspace_dir}")
    print("----------------------------------------------------------------")
    print("【选手三轮自助演进行动清单】")
    print(f"  1. 进入你的专属沙盒：{workspace_dir}")
    print("  2. 阅读沙盒内的 TASK.md 与 CONTRACT.md，完成第 1 轮（#01–#12）开发并跑通 smoke_public.py")
    print(f"  3. 解锁第 2 轮（+16 接口）：python tools/next_round.py --model {run_name}")
    print(f"  4. 完成第 2 轮后解锁第 3 轮（+10 接口）：python tools/next_round.py --model {run_name}")
    print("  5. 三轮共 38 个接口完成后，如实填写 DECISIONS.md 与 token_usage.json")
    print(f"  6. 收工冻结计时并生成匿名盲评包：python src/scoring/judge_pack.py --model {run_name}")
    print("【隔离红线】严禁读取 docs/、configs/、src/、leaderboard/ 或其他模型 runs/ 目录！")
    print("================================================================")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
