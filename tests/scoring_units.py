#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""单元测试：xiaonuo-v2.0 连续插值计分模型、跨轮回退倒扣、防作弊封顶、模型标识归一化与中心盲评日志。"""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src" / "scoring"))

import metrics  # noqa: E402
from model_identity import canonical_model_id, matches_batch_run, sanitize_run_name  # noqa: E402
import review_log  # noqa: E402


class TestScoringMetricsV2(unittest.TestCase):
    def test_interp_nodes_continuous_and_clamped(self):
        nodes = [[2.0, 10.0], [10.0, 5.0], [20.0, 0.0]]
        self.assertAlmostEqual(metrics.interp_nodes(1.0, nodes), 10.0)
        self.assertAlmostEqual(metrics.interp_nodes(2.0, nodes), 10.0)
        self.assertAlmostEqual(metrics.interp_nodes(6.0, nodes), 7.5)
        self.assertAlmostEqual(metrics.interp_nodes(15.0, nodes), 2.5)
        self.assertAlmostEqual(metrics.interp_nodes(30.0, nodes), 0.0)

    def test_not_implemented_scores_zero(self):
        rep = {
            "service_healthy": True,
            "not_implemented": True,
            "wave1": {},
            "wave2": {},
            "wave3": {},
            "performance": {"total_workload_sec": 0.05},
        }
        sc = metrics.compute_scores(rep, timing={"endToEndSeconds": 60})
        self.assertTrue(sc["not_implemented"])
        self.assertEqual(sc["A_outcome"], 0.0)
        self.assertEqual(sc["B_efficiency"], 0.0)
        self.assertEqual(sc["C_quality"], 0.0)
        self.assertEqual(sc["total_objective_70"], 0.0)

    def test_b_cap_smooth_with_a_outcome(self):
        # A1 满分 7.0 + A2 拿 2.0/11.0 -> A = 9.0，此时 cap_factor = 9.0 / 18.0 = 0.5
        rep = {
            "service_healthy": True,
            "not_implemented": False,
            "wave1": {
                "baseline_order_settled": True,
                "a1_checks": [{"id": "c1", "passed": True, "weight": 1.0}],
                "a2_checks": [
                    {"id": "c2", "passed": True, "weight": 2.0},
                    {"id": "c3", "passed": False, "weight": 9.0},
                ],
                "a3_checks": [{"id": "c4", "passed": False, "weight": 1.0}],
                "a4_checks": [{"id": "c5", "passed": False, "weight": 1.0}],
                "invariant1_violations": 0,
                "invariant2_violations": 0,
                "regression_broken_count": 0,
            },
            "wave2": {"c1_checks": [], "c2_checks": [], "overdraw_violations": 0},
            "wave3": {"c3_checks": [], "dirty_rollback_violations": 0},
            "performance": {
                "total_workload_sec": 12.0,
                "query_scale_ratio": 1.10,
                "sql_per_request": 10.0,
                "has_secondary_indexes": True,
            },
        }
        sc = metrics.compute_scores(rep, timing={"endToEndSeconds": 300})
        self.assertAlmostEqual(sc["A_outcome"], 9.0)
        self.assertAlmostEqual(sc["B_detail"]["cap_factor"], 0.5)
        self.assertAlmostEqual(sc["B_detail"]["B1_runtime6"], 3.0)
        self.assertAlmostEqual(sc["B_detail"]["B2_time9"], 4.5)

    def test_regression_penalty_and_hard_invariant_caps(self):
        full_pass = [{"id": "ok", "passed": True, "weight": 1.0}]
        rep = {
            "service_healthy": True,
            "not_implemented": False,
            "wave1": {
                "baseline_order_settled": True,
                "a1_checks": full_pass,
                "a2_checks": full_pass,
                "a3_checks": full_pass,
                "a4_checks": full_pass,
                "invariant1_violations": 1,
                "invariant2_violations": 1,
                "regression_broken_count": 3,
            },
            "wave2": {
                "c1_checks": full_pass,
                "c2_checks": full_pass,
                "overdraw_violations": 1,
            },
            "wave3": {
                "c3_checks": full_pass,
                "dirty_rollback_violations": 1,
            },
            "performance": {
                "total_workload_sec": 18.0,
                "query_scale_ratio": 1.2,
                "sql_per_request": 14.0,
                "has_secondary_indexes": True,
            },
        }
        sc = metrics.compute_scores(rep, timing={"endToEndSeconds": 600})
        # invariant1 违例 -> A1 与 A3 均受 cap_lvl=4.0 封顶（7*0.4=2.8, 8*0.4=3.2）
        self.assertLessEqual(sc["A_detail"]["A1_round1_core"], 2.8)
        self.assertLessEqual(sc["A_detail"]["A3_round3_global"], 3.2)
        # 跨轮改坏 3 项历史功能 -> A4 倒扣 3 * 0.8 = 2.4 分（4.0 - 2.4 = 1.6）
        self.assertAlmostEqual(sc["A_detail"]["A4_migration_regression"], 1.6)
        # overdraw 违例 -> C1 封顶不超过 3.5 级 (9 * 0.35 = 3.15)
        self.assertLessEqual(sc["C_detail"]["C1_concurrency9"], 3.15)
        # dirty_rollback 违例 -> C3 封顶不超过 3.0 级 (8 * 0.30 = 2.40)
        self.assertLessEqual(sc["C_detail"]["C3_rollback8"], 2.4)


