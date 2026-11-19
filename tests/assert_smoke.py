#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""xiaonuo-v2.0 三轮演进双基线端到端冒烟产物断言脚本（供 tests/smoke.ps1 调用）。"""
from __future__ import annotations

from pathlib import Path
import json
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python tests/assert_smoke.py <tmp_dir> [--after-rejudge]")
        return 1
    tmp = Path(sys.argv[1]).resolve()
    after_rejudge = "--after-rejudge" in sys.argv[2:]

    stub_sc = json.loads((tmp / "runs" / "EmptyStub" / "评分.json").read_text(encoding="utf-8"))
    assert stub_sc["not_implemented"] is True, f"EmptyStub not_implemented 应为 True: {stub_sc}"
    assert stub_sc["total_objective_70"] == 0.0, f"EmptyStub 客观分应为 0.0: {stub_sc}"
    assert stub_sc.get("official_finalized") is True, "EmptyStub 必须带有官方定稿标记"
    assert stub_sc.get("scoring_sha256") and stub_sc.get("deliverable_sha256") and stub_sc.get("objective_digest")

    ref_sc = json.loads((tmp / "runs" / "RefModel-s1" / "评分.json").read_text(encoding="utf-8"))
    ref_res = json.loads((tmp / "runs" / "RefModel-s1" / "result.json").read_text(encoding="utf-8"))
    assert ref_sc.get("official_finalized") is True, "RefModel-s1 必须带有官方定稿标记"
    assert ref_sc.get("scoring_sha256") == ref_res.get("scoring_sha256"), "评分与结果指纹必须一致"
    assert ref_sc.get("deliverable_sha256") == ref_res.get("deliverable_sha256"), "交付物指纹必须一致"
    assert "D" not in ref_sc and "D1" not in ref_sc, "客观分文件严禁混入盲评字段"
    assert (tmp / "objective-cache" / "RefModel-s1.json").exists(), "必须生成独立官方客观分缓存"
    assert ref_res["missing_round_snapshots"] is False, "RefModel-s1 必须包含完整的三轮真实快照"
    assert len(set(ref_res["round_dirs"])) == 3, f"RefModel-s1 应依次挂载 3 个不同快照目录: {ref_res['round_dirs']}"

    rep = ref_res["report"]
    all_checks = (
        rep["wave1"]["a1_checks"]
        + rep["wave1"]["a2_checks"]
        + rep["wave1"]["a3_checks"]
        + rep["wave1"]["a4_checks"]
        + rep["wave2"]["c1_checks"]
        + rep["wave2"]["c2_checks"]
        + rep["wave3"]["c3_checks"]
    )
    failed = [c for c in all_checks if not c["passed"]]
    if failed:
        print("参考实现存在未通过断言：", json.dumps(failed, ensure_ascii=False, indent=2))
        return 1

    assert ref_sc["A_outcome"] == 30.0, f"期望 A=30.0, 实际 {ref_sc}"
    assert ref_sc["A_detail"]["A1_round1_core"] == 7.0, f"期望 A1=7.0, 实际 {ref_sc}"
    assert ref_sc["A_detail"]["A2_round2_coupled"] == 11.0, f"期望 A2=11.0, 实际 {ref_sc}"
    assert ref_sc["A_detail"]["A3_round3_global"] == 8.0, f"期望 A3=8.0, 实际 {ref_sc}"
    assert ref_sc["A_detail"]["A4_migration_regression"] == 4.0, f"期望 A4=4.0, 实际 {ref_sc}"
    assert ref_sc["C_quality"] == 25.0, f"期望 C=25.0, 实际 {ref_sc}"
    assert ref_sc["B_detail"]["B2_time9"] == 9.0, f"10分钟开发耗时期望 B2=9.0, 实际 {ref_sc}"
    assert ref_sc["B_detail"]["B1_runtime6"] >= 4.5, f"参考实现 B1 偏低: {ref_sc}"
    assert ref_sc["A_detail"]["invariant1_violations"] == 0
    assert ref_sc["A_detail"]["invariant2_violations"] == 0
    assert ref_sc["A_detail"]["regression_broken_count"] == 0
    assert ref_sc["C_detail"]["overdraw_violations"] == 0
    assert ref_sc["C_detail"]["dirty_rollback_violations"] == 0

    verdict_ref = json.loads((tmp / "verdicts" / "refmodel.json").read_text(encoding="utf-8"))
    verdict_stub = json.loads((tmp / "verdicts" / "emptystub.json").read_text(encoding="utf-8"))
    assert verdict_ref["mean"]["D"] == 27.75, f"期望 D 均值 27.75, 实际 {verdict_ref}"
    expected_stub_total = 2.0 if after_rejudge else 1.5
    assert verdict_stub["mean"]["total"] == expected_stub_total, (
        f"期望 EmptyStub 总分 {expected_stub_total:.2f}, 实际 {verdict_stub}"
    )
    if after_rejudge:
        assert verdict_ref["summary"]["objective_cache_hits"] == 1, f"重评后 RefModel 应命中客观缓存: {verdict_ref}"
        assert verdict_ref["summary"]["objective_evaluated"] == 0, f"重评后 RefModel 不应重跑客观评测: {verdict_ref}"
        assert verdict_stub["summary"]["objective_cache_hits"] == 1, f"重评后 EmptyStub 应命中客观缓存: {verdict_stub}"
    else:
        assert verdict_ref["summary"]["objective_evaluated"] == 1, f"首次汇总 RefModel 应现场实测: {verdict_ref}"

    board_md = (tmp / "scores.md").read_text(encoding="utf-8")
    assert "| 1 | refmodel |" in board_md, "大榜排名第一应为 refmodel"
    assert "| 2 | emptystub |" in board_md, "大榜排名第二应为 emptystub"
    if after_rejudge:
        assert "| EmptyStub |" in board_md and "**2.00**" in board_md and "| 缓存复用 |" in board_md, (
            "重评后排行榜必须实时体现新分数与客观分缓存复用状态"
        )

    ref_total = verdict_ref["mean"]["total"]
    stub_total = verdict_stub["mean"]["total"]
    print(
        f"三轮在线迁移与双基线严格断言全部通过！RefModel 总分={ref_total:.2f}/100"
        f"（三轮演进 + 三波共 {len(all_checks)} 项断言 100% 全绿），EmptyStub 总分={stub_total:.2f}/100"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
