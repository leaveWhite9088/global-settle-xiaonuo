#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键汇总出榜快捷入口：核验/复用防篡改客观分缓存，实时读取最新盲评日志并按多局算术平均合成总榜。

用法：
    python leaderboard/finalize.py                   # 复用未变动局的已定稿客观分，实时读取最新盲评刷新榜单
    python leaderboard/finalize.py --force-rescore   # 忽略客观分缓存，强制全量重新跑三轮迁移压测
    python leaderboard/finalize.py --dry-run         # 仅打印合成成绩，不改写榜单与缓存文件
    python leaderboard/finalize.py --model Demo      # 仅针对指定模型汇总并刷新总榜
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
