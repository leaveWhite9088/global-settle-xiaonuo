#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键汇总出榜快捷入口：自动发现 leaderboard/blind-maps/ 下所有模型，现场执行三波压测定稿并合成总榜。

用法：
    python leaderboard/finalize.py                 # 全部已打包且已盲评模型一次性压测出榜
    python leaderboard/finalize.py --dry-run       # 仅压测打印成绩，不改写榜单文件
    python leaderboard/finalize.py --model Demo    # 仅针对指定模型压测出榜
"""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

cmd = [
    sys.executable,
    str(ROOT / "src" / "scoring" / "finalize.py"),
    "--review-log",
    str(ROOT / "leaderboard" / "reviews.jsonl"),
    "--d-aggregate",
    "mean",
    "--min-judges",
    "1",
    *sys.argv[1:],
]
raise SystemExit(subprocess.run(cmd, cwd=str(ROOT)).returncode)
