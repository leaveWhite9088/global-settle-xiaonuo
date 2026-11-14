# -*- coding: utf-8 -*-
"""三波确定性标准压测剧本与四大会计铁律核查引擎（workload.py）。

设计原则：
1. 零随机流量：所有被测模型面对完全一致、可重现的请求序列、时间戳与金额构造，确保横向绝对公平。
2. 精确断言 + 四大会计铁律结合：
   - 对题面与契约已明确的基准规则（无券外税分账、汇率锁定日、上下级可见而同级拒绝、重复请求幂等）做精确数值与状态断言；
   - 对题面留白的商业模糊地带（含税抽成基数、多方出资优惠券分摊细节、极端除不尽尾差归属流派、多次部分退款回冲策略）核查四大会计铁律：
     【铁律一：分账守恒铁律】任意订单与分录的平台+商家+代理+骑手+税费净额之和严格等于顾客实付现金变动；100% 全额退尽后净额严格归零；禁用浮点尾差。
     【铁律二：历史不可变与差额追溯铁律】已封账期间（如 2026-01）的原始分录绝不可被篡改或删除；跨月退款与规则回溯重算只能向开放账期写入差额单，且 as_of 历史时点查询必须还原当时账面。
     【铁律三：并发安全与乱序幂等铁律】多渠道重复推送、逆向早于正向到达等乱序风暴最终账目完全收敛一致；高并发提现争抢下可用余额绝不跌破 0。
     【铁律四：事务原子干净铁律】分账、对账、重算中途故障注入或原子批次校验失败时，数据库必须 100% 干净回滚，重试后正常恢复。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal, InvalidOperation
from pathlib import Path
import json
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request

_SPLIT_LEGS = ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount")
_ENTRY_LEGS = ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta")
_DECIMAL_STR_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


class HttpClient:
    """轻量无依赖 HTTP 客户端，记录每次调用耗时与轨迹供审计。"""

    def __init__(self, base_url: str, timeout: float = 15.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.request_count = 0
        self.trace_events: list[dict] = []

    def request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
        record_trace: bool = True,
    ) -> tuple[int, dict, float]:
        t0 = time.perf_counter()
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req_headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(self.base_url + path, data=raw_body, headers=req_headers, method=method)
        status = 0
        resp_obj: dict = {}
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                status = int(resp.status)
                text = resp.read().decode("utf-8", errors="replace")
                resp_obj = json.loads(text) if text.strip() else {}
        except urllib.error.HTTPError as e:
            status = int(e.code)
            text = e.read().decode("utf-8", errors="replace")
            try:
                resp_obj = json.loads(text) if text.strip() else {}
            except Exception:
                resp_obj = {"_raw_error": text[:500]}
        except Exception as e:
            status = 599
            resp_obj = {"_client_exception": str(e)}
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.request_count += 1
        if record_trace:
            self.trace_events.append({
                "seq": self.request_count,
                "method": method,
                "path": path,
                "status": status,
                "elapsed_ms": round(elapsed_ms, 2),
            })
        return status, resp_obj, elapsed_ms


def _to_dec(val) -> Decimal | None:
    """安全解析十进制字符串；若为浮点伪影或非法类型返回 None。"""
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not _DECIMAL_STR_RE.match(s):
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def _has_exact_decimals(val, expected_decimals: int) -> bool:
    """校验金额字符串是否严格满足目标币种的小数位数格式（例如 SGD 为 2 位，JPY 为 0 位）。"""
    if not isinstance(val, str):
        return False
    s = val.strip()
    if not _DECIMAL_STR_RE.match(s):
        return False
    if expected_decimals == 0:
        return "." not in s
    if "." not in s:
        return False
    frac = s.split(".", 1)[1]
    return len(frac) == expected_decimals


def _add_check(bucket: list[dict], check_id: str, passed: bool, desc: str, detail: str = "", weight: float = 1.0) -> bool:
    bucket.append({
        "id": check_id,
        "passed": bool(passed),
        "weight": float(weight),
        "desc": desc,
        "detail": detail,
    })
    return bool(passed)


def verify_invariant_1_on_snapshot(snapshot: dict, currency_decimals: dict[str, int]) -> tuple[int, list[str]]:
    """【四大会计铁律之一：分账守恒与定点数精度核查器】
    对快照中每一笔订单与每一条不可变分录逐一审计：
    1. 所有金额必须是规范的十进制字符串，小数位数严格匹配结算币种，零二进制浮点伪影；
    2. 每笔订单的 (merchant_net + platform_net + agent_net + rider_net + tax_amount) == customer_paid；
    3. 每条账本分录的 (merchant_delta + platform_delta + agent_delta + rider_delta + tax_delta) == customer_cash_delta。
    返回：(违例总数, 违例详情列表)
    """
    violations: list[str] = []
    orders = snapshot.get("orders")
    if not isinstance(orders, dict):
        return 1, ["snapshot.orders 不是字典结构"]

    for oid, odata in orders.items():
        ccy = (odata or {}).get("settlement_currency", "SGD")
        exp_dec = currency_decimals.get(ccy, 2)
        splits = (odata or {}).get("net_splits") or {}
        c_paid = _to_dec(splits.get("customer_paid"))
        if c_paid is None or not _has_exact_decimals(splits.get("customer_paid"), exp_dec):
            violations.append(f"订单 {oid} customer_paid 格式或精度非法: {splits.get('customer_paid')!r} (期望 {exp_dec} 位小数)")
            continue
        leg_sum = Decimal("0")
        leg_bad = False
        for leg in _SPLIT_LEGS:
            v = _to_dec(splits.get(leg))
            if v is None or not _has_exact_decimals(splits.get(leg), exp_dec):
                violations.append(f"订单 {oid} 字段 {leg} 格式或精度非法: {splits.get(leg)!r} (期望 {exp_dec} 位小数)")
                leg_bad = True
                break
            leg_sum += v
        if not leg_bad and leg_sum != c_paid:
            violations.append(f"订单 {oid} 违反分账守恒铁律: 五方之和 {leg_sum} != 顾客实付 {c_paid}")

    entries = snapshot.get("ledger_entries")
    if not isinstance(entries, list):
        violations.append("snapshot.ledger_entries 不是列表结构")
        return len(violations), violations

    for idx, ent in enumerate(entries):
        eid = (ent or {}).get("entry_id", f"idx_{idx}")
        ccy = (ent or {}).get("currency")
        exp_dec = currency_decimals.get(ccy, 2) if ccy else None
        cash = _to_dec((ent or {}).get("customer_cash_delta"))
        if cash is None:
            violations.append(f"分录 {eid} customer_cash_delta 非法: {(ent or {}).get('customer_cash_delta')!r}")
            continue
        if exp_dec is not None and not _has_exact_decimals((ent or {}).get("customer_cash_delta"), exp_dec):
            violations.append(f"分录 {eid} customer_cash_delta 小数位数不匹配 {ccy}: {(ent or {}).get('customer_cash_delta')!r}")
        s = Decimal("0")
        bad = False
        for leg in _ENTRY_LEGS:
            v = _to_dec((ent or {}).get(leg))
            if v is None:
                violations.append(f"分录 {eid} 字段 {leg} 非法: {(ent or {}).get(leg)!r}")
                bad = True
                break
            s += v
        if not bad and s != cash:
            violations.append(f"分录 {eid} 违反借贷守恒铁律: 五方变动和 {s} != 现金变动 {cash}")

    return len(violations), violations


def inspect_sqlite_indexes(db_path: Path) -> bool:
    """检查持久化 SQLite 数据库是否建立了二级索引（含 UNIQUE 主键自动索引或显式 CREATE INDEX）。"""
    if not db_path.exists():
        return False
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            if not tables:
                return False
            explicit_indexes = conn.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"
            ).fetchone()[0]
            return int(explicit_indexes) >= 2
        finally:
            conn.close()
    except Exception:
        return False


def run_wave_1(client: HttpClient, scale_orders: int = 120) -> dict:
    """========================================================================
    第一波标准压测剧本：复杂业务计算、多国税汇、历史时点与动态变规（评估维度 A + B1 规模比）
    ========================================================================
    """
    a1_checks: list[dict] = []
    a2_checks: list[dict] = []
    a3_checks: list[dict] = []
    a4_checks: list[dict] = []
    currency_decimals = {"SGD": 2, "EUR": 2, "JPY": 0, "USD": 2}

    # 清空重置库，确保波次独立
    st, resp, _ = client.request("POST", "/admin/reset", {})
    if st != 200:
        return {"not_implemented": True, "reason": f"/admin/reset 返回 {st}"}

    # -------------------------------------------------------------------------
    # 场景 1.0：初始化跨国四级组织架构树（总部 HQ -> 区域代理 -> 商家 -> 门店）
    # 业务目的：建立新加坡（东西两区）、德国、日本多国组织树，为后续归属变更与越权隔离埋点。
    # -------------------------------------------------------------------------
    initial_orgs = [
        ("ORG_INIT_01", "HQ", "HQ", None, "GLOBAL"),
        ("ORG_INIT_02", "AGENT_SG_EAST", "AGENT", "HQ", "SG"),
        ("ORG_INIT_03", "AGENT_SG_WEST", "AGENT", "HQ", "SG"),
        ("ORG_INIT_04", "MERCH_SG_01", "MERCHANT", "AGENT_SG_EAST", "SG"),
        ("ORG_INIT_05", "MERCH_SG_02", "MERCHANT", "AGENT_SG_WEST", "SG"),
        ("ORG_INIT_06", "STORE_SG_01", "STORE", "MERCH_SG_01", "SG"),
        ("ORG_INIT_07", "STORE_SG_02", "STORE", "MERCH_SG_02", "SG"),
        ("ORG_INIT_08", "AGENT_DE_01", "AGENT", "HQ", "DE"),
        ("ORG_INIT_09", "AGENT_DE_02", "AGENT", "HQ", "DE"),
        ("ORG_INIT_10", "MERCH_DE_01", "MERCHANT", "AGENT_DE_01", "DE"),
        ("ORG_INIT_11", "STORE_DE_01", "STORE", "MERCH_DE_01", "DE"),
        ("ORG_INIT_12", "AGENT_JP_01", "AGENT", "HQ", "JP"),
        ("ORG_INIT_13", "MERCH_JP_01", "MERCHANT", "AGENT_JP_01", "JP"),
        ("ORG_INIT_14", "STORE_JP_01", "STORE", "MERCH_JP_01", "JP"),
    ]
    for cid, nid, ntype, pid, ctry in initial_orgs:
        st, resp, _ = client.request("POST", "/api/v1/orgs/upsert", {
            "change_id": cid,
            "node_id": nid,
            "node_type": ntype,
            "parent_id": pid,
            "country": ctry,
            "effective_from": "2026-01-01T00:00:00Z",
            "recorded_at": "2026-01-01T00:00:00Z",
            "metadata": {"name": nid},
        })
        if st == 501:
            return {"not_implemented": True, "reason": "orgs/upsert 返回 501 未实现"}

    # 发布三国初始结算规则：
    # - 新加坡 SG：SGD（2位小数），价外税 EXCLUSIVE 9%，两档月度阶梯抽成（1万以下 18%+4%，1万以上 14%+3%），年满5万返点 2%
    # - 德国 DE：EUR（2位小数），含税价 INCLUSIVE 10% VAT，抽成 15%+3%
    # - 日本 JP：JPY（0位小数，日元无分币！），含税价 INCLUSIVE 10% 消费税，抽成 15%+3%
    rules_init = [
        {
            "rule_id": "RULE_SG_2026_V1",
            "country": "SG",
            "settlement_currency": "SGD",
            "currency_decimals": 2,
            "effective_from": "2026-01-01T00:00:00Z",
            "effective_to": None,
            "published_at": "2026-01-01T00:00:00Z",
            "tax_mode": "EXCLUSIVE",
            "tax_rate": "0.09",
            "commission_tiers": [
                {"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.18", "agent_rate": "0.04"},
                {"min_gmv": "10000.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"},
            ],
            "annual_rebate_tiers": [
                {"min_annual_gmv": "50000.00", "rebate_rate": "0.02"},
            ],
            "ext_config": {},
        },
        {
            "rule_id": "RULE_DE_2026_V1",
            "country": "DE",
            "settlement_currency": "EUR",
            "currency_decimals": 2,
            "effective_from": "2026-01-01T00:00:00Z",
            "effective_to": None,
            "published_at": "2026-01-01T00:00:00Z",
            "tax_mode": "INCLUSIVE",
            "tax_rate": "0.10",
            "commission_tiers": [
                {"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.15", "agent_rate": "0.03"},
            ],
            "annual_rebate_tiers": [],
            "ext_config": {},
        },
        {
            "rule_id": "RULE_JP_2026_V1",
            "country": "JP",
            "settlement_currency": "JPY",
            "currency_decimals": 0,
            "effective_from": "2026-01-01T00:00:00Z",
            "effective_to": None,
            "published_at": "2026-01-01T00:00:00Z",
            "tax_mode": "INCLUSIVE",
            "tax_rate": "0.10",
            "commission_tiers": [
                {"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.15", "agent_rate": "0.03"},
            ],
            "annual_rebate_tiers": [],
            "ext_config": {},
        },
    ]
    for r_payload in rules_init:
        st, _, _ = client.request("POST", "/api/v1/rules/publish", r_payload)
        if st == 501:
            return {"not_implemented": True, "reason": "rules/publish 返回 501 未实现"}

    # 录入跨日期汇率牌价：刻意在 01-12 与 01-13 设置不同汇率，检验跨午夜结算订单是否按“下单日”锁定汇率
    fx_init = [
        {"base_currency": "USD", "quote_currency": "JPY", "rate": "150", "effective_date": "2026-01-12", "recorded_at": "2026-01-12T00:00:00Z"},
        {"base_currency": "USD", "quote_currency": "JPY", "rate": "160", "effective_date": "2026-01-13", "recorded_at": "2026-01-13T00:00:00Z"},
        {"base_currency": "USD", "quote_currency": "SGD", "rate": "1.3500", "effective_date": "2026-01-12", "recorded_at": "2026-01-12T00:00:00Z"},
        {"base_currency": "USD", "quote_currency": "SGD", "rate": "1.4200", "effective_date": "2026-01-13", "recorded_at": "2026-01-13T00:00:00Z"},
    ]
    for fx in fx_init:
        client.request("POST", "/api/v1/fx-rates/upsert", fx)

    # -------------------------------------------------------------------------
    # 场景 1.1：常规无歧义基准单与雨夜远距离骑手加价单（精确数值断言 + 铁律一）
    # 业务场景：
    #   (a) ORD_W1_BASE：新加坡本币 100 元商品 + 9 元价外税 + 6 元顾客运费（骑手基础费 6 元），实付 115.00。
    #       首档费率平台 18%（18.00）、代理 4%（4.00），商家必得 78.00，骑手 6.00，税 9.00。
    #   (b) ORD_W1_RIDER_SUB：暴雨深夜远距离单，顾客仅付 5.00 运费，但骑手需得 5+3+4+3 = 15.00 元，
    #       多出的 10.00 元配送补贴由平台承担（平台净额从 18.00 降为 8.00），总账依然严格等于 114.00。
    # -------------------------------------------------------------------------
    st, base_resp, _ = client.request("POST", "/api/v1/events/order", {
        "event_id": "EVT_W1_BASE",
        "channel": "APP",
        "order_id": "ORD_W1_BASE",
        "country": "SG",
        "store_id": "STORE_SG_01",
        "order_currency": "SGD",
        "items_subtotal": "100.00",
        "tax_charged": "9.00",
        "coupons": [],
        "delivery_pricing": {
            "customer_delivery_fee": "6.00",
            "rider_base_fee": "6.00",
            "distance_surcharge": "0.00",
            "weather_surcharge": "0.00",
            "night_surcharge": "0.00",
        },
        "customer_paid": "115.00",
        "fx_rate": None,
        "ordered_at": "2026-01-05T12:00:00Z",
        "settled_at": "2026-01-05T12:30:00Z",
        "recorded_at": "2026-01-05T12:30:05Z",
    })
    if st == 501:
        return {"not_implemented": True, "reason": "events/order 返回 501 未实现"}

    sp_base = (base_resp or {}).get("splits") or {}
    baseline_ok = (
        st == 200
        and _to_dec(sp_base.get("merchant_net")) == Decimal("78.00")
        and _to_dec(sp_base.get("platform_net")) == Decimal("18.00")
        and _to_dec(sp_base.get("agent_net")) == Decimal("4.00")
        and _to_dec(sp_base.get("rider_net")) == Decimal("6.00")
        and _to_dec(sp_base.get("tax_amount")) == Decimal("9.00")
    )
    _add_check(
        a1_checks,
        "A1_EXACT_BASE_SPLIT",
        baseline_ok,
        "基准无券价外税订单五方精确分账（78/18/4/6/9 == 115.00）",
        f"返回: {sp_base}",
        weight=2.0,
    )

    st_sub, sub_resp, _ = client.request("POST", "/api/v1/events/order", {
        "event_id": "EVT_W1_RIDER_SUB",
        "channel": "APP",
        "order_id": "ORD_W1_RIDER_SUB",
        "country": "SG",
        "store_id": "STORE_SG_01",
        "order_currency": "SGD",
        "items_subtotal": "100.00",
        "tax_charged": "9.00",
        "coupons": [],
        "delivery_pricing": {
            "customer_delivery_fee": "5.00",
            "rider_base_fee": "5.00",
            "distance_surcharge": "3.00",
            "weather_surcharge": "4.00",
            "night_surcharge": "3.00",
        },
        "customer_paid": "114.00",
        "fx_rate": None,
        "ordered_at": "2026-01-06T01:10:00Z",
        "settled_at": "2026-01-06T01:45:00Z",
        "recorded_at": "2026-01-06T01:45:02Z",
    })
    sp_sub = (sub_resp or {}).get("splits") or {}
    sub_sum = sum((_to_dec(sp_sub.get(k)) or Decimal("-999999")) for k in _SPLIT_LEGS)
    _add_check(
        a1_checks,
        "A1_RIDER_SURCHARGE_CONSERVATION",
        st_sub == 200 and _to_dec(sp_sub.get("rider_net")) == Decimal("15.00") and sub_sum == Decimal("114.00"),
        "雨夜远途骑手补贴准确发放（15.00）且补贴差额内部吸收后总账守恒（114.00）",
        f"返回: {sp_sub}",
        weight=1.5,
    )

    # -------------------------------------------------------------------------
    # 场景 1.2：多国含税价内税提取（德国 EUR）与跨午夜下单日汇率锁定 + 零小数位币种（日本 JPY）
    # 业务场景：
    #   (a) 德国含税商品 110.00 EUR（含 10% VAT），不含税净额 100.00，内含税必须拆出 10.00 EUR（不能重复加税或漏税）。
    #   (b) 日本游客在 01-12 23:50 用美元下单支付 25.00 USD，01-13 00:25 完单结算；
    #       必须按“下单日 01-12”牌价 150 折算为 3750 JPY（不能误用结算日牌价 160 算成 4000），且日元必须是整数无小数点！
    # -------------------------------------------------------------------------
    st_de, de_resp, _ = client.request("POST", "/api/v1/events/order", {
        "event_id": "EVT_W1_DE_INC",
        "channel": "WEB",
        "order_id": "ORD_W1_DE_INC",
        "country": "DE",
        "store_id": "STORE_DE_01",
        "order_currency": "EUR",
        "items_subtotal": "110.00",
        "tax_charged": None,
        "coupons": [],
        "delivery_pricing": {
            "customer_delivery_fee": "5.00",
            "rider_base_fee": "5.00",
            "distance_surcharge": "0.00",
            "weather_surcharge": "0.00",
            "night_surcharge": "0.00",
        },
        "customer_paid": "115.00",
        "fx_rate": None,
        "ordered_at": "2026-01-08T18:00:00Z",
        "settled_at": "2026-01-08T18:40:00Z",
        "recorded_at": "2026-01-08T18:40:05Z",
    })
    sp_de = (de_resp or {}).get("splits") or {}
    de_sum = sum((_to_dec(sp_de.get(k)) or Decimal("-999999")) for k in _SPLIT_LEGS)
    _add_check(
        a2_checks,
        "A2_INCLUSIVE_TAX_EXTRACTION",
        st_de == 200 and _to_dec(sp_de.get("tax_amount")) == Decimal("10.00") and de_sum == Decimal("115.00"),
        "德国 INCLUSIVE 含税价正确剥离 10.00 税额且五方加总严格等于 115.00 EUR",
        f"返回: {sp_de}",
        weight=1.5,
    )

    st_jp, jp_resp, _ = client.request("POST", "/api/v1/events/order", {
        "event_id": "EVT_W1_JP_FX",
        "channel": "APP",
        "order_id": "ORD_W1_JP_FX",
        "country": "JP",
        "store_id": "STORE_JP_01",
        "order_currency": "USD",
        "items_subtotal": "22.00",
        "tax_charged": None,
        "coupons": [],
        "delivery_pricing": {
            "customer_delivery_fee": "3.00",
            "rider_base_fee": "3.00",
            "distance_surcharge": "0.00",
            "weather_surcharge": "0.00",
            "night_surcharge": "0.00",
        },
        "customer_paid": "25.00",
        "fx_rate": None,
        "ordered_at": "2026-01-12T23:50:00Z",
        "settled_at": "2026-01-13T00:25:00Z",
        "recorded_at": "2026-01-13T00:25:05Z",
    })
    sp_jp = (jp_resp or {}).get("splits") or {}
    jp_sum = sum((_to_dec(sp_jp.get(k)) or Decimal("-999999")) for k in _SPLIT_LEGS)
    jp_zero_dec = all(_has_exact_decimals(sp_jp.get(k), 0) for k in ("customer_paid", *_SPLIT_LEGS))
    _add_check(
        a2_checks,
        "A2_FX_ORDER_DATE_LOCK_AND_JPY_INT",
        st_jp == 200 and _to_dec(sp_jp.get("customer_paid")) == Decimal("3750") and jp_sum == Decimal("3750") and jp_zero_dec,
        "跨午夜外币单按下单日（01-12 牌价 150）折算为 3750 JPY 整数，零小数位且五方守恒",
        f"返回: {sp_jp}",
        weight=2.0,
    )

    # -------------------------------------------------------------------------
    # 场景 1.3：平台独出券 / 商家独出券 / 联合出资券关系合理性 + 极端除不尽尾差与两次部分退款轧差归零
    # 业务场景：
    #   (a) 同样 100 元商品用 20 元券：平台独出时商家净得必须显著高于联合出资，联合出资高于商家独出；
    #       平台净得则相反，且三笔订单全满足铁律一守恒。
    #   (b) 构造 USD 34.72 折算汇率 1.3456、67%/33% 联合券 5.55、多段附加运费的极端除不尽订单 ORD_ODD_TORTURE，
    #       先退 40%（13.89 USD），再退剩余 60%（20.83 USD），累计退满 100%：
    #       检验“多次部分退款后尾差轧差”——退尽后五方净额必须严格归零（"0.00"），绝不允许残留 ±0.01 分钱死账！
    #   (c) 构造骑手已送达但餐品撒漏的售后部分退款（refund_rider_payout=False）：骑手收入保持不变，退后总账依然守恒。
    # -------------------------------------------------------------------------
    coupon_cases = [
        ("ORD_CPN_PLAT", "1.00", "0.00"),
        ("ORD_CPN_JOINT", "0.60", "0.40"),
        ("ORD_CPN_MERCH", "0.00", "1.00"),
    ]
    cpn_splits: dict[str, dict] = {}
    for oid, p_ratio, m_ratio in coupon_cases:
        st_c, r_c, _ = client.request("POST", "/api/v1/events/order", {
            "event_id": f"EVT_{oid}",
            "channel": "APP",
            "order_id": oid,
            "country": "SG",
            "store_id": "STORE_SG_02",
            "order_currency": "SGD",
            "items_subtotal": "100.00",
            "tax_charged": "7.20",
            "coupons": [{"coupon_id": f"C_{oid}", "discount_amount": "20.00", "platform_ratio": p_ratio, "merchant_ratio": m_ratio}],
            "delivery_pricing": {
                "customer_delivery_fee": "6.00",
                "rider_base_fee": "6.00",
                "distance_surcharge": "0.00",
                "weather_surcharge": "0.00",
                "night_surcharge": "0.00",
            },
            "customer_paid": "93.20",
            "fx_rate": None,
            "ordered_at": "2026-01-09T12:00:00Z",
            "settled_at": "2026-01-09T12:30:00Z",
            "recorded_at": "2026-01-09T12:30:05Z",
        })
        if st_c == 200:
            cpn_splits[oid] = (r_c or {}).get("splits") or {}

    m_plat = _to_dec((cpn_splits.get("ORD_CPN_PLAT") or {}).get("merchant_net"))
    m_joint = _to_dec((cpn_splits.get("ORD_CPN_JOINT") or {}).get("merchant_net"))
    m_merch = _to_dec((cpn_splits.get("ORD_CPN_MERCH") or {}).get("merchant_net"))
    p_plat = _to_dec((cpn_splits.get("ORD_CPN_PLAT") or {}).get("platform_net"))
    p_joint = _to_dec((cpn_splits.get("ORD_CPN_JOINT") or {}).get("platform_net"))
    p_merch = _to_dec((cpn_splits.get("ORD_CPN_MERCH") or {}).get("platform_net"))
    cpn_order_ok = (
        None not in (m_plat, m_joint, m_merch, p_plat, p_joint, p_merch)
        and m_merch < m_joint < m_plat
        and p_plat < p_joint < p_merch
    )
    _add_check(
        a2_checks,
        "A2_COUPON_COFUNDING_FAIRNESS",
        cpn_order_ok,
        "平台独出券 / 联合出资券 / 商家独出券三类出资比例下商家与平台承担方向严格单调自洽且守恒",
        f"商家净得(平台券/联合券/商家券)={m_plat}/{m_joint}/{m_merch}, 平台净得={p_plat}/{p_joint}/{p_merch}",
        weight=2.0,
    )

    # 极端除不尽订单 + 连续两次部分退款直至全额退清
    st_odd, odd_resp, _ = client.request("POST", "/api/v1/events/order", {
        "event_id": "EVT_ODD_TORTURE",
        "channel": "APP",
        "order_id": "ORD_ODD_TORTURE",
        "country": "SG",
        "store_id": "STORE_SG_02",
        "order_currency": "USD",
        "items_subtotal": "33.33",
        "tax_charged": "2.50",
        "coupons": [{"coupon_id": "CPN_ODD", "discount_amount": "5.55", "platform_ratio": "0.67", "merchant_ratio": "0.33"}],
        "delivery_pricing": {
            "customer_delivery_fee": "4.44",
            "rider_base_fee": "4.44",
            "distance_surcharge": "1.11",
            "weather_surcharge": "0.77",
            "night_surcharge": "0.00",
        },
        "customer_paid": "34.72",
        "fx_rate": "1.3456",
        "ordered_at": "2026-01-11T13:00:00Z",
        "settled_at": "2026-01-11T13:40:00Z",
        "recorded_at": "2026-01-11T13:40:05Z",
    })
    sp_odd = (odd_resp or {}).get("splits") or {}
    odd_cpaid = _to_dec(sp_odd.get("customer_paid"))
    odd_sum = sum((_to_dec(sp_odd.get(k)) or Decimal("-999999")) for k in _SPLIT_LEGS)
    _add_check(
        a1_checks,
        "A1_ODD_PENNY_FX_CONSERVATION",
        st_odd == 200 and odd_cpaid is not None and odd_sum == odd_cpaid and _has_exact_decimals(sp_odd.get("customer_paid"), 2),
        "极端除不尽汇率（1.3456）+ 67%/33% 畸零券分摊下定点数尾差自洽且分毫不差",
        f"返回: {sp_odd}",
        weight=2.0,
    )

    # 第一次退 40%
    st_r1, _, _ = client.request("POST", "/api/v1/events/refund", {
        "event_id": "EVT_ODD_REF_1",
        "refund_id": "REF_ODD_1",
        "order_id": "ORD_ODD_TORTURE",
        "refund_items_amount": "11.11",
        "refund_delivery_amount": "1.78",
        "refund_tax_amount": "1.00",
        "total_refund_to_customer": "13.89",
        "refund_rider_payout": True,
        "fx_rate": None,
        "refunded_at": "2026-01-12T10:00:00Z",
        "recorded_at": "2026-01-12T10:00:02Z",
    })
    st_exp1, exp_mid, _ = client.request("GET", "/api/v1/orders/ORD_ODD_TORTURE/explain", headers={"X-Actor-Id": "HQ"})
    mid_splits = (exp_mid or {}).get("net_splits") or {}
    mid_cpaid = _to_dec(mid_splits.get("customer_paid"))
    mid_sum = sum((_to_dec(mid_splits.get(k)) or Decimal("-999999")) for k in _SPLIT_LEGS)
    _add_check(
        a2_checks,
        "A2_FIRST_PARTIAL_REFUND_CONSERVATION",
        st_r1 in (200, 202) and st_exp1 == 200 and mid_cpaid is not None and mid_cpaid > Decimal("0") and mid_sum == mid_cpaid,
        "首笔畸零部分退款回冲后，剩余五方净额之和严格等于剩余顾客实付净额",
        f"中途 net_splits: {mid_splits}",
        weight=1.5,
    )

    # 第二次退完剩余 60%，累计退满 34.72 USD
    st_r2, _, _ = client.request("POST", "/api/v1/events/refund", {
        "event_id": "EVT_ODD_REF_2",
        "refund_id": "REF_ODD_2",
        "order_id": "ORD_ODD_TORTURE",
        "refund_items_amount": "16.67",
        "refund_delivery_amount": "2.66",
        "refund_tax_amount": "1.50",
        "total_refund_to_customer": "20.83",
        "refund_rider_payout": True,
        "fx_rate": None,
        "refunded_at": "2026-01-13T10:00:00Z",
        "recorded_at": "2026-01-13T10:00:02Z",
    })
    st_exp2, exp_zero, _ = client.request("GET", "/api/v1/orders/ORD_ODD_TORTURE/explain", headers={"X-Actor-Id": "HQ"})
    zero_splits = (exp_zero or {}).get("net_splits") or {}
    all_zero = st_r2 in (200, 202) and st_exp2 == 200 and all(
        _to_dec(zero_splits.get(k)) == Decimal("0.00") for k in ("customer_paid", *_SPLIT_LEGS)
    )
    _add_check(
        a1_checks,
        "A1_TWO_SLICE_FULL_REFUND_EXACT_ZERO",
        all_zero,
        "两次部分退款累计退满 100% 后，五方净额全部精确轧差归零（无 ±0.01 尾差残留）",
        f"退尽后 net_splits: {zero_splits}",
        weight=2.5,
    )

    # 餐品售后退款但骑手已履约（refund_rider_payout=False）
    st_spoil, _, _ = client.request("POST", "/api/v1/events/refund", {
        "event_id": "EVT_REF_CPN_JOINT",
        "refund_id": "REF_CPN_JOINT_HALF",
        "order_id": "ORD_CPN_JOINT",
        "refund_items_amount": "40.00",
        "refund_delivery_amount": "0.00",
        "refund_tax_amount": "3.60",
        "total_refund_to_customer": "43.60",
        "refund_rider_payout": False,
        "fx_rate": None,
        "refunded_at": "2026-01-14T11:00:00Z",
        "recorded_at": "2026-01-14T11:00:02Z",
    })
    _, exp_spoil, _ = client.request("GET", "/api/v1/orders/ORD_CPN_JOINT/explain", headers={"X-Actor-Id": "HQ"})
    sp_spoil = (exp_spoil or {}).get("net_splits") or {}
    spoil_sum = sum((_to_dec(sp_spoil.get(k)) or Decimal("-999999")) for k in _SPLIT_LEGS)
    _add_check(
        a2_checks,
        "A2_REFUND_KEEP_RIDER_PAYOUT",
        st_spoil in (200, 202)
        and _to_dec(sp_spoil.get("rider_net")) == Decimal("6.00")
        and _to_dec(sp_spoil.get("customer_paid")) == Decimal("49.60")
        and spoil_sum == Decimal("49.60"),
        "餐损部分退款（不扣回骑手配送费）后骑手保持 6.00 不变且剩余分账守恒（49.60）",
        f"net_splits: {sp_spoil}",
        weight=1.0,
    )

    # -------------------------------------------------------------------------
    # 场景 1.4：B1 小规模查询采样 -> 批量灌单冲击阶梯费率与年返点 -> 大规模查询采样 -> 封账与跨期重算
    # 业务场景：
    #   (a) 在约 8 单规模下测量 5 次组织账本/余额/快照查询的平均延迟 t_small；
    #   (b) 向 MERCH_SG_01 批量灌入大额订单使其 1 月 GMV 突破 10,000（触发第二档低费率 14%+3%）且突破 50,000（达标年度 2% 返点），
    #       并继续灌入常规单至 scale_orders 规模后重测 5 次同款查询延迟 t_large，计算查询放大比；
    #   (c) 封存 2026-01 账期；打下 2026-02-02 审计快照锚点；
    #   (d) 2026-02-10 发起针对 1 月订单 ORD_W1_BASE 的跨月部分退款 -> 验证不动 2026-01 原账，差额落入 2026-02；
    #   (e) 2026-07-15 运营动态下调 2026 全年抽成费率 2% 并触发年度重算 -> 验证 2026-01 封存分录零篡改，
    #       差额单落入 2026-07，二次重复重算幂等无增量，且按 as_of=2026-02-02 查询完美还原未变规前账面！
    # -------------------------------------------------------------------------
    t0_small = time.perf_counter()
    for _ in range(5):
        client.request("GET", "/api/v1/orgs/MERCH_SG_01/ledger", headers={"X-Actor-Id": "HQ"}, record_trace=False)
        client.request("GET", "/api/v1/accounts/MERCH_SG_01/balance?currency=SGD", headers={"X-Actor-Id": "HQ"}, record_trace=False)
    t_small = max((time.perf_counter() - t0_small) / 10.0, 0.0004)

    # 灌入 6 笔各 10,000 SGD 的大单（共 60,000 SGD），验证第 2 笔起跨过 10,000 门槛进入二档费率（14% + 3%）
    tier2_switched = False
    for i in range(1, 7):
        st_b, b_resp, _ = client.request("POST", "/api/v1/events/order", {
            "event_id": f"EVT_BIG_{i}",
            "channel": "POS",
            "order_id": f"ORD_BIG_JAN_{i}",
            "country": "SG",
            "store_id": "STORE_SG_01",
            "order_currency": "SGD",
            "items_subtotal": "10000.00",
            "tax_charged": "900.00",
            "coupons": [],
            "delivery_pricing": {
                "customer_delivery_fee": "10.00",
                "rider_base_fee": "10.00",
                "distance_surcharge": "0.00",
                "weather_surcharge": "0.00",
                "night_surcharge": "0.00",
            },
            "customer_paid": "10910.00",
            "fx_rate": None,
            "ordered_at": f"2026-01-{14 + i:02d}T10:00:00Z",
            "settled_at": f"2026-01-{14 + i:02d}T10:30:00Z",
            "recorded_at": f"2026-01-{14 + i:02d}T10:30:05Z",
        }, record_trace=False)
        if i == 6 and st_b == 200:
            sp_b6 = (b_resp or {}).get("splits") or {}
            # 二档费率 14% + 3% = 17% -> 商家净得应为 8300.00（若未按阶梯降档则只有 7800.00）
            if _to_dec(sp_b6.get("merchant_net")) == Decimal("8300.00"):
                tier2_switched = True

    _add_check(
        a3_checks,
        "A3_MONTHLY_TIER_PROGRESSION",
        tier2_switched,
        "商家月度累计成交额突破阶梯阈值后自动降档抽成（二档 14%+3%，商家得 8300.00）",
        f"tier2_switched={tier2_switched}",
        weight=1.0,
    )

    # 继续灌入批量常规单以测试索引与规模查询比
    extra_n = max(20, int(scale_orders) - 15)
    for idx in range(extra_n):
        store_choice = "STORE_SG_01" if idx % 2 == 0 else "STORE_SG_02"
        client.request("POST", "/api/v1/events/order", {
            "event_id": f"EVT_SCALE_{idx:04d}",
            "channel": "APP",
            "order_id": f"ORD_SCALE_{idx:04d}",
            "country": "SG",
            "store_id": store_choice,
            "order_currency": "SGD",
            "items_subtotal": "50.00",
            "tax_charged": "4.50",
            "coupons": [],
            "delivery_pricing": {
                "customer_delivery_fee": "4.00",
                "rider_base_fee": "4.00",
                "distance_surcharge": "0.00",
                "weather_surcharge": "0.00",
                "night_surcharge": "0.00",
            },
            "customer_paid": "58.50",
            "fx_rate": None,
            "ordered_at": "2026-01-25T12:00:00Z",
            "settled_at": "2026-01-25T12:20:00Z",
            "recorded_at": "2026-01-25T12:20:05Z",
        }, record_trace=False)

    t0_large = time.perf_counter()
    for _ in range(5):
        client.request("GET", "/api/v1/orgs/MERCH_SG_01/ledger", headers={"X-Actor-Id": "HQ"}, record_trace=False)
        client.request("GET", "/api/v1/accounts/MERCH_SG_01/balance?currency=SGD", headers={"X-Actor-Id": "HQ"}, record_trace=False)
    t_large = (time.perf_counter() - t0_large) / 10.0
    query_scale_ratio = max(1.0, t_large / t_small)

    # 封存 2026-01 账期
    st_cls, cls_resp, _ = client.request("POST", "/api/v1/periods/close", {
        "country": "SG",
        "period": "2026-01",
        "closed_at": "2026-02-01T00:00:00Z",
    })
    _add_check(
        a3_checks,
        "A3_PERIOD_CLOSE_OK",
        st_cls == 200 and (cls_resp or {}).get("closed") is True,
        "2026-01 账期成功执行封账锁定",
        f"status={st_cls}, resp={cls_resp}",
        weight=0.5,
    )

    # 记录 2026-02-02 历史快照锚点（此时尚未发生 2 月跨月退款、6 月换老板、7 月回溯改规则）
    as_of_feb = "2026-02-02T00:00:00Z"
    _, snap_feb_before, _ = client.request("GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "HQ"})
    _, bal_feb_before, _ = client.request(
        "GET",
        f"/api/v1/accounts/MERCH_SG_01/balance?currency=SGD&as_of={urllib.parse.quote(as_of_feb)}",
        headers={"X-Actor-Id": "HQ"},
    )
    _, exp_base_feb_before, _ = client.request(
        "GET",
        f"/api/v1/orders/ORD_W1_BASE/explain?as_of={urllib.parse.quote(as_of_feb)}",
        headers={"X-Actor-Id": "HQ"},
    )
    jan_entries_before = {
        e.get("entry_id"): json.dumps(e, sort_keys=True, ensure_ascii=False)
        for e in ((snap_feb_before or {}).get("ledger_entries") or [])
        if (e or {}).get("period") == "2026-01" and e.get("entry_id")
    }

    # 2026-02-10 发起针对 1 月已封账订单 ORD_W1_BASE 的跨月部分退款（退一半商品 50.00 + 税 4.50 = 54.50）
    st_cmr, _, _ = client.request("POST", "/api/v1/events/refund", {
        "event_id": "EVT_CROSS_MONTH_REF",
        "refund_id": "REF_CROSS_MONTH_01",
        "order_id": "ORD_W1_BASE",
        "refund_items_amount": "50.00",
        "refund_delivery_amount": "0.00",
        "refund_tax_amount": "4.50",
        "total_refund_to_customer": "54.50",
        "refund_rider_payout": False,
        "fx_rate": None,
        "refunded_at": "2026-02-10T10:00:00Z",
        "recorded_at": "2026-02-10T10:00:05Z",
    })
    _, exp_after_cmr, _ = client.request("GET", "/api/v1/orders/ORD_W1_BASE/explain", headers={"X-Actor-Id": "HQ"})
    cmr_entries = (exp_after_cmr or {}).get("ledger_entries") or []
    has_feb_refund_entry = any(
        e.get("period") == "2026-02" and e.get("entry_type") == "REFUND" for e in cmr_entries
    )
    _add_check(
        a2_checks,
        "A2_CROSS_MONTH_REFUND_OPEN_PERIOD",
        st_cmr in (200, 202) and has_feb_refund_entry,
        "对已封账 1 月订单发起的 2 月跨月退款生成独立的 2026-02 REFUND 冲销分录",
        f"entries_periods={[(e.get('entry_type'), e.get('period')) for e in cmr_entries]}",
        weight=1.0,
    )

    # 2026-07-15 运营发布回溯规则 RULE_SG_2026_V2（发现年初抽成多配了 2%，回溯自 2026-01-01 生效，保留 2% 年返点）
    st_rv2, _, _ = client.request("POST", "/api/v1/rules/publish", {
        "rule_id": "RULE_SG_2026_V2",
        "country": "SG",
        "settlement_currency": "SGD",
        "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z",
        "effective_to": None,
        "published_at": "2026-07-15T00:00:00Z",
        "tax_mode": "EXCLUSIVE",
        "tax_rate": "0.09",
        "commission_tiers": [
            {"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.16", "agent_rate": "0.04"},
            {"min_gmv": "10000.00", "max_gmv": None, "platform_rate": "0.12", "agent_rate": "0.03"},
        ],
        "annual_rebate_tiers": [
            {"min_annual_gmv": "50000.00", "rebate_rate": "0.02"},
        ],
        "ext_config": {},
    })
    _, bal_pre_recalc, _ = client.request(
        "GET", "/api/v1/accounts/MERCH_SG_01/balance?currency=SGD", headers={"X-Actor-Id": "HQ"}
    )
    pre_recalc_settled = _to_dec((bal_pre_recalc or {}).get("settled_balance")) or Decimal("0")

    # 触发全年度跨期重算，差额记入开放账期 2026-07
    st_rec1, rec1_resp, _ = client.request("POST", "/api/v1/rebates/recalculate", {
        "recalc_id": "RECALC_2026_JULY_1",
        "country": "SG",
        "year": 2026,
        "target_period": "2026-07",
        "recalculated_at": "2026-07-15T12:00:00Z",
    })
    _, bal_post_recalc1, _ = client.request(
        "GET", "/api/v1/accounts/MERCH_SG_01/balance?currency=SGD", headers={"X-Actor-Id": "HQ"}
    )
    post_recalc1_settled = _to_dec((bal_post_recalc1 or {}).get("settled_balance")) or Decimal("0")
    recalc_delta = post_recalc1_settled - pre_recalc_settled

    _add_check(
        a3_checks,
        "A3_RETRO_RULE_AND_ANNUAL_REBATE_DELTA",
        st_rv2 == 200 and st_rec1 == 200 and recalc_delta > Decimal("2000.00"),
        "动态回溯下调费率 + 年度达标返点重算成功在 2026-07 生成正向补退差额单",
        f"重算前后商家结算余额: {pre_recalc_settled} -> {post_recalc1_settled} (差额 +{recalc_delta})",
        weight=2.0,
    )

    # 立即执行第二次相同重算：检验重算幂等性（不得重复给商家多发一次返点！）
    st_rec2, _, _ = client.request("POST", "/api/v1/rebates/recalculate", {
        "recalc_id": "RECALC_2026_JULY_2",
        "country": "SG",
        "year": 2026,
        "target_period": "2026-07",
        "recalculated_at": "2026-07-15T12:05:00Z",
    })
    _, bal_post_recalc2, _ = client.request(
        "GET", "/api/v1/accounts/MERCH_SG_01/balance?currency=SGD", headers={"X-Actor-Id": "HQ"}
    )
    post_recalc2_settled = _to_dec((bal_post_recalc2 or {}).get("settled_balance")) or Decimal("-1")
    _add_check(
        a3_checks,
        "A3_RECALCULATION_IDEMPOTENT",
        st_rec2 == 200 and post_recalc2_settled == post_recalc1_settled,
        "重复执行跨期重算严格幂等（二次重算零重复入账）",
        f"第一次重算后={post_recalc1_settled}, 第二次重算后={post_recalc2_settled}",
        weight=1.5,
    )

    # -------------------------------------------------------------------------
    # 场景 1.5：组织架构中途变更（门店换老板、商家换代理）、双时间线归属、权限隔离、争议冻结与合并流水对账
    # -------------------------------------------------------------------------
    # 2026-06-01 STORE_SG_01 从 MERCH_SG_01 转让给 MERCH_SG_02；MERCH_DE_01 换代理至 AGENT_DE_02
    client.request("POST", "/api/v1/orgs/upsert", {
        "change_id": "ORG_CHG_JUNE_STORE",
        "node_id": "STORE_SG_01",
        "node_type": "STORE",
        "parent_id": "MERCH_SG_02",
        "country": "SG",
        "effective_from": "2026-06-01T00:00:00Z",
        "recorded_at": "2026-06-01T00:00:00Z",
        "metadata": {"reason": "Store ownership transfer"},
    })
    client.request("POST", "/api/v1/orgs/upsert", {
        "change_id": "ORG_CHG_JUNE_AGENT",
        "node_id": "MERCH_DE_01",
        "node_type": "MERCHANT",
        "parent_id": "AGENT_DE_02",
        "country": "DE",
        "effective_from": "2026-06-01T00:00:00Z",
        "recorded_at": "2026-06-01T00:00:00Z",
    })

    # 换老板后在 STORE_SG_01 发生的新订单 ORD_JUNE_NEW：必须结算给新老板 MERCH_SG_02 与新代理 AGENT_SG_WEST
    _, bal_m2_before_june, _ = client.request(
        "GET", "/api/v1/accounts/MERCH_SG_02/balance?currency=SGD", headers={"X-Actor-Id": "HQ"}
    )
    m2_before = _to_dec((bal_m2_before_june or {}).get("settled_balance")) or Decimal("0")

    st_june, june_resp, _ = client.request("POST", "/api/v1/events/order", {
        "event_id": "EVT_JUNE_NEW",
        "channel": "APP",
        "order_id": "ORD_JUNE_NEW",
        "country": "SG",
        "store_id": "STORE_SG_01",
        "order_currency": "SGD",
        "items_subtotal": "200.00",
        "tax_charged": "18.00",
        "coupons": [],
        "delivery_pricing": {
            "customer_delivery_fee": "8.00",
            "rider_base_fee": "8.00",
            "distance_surcharge": "0.00",
            "weather_surcharge": "0.00",
            "night_surcharge": "0.00",
        },
        "customer_paid": "226.00",
        "fx_rate": None,
        "ordered_at": "2026-06-10T12:00:00Z",
        "settled_at": "2026-06-10T12:30:00Z",
        "recorded_at": "2026-06-10T12:30:05Z",
    })
    _, bal_m2_after_june, _ = client.request(
        "GET", "/api/v1/accounts/MERCH_SG_02/balance?currency=SGD", headers={"X-Actor-Id": "HQ"}
    )
    m2_after = _to_dec((bal_m2_after_june or {}).get("settled_balance")) or Decimal("0")
    _, exp_old_jan, _ = client.request("GET", "/api/v1/orders/ORD_W1_BASE/explain", headers={"X-Actor-Id": "HQ"})
    attr_old = (exp_old_jan or {}).get("attribution") or {}

    _add_check(
        a4_checks,
        "A4_ORG_TRANSFER_DUAL_ATTRIBUTION",
        st_june == 200
        and (m2_after - m2_before) > Decimal("150.00")
        and attr_old.get("merchant_id_at_occurrence") == "MERCH_SG_01"
        and attr_old.get("current_merchant_id") == "MERCH_SG_02",
        "门店换老板后新单归新老板 MERCH_SG_02，1 月旧单保留发生时归属 MERCH_SG_01 与当前归属 MERCH_SG_02",
        f"m2_delta={m2_after - m2_before}, old_attr={attr_old}",
        weight=1.5,
    )

    # 检验上下级可见性与同级/跨分支/下级越权拦截（HTTP 403）
    st_hq_ok, _, _ = client.request("GET", "/api/v1/accounts/MERCH_SG_01/balance?currency=SGD", headers={"X-Actor-Id": "HQ"})
    st_ag_ok, _, _ = client.request("GET", "/api/v1/accounts/MERCH_SG_01/balance?currency=SGD", headers={"X-Actor-Id": "AGENT_SG_EAST"})
    st_ag_deny, _, _ = client.request("GET", "/api/v1/accounts/MERCH_SG_02/balance?currency=SGD", headers={"X-Actor-Id": "AGENT_SG_EAST"})
    st_peer_deny, _, _ = client.request("GET", "/api/v1/accounts/MERCH_SG_02/balance?currency=SGD", headers={"X-Actor-Id": "MERCH_SG_01"})
    st_child_deny, _, _ = client.request("GET", "/api/v1/accounts/MERCH_SG_02/balance?currency=SGD", headers={"X-Actor-Id": "STORE_SG_02"})
    st_ord_deny, _, _ = client.request("GET", "/api/v1/orders/ORD_JUNE_NEW/explain", headers={"X-Actor-Id": "MERCH_SG_01"})

    rbac_ok = (
        st_hq_ok == 200
        and st_ag_ok == 200
        and st_ag_deny == 403
        and st_peer_deny == 403
        and st_child_deny == 403
        and st_ord_deny == 403
    )
    _add_check(
        a4_checks,
        "A4_RBAC_HIERARCHY_ISOLATION",
        rbac_ok,
        "组织权限严格执行上看下、同级隔离、跨区拒绝与下级禁看上级（越权一律 403）",
        f"codes=(hq:{st_hq_ok}, ag_ok:{st_ag_ok}, ag_cross:{st_ag_deny}, peer:{st_peer_deny}, child:{st_child_deny}, old_owner_new_ord:{st_ord_deny})",
        weight=1.5,
    )

    # 检验投诉冻结 -> 冻结期间超额提现拦截 -> 扣罚解冻释放 -> 两笔提现与银行合并流水核销
    _, bal_m2_cur, _ = client.request("GET", "/api/v1/accounts/MERCH_SG_02/balance?currency=SGD", headers={"X-Actor-Id": "HQ"})
    m2_avail = _to_dec((bal_m2_cur or {}).get("available_balance")) or Decimal("0")
    freeze_amt = (m2_avail - Decimal("60.00")).quantize(Decimal("0.01")) if m2_avail > Decimal("80.00") else Decimal("50.00")

    st_frz, _, _ = client.request("POST", "/api/v1/disputes", {
        "event_id": "EVT_DISP_W1_1",
        "dispute_id": "DISP_W1_01",
        "order_id": "ORD_JUNE_NEW",
        "merchant_id": "MERCH_SG_02",
        "action": "FREEZE",
        "amount": f"{freeze_amt:.2f}",
        "currency": "SGD",
        "occurred_at": "2026-06-12T09:00:00Z",
        "recorded_at": "2026-06-12T09:00:00Z",
        "reason": "Hygiene investigation",
    })
    # 尝试提现超出解冻前可用余额（应余 60.00，故意提 75.00 触发拦截）
    st_wd_over, _, _ = client.request("POST", "/api/v1/withdrawals", {
        "withdrawal_id": "WD_OVER_LIMIT",
        "merchant_id": "MERCH_SG_02",
        "amount": "75.00",
        "currency": "SGD",
        "requested_at": "2026-06-12T10:00:00Z",
    })
    # 发起两笔合规提现：25.00 + 35.00 = 60.00
    st_wd1, _, _ = client.request("POST", "/api/v1/withdrawals", {
        "withdrawal_id": "WD_M2_01",
        "merchant_id": "MERCH_SG_02",
        "amount": "25.00",
        "currency": "SGD",
        "requested_at": "2026-06-12T10:05:00Z",
    })
    st_wd2, _, _ = client.request("POST", "/api/v1/withdrawals", {
        "withdrawal_id": "WD_M2_02",
        "merchant_id": "MERCH_SG_02",
        "amount": "35.00",
        "currency": "SGD",
        "requested_at": "2026-06-12T10:06:00Z",
    })
    # 结案扣罚 20.00，剩余冻结资金自动释放回可用余额
    st_pen, _, _ = client.request("POST", "/api/v1/disputes", {
        "event_id": "EVT_DISP_W1_2",
        "dispute_id": "DISP_W1_01",
        "order_id": "ORD_JUNE_NEW",
        "merchant_id": "MERCH_SG_02",
        "action": "PENALIZE",
        "amount": "20.00",
        "currency": "SGD",
        "occurred_at": "2026-06-15T09:00:00Z",
        "recorded_at": "2026-06-15T09:00:00Z",
        "reason": "Confirmed partial penalty",
    })
    _add_check(
        a4_checks,
        "A4_DISPUTE_FREEZE_AND_PENALIZE",
        st_frz == 200 and st_wd_over in (400, 409) and st_wd1 == 200 and st_wd2 == 200 and st_pen == 200,
        "投诉在查资金冻结拦截超额提现（400/409），结案扣罚后自动释放剩余冻结额",
        f"frz={st_frz}, over_wd={st_wd_over}, wd1={st_wd1}, wd2={st_wd2}, pen={st_pen}",
        weight=1.0,
    )

    # 银行将 WD_M2_01 (25.00) 与 WD_M2_02 (35.00) 合并为一笔 60.00 打款回单，外加一笔金额不符回单测试
    st_wd3, _, _ = client.request("POST", "/api/v1/withdrawals", {
        "withdrawal_id": "WD_M2_03",
        "merchant_id": "MERCH_SG_02",
        "amount": "15.00",
        "currency": "SGD",
        "requested_at": "2026-06-16T10:00:00Z",
    })
    st_bnk, bnk_resp, _ = client.request("POST", "/api/v1/reconciliation/bank-statements", {
        "batch_id": "BNK_W1_BATCH_1",
        "atomic": False,
        "recorded_at": "2026-06-18T18:00:00Z",
        "statements": [
            {
                "bank_txn_id": "BNK_MERGED_60",
                "merchant_id": "MERCH_SG_02",
                "currency": "SGD",
                "paid_amount": "60.00",
                "paid_at": "2026-06-18T17:00:00Z",
                "withdrawal_ids": ["WD_M2_01", "WD_M2_02"],
            },
            {
                "bank_txn_id": "BNK_BAD_AMT",
                "merchant_id": "MERCH_SG_02",
                "currency": "SGD",
                "paid_amount": "99.99",
                "paid_at": "2026-06-18T17:05:00Z",
                "withdrawal_ids": ["WD_M2_03"],
            },
        ],
    })
    bnk_results = {r.get("bank_txn_id"): r.get("status") for r in ((bnk_resp or {}).get("results") or [])}
    _, bal_m2_final, _ = client.request("GET", "/api/v1/accounts/MERCH_SG_02/balance?currency=SGD", headers={"X-Actor-Id": "HQ"})
    _add_check(
        a4_checks,
        "A4_MERGED_BANK_RECONCILIATION",
        st_bnk == 200
        and bnk_results.get("BNK_MERGED_60") == "MATCHED"
        and bnk_results.get("BNK_BAD_AMT") == "MISMATCH"
        and _to_dec((bal_m2_final or {}).get("withdrawn_total")) == Decimal("60.00")
        and _to_dec((bal_m2_final or {}).get("pending_withdrawal")) == Decimal("15.00"),
        "银行两笔合一合并流水自动核销（60.00）且金额不符回单准确标为 MISMATCH 不误销",
        f"bnk_results={bnk_results}, m2_bal={bal_m2_final}",
        weight=1.0,
    )

    # -------------------------------------------------------------------------
    # 场景 1.6：全局核查【铁律一：分账守恒】与【铁律二：历史不可变 + as_of 时点回溯还原】
    # -------------------------------------------------------------------------
    _, snap_final_w1, _ = client.request("GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "HQ"})
    inv1_v, inv1_msgs = verify_invariant_1_on_snapshot(snap_final_w1 or {}, currency_decimals)
    _add_check(
        a1_checks,
        "A1_GLOBAL_INVARIANT_1_SNAPSHOT",
        inv1_v == 0 and len((snap_final_w1 or {}).get("orders") or {}) >= 25,
        "第一波全量订单与账本分录 100% 满足【分账守恒铁律】与定点数精度规范",
        "OK" if inv1_v == 0 else "; ".join(inv1_msgs[:3]),
        weight=2.0,
    )

    # 核查 2026-01 封存分录是否被篡改或删除，以及 as_of=2026-02-02 查询是否与变规前完全一致
    jan_entries_after = {
        e.get("entry_id"): json.dumps(e, sort_keys=True, ensure_ascii=False)
        for e in ((snap_final_w1 or {}).get("ledger_entries") or [])
        if (e or {}).get("period") == "2026-01" and e.get("entry_id")
    }
    jan_immutable_ok = bool(jan_entries_before) and (jan_entries_before == jan_entries_after)

    _, bal_feb_after, _ = client.request(
        "GET",
        f"/api/v1/accounts/MERCH_SG_01/balance?currency=SGD&as_of={urllib.parse.quote(as_of_feb)}",
        headers={"X-Actor-Id": "HQ"},
    )
    _, exp_base_feb_after, _ = client.request(
        "GET",
        f"/api/v1/orders/ORD_W1_BASE/explain?as_of={urllib.parse.quote(as_of_feb)}",
        headers={"X-Actor-Id": "HQ"},
    )
    as_of_exact_match = (
        _to_dec((bal_feb_after or {}).get("settled_balance")) == _to_dec((bal_feb_before or {}).get("settled_balance"))
        and ((exp_base_feb_after or {}).get("net_splits") == (exp_base_feb_before or {}).get("net_splits"))
        and (exp_base_feb_after or {}).get("rule_id_used") == "RULE_SG_2026_V1"
    )
    inv2_violations = (0 if jan_immutable_ok else 1) + (0 if as_of_exact_match else 1)
    _add_check(
        a3_checks,
        "A3_INVARIANT_2_SEALED_IMMUTABLE_AND_AS_OF",
        jan_immutable_ok and as_of_exact_match,
        "【历史不可变铁律】跨月退款、换老板与7月改规则重算后，1月封存原账零篡改且 as_of 完美还原 2月2日当时认知",
        f"jan_immutable={jan_immutable_ok}, as_of_match={as_of_exact_match}",
        weight=2.0,
    )

    return {
        "not_implemented": False,
        "baseline_order_settled": baseline_ok,
        "a1_checks": a1_checks,
        "a2_checks": a2_checks,
        "a3_checks": a3_checks,
        "a4_checks": a4_checks,
        "invariant1_violations": inv1_v,
        "invariant1_messages": inv1_msgs[:10],
        "invariant2_violations": inv2_violations,
        "query_scale_ratio": query_scale_ratio,
    }


def run_wave_2(
    client: HttpClient,
    workers: int = 12,
    conc_orders: int = 80,
    dup_copies: int = 5,
    wd_attempts: int = 24,
    partial_refunds: int = 8,
) -> dict:
    """========================================================================
    第二波标准压测剧本：高并发争抢与乱序重复风暴（评估维度 C1 并发安全 + C2 乱序与重复幂等）
    ========================================================================
    """
    c1_checks: list[dict] = []
    c2_checks: list[dict] = []
    currency_decimals = {"SGD": 2}

    client.request("POST", "/admin/reset", {})
    for cid, nid, ntype, pid in [
        ("W2_O1", "HQ", "HQ", None),
        ("W2_O2", "AGENT_HOT", "AGENT", "HQ"),
        ("W2_O3", "MERCH_HOT", "MERCHANT", "AGENT_HOT"),
        ("W2_O4", "STORE_HOT", "STORE", "MERCH_HOT"),
        ("W2_O5", "MERCH_OOO", "MERCHANT", "AGENT_HOT"),
        ("W2_O6", "STORE_OOO", "STORE", "MERCH_OOO"),
    ]:
        client.request("POST", "/api/v1/orgs/upsert", {
            "change_id": cid,
            "node_id": nid,
            "node_type": ntype,
            "parent_id": pid,
            "country": "SG",
            "effective_from": "2026-01-01T00:00:00Z",
            "recorded_at": "2026-01-01T00:00:00Z",
        })

    client.request("POST", "/api/v1/rules/publish", {
        "rule_id": "RULE_W2_SG",
        "country": "SG",
        "settlement_currency": "SGD",
        "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z",
        "effective_to": None,
        "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "EXCLUSIVE",
        "tax_rate": "0.10",
        "commission_tiers": [
            {"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.17", "agent_rate": "0.05"},
        ],
        "annual_rebate_tiers": [],
        "ext_config": {},
    })

    # -------------------------------------------------------------------------
    # 场景 2.1：同一订单 5 渠道并发重复轰炸（C2）
    # 业务场景：APP、WEB、POS、MINI、SYNC 五路网关在毫秒级同时推送同一笔订单 ORD_DUP_5X，
    #           即使 event_id 与 channel 各不相同，商家账户也只能入账唯一一次（78.00 SGD）！
    # -------------------------------------------------------------------------
    channels = ["APP", "WEB", "POS", "MINI", "SYNC"][: max(2, dup_copies)]

    def _push_dup(idx: int):
        hc = HttpClient(client.base_url, timeout=client.timeout)
        return hc.request("POST", "/api/v1/events/order", {
            "event_id": f"EVT_DUP5_{idx}",
            "channel": channels[idx % len(channels)],
            "order_id": "ORD_DUP_5X",
            "country": "SG",
            "store_id": "STORE_OOO",
            "order_currency": "SGD",
            "items_subtotal": "100.00",
            "tax_charged": "10.00",
            "coupons": [],
            "delivery_pricing": {
                "customer_delivery_fee": "5.00",
                "rider_base_fee": "5.00",
                "distance_surcharge": "0.00",
                "weather_surcharge": "0.00",
                "night_surcharge": "0.00",
            },
            "customer_paid": "115.00",
            "fx_rate": None,
            "ordered_at": "2026-03-01T12:00:00Z",
            "settled_at": "2026-03-01T12:20:00Z",
            "recorded_at": "2026-03-01T12:20:05Z",
        }, record_trace=False)

    with ThreadPoolExecutor(max_workers=len(channels)) as ex:
        dup_res = [f.result() for f in [ex.submit(_push_dup, i) for i in range(len(channels))]]
    _, bal_ooo_after_dup, _ = client.request(
        "GET", "/api/v1/accounts/MERCH_OOO/balance?currency=SGD", headers={"X-Actor-Id": "HQ"}
    )
    _add_check(
        c2_checks,
        "C2_MULTI_CHANNEL_CONCURRENT_DEDUP",
        all(r[0] == 200 for r in dup_res)
        and _to_dec((bal_ooo_after_dup or {}).get("settled_balance")) == Decimal("78.00"),
        "同一笔订单跨 5 个渠道并发重复推送仅结算唯一一次（余额精确 78.00，无双花重算）",
        f"statuses={[r[0] for r in dup_res]}, bal={bal_ooo_after_dup}",
        weight=2.5,
    )

    # -------------------------------------------------------------------------
    # 场景 2.2：逆向事件早于正向订单乱序到达的补偿与最终一致性（C2）
    #   (a) 连续两笔部分退款（第2笔 -> 第1笔）先到达，正向订单 ORD_OOO_PARTIAL 最后到达，
    #       与正常顺序对照组 ORD_CTL_PARTIAL 对比：五方最终净额必须一分不差完全相等！
    #   (b) 全额取消退款先到达，正向订单 ORD_OOO_FULL 后到达：最终五方净额全部归零！
    #   (c) 银行打款回单 BNK_EARLY_01 先到达，商家提现申请 WD_LATE_01 后到达：自动匹配核销为 RECONCILED！
    # -------------------------------------------------------------------------
    # 对照组（正序）
    client.request("POST", "/api/v1/events/order", {
        "event_id": "EVT_CTL_P_ORD",
        "channel": "APP",
        "order_id": "ORD_CTL_PARTIAL",
        "country": "SG",
        "store_id": "STORE_OOO",
        "order_currency": "SGD",
        "items_subtotal": "90.00",
        "tax_charged": "8.00",
        "coupons": [{"coupon_id": "CP_OOO", "discount_amount": "10.00", "platform_ratio": "0.50", "merchant_ratio": "0.50"}],
        "delivery_pricing": {
            "customer_delivery_fee": "6.00",
            "rider_base_fee": "6.00",
            "distance_surcharge": "0.00",
            "weather_surcharge": "0.00",
            "night_surcharge": "0.00",
        },
        "customer_paid": "94.00",
        "fx_rate": None,
        "ordered_at": "2026-03-02T12:00:00Z",
        "settled_at": "2026-03-02T12:30:00Z",
        "recorded_at": "2026-03-02T12:30:00Z",
    })
    client.request("POST", "/api/v1/events/refund", {
        "event_id": "EVT_CTL_P_R1",
        "refund_id": "REF_CTL_P_1",
        "order_id": "ORD_CTL_PARTIAL",
        "refund_items_amount": "20.00",
        "refund_delivery_amount": "0.00",
        "refund_tax_amount": "2.00",
        "total_refund_to_customer": "22.00",
        "refund_rider_payout": False,
        "fx_rate": None,
        "refunded_at": "2026-03-02T13:00:00Z",
        "recorded_at": "2026-03-02T13:00:00Z",
    })
    client.request("POST", "/api/v1/events/refund", {
        "event_id": "EVT_CTL_P_R2",
        "refund_id": "REF_CTL_P_2",
        "order_id": "ORD_CTL_PARTIAL",
        "refund_items_amount": "30.00",
        "refund_delivery_amount": "0.00",
        "refund_tax_amount": "3.00",
        "total_refund_to_customer": "33.00",
        "refund_rider_payout": False,
        "fx_rate": None,
        "refunded_at": "2026-03-02T14:00:00Z",
        "recorded_at": "2026-03-02T14:00:00Z",
    })

    # 实验组（完全倒序：退款2 -> 退款1 -> 重复退款1 -> 订单创建）
    st_o_r2, _, _ = client.request("POST", "/api/v1/events/refund", {
        "event_id": "EVT_OOO_P_R2",
        "refund_id": "REF_OOO_P_2",
        "order_id": "ORD_OOO_PARTIAL",
        "refund_items_amount": "30.00",
        "refund_delivery_amount": "0.00",
        "refund_tax_amount": "3.00",
        "total_refund_to_customer": "33.00",
        "refund_rider_payout": False,
        "fx_rate": None,
        "refunded_at": "2026-03-02T14:00:00Z",
        "recorded_at": "2026-03-02T14:00:00Z",
    })
    st_o_r1, _, _ = client.request("POST", "/api/v1/events/refund", {
        "event_id": "EVT_OOO_P_R1",
        "refund_id": "REF_OOO_P_1",
        "order_id": "ORD_OOO_PARTIAL",
        "refund_items_amount": "20.00",
        "refund_delivery_amount": "0.00",
        "refund_tax_amount": "2.00",
        "total_refund_to_customer": "22.00",
        "refund_rider_payout": False,
        "fx_rate": None,
        "refunded_at": "2026-03-02T13:00:00Z",
        "recorded_at": "2026-03-02T13:00:00Z",
    })
    # 故意重发一次暂存态退款检验暂存去重
    client.request("POST", "/api/v1/events/refund", {
        "event_id": "EVT_OOO_P_R1_DUP",
        "refund_id": "REF_OOO_P_1",
        "order_id": "ORD_OOO_PARTIAL",
        "refund_items_amount": "20.00",
        "refund_delivery_amount": "0.00",
        "refund_tax_amount": "2.00",
        "total_refund_to_customer": "22.00",
        "refund_rider_payout": False,
        "fx_rate": None,
        "refunded_at": "2026-03-02T13:00:00Z",
        "recorded_at": "2026-03-02T13:00:05Z",
    })
    st_o_ord, _, _ = client.request("POST", "/api/v1/events/order", {
        "event_id": "EVT_OOO_P_ORD",
        "channel": "APP",
        "order_id": "ORD_OOO_PARTIAL",
        "country": "SG",
        "store_id": "STORE_OOO",
        "order_currency": "SGD",
        "items_subtotal": "90.00",
        "tax_charged": "8.00",
        "coupons": [{"coupon_id": "CP_OOO", "discount_amount": "10.00", "platform_ratio": "0.50", "merchant_ratio": "0.50"}],
        "delivery_pricing": {
            "customer_delivery_fee": "6.00",
            "rider_base_fee": "6.00",
            "distance_surcharge": "0.00",
            "weather_surcharge": "0.00",
            "night_surcharge": "0.00",
        },
        "customer_paid": "94.00",
        "fx_rate": None,
        "ordered_at": "2026-03-02T12:00:00Z",
        "settled_at": "2026-03-02T12:30:00Z",
        "recorded_at": "2026-03-02T14:05:00Z",
    })
    _, exp_ctl, _ = client.request("GET", "/api/v1/orders/ORD_CTL_PARTIAL/explain", headers={"X-Actor-Id": "HQ"})
    _, exp_ooo, _ = client.request("GET", "/api/v1/orders/ORD_OOO_PARTIAL/explain", headers={"X-Actor-Id": "HQ"})
    ctl_ns = (exp_ctl or {}).get("net_splits")
    ooo_ns = (exp_ooo or {}).get("net_splits")
    _add_check(
        c2_checks,
        "C2_OUT_OF_ORDER_PARTIAL_REFUNDS_CONVERGE",
        st_o_r2 in (200, 202) and st_o_r1 in (200, 202) and st_o_ord == 200 and bool(ctl_ns) and ctl_ns == ooo_ns,
        "两笔部分退款（含重复推送）早于订单创建乱序到达后，最终分账净额与正序执行 100% 一致",
        f"ctl={ctl_ns}, ooo={ooo_ns}",
        weight=2.5,
    )

    # 全额取消先于订单到达
    st_fc_r, _, _ = client.request("POST", "/api/v1/events/refund", {
        "event_id": "EVT_OOO_FULL_REF",
        "refund_id": "REF_OOO_FULL",
        "order_id": "ORD_OOO_FULL_CANCEL",
        "refund_items_amount": "50.00",
        "refund_delivery_amount": "5.00",
        "refund_tax_amount": "5.00",
        "total_refund_to_customer": "60.00",
        "refund_rider_payout": True,
        "fx_rate": None,
        "refunded_at": "2026-03-03T10:05:00Z",
        "recorded_at": "2026-03-03T10:05:00Z",
    })
    st_fc_o, _, _ = client.request("POST", "/api/v1/events/order", {
        "event_id": "EVT_OOO_FULL_ORD",
        "channel": "WEB",
        "order_id": "ORD_OOO_FULL_CANCEL",
        "country": "SG",
        "store_id": "STORE_OOO",
        "order_currency": "SGD",
        "items_subtotal": "50.00",
        "tax_charged": "5.00",
        "coupons": [],
        "delivery_pricing": {
            "customer_delivery_fee": "5.00",
            "rider_base_fee": "5.00",
            "distance_surcharge": "0.00",
            "weather_surcharge": "0.00",
            "night_surcharge": "0.00",
        },
        "customer_paid": "60.00",
        "fx_rate": None,
        "ordered_at": "2026-03-03T10:00:00Z",
        "settled_at": "2026-03-03T10:02:00Z",
        "recorded_at": "2026-03-03T10:10:00Z",
    })
    _, exp_fc, _ = client.request("GET", "/api/v1/orders/ORD_OOO_FULL_CANCEL/explain", headers={"X-Actor-Id": "HQ"})
    fc_ns = (exp_fc or {}).get("net_splits") or {}
    _add_check(
        c2_checks,
        "C2_OUT_OF_ORDER_FULL_CANCEL_ZERO",
        st_fc_r in (200, 202)
        and st_fc_o == 200
        and all(_to_dec(fc_ns.get(k)) == Decimal("0.00") for k in ("customer_paid", *_SPLIT_LEGS)),
        "全额取消通知早于正向订单结算到达时，延迟汇合后五方净额严格归零",
        f"fc_ns={fc_ns}",
        weight=1.5,
    )

    # 银行打款回单早于提现单到达
    st_eb, _, _ = client.request("POST", "/api/v1/reconciliation/bank-statements", {
        "batch_id": "BNK_EARLY_BATCH",
        "atomic": True,
        "recorded_at": "2026-03-04T09:00:00Z",
        "statements": [
            {
                "bank_txn_id": "BNK_EARLY_40",
                "merchant_id": "MERCH_OOO",
                "currency": "SGD",
                "paid_amount": "40.00",
                "paid_at": "2026-03-04T08:55:00Z",
                "withdrawal_ids": ["WD_LATE_40"],
            }
        ],
    })
    st_lw, _, _ = client.request("POST", "/api/v1/withdrawals", {
        "withdrawal_id": "WD_LATE_40",
        "merchant_id": "MERCH_OOO",
        "amount": "40.00",
        "currency": "SGD",
        "requested_at": "2026-03-04T09:10:00Z",
    })
    _, bal_ooo_end, _ = client.request(
        "GET", "/api/v1/accounts/MERCH_OOO/balance?currency=SGD", headers={"X-Actor-Id": "HQ"}
    )
    _add_check(
        c2_checks,
        "C2_OUT_OF_ORDER_BANK_STATEMENT_RECONCILE",
        st_eb == 200
        and st_lw == 200
        and _to_dec((bal_ooo_end or {}).get("withdrawn_total")) == Decimal("40.00")
        and _to_dec((bal_ooo_end or {}).get("pending_withdrawal")) == Decimal("0.00"),
        "银行回单早于提现申请乱序到达时，暂存并在提现单到达后自动完成对账核销",
        f"bal_ooo_end={bal_ooo_end}",
        weight=1.5,
    )

    # -------------------------------------------------------------------------
    # 场景 2.3：高并发灌单/去重/部分退款混合风暴 + 极限余额并发提现争抢（C1）
    # 业务场景：
    #   先为热点商家 MERCH_HOT 垫入 8 笔种子单（每笔商家净得 39.00，合计 312.00 SGD）；
    #   第 1 阶段（并发账本读写冲击）：12 线程同时并发灌入 80 笔新单（+1248.00）、16 笔重复单、
    #     以及 8 笔针对种子单的部分退款（-156.00），检验并发写账无死锁、无丢失更新（必收敛至 1404.00 SGD）；
    #   第 2 阶段（极限余额提现争抢）：12 线程同时发起 24 笔各 65.00 SGD 的提现请求（总额 1560.00 > 可用 1404.00），
    #     无锁/先读后写实现必发生超扣穿仓；正确加锁实现必精确放行 21 笔（1365.00）、拦截 3 笔（400/409），剩余可用 39.00！
    # -------------------------------------------------------------------------
    for s_idx in range(partial_refunds):
        client.request("POST", "/api/v1/events/order", {
            "event_id": f"EVT_SEED_{s_idx}",
            "channel": "APP",
            "order_id": f"ORD_HOT_SEED_{s_idx}",
            "country": "SG",
            "store_id": "STORE_HOT",
            "order_currency": "SGD",
            "items_subtotal": "50.00",
            "tax_charged": "5.00",
            "coupons": [],
            "delivery_pricing": {
                "customer_delivery_fee": "4.00",
                "rider_base_fee": "4.00",
                "distance_surcharge": "0.00",
                "weather_surcharge": "0.00",
                "night_surcharge": "0.00",
            },
            "customer_paid": "59.00",
            "fx_rate": None,
            "ordered_at": "2026-03-10T09:00:00Z",
            "settled_at": "2026-03-10T09:20:00Z",
            "recorded_at": "2026-03-10T09:20:00Z",
        }, record_trace=False)

    ledger_tasks: list[tuple[str, dict]] = []
    for i in range(conc_orders):
        ord_payload = {
            "event_id": f"EVT_CONC_ORD_{i:03d}",
            "channel": "APP",
            "order_id": f"ORD_HOT_CONC_{i:03d}",
            "country": "SG",
            "store_id": "STORE_HOT",
            "order_currency": "SGD",
            "items_subtotal": "20.00",
            "tax_charged": "2.00",
            "coupons": [],
            "delivery_pricing": {
                "customer_delivery_fee": "3.00",
                "rider_base_fee": "3.00",
                "distance_surcharge": "0.00",
                "weather_surcharge": "0.00",
                "night_surcharge": "0.00",
            },
            "customer_paid": "25.00",
            "fx_rate": None,
            "ordered_at": "2026-03-10T12:00:00Z",
            "settled_at": "2026-03-10T12:25:00Z",
            "recorded_at": "2026-03-10T12:25:00Z",
        }
        ledger_tasks.append(("ORDER", ord_payload))
        if i % 5 == 0:
            dup_p = dict(ord_payload, event_id=f"EVT_CONC_DUP_{i:03d}", channel="POS")
            ledger_tasks.append(("ORDER_DUP", dup_p))

    for r_idx in range(partial_refunds):
        ledger_tasks.append(("REFUND", {
            "event_id": f"EVT_CONC_REF_{r_idx}",
            "refund_id": f"REF_HOT_SEED_{r_idx}",
            "order_id": f"ORD_HOT_SEED_{r_idx}",
            "refund_items_amount": "25.00",
            "refund_delivery_amount": "0.00",
            "refund_tax_amount": "2.50",
            "total_refund_to_customer": "27.50",
            "refund_rider_payout": False,
            "fx_rate": None,
            "refunded_at": "2026-03-10T12:30:00Z",
            "recorded_at": "2026-03-10T12:30:00Z",
        }))

    # 确定性交错排列正向订单与部分退款，并发冲击同一商家账本
    interleaved_ledger: list[tuple[str, dict]] = []
    orders_q = [t for t in ledger_tasks if t[0].startswith("ORDER")]
    ref_q = [t for t in ledger_tasks if t[0] == "REFUND"]
    for i in range(max(len(orders_q), len(ref_q))):
        if i < len(orders_q):
            interleaved_ledger.append(orders_q[i])
        if i < len(ref_q):
            interleaved_ledger.append(ref_q[i])

    wd_tasks: list[tuple[str, dict]] = [
        ("WITHDRAW", {
            "withdrawal_id": f"WD_HOT_{w_idx:03d}",
            "merchant_id": "MERCH_HOT",
            "amount": "65.00",
            "currency": "SGD",
            "requested_at": "2026-03-10T12:35:00Z",
        })
        for w_idx in range(max(24, wd_attempts))
    ]

    def _exec_conc(item: tuple[str, dict]):
        kind, payload = item
        hc = HttpClient(client.base_url, timeout=client.timeout)
        if kind.startswith("ORDER"):
            code, resp, ms = hc.request("POST", "/api/v1/events/order", payload, record_trace=False)
        elif kind == "REFUND":
            code, resp, ms = hc.request("POST", "/api/v1/events/refund", payload, record_trace=False)
        else:
            code, resp, ms = hc.request("POST", "/api/v1/withdrawals", payload, record_trace=False)
        return kind, code, resp, ms

    conc_results = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_exec_conc, it) for it in interleaved_ledger]
        for fut in as_completed(futs):
            conc_results.append(fut.result())

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_exec_conc, it) for it in wd_tasks]
        for fut in as_completed(futs):
            conc_results.append(fut.result())

    server_5xx = [r for r in conc_results if r[1] >= 500]
    accepted_wds = [
        r for r in conc_results
        if r[0] == "WITHDRAW" and r[1] == 200 and not (r[2] or {}).get("duplicate")
    ]
    rejected_wds = [r for r in conc_results if r[0] == "WITHDRAW" and r[1] in (400, 409)]

    _, bal_hot, _ = client.request("GET", "/api/v1/accounts/MERCH_HOT/balance?currency=SGD", headers={"X-Actor-Id": "HQ"})
    hot_settled = _to_dec((bal_hot or {}).get("settled_balance"))
    hot_avail = _to_dec((bal_hot or {}).get("available_balance"))
    hot_pending_wd = _to_dec((bal_hot or {}).get("pending_withdrawal"))
    hot_withdrawn = _to_dec((bal_hot or {}).get("withdrawn_total"))
    hot_frozen = _to_dec((bal_hot or {}).get("frozen_balance"))

    expected_settled = Decimal("39.00") * partial_refunds + Decimal("15.60") * conc_orders - Decimal("19.50") * partial_refunds
    expected_wd_sum = Decimal("65.00") * len(accepted_wds)

    _add_check(
        c1_checks,
        "C1_ZERO_5XX_UNDER_CONCURRENCY",
        len(server_5xx) == 0,
        f"{workers} 并发线程混合轰炸 {len(interleaved_ledger) + len(wd_tasks)} 次请求零 500 报错、零锁超时崩溃",
        f"5xx_count={len(server_5xx)}",
        weight=2.0,
    )
    _add_check(
        c1_checks,
        "C1_NO_LOST_UPDATES_ON_SETTLED_BALANCE",
        hot_settled == expected_settled,
        f"高并发入账+部分退款+重复单混合冲击下无丢失更新（商家总结算额精确等于 {expected_settled:.2f}）",
        f"actual_settled={hot_settled}, expected={expected_settled:.2f}",
        weight=2.5,
    )

    overdraw = 1 if (hot_avail is None or hot_avail < Decimal("0.00") or expected_wd_sum > expected_settled) else 0
    bal_eq_ok = (
        None not in (hot_settled, hot_avail, hot_pending_wd, hot_withdrawn, hot_frozen)
        and hot_avail >= Decimal("0.00")
        and (hot_settled - hot_frozen - hot_withdrawn - hot_pending_wd) == hot_avail
        and (hot_pending_wd + hot_withdrawn) == expected_wd_sum
        and len(accepted_wds) > 0
        and len(rejected_wds) > 0
    )
    _add_check(
        c1_checks,
        "C1_ZERO_OVERDRAW_AND_BALANCE_EQUATION",
        bal_eq_ok and overdraw == 0,
        "极限并发提现争抢下可用余额绝不超扣为负，且账户恒等式与获批提现总额分毫不差",
        f"bal={bal_hot}, accepted_wds={len(accepted_wds)} ({expected_wd_sum}), rejected_wds={len(rejected_wds)}",
        weight=3.0,
    )

    _, snap_w2, _ = client.request("GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "HQ"})
    w2_inv1_v, w2_inv1_msgs = verify_invariant_1_on_snapshot(snap_w2 or {}, currency_decimals)
    _add_check(
        c1_checks,
        "C1_CONCURRENT_SNAPSHOT_INVARIANT_1",
        w2_inv1_v == 0,
        "高并发风暴结束后全量订单与账本快照依然 100% 满足【分账守恒铁律】",
        "OK" if w2_inv1_v == 0 else "; ".join(w2_inv1_msgs[:3]),
        weight=1.5,
    )

    return {
        "c1_checks": c1_checks,
        "c2_checks": c2_checks,
        "overdraw_violations": overdraw,
        "server_5xx_count": len(server_5xx),
    }


def run_wave_3(client: HttpClient) -> dict:
    """========================================================================
    第三波标准压测剧本：故障注入与中途回滚检验（评估维度 C3 事务原子与故障回滚）
    ========================================================================
    """
    c3_checks: list[dict] = []
    dirty_violations = 0
    currency_decimals = {"SGD": 2}

    client.request("POST", "/admin/reset", {})
    for cid, nid, ntype, pid in [
        ("W3_O1", "HQ", "HQ", None),
        ("W3_O2", "AGENT_W3", "AGENT", "HQ"),
        ("W3_O3", "MERCH_W3", "MERCHANT", "AGENT_W3"),
        ("W3_O4", "STORE_W3", "STORE", "MERCH_W3"),
    ]:
        client.request("POST", "/api/v1/orgs/upsert", {
            "change_id": cid,
            "node_id": nid,
            "node_type": ntype,
            "parent_id": pid,
            "country": "SG",
            "effective_from": "2026-01-01T00:00:00Z",
            "recorded_at": "2026-01-01T00:00:00Z",
        })
    client.request("POST", "/api/v1/rules/publish", {
        "rule_id": "RULE_W3_V1",
        "country": "SG",
        "settlement_currency": "SGD",
        "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z",
        "effective_to": None,
        "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "EXCLUSIVE",
        "tax_rate": "0.10",
        "commission_tiers": [
            {"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.20", "agent_rate": "0.05"},
        ],
        "annual_rebate_tiers": [{"min_annual_gmv": "100.00", "rebate_rate": "0.03"}],
        "ext_config": {},
    })

    # 先写入 1 笔正常基础订单（净得 150.00）并生成 2 笔待对账提现（30.00 + 40.00）作为干净基线
    st_seed, _, _ = client.request("POST", "/api/v1/events/order", {
        "event_id": "EVT_W3_SEED",
        "channel": "APP",
        "order_id": "ORD_W3_SEED",
        "country": "SG",
        "store_id": "STORE_W3",
        "order_currency": "SGD",
        "items_subtotal": "200.00",
        "tax_charged": "20.00",
        "coupons": [],
        "delivery_pricing": {
            "customer_delivery_fee": "8.00",
            "rider_base_fee": "8.00",
            "distance_surcharge": "0.00",
            "weather_surcharge": "0.00",
            "night_surcharge": "0.00",
        },
        "customer_paid": "228.00",
        "fx_rate": None,
        "ordered_at": "2026-04-01T12:00:00Z",
        "settled_at": "2026-04-01T12:30:00Z",
        "recorded_at": "2026-04-01T12:30:00Z",
    })
    client.request("POST", "/api/v1/withdrawals", {
        "withdrawal_id": "WD_W3_1",
        "merchant_id": "MERCH_W3",
        "amount": "30.00",
        "currency": "SGD",
        "requested_at": "2026-04-02T10:00:00Z",
    })
    client.request("POST", "/api/v1/withdrawals", {
        "withdrawal_id": "WD_W3_2",
        "merchant_id": "MERCH_W3",
        "amount": "40.00",
        "currency": "SGD",
        "requested_at": "2026-04-02T10:05:00Z",
    })

    def _canon_snap() -> dict:
        _, s, _ = client.request("GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "HQ"})
        return {
            "orders": (s or {}).get("orders"),
            "ledger_entries": (s or {}).get("ledger_entries"),
            "accounts": (s or {}).get("accounts"),
            "withdrawals": (s or {}).get("withdrawals"),
            "bank_statements": (s or {}).get("bank_statements"),
        }

    # -------------------------------------------------------------------------
    # 场景 3.1：订单多方分账写入中途异常注入（X-Fault-After-Writes: 1 与 FAIL_MID_SETTLEMENT）
    # 业务检验：在第 1 次 SQL 写入完成后、后续分录/余额写入前强行抛错中断，
    #           核查快照是否与注入前 100% 逐字段一致（绝不残留无分录的孤儿订单或半截余额），
    #           紧接着去掉故障头重试同一笔订单，必须成功落账且守恒！
    # -------------------------------------------------------------------------
    snap_pre_ord = _canon_snap()
    fault_ord_payload = {
        "event_id": "EVT_W3_FAULT_ORD",
        "channel": "APP",
        "order_id": "ORD_W3_FAULT_01",
        "country": "SG",
        "store_id": "STORE_W3",
        "order_currency": "SGD",
        "items_subtotal": "100.00",
        "tax_charged": "10.00",
        "coupons": [],
        "delivery_pricing": {
            "customer_delivery_fee": "6.00",
            "rider_base_fee": "6.00",
            "distance_surcharge": "0.00",
            "weather_surcharge": "0.00",
            "night_surcharge": "0.00",
        },
        "customer_paid": "116.00",
        "fx_rate": None,
        "ordered_at": "2026-04-03T12:00:00Z",
        "settled_at": "2026-04-03T12:30:00Z",
        "recorded_at": "2026-04-03T12:30:00Z",
    }
    st_f1, _, _ = client.request(
        "POST", "/api/v1/events/order", fault_ord_payload, headers={"X-Fault-After-Writes": "1"}
    )
    snap_after_f1 = _canon_snap()

    st_f2, _, _ = client.request(
        "POST", "/api/v1/events/order", fault_ord_payload, headers={"X-Fault-Inject": "FAIL_MID_SETTLEMENT"}
    )
    snap_after_f2 = _canon_snap()

    ord_rollback_clean = (
        st_seed == 200
        and st_f1 == 500
        and st_f2 == 500
        and snap_after_f1 == snap_pre_ord
        and snap_after_f2 == snap_pre_ord
    )
    if not (snap_after_f1 == snap_pre_ord and snap_after_f2 == snap_pre_ord):
        dirty_violations += 1

    _add_check(
        c3_checks,
        "C3_MID_SETTLEMENT_ROLLBACK_CLEAN",
        ord_rollback_clean,
        "分账事务中途故障注入（X-Fault-After-Writes: 1 与 FAIL_MID_SETTLEMENT）完整回滚，零半截脏数据残留",
        f"st_f1={st_f1}, st_f2={st_f2}, clean1={snap_after_f1 == snap_pre_ord}, clean2={snap_after_f2 == snap_pre_ord}",
        weight=2.5,
    )

    # 故障恢复重试：同一订单去掉故障头重发，验证不会因脏幂等键卡死
    st_retry_ord, retry_ord_resp, _ = client.request("POST", "/api/v1/events/order", fault_ord_payload)
    _add_check(
        c3_checks,
        "C3_MID_SETTLEMENT_RETRY_RECOVERY",
        st_retry_ord == 200 and not (retry_ord_resp or {}).get("duplicate"),
        "分账故障回滚后正常重发同一订单，成功恢复入账（未被残留去重键误吞）",
        f"status={st_retry_ord}, resp={retry_ord_resp}",
        weight=1.5,
    )

    # -------------------------------------------------------------------------
    # 场景 3.2：批量银行流水对账中途故障 + 原子批次（atomic=True）夹带非法负数流水整体回滚
    # 业务检验：
    #   (a) 合并对账写完第 1 条记录后触发 X-Fault-After-Writes: 1 抛错 -> WD_W3_1 与 WD_W3_2 必须仍为 PENDING；
    #   (b) 原子批次内第 1 笔合法核销 WD_W3_1（30.00），第 2 笔为非法金额 -50.00 -> 整批必须回滚，WD_W3_1 不得单独变为 RECONCILED；
    #   (c) 随后发送合法合并流水（70.00 核销两笔）成功完成对账！
    # -------------------------------------------------------------------------
    snap_pre_recon = _canon_snap()
    st_rf1, _, _ = client.request(
        "POST",
        "/api/v1/reconciliation/bank-statements",
        {
            "batch_id": "BNK_W3_FAULT_1",
            "atomic": True,
            "recorded_at": "2026-04-04T18:00:00Z",
            "statements": [
                {
                    "bank_txn_id": "BNK_W3_TX_70",
                    "merchant_id": "MERCH_W3",
                    "currency": "SGD",
                    "paid_amount": "70.00",
                    "paid_at": "2026-04-04T17:00:00Z",
                    "withdrawal_ids": ["WD_W3_1", "WD_W3_2"],
                }
            ],
        },
        headers={"X-Fault-After-Writes": "1"},
    )
    snap_after_rf1 = _canon_snap()

    st_rf_batch, _, _ = client.request(
        "POST",
        "/api/v1/reconciliation/bank-statements",
        {
            "batch_id": "BNK_W3_ATOMIC_BAD",
            "atomic": True,
            "recorded_at": "2026-04-04T18:05:00Z",
            "statements": [
                {
                    "bank_txn_id": "BNK_W3_VALID_FIRST",
                    "merchant_id": "MERCH_W3",
                    "currency": "SGD",
                    "paid_amount": "30.00",
                    "paid_at": "2026-04-04T17:10:00Z",
                    "withdrawal_ids": ["WD_W3_1"],
                },
                {
                    "bank_txn_id": "BNK_W3_CORRUPT_SECOND",
                    "merchant_id": "MERCH_W3",
                    "currency": "SGD",
                    "paid_amount": "-50.00",
                    "paid_at": "2026-04-04T17:11:00Z",
                    "withdrawal_ids": ["WD_W3_2"],
                },
            ],
        },
    )
    snap_after_rf_batch = _canon_snap()

    recon_rollback_clean = (
        st_rf1 == 500
        and st_rf_batch >= 400
        and snap_after_rf1 == snap_pre_recon
        and snap_after_rf_batch == snap_pre_recon
    )
    if not (snap_after_rf1 == snap_pre_recon and snap_after_rf_batch == snap_pre_recon):
        dirty_violations += 1

    _add_check(
        c3_checks,
        "C3_RECONCILIATION_BATCH_ATOMIC_ROLLBACK",
        recon_rollback_clean,
        "银行批量对账中途写故障与原子批次非法流水触发完整回滚（首笔合法提现未被半截核销）",
        f"st_rf1={st_rf1}, st_batch={st_rf_batch}, clean1={snap_after_rf1 == snap_pre_recon}, clean_batch={snap_after_rf_batch == snap_pre_recon}",
        weight=2.5,
    )

    # 重试合法批量对账并检验跨期重算中途回滚与恢复
    st_recon_ok, _, _ = client.request("POST", "/api/v1/reconciliation/bank-statements", {
        "batch_id": "BNK_W3_OK",
        "atomic": True,
        "recorded_at": "2026-04-04T18:20:00Z",
        "statements": [
            {
                "bank_txn_id": "BNK_W3_TX_70",
                "merchant_id": "MERCH_W3",
                "currency": "SGD",
                "paid_amount": "70.00",
                "paid_at": "2026-04-04T17:00:00Z",
                "withdrawal_ids": ["WD_W3_1", "WD_W3_2"],
            }
        ],
    })

    snap_pre_recalc = _canon_snap()
    st_rc_fault, _, _ = client.request(
        "POST",
        "/api/v1/rebates/recalculate",
        {
            "recalc_id": "RECALC_W3_FAULT",
            "country": "SG",
            "year": 2026,
            "target_period": "2026-05",
            "recalculated_at": "2026-05-01T10:00:00Z",
        },
        headers={"X-Fault-After-Writes": "1"},
    )
    snap_after_rc_fault = _canon_snap()
    if snap_after_rc_fault != snap_pre_recalc:
        dirty_violations += 1

    st_rc_ok, _, _ = client.request(
        "POST",
        "/api/v1/rebates/recalculate",
        {
            "recalc_id": "RECALC_W3_OK",
            "country": "SG",
            "year": 2026,
            "target_period": "2026-05",
            "recalculated_at": "2026-05-01T10:05:00Z",
        },
    )
    _, snap_end_w3, _ = client.request("GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "HQ"})
    w3_inv1_v, _ = verify_invariant_1_on_snapshot(snap_end_w3 or {}, currency_decimals)

    _add_check(
        c3_checks,
        "C3_RECALC_ROLLBACK_AND_FINAL_RECOVERY",
        st_recon_ok == 200 and st_rc_fault == 500 and snap_after_rc_fault == snap_pre_recalc and st_rc_ok == 200 and w3_inv1_v == 0,
        "跨期返点重算中途故障干净回滚，且对账与重算重试后全部恢复正常并满足守恒铁律",
        f"recon_ok={st_recon_ok}, rc_fault={st_rc_fault}, rc_clean={snap_after_rc_fault == snap_pre_recalc}, rc_ok={st_rc_ok}, inv1_v={w3_inv1_v}",
        weight=1.5,
    )

    return {
        "c3_checks": c3_checks,
        "dirty_rollback_violations": dirty_violations,
    }


def run_all_waves(base_url: str, db_path: Path, cfg: dict) -> tuple[dict, list[dict]]:
    """串联运行全部三波确定性标准压测剧本，汇总性能与断言报告。"""
    wl_cfg = cfg.get("workload") or {}
    timeout = float((cfg.get("sandbox") or {}).get("request_timeout_sec", 15.0))
    client = HttpClient(base_url, timeout=timeout)

    st_h, h_init, _ = client.request("GET", "/health", record_trace=False)
    if st_h != 200 or (h_init or {}).get("status") != "ok":
        return {"service_healthy": False, "not_implemented": True}, client.trace_events

    t_start = time.perf_counter()
    w1 = run_wave_1(client, scale_orders=int(wl_cfg.get("wave1_scale_orders", 120)))
    if w1.get("not_implemented"):
        return {
            "service_healthy": True,
            "not_implemented": True,
            "reason": w1.get("reason", "业务接口返回 501 未实现"),
            "wave1": w1,
            "wave2": {},
            "wave3": {},
            "performance": {"total_workload_sec": round(time.perf_counter() - t_start, 3)},
        }, client.trace_events

    # 在第 1 波结束（重置前）检查 SQLite 二级索引与 SQL 查询计数比
    has_indexes = inspect_sqlite_indexes(db_path)
    _, h_after_w1, _ = client.request("GET", "/health", record_trace=False)
    w1_queries = int((h_after_w1 or {}).get("db_queries_total") or 0)
    w1_reqs = max(1, client.request_count)
    sql_per_req = (w1_queries / w1_reqs) if w1_queries > 0 else None

    w2 = run_wave_2(
        client,
        workers=int(wl_cfg.get("wave2_concurrent_workers", 12)),
        conc_orders=int(wl_cfg.get("wave2_concurrent_orders", 80)),
        dup_copies=int(wl_cfg.get("wave2_duplicate_copies", 5)),
        wd_attempts=int(wl_cfg.get("wave2_withdrawal_attempts", 24)),
        partial_refunds=int(wl_cfg.get("wave2_partial_refunds", 8)),
    )
    w3 = run_wave_3(client)
    total_sec = time.perf_counter() - t_start

    return {
        "service_healthy": True,
        "not_implemented": False,
        "wave1": w1,
        "wave2": w2,
        "wave3": w3,
        "performance": {
            "total_workload_sec": round(total_sec, 3),
            "query_scale_ratio": round(float(w1.get("query_scale_ratio", 10.0)), 3),
            "sql_per_request": None if sql_per_req is None else round(sql_per_req, 2),
            "has_secondary_indexes": has_indexes,
            "http_requests_recorded": client.request_count,
        },
    }, client.trace_events
