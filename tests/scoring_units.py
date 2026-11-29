#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""单元测试：xiaonuo-v2.0 连续插值计分模型、跨轮回退倒扣、防作弊封顶、模型标识归一化与中心盲评日志。"""
from __future__ import annotations

from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src" / "scoring"))
sys.path.insert(0, str(ROOT / "tools"))

import metrics  # noqa: E402
from model_identity import canonical_model_id, matches_batch_run, sanitize_run_name  # noqa: E402
import objective_cache  # noqa: E402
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

            # 显式开启覆盖但未提供非空更正原因，必须拒绝
            with self.assertRaises(review_log.ReviewLogError):
                review_log.append_review(
                    log_file,
                    {
                        "judge_id": "judge-1",
                        "judge_model": "opus",
                        "pack_id": "aabbccddeeff",
                        "case_id": "case-01",
                        "D1": 10.0,
                        "D2": 9.0,
                        "D3": 8.0,
                    },
                    allow_overwrite=True,
                )
            with self.assertRaises(review_log.ReviewLogError):
                review_log.append_review(
                    log_file,
                    {
                        "judge_id": "judge-1",
                        "judge_model": "opus",
                        "pack_id": "aabbccddeeff",
                        "case_id": "case-01",
                        "D1": 10.0,
                        "D2": 9.0,
                        "D3": 8.0,
                    },
                    allow_overwrite=True,
                    overwrite_reason="   ",
                )

            # 同评委仅在显式 allow_overwrite=True 且填写非空更正原因时才放行追加更正记录（历史行不变，同秒亦保证新记录生效）
            rec1_updated = review_log.append_review(
                log_file,
                {
                    "created_at": rec1["created_at"],
                    "judge_id": "judge-1",
                    "judge_model": "opus",
                    "pack_id": "aabbccddeeff",
                    "case_id": "case-01",
                    "D1": 10.5,
                    "D2": 9.5,
                    "D3": 8.0,
                    "evidence": "[重评修正] 复核源码后调增 D1/D2",
                    "note": "修正初评误判",
                },
                allow_overwrite=True,
                overwrite_reason="硬事实漏判：复核源码确认支持在线迁表",
            )
            self.assertEqual(rec1_updated["revision"], 2)
            self.assertEqual(rec1_updated["supersedes_review_id"], rec1["review_id"])
            self.assertEqual(rec1_updated["overwrite_reason"], "硬事实漏判：复核源码确认支持在线迁表")
            rows2 = review_log.read_reviews(log_file)
            self.assertEqual(len(rows2), 3)
            self.assertEqual(rows2[0]["review_id"], rec1["review_id"])
            used2, dup2 = review_log.dedupe_latest(rows2)
            self.assertEqual(dup2, 1)
            agg2 = review_log.aggregate_reviews(used2, mode="mean")
            # judge-1(28.0) + judge-2(23.0) -> 均值 25.5
            self.assertEqual(agg2[0]["judge_count"], 2)
            self.assertAlmostEqual(agg2[0]["D"], 25.5)

    def test_judge_submit_guard_amendment_and_zero_leak_check_missing(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            pack_dir = base / "blind" / "deadbeef1234"
            pack_dir.mkdir(parents=True)
            manifest = {
                "schema_version": 2,
                "pack_id": "deadbeef1234",
                "blind": True,
                "rubric": "RUBRIC.md",
                "cases": [
                    {"case_id": "case-01"},
                    {"case_id": "case-02"},
                    {"case_id": "case-03"},
                ],
            }
            (pack_dir / "pack.json").write_text(json.dumps(manifest), encoding="utf-8")
            log_file = base / "reviews.jsonl"
            submit_script = str(ROOT / "src" / "scoring" / "judge_submit.py")

            # 0) 另一位评委 judge-other 先提交全部三个案例（带有敏感分数与评语，用于验证查缺零泄露）
            for cid in ("case-01", "case-02", "case-03"):
                r_other = subprocess.run(
                    [sys.executable, submit_script,
                     "--pack-dir", str(pack_dir), "--case-id", cid,
                     "--judge-id", "judge-other-secret", "--judge-model", "secret-judge-model-99",
                     "--D1", "10.25", "--D2", "9.25", "--D3", "8.25",
                     "--evidence", "[SECRET_EVIDENCE_TOKEN] 源码核验通过",
                     "--note", "[SECRET_NOTE_TOKEN] 极端边界短板",
                     "--review-log", str(log_file)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
                self.assertEqual(r_other.returncode, 0, r_other.stdout + r_other.stderr)

            # 1) judge-alpha 提交 case-01 成功
            r_first = subprocess.run(
                [sys.executable, submit_script,
                 "--pack-dir", str(pack_dir), "--case-id", "case-01",
                 "--judge-id", "judge-alpha", "--judge-model", "alpha-model",
                 "--D1", "7.5", "--D2", "7.0", "--D3", "6.5",
                 "--evidence", "[ALPHA_EVIDENCE_UNIQUE] C1-C5 源码核验",
                 "--note", "[ALPHA_NOTE_UNIQUE] 模块耦合略高",
                 "--review-log", str(log_file)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(r_first.returncode, 0, r_first.stdout + r_first.stderr)

            # 2) 默认重复提交 case-01 必须被拒绝（退出码 2）
            r_dup = subprocess.run(
                [sys.executable, submit_script,
                 "--pack-dir", str(pack_dir), "--case-id", "case-01",
                 "--judge-id", "judge-alpha", "--judge-model", "alpha-model",
                 "--D1", "8.0", "--D2", "7.5", "--D3", "7.0",
                 "--evidence", "[重复提交测试] 不应放行",
                 "--note", "重复提交应拦截",
                 "--review-log", str(log_file)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(r_dup.returncode, 2, r_dup.stdout + r_dup.stderr)
            self.assertIn("重复", r_dup.stdout + r_dup.stderr)

            # 3) 开启 --allow-overwrite 但缺少 --reason 或仅空白 --reason 必须拒绝
            for extra_args in (["--allow-overwrite"], ["--allow-overwrite", "--reason", "   "]):
                r_no_reason = subprocess.run(
                    [sys.executable, submit_script,
                     "--pack-dir", str(pack_dir), "--case-id", "case-01",
                     "--judge-id", "judge-alpha", "--judge-model", "alpha-model",
                     "--D1", "8.5", "--D2", "7.5", "--D3", "7.0",
                     "--evidence", "[缺原因纠错测试] 必须被拒绝",
                     "--note", "缺原因应拒绝",
                     "--review-log", str(log_file), *extra_args],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
                self.assertNotEqual(r_no_reason.returncode, 0, "开启覆盖但缺原因必须拒绝")
                self.assertIn("--reason", r_no_reason.stdout + r_no_reason.stderr)

            # 4) 带非空 --reason 的显式纠错成功追加，保留历史行、审计字段并实时生效
            lines_before = [l for l in log_file.read_text(encoding="utf-8").splitlines() if l.strip()]
            first_alpha_rec = [json.loads(l) for l in lines_before if json.loads(l)["judge_id"] == "judge-alpha"][0]

            r_amend = subprocess.run(
                [sys.executable, submit_script,
                 "--pack-dir", str(pack_dir), "--case-id", "case-01",
                 "--judge-id", "judge-alpha", "--judge-model", "alpha-model",
                 "--D1", "9.0", "--D2", "8.0", "--D3", "7.5",
                 "--evidence", "[人工纠错复核] C1-C5 复核后确认无误",
                 "--note", "纠错后保留并发锁粒度建议",
                 "--review-log", str(log_file),
                 "--allow-overwrite", "--reason", "硬事实漏判：初评漏看了 migrations.py 增量迁表"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(r_amend.returncode, 0, r_amend.stdout + r_amend.stderr)
            lines_after = [l for l in log_file.read_text(encoding="utf-8").splitlines() if l.strip()]
            self.assertEqual(len(lines_after), len(lines_before) + 1, "只追加不修改历史行")
            self.assertEqual(lines_after[:len(lines_before)], lines_before, "历史行内容不得被改写")
            amended_rec = json.loads(lines_after[-1])
            self.assertEqual(amended_rec["revision"], 2)
            self.assertEqual(amended_rec["supersedes_review_id"], first_alpha_rec["review_id"])
            self.assertEqual(amended_rec["overwrite_reason"], "硬事实漏判：初评漏看了 migrations.py 增量迁表")

            used, dup_cnt = review_log.dedupe_latest(review_log.read_reviews(log_file))
            self.assertEqual(dup_cnt, 1)
            alpha_latest = [x for x in used if x["judge_id"] == "judge-alpha" and x["case_id"] == "case-01"][0]
            self.assertEqual(alpha_latest["review_id"], amended_rec["review_id"])
            self.assertAlmostEqual(alpha_latest["total"], 24.5)

            # 5) 查缺模式（文本与 JSON）：返回准确清单且零分数、零评语、零其他评委泄露
            r_chk_txt = subprocess.run(
                [sys.executable, submit_script,
                 "--pack-dir", str(pack_dir), "--judge-id", "judge-alpha",
                 "--review-log", str(log_file), "--check-missing"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(r_chk_txt.returncode, 0, r_chk_txt.stdout + r_chk_txt.stderr)
            r_chk_json = subprocess.run(
                [sys.executable, submit_script,
                 "--pack-dir", str(pack_dir), "--judge-id", "judge-alpha",
                 "--review-log", str(log_file), "--check-missing", "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(r_chk_json.returncode, 0, r_chk_json.stdout + r_chk_json.stderr)
            payload = json.loads(r_chk_json.stdout)
            self.assertEqual(payload["submitted_cases"], ["case-01"])
            self.assertEqual(payload["missing_cases"], ["case-02", "case-03"])
            self.assertFalse(payload["complete"])

            combined_out = r_chk_txt.stdout + "\n" + r_chk_json.stdout
            for forbidden in (
                "judge-other-secret",
                "secret-judge-model-99",
                "SECRET_EVIDENCE_TOKEN",
                "SECRET_NOTE_TOKEN",
                "ALPHA_EVIDENCE_UNIQUE",
                "ALPHA_NOTE_UNIQUE",
                "10.25",
                "9.25",
                "8.25",
                "24.5",
                "27.75",
                "D1",
                "D2",
                "D3",
            ):
                self.assertNotIn(forbidden, combined_out, f"查缺输出严禁泄露敏感字段或他评信息: {forbidden}")

    def test_tolerant_judge_identity_normalization_and_anti_rename(self):
        # 1) 正例：同一评委的多种写法（角色前后缀、大小写、分隔符、8位日期戳、字母数字位置变化）归并为同一指纹
        same_variants = [
            "judge-gemini-4-argon",
            "gemini-4-argon",
            "gemini4-argon",
            "geminiargon4",
            "Gemini_4_Argon",
            "gemini-4-argon-20261129",
            "blind-reviewer-gemini-4-argon",
            "评委-gemini-4-argon-评审",
        ]
        fps = {review_log.canonical_judge_fingerprint(v) for v in same_variants}
        self.assertEqual(len(fps), 1, f"同一评委多种写法应归并为单一指纹，实际: {fps}")

        # 2) 反例：不同模型、不同版本号（含 5.3 vs 3.5）必须保持区分
        self.assertNotEqual(
            review_log.canonical_judge_fingerprint("gemini-4-argon"),
            review_log.canonical_judge_fingerprint("gemini-4-carbon"),
        )
        self.assertNotEqual(
            review_log.canonical_judge_fingerprint("glm-5.3"),
            review_log.canonical_judge_fingerprint("glm-3.5"),
        )
        self.assertNotEqual(
            review_log.canonical_judge_fingerprint("kimi-k3.1-pro"),
            review_log.canonical_judge_fingerprint("kimi-k1.3-pro"),
        )
        self.assertNotEqual(
            review_log.canonical_judge_fingerprint("glm-5.3"),
            review_log.canonical_judge_fingerprint("glm-5.3-flash"),
        )

        # 3) 防换名重评 + 人工评委例外 + 查缺识别 + 汇总去重
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            pack_dir = base / "blind" / "cafebabe5678"
            pack_dir.mkdir(parents=True)
            manifest = {
                "schema_version": 2,
                "pack_id": "cafebabe5678",
                "blind": True,
                "rubric": "RUBRIC.md",
                "cases": [{"case_id": "case-01"}, {"case_id": "case-02"}],
            }
            (pack_dir / "pack.json").write_text(json.dumps(manifest), encoding="utf-8")
            log_file = base / "reviews.jsonl"
            submit_script = str(ROOT / "src" / "scoring" / "judge_submit.py")

            # 初次以 judge-gemini-4-argon 提交 case-01
            rec1 = review_log.append_review(
                log_file,
                {
                    "judge_id": "judge-gemini-4-argon",
                    "judge_model": "Gemini 4 Argon",
                    "pack_id": "cafebabe5678",
                    "case_id": "case-01",
                    "D1": 8.0,
                    "D2": 7.5,
                    "D3": 7.0,
                    "evidence": "[初评] C1-C5 核验",
                    "note": "初评反证说明",
                },
            )

            # 换 judge_id 写法（即使 model 不同或相同）必须被拦截
            for alias_id in ("gemini-4-argon", "gemini4-argon", "geminiargon4", "Gemini_4_Argon", "gemini-4-argon-20261129"):
                with self.assertRaises(review_log.DuplicateReviewError, msg=f"换写法 {alias_id} 应被防重拦截"):
                    review_log.append_review(
                        log_file,
                        {
                            "judge_id": alias_id,
                            "judge_model": "other-label",
                            "pack_id": "cafebabe5678",
                            "case_id": "case-01",
                            "D1": 8.5,
                            "D2": 8.0,
                            "D3": 7.5,
                        },
                    )

            # 彻底换 judge_id 但使用同一非人工模型名，也必须被防重拦截
            r_rename_model = subprocess.run(
                [sys.executable, submit_script,
                 "--pack-dir", str(pack_dir), "--case-id", "case-01",
                 "--judge-id", "judge-fresh-alias", "--judge-model", "gemini4-argon-20261129",
                 "--D1", "8.5", "--D2", "8.0", "--D3", "7.5",
                 "--evidence", "[换名重评测试] 应因归一化模型名命中被拒",
                 "--note", "换名重评拦截验证",
                 "--review-log", str(log_file)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(r_rename_model.returncode, 2, r_rename_model.stdout + r_rename_model.stderr)

            # 不同模型（carbon）正常放行
            review_log.append_review(
                log_file,
                {
                    "judge_id": "judge-gemini-4-carbon",
                    "judge_model": "Gemini 4 Carbon",
                    "pack_id": "cafebabe5678",
                    "case_id": "case-01",
                    "D1": 9.0,
                    "D2": 8.5,
                    "D3": 8.0,
                },
            )

            # 不同人工评委即使 judge_model 都是 human，也必须各自独立放行、不被误合并
            review_log.append_review(
                log_file,
                {
                    "judge_id": "alice",
                    "judge_model": "human",
                    "pack_id": "cafebabe5678",
                    "case_id": "case-01",
                    "D1": 8.0,
                    "D2": 8.0,
                    "D3": 7.0,
                },
            )
            review_log.append_review(
                log_file,
                {
                    "judge_id": "bob",
                    "judge_model": "human",
                    "pack_id": "cafebabe5678",
                    "case_id": "case-01",
                    "D1": 7.0,
                    "D2": 7.0,
                    "D3": 6.0,
                },
            )

            # 查缺模式：用别名 judge-id 或新 judge-id + 同一非人工模型名均能准确识别 case-01 已提交
            r_chk_alias = subprocess.run(
                [sys.executable, submit_script,
                 "--pack-dir", str(pack_dir), "--judge-id", "geminiargon4",
                 "--review-log", str(log_file), "--check-missing", "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(r_chk_alias.returncode, 0, r_chk_alias.stdout + r_chk_alias.stderr)
            st_alias = json.loads(r_chk_alias.stdout)
            self.assertEqual(st_alias["submitted_cases"], ["case-01"])
            self.assertEqual(st_alias["missing_cases"], ["case-02"])

            r_chk_model = subprocess.run(
                [sys.executable, submit_script,
                 "--pack-dir", str(pack_dir), "--judge-id", "judge-fresh-alias",
                 "--judge-model", "Gemini_4_Argon",
                 "--review-log", str(log_file), "--check-missing", "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(r_chk_model.returncode, 0, r_chk_model.stdout + r_chk_model.stderr)
            st_model = json.loads(r_chk_model.stdout)
            self.assertEqual(st_model["submitted_cases"], ["case-01"])
            self.assertEqual(st_model["missing_cases"], ["case-02"])

            # 汇总去重：显式纠错时即使换用别名 judge_id，仍能关联上一条记录并在 dedupe_latest 中合并为同一评委
            rec1_fix = review_log.append_review(
                log_file,
                {
                    "created_at": rec1["created_at"],
                    "judge_id": "Gemini_4_Argon",
                    "judge_model": "gemini4-argon",
                    "pack_id": "cafebabe5678",
                    "case_id": "case-01",
                    "D1": 9.0,
                    "D2": 8.0,
                    "D3": 7.5,
                },
                allow_overwrite=True,
                overwrite_reason="锚点修订：统一复核标尺",
            )
            self.assertEqual(rec1_fix["supersedes_review_id"], rec1["review_id"])
            used, dup_cnt = review_log.dedupe_latest(review_log.read_reviews(log_file))
            self.assertEqual(dup_cnt, 1)
            # 有效评委应为 4 位：argon(已去重取最新)、carbon、alice(human)、bob(human)
            self.assertEqual(len(used), 4)
            agg = review_log.aggregate_reviews(used, mode="mean")
            self.assertEqual(agg[0]["judge_count"], 4)


class TestObjectiveCacheAndMultiRunFinalize(unittest.TestCase):
    def test_objective_cache_fingerprints_and_tamper_guard(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            rdir = base / "runs" / "Demo-s1"
            ws = rdir / "workspace"
            ws.mkdir(parents=True)
            (ws / "app.py").write_text("print('ok')\n", encoding="utf-8")
            code_sha = objective_cache.compute_workspace_sha256(ws)
            proto = {
                "schema_version": 2,
                "run_name": "Demo-s1",
                "model_id": "demo",
                "status": "packed",
                "code_sha256": code_sha,
                "round_snapshots": {},
                "timing": {
                    "t0_iso": "2026-11-19T08:00:00+08:00",
                    "end_iso": "2026-11-19T08:10:00+08:00",
                    "endToEndSeconds": 600.0,
                    "t0_source": "external",
                },
            }
            (rdir / "protocol.json").write_text(json.dumps(proto), encoding="utf-8")

            scoring_sha = objective_cache.compute_scoring_sha256(ROOT)
            deliv_sha, deliv_detail = objective_cache.compute_deliverable_sha256(rdir, proto)
            raw_sc = {
                "version": "xiaonuo-v2.0",
                "not_implemented": False,
                "service_healthy": True,
                "A_outcome": 25.0,
                "A_detail": {"A1_round1_core": 7.0, "A2_round2_coupled": 10.0, "A3_round3_global": 5.0, "A4_migration_regression": 3.0},
                "B_efficiency": 12.0,
                "B_detail": {"B1_runtime6": 4.0, "B2_time9": 8.0, "workload_sec": 30.0},
                "C_quality": 20.0,
                "C_detail": {"C1_concurrency9": 8.0, "C2_idempotency8": 6.0, "C3_rollback8": 6.0},
                "C_levels": {"C1": 8.89, "C2": 7.5, "C3": 7.5},
                "total_objective_70": 57.0,
                "t0_source": "external",
                "endToEndSeconds": 600.0,
                "b2_reliable": True,
            }
            stamped = objective_cache.stamp_objective_scores(
                raw_sc,
                scoring_sha256=scoring_sha,
                deliverable_sha256=deliv_sha,
                deliverable_detail=deliv_detail,
                official_finalized=True,
                scored_at="2026-11-19T08:20:00+08:00",
            )
            cache_file = base / "objective-cache" / "Demo-s1.json"
            objective_cache.write_objective_cache_file(cache_file, run_name="Demo-s1", model_id="demo", scores=stamped)
            (rdir / "评分.json").write_text(json.dumps(stamped), encoding="utf-8")

            # 1) 两项指纹均未变化 -> 命中缓存
            st, res = objective_cache.inspect_objective_cache(
                rdir, proto, cache_file, expected_scoring_sha=scoring_sha, expected_deliverable_sha=deliv_sha
            )
            self.assertEqual(st, "hit")
            self.assertEqual(res["total_objective_70"], 57.0)

            # 2) 评分脚本/配置指纹变化 -> 缓存安全失效(miss)触发重算
            st_sc, _ = objective_cache.inspect_objective_cache(
                rdir, proto, cache_file, expected_scoring_sha="0" * 64, expected_deliverable_sha=deliv_sha
            )
            self.assertEqual(st_sc, "miss")

            # 3) 交付物指纹变化 -> 缓存安全失效(miss)触发重算
            st_dl, _ = objective_cache.inspect_objective_cache(
                rdir, proto, cache_file, expected_scoring_sha=scoring_sha, expected_deliverable_sha="f" * 64
            )
            self.assertEqual(st_dl, "miss")

            # 4) 篡改运行目录 评分.json 分数 -> 立即判定 tampered 阻断
            tampered_sc = dict(stamped)
            tampered_sc["A_outcome"] = 30.0
            tampered_sc["total_objective_70"] = 62.0
            (rdir / "评分.json").write_text(json.dumps(tampered_sc), encoding="utf-8")
            st_bad, err_bad = objective_cache.inspect_objective_cache(
                rdir, proto, cache_file, expected_scoring_sha=scoring_sha, expected_deliverable_sha=deliv_sha
            )
            self.assertEqual(st_bad, "tampered")
            self.assertIn("摘要", str(err_bad))

    def test_contestant_block_multirun_mean_and_realtime_rejudge(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            runs_dir = base / "runs"
            blind_dir = base / "blind"
            maps_dir = base / "blind-maps"
            verdicts_dir = base / "verdicts"
            cache_dir = base / "objective-cache"
            review_log_path = base / "reviews.jsonl"
            runs_log_path = base / "runs_log.jsonl"
            scores_md = base / "scores.md"

            # 1) 选手阶段未打包前严禁调用 score_run.py 生成官方分数，也严禁伪造 评分.json 后交卷
            r0 = subprocess.run(
                [sys.executable, str(ROOT / "tools" / "start_run.py"), "--model", "Alpha-s1",
                 "--t0", "2026-11-19T08:00:00+08:00", "--runs-dir", str(runs_dir), "--runs-log", str(runs_log_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(r0.returncode, 0, r0.stdout + r0.stderr)

            premature_score = subprocess.run(
                [sys.executable, str(ROOT / "src" / "scoring" / "score_run.py"), str(runs_dir / "Alpha-s1"), "alpha"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(premature_score.returncode, 0, "未冻结交付物时 score_run.py 必须拒绝生成官方得分")

            for _ in range(2):
                adv = subprocess.run(
                    [sys.executable, str(ROOT / "tools" / "next_round.py"), "--model", "Alpha-s1",
                     "--runs-dir", str(runs_dir), "--runs-log", str(runs_log_path), "--force-advance"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
                self.assertEqual(adv.returncode, 0)

            forged_file = runs_dir / "Alpha-s1" / "评分.json"
            forged_file.write_text('{"A_outcome": 30.0}', encoding="utf-8")
            forged_pack = subprocess.run(
                [sys.executable, str(ROOT / "src" / "scoring" / "judge_pack.py"), "--model", "Alpha-s1",
                 "--runs-dir", str(runs_dir), "--blind-dir", str(blind_dir),
                 "--blind-maps-dir", str(maps_dir), "--runs-log", str(runs_log_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(forged_pack.returncode, 0, "存在伪造评分文件时 judge_pack.py 必须拒绝打包")
            forged_file.unlink()

            # 正常打包 Alpha-s1、增量打包同模型第二局 Alpha-s2，以及另一模型 Beta-s1
            p1 = subprocess.run(
                [sys.executable, str(ROOT / "src" / "scoring" / "judge_pack.py"), "--model", "Alpha-s1",
                 "--runs-dir", str(runs_dir), "--blind-dir", str(blind_dir),
                 "--blind-maps-dir", str(maps_dir), "--runs-log", str(runs_log_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(p1.returncode, 0, p1.stdout + p1.stderr)

            for mname, t0 in (("Alpha-s2", "2026-11-19T08:30:00+08:00"), ("Beta-s1", "2026-11-19T08:05:00+08:00")):
                subprocess.run(
                    [sys.executable, str(ROOT / "tools" / "start_run.py"), "--model", mname,
                     "--t0", t0, "--runs-dir", str(runs_dir), "--runs-log", str(runs_log_path)],
                    check=True, capture_output=True,
                )
                for _ in range(2):
                    subprocess.run(
                        [sys.executable, str(ROOT / "tools" / "next_round.py"), "--model", mname,
                         "--runs-dir", str(runs_dir), "--runs-log", str(runs_log_path), "--force-advance"],
                        check=True, capture_output=True,
                    )

            # 对同模型直接传 --model Alpha，应自动仅增量打包未打包的 Alpha-s2 而不与 Alpha-s1 冲突
            p2 = subprocess.run(
                [sys.executable, str(ROOT / "src" / "scoring" / "judge_pack.py"), "--model", "Alpha",
                 "--runs-dir", str(runs_dir), "--blind-dir", str(blind_dir),
                 "--blind-maps-dir", str(maps_dir), "--runs-log", str(runs_log_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
            p3 = subprocess.run(
                [sys.executable, str(ROOT / "src" / "scoring" / "judge_pack.py"), "--model", "Beta-s1",
                 "--runs-dir", str(runs_dir), "--blind-dir", str(blind_dir),
                 "--blind-maps-dir", str(maps_dir), "--runs-log", str(runs_log_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(p3.returncode, 0, p3.stdout + p3.stderr)

            # 为三局写入合法的已定稿客观分缓存（验证汇总时 100% 命中缓存免重跑 + 多局算术平均 + 盲评重评实时换榜）
            scoring_sha = objective_cache.compute_scoring_sha256(ROOT)
            preset_obj = {
                "Alpha-s1": ("alpha", 20.0, 10.0, 20.0),  # 客观 50.0
                "Alpha-s2": ("alpha", 24.0, 12.0, 22.0),  # 客观 58.0
                "Beta-s1": ("beta", 22.0, 10.0, 20.0),    # 客观 52.0
            }
            for rname, (mid, a_v, b_v, c_v) in preset_obj.items():
                rdir = runs_dir / rname
                proto = json.loads((rdir / "protocol.json").read_text(encoding="utf-8"))
                d_sha, d_det = objective_cache.compute_deliverable_sha256(rdir, proto)
                sc = objective_cache.stamp_objective_scores(
                    {
                        "version": "xiaonuo-v2.0",
                        "not_implemented": False,
                        "service_healthy": True,
                        "A_outcome": a_v,
                        "A_detail": {"A1_round1_core": 6.0, "A2_round2_coupled": 8.0, "A3_round3_global": 4.0, "A4_migration_regression": a_v - 18.0},
                        "B_efficiency": b_v,
                        "B_detail": {"B1_runtime6": 4.0, "B2_time9": b_v - 4.0, "workload_sec": 25.0},
                        "C_quality": c_v,
                        "C_detail": {"C1_concurrency9": 8.0, "C2_idempotency8": 6.0, "C3_rollback8": c_v - 14.0},
                        "C_levels": {"C1": 8.89, "C2": 7.5, "C3": 7.5},
                        "total_objective_70": round(a_v + b_v + c_v, 2),
                        "t0_source": "external",
                        "endToEndSeconds": 600.0,
                        "b2_reliable": True,
                    },
                    scoring_sha256=scoring_sha,
                    deliverable_sha256=d_sha,
                    deliverable_detail=d_det,
                    official_finalized=True,
                    scored_at="2029-01-01T00:00:00+08:00",
                )
                objective_cache.write_objective_cache_file(cache_dir / f"{rname}.json", run_name=rname, model_id=mid, scores=sc)
                (rdir / "评分.json").write_text(json.dumps(sc), encoding="utf-8")

            # 查找各 run 对应的 pack_dir 与 case_id
            run_pack_case: dict[str, tuple[Path, str]] = {}
            for mf in maps_dir.glob("*.blind-map.json"):
                bm = json.loads(mf.read_text(encoding="utf-8"))
                for cid, meta in bm["cases"].items():
                    run_pack_case[meta["run"]] = (blind_dir / bm["pack_id"], cid)

            # 初次盲评：Alpha-s1 D=22(总72)，Alpha-s2 D=26(总84) -> Alpha 两局算术平均 = 78.00；Beta-s1 D=27(总79.00) -> Beta 暂列第一
            initial_d = {
                "Alpha-s1": ("8.0", "7.0", "7.0"),
                "Alpha-s2": ("9.5", "8.5", "8.0"),
                "Beta-s1": ("9.5", "9.0", "8.5"),
            }
            for rname, (d1, d2, d3) in initial_d.items():
                pdir, cid = run_pack_case[rname]
                sub = subprocess.run(
                    [sys.executable, str(ROOT / "src" / "scoring" / "judge_submit.py"),
                     "--pack-dir", str(pdir), "--case-id", cid,
                     "--judge-id", "judge-main", "--judge-model", "judge-v1",
                     "--D1", d1, "--D2", d2, "--D3", d3,
                     "--evidence", "[C1-C5 源码逐项核验完成，详见 service.py 与 schema.py]",
                     "--note", "最强反证：高并发锁粒度可进一步细化",
                     "--review-log", str(review_log_path)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
                self.assertEqual(sub.returncode, 0, sub.stdout + sub.stderr)

            fin1 = subprocess.run(
                [sys.executable, str(ROOT / "src" / "scoring" / "finalize.py"),
                 "--runs-dir", str(runs_dir), "--blind-maps-dir", str(maps_dir),
                 "--review-log", str(review_log_path), "--leaderboard-path", str(scores_md),
                 "--verdicts-dir", str(verdicts_dir), "--objective-cache-dir", str(cache_dir),
                 "--runs-log", str(runs_log_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(fin1.returncode, 0, fin1.stdout + fin1.stderr)

            v_alpha1 = json.loads((verdicts_dir / "alpha.json").read_text(encoding="utf-8"))
            v_beta1 = json.loads((verdicts_dir / "beta.json").read_text(encoding="utf-8"))
            self.assertEqual(v_alpha1["summary"]["runs_scored"], 2)
            self.assertEqual(v_alpha1["summary"]["objective_cache_hits"], 2)
            self.assertAlmostEqual(v_alpha1["mean"]["total"], 78.00)
            self.assertAlmostEqual(v_beta1["mean"]["total"], 79.00)
            md1 = scores_md.read_text(encoding="utf-8")
            self.assertIn("| 1 | beta | **79.00**", md1)
            self.assertIn("| 2 | alpha | **78.00**", md1)
            self.assertIn("| Alpha-s1 |", md1)
            self.assertIn("| Alpha-s2 |", md1)
            self.assertIn("**算术平均（2局）**", md1)

            # 校验自动生成的 SUBMIT.md 不暴露人工纠错覆盖参数，且包含查缺指引
            pdir_a1, cid_a1 = run_pack_case["Alpha-s1"]
            submit_md_text = (pdir_a1 / "SUBMIT.md").read_text(encoding="utf-8")
            self.assertNotIn("--update", submit_md_text)
            self.assertNotIn("--allow-overwrite", submit_md_text)
            self.assertIn("--check-missing", submit_md_text)

            # 维护侧对 Alpha-s1 执行人工纠错更正（必须同时传 --allow-overwrite 与非空 --reason）
            rejudge = subprocess.run(
                [sys.executable, str(ROOT / "src" / "scoring" / "judge_submit.py"),
                 "--pack-dir", str(pdir_a1), "--case-id", cid_a1,
                 "--judge-id", "judge-main", "--judge-model", "judge-v1",
                 "--D1", "9.5", "--D2", "8.5", "--D3", "8.0",
                 "--evidence", "[重评复核] C1-C5 全部严丝合缝，调增 D1/D2/D3",
                 "--note", "最强反证：子集和回溯剪枝可继续优化",
                 "--review-log", str(review_log_path),
                 "--allow-overwrite", "--reason", "硬事实漏判：复核源码确认 C1-C5 全部属实"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(rejudge.returncode, 0, rejudge.stdout + rejudge.stderr)

            # 再次执行单模型汇总出榜：无需重跑客观探针，立即读取最新盲评并重排总榜！
            fin2 = subprocess.run(
                [sys.executable, str(ROOT / "src" / "scoring" / "finalize.py"),
                 "--model", "alpha",
                 "--runs-dir", str(runs_dir), "--blind-maps-dir", str(maps_dir),
                 "--review-log", str(review_log_path), "--leaderboard-path", str(scores_md),
                 "--verdicts-dir", str(verdicts_dir), "--objective-cache-dir", str(cache_dir),
                 "--runs-log", str(runs_log_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(fin2.returncode, 0, fin2.stdout + fin2.stderr)

            v_alpha2 = json.loads((verdicts_dir / "alpha.json").read_text(encoding="utf-8"))
            self.assertEqual(v_alpha2["summary"]["objective_cache_hits"], 2)
            self.assertEqual(v_alpha2["runs"][0]["objective_scored_at"], "2029-01-01T00:00:00+08:00")
            self.assertAlmostEqual(v_alpha2["mean"]["total"], 80.00)
            md2 = scores_md.read_text(encoding="utf-8")
            self.assertIn("| 1 | alpha | **80.00**", md2)
            self.assertIn("| 2 | beta | **79.00**", md2)
            self.assertEqual(md2.count("### 最终成绩 · alpha"), 1, "单模型重汇总不得重复追加段落")


if __name__ == "__main__":
    unittest.main()