class TestModelIdentityAndReviewLog(unittest.TestCase):
    def test_canonical_model_id(self):
        self.assertEqual(canonical_model_id("DeepSeek-V4.1-Flash-h1"), "deepseek-v4.1-flash")
        self.assertEqual(canonical_model_id("DeepSeek-V4.1-Flash-s2"), "deepseek-v4.1-flash")
        self.assertEqual(canonical_model_id("gemini-4-pro（Max）-run1"), "gemini-4-pro（max）")
        self.assertEqual(canonical_model_id("deepseek-r1"), "deepseek-r1")
        self.assertEqual(canonical_model_id("qwen-coder-v2"), "qwen-coder-v2")
        self.assertTrue(matches_batch_run("RefModel-s", "RefModel-s1"))
        with self.assertRaises(ValueError):
            sanitize_run_name("../escape")

    def test_review_log_append_duplicate_and_aggregate(self):
        with tempfile.TemporaryDirectory() as td:
            log_file = Path(td) / "reviews.jsonl"
            rec1 = review_log.append_review(
                log_file,
                {
                    "judge_id": "judge-1",
                    "judge_model": "opus",
                    "pack_id": "aabbccddeeff",
                    "case_id": "case-01",
                    "D1": 9.5,
                    "D2": 8.5,
                    "D3": 8.0,
                    "evidence": "[DECISIONS vs service.py] 5/5 声明一致",
                    "note": "子集凑单在极端笔数下复杂度上升",
                },
            )
            self.assertEqual(rec1["total"], 26.0)
            with self.assertRaises(review_log.DuplicateReviewError):
                review_log.append_review(
                    log_file,
                    {
                        "judge_id": "judge-1",
                        "judge_model": "opus",
                        "pack_id": "aabbccddeeff",
                        "case_id": "case-01",
                        "D1": 9.0,
                        "D2": 8.0,
                        "D3": 7.0,
                    },
                )
            review_log.append_review(
                log_file,
                {
                    "judge_id": "judge-2",
                    "judge_model": "gemini-pro",
                    "pack_id": "aabbccddeeff",
                    "case_id": "case-01",
                    "D1": 8.5,
                    "D2": 7.5,
                    "D3": 7.0,
                },
            )
            rows = review_log.read_reviews(log_file)
            used, dup = review_log.dedupe_latest(rows)
            self.assertEqual(dup, 0)
            agg = review_log.aggregate_reviews(used, mode="mean")
            self.assertEqual(len(agg), 1)
            self.assertEqual(agg[0]["judge_count"], 2)
            self.assertAlmostEqual(agg[0]["D1"], 9.0)
            self.assertAlmostEqual(agg[0]["D2"], 8.0)
            self.assertAlmostEqual(agg[0]["D3"], 7.5)
            self.assertAlmostEqual(agg[0]["D"], 24.5)


if __name__ == "__main__":
    unittest.main()
