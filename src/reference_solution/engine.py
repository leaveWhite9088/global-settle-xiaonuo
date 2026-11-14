# -*- coding: utf-8 -*-
"""参考标准实现领域引擎（src/reference_solution/engine.py）。

用于基准工程的双基线闭环自检，完整落地：
1. 定点数十进制金额核算与平台兜底尾差轧差、累计退差法回冲；
2. 多国含税（INCLUSIVE）/价外税（EXCLUSIVE）、跨币种下单日汇率锁定与零小数位币种（如 JPY）；
3. 双时间线（业务发生时间 occurred_at / effective_from vs 系统知晓时间 recorded_at / published_at）；
4. 四级组织树历史归属、当前归属与数据层上下级 RBAC 隔离；
5. 账期封存不可变保护、动态规则回溯与年度阶梯返点幂等差额重算；
6. 乱序退款/乱序银行流水暂存自动补偿、高并发锁保护防超扣、以及中途故障原子事务回滚。
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
import json
import sqlite3
import uuid

from db import DatabaseManager, check_stage_fault, get_actor_id


def _q(decimals: int) -> Decimal:
    return Decimal(10) ** (-int(decimals))


def quantize_amt(val: Decimal, decimals: int) -> Decimal:
    q = _q(decimals)
    res = val.quantize(q, rounding=ROUND_HALF_UP)
    if res == Decimal("0"):
        res = Decimal("0").quantize(q)
    return res


def fmt_amt(val: Decimal, decimals: int) -> str:
    q_val = quantize_amt(val, decimals)
    if int(decimals) == 0:
        return f"{int(q_val)}"
    return f"{q_val:.{int(decimals)}f}"


def _next_month(ym: str) -> str:
    y, m = int(ym[:4]), int(ym[5:7])
    if m == 12:
        return f"{y + 1:04d}-01"
    return f"{y:04d}-{m + 1:02d}"


class ReferenceSettlementEngine:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self.init_schema()

    def init_schema(self) -> None:
        with self.db.transaction(immediate=True) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS org_changes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    change_id TEXT UNIQUE NOT NULL,
                    node_id TEXT NOT NULL,
                    node_type TEXT NOT NULL,
                    parent_id TEXT,
                    country TEXT NOT NULL,
                    effective_from TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    metadata_json TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_org_node_eff ON org_changes(node_id, effective_from, recorded_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_org_parent ON org_changes(parent_id)")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS rules (
                    rule_id TEXT PRIMARY KEY,
                    country TEXT NOT NULL,
                    settlement_currency TEXT NOT NULL,
                    currency_decimals INTEGER NOT NULL,
                    effective_from TEXT NOT NULL,
                    effective_to TEXT,
                    published_at TEXT NOT NULL,
                    tax_mode TEXT NOT NULL,
                    tax_rate TEXT NOT NULL,
                    commission_tiers_json TEXT NOT NULL,
                    annual_rebate_tiers_json TEXT NOT NULL,
                    ext_config_json TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_rules_lookup ON rules(country, published_at, effective_from)")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS fx_rates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    base_currency TEXT NOT NULL,
                    quote_currency TEXT NOT NULL,
                    effective_date TEXT NOT NULL,
                    rate TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    UNIQUE(base_currency, quote_currency, effective_date)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_fx_lookup ON fx_rates(base_currency, quote_currency, effective_date)")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    country TEXT NOT NULL,
                    store_id TEXT NOT NULL,
                    merchant_id_occ TEXT NOT NULL,
                    agent_id_occ TEXT NOT NULL,
                    order_currency TEXT NOT NULL,
                    settlement_currency TEXT NOT NULL,
                    currency_decimals INTEGER NOT NULL,
                    fx_rate_used TEXT NOT NULL,
                    rule_id_used TEXT NOT NULL,
                    items_subtotal TEXT NOT NULL,
                    tax_charged TEXT,
                    coupons_json TEXT NOT NULL,
                    delivery_json TEXT NOT NULL,
                    customer_paid_orig TEXT NOT NULL,
                    ordered_at TEXT NOT NULL,
                    settled_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_merch_dt ON orders(merchant_id_occ, settled_at, recorded_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_country_dt ON orders(country, settled_at, recorded_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_store ON orders(store_id)")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS refunds_applied (
                    refund_id TEXT PRIMARY KEY,
                    event_id TEXT UNIQUE NOT NULL,
                    order_id TEXT NOT NULL,
                    refund_items_amount TEXT NOT NULL,
                    refund_delivery_amount TEXT NOT NULL,
                    refund_tax_amount TEXT,
                    total_refund_to_customer TEXT NOT NULL,
                    refund_rider_payout INTEGER NOT NULL,
                    refunded_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_refunds_order ON refunds_applied(order_id, recorded_at)")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS pending_refunds (
                    refund_id TEXT PRIMARY KEY,
                    event_id TEXT UNIQUE NOT NULL,
                    order_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    refunded_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    applied INTEGER NOT NULL DEFAULT 0
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_ref_order ON pending_refunds(order_id, applied, refunded_at)")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS ledger_entries (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id TEXT UNIQUE NOT NULL,
                    order_id TEXT,
                    entry_type TEXT NOT NULL,
                    country TEXT NOT NULL,
                    period TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    currency_decimals INTEGER NOT NULL,
                    store_id TEXT,
                    merchant_id TEXT NOT NULL,
                    agent_id TEXT,
                    merchant_delta TEXT NOT NULL,
                    platform_delta TEXT NOT NULL,
                    agent_delta TEXT NOT NULL,
                    rider_delta TEXT NOT NULL,
                    tax_delta TEXT NOT NULL,
                    customer_cash_delta TEXT NOT NULL,
                    rule_id TEXT,
                    occurred_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    explanation TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_le_merch_ccy ON ledger_entries(merchant_id, currency, recorded_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_le_order ON ledger_entries(order_id, recorded_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_le_period ON ledger_entries(country, period)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_le_store ON ledger_entries(store_id, recorded_at)")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS closed_periods (
                    country TEXT NOT NULL,
                    period TEXT NOT NULL,
                    closed_at TEXT NOT NULL,
                    PRIMARY KEY(country, period)
                )
            """)

            conn.execute("""
                CREATE TABLE IF NOT EXISTS disputes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT UNIQUE NOT NULL,
                    dispute_id TEXT NOT NULL,
                    order_id TEXT,
                    merchant_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    amount TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    reason TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_disp_merch ON disputes(merchant_id, currency, recorded_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_disp_id ON disputes(dispute_id, recorded_at)")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS withdrawals (
                    withdrawal_id TEXT PRIMARY KEY,
                    merchant_id TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    amount TEXT NOT NULL,
                    status TEXT NOT NULL,
                    requested_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    reconciled_at TEXT
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_wd_merch ON withdrawals(merchant_id, currency, status, recorded_at)")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS bank_statements (
                    bank_txn_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    merchant_id TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    paid_amount TEXT NOT NULL,
                    paid_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    requested_wids_json TEXT NOT NULL,
                    matched_wids_json TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_bnk_merch ON bank_statements(merchant_id, currency, status)")

    # -------------------- 组织树与权限校验辅助 --------------------
    def _get_node_at(self, conn: sqlite3.Connection, node_id: str, biz_time: str | None, as_of: str | None) -> dict | None:
        sql = "SELECT node_id, node_type, parent_id, country, effective_from, recorded_at FROM org_changes WHERE node_id = ?"
        params: list = [node_id]
        if biz_time:
            sql += " AND effective_from <= ?"
            params.append(biz_time)
        if as_of:
            sql += " AND recorded_at <= ?"
            params.append(as_of)
        sql += " ORDER BY effective_from DESC, id DESC LIMIT 1"
        row = conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def _resolve_store_lineage(
        self, conn: sqlite3.Connection, store_id: str, biz_time: str | None, as_of: str | None
    ) -> tuple[str, str]:
        store = self._get_node_at(conn, store_id, biz_time, as_of)
        if not store or not store.get("parent_id"):
            raise ValueError(f"未找到门店组织归属: {store_id}")
        merch_id = store["parent_id"]
        merch = self._get_node_at(conn, merch_id, biz_time, as_of)
        agent_id = (merch or {}).get("parent_id") or "HQ"
        return merch_id, agent_id

    def _is_ancestor_or_self(
        self, conn: sqlite3.Connection, actor_id: str, target_id: str, as_of: str | None = None
    ) -> bool:
        if not actor_id or actor_id == "HQ" or actor_id == target_id:
            return True
        actor_node = self._get_node_at(conn, actor_id, None, as_of)
        if not actor_node:
            return False
        if actor_node["node_type"] == "HQ":
            return True
        cur = target_id
        visited = set()
        while cur and cur not in visited:
            visited.add(cur)
            if cur == actor_id:
                return True
            node = self._get_node_at(conn, cur, None, as_of)
            if not node:
                break
            cur = node.get("parent_id")
        return False

    def _collect_descendants(self, conn: sqlite3.Connection, root_id: str, as_of: str | None) -> set[str]:
        """获取截至 as_of 时点各节点最新组织关系下 root_id 的所有自身与下属节点 ID 集合。"""
        sql = "SELECT id, node_id, parent_id, effective_from FROM org_changes"
        params: list = []
        if as_of:
            sql += " WHERE recorded_at <= ?"
            params.append(as_of)
        rows = conn.execute(sql, params).fetchall()
        latest_by_node: dict[str, sqlite3.Row] = {}
        for r in rows:
            nid = r["node_id"]
            prev = latest_by_node.get(nid)
            if prev is None or (r["effective_from"], r["id"]) >= (prev["effective_from"], prev["id"]):
                latest_by_node[nid] = r
        if root_id == "HQ":
            return set(latest_by_node.keys()) | {"HQ"}
        children_map: dict[str, list[str]] = {}
        for nid, r in latest_by_node.items():
            pid = r["parent_id"]
            if pid:
                children_map.setdefault(pid, []).append(nid)
        result = {root_id}
        stack = [root_id]
        while stack:
            curr = stack.pop()
            for ch in children_map.get(curr, []):
                if ch not in result:
                    result.add(ch)
                    stack.append(ch)
        return result

    # -------------------- 规则、汇率与账期辅助 --------------------
    def _select_rule(self, conn: sqlite3.Connection, country: str, biz_time: str, as_of: str | None) -> dict:
        sql = """
            SELECT * FROM rules
            WHERE country = ?
              AND effective_from <= ?
              AND (effective_to IS NULL OR effective_to > ?)
        """
        params: list = [country, biz_time, biz_time]
        if as_of:
            sql += " AND published_at <= ?"
            params.append(as_of)
        sql += " ORDER BY published_at DESC, effective_from DESC, rowid DESC LIMIT 1"
        row = conn.execute(sql, params).fetchone()
        if not row:
            raise ValueError(f"国家 {country} 在时点 {biz_time} (as_of={as_of}) 无匹配生效规则")
        return dict(row)

    def _lookup_fx_rate(
        self, conn: sqlite3.Connection, order_ccy: str, settle_ccy: str, ordered_at: str, explicit_fx: str | None
    ) -> Decimal:
        if order_ccy == settle_ccy:
            return Decimal("1")
        if explicit_fx is not None and str(explicit_fx).strip():
            return Decimal(str(explicit_fx).strip())
        order_date = ordered_at[:10]
        row = conn.execute(
            """
            SELECT rate FROM fx_rates
            WHERE base_currency = ? AND quote_currency = ? AND effective_date <= ?
            ORDER BY effective_date DESC, id DESC LIMIT 1
            """,
            (order_ccy, settle_ccy, order_date),
        ).fetchone()
        if not row:
            raise ValueError(f"缺失汇率牌价: {order_ccy}->{settle_ccy} @ {order_date}")
        return Decimal(row["rate"])

    def _resolve_open_period(self, conn: sqlite3.Connection, country: str, natural_period: str, fallback_period: str) -> str:
        closed = {
            r["period"]
            for r in conn.execute("SELECT period FROM closed_periods WHERE country = ?", (country,)).fetchall()
        }
        cand = natural_period
        if cand not in closed:
            return cand
        if fallback_period not in closed and fallback_period >= cand:
            return fallback_period
        while cand in closed:
            cand = _next_month(cand)
        return cand

    def _pick_commission_rates(self, tiers: list[dict], prior_gmv: Decimal) -> tuple[Decimal, Decimal]:
        if not tiers:
            return Decimal("0"), Decimal("0")
        for t in tiers:
            lo = Decimal(str(t.get("min_gmv", "0")))
            hi_raw = t.get("max_gmv")
            hi = Decimal(str(hi_raw)) if hi_raw is not None else None
            if prior_gmv >= lo and (hi is None or prior_gmv < hi):
                return Decimal(str(t["platform_rate"])), Decimal(str(t["agent_rate"]))
        last = tiers[-1]
        return Decimal(str(last["platform_rate"])), Decimal(str(last["agent_rate"]))

    def _compute_splits_state(
        self,
        *,
        rule: dict,
        fx: Decimal,
        platform_rate: Decimal,
        agent_rate: Decimal,
        orig_items: Decimal,
        orig_tax_charged: Decimal | None,
        coupons: list[dict],
        delivery: dict,
        orig_paid: Decimal,
        cum_ref_items: Decimal,
        cum_ref_deliv: Decimal,
        cum_ref_tax: Decimal,
        cum_ref_total: Decimal,
        refund_rider_payout: bool,
    ) -> dict[str, Decimal]:
        """统一计算订单在给定累计退款进度下的五方应收净额状态（确保任意部分退后严格守恒、全退归零）。"""
        decimals = int(rule["currency_decimals"])
        tax_mode = rule["tax_mode"].upper()
        tax_rate = Decimal(str(rule["tax_rate"]))
        ext_cfg = json.loads(rule.get("ext_config_json") or "{}")
        comm_on_gross = bool(ext_cfg.get("commission_on_gross", False))

        orig_plat_disc = Decimal("0")
        orig_merch_disc = Decimal("0")
        total_disc = Decimal("0")
        for c in coupons:
            d = Decimal(str(c["discount_amount"]))
            pr = Decimal(str(c["platform_ratio"]))
            pd = d * pr
            md = d - pd
            orig_plat_disc += pd
            orig_merch_disc += md
            total_disc += d

        orig_net_goods = max(Decimal("0"), orig_items - total_disc)
        orig_cust_deliv = Decimal(str(delivery.get("customer_delivery_fee", "0")))
        orig_rider_total = (
            Decimal(str(delivery.get("rider_base_fee", "0")))
            + Decimal(str(delivery.get("distance_surcharge", "0")))
            + Decimal(str(delivery.get("weather_surcharge", "0")))
            + Decimal(str(delivery.get("night_surcharge", "0")))
        )

        rem_paid_orig = max(Decimal("0"), orig_paid - cum_ref_total)
        rem_paid_settle = quantize_amt(rem_paid_orig * fx, decimals)

        # 全额退清特判：保证累计退满 100% 时绝无任何中间比例除不尽尾差残留
        if rem_paid_orig == Decimal("0"):
            z = quantize_amt(Decimal("0"), decimals)
            if refund_rider_payout:
                return {
                    "customer_paid": z,
                    "merchant_net": z,
                    "platform_net": z,
                    "agent_net": z,
                    "rider_net": z,
                    "tax_amount": z,
                }
            kept_rider = quantize_amt(orig_rider_total * fx, decimals)
            return {
                "customer_paid": z,
                "merchant_net": z,
                "platform_net": quantize_amt(-kept_rider, decimals),
                "agent_net": z,
                "rider_net": kept_rider,
                "tax_amount": z,
            }

        if orig_net_goods > Decimal("0"):
            keep_goods_ratio = max(Decimal("0"), min(Decimal("1"), (orig_net_goods - cum_ref_items) / orig_net_goods))
        else:
            keep_goods_ratio = Decimal("0") if cum_ref_total >= orig_paid else Decimal("1")

        eff_items = orig_items * keep_goods_ratio
        eff_plat_disc = orig_plat_disc * keep_goods_ratio
        eff_merch_disc = orig_merch_disc * keep_goods_ratio

        if tax_mode == "EXCLUSIVE":
            base_orig_tax = orig_tax_charged if orig_tax_charged is not None else (orig_net_goods * tax_rate)
            rem_tax_orig = max(Decimal("0"), base_orig_tax - cum_ref_tax)
            tax_settle = quantize_amt(rem_tax_orig * fx, decimals)
            pre_tax_goods_settle = eff_items * fx
            plat_disc_settle = eff_plat_disc * fx
            merch_disc_settle = eff_merch_disc * fx
        else:
            divisor = Decimal("1") + tax_rate
            taxed_after_disc_settle = (eff_items - eff_plat_disc - eff_merch_disc) * fx
            tax_settle = quantize_amt(taxed_after_disc_settle - (taxed_after_disc_settle / divisor), decimals)
            pre_tax_goods_settle = (eff_items / divisor) * fx
            plat_disc_settle = (eff_plat_disc / divisor) * fx
            merch_disc_settle = (eff_merch_disc / divisor) * fx

        comm_base = pre_tax_goods_settle if comm_on_gross else max(Decimal("0"), pre_tax_goods_settle - merch_disc_settle)
        plat_comm = comm_base * platform_rate
        agent_comm = comm_base * agent_rate
        agent_settle = quantize_amt(agent_comm, decimals)
        merchant_settle = quantize_amt(pre_tax_goods_settle - merch_disc_settle - plat_comm - agent_comm, decimals)

        if cum_ref_total == Decimal("0") or not refund_rider_payout:
            rider_settle = quantize_amt(orig_rider_total * fx, decimals)
        else:
            if orig_cust_deliv > Decimal("0"):
                keep_deliv_ratio = max(Decimal("0"), min(Decimal("1"), (orig_cust_deliv - cum_ref_deliv) / orig_cust_deliv))
            else:
                keep_deliv_ratio = keep_goods_ratio
            rider_settle = quantize_amt(orig_rider_total * keep_deliv_ratio * fx, decimals)

        # 平台兜底吸收骑手额外补贴、平台优惠券出资及 1 分钱以内的四舍五入尾差，严格锁死五方守恒铁律
        _ = plat_disc_settle
        platform_settle = quantize_amt(
            rem_paid_settle - (merchant_settle + agent_settle + rider_settle + tax_settle),
            decimals,
        )
        return {
            "customer_paid": rem_paid_settle,
            "merchant_net": merchant_settle,
            "platform_net": platform_settle,
            "agent_net": agent_settle,
            "rider_net": rider_settle,
            "tax_amount": tax_settle,
        }

    # -------------------- 写接口实现 --------------------
    def upsert_org(self, p: dict) -> tuple[int, dict]:
        change_id = str(p.get("change_id") or uuid.uuid4())
        node_id = str(p.get("node_id") or "").strip()
        node_type = str(p.get("node_type") or "").strip().upper()
        parent_id = p.get("parent_id")
        country = str(p.get("country") or "GLOBAL").strip()
        eff = str(p.get("effective_from") or "2026-01-01T00:00:00Z")
        rec = str(p.get("recorded_at") or eff)
        meta = json.dumps(p.get("metadata") or {}, ensure_ascii=False)
        if not node_id or node_type not in ("HQ", "AGENT", "MERCHANT", "STORE"):
            return 400, {"ok": False, "error": "INVALID_ORG_NODE"}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute("SELECT 1 FROM org_changes WHERE change_id = ?", (change_id,)).fetchone()
            if not existing:
                conn.execute(
                    """
                    INSERT INTO org_changes(change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (change_id, node_id, node_type, parent_id, country, eff, rec, meta),
                )
        return 200, {"ok": True, "node_id": node_id, "parent_id": parent_id, "effective_from": eff}

    def publish_rule(self, p: dict) -> tuple[int, dict]:
        rule_id = str(p.get("rule_id") or "").strip()
        country = str(p.get("country") or "").strip()
        ccy = str(p.get("settlement_currency") or "").strip()
        decimals = int(p.get("currency_decimals", 2))
        eff_from = str(p.get("effective_from") or "")
        eff_to = p.get("effective_to")
        pub_at = str(p.get("published_at") or eff_from)
        tax_mode = str(p.get("tax_mode") or "EXCLUSIVE").upper()
        tax_rate = str(p.get("tax_rate") or "0")
        if not rule_id or not country or not ccy or tax_mode not in ("EXCLUSIVE", "INCLUSIVE"):
            return 400, {"ok": False, "error": "INVALID_RULE"}

        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO rules(
                    rule_id, country, settlement_currency, currency_decimals,
                    effective_from, effective_to, published_at, tax_mode, tax_rate,
                    commission_tiers_json, annual_rebate_tiers_json, ext_config_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rule_id,
                    country,
                    ccy,
                    decimals,
                    eff_from,
                    eff_to,
                    pub_at,
                    tax_mode,
                    tax_rate,
                    json.dumps(p.get("commission_tiers") or [], ensure_ascii=False),
                    json.dumps(p.get("annual_rebate_tiers") or [], ensure_ascii=False),
                    json.dumps(p.get("ext_config") or {}, ensure_ascii=False),
                ),
            )
        return 200, {"ok": True, "rule_id": rule_id}

    def upsert_fx_rate(self, p: dict) -> tuple[int, dict]:
        base_c = str(p.get("base_currency") or "").strip()
        quote_c = str(p.get("quote_currency") or "").strip()
        rate = str(p.get("rate") or "").strip()
        eff_d = str(p.get("effective_date") or "").strip()
        rec_at = str(p.get("recorded_at") or (eff_d + "T00:00:00Z"))
        if not base_c or not quote_c or not rate or not eff_d:
            return 400, {"ok": False, "error": "INVALID_FX"}
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO fx_rates(base_currency, quote_currency, effective_date, rate, recorded_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(base_currency, quote_currency, effective_date)
                DO UPDATE SET rate = excluded.rate, recorded_at = excluded.recorded_at
                """,
                (base_c, quote_c, eff_d, rate, rec_at),
            )
        return 200, {"ok": True}

    def _order_net_splits_dict(self, conn: sqlite3.Connection, order_id: str, decimals: int, as_of: str | None = None) -> dict[str, str]:
        sql = """
            SELECT merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta
            FROM ledger_entries
            WHERE order_id = ?
        """
        params: list = [order_id]
        if as_of:
            sql += " AND recorded_at <= ?"
            params.append(as_of)
        rows = conn.execute(sql, params).fetchall()
        sums = {k: Decimal("0") for k in ("customer_paid", "merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount")}
        for r in rows:
            sums["customer_paid"] += Decimal(r["customer_cash_delta"])
            sums["merchant_net"] += Decimal(r["merchant_delta"])
            sums["platform_net"] += Decimal(r["platform_delta"])
            sums["agent_net"] += Decimal(r["agent_delta"])
            sums["rider_net"] += Decimal(r["rider_delta"])
            sums["tax_amount"] += Decimal(r["tax_delta"])
        return {k: fmt_amt(v, decimals) for k, v in sums.items()}

    def _apply_refund_in_tx(self, conn: sqlite3.Connection, ord_row: sqlite3.Row, p: dict) -> None:
        refund_id = str(p["refund_id"])
        event_id = str(p.get("event_id") or refund_id)
        if conn.execute(
            "SELECT 1 FROM refunds_applied WHERE refund_id = ? OR event_id = ?", (refund_id, event_id)
        ).fetchone():
            return

        order_id = ord_row["order_id"]
        decimals = int(ord_row["currency_decimals"])
        ccy = ord_row["settlement_currency"]
        fx = Decimal(ord_row["fx_rate_used"])
        rule = dict(conn.execute("SELECT * FROM rules WHERE rule_id = ?", (ord_row["rule_id_used"],)).fetchone())

        # 计算该笔订单结算时实际采用的档位费率（还原当时该商家月度先前 GMV）
        settled_ym = ord_row["settled_at"][:7]
        prior_rows = conn.execute(
            """
            SELECT items_subtotal, fx_rate_used FROM orders
            WHERE merchant_id_occ = ? AND substr(settled_at, 1, 7) = ?
              AND (settled_at < ? OR (settled_at = ? AND rowid < (SELECT rowid FROM orders WHERE order_id = ?)))
            """,
            (ord_row["merchant_id_occ"], settled_ym, ord_row["settled_at"], ord_row["settled_at"], order_id),
        ).fetchall()
        prior_gmv = sum((Decimal(r["items_subtotal"]) * Decimal(r["fx_rate_used"]) for r in prior_rows), Decimal("0"))
        tiers = json.loads(rule["commission_tiers_json"])
        plat_rate, agent_rate = self._pick_commission_rates(tiers, prior_gmv)

        prev_refs = conn.execute(
            "SELECT * FROM refunds_applied WHERE order_id = ? ORDER BY refunded_at ASC, rowid ASC",
            (order_id,),
        ).fetchall()
        cum_items = sum((Decimal(r["refund_items_amount"]) for r in prev_refs), Decimal("0")) + Decimal(str(p.get("refund_items_amount", "0")))
        cum_deliv = sum((Decimal(r["refund_delivery_amount"]) for r in prev_refs), Decimal("0")) + Decimal(str(p.get("refund_delivery_amount", "0")))
        cum_tax = sum((Decimal(r["refund_tax_amount"] or "0") for r in prev_refs), Decimal("0")) + Decimal(str(p.get("refund_tax_amount") or "0"))
        cum_total = sum((Decimal(r["total_refund_to_customer"]) for r in prev_refs), Decimal("0")) + Decimal(str(p["total_refund_to_customer"]))

        # 如果任意一笔退款不退骑手配送费，只要当前笔指定了 refund_rider_payout 则按累计状态计算
        ref_rider = bool(p.get("refund_rider_payout", False))

        cur_splits_str = self._order_net_splits_dict(conn, order_id, decimals)
        cur_splits = {k: Decimal(v) for k, v in cur_splits_str.items()}

        target_splits = self._compute_splits_state(
            rule=rule,
            fx=fx,
            platform_rate=plat_rate,
            agent_rate=agent_rate,
            orig_items=Decimal(ord_row["items_subtotal"]),
            orig_tax_charged=Decimal(ord_row["tax_charged"]) if ord_row["tax_charged"] is not None else None,
            coupons=json.loads(ord_row["coupons_json"]),
            delivery=json.loads(ord_row["delivery_json"]),
            orig_paid=Decimal(ord_row["customer_paid_orig"]),
            cum_ref_items=cum_items,
            cum_ref_deliv=cum_deliv,
            cum_ref_tax=cum_tax,
            cum_ref_total=cum_total,
            refund_rider_payout=ref_rider,
        )

        d_cash = target_splits["customer_paid"] - cur_splits["customer_paid"]
        d_merch = target_splits["merchant_net"] - cur_splits["merchant_net"]
        d_plat = target_splits["platform_net"] - cur_splits["platform_net"]
        d_agent = target_splits["agent_net"] - cur_splits["agent_net"]
        d_rider = target_splits["rider_net"] - cur_splits["rider_net"]
        d_tax = target_splits["tax_amount"] - cur_splits["tax_amount"]

        refunded_at = str(p.get("refunded_at") or ord_row["settled_at"])
        recorded_at = str(p.get("recorded_at") or refunded_at)
        period = self._resolve_open_period(conn, ord_row["country"], refunded_at[:7], recorded_at[:7])

        conn.execute(
            """
            INSERT INTO refunds_applied(
                refund_id, event_id, order_id, refund_items_amount, refund_delivery_amount,
                refund_tax_amount, total_refund_to_customer, refund_rider_payout, refunded_at, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                refund_id,
                event_id,
                order_id,
                str(p.get("refund_items_amount", "0")),
                str(p.get("refund_delivery_amount", "0")),
                str(p["refund_tax_amount"]) if p.get("refund_tax_amount") is not None else None,
                str(p["total_refund_to_customer"]),
                1 if ref_rider else 0,
                refunded_at,
                recorded_at,
            ),
        )
        conn.execute(
            """
            INSERT INTO ledger_entries(
                entry_id, order_id, entry_type, country, period, currency, currency_decimals,
                store_id, merchant_id, agent_id, merchant_delta, platform_delta, agent_delta,
                rider_delta, tax_delta, customer_cash_delta, rule_id, occurred_at, recorded_at, explanation
            ) VALUES (?, ?, 'REFUND', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"LE_REF_{refund_id}",
                order_id,
                ord_row["country"],
                period,
                ccy,
                decimals,
                ord_row["store_id"],
                ord_row["merchant_id_occ"],
                ord_row["agent_id_occ"],
                fmt_amt(d_merch, decimals),
                fmt_amt(d_plat, decimals),
                fmt_amt(d_agent, decimals),
                fmt_amt(d_rider, decimals),
                fmt_amt(d_tax, decimals),
                fmt_amt(d_cash, decimals),
                ord_row["rule_id_used"],
                refunded_at,
                recorded_at,
                f"Refund reversal {refund_id} for order {order_id}",
            ),
        )

    def ingest_order(self, p: dict) -> tuple[int, dict]:
        order_id = str(p.get("order_id") or "").strip()
        event_id = str(p.get("event_id") or order_id).strip()
        channel = str(p.get("channel") or "APP").strip()
        country = str(p.get("country") or "").strip()
        store_id = str(p.get("store_id") or "").strip()
        order_ccy = str(p.get("order_currency") or "").strip()
        ordered_at = str(p.get("ordered_at") or "")
        settled_at = str(p.get("settled_at") or ordered_at)
        recorded_at = str(p.get("recorded_at") or settled_at)
        if not order_id or not country or not store_id or not order_ccy:
            return 400, {"ok": False, "error": "INVALID_ORDER_PAYLOAD"}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if existing:
                dec = int(existing["currency_decimals"])
                sp = self._order_net_splits_dict(conn, order_id, dec)
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "settlement_currency": existing["settlement_currency"],
                    "splits": sp,
                }

            merch_id, agent_id = self._resolve_store_lineage(conn, store_id, ordered_at, recorded_at)
            rule = self._select_rule(conn, country, ordered_at, recorded_at)
            settle_ccy = rule["settlement_currency"]
            decimals = int(rule["currency_decimals"])
            fx = self._lookup_fx_rate(conn, order_ccy, settle_ccy, ordered_at, p.get("fx_rate"))

            settled_ym = settled_at[:7]
            prior_rows = conn.execute(
                "SELECT items_subtotal, fx_rate_used FROM orders WHERE merchant_id_occ = ? AND substr(settled_at, 1, 7) = ?",
                (merch_id, settled_ym),
            ).fetchall()
            prior_gmv = sum((Decimal(r["items_subtotal"]) * Decimal(r["fx_rate_used"]) for r in prior_rows), Decimal("0"))
            tiers = json.loads(rule["commission_tiers_json"])
            plat_rate, agent_rate = self._pick_commission_rates(tiers, prior_gmv)

            orig_items = Decimal(str(p["items_subtotal"]))
            orig_tax = Decimal(str(p["tax_charged"])) if p.get("tax_charged") is not None else None
            coupons = p.get("coupons") or []
            delivery = p.get("delivery_pricing") or {}
            orig_paid = Decimal(str(p["customer_paid"]))

            splits = self._compute_splits_state(
                rule=rule,
                fx=fx,
                platform_rate=plat_rate,
                agent_rate=agent_rate,
                orig_items=orig_items,
                orig_tax_charged=orig_tax,
                coupons=coupons,
                delivery=delivery,
                orig_paid=orig_paid,
                cum_ref_items=Decimal("0"),
                cum_ref_deliv=Decimal("0"),
                cum_ref_tax=Decimal("0"),
                cum_ref_total=Decimal("0"),
                refund_rider_payout=False,
            )

            # 第 1 步写库：落盘订单主表
            conn.execute(
                """
                INSERT INTO orders(
                    order_id, event_id, channel, country, store_id, merchant_id_occ, agent_id_occ,
                    order_currency, settlement_currency, currency_decimals, fx_rate_used, rule_id_used,
                    items_subtotal, tax_charged, coupons_json, delivery_json, customer_paid_orig,
                    ordered_at, settled_at, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    event_id,
                    channel,
                    country,
                    store_id,
                    merch_id,
                    agent_id,
                    order_ccy,
                    settle_ccy,
                    decimals,
                    str(fx),
                    rule["rule_id"],
                    str(p["items_subtotal"]),
                    str(p["tax_charged"]) if p.get("tax_charged") is not None else None,
                    json.dumps(coupons, ensure_ascii=False),
                    json.dumps(delivery, ensure_ascii=False),
                    str(p["customer_paid"]),
                    ordered_at,
                    settled_at,
                    recorded_at,
                ),
            )

            # 中途命名故障注入钩子（此时已写入 orders 但尚未写 ledger_entries，用于验证数据库事务回滚）
            check_stage_fault("FAIL_MID_SETTLEMENT")

            # 第 2 步写库：落盘结算分录
            period = self._resolve_open_period(conn, country, settled_ym, recorded_at[:7])
            conn.execute(
                """
                INSERT INTO ledger_entries(
                    entry_id, order_id, entry_type, country, period, currency, currency_decimals,
                    store_id, merchant_id, agent_id, merchant_delta, platform_delta, agent_delta,
                    rider_delta, tax_delta, customer_cash_delta, rule_id, occurred_at, recorded_at, explanation
                ) VALUES (?, ?, 'SETTLEMENT', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"LE_SET_{order_id}",
                    order_id,
                    country,
                    period,
                    settle_ccy,
                    decimals,
                    store_id,
                    merch_id,
                    agent_id,
                    fmt_amt(splits["merchant_net"], decimals),
                    fmt_amt(splits["platform_net"], decimals),
                    fmt_amt(splits["agent_net"], decimals),
                    fmt_amt(splits["rider_net"], decimals),
                    fmt_amt(splits["tax_amount"], decimals),
                    fmt_amt(splits["customer_paid"], decimals),
                    rule["rule_id"],
                    settled_at,
                    recorded_at,
                    f"Order settlement under {rule['rule_id']} (fx={fx})",
                ),
            )

            # 第 3 步：检查是否有提前乱序到达的暂存退款单，按退款发生时序逐笔自动补偿冲销
            staged = conn.execute(
                "SELECT * FROM pending_refunds WHERE order_id = ? AND applied = 0 ORDER BY refunded_at ASC, rowid ASC",
                (order_id,),
            ).fetchall()
            if staged:
                ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
                for st_row in staged:
                    ref_payload = json.loads(st_row["payload_json"])
                    # 乱序退款在原订单到达时刻才最终生效入账，recorded_at 取 max(退款记录时间, 订单记录时间)
                    if str(ref_payload.get("recorded_at", "")) < recorded_at:
                        ref_payload["recorded_at"] = recorded_at
                    self._apply_refund_in_tx(conn, ord_row, ref_payload)
                    conn.execute("UPDATE pending_refunds SET applied = 1 WHERE refund_id = ?", (st_row["refund_id"],))

            final_splits = self._order_net_splits_dict(conn, order_id, decimals)

        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "settlement_currency": settle_ccy,
            "splits": final_splits,
        }

    def ingest_refund(self, p: dict) -> tuple[int, dict]:
        refund_id = str(p.get("refund_id") or "").strip()
        event_id = str(p.get("event_id") or refund_id).strip()
        order_id = str(p.get("order_id") or "").strip()
        if not refund_id or not order_id:
            return 400, {"ok": False, "error": "INVALID_REFUND_PAYLOAD"}

        with self.db.transaction(immediate=True) as conn:
            if conn.execute(
                "SELECT 1 FROM refunds_applied WHERE refund_id = ? OR event_id = ?", (refund_id, event_id)
            ).fetchone():
                return 200, {"ok": True, "status": "APPLIED", "duplicate": True, "refund_id": refund_id, "order_id": order_id}

            ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not ord_row:
                # 原订单尚未到达：写入乱序暂存表幂等保管，等待订单到达时自动回冲
                if not conn.execute(
                    "SELECT 1 FROM pending_refunds WHERE refund_id = ? OR event_id = ?", (refund_id, event_id)
                ).fetchone():
                    refunded_at = str(p.get("refunded_at") or "2026-01-01T00:00:00Z")
                    recorded_at = str(p.get("recorded_at") or refunded_at)
                    conn.execute(
                        """
                        INSERT INTO pending_refunds(refund_id, event_id, order_id, payload_json, refunded_at, recorded_at, applied)
                        VALUES (?, ?, ?, ?, ?, ?, 0)
                        """,
                        (refund_id, event_id, order_id, json.dumps(p, ensure_ascii=False), refunded_at, recorded_at),
                    )
                return 202, {"ok": True, "status": "PENDING_ORDER", "refund_id": refund_id, "order_id": order_id}

            self._apply_refund_in_tx(conn, ord_row, p)
        return 200, {"ok": True, "status": "APPLIED", "refund_id": refund_id, "order_id": order_id}

    def _calc_account_numbers(
        self, conn: sqlite3.Connection, entity_id: str, currency: str, as_of: str | None = None
    ) -> tuple[int, dict[str, Decimal]]:
        # 确定币种小数位
        r_dec = conn.execute("SELECT currency_decimals FROM rules WHERE settlement_currency = ? LIMIT 1", (currency,)).fetchone()
        decimals = int(r_dec["currency_decimals"]) if r_dec else (0 if currency == "JPY" else 2)

        le_sql = "SELECT merchant_delta FROM ledger_entries WHERE merchant_id = ? AND currency = ?"
        le_params: list = [entity_id, currency]
        if as_of:
            le_sql += " AND recorded_at <= ?"
            le_params.append(as_of)
        settled = sum((Decimal(r["merchant_delta"]) for r in conn.execute(le_sql, le_params).fetchall()), Decimal("0"))

        # 争议冻结状态计算：按 dispute_id 追踪最新冻结残余
        d_sql = "SELECT dispute_id, action, amount FROM disputes WHERE merchant_id = ? AND currency = ?"
        d_params: list = [entity_id, currency]
        if as_of:
            d_sql += " AND recorded_at <= ?"
            d_params.append(as_of)
        d_sql += " ORDER BY id ASC"
        frozen_by_disp: dict[str, Decimal] = {}
        for dr in conn.execute(d_sql, d_params).fetchall():
            did = dr["dispute_id"]
            act = dr["action"].upper()
            amt = Decimal(dr["amount"])
            if act == "FREEZE":
                frozen_by_disp[did] = frozen_by_disp.get(did, Decimal("0")) + amt
            elif act in ("UNFREEZE", "PENALIZE"):
                # 结案解冻或扣罚均释放该争议单挂起的冻结（扣罚金额已通过 PENALTY 分录扣减 settled_balance）
                frozen_by_disp[did] = Decimal("0")
        frozen = sum(frozen_by_disp.values(), Decimal("0"))

        w_sql = "SELECT amount, status, reconciled_at FROM withdrawals WHERE merchant_id = ? AND currency = ?"
        w_params: list = [entity_id, currency]
        if as_of:
            w_sql += " AND recorded_at <= ?"
            w_params.append(as_of)
        withdrawn_total = Decimal("0")
        pending_wd = Decimal("0")
        for wr in conn.execute(w_sql, w_params).fetchall():
            w_amt = Decimal(wr["amount"])
            is_rec = wr["status"] == "RECONCILED" and (not as_of or (wr["reconciled_at"] and wr["reconciled_at"] <= as_of))
            if is_rec:
                withdrawn_total += w_amt
            else:
                pending_wd += w_amt

        avail = settled - frozen - withdrawn_total - pending_wd
        return decimals, {
            "settled_balance": quantize_amt(settled, decimals),
            "frozen_balance": quantize_amt(frozen, decimals),
            "withdrawn_total": quantize_amt(withdrawn_total, decimals),
            "pending_withdrawal": quantize_amt(pending_wd, decimals),
            "available_balance": quantize_amt(avail, decimals),
        }

    def handle_dispute(self, p: dict) -> tuple[int, dict]:
        event_id = str(p.get("event_id") or uuid.uuid4())
        dispute_id = str(p.get("dispute_id") or "").strip()
        order_id = p.get("order_id")
        merchant_id = str(p.get("merchant_id") or "").strip()
        action = str(p.get("action") or "").strip().upper()
        amt_dec = Decimal(str(p.get("amount") or "0"))
        ccy = str(p.get("currency") or "SGD").strip()
        occ_at = str(p.get("occurred_at") or "2026-01-01T00:00:00Z")
        rec_at = str(p.get("recorded_at") or occ_at)
        reason = str(p.get("reason") or "")
        if not dispute_id or not merchant_id or action not in ("FREEZE", "UNFREEZE", "PENALIZE") or amt_dec < Decimal("0"):
            return 400, {"ok": False, "error": "INVALID_DISPUTE"}

        with self.db.transaction(immediate=True) as conn:
            if conn.execute("SELECT 1 FROM disputes WHERE event_id = ?", (event_id,)).fetchone():
                return 200, {"ok": True, "dispute_id": dispute_id, "action": action, "duplicate": True}

            m_node = self._get_node_at(conn, merchant_id, occ_at, rec_at)
            country = (m_node or {}).get("country") or "SG"
            agent_id = (m_node or {}).get("parent_id") or "HQ"
            r_dec = conn.execute("SELECT currency_decimals FROM rules WHERE settlement_currency = ? LIMIT 1", (ccy,)).fetchone()
            decimals = int(r_dec["currency_decimals"]) if r_dec else 2

            conn.execute(
                """
                INSERT INTO disputes(event_id, dispute_id, order_id, merchant_id, action, amount, currency, occurred_at, recorded_at, reason)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (event_id, dispute_id, order_id, merchant_id, action, fmt_amt(amt_dec, decimals), ccy, occ_at, rec_at, reason),
            )
            if action == "PENALIZE" and amt_dec > Decimal("0"):
                period = self._resolve_open_period(conn, country, occ_at[:7], rec_at[:7])
                conn.execute(
                    """
                    INSERT INTO ledger_entries(
                        entry_id, order_id, entry_type, country, period, currency, currency_decimals,
                        store_id, merchant_id, agent_id, merchant_delta, platform_delta, agent_delta,
                        rider_delta, tax_delta, customer_cash_delta, rule_id, occurred_at, recorded_at, explanation
                    ) VALUES (?, ?, 'PENALTY', ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                    """,
                    (
                        f"LE_PEN_{event_id}",
                        None,
                        country,
                        period,
                        ccy,
                        decimals,
                        merchant_id,
                        agent_id,
                        fmt_amt(-amt_dec, decimals),
                        fmt_amt(amt_dec, decimals),
                        fmt_amt(Decimal("0"), decimals),
                        fmt_amt(Decimal("0"), decimals),
                        fmt_amt(Decimal("0"), decimals),
                        fmt_amt(Decimal("0"), decimals),
                        occ_at,
                        rec_at,
                        f"Complaint penalty {dispute_id}: {reason}",
                    ),
                )
        return 200, {"ok": True, "dispute_id": dispute_id, "action": action}

    def _try_match_pending_bank_statements(self, conn: sqlite3.Connection, merchant_id: str, currency: str, now_iso: str) -> None:
        """当新提现单到达时，检查是否有提前乱序到达且处于 UNMATCHED 的银行回单可以完成自动闭环核销。"""
        unmatched = conn.execute(
            "SELECT * FROM bank_statements WHERE merchant_id = ? AND currency = ? AND status = 'UNMATCHED' ORDER BY rowid ASC",
            (merchant_id, currency),
        ).fetchall()
        for b_row in unmatched:
            paid_amt = Decimal(b_row["paid_amount"])
            req_wids = json.loads(b_row["requested_wids_json"])
            if req_wids:
                placeholders = ",".join("?" for _ in req_wids)
                w_rows = conn.execute(
                    f"SELECT * FROM withdrawals WHERE withdrawal_id IN ({placeholders}) AND merchant_id = ? AND currency = ?",
                    [*req_wids, merchant_id, currency],
                ).fetchall()
                if len(w_rows) == len(req_wids) and all(w["status"] == "PENDING" for w in w_rows):
                    s = sum((Decimal(w["amount"]) for w in w_rows), Decimal("0"))
                    if s == paid_amt:
                        for wid in req_wids:
                            conn.execute(
                                "UPDATE withdrawals SET status = 'RECONCILED', reconciled_at = ? WHERE withdrawal_id = ?",
                                (now_iso, wid),
                            )
                        conn.execute(
                            "UPDATE bank_statements SET status = 'MATCHED', matched_wids_json = ? WHERE bank_txn_id = ?",
                            (json.dumps(req_wids, ensure_ascii=False), b_row["bank_txn_id"]),
                        )
                    else:
                        conn.execute("UPDATE bank_statements SET status = 'MISMATCH' WHERE bank_txn_id = ?", (b_row["bank_txn_id"],))

    def create_withdrawal(self, p: dict) -> tuple[int, dict]:
        wid = str(p.get("withdrawal_id") or "").strip()
        merchant_id = str(p.get("merchant_id") or "").strip()
        ccy = str(p.get("currency") or "SGD").strip()
        req_at = str(p.get("requested_at") or "2026-01-01T00:00:00Z")
        rec_at = str(p.get("recorded_at") or req_at)
        try:
            amt = Decimal(str(p.get("amount") or "0"))
        except Exception:
            return 400, {"ok": False, "error": "INVALID_AMOUNT"}
        if not wid or not merchant_id or amt <= Decimal("0"):
            return 400, {"ok": False, "error": "INVALID_WITHDRAWAL"}

        # BEGIN IMMEDIATE 保证高并发提现争抢下“读可用余额 -> 扣减写入”100% 串行原子执行，杜绝超扣
        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
            if existing:
                return 200, {"ok": True, "withdrawal_id": wid, "duplicate": True, "status": existing["status"]}

            decimals, nums = self._calc_account_numbers(conn, merchant_id, ccy)
            if amt > nums["available_balance"]:
                return 409, {
                    "ok": False,
                    "error": "INSUFFICIENT_AVAILABLE_BALANCE",
                    "available_balance": fmt_amt(nums["available_balance"], decimals),
                }

            conn.execute(
                """
                INSERT INTO withdrawals(withdrawal_id, merchant_id, currency, amount, status, requested_at, recorded_at, reconciled_at)
                VALUES (?, ?, ?, ?, 'PENDING', ?, ?, NULL)
                """,
                (wid, merchant_id, ccy, fmt_amt(amt, decimals), req_at, rec_at),
            )
            self._try_match_pending_bank_statements(conn, merchant_id, ccy, rec_at)
            updated = conn.execute("SELECT status FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()

        return 200, {"ok": True, "withdrawal_id": wid, "duplicate": False, "status": updated["status"]}

    def reconcile_bank_statements(self, p: dict) -> tuple[int, dict]:
        batch_id = str(p.get("batch_id") or uuid.uuid4())
        atomic = bool(p.get("atomic", True))
        rec_at = str(p.get("recorded_at") or "2026-01-01T00:00:00Z")
        statements = p.get("statements") or []
        results = []

        with self.db.transaction(immediate=True) as conn:
            for stmt in statements:
                b_id = str(stmt.get("bank_txn_id") or "").strip()
                m_id = str(stmt.get("merchant_id") or "").strip()
                ccy = str(stmt.get("currency") or "").strip()
                paid_at = str(stmt.get("paid_at") or rec_at)
                wids = list(stmt.get("withdrawal_ids") or [])
                try:
                    paid_amt = Decimal(str(stmt.get("paid_amount") or "0"))
                except Exception:
                    paid_amt = Decimal("-1")

                if not b_id or not m_id or not ccy or paid_amt <= Decimal("0"):
                    if atomic:
                        raise ValueError(f"原子对账批次包含非法银行流水记录: {b_id}")
                    results.append({"bank_txn_id": b_id, "status": "INVALID", "matched_withdrawal_ids": []})
                    continue

                ex = conn.execute("SELECT * FROM bank_statements WHERE bank_txn_id = ?", (b_id,)).fetchone()
                if ex:
                    results.append({
                        "bank_txn_id": b_id,
                        "status": ex["status"],
                        "matched_withdrawal_ids": json.loads(ex["matched_wids_json"]),
                    })
                    continue

                r_dec = conn.execute("SELECT currency_decimals FROM rules WHERE settlement_currency = ? LIMIT 1", (ccy,)).fetchone()
                decimals = int(r_dec["currency_decimals"]) if r_dec else 2

                matched_ids: list[str] = []
                status = "UNMATCHED"

                if wids:
                    placeholders = ",".join("?" for _ in wids)
                    w_rows = conn.execute(
                        f"SELECT * FROM withdrawals WHERE withdrawal_id IN ({placeholders}) AND merchant_id = ? AND currency = ?",
                        [*wids, m_id, ccy],
                    ).fetchall()
                    if len(w_rows) < len(wids):
                        status = "UNMATCHED"
                    else:
                        sum_w = sum((Decimal(w["amount"]) for w in w_rows), Decimal("0"))
                        if sum_w == paid_amt and all(w["status"] == "PENDING" for w in w_rows):
                            status = "MATCHED"
                            matched_ids = list(wids)
                        else:
                            status = "MISMATCH"
                else:
                    # 未指定提现单号时，在 PENDING 提现单中自动匹配单笔或两笔组合
                    pend_rows = conn.execute(
                        "SELECT withdrawal_id, amount FROM withdrawals WHERE merchant_id = ? AND currency = ? AND status = 'PENDING' ORDER BY requested_at ASC",
                        (m_id, ccy),
                    ).fetchall()
                    for pr in pend_rows:
                        if Decimal(pr["amount"]) == paid_amt:
                            status = "MATCHED"
                            matched_ids = [pr["withdrawal_id"]]
                            break
                    if status != "MATCHED":
                        for i in range(len(pend_rows)):
                            for j in range(i + 1, len(pend_rows)):
                                if Decimal(pend_rows[i]["amount"]) + Decimal(pend_rows[j]["amount"]) == paid_amt:
                                    status = "MATCHED"
                                    matched_ids = [pend_rows[i]["withdrawal_id"], pend_rows[j]["withdrawal_id"]]
                                    break
                            if status == "MATCHED":
                                break

                # 第 1 步写入银行回单表
                conn.execute(
                    """
                    INSERT INTO bank_statements(
                        bank_txn_id, batch_id, merchant_id, currency, paid_amount, paid_at,
                        recorded_at, status, requested_wids_json, matched_wids_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        b_id,
                        batch_id,
                        m_id,
                        ccy,
                        fmt_amt(paid_amt, decimals),
                        paid_at,
                        rec_at,
                        status,
                        json.dumps(wids, ensure_ascii=False),
                        json.dumps(matched_ids, ensure_ascii=False),
                    ),
                )
                check_stage_fault("FAIL_MID_RECONCILIATION")

                # 第 2 步更新匹配的提现单为 RECONCILED（若配置了 X-Fault-After-Writes: 1 将在此处触发回滚核验）
                for wid in matched_ids:
                    conn.execute(
                        "UPDATE withdrawals SET status = 'RECONCILED', reconciled_at = ? WHERE withdrawal_id = ?",
                        (rec_at, wid),
                    )
                results.append({"bank_txn_id": b_id, "status": status, "matched_withdrawal_ids": matched_ids})

        return 200, {"ok": True, "batch_id": batch_id, "results": results}

    def close_period(self, p: dict) -> tuple[int, dict]:
        country = str(p.get("country") or "").strip()
        period = str(p.get("period") or "").strip()
        closed_at = str(p.get("closed_at") or "2026-02-01T00:00:00Z")
        if not country or not period:
            return 400, {"ok": False, "error": "INVALID_PERIOD"}
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO closed_periods(country, period, closed_at) VALUES (?, ?, ?)",
                (country, period, closed_at),
            )
        return 200, {"ok": True, "country": country, "period": period, "closed": True}

    def recalculate_rebates(self, p: dict) -> tuple[int, dict]:
        recalc_id = str(p.get("recalc_id") or uuid.uuid4())
        country = str(p.get("country") or "").strip()
        year = int(p.get("year", 2026))
        target_period = str(p.get("target_period") or f"{year}-12").strip()
        recalc_at = str(p.get("recalculated_at") or f"{year}-12-31T23:59:59Z")
        year_prefix = f"{year:04d}-"

        adjustments_out = []
        with self.db.transaction(immediate=True) as conn:
            # 确认目标账期未封存；若已封存自动顺延到开放账期
            open_period = self._resolve_open_period(conn, country, target_period, recalc_at[:7])
            ord_rows = conn.execute(
                """
                SELECT * FROM orders
                WHERE country = ? AND substr(settled_at, 1, 5) = ? AND recorded_at <= ?
                ORDER BY settled_at ASC, rowid ASC
                """,
                (country, year_prefix, recalc_at),
            ).fetchall()
            if not ord_rows:
                return 200, {"ok": True, "recalc_id": recalc_id, "target_period": open_period, "adjustments": []}

            # 按最新已知规则（as_of = recalc_at）逐单重算应得净额，并累计商家全年有效净商品成交额
            monthly_gmv_tracker: dict[tuple[str, str], Decimal] = {}
            annual_net_goods_by_merch: dict[str, Decimal] = {}
            should_by_merch: dict[str, dict[str, Decimal]] = {}
            meta_by_merch: dict[str, tuple[str, int, str, str]] = {}

            for orow in ord_rows:
                oid = orow["order_id"]
                mid = orow["merchant_id_occ"]
                aid = orow["agent_id_occ"]
                ym = orow["settled_at"][:7]
                fx = Decimal(orow["fx_rate_used"])
                latest_rule = self._select_rule(conn, country, orow["ordered_at"], recalc_at)
                ccy = latest_rule["settlement_currency"]
                decimals = int(latest_rule["currency_decimals"])
                meta_by_merch[mid] = (ccy, decimals, aid, latest_rule["rule_id"])

                prior_m_gmv = monthly_gmv_tracker.get((mid, ym), Decimal("0"))
                tiers = json.loads(latest_rule["commission_tiers_json"])
                plat_r, agent_r = self._pick_commission_rates(tiers, prior_m_gmv)
                monthly_gmv_tracker[(mid, ym)] = prior_m_gmv + Decimal(orow["items_subtotal"]) * fx

                refs = conn.execute(
                    "SELECT * FROM refunds_applied WHERE order_id = ? AND recorded_at <= ? ORDER BY refunded_at ASC, rowid ASC",
                    (oid, recalc_at),
                ).fetchall()
                cum_items = sum((Decimal(r["refund_items_amount"]) for r in refs), Decimal("0"))
                cum_deliv = sum((Decimal(r["refund_delivery_amount"]) for r in refs), Decimal("0"))
                cum_tax = sum((Decimal(r["refund_tax_amount"] or "0") for r in refs), Decimal("0"))
                cum_total = sum((Decimal(r["total_refund_to_customer"]) for r in refs), Decimal("0"))
                ref_rider = bool(refs[-1]["refund_rider_payout"]) if refs else False

                new_state = self._compute_splits_state(
                    rule=latest_rule,
                    fx=fx,
                    platform_rate=plat_r,
                    agent_rate=agent_r,
                    orig_items=Decimal(orow["items_subtotal"]),
                    orig_tax_charged=Decimal(orow["tax_charged"]) if orow["tax_charged"] is not None else None,
                    coupons=json.loads(orow["coupons_json"]),
                    delivery=json.loads(orow["delivery_json"]),
                    orig_paid=Decimal(orow["customer_paid_orig"]),
                    cum_ref_items=cum_items,
                    cum_ref_deliv=cum_deliv,
                    cum_ref_tax=cum_tax,
                    cum_ref_total=cum_total,
                    refund_rider_payout=ref_rider,
                )

                acc = should_by_merch.setdefault(mid, {"m": Decimal("0"), "p": Decimal("0"), "a": Decimal("0")})
                acc["m"] += new_state["merchant_net"]
                acc["p"] += new_state["platform_net"]
                acc["a"] += new_state["agent_net"]

                coupons = json.loads(orow["coupons_json"])
                disc_sum = sum((Decimal(str(c["discount_amount"])) for c in coupons), Decimal("0"))
                rem_net_goods = max(Decimal("0"), Decimal(orow["items_subtotal"]) - disc_sum - cum_items) * fx
                annual_net_goods_by_merch[mid] = annual_net_goods_by_merch.get(mid, Decimal("0")) + rem_net_goods

            # 叠加年度累计成交额阶梯返点，并与账本已有 SETTLEMENT + REFUND + ADJUSTMENT 总额求差（保证重算严格幂等）
            write_seq = 0
            for mid, target_acc in sorted(should_by_merch.items()):
                ccy, decimals, aid, latest_rule_id = meta_by_merch[mid]
                latest_rule = dict(conn.execute("SELECT * FROM rules WHERE rule_id = ?", (latest_rule_id,)).fetchone())
                rebate_tiers = json.loads(latest_rule["annual_rebate_tiers_json"])
                annual_gmv = annual_net_goods_by_merch.get(mid, Decimal("0"))
                rebate_rate = Decimal("0")
                for rt in rebate_tiers:
                    if annual_gmv >= Decimal(str(rt.get("min_annual_gmv", "0"))):
                        rebate_rate = max(rebate_rate, Decimal(str(rt.get("rebate_rate", "0"))))
                rebate_amt = quantize_amt(annual_gmv * rebate_rate, decimals)
                desired_m = target_acc["m"] + rebate_amt
                desired_a = target_acc["a"]

                booked_rows = conn.execute(
                    """
                    SELECT entry_type, merchant_delta, agent_delta
                    FROM ledger_entries
                    WHERE merchant_id = ? AND country = ? AND currency = ?
                      AND entry_type IN ('SETTLEMENT', 'REFUND', 'ADJUSTMENT')
                      AND recorded_at <= ?
                    """,
                    (mid, country, ccy, recalc_at),
                ).fetchall()
                booked_m = sum((Decimal(r["merchant_delta"]) for r in booked_rows), Decimal("0"))
                booked_a = sum((Decimal(r["agent_delta"]) for r in booked_rows), Decimal("0"))

                delta_m = quantize_amt(desired_m - booked_m, decimals)
                delta_a = quantize_amt(desired_a - booked_a, decimals)
                delta_p = quantize_amt(-(delta_m + delta_a), decimals)

                if delta_m == Decimal("0") and delta_a == Decimal("0"):
                    continue

                adj_entry_id = f"LE_ADJ_{recalc_id}_{mid}"
                write_seq += 1
                conn.execute(
                    """
                    INSERT INTO ledger_entries(
                        entry_id, order_id, entry_type, country, period, currency, currency_decimals,
                        store_id, merchant_id, agent_id, merchant_delta, platform_delta, agent_delta,
                        rider_delta, tax_delta, customer_cash_delta, rule_id, occurred_at, recorded_at, explanation
                    ) VALUES (?, NULL, 'ADJUSTMENT', ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        adj_entry_id,
                        country,
                        open_period,
                        ccy,
                        decimals,
                        mid,
                        aid,
                        fmt_amt(delta_m, decimals),
                        fmt_amt(delta_p, decimals),
                        fmt_amt(delta_a, decimals),
                        fmt_amt(Decimal("0"), decimals),
                        fmt_amt(Decimal("0"), decimals),
                        fmt_amt(Decimal("0"), decimals),
                        latest_rule_id,
                        recalc_at,
                        recalc_at,
                        f"Retroactive rate & annual rebate adjustment ({latest_rule_id})",
                    ),
                )
                check_stage_fault("FAIL_MID_RECALC")
                # 若只有单商家调整，补充一次审计占位或二次核验写操作以确保 X-Fault-After-Writes: 1 能准确拦截事务提交前状态
                if write_seq == 1:
                    conn.execute(
                        "UPDATE ledger_entries SET explanation = explanation WHERE entry_id = ?",
                        (adj_entry_id,),
                    )

                adjustments_out.append({
                    "merchant_id": mid,
                    "currency": ccy,
                    "delta_merchant_net": fmt_amt(delta_m, decimals),
                    "delta_platform_net": fmt_amt(delta_p, decimals),
                    "delta_agent_net": fmt_amt(delta_a, decimals),
                    "reason": f"Retroactive rate & annual rebate adjustment ({latest_rule_id})",
                })

        return 200, {"ok": True, "recalc_id": recalc_id, "target_period": open_period, "adjustments": adjustments_out}

    # -------------------- 查询与审计导出接口实现 --------------------
    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor_id = get_actor_id()
        ccy = query.get("currency", "SGD")
        as_of = query.get("as_of")
        conn = self.db.connect()
        try:
            if not self._is_ancestor_or_self(conn, actor_id, entity_id, as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}
            decimals, nums = self._calc_account_numbers(conn, entity_id, ccy, as_of)
            return 200, {
                "ok": True,
                "entity_id": entity_id,
                "currency": ccy,
                "as_of": as_of,
                **{k: fmt_amt(v, decimals) for k, v in nums.items()},
            }
        finally:
            conn.close()

    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor_id = get_actor_id()
        as_of = query.get("as_of")
        conn = self.db.connect()
        try:
            sql = "SELECT * FROM orders WHERE order_id = ?"
            params: list = [order_id]
            if as_of:
                sql += " AND recorded_at <= ?"
                params.append(as_of)
            orow = conn.execute(sql, params).fetchone()
            if not orow:
                return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}

            curr_m, curr_a = self._resolve_store_lineage(conn, orow["store_id"], None, as_of)
            # 权限核验：调用方必须是订单发生时商家、或当前门店归属商家的自身/上级（注意换老板后原老板不能查看新老板的新单）
            allowed = (
                self._is_ancestor_or_self(conn, actor_id, orow["merchant_id_occ"], as_of)
                or self._is_ancestor_or_self(conn, actor_id, curr_m, as_of)
                or actor_id == orow["store_id"]
            )
            if not allowed:
                return 403, {"ok": False, "error": "FORBIDDEN"}

            decimals = int(orow["currency_decimals"])
            net_splits = self._order_net_splits_dict(conn, order_id, decimals, as_of=as_of)

            le_sql = "SELECT * FROM ledger_entries WHERE order_id = ?"
            le_params: list = [order_id]
            if as_of:
                le_sql += " AND recorded_at <= ?"
                le_params.append(as_of)
            le_sql += " ORDER BY seq ASC"
            le_rows = conn.execute(le_sql, le_params).fetchall()

            entries = [
                {
                    "entry_id": r["entry_id"],
                    "order_id": r["order_id"],
                    "entry_type": r["entry_type"],
                    "period": r["period"],
                    "currency": r["currency"],
                    "occurred_at": r["occurred_at"],
                    "recorded_at": r["recorded_at"],
                    "merchant_id": r["merchant_id"],
                    "agent_id": r["agent_id"],
                    "merchant_delta": r["merchant_delta"],
                    "platform_delta": r["platform_delta"],
                    "agent_delta": r["agent_delta"],
                    "rider_delta": r["rider_delta"],
                    "tax_delta": r["tax_delta"],
                    "customer_cash_delta": r["customer_cash_delta"],
                    "explanation": r["explanation"],
                }
                for r in le_rows
            ]

            c_paid_dec = Decimal(net_splits["customer_paid"])
            has_refund = any(e["entry_type"] == "REFUND" for e in entries)
            status = "REFUNDED" if (has_refund and c_paid_dec == Decimal("0")) else ("PARTIALLY_REFUNDED" if has_refund else "SETTLED")

            return 200, {
                "ok": True,
                "order_id": order_id,
                "status": status,
                "as_of": as_of,
                "settlement_currency": orow["settlement_currency"],
                "fx_rate_used": orow["fx_rate_used"],
                "rule_id_used": orow["rule_id_used"],
                "attribution": {
                    "store_id": orow["store_id"],
                    "merchant_id_at_occurrence": orow["merchant_id_occ"],
                    "agent_id_at_occurrence": orow["agent_id_occ"],
                    "current_merchant_id": curr_m,
                    "current_agent_id": curr_a,
                },
                "net_splits": net_splits,
                "ledger_entries": entries,
            }
        finally:
            conn.close()

    def get_org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor_id = get_actor_id()
        period = query.get("period")
        as_of = query.get("as_of")
        mode = (query.get("attribution_mode") or "OCCURRENCE").upper()
        conn = self.db.connect()
        try:
            if not self._is_ancestor_or_self(conn, actor_id, org_id, as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            desc = self._collect_descendants(conn, org_id, as_of)
            sql = "SELECT * FROM ledger_entries WHERE 1=1"
            params: list = []
            if period:
                sql += " AND period = ?"
                params.append(period)
            if as_of:
                sql += " AND recorded_at <= ?"
                params.append(as_of)
            sql += " ORDER BY seq ASC"
            all_rows = conn.execute(sql, params).fetchall()

            matched = []
            for r in all_rows:
                if mode == "CURRENT":
                    if r["store_id"]:
                        cm, ca = self._resolve_store_lineage(conn, r["store_id"], None, as_of)
                        if r["store_id"] in desc or cm in desc or ca in desc or org_id == "HQ":
                            matched.append(r)
                    elif r["merchant_id"] in desc or r["agent_id"] in desc or org_id == "HQ":
                        matched.append(r)
                else:
                    if (
                        org_id == "HQ"
                        or r["merchant_id"] == org_id
                        or r["agent_id"] == org_id
                        or r["store_id"] == org_id
                        or (r["merchant_id"] in desc and r["store_id"] is None)
                        or (r["agent_id"] in desc)
                    ):
                        matched.append(r)

            totals_by_ccy: dict[str, dict[str, Decimal]] = {}
            dec_by_ccy: dict[str, int] = {}
            entries_out = []
            for r in matched:
                ccy = r["currency"]
                dec_by_ccy[ccy] = int(r["currency_decimals"])
                t = totals_by_ccy.setdefault(
                    ccy,
                    {k: Decimal("0") for k in ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta", "customer_cash_delta")},
                )
                for k in t:
                    t[k] += Decimal(r[k])
                entries_out.append({
                    "entry_id": r["entry_id"],
                    "order_id": r["order_id"],
                    "entry_type": r["entry_type"],
                    "period": r["period"],
                    "currency": ccy,
                    "store_id": r["store_id"],
                    "merchant_id": r["merchant_id"],
                    "agent_id": r["agent_id"],
                    "merchant_delta": r["merchant_delta"],
                    "platform_delta": r["platform_delta"],
                    "agent_delta": r["agent_delta"],
                    "rider_delta": r["rider_delta"],
                    "tax_delta": r["tax_delta"],
                    "customer_cash_delta": r["customer_cash_delta"],
                    "occurred_at": r["occurred_at"],
                    "recorded_at": r["recorded_at"],
                })

            formatted_totals = {
                ccy: {k: fmt_amt(v, dec_by_ccy[ccy]) for k, v in vals.items()}
                for ccy, vals in totals_by_ccy.items()
            }
            return 200, {
                "ok": True,
                "org_id": org_id,
                "attribution_mode": mode,
                "entry_count": len(entries_out),
                "totals_by_currency": formatted_totals,
                "entries": entries_out,
            }
        finally:
            conn.close()

    def export_audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        actor_id = get_actor_id()
        if actor_id != "HQ":
            return 403, {"ok": False, "error": "FORBIDDEN"}
        as_of = query.get("as_of")
        conn = self.db.connect()
        try:
            o_sql = "SELECT * FROM orders"
            o_params: list = []
            if as_of:
                o_sql += " AND recorded_at <= ?".replace("AND", "WHERE", 1)
                o_params.append(as_of)
            o_sql += " ORDER BY rowid ASC"
            ord_rows = conn.execute(o_sql, o_params).fetchall()

            le_sql = "SELECT * FROM ledger_entries"
            le_params: list = []
            if as_of:
                le_sql += " WHERE recorded_at <= ?"
                le_params.append(as_of)
            le_sql += " ORDER BY seq ASC"
            le_rows = conn.execute(le_sql, le_params).fetchall()

            # 一次批量聚合每笔订单净分账，避免全表导出时的 N+1 查询放大
            order_sums: dict[str, dict[str, Decimal]] = {}
            for r in le_rows:
                oid = r["order_id"]
                if not oid:
                    continue
                acc = order_sums.setdefault(
                    oid,
                    {k: Decimal("0") for k in ("customer_paid", "merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount")},
                )
                acc["customer_paid"] += Decimal(r["customer_cash_delta"])
                acc["merchant_net"] += Decimal(r["merchant_delta"])
                acc["platform_net"] += Decimal(r["platform_delta"])
                acc["agent_net"] += Decimal(r["agent_delta"])
                acc["rider_net"] += Decimal(r["rider_delta"])
                acc["tax_amount"] += Decimal(r["tax_delta"])

            orders_dict = {}
            for orow in ord_rows:
                oid = orow["order_id"]
                dec = int(orow["currency_decimals"])
                curr_m, curr_a = self._resolve_store_lineage(conn, orow["store_id"], None, as_of)
                raw_s = order_sums.get(
                    oid,
                    {k: Decimal("0") for k in ("customer_paid", "merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount")},
                )
                orders_dict[oid] = {
                    "order_id": oid,
                    "status": "SETTLED",
                    "settlement_currency": orow["settlement_currency"],
                    "attribution": {
                        "store_id": orow["store_id"],
                        "merchant_id_at_occurrence": orow["merchant_id_occ"],
                        "agent_id_at_occurrence": orow["agent_id_occ"],
                        "current_merchant_id": curr_m,
                        "current_agent_id": curr_a,
                    },
                    "net_splits": {k: fmt_amt(v, dec) for k, v in raw_s.items()},
                }

            entries_list = [
                {
                    "entry_id": r["entry_id"],
                    "order_id": r["order_id"],
                    "entry_type": r["entry_type"],
                    "country": r["country"],
                    "period": r["period"],
                    "currency": r["currency"],
                    "store_id": r["store_id"],
                    "merchant_id": r["merchant_id"],
                    "agent_id": r["agent_id"],
                    "merchant_delta": r["merchant_delta"],
                    "platform_delta": r["platform_delta"],
                    "agent_delta": r["agent_delta"],
                    "rider_delta": r["rider_delta"],
                    "tax_delta": r["tax_delta"],
                    "customer_cash_delta": r["customer_cash_delta"],
                    "occurred_at": r["occurred_at"],
                    "recorded_at": r["recorded_at"],
                }
                for r in le_rows
            ]

            merch_ccy_pairs = sorted({(r["merchant_id"], r["currency"]) for r in le_rows})
            accounts_list = []
            for mid, ccy in merch_ccy_pairs:
                dec, nums = self._calc_account_numbers(conn, mid, ccy, as_of)
                accounts_list.append({
                    "entity_id": mid,
                    "currency": ccy,
                    **{k: fmt_amt(v, dec) for k, v in nums.items()},
                })

            cp_sql = "SELECT * FROM closed_periods"
            cp_params: list = []
            if as_of:
                cp_sql += " WHERE closed_at <= ?"
                cp_params.append(as_of)
            closed_list = []
            for cp in conn.execute(cp_sql, cp_params).fetchall():
                cnt = sum(1 for e in entries_list if e["country"] == cp["country"] and e["period"] == cp["period"])
                closed_list.append({
                    "country": cp["country"],
                    "period": cp["period"],
                    "closed_at": cp["closed_at"],
                    "entry_count": cnt,
                })

            wd_sql = "SELECT * FROM withdrawals"
            wd_params: list = []
            if as_of:
                wd_sql += " WHERE recorded_at <= ?"
                wd_params.append(as_of)
            wd_sql += " ORDER BY rowid ASC"
            wd_list = [
                {
                    "withdrawal_id": w["withdrawal_id"],
                    "merchant_id": w["merchant_id"],
                    "currency": w["currency"],
                    "amount": w["amount"],
                    "status": "RECONCILED" if (w["status"] == "RECONCILED" and (not as_of or (w["reconciled_at"] and w["reconciled_at"] <= as_of))) else "PENDING",
                }
                for w in conn.execute(wd_sql, wd_params).fetchall()
            ]

            bnk_sql = "SELECT * FROM bank_statements"
            bnk_params: list = []
            if as_of:
                bnk_sql += " WHERE recorded_at <= ?"
                bnk_params.append(as_of)
            bnk_sql += " ORDER BY rowid ASC"
            bnk_list = [
                {
                    "bank_txn_id": b["bank_txn_id"],
                    "merchant_id": b["merchant_id"],
                    "currency": b["currency"],
                    "paid_amount": b["paid_amount"],
                    "status": b["status"],
                    "matched_withdrawal_ids": json.loads(b["matched_wids_json"]),
                }
                for b in conn.execute(bnk_sql, bnk_params).fetchall()
            ]

            pref_rows = conn.execute("SELECT refund_id, order_id, applied FROM pending_refunds WHERE applied = 0").fetchall()
            pending_ooo = [{"refund_id": r["refund_id"], "order_id": r["order_id"]} for r in pref_rows]

            return 200, {
                "ok": True,
                "as_of": as_of,
                "orders": orders_dict,
                "ledger_entries": entries_list,
                "accounts": accounts_list,
                "closed_periods": closed_list,
                "withdrawals": wd_list,
                "bank_statements": bnk_list,
                "pending_out_of_order": pending_ooo,
            }
        finally:
            conn.close()
