# -*- coding: utf-8 -*-
"""纯函数定点数财务计算引擎（calculator.py）。

职责边界：
- 严禁使用二进制 float，全程基于 decimal.Decimal 与 ROUND_HALF_UP 定点量化；
- 负责多品类含税/价外税拆解、三方联合补贴券按行分摊与尾差闭合、超额累进分段佣金、
  分阶段取消责任裁定矩阵、多次部分退款累计轧差（100% 退满精确归零）及银行水单凑单子集搜索。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

ZERO_DEC_CURRENCIES = {"JPY", "KRW", "VND", "CLP", "ISK"}


class CalcValidationError(ValueError):
    """输入金额、比例或守恒校验不合法。"""


def default_decimals_for_currency(ccy: str) -> int:
    return 0 if (ccy or "").upper() in ZERO_DEC_CURRENCIES else 2


def parse_dec(val: Any, field_name: str = "amount") -> Decimal:
    if val is None or isinstance(val, bool) or isinstance(val, float):
        if isinstance(val, float):
            # 外部 JSON 偶尔传入整数形数值如 0，但若是浮点可转字符串解析
            val = str(val)
        else:
            raise CalcValidationError(f"非法数值字段 {field_name}: {val!r}")
    try:
        d = Decimal(str(val).strip())
    except (InvalidOperation, ValueError) as e:
        raise CalcValidationError(f"无法解析十进制字段 {field_name}={val!r}") from e
    if d.is_nan() or d.is_infinite():
        raise CalcValidationError(f"非有限数值 {field_name}={val!r}")
    return d


def q_unit(decimals: int) -> Decimal:
    return Decimal("1") if decimals <= 0 else (Decimal(10) ** (-decimals))


def r_ccy(val: Decimal, decimals: int) -> Decimal:
    res = val.quantize(q_unit(decimals), rounding=ROUND_HALF_UP)
    return Decimal("0").quantize(q_unit(decimals)) if res == Decimal("0") else res


def fmt_ccy(val: Decimal, decimals: int) -> str:
    q = r_ccy(val, decimals)
    return f"{q:.{decimals}f}"


def allocate_proportional(total: Decimal, weights: list[Decimal], decimals: int) -> list[Decimal]:
    """按正权重比例分摊定点数金额，最后一笔非零权重闭合畸零尾差，确保和严格等于 total。"""
    n = len(weights)
    if n == 0:
        return []
    total_q = r_ccy(total, decimals)
    if total_q == Decimal("0"):
        return [r_ccy(Decimal("0"), decimals) for _ in range(n)]
    w_sum = sum(weights, Decimal("0"))
    if w_sum <= Decimal("0"):
        raise CalcValidationError("分摊权重之和必须大于 0")

    out = [r_ccy(Decimal("0"), decimals) for _ in range(n)]
    last_pos_idx = max(i for i, w in enumerate(weights) if w > Decimal("0"))
    allocated = Decimal("0")
    for i, w in enumerate(weights):
        if w <= Decimal("0"):
            continue
        if i == last_pos_idx:
            out[i] = r_ccy(total_q - allocated, decimals)
        else:
            share = r_ccy((total_q * w) / w_sum, decimals)
            out[i] = share
            allocated += share
    return out


def compute_progressive_commission(
    prior_gmv: Decimal,
    delta_gmv: Decimal,
    tiers: list[dict],
    decimals: int,
    progressive: bool = True,
) -> tuple[Decimal, Decimal]:
    """计算超额累进分段抽成（或兼容单档模式），返回 (platform_comm, agent_comm)。"""
    if delta_gmv <= Decimal("0") or not tiers:
        z = r_ccy(Decimal("0"), decimals)
        return z, z

    norm_tiers = []
    for t in tiers:
        lo = parse_dec(t.get("min_gmv", "0"), "min_gmv")
        hi_raw = t.get("max_gmv")
        hi = parse_dec(hi_raw, "max_gmv") if hi_raw is not None else None
        p_rate = parse_dec(t.get("platform_rate", "0"), "platform_rate")
        a_rate = parse_dec(t.get("agent_rate", "0"), "agent_rate")
        norm_tiers.append((lo, hi, p_rate, a_rate))
    norm_tiers.sort(key=lambda x: x[0])

    if not progressive:
        cum = prior_gmv + delta_gmv
        chosen = norm_tiers[-1]
        for lo, hi, pr, ar in norm_tiers:
            if cum >= lo and (hi is None or cum < hi):
                chosen = (lo, hi, pr, ar)
                break
        return r_ccy(delta_gmv * chosen[2], decimals), r_ccy(delta_gmv * chosen[3], decimals)

    start = max(Decimal("0"), prior_gmv)
    end = start + delta_gmv
    plat_raw = Decimal("0")
    agent_raw = Decimal("0")
    for lo, hi, pr, ar in norm_tiers:
        seg_lo = max(start, lo)
        seg_hi = end if hi is None else min(end, hi)
        if seg_hi > seg_lo:
            span = seg_hi - seg_lo
            plat_raw += span * pr
            agent_raw += span * ar
    return r_ccy(plat_raw, decimals), r_ccy(agent_raw, decimals)


def prepare_order_pricing(
    lines: list[dict],
    resolved_coupons: list[dict],
    delivery_pricing: dict,
    tax_charged_raw: Any,
    customer_paid_raw: Any,
    fx_rate: Decimal,
    rule: dict,
) -> dict:
    """校验原币顾客实付守恒并折算生成结算币种下的逐行税基、补贴结构与配送定价。"""
    decimals = int(rule["currency_decimals"])
    tax_mode = str(rule["tax_mode"]).upper()
    default_tax_rate = parse_dec(rule.get("default_tax_rate", "0"), "default_tax_rate")
    cat_rates = {str(k).upper(): parse_dec(v, f"tax_rate[{k}]") for k, v in (rule.get("category_tax_rates") or {}).items()}
    ext_cfg = rule.get("ext_config") or {}
    comm_base_mode = str(ext_cfg.get("commission_base_mode") or "NET_AFTER_MERCHANT_COUPON").upper()

    if not lines:
        raise CalcValidationError("订单商品行 lines 不能为空")
    if fx_rate <= Decimal("0"):
        raise CalcValidationError("fx_rate 必须大于 0")

    # 1) 解析各商品行原币金额并折算结算币种
    parsed_lines = []
    seen_line_ids = set()
    for idx, ln in enumerate(lines):
        lid = str(ln.get("line_id") or f"L{idx + 1}").strip()
        if lid in seen_line_ids:
            raise CalcValidationError(f"重复的 line_id: {lid}")
        seen_line_ids.add(lid)
        cat = str(ln.get("category") or "DEFAULT").strip().upper()
        uprice = parse_dec(ln.get("unit_price"), "unit_price")
        qty = int(ln.get("qty") or 0)
        if uprice < Decimal("0") or qty <= 0:
            raise CalcValidationError("商品单价不可为负且数量必须大于 0")
        gross_ord = uprice * Decimal(qty)
        gross_settle = r_ccy(gross_ord * fx_rate, decimals)
        t_rate = cat_rates.get(cat, default_tax_rate)
        parsed_lines.append({
            "line_id": lid,
            "sku": str(ln.get("sku") or ""),
            "category": cat,
            "tax_rate": t_rate,
            "gross_ord": gross_ord,
            "gross_settle": gross_settle,
            "merch_disc": r_ccy(Decimal("0"), decimals),
            "plat_disc": r_ccy(Decimal("0"), decimals),
            "agent_disc": r_ccy(Decimal("0"), decimals),
            "total_disc": r_ccy(Decimal("0"), decimals),
            "total_disc_ord": Decimal("0"),
            "merch_disc_ord": Decimal("0"),
        })

    items_gross_ord = sum((x["gross_ord"] for x in parsed_lines), Decimal("0"))

    # 2) 按券分摊至合资格商品行（原币与结算币同步分摊）
    campaign_subsidies: list[dict] = []
    for cpn in resolved_coupons:
        disc_ord = parse_dec(cpn.get("discount_amount", "0"), "discount_amount")
        if disc_ord < Decimal("0"):
            raise CalcValidationError("优惠券金额不可为负")
        if disc_ord == Decimal("0"):
            continue
        p_ratio = parse_dec(cpn.get("platform_ratio", "0"), "platform_ratio")
        a_ratio = parse_dec(cpn.get("agent_ratio", "0"), "agent_ratio")
        m_ratio = parse_dec(cpn.get("merchant_ratio", "0"), "merchant_ratio")
        if p_ratio < 0 or a_ratio < 0 or m_ratio < 0 or abs((p_ratio + a_ratio + m_ratio) - Decimal("1")) > Decimal("0.0001"):
            raise CalcValidationError("优惠券三方出资比例之和必须等于 1")

        allowed_cats = {str(c).upper() for c in (cpn.get("allowed_categories") or []) if c}
        min_ord_amt = parse_dec(cpn.get("min_order_amount", "0"), "min_order_amount")
        eligible_gross_ord = sum(
            (x["gross_ord"] for x in parsed_lines if (not allowed_cats or x["category"] in allowed_cats)),
            Decimal("0"),
        )
        if items_gross_ord < min_ord_amt or eligible_gross_ord <= Decimal("0"):
            raise CalcValidationError("订单金额或品类不满足优惠券门槛")
        rem_eligible_ord = sum(
            ((x["gross_ord"] - x["total_disc_ord"]) for x in parsed_lines if (not allowed_cats or x["category"] in allowed_cats)),
            Decimal("0"),
        )
        if disc_ord > rem_eligible_ord:
            raise CalcValidationError("优惠券抵扣额超过合资格商品剩余可抵扣金额")

        disc_settle = r_ccy(disc_ord * fx_rate, decimals)
        plat_tot_s = r_ccy(disc_settle * p_ratio, decimals)
        agent_tot_s = r_ccy(disc_settle * a_ratio, decimals)
        merch_tot_s = r_ccy(disc_settle - plat_tot_s - agent_tot_s, decimals)

        weights_s = [
            max(Decimal("0"), x["gross_settle"] - x["total_disc"]) if (not allowed_cats or x["category"] in allowed_cats) else Decimal("0")
            for x in parsed_lines
        ]
        line_p_shares = allocate_proportional(plat_tot_s, weights_s, decimals)
        line_a_shares = allocate_proportional(agent_tot_s, weights_s, decimals)
        line_m_shares = allocate_proportional(merch_tot_s, weights_s, decimals)

        weights_ord = [
            max(Decimal("0"), x["gross_ord"] - x["total_disc_ord"]) if (not allowed_cats or x["category"] in allowed_cats) else Decimal("0")
            for x in parsed_lines
        ]
        w_ord_sum = sum(weights_ord, Decimal("0"))
        for i, x in enumerate(parsed_lines):
            x["plat_disc"] = r_ccy(x["plat_disc"] + line_p_shares[i], decimals)
            x["agent_disc"] = r_ccy(x["agent_disc"] + line_a_shares[i], decimals)
            x["merch_disc"] = r_ccy(x["merch_disc"] + line_m_shares[i], decimals)
            x["total_disc"] = r_ccy(x["plat_disc"] + x["agent_disc"] + x["merch_disc"], decimals)
            if weights_ord[i] > 0 and w_ord_sum > 0:
                d_o = (disc_ord * weights_ord[i]) / w_ord_sum
                x["total_disc_ord"] += d_o
                x["merch_disc_ord"] += d_o * m_ratio

        if cpn.get("campaign_id"):
            campaign_subsidies.append({
                "campaign_id": str(cpn["campaign_id"]),
                "coupon_id": cpn.get("coupon_id"),
                "subsidy_amount": fmt_ccy(plat_tot_s + agent_tot_s, decimals),
            })

    # 3) 配送费解析与原币顾客实付金额校验
    cust_deliv_ord = parse_dec(delivery_pricing.get("customer_delivery_fee", "0"), "customer_delivery_fee")
    rider_base_ord = parse_dec(delivery_pricing.get("rider_base_fee", "0"), "rider_base_fee")
    dist_ord = parse_dec(delivery_pricing.get("distance_surcharge", "0"), "distance_surcharge")
    weath_ord = parse_dec(delivery_pricing.get("weather_surcharge", "0"), "weather_surcharge")
    night_ord = parse_dec(delivery_pricing.get("night_surcharge", "0"), "night_surcharge")
    if any(v < Decimal("0") for v in (cust_deliv_ord, rider_base_ord, dist_ord, weath_ord, night_ord)):
        raise CalcValidationError("配送费用各分项不可为负")

    customer_paid_ord = parse_dec(customer_paid_raw, "customer_paid")
    ord_ccy_dec = decimals if fx_rate == Decimal("1") else 2
    total_disc_ord_sum = sum((parse_dec(c.get("discount_amount", "0")) for c in resolved_coupons), Decimal("0"))

    if tax_mode == "INCLUSIVE":
        expected_paid_ord = (items_gross_ord - total_disc_ord_sum) + cust_deliv_ord
        if abs(customer_paid_ord - expected_paid_ord) > q_unit(ord_ccy_dec):
            raise CalcValidationError(
                f"INCLUSIVE 模式下 customer_paid ({customer_paid_ord}) 与预期应收 ({expected_paid_ord}) 不一致"
            )
    elif tax_mode == "EXCLUSIVE":
        if tax_charged_raw is not None:
            tax_ord_est = parse_dec(tax_charged_raw, "tax_charged")
            if tax_ord_est < Decimal("0"):
                raise CalcValidationError("tax_charged 不可为负")
        else:
            tax_ord_est = sum(
                (r_ccy((x["gross_ord"] - x["merch_disc_ord"]) * x["tax_rate"], ord_ccy_dec) for x in parsed_lines),
                Decimal("0"),
            )
        expected_paid_ord = (items_gross_ord - total_disc_ord_sum) + tax_ord_est + cust_deliv_ord
        if abs(customer_paid_ord - expected_paid_ord) > (q_unit(ord_ccy_dec) * Decimal("2")):
            raise CalcValidationError(
                f"EXCLUSIVE 模式下 customer_paid ({customer_paid_ord}) 与预期应收 ({expected_paid_ord}) 不一致"
            )
    else:
        raise CalcValidationError(f"未知 tax_mode: {tax_mode}")

    # 4) 在结算币种下计算每行的不含税净额、税款与抽成基数，并对齐折算后的 customer_paid_settle
    cust_deliv_s = r_ccy(cust_deliv_ord * fx_rate, decimals)
    rider_base_s = r_ccy(rider_base_ord * fx_rate, decimals)
    surcharges_s = r_ccy((dist_ord + weath_ord + night_ord) * fx_rate, decimals)
    customer_paid_s = r_ccy(customer_paid_ord * fx_rate, decimals)

    ext_tax_s = r_ccy(parse_dec(tax_charged_raw, "tax_charged") * fx_rate, decimals) if tax_charged_raw is not None else None

    for x in parsed_lines:
        consideration = r_ccy(x["gross_settle"] - x["merch_disc"], decimals)
        x["consideration"] = consideration
        if tax_mode == "INCLUSIVE":
            ex_tax = r_ccy(consideration / (Decimal("1") + x["tax_rate"]), decimals)
            tax_amt = r_ccy(consideration - ex_tax, decimals)
            gross_ex = r_ccy(x["gross_settle"] / (Decimal("1") + x["tax_rate"]), decimals)
        else:
            ex_tax = consideration
            tax_amt = r_ccy(consideration * x["tax_rate"], decimals)
            gross_ex = x["gross_settle"]
        x["ex_tax"] = ex_tax
        x["tax"] = tax_amt
        x["comm_base"] = gross_ex if comm_base_mode == "GROSS_EX_TAX" else ex_tax

    if ext_tax_s is not None:
        weights = [max(Decimal("0"), x["consideration"] * x["tax_rate"]) for x in parsed_lines]
        if sum(weights, Decimal("0")) <= Decimal("0"):
            weights = [max(Decimal("1"), x["consideration"]) for _ in parsed_lines]
        alloc_taxes = allocate_proportional(ext_tax_s, weights, decimals)
        for i, x in enumerate(parsed_lines):
            x["tax"] = alloc_taxes[i]
            if tax_mode == "INCLUSIVE":
                x["ex_tax"] = r_ccy(x["consideration"] - x["tax"], decimals)
                if comm_base_mode != "GROSS_EX_TAX":
                    x["comm_base"] = x["ex_tax"]

    # 校准跨币种逐行取整与整单折算可能产生的 ±1 最小货币单位尾差
    computed_cust_s = sum(
        (x["ex_tax"] + x["tax"] - x["plat_disc"] - x["agent_disc"] for x in parsed_lines),
        Decimal("0"),
    ) + cust_deliv_s
    fx_gap = r_ccy(customer_paid_s - computed_cust_s, decimals)
    if fx_gap != Decimal("0"):
        parsed_lines[-1]["ex_tax"] = r_ccy(parsed_lines[-1]["ex_tax"] + fx_gap, decimals)
        parsed_lines[-1]["consideration"] = r_ccy(parsed_lines[-1]["consideration"] + fx_gap, decimals)
        parsed_lines[-1]["gross_settle"] = r_ccy(parsed_lines[-1]["gross_settle"] + fx_gap, decimals)
        if comm_base_mode != "GROSS_EX_TAX":
            parsed_lines[-1]["comm_base"] = parsed_lines[-1]["ex_tax"]

    tax_breakdown: dict[str, Decimal] = {}
    for x in parsed_lines:
        tax_breakdown[x["category"]] = r_ccy(tax_breakdown.get(x["category"], Decimal("0")) + x["tax"], decimals)

    line_states = []
    for x in parsed_lines:
        cust_item_cash = r_ccy(x["ex_tax"] + x["tax"] - x["plat_disc"] - x["agent_disc"], decimals)
        line_states.append({
            "line_id": x["line_id"],
            "category": x["category"],
            "tax_rate": str(x["tax_rate"]),
            "gross_settle": fmt_ccy(x["gross_settle"], decimals),
            "ex_tax": fmt_ccy(x["ex_tax"], decimals),
            "tax": fmt_ccy(x["tax"], decimals),
            "comm_base": fmt_ccy(x["comm_base"], decimals),
            "merch_disc": fmt_ccy(x["merch_disc"], decimals),
            "plat_disc": fmt_ccy(x["plat_disc"], decimals),
            "agent_disc": fmt_ccy(x["agent_disc"], decimals),
            "cust_item_cash": fmt_ccy(cust_item_cash, decimals),
            "max_item_refund": fmt_ccy(
                cust_item_cash if tax_mode == "INCLUSIVE" else r_ccy(x["ex_tax"] - x["plat_disc"] - x["agent_disc"], decimals),
                decimals,
            ),
        })

    return {
        "decimals": decimals,
        "tax_mode": tax_mode,
        "customer_paid_settle": fmt_ccy(customer_paid_s, decimals),
        "customer_delivery_settle": fmt_ccy(cust_deliv_s, decimals),
        "rider_base_settle": fmt_ccy(rider_base_s, decimals),
        "rider_surcharges_settle": fmt_ccy(surcharges_s, decimals),
        "tax_breakdown": {k: fmt_ccy(v, decimals) for k, v in tax_breakdown.items()},
        "lines": line_states,
        "campaign_subsidies": campaign_subsidies,
    }


def compute_completion_splits(
    pricing_detail: dict,
    rider_tier: str,
    prior_monthly_gmv: Decimal,
    commission_tiers: list[dict],
    ext_config: dict,
    progressive: bool = True,
) -> dict:
    """计算完单五方分账及每行佣金快照，严格满足五方之和 == customer_paid。"""
    dec = int(pricing_detail["decimals"])
    lines = pricing_detail["lines"]

    ex_tax_sum = sum((Decimal(x["ex_tax"]) for x in lines), Decimal("0"))
    tax_sum = sum((Decimal(x["tax"]) for x in lines), Decimal("0"))
    comm_base_sum = sum((Decimal(x["comm_base"]) for x in lines), Decimal("0"))
    plat_disc_sum = sum((Decimal(x["plat_disc"]) for x in lines), Decimal("0"))
    agent_disc_sum = sum((Decimal(x["agent_disc"]) for x in lines), Decimal("0"))

    plat_comm, agent_comm = compute_progressive_commission(
        prior_monthly_gmv, comm_base_sum, commission_tiers, dec, progressive=progressive
    )

    weights = [max(Decimal("0"), Decimal(x["comm_base"])) for x in lines]
    if sum(weights, Decimal("0")) <= Decimal("0"):
        weights = [Decimal("1") for _ in lines]
    line_p_comms = allocate_proportional(plat_comm, weights, dec)
    line_a_comms = allocate_proportional(agent_comm, weights, dec)

    enriched_lines = []
    for i, x in enumerate(lines):
        cp = dict(x)
        cp["plat_comm"] = fmt_ccy(line_p_comms[i], dec)
        cp["agent_comm"] = fmt_ccy(line_a_comms[i], dec)
        cp["refunded_item_cum"] = fmt_ccy(Decimal("0"), dec)
        cp["rev_ex_tax_cum"] = fmt_ccy(Decimal("0"), dec)
        cp["rev_tax_cum"] = fmt_ccy(Decimal("0"), dec)
        cp["rev_plat_comm_cum"] = fmt_ccy(Decimal("0"), dec)
        cp["rev_agent_comm_cum"] = fmt_ccy(Decimal("0"), dec)
        cp["rec_plat_disc_cum"] = fmt_ccy(Decimal("0"), dec)
        cp["rec_agent_disc_cum"] = fmt_ccy(Decimal("0"), dec)
        enriched_lines.append(cp)

    rider_base = Decimal(pricing_detail["rider_base_settle"])
    rider_surch = Decimal(pricing_detail["rider_surcharges_settle"])
    gold_rate = parse_dec((ext_config or {}).get("gold_rider_bonus_rate", "0.10"), "gold_rider_bonus_rate")
    gold_bonus = r_ccy(rider_base * gold_rate, dec) if str(rider_tier).upper() == "GOLD" else r_ccy(Decimal("0"), dec)
    rider_net = r_ccy(rider_base + rider_surch + gold_bonus, dec)

    cust_deliv = Decimal(pricing_detail["customer_delivery_settle"])
    cust_paid = Decimal(pricing_detail["customer_paid_settle"])

    merchant_net = r_ccy(ex_tax_sum - plat_comm - agent_comm, dec)
    platform_net = r_ccy(plat_comm - plat_disc_sum + (cust_deliv - rider_net), dec)
    agent_net = r_ccy(agent_comm - agent_disc_sum, dec)

    # 守恒断言保护
    residual = r_ccy(cust_paid - (merchant_net + platform_net + agent_net + rider_net + tax_sum), dec)
    if residual != Decimal("0"):
        merchant_net = r_ccy(merchant_net + residual, dec)

    updated_detail = dict(pricing_detail)
    updated_detail["lines"] = enriched_lines
    updated_detail["settled_summary"] = {
        "effective_ex_tax_gmv": fmt_ccy(comm_base_sum, dec),
        "plat_comm": fmt_ccy(plat_comm, dec),
        "agent_comm": fmt_ccy(agent_comm, dec),
        "rider_net": fmt_ccy(rider_net, dec),
        "cust_deliv": fmt_ccy(cust_deliv, dec),
        "refunded_deliv_cum": fmt_ccy(Decimal("0"), dec),
        "rev_rider_deliv_cum": fmt_ccy(Decimal("0"), dec),
        "rev_plat_deliv_cum": fmt_ccy(Decimal("0"), dec),
        "refunded_total_cash_cum": fmt_ccy(Decimal("0"), dec),
    }

    return {
        "splits": {
            "customer_paid": fmt_ccy(cust_paid, dec),
            "merchant_net": fmt_ccy(merchant_net, dec),
            "platform_net": fmt_ccy(platform_net, dec),
            "agent_net": fmt_ccy(agent_net, dec),
            "rider_net": fmt_ccy(rider_net, dec),
            "tax_amount": fmt_ccy(tax_sum, dec),
        },
        "detail": updated_detail,
    }


def compute_cancellation_splits(
    pricing_detail: dict,
    stage: str,
    fault_party: str,
    rider_tier: str,
    prior_monthly_gmv: Decimal,
    commission_tiers: list[dict],
    ext_config: dict,
    progressive: bool = True,
) -> dict:
    """按分阶段取消责任矩阵计算餐损留存与骑手空跑赔付。"""
    dec = int(pricing_detail["decimals"])
    stage_u = str(stage or "").upper()
    fault_u = str(fault_party or "").upper()
    if stage_u not in ("BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"):
        raise CalcValidationError(f"非法取消阶段 stage={stage!r}")
    if fault_u not in ("CUSTOMER", "MERCHANT", "PLATFORM"):
        raise CalcValidationError(f"非法责任方 fault_party={fault_party!r}")

    z = fmt_ccy(Decimal("0"), dec)
    zero_tax_bd = {k: z for k in (pricing_detail.get("tax_breakdown") or {})}

    # 1) 接单前取消或平台原因取消：全额无责退回，五方净额全 0，退回优惠券与活动补贴
    if stage_u == "BEFORE_ACCEPT" or fault_u == "PLATFORM":
        return {
            "splits": {
                "customer_paid": z,
                "merchant_net": z,
                "platform_net": z,
                "agent_net": z,
                "rider_net": z,
                "tax_amount": z,
            },
            "effective_gmv": Decimal("0"),
            "plat_comm": Decimal("0"),
            "agent_comm": Decimal("0"),
            "release_coupons": True,
            "retained_subsidy_ratio": Decimal("0"),
            "tax_breakdown": zero_tax_bd,
        }

    # 2) 商家违约取消：顾客全退（实付 0）；若骑手已取餐，商家赔付骑手基础配送费
    if fault_u == "MERCHANT":
        if stage_u == "RIDER_PICKED_UP":
            r_base = Decimal(pricing_detail["rider_base_settle"])
            return {
                "splits": {
                    "customer_paid": z,
                    "merchant_net": fmt_ccy(-r_base, dec),
                    "platform_net": z,
                    "agent_net": z,
                    "rider_net": fmt_ccy(r_base, dec),
                    "tax_amount": z,
                },
                "effective_gmv": Decimal("0"),
                "plat_comm": Decimal("0"),
                "agent_comm": Decimal("0"),
                "release_coupons": True,
                "retained_subsidy_ratio": Decimal("0"),
                "tax_breakdown": zero_tax_bd,
            }
        return {
            "splits": {
                "customer_paid": z,
                "merchant_net": z,
                "platform_net": z,
                "agent_net": z,
                "rider_net": z,
                "tax_amount": z,
            },
            "effective_gmv": Decimal("0"),
            "plat_comm": Decimal("0"),
            "agent_comm": Decimal("0"),
            "release_coupons": True,
            "retained_subsidy_ratio": Decimal("0"),
            "tax_breakdown": zero_tax_bd,
        }

    # 3) 顾客违约取消（PREPARING 扣留商品 30%；RIDER_PICKED_UP 扣留商品 50% + 配送费 100%）
    ratio = Decimal("0.30") if stage_u == "PREPARING" else Decimal("0.50")
    lines = pricing_detail["lines"]

    orig_item_cust_sum = sum((Decimal(x["cust_item_cash"]) for x in lines), Decimal("0"))
    retained_item_cust = r_ccy(orig_item_cust_sum * ratio, dec)

    ex_tax_ret = Decimal("0")
    comm_base_ret = Decimal("0")
    plat_disc_ret = Decimal("0")
    agent_disc_ret = Decimal("0")
    tax_bd_ret: dict[str, Decimal] = {}

    for x in lines:
        lt = r_ccy(Decimal(x["tax"]) * ratio, dec)
        lp = r_ccy(Decimal(x["plat_disc"]) * ratio, dec)
        la = r_ccy(Decimal(x["agent_disc"]) * ratio, dec)
        le = r_ccy(Decimal(x["ex_tax"]) * ratio, dec)
        lc = r_ccy(Decimal(x["comm_base"]) * ratio, dec)
        ex_tax_ret += le
        comm_base_ret += lc
        plat_disc_ret += lp
        agent_disc_ret += la
        tax_bd_ret[x["category"]] = r_ccy(tax_bd_ret.get(x["category"], Decimal("0")) + lt, dec)

    tax_ret = sum(tax_bd_ret.values(), Decimal("0"))
    # 闭合比例缩放产生的 1 分钱尾差，确保 ex_tax_ret + tax_ret - plat_disc_ret - agent_disc_ret == retained_item_cust
    gap = r_ccy(retained_item_cust - (ex_tax_ret + tax_ret - plat_disc_ret - agent_disc_ret), dec)
    if gap != Decimal("0"):
        ex_tax_ret = r_ccy(ex_tax_ret + gap, dec)
        comm_base_ret = r_ccy(comm_base_ret + gap, dec)

    plat_comm, agent_comm = compute_progressive_commission(
        prior_monthly_gmv, comm_base_ret, commission_tiers, dec, progressive=progressive
    )

    if stage_u == "RIDER_PICKED_UP":
        cust_deliv = Decimal(pricing_detail["customer_delivery_settle"])
        rider_base = Decimal(pricing_detail["rider_base_settle"])
        rider_surch = Decimal(pricing_detail["rider_surcharges_settle"])
        gold_rate = parse_dec((ext_config or {}).get("gold_rider_bonus_rate", "0.10"), "gold_rider_bonus_rate")
        gold_bonus = r_ccy(rider_base * gold_rate, dec) if str(rider_tier).upper() == "GOLD" else r_ccy(Decimal("0"), dec)
        rider_net = r_ccy(rider_base + rider_surch + gold_bonus, dec)
    else:
        cust_deliv = Decimal("0")
        rider_net = Decimal("0")

    cust_paid_ret = r_ccy(retained_item_cust + cust_deliv, dec)
    merchant_net = r_ccy(ex_tax_ret - plat_comm - agent_comm, dec)
    platform_net = r_ccy(plat_comm - plat_disc_ret + (cust_deliv - rider_net), dec)
    agent_net = r_ccy(agent_comm - agent_disc_ret, dec)

    res_gap = r_ccy(cust_paid_ret - (merchant_net + platform_net + agent_net + rider_net + tax_ret), dec)
    if res_gap != Decimal("0"):
        merchant_net = r_ccy(merchant_net + res_gap, dec)

    return {
        "splits": {
            "customer_paid": fmt_ccy(cust_paid_ret, dec),
            "merchant_net": fmt_ccy(merchant_net, dec),
            "platform_net": fmt_ccy(platform_net, dec),
            "agent_net": fmt_ccy(agent_net, dec),
            "rider_net": fmt_ccy(rider_net, dec),
            "tax_amount": fmt_ccy(tax_ret, dec),
        },
        "effective_gmv": comm_base_ret,
        "plat_comm": plat_comm,
        "agent_comm": agent_comm,
        "release_coupons": False,
        "retained_subsidy_ratio": ratio,
        "tax_breakdown": {k: fmt_ccy(v, dec) for k, v in tax_bd_ret.items()},
    }


def compute_partial_refund_deltas(calc_detail: dict, refund_payload: dict, fx_rate: Decimal) -> tuple[dict, dict]:
    """执行多次部分售后退款累计轧差计算，返回 (ledger_deltas_dict, updated_calc_detail)。"""
    dec = int(calc_detail["decimals"])
    tax_mode = str(calc_detail["tax_mode"]).upper()
    reason = str(refund_payload.get("reason") or "FOOD_QUALITY").strip().upper()
    if reason not in ("ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL"):
        raise CalcValidationError(f"非法退款原因: {reason}")
    if fx_rate <= Decimal("0"):
        raise CalcValidationError("退款汇率必须大于 0")

    summary = dict(calc_detail["settled_summary"])
    lines = [dict(x) for x in calc_detail["lines"]]
    orig_cust_paid = Decimal(calc_detail["customer_paid_settle"])
    prev_total_ref = Decimal(summary["refunded_total_cash_cum"])

    tot_ref_raw = refund_payload.get("total_refund_to_customer")
    deliv_ref_s = r_ccy(parse_dec(refund_payload.get("refund_delivery_amount") or "0", "refund_delivery_amount") * fx_rate, dec)
    if deliv_ref_s < Decimal("0"):
        raise CalcValidationError("退还运费金额不可为负")

    # GOODWILL：平台全额承担客服关怀金，不动商品/税款/骑手/商家
    if reason == "GOODWILL":
        if tot_ref_raw is None:
            raise CalcValidationError("GOODWILL 退款须指定 total_refund_to_customer")
        tot_ref_s = r_ccy(parse_dec(tot_ref_raw, "total_refund_to_customer") * fx_rate, dec)
        if tot_ref_s <= Decimal("0") or (prev_total_ref + tot_ref_s) > orig_cust_paid:
            raise CalcValidationError("GOODWILL 退款金额非法或超过订单累计可退总额")
        summary["refunded_total_cash_cum"] = fmt_ccy(prev_total_ref + tot_ref_s, dec)
        new_detail = dict(calc_detail)
        new_detail["settled_summary"] = summary
        z = fmt_ccy(Decimal("0"), dec)
        return {
            "merchant_delta": z,
            "platform_delta": fmt_ccy(-tot_ref_s, dec),
            "agent_delta": z,
            "rider_delta": z,
            "tax_delta": z,
            "customer_cash_delta": fmt_ccy(-tot_ref_s, dec),
            "category_tax_delta": {},
            "ex_tax_reversed": Decimal("0"),
            "plat_comm_reversed": Decimal("0"),
            "agent_comm_reversed": Decimal("0"),
            "total_refund_settle": fmt_ccy(tot_ref_s, dec),
        }, new_detail

    # 非 GOODWILL：解析按行退额或整单商品退额按剩余可退额比例分摊
    line_map = {x["line_id"]: x for x in lines}
    req_line_refs = refund_payload.get("line_refunds") or []
    line_add_map: dict[str, Decimal] = {x["line_id"]: r_ccy(Decimal("0"), dec) for x in lines}

    if req_line_refs:
        for lr in req_line_refs:
            lid = str(lr.get("line_id") or "").strip()
            if lid not in line_map:
                raise CalcValidationError(f"退款指定的 line_id 不存在: {lid}")
            amt_s = r_ccy(parse_dec(lr.get("refund_amount"), "refund_amount") * fx_rate, dec)
            if amt_s < Decimal("0"):
                raise CalcValidationError("行退款金额不可为负")
            line_add_map[lid] = r_ccy(line_add_map[lid] + amt_s, dec)
    else:
        items_ref_raw = refund_payload.get("refund_items_amount")
        if items_ref_raw is not None:
            items_ref_s = r_ccy(parse_dec(items_ref_raw, "refund_items_amount") * fx_rate, dec)
        elif tot_ref_raw is not None:
            tot_tmp = r_ccy(parse_dec(tot_ref_raw, "total_refund_to_customer") * fx_rate, dec)
            tax_tmp = (
                r_ccy(parse_dec(refund_payload.get("refund_tax_amount"), "refund_tax_amount") * fx_rate, dec)
                if (tax_mode == "EXCLUSIVE" and refund_payload.get("refund_tax_amount") is not None)
                else Decimal("0")
            )
            items_ref_s = r_ccy(tot_tmp - deliv_ref_s - tax_tmp, dec)
        else:
            items_ref_s = Decimal("0")

        if items_ref_s < Decimal("0"):
            raise CalcValidationError("refund_items_amount 不可为负")
        rem_weights = [max(Decimal("0"), Decimal(x["max_item_refund"]) - Decimal(x["refunded_item_cum"])) for x in lines]
        rem_sum = sum(rem_weights, Decimal("0"))
        if items_ref_s > rem_sum:
            raise CalcValidationError("退款商品金额超出剩余可退商品总额")
        if items_ref_s > Decimal("0"):
            shares = allocate_proportional(items_ref_s, rem_weights, dec)
            for i, x in enumerate(lines):
                line_add_map[x["line_id"]] = shares[i]

    # 校验运费不超退
    cust_deliv_orig = Decimal(summary["cust_deliv"])
    prev_deliv_ref = Decimal(summary["refunded_deliv_cum"])
    if prev_deliv_ref + deliv_ref_s > cust_deliv_orig:
        raise CalcValidationError("退还运费累计超过原单顾客实付运费")

    delta_ex_tax = Decimal("0")
    delta_tax = Decimal("0")
    delta_plat_comm = Decimal("0")
    delta_agent_comm = Decimal("0")
    delta_plat_disc_rec = Decimal("0")
    delta_agent_disc_rec = Decimal("0")
    cat_tax_delta: dict[str, Decimal] = {}

    explicit_ref_tax_s = (
        r_ccy(parse_dec(refund_payload["refund_tax_amount"], "refund_tax_amount") * fx_rate, dec)
        if refund_payload.get("refund_tax_amount") is not None
        else None
    )

    for x in lines:
        add_amt = line_add_map[x["line_id"]]
        max_item = Decimal(x["max_item_refund"])
        prev_cum = Decimal(x["refunded_item_cum"])
        new_cum = r_ccy(prev_cum + add_amt, dec)
        if new_cum > max_item:
            raise CalcValidationError(f"商品行 {x['line_id']} 累计退款 ({new_cum}) 超过可退上限 ({max_item})")
        x["refunded_item_cum"] = fmt_ccy(new_cum, dec)

        if max_item == Decimal("0") or add_amt == Decimal("0"):
            continue

        # 累计目标值轧差：当 new_cum == max_item 时比例严格为 1，彻底消除多次部分退尾差残留
        is_full_line = (new_cum == max_item)
        orig_ex = Decimal(x["ex_tax"])
        orig_tax = Decimal(x["tax"])
        orig_pc = Decimal(x["plat_comm"])
        orig_ac = Decimal(x["agent_comm"])
        orig_pd = Decimal(x["plat_disc"])
        orig_ad = Decimal(x["agent_disc"])

        tgt_ex = orig_ex if is_full_line else r_ccy((orig_ex * new_cum) / max_item, dec)
        tgt_tax = orig_tax if is_full_line else r_ccy((orig_tax * new_cum) / max_item, dec)
        tgt_pc = orig_pc if is_full_line else r_ccy((orig_pc * new_cum) / max_item, dec)
        tgt_ac = orig_ac if is_full_line else r_ccy((orig_ac * new_cum) / max_item, dec)
        tgt_pd = orig_pd if is_full_line else r_ccy((orig_pd * new_cum) / max_item, dec)
        tgt_ad = orig_ad if is_full_line else r_ccy((orig_ad * new_cum) / max_item, dec)

        # INCLUSIVE 下对齐 (tgt_ex + tgt_tax - tgt_pd - tgt_ad) == new_cum
        if tax_mode == "INCLUSIVE":
            line_gap = r_ccy(new_cum - (tgt_ex + tgt_tax - tgt_pd - tgt_ad), dec)
            if line_gap != Decimal("0"):
                tgt_ex = r_ccy(tgt_ex + line_gap, dec)
        else:
            line_gap = r_ccy(new_cum - (tgt_ex - tgt_pd - tgt_ad), dec)
            if line_gap != Decimal("0"):
                tgt_ex = r_ccy(tgt_ex + line_gap, dec)

        d_ex = r_ccy(tgt_ex - Decimal(x["rev_ex_tax_cum"]), dec)
        d_tx = r_ccy(tgt_tax - Decimal(x["rev_tax_cum"]), dec)
        d_pc = r_ccy(tgt_pc - Decimal(x["rev_plat_comm_cum"]), dec)
        d_ac = r_ccy(tgt_ac - Decimal(x["rev_agent_comm_cum"]), dec)
        d_pd = r_ccy(tgt_pd - Decimal(x["rec_plat_disc_cum"]), dec)
        d_ad = r_ccy(tgt_ad - Decimal(x["rec_agent_disc_cum"]), dec)

        x["rev_ex_tax_cum"] = fmt_ccy(tgt_ex, dec)
        x["rev_tax_cum"] = fmt_ccy(tgt_tax, dec)
        x["rev_plat_comm_cum"] = fmt_ccy(tgt_pc, dec)
        x["rev_agent_comm_cum"] = fmt_ccy(tgt_ac, dec)
        x["rec_plat_disc_cum"] = fmt_ccy(tgt_pd, dec)
        x["rec_agent_disc_cum"] = fmt_ccy(tgt_ad, dec)

        delta_ex_tax += d_ex
        delta_tax += d_tx
        delta_plat_comm += d_pc
        delta_agent_comm += d_ac
        delta_plat_disc_rec += d_pd
        delta_agent_disc_rec += d_ad
        if d_tx != Decimal("0"):
            cat_tax_delta[x["category"]] = r_ccy(cat_tax_delta.get(x["category"], Decimal("0")) - d_tx, dec)

    if explicit_ref_tax_s is not None and explicit_ref_tax_s != delta_tax:
        tax_adj = r_ccy(explicit_ref_tax_s - delta_tax, dec)
        delta_tax = explicit_ref_tax_s
        if tax_mode == "INCLUSIVE":
            delta_ex_tax = r_ccy(delta_ex_tax - tax_adj, dec)

    items_cash_refunded = sum(line_add_map.values(), Decimal("0"))
    expected_total_ref_s = (
        r_ccy(items_cash_refunded + deliv_ref_s, dec)
        if tax_mode == "INCLUSIVE"
        else r_ccy(items_cash_refunded + delta_tax + deliv_ref_s, dec)
    )

    if tot_ref_raw is not None:
        passed_tot_s = r_ccy(parse_dec(tot_ref_raw, "total_refund_to_customer") * fx_rate, dec)
        if abs(passed_tot_s - expected_total_ref_s) > (q_unit(dec) * Decimal("2")):
            raise CalcValidationError(
                f"total_refund_to_customer ({passed_tot_s}) 与明细汇总 ({expected_total_ref_s}) 不一致"
            )
        total_ref_s = passed_tot_s
    else:
        total_ref_s = expected_total_ref_s

    if total_ref_s <= Decimal("0") or (prev_total_ref + total_ref_s) > orig_cust_paid:
        raise CalcValidationError("退款总额必须大于 0 且累计不可超过订单实付金额")

    new_deliv_cum = r_ccy(prev_deliv_ref + deliv_ref_s, dec)
    summary["refunded_deliv_cum"] = fmt_ccy(new_deliv_cum, dec)
    summary["refunded_total_cash_cum"] = fmt_ccy(prev_total_ref + total_ref_s, dec)

    all_items_fully_refunded = all(Decimal(x["refunded_item_cum"]) == Decimal(x["max_item_refund"]) for x in lines)

    # 运费与骑手责任区分
    rider_orig = Decimal(summary["rider_net"])
    if reason == "ORDER_ABORTED":
        if cust_deliv_orig > Decimal("0"):
            is_full_deliv = (new_deliv_cum == cust_deliv_orig)
            tgt_rider_rev = rider_orig if is_full_deliv else r_ccy((rider_orig * new_deliv_cum) / cust_deliv_orig, dec)
        else:
            tgt_rider_rev = rider_orig if all_items_fully_refunded else Decimal("0")
        tgt_plat_deliv_rev = r_ccy(new_deliv_cum - tgt_rider_rev, dec)

        d_rider_rev = r_ccy(tgt_rider_rev - Decimal(summary["rev_rider_deliv_cum"]), dec)
        d_plat_deliv_rev = r_ccy(tgt_plat_deliv_rev - Decimal(summary["rev_plat_deliv_cum"]), dec)
        summary["rev_rider_deliv_cum"] = fmt_ccy(tgt_rider_rev, dec)
        summary["rev_plat_deliv_cum"] = fmt_ccy(tgt_plat_deliv_rev, dec)

        rider_delta = -d_rider_rev
        platform_delta = r_ccy(-(delta_plat_comm - delta_plat_disc_rec) - d_plat_deliv_rev, dec)
        agent_delta = r_ccy(-(delta_agent_comm - delta_agent_disc_rec), dec)
        tax_delta = -delta_tax
        merchant_delta = r_ccy(-total_ref_s - (platform_delta + agent_delta + rider_delta + tax_delta), dec)
    else:
        # FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY：骑手履约收入受保护不扣回，退还顾客运费由商家承担
        rider_delta = r_ccy(Decimal("0"), dec)
        platform_delta = r_ccy(-(delta_plat_comm - delta_plat_disc_rec), dec)
        agent_delta = r_ccy(-(delta_agent_comm - delta_agent_disc_rec), dec)
        tax_delta = -delta_tax
        merchant_delta = r_ccy(-total_ref_s - (platform_delta + agent_delta + rider_delta + tax_delta), dec)

    new_detail = dict(calc_detail)
    new_detail["lines"] = lines
    new_detail["settled_summary"] = summary

    return {
        "merchant_delta": fmt_ccy(merchant_delta, dec),
        "platform_delta": fmt_ccy(platform_delta, dec),
        "agent_delta": fmt_ccy(agent_delta, dec),
        "rider_delta": fmt_ccy(rider_delta, dec),
        "tax_delta": fmt_ccy(tax_delta, dec),
        "customer_cash_delta": fmt_ccy(-total_ref_s, dec),
        "category_tax_delta": {k: fmt_ccy(v, dec) for k, v in cat_tax_delta.items()},
        "ex_tax_reversed": delta_ex_tax,
        "plat_comm_reversed": delta_plat_comm,
        "agent_comm_reversed": delta_agent_comm,
        "total_refund_settle": fmt_ccy(total_ref_s, dec),
    }, new_detail


def find_subset_sum_withdrawals(candidates: list[tuple[str, Decimal]], target: Decimal) -> list[str] | None:
    """在候选待核销提现单列表 [(withdrawal_id, payout_amount), ...] 中按确定性顺序搜索精确子集和。"""
    if target <= Decimal("0") or not candidates:
        return None
    # 过滤掉单笔已大于 target 的项，加速搜索
    filtered = [(wid, amt) for wid, amt in candidates if Decimal("0") < amt <= target]
    if not filtered:
        return None

    # 先检查单笔或全集命中
    for wid, amt in filtered:
        if amt == target:
            return [wid]
    if sum((amt for _, amt in filtered), Decimal("0")) == target:
        return [wid for wid, _ in filtered]

    # 精确 DP / DFS（带后缀和剪枝，支持任意小数精度 Decimal）
    n = len(filtered)
    suffix_sums = [Decimal("0")] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix_sums[i] = suffix_sums[i + 1] + filtered[i][1]

    visited_dead: set[tuple[int, Decimal]] = set()

    def _dfs(idx: int, rem: Decimal, path: list[str]) -> list[str] | None:
        if rem == Decimal("0"):
            return list(path)
        if idx >= n or rem < Decimal("0") or suffix_sums[idx] < rem:
            return None
        state = (idx, rem)
        if state in visited_dead:
            return None
        wid, amt = filtered[idx]
        if amt <= rem:
            path.append(wid)
            hit = _dfs(idx + 1, rem - amt, path)
            if hit is not None:
                return hit
            path.pop()
        hit2 = _dfs(idx + 1, rem, path)
        if hit2 is not None:
            return hit2
        visited_dead.add(state)
        return None

    return _dfs(0, target, [])
