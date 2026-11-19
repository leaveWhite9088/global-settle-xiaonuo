#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""单元测试：B2 端到端时间重叠审计（timing_audit）与三轮快照/角色隔离防篡改审计（isolation_audit）。"""
from __future__ import annotations

from pathlib import Path
import json
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "src" / "scoring"))

import isolation_audit  # noqa: E402
import start_run  # noqa: E402
import timing_audit  # noqa: E402


def _write_proto(runs_root: Path, name: str, model_id: str, t0: str, t1: str, env_commit: str, code_sha: str | None = None):
    rdir = runs_root / name
    ws = rdir / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "app.py").write_text("# clean\n", encoding="utf-8")
    snap1 = rdir / "snapshots" / "round1"
    snap1.mkdir(parents=True, exist_ok=True)
    (snap1 / "app.py").write_text("# round1 snapshot\n", encoding="utf-8")
    snap1_sha = start_run.compute_workspace_sha256(snap1)
    actual_sha = code_sha or start_run.compute_workspace_sha256(ws)
    proto = {
        "schema_version": 2,
        "run_name": name,
        "model_id": model_id,
        "current_round": 3,
        "total_rounds": 3,
        "round_snapshots": {
            "round1": {
                "round": 1,
                "sha256": snap1_sha,
            }
        },
        "env_commit": env_commit,
        "code_sha256": actual_sha,
        "timing": {
            "t0_iso": t0,
            "end_iso": t1,
        },
    }
    (rdir / "protocol.json").write_text(json.dumps(proto), encoding="utf-8")
    return rdir


class TestTimingAndIsolationAudit(unittest.TestCase):
    def test_timing_overlap_detection(self):
        env_c = start_run.compute_env_commit(ROOT)
        with tempfile.TemporaryDirectory() as td:
            runs_dir = Path(td) / "runs"
            _write_proto(runs_dir, "alpha-s1", "alpha", "2026-11-14T10:00:00+08:00", "2026-11-14T10:15:00+08:00", env_c)
            _write_proto(runs_dir, "alpha-s2", "alpha", "2026-11-14T10:16:00+08:00", "2026-11-14T10:30:00+08:00", env_c)
            _write_proto(runs_dir, "beta-s1", "beta", "2026-11-14T10:05:00+08:00", "2026-11-14T10:20:00+08:00", env_c)
            rep_ok = timing_audit.build_report(timing_audit.collect(runs_dir))
            self.assertTrue(rep_ok["ok"])
            self.assertEqual(rep_ok["overlapRuns"], 0)

            _write_proto(runs_dir, "alpha-s3", "alpha", "2026-11-14T10:10:00+08:00", "2026-11-14T10:25:00+08:00", env_c)
            rep_bad = timing_audit.build_report(timing_audit.collect(runs_dir))
            self.assertFalse(rep_bad["ok"])
            self.assertGreaterEqual(rep_bad["overlapRuns"], 2)

    def test_isolation_audit_catches_snapshot_tamper_draft_and_blind_leak(self):
        env_c = start_run.compute_env_commit(ROOT)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            runs_dir = base / "runs"
            blind_dir = base / "blind"
            maps_dir = base / "blind-maps"
            draft_dir = base / "draft"

            rdir = _write_proto(
                runs_dir, "SecretModel-s1", "secretmodel",
                "2026-11-14T10:00:00+08:00", "2026-11-14T10:10:00+08:00", env_c
            )
            pack_dir = blind_dir / "112233aabbcc"
            pack_dir.mkdir(parents=True)
            (pack_dir / "README.md").write_text("# Clean Anonymous Pack\n", encoding="utf-8")
            maps_dir.mkdir(parents=True)
            (maps_dir / "secretmodel.112233aabbcc.blind-map.json").write_text(
                json.dumps({
                    "model": "SecretModel-s1",
                    "model_id": "secretmodel",
                    "pack_id": "112233aabbcc",
                    "cases": {"case-01": {"run": "SecretModel-s1"}},
                }),
                encoding="utf-8",
            )

            clean_rep = isolation_audit.audit_isolation(runs_dir, blind_dir, maps_dir, draft_dir)
            self.assertTrue(clean_rep["ok"], msg=str(clean_rep))

            # 制造四类违规：1) draft 残留 2) 冻结点后偷改终局代码 3) 偷改历史轮次快照 4) 盲评包泄露模型名与客观分
            draft_dir.mkdir(parents=True)
            (draft_dir / "scratch.txt").write_text("leftover", encoding="utf-8")
            (rdir / "workspace" / "app.py").write_text("# tampered after t1!\n", encoding="utf-8")
            (rdir / "snapshots" / "round1" / "app.py").write_text("# tampered round1!\n", encoding="utf-8")
            (pack_dir / "leak.md").write_text("Model is SecretModel-s1 and total_objective_70 = 68", encoding="utf-8")

            dirty_rep = isolation_audit.audit_isolation(runs_dir, blind_dir, maps_dir, draft_dir)
            self.assertFalse(dirty_rep["ok"])
            joined = "\n".join(dirty_rep["issues"])
            self.assertIn("draft/", joined)
            self.assertIn("code_sha256", joined)
            self.assertIn("round1", joined)
            self.assertIn("泄露模型", joined)
            self.assertIn("total_objective_70", joined)

    def test_isolation_audit_catches_premature_or_tampered_objective_scores(self):
        env_c = start_run.compute_env_commit(ROOT)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            runs_dir = base / "runs"
            blind_dir = base / "blind"
            maps_dir = base / "blind-maps"
            draft_dir = base / "draft"

            # 1) 未冻结（in_progress）运行目录内提前存在 评分.json 必须被拦截
            in_prog = runs_dir / "Rogue-s1"
            ws = in_prog / "workspace"
            ws.mkdir(parents=True)
            (ws / "app.py").write_text("# wip\n", encoding="utf-8")
            (in_prog / "protocol.json").write_text(
                json.dumps({
                    "schema_version": 2,
                    "run_name": "Rogue-s1",
                    "model_id": "rogue",
                    "status": "in_progress",
                    "env_commit": env_c,
                    "timing": {"t0_iso": "2026-11-19T08:00:00+08:00", "end_iso": None},
                }),
                encoding="utf-8",
            )
            (in_prog / "评分.json").write_text('{"A_outcome": 30.0}', encoding="utf-8")

            rep1 = isolation_audit.audit_isolation(runs_dir, blind_dir, maps_dir, draft_dir)
            self.assertFalse(rep1["ok"])
            self.assertIn("尚未执行 judge_pack", "\n".join(rep1["issues"]))


if __name__ == "__main__":
    unittest.main()
