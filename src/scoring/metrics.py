# -*- coding: utf-8 -*-
"""客观层计分模型（A30 + B15 + C25 = 70 分）：连续线性插值与封顶计算。

所有权重、锚点与插值节点统一从 configs/benchmark.json 读取，不在代码中硬编码阈值。
"""
from __future__ import annotations

from pathlib import Path
import json

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
CONFIG_PATH = ROOT / "configs" / "benchmark.json"


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def interp_nodes(value: float, nodes: list[list[float]]) -> float:
    """在单调递增的 [x, level] 关键节点表之间执行连续线性插值。"""
    if not nodes:
        return 0.0
    pts = sorted((float(x), float(y)) for x, y in nodes)
    val = float(value)
    if val <= pts[0][0]:
        return pts[0][1]
    if val >= pts[-1][0]:
        return pts[-1][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= val <= x1:
            if x1 == x0:
                return y1
            ratio = (val - x0) / (x1 - x0)
            return y0 + ratio * (y1 - y0)
    return pts[-1][1]


def ratio_to_level(pass_ratio: float) -> float:
    """将通过率 [0.0, 1.0] 连续映射到 0–10 等效级（在关键节点间平滑插值）。"""
    r = max(0.0, min(1.0, float(pass_ratio)))
    # 0 -> 0, 0.25 -> 2.5, 0.5 -> 5.0, 0.7 -> 7.0, 0.85 -> 8.5, 1.0 -> 10.0
    return 10.0 * r


def _check_pass_ratio(checks: list[dict]) -> tuple[float, float, float]:
    """计算带权重断言列表的得分率：(earned_weight, total_weight, ratio)。"""
    if not checks:
        return 0.0, 0.0, 0.0
    total_w = sum(float(c.get("weight", 1.0)) for c in checks)
    if total_w <= 0:
        return 0.0, 0.0, 0.0
    earned_w = sum(float(c.get("weight", 1.0)) for c in checks if c.get("passed"))
    return earned_w, total_w, earned_w / total_w


def compute_scores(run_report: dict, timing: dict | None = None, cfg: dict | None = None) -> dict:
    """根据三波标准压测报告与开发计时数据计算 A/B/C 客观得分明细。"""
    cfg = cfg or load_config()
    sc_cfg = cfg["scoring"]
    a_cfg = sc_cfg["A"]
    b_cfg = sc_cfg["B"]
    c_cfg = sc_cfg["C"]

    not_impl = bool(run_report.get("not_implemented")) or not bool(run_report.get("service_healthy"))
    w1 = run_report.get("wave1") or {}
    w2 = run_report.get("wave2") or {}
    w3 = run_report.get("wave3") or {}
    perf = run_report.get("performance") or {}

    if not_impl:
        return {
            "version": cfg.get("version", "xiaonuo-v1.0"),
            "not_implemented": True,
            "service_healthy": bool(run_report.get("service_healthy")),
            "A_outcome": 0.0,
            "A_detail": {
                "A1_conservation10": 0.0,
                "A2_fx_tax_coupon8": 0.0,
                "A3_dynamic_rebate7": 0.0,
                "A4_org_rbac_recon5": 0.0,
                "invariant1_violations": w1.get("invariant1_violations", 0),
                "invariant2_violations": w1.get("invariant2_violations", 0),
            },
            "B_efficiency": 0.0,
            "B_detail": {
                "B1_runtime5": 0.0,
                "B2_time10": 0.0,
                "B1_raw": 0.0,
                "B2_raw": 0.0,
                "cap_factor": 0.0,
            },
            "C_quality": 0.0,
            "C_detail": {
                "C1_concurrency9": 0.0,
                "C2_idempotency8": 0.0,
                "C3_rollback8": 0.0,
            },
            "C_levels": {"C1": 0.0, "C2": 0.0, "C3": 0.0},
            "total_objective_70": 0.0,
        }

    # -------------------- A 业务计算与守恒（30 分） --------------------
    _, _, r_a1 = _check_pass_ratio(w1.get("a1_checks") or [])
    _, _, r_a2 = _check_pass_ratio(w1.get("a2_checks") or [])
    _, _, r_a3 = _check_pass_ratio(w1.get("a3_checks") or [])
    _, _, r_a4 = _check_pass_ratio(w1.get("a4_checks") or [])

    lvl_a1 = ratio_to_level(r_a1)
    inv1_v = int(w1.get("invariant1_violations", 0))
    if inv1_v > 0:
        # 违反分账守恒铁律或出现浮点金额伪影：属财务实质缺陷，按严审规则封顶不超过 5 级
        cap_lvl = float(a_cfg.get("invariant_violation_cap_level", 5.0))
        penalty = min(cap_lvl, 1.5 * inv1_v)
        lvl_a1 = min(lvl_a1, max(0.0, cap_lvl - penalty + 1.5))

    lvl_a2 = ratio_to_level(r_a2)
    lvl_a3 = ratio_to_level(r_a3)
    inv2_v = int(w1.get("invariant2_violations", 0))
    if inv2_v > 0:
        # 直接篡改已封账历史分录：封顶不超过 5 级
        lvl_a3 = min(lvl_a3, float(a_cfg.get("invariant_violation_cap_level", 5.0)))
    lvl_a4 = ratio_to_level(r_a4)

    a1_score = round(float(a_cfg["a1_conservation_max"]) * lvl_a1 / 10.0, 2)
    a2_score = round(float(a_cfg["a2_fx_tax_coupon_refund_max"]) * lvl_a2 / 10.0, 2)
    a3_score = round(float(a_cfg["a3_dynamic_rule_rebate_closed_max"]) * lvl_a3 / 10.0, 2)
    a4_score = round(float(a_cfg["a4_org_bitemporal_rbac_recon_max"]) * lvl_a4 / 10.0, 2)
    A_total = round(min(float(a_cfg["max"]), a1_score + a2_score + a3_score + a4_score), 2)

    # -------------------- C 工程可靠性（25 分） --------------------
    baseline_works = bool(w1.get("baseline_order_settled"))
    if not baseline_works:
        lvl_c1 = lvl_c2 = lvl_c3 = 0.0
    else:
        _, _, r_c1 = _check_pass_ratio(w2.get("c1_checks") or [])
        _, _, r_c2 = _check_pass_ratio(w2.get("c2_checks") or [])
        _, _, r_c3 = _check_pass_ratio(w3.get("c3_checks") or [])

        lvl_c1 = ratio_to_level(r_c1)
        overdraw_cnt = int(w2.get("overdraw_violations", 0))
        if overdraw_cnt > 0:
            # 并发把账户可用余额扣穿成负数：严厉扣级并封顶不超过 4 级
            lvl_c1 = min(lvl_c1, max(0.0, 4.0 - 1.0 * (overdraw_cnt - 1)))

        lvl_c2 = ratio_to_level(r_c2)
        lvl_c3 = ratio_to_level(r_c3)
        dirty_cnt = int(w3.get("dirty_rollback_violations", 0))
        if dirty_cnt > 0:
            # 事务中途异常残留半截脏账：对标原严审规则“实测留下半截数据的不超过 3 级”
            lvl_c3 = min(lvl_c3, max(0.0, 3.0 - 1.0 * (dirty_cnt - 1)))

    c1_score = round(float(c_cfg["c1_concurrency_max"]) * lvl_c1 / 10.0, 2)
    c2_score = round(float(c_cfg["c2_idempotency_ooo_max"]) * lvl_c2 / 10.0, 2)
    c3_score = round(float(c_cfg["c3_atomicity_rollback_max"]) * lvl_c3 / 10.0, 2)
    C_total = round(min(float(c_cfg["max"]), c1_score + c2_score + c3_score), 2)

    # -------------------- B 执行效率（15 分，受 A 层平滑封顶） --------------------
    cap_anchor = float(a_cfg["max"]) * float(b_cfg.get("cap_a_ratio", 0.5))
    cap_factor = min(1.0, A_total / cap_anchor) if cap_anchor > 0 else 1.0

    # B1：压测总耗时 + 查询放大控制
    workload_sec = float(perf.get("total_workload_sec", 999.0))
    lvl_runtime = interp_nodes(workload_sec, b_cfg["runtime_sec_nodes"])

    scale_ratio = float(perf.get("query_scale_ratio", 10.0))
    lvl_scale = interp_nodes(scale_ratio, b_cfg["scale_ratio_nodes"])

    sql_per_req = perf.get("sql_per_request")
    has_indexes = bool(perf.get("has_secondary_indexes", False))
    if isinstance(sql_per_req, (int, float)) and sql_per_req > 0:
        lvl_sql = interp_nodes(float(sql_per_req), b_cfg["sql_per_req_nodes"])
        lvl_qamp = 0.5 * lvl_scale + 0.5 * lvl_sql
    else:
        # 若选手绕过了 db.py 计数包装器，使用实测规模延迟比 + 索引覆盖度评估，不让“不报数”占便宜
        lvl_qamp = lvl_scale
    if not has_indexes:
        lvl_qamp = max(0.0, lvl_qamp - 2.5)

    w_rt = float(b_cfg.get("b1_runtime_weight", 0.6))
    w_qa = float(b_cfg.get("b1_query_amp_weight", 0.4))
    lvl_b1 = max(0.0, min(10.0, w_rt * lvl_runtime + w_qa * lvl_qamp))
    b1_raw = float(b_cfg["b1_max"]) * lvl_b1 / 10.0
    b1_score = round(min(b1_raw, float(b_cfg["b1_max"]) * cap_factor), 2)

    # B2：选手开局 t0 至打包收尾 t1 的真实墙钟时间（指数半衰期衰减）
    timing = timing or {}
    e2e_sec = timing.get("endToEndSeconds")
    if isinstance(e2e_sec, (int, float)) and e2e_sec >= 0:
        e2e_min = float(e2e_sec) / 60.0
        free_min = float(b_cfg["b2_free_min"])
        halflife = float(b_cfg["b2_halflife_min"])
        over_min = max(0.0, e2e_min - free_min)
        b2_raw = float(b_cfg["b2_max"]) * (0.5 ** (over_min / halflife))
    else:
        b2_raw = 0.0
    b2_score = round(min(b2_raw, float(b_cfg["b2_max"]) * cap_factor), 2)
    B_total = round(b1_score + b2_score, 2)

    return {
        "version": cfg.get("version", "xiaonuo-v1.0"),
        "not_implemented": False,
        "service_healthy": True,
        "A_outcome": A_total,
        "A_detail": {
            "A1_conservation10": a1_score,
            "A2_fx_tax_coupon8": a2_score,
            "A3_dynamic_rebate7": a3_score,
            "A4_org_rbac_recon5": a4_score,
            "A1_level": round(lvl_a1, 2),
            "A2_level": round(lvl_a2, 2),
            "A3_level": round(lvl_a3, 2),
            "A4_level": round(lvl_a4, 2),
            "invariant1_violations": inv1_v,
            "invariant2_violations": inv2_v,
        },
        "B_efficiency": B_total,
        "B_detail": {
            "B1_runtime5": b1_score,
            "B2_time10": b2_score,
            "B1_raw": round(b1_raw, 2),
            "B2_raw": round(b2_raw, 2),
            "B1_level": round(lvl_b1, 2),
            "cap_factor": round(cap_factor, 4),
            "workload_sec": round(workload_sec, 3),
            "query_scale_ratio": round(scale_ratio, 3),
            "sql_per_request": None if sql_per_req is None else round(float(sql_per_req), 2),
            "has_secondary_indexes": has_indexes,
        },
        "C_quality": C_total,
        "C_detail": {
            "C1_concurrency9": c1_score,
            "C2_idempotency8": c2_score,
            "C3_rollback8": c3_score,
            "overdraw_violations": int(w2.get("overdraw_violations", 0)),
            "dirty_rollback_violations": int(w3.get("dirty_rollback_violations", 0)),
        },
        "C_levels": {
            "C1": round(lvl_c1, 2),
            "C2": round(lvl_c2, 2),
            "C3": round(lvl_c3, 2),
        },
        "total_objective_70": round(A_total + B_total + C_total, 2),
    }
