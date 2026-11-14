# -*- coding: utf-8 -*-
"""多国清结算全生命周期业务服务层（service.py · 覆盖三轮全部 38 个业务接口）。"""
from __future__ import annotations

from decimal import Decimal
import datetime
import hashlib
import json
import sqlite3
import uuid

from calculator import (
    CalcValidationError,
    allocate_proportional,
    compute_cancellation_splits,
    compute_completion_splits,
    compute_partial_refund_deltas,
    compute_progressive_commission,
    default_decimals_for_currency,
    find_subset_sum_withdrawals,
    fmt_ccy,
    parse_dec,
    prepare_order_pricing,
    r_ccy,
)
from db import DatabaseManager, check_stage_fault, get_actor_id
from schema import STAGE_LEVEL, ensure_schema


def _payload_hash(obj: dict, ignore_keys: set[str] | None = None) -> str:
    ig = ignore_keys or {"recorded_at"}
    filtered = {k: v for k, v in obj.items() if k not in ig}
    canon = json.dumps(filtered, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _parse_iso_dt(iso_str: str) -> datetime.datetime:
    s = str(iso_str).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def _next_period_str(period_ym: str) -> str:
    y_str, m_str = period_ym.split("-", 1)
    y, m = int(y_str), int(m_str)
    if m >= 12:
        return f"{y + 1:04d}-01"
    return f"{y:04d}-{m + 1:02d}"


class SettlementService:
    """清结算领域服务：统一协调原子事务、双时间线查询、层级权限隔离与总账单源真相。"""

    def __init__(self, db_manager: DatabaseManager, stage: int | None = None) -> None:
        self.db = db_manager
        self.stage = int(stage if stage is not None else STAGE_LEVEL)
        self.init_schema()

    def init_schema(self) -> None:
        with self.db.transaction(immediate=True) as conn:
            ensure_schema(conn, stage=self.stage)

    def reset(self) -> dict:
        self.db.reset_database()
        self.init_schema()
        return {"ok": True, "reset": True}

    # ==================== 通用基础查询与权限辅助 ====================
    @staticmethod
    def _has_table(conn: sqlite3.Connection, table_name: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ? LIMIT 1",
            (table_name,),
        ).fetchone()
        return row is not None

    def _currency_decimals(self, conn: sqlite3.Connection, currency: str, as_of: str | None = None) -> int:
        ccy = str(currency or "EUR").upper()
        sql = "SELECT currency_decimals FROM settlement_rules WHERE settlement_currency = ?"
        params: list = [ccy]
        if as_of:
            sql += " AND published_at <= ?"
            params.append(as_of)
        sql += " ORDER BY seq DESC LIMIT 1"
        row = conn.execute(sql, params).fetchone()
        if row is not None:
            return int(row["currency_decimals"])
        return default_decimals_for_currency(ccy)

    def _get_org_node(
        self,
        conn: sqlite3.Connection,
        node_id: str,
        biz_at: str | None = None,
        as_of: str | None = None,
    ) -> dict | None:
        sql = "SELECT node_id, node_type, parent_id, country, effective_from, recorded_at FROM org_changes WHERE node_id = ?"
        params: list = [node_id]
        if biz_at:
            sql += " AND effective_from <= ?"
            params.append(biz_at)
        if as_of:
            sql += " AND recorded_at <= ?"
            params.append(as_of)
        sql += " ORDER BY effective_from DESC, seq DESC LIMIT 1"
        row = conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def _all_active_org_nodes(
        self,
        conn: sqlite3.Connection,
        biz_at: str | None = None,
        as_of: str | None = None,
    ) -> dict[str, dict]:
        sql = "SELECT seq, node_id, node_type, parent_id, country, effective_from, recorded_at FROM org_changes WHERE 1=1"
        params: list = []
        if biz_at:
            sql += " AND effective_from <= ?"
            params.append(biz_at)
        if as_of:
            sql += " AND recorded_at <= ?"
            params.append(as_of)
        sql += " ORDER BY effective_from ASC, seq ASC"
        latest: dict[str, dict] = {}
        for r in conn.execute(sql, params).fetchall():
            latest[str(r["node_id"])] = dict(r)
        return latest

    def _descendants_of(self, nodes_map: dict[str, dict], root_id: str) -> list[str]:
        children_by_parent: dict[str, list[str]] = {}
        for nid, meta in nodes_map.items():
            pid = meta.get("parent_id")
            if pid:
                children_by_parent.setdefault(str(pid), []).append(nid)
        for pid in children_by_parent:
            children_by_parent[pid].sort()

        descendants: list[str] = []
        stack = list(children_by_parent.get(root_id, []))
        visited = {root_id}
        while stack:
            cur = stack.pop(0)
            if cur in visited:
                continue
            visited.add(cur)
            descendants.append(cur)
            stack.extend(children_by_parent.get(cur, []))
        return descendants

    def _can_access(self, conn: sqlite3.Connection, actor_id: str, target_id: str, as_of: str | None = None) -> bool:
        actor = (actor_id or "HQ").strip()
        target = (target_id or "").strip()
        if not actor or actor == "HQ" or actor == target:
            return True
        nodes = self._all_active_org_nodes(conn, biz_at=as_of, as_of=as_of)
        if actor in nodes and target in nodes:
            return target in set(self._descendants_of(nodes, actor))
        # 若 target 是骑手，检查 actor 是否有权管理该骑手所属代理
        rider = self._get_rider_at(conn, target, biz_at=as_of, as_of=as_of)
        if rider:
            ag_id = rider["agent_id"]
            if actor == ag_id:
                return True
            if actor in nodes and ag_id in nodes:
                return ag_id in set(self._descendants_of(nodes, actor))
        return False

    def _get_rider_at(
        self,
        conn: sqlite3.Connection,
        rider_id: str,
        biz_at: str | None = None,
        as_of: str | None = None,
    ) -> dict | None:
        sql = "SELECT rider_id, agent_id, country, tier, effective_from, recorded_at FROM riders WHERE rider_id = ?"
        params: list = [rider_id]
        if biz_at:
            sql += " AND effective_from <= ?"
            params.append(biz_at)
        if as_of:
            sql += " AND recorded_at <= ?"
            params.append(as_of)
        sql += " ORDER BY effective_from DESC, seq DESC LIMIT 1"
        row = conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def _get_store_status_at(
        self,
        conn: sqlite3.Connection,
        store_id: str,
        biz_at: str,
        as_of: str | None = None,
    ) -> str:
        sql = "SELECT status FROM store_status_events WHERE store_id = ? AND effective_from <= ?"
        params: list = [store_id, biz_at]
        if as_of:
            sql += " AND recorded_at <= ?"
            params.append(as_of)
        sql += " ORDER BY effective_from DESC, seq DESC LIMIT 1"
        row = conn.execute(sql, params).fetchone()
        return str(row["status"]) if row else "ACTIVE"

    def _find_active_rule(
        self,
        conn: sqlite3.Connection,
        country: str,
        biz_at: str,
        as_of: str | None = None,
    ) -> dict | None:
        sql = """
            SELECT * FROM settlement_rules
            WHERE country = ?
              AND effective_from <= ?
              AND (effective_to IS NULL OR effective_to > ?)
        """
        params: list = [country.upper(), biz_at, biz_at]
        if as_of:
            sql += " AND published_at <= ?"
            params.append(as_of)
        sql += " ORDER BY published_at DESC, effective_from DESC, seq DESC LIMIT 1"
        row = conn.execute(sql, params).fetchone()
        return self._hydrate_rule(row) if row else None

    @staticmethod
    def _hydrate_rule(row: sqlite3.Row) -> dict:
        d = dict(row)
        d["category_tax_rates"] = json.loads(d.get("category_tax_rates_json") or "{}")
        d["commission_tiers"] = json.loads(d.get("commission_tiers_json") or "[]")
        d["annual_rebate_tiers"] = json.loads(d.get("annual_rebate_tiers_json") or "[]")
        d["ext_config"] = json.loads(d.get("ext_config_json") or "{}")
        return d

    def _resolve_contract_override(
        self,
        conn: sqlite3.Connection,
        store_id: str,
        merchant_id: str,
        biz_at: str,
        as_of: str | None = None,
    ) -> dict | None:
        if not self._has_table(conn, "contract_overrides"):
            return None
        for t_type, t_id in (("STORE", store_id), ("MERCHANT", merchant_id)):
            sql = """
                SELECT * FROM contract_overrides
                WHERE target_type = ? AND target_id = ?
                  AND effective_from <= ?
                  AND (effective_to IS NULL OR effective_to > ?)
            """
            params: list = [t_type, t_id, biz_at, biz_at]
            if as_of:
                sql += " AND recorded_at <= ?"
                params.append(as_of)
            sql += " ORDER BY effective_from DESC, seq DESC LIMIT 1"
            row = conn.execute(sql, params).fetchone()
            if row:
                d = dict(row)
                d["commission_tiers"] = json.loads(d["commission_tiers_json"])
                return d
        return None

    def _resolve_open_period(
        self,
        conn: sqlite3.Connection,
        country: str,
        natural_period: str,
        recorded_at: str,
    ) -> str:
        if not self._has_table(conn, "closed_periods"):
            return natural_period
        closed = {
            str(r["period"])
            for r in conn.execute("SELECT period FROM closed_periods WHERE country = ?", (country.upper(),)).fetchall()
        }
        if natural_period not in closed:
            return natural_period
        rec_period = str(recorded_at)[:7]
        candidate = max(natural_period, rec_period)
        for _ in range(120):
            if candidate not in closed:
                return candidate
            candidate = _next_period_str(candidate)
        return candidate

    def _insert_ledger_entry(
        self,
        conn: sqlite3.Connection,
        *,
        ref_key: str,
        order_id: str | None,
        entry_type: str,
        country: str,
        natural_period: str,
        currency: str,
        decimals: int,
        store_id: str | None,
        merchant_id: str | None,
        agent_id: str | None,
        rider_id: str | None,
        merchant_delta: str,
        platform_delta: str,
        agent_delta: str,
        rider_delta: str,
        tax_delta: str,
        customer_cash_delta: str,
        occurred_at: str,
        recorded_at: str,
        explanation: str,
        category_tax: dict[str, str] | None = None,
        rule_id: str | None = None,
    ) -> str:
        # 写入前硬核守恒自检：五方变动和必须严格等于 customer_cash_delta
        s5 = (
            Decimal(merchant_delta)
            + Decimal(platform_delta)
            + Decimal(agent_delta)
            + Decimal(rider_delta)
            + Decimal(tax_delta)
        )
        if s5 != Decimal(customer_cash_delta):
            raise RuntimeError(
                f"总账五方守恒断言失败 [{entry_type}/{ref_key}]: sum5={s5} != cash={customer_cash_delta}"
            )

        period = self._resolve_open_period(conn, country, natural_period, recorded_at)
        entry_id = f"LE_{uuid.uuid4().hex[:12].upper()}"
        conn.execute(
            """
            INSERT INTO ledger_entries(
                entry_id, ref_key, order_id, entry_type, country, period,
                currency, currency_decimals, store_id, merchant_id, agent_id, rider_id,
                merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                category_tax_json, rule_id, occurred_at, recorded_at, explanation
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry_id,
                ref_key,
                order_id,
                entry_type,
                country.upper(),
                period,
                currency.upper(),
                int(decimals),
                store_id,
                merchant_id,
                agent_id,
                rider_id,
                merchant_delta,
                platform_delta,
                agent_delta,
                rider_delta,
                tax_delta,
                customer_cash_delta,
                json.dumps(category_tax or {}, ensure_ascii=False),
                rule_id,
                occurred_at,
                recorded_at,
                explanation,
            ),
        )
        return period

    def _resolve_store_liability_owner(
        self,
        conn: sqlite3.Connection,
        ord_row: sqlite3.Row | dict,
        event_occurred_at: str,
        as_of: str | None = None,
    ) -> tuple[str, str]:
        """对历史老订单的新发退款/争议判定责任归属商家与代理（区分 CLEAN_CUTOFF vs ASSUME_LIABILITIES）。"""
        merch_occ = str(ord_row["merchant_id_occ"])
        agent_occ = str(ord_row["agent_id_occ"])
        if not self._has_table(conn, "store_transfers"):
            return merch_occ, agent_occ

        sql = """
            SELECT new_merchant_id, new_agent_id, transfer_mode
            FROM store_transfers
            WHERE store_id = ? AND effective_from <= ?
        """
        params: list = [str(ord_row["store_id"]), event_occurred_at]
        if as_of:
            sql += " AND recorded_at <= ?"
            params.append(as_of)
        sql += " ORDER BY effective_from ASC, seq ASC"
        cur_m, cur_a = merch_occ, agent_occ
        for tr in conn.execute(sql, params).fetchall():
            if str(tr["transfer_mode"]).upper() == "ASSUME_LIABILITIES":
                cur_m = str(tr["new_merchant_id"])
                cur_a = str(tr["new_agent_id"])
        return cur_m, cur_a

    def _merchant_prior_monthly_gmv(
        self,
        conn: sqlite3.Connection,
        merchant_id: str,
        country: str,
        period_ym: str,
        exclude_order_id: str | None = None,
        as_of: str | None = None,
    ) -> Decimal:
        """统计商家当月在当前订单之前已生效的有效不含税净成交额（用于实时累进分段抽成）。"""
        sql = """
            SELECT order_id, status, calc_detail_json, settled_recorded_at
            FROM orders
            WHERE merchant_id_occ = ? AND country = ? AND substr(ordered_at, 1, 7) = ?
              AND status IN ('COMPLETED', 'CANCELLED')
        """
        params: list = [merchant_id, country.upper(), period_ym]
        if as_of:
            sql += " AND settled_recorded_at <= ?"
            params.append(as_of)
        total = Decimal("0")
        for r in conn.execute(sql, params).fetchall():
            if exclude_order_id and str(r["order_id"]) == exclude_order_id:
                continue
            detail = json.loads(r["calc_detail_json"] or "{}")
            if str(r["status"]) == "COMPLETED":
                summ = detail.get("settled_summary") or {}
                base_gmv = Decimal(str(summ.get("effective_ex_tax_gmv") or "0"))
                rev_ex = sum((Decimal(str(ln.get("rev_ex_tax_cum") or "0")) for ln in (detail.get("lines") or [])), Decimal("0"))
                total += max(Decimal("0"), base_gmv - rev_ex)
            elif str(r["status"]) == "CANCELLED":
                total += Decimal(str(detail.get("cancelled_effective_gmv") or "0"))
        return total

    # ==================== 多资金池账户实时/双时间线聚合 ====================
    def _compute_account_state(
        self,
        conn: sqlite3.Connection,
        entity_id: str,
        currency: str,
        as_of: str | None = None,
    ) -> tuple[int, dict[str, Decimal]]:
        ccy = currency.upper()
        decimals = self._currency_decimals(conn, ccy, as_of=as_of)
        z = r_ccy(Decimal("0"), decimals)

        # 识别主体在哪几个总账列上有份额（兼容商家、代理、骑手及平台 HQ）
        pending_bal = Decimal("0")
        settled_raw = Decimal("0")

        if entity_id == "HQ":
            col_expr = "le.platform_delta"
            where_entity = "1=1"
            entity_params: list = []
        else:
            # 同一实体 ID 不会跨角色冲突，安全合并其在 merchant / agent / rider 角色上的分录
            col_expr = """
                (CASE WHEN le.merchant_id = ? THEN CAST(le.merchant_delta AS TEXT) ELSE '0' END)
            """
            where_entity = "(le.merchant_id = ? OR le.agent_id = ? OR le.rider_id = ?)"
            entity_params = [entity_id, entity_id, entity_id]

        sql = f"""
            SELECT le.order_id, le.entry_type,
                   le.merchant_id, le.agent_id, le.rider_id,
                   le.merchant_delta, le.platform_delta, le.agent_delta, le.rider_delta,
                   o.released_recorded_at
            FROM ledger_entries le
            LEFT JOIN orders o ON le.order_id = o.order_id
            WHERE le.currency = ? AND {where_entity}
        """
        params: list = [ccy, *entity_params]
        if as_of:
            sql += " AND le.recorded_at <= ?"
            params.append(as_of)

        order_bound_types = {
            "SETTLEMENT",
            "CANCELLATION",
            "REFUND",
            "DELIVERY_ADJUSTMENT",
            "STORE_TRANSFER_OUT",
            "STORE_TRANSFER_IN",
        }
        for r in conn.execute(sql, params).fetchall():
            delta = Decimal("0")
            if entity_id == "HQ":
                delta = Decimal(str(r["platform_delta"]))
            else:
                if r["merchant_id"] == entity_id:
                    delta += Decimal(str(r["merchant_delta"]))
                if r["agent_id"] == entity_id:
                    delta += Decimal(str(r["agent_delta"]))
                if r["rider_id"] == entity_id:
                    delta += Decimal(str(r["rider_delta"]))
            if delta == Decimal("0"):
                continue

            oid = r["order_id"]
            etype = str(r["entry_type"])
            rel_rec = r["released_recorded_at"]
            is_order_unreleased = (
                oid is not None
                and etype in order_bound_types
                and (rel_rec is None or (as_of is not None and str(rel_rec) > as_of))
            )
            if is_order_unreleased:
                pending_bal += delta
            else:
                settled_raw += delta

        # 争议冻结池
        frozen_bal = Decimal("0")
        if self._has_table(conn, "disputes"):
            d_sql = "SELECT freeze_amount, resolve_recorded_at FROM disputes WHERE merchant_id = ? AND currency = ?"
            d_params: list = [entity_id, ccy]
            if as_of:
                d_sql += " AND open_recorded_at <= ?"
                d_params.append(as_of)
            for dr in conn.execute(d_sql, d_params).fetchall():
                res_rec = dr["resolve_recorded_at"]
                still_open = (res_rec is None) or (as_of is not None and str(res_rec) > as_of)
                if still_open:
                    frozen_bal += Decimal(str(dr["freeze_amount"]))

        # 提现池（区分 PENDING vs RECONCILED vs RETURNED）
        withdrawn_tot = Decimal("0")
        pending_wd = Decimal("0")
        if self._has_table(conn, "withdrawals"):
            w_sql = """
                SELECT amount, status, reconciled_recorded_at, returned_recorded_at
                FROM withdrawals
                WHERE entity_id = ? AND currency = ?
            """
            w_params: list = [entity_id, ccy]
            if as_of:
                w_sql += " AND recorded_at <= ?"
                w_params.append(as_of)
            for wr in conn.execute(w_sql, w_params).fetchall():
                ret_rec = wr["returned_recorded_at"]
                is_returned = (ret_rec is not None) and (as_of is None or str(ret_rec) <= as_of)
                if is_returned:
                    continue
                rec_rec = wr["reconciled_recorded_at"]
                is_reconciled = (rec_rec is not None) and (as_of is None or str(rec_rec) <= as_of)
                amt = Decimal(str(wr["amount"]))
                if is_reconciled:
                    withdrawn_tot += amt
                else:
                    pending_wd += amt

        net_after_wd = r_ccy(settled_raw - withdrawn_tot - pending_wd, decimals)
        if net_after_wd < Decimal("0"):
            debt_bal = r_ccy(-net_after_wd, decimals)
            avail_bal = z
        else:
            debt_bal = z
            avail_bal = max(z, r_ccy(net_after_wd - frozen_bal, decimals))

        return decimals, {
            "pending_balance": r_ccy(pending_bal, decimals),
            "settled_balance": r_ccy(settled_raw, decimals),
            "frozen_balance": r_ccy(frozen_bal, decimals),
            "debt_balance": debt_bal,
            "withdrawn_total": r_ccy(withdrawn_tot, decimals),
            "pending_withdrawal": r_ccy(pending_wd, decimals),
            "available_balance": avail_bal,
        }

    # ==================== Round 1 接口实现 (#01-#12) ====================
    def upsert_org(self, p: dict) -> tuple[int, dict]:
        change_id = str(p.get("change_id") or "").strip()
        node_id = str(p.get("node_id") or "").strip()
        node_type = str(p.get("node_type") or "").strip().upper()
        parent_id = p.get("parent_id")
        parent_id = str(parent_id).strip() if parent_id else None
        country = str(p.get("country") or "GLOBAL").strip().upper()
        eff_from = str(p.get("effective_from") or "2026-01-01T00:00:00Z").strip()
        rec_at = str(p.get("recorded_at") or eff_from).strip()
        meta = p.get("metadata") or {}

        expected_parent_type = {"HQ": None, "AGENT": "HQ", "MERCHANT": "AGENT", "STORE": "MERCHANT"}
        if not change_id or not node_id or node_type not in expected_parent_type:
            return 400, {"ok": False, "error": "INVALID_ORG_PAYLOAD"}
        if node_type == "HQ" and parent_id is not None:
            return 400, {"ok": False, "error": "HQ_CANNOT_HAVE_PARENT"}
        if node_type != "HQ" and not parent_id:
            return 400, {"ok": False, "error": "PARENT_REQUIRED"}

        with self.db.transaction(immediate=True) as conn:
            dup = conn.execute("SELECT * FROM org_changes WHERE change_id = ?", (change_id,)).fetchone()
            if dup:
                return 200, {
                    "ok": True,
                    "duplicate": True,
                    "node_id": dup["node_id"],
                    "node_type": dup["node_type"],
                    "parent_id": dup["parent_id"],
                    "effective_from": dup["effective_from"],
                }
            if parent_id:
                p_node = self._get_org_node(conn, parent_id, biz_at=None, as_of=None)
                if not p_node or p_node["node_type"] != expected_parent_type[node_type]:
                    return 400, {"ok": False, "error": "INVALID_PARENT_TYPE"}

            conn.execute(
                """
                INSERT INTO org_changes(change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (change_id, node_id, node_type, parent_id, country, eff_from, rec_at, json.dumps(meta, ensure_ascii=False)),
            )

        return 200, {
            "ok": True,
            "node_id": node_id,
            "node_type": node_type,
            "parent_id": parent_id,
            "effective_from": eff_from,
        }

    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of") or None
        actor = get_actor_id()
        conn = self.db.connect()
        try:
            nodes = self._all_active_org_nodes(conn, biz_at=as_of, as_of=as_of)
            if org_id not in nodes:
                return 404, {"ok": False, "error": "ORG_NOT_FOUND"}
            if not self._can_access(conn, actor, org_id, as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            children_map: dict[str, list[str]] = {}
            for nid, m in nodes.items():
                pid = m.get("parent_id")
                if pid:
                    children_map.setdefault(str(pid), []).append(nid)
            for pid in children_map:
                children_map[pid].sort()

            def _build_sub(nid: str) -> dict:
                m = nodes[nid]
                return {
                    "node_id": nid,
                    "node_type": m["node_type"],
                    "parent_id": m["parent_id"],
                    "country": m["country"],
                    "children": [_build_sub(cid) for cid in children_map.get(nid, [])],
                }

            root_tree = _build_sub(org_id)
            desc = self._descendants_of(nodes, org_id)
            return 200, {
                "ok": True,
                "org_id": org_id,
                "node_type": nodes[org_id]["node_type"],
                "descendant_ids": desc,
                "children": root_tree["children"],
            }
        finally:
            conn.close()

    def update_store_status(self, store_id: str, p: dict) -> tuple[int, dict]:
        event_id = str(p.get("event_id") or "").strip()
        status = str(p.get("status") or "").strip().upper()
        reason = str(p.get("reason") or "")
        eff_from = str(p.get("effective_from") or "2026-01-01T00:00:00Z").strip()
        rec_at = str(p.get("recorded_at") or eff_from).strip()
        if not event_id or status not in ("ACTIVE", "PAUSED", "CLOSED"):
            return 400, {"ok": False, "error": "INVALID_STORE_STATUS"}

        with self.db.transaction(immediate=True) as conn:
            dup = conn.execute("SELECT status FROM store_status_events WHERE event_id = ?", (event_id,)).fetchone()
            if dup:
                return 200, {"ok": True, "duplicate": True, "store_id": store_id, "status": dup["status"]}
            s_node = self._get_org_node(conn, store_id)
            if not s_node or s_node["node_type"] != "STORE":
                return 404, {"ok": False, "error": "STORE_NOT_FOUND"}
            conn.execute(
                """
                INSERT INTO store_status_events(event_id, store_id, status, reason, effective_from, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (event_id, store_id, status, reason, eff_from, rec_at),
            )
        return 200, {"ok": True, "store_id": store_id, "status": status}

    def upsert_rider(self, p: dict) -> tuple[int, dict]:
        rider_id = str(p.get("rider_id") or "").strip()
        agent_id = str(p.get("agent_id") or "").strip()
        country = str(p.get("country") or "").strip().upper()
        tier = str(p.get("tier") or "STANDARD").strip().upper()
        eff_from = str(p.get("effective_from") or "2026-01-01T00:00:00Z").strip()
        rec_at = str(p.get("recorded_at") or eff_from).strip()
        if not rider_id or not agent_id or not country or tier not in ("STANDARD", "GOLD", "NEWBIE"):
            return 400, {"ok": False, "error": "INVALID_RIDER_PAYLOAD"}

        with self.db.transaction(immediate=True) as conn:
            ag = self._get_org_node(conn, agent_id)
            if not ag or ag["node_type"] != "AGENT":
                return 400, {"ok": False, "error": "AGENT_NOT_FOUND"}
            conn.execute(
                """
                INSERT INTO riders(rider_id, agent_id, country, tier, effective_from, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (rider_id, agent_id, country, tier, eff_from, rec_at),
            )
        return 200, {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}

    def publish_rule(self, p: dict) -> tuple[int, dict]:
        rule_id = str(p.get("rule_id") or "").strip()
        country = str(p.get("country") or "").strip().upper()
        ccy = str(p.get("settlement_currency") or "").strip().upper()
        decimals = int(p.get("currency_decimals", 2))
        eff_from = str(p.get("effective_from") or "").strip()
        eff_to = p.get("effective_to")
        pub_at = str(p.get("published_at") or eff_from).strip()
        tax_mode = str(p.get("tax_mode") or "INCLUSIVE").strip().upper()
        def_tax_raw = p.get("default_tax_rate") if p.get("default_tax_rate") is not None else p.get("tax_rate", "0")
        delay_days = int(p.get("settlement_delay_days", 3))

        if not rule_id or not country or not ccy or not eff_from or tax_mode not in ("INCLUSIVE", "EXCLUSIVE") or decimals < 0:
            return 400, {"ok": False, "error": "INVALID_RULE_PAYLOAD"}
        try:
            def_tax = str(parse_dec(def_tax_raw, "default_tax_rate"))
            cat_rates = {str(k).upper(): str(parse_dec(v, f"cat_tax[{k}]")) for k, v in (p.get("category_tax_rates") or {}).items()}
        except CalcValidationError as e:
            return 400, {"ok": False, "error": "INVALID_TAX_RATE", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            if conn.execute("SELECT 1 FROM settlement_rules WHERE rule_id = ?", (rule_id,)).fetchone():
                return 200, {"ok": True, "rule_id": rule_id, "duplicate": True}
            conn.execute(
                """
                INSERT INTO settlement_rules(
                    rule_id, country, settlement_currency, currency_decimals,
                    effective_from, effective_to, published_at, tax_mode, default_tax_rate,
                    category_tax_rates_json, settlement_delay_days,
                    commission_tiers_json, annual_rebate_tiers_json, ext_config_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    def_tax,
                    json.dumps(cat_rates, ensure_ascii=False),
                    delay_days,
                    json.dumps(p.get("commission_tiers") or [], ensure_ascii=False),
                    json.dumps(p.get("annual_rebate_tiers") or [], ensure_ascii=False),
                    json.dumps(p.get("ext_config") or {}, ensure_ascii=False),
                ),
            )
        return 200, {"ok": True, "rule_id": rule_id}

    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict]:
        country = str(query.get("country") or "").strip().upper()
        at_iso = str(query.get("at") or "").strip()
        as_of = query.get("as_of") or None
        if not country or not at_iso:
            return 400, {"ok": False, "error": "MISSING_COUNTRY_OR_AT"}
        conn = self.db.connect()
        try:
            rule = self._find_active_rule(conn, country, at_iso, as_of=as_of)
            if not rule:
                return 404, {"ok": False, "error": "RULE_NOT_FOUND"}
            return 200, {
                "ok": True,
                "rule_id": rule["rule_id"],
                "country": rule["country"],
                "settlement_currency": rule["settlement_currency"],
                "currency_decimals": int(rule["currency_decimals"]),
                "tax_mode": rule["tax_mode"],
            }
        finally:
            conn.close()

    def _resolve_fx_mid_rate(
        self,
        conn: sqlite3.Connection,
        base_ccy: str,
        quote_ccy: str,
        date_ymd: str,
        explicit_fx: object = None,
        as_of: str | None = None,
    ) -> Decimal:
        if explicit_fx is not None:
            fx = parse_dec(explicit_fx, "fx_rate")
            if fx <= Decimal("0"):
                raise CalcValidationError("fx_rate 必须大于 0")
            return fx
        if base_ccy.upper() == quote_ccy.upper():
            return Decimal("1.0000")
        if not self._has_table(conn, "fx_rates"):
            raise CalcValidationError("缺少跨币种汇率表且未显式传入 fx_rate")
        sql = """
            SELECT rate FROM fx_rates
            WHERE base_currency = ? AND quote_currency = ? AND effective_date <= ?
        """
        params: list = [base_ccy.upper(), quote_ccy.upper(), date_ymd]
        if as_of:
            sql += " AND recorded_at <= ?"
            params.append(as_of)
        sql += " ORDER BY effective_date DESC, seq DESC LIMIT 1"
        row = conn.execute(sql, params).fetchone()
        if not row:
            raise CalcValidationError(f"未找到货币对 {base_ccy}->{quote_ccy} 在 {date_ymd} 及之前的有效牌价")
        return parse_dec(row["rate"], "rate")

    def create_order(self, p: dict) -> tuple[int, dict]:
        order_id = str(p.get("order_id") or "").strip()
        event_id = str(p.get("event_id") or f"EVT_{order_id}").strip()
        channel = str(p.get("channel") or "APP").strip()
        country = str(p.get("country") or "").strip().upper()
        store_id = str(p.get("store_id") or "").strip()
        rider_id = str(p.get("rider_id") or "RIDER_DEFAULT").strip()
        order_ccy = str(p.get("order_currency") or "").strip().upper()
        ordered_at = str(p.get("ordered_at") or "").strip()
        recorded_at = str(p.get("recorded_at") or ordered_at).strip()

        if not order_id or not country or not store_id or not order_ccy or not ordered_at:
            return 400, {"ok": False, "error": "MISSING_ORDER_FIELDS"}

        phash = _payload_hash(p, ignore_keys={"event_id", "channel", "recorded_at"})

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute("SELECT status, payload_hash FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if existing:
                if existing["payload_hash"] != phash:
                    return 409, {"ok": False, "error": "ORDER_IDEMPOTENCY_CONFLICT", "order_id": order_id}
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": existing["status"],
                }
            if conn.execute("SELECT 1 FROM orders WHERE create_event_id = ?", (event_id,)).fetchone():
                return 200, {"ok": True, "order_id": order_id, "duplicate": True, "status": "CREATED"}

            # 1) 门店存在性与营业状态检查（PAUSED/CLOSED 拒绝接新单）
            store_node = self._get_org_node(conn, store_id, biz_at=ordered_at, as_of=recorded_at)
            if not store_node or store_node["node_type"] != "STORE":
                return 400, {"ok": False, "error": "STORE_NOT_FOUND"}
            store_status = self._get_store_status_at(conn, store_id, ordered_at, as_of=recorded_at)
            if store_status != "ACTIVE":
                return 409, {"ok": False, "error": f"STORE_NOT_ACTIVE:{store_status}"}

            merch_id = str(store_node["parent_id"])
            merch_node = self._get_org_node(conn, merch_id, biz_at=ordered_at, as_of=recorded_at)
            if not merch_node:
                return 400, {"ok": False, "error": "MERCHANT_NOT_FOUND"}
            agent_id = str(merch_node["parent_id"])

            # 2) 命中有效结算规则与汇率
            rule = self._find_active_rule(conn, country, ordered_at, as_of=recorded_at)
            if not rule:
                return 400, {"ok": False, "error": "NO_ACTIVE_RULE"}
            settle_ccy = str(rule["settlement_currency"]).upper()
            decimals = int(rule["currency_decimals"])

            try:
                fx_rate = self._resolve_fx_mid_rate(
                    conn, order_ccy, settle_ccy, ordered_at[:10], explicit_fx=p.get("fx_rate"), as_of=recorded_at
                )
            except CalcValidationError as e:
                return 400, {"ok": False, "error": "FX_RATE_ERROR", "detail": str(e)}

            # 3) 解析优惠券与营销活动预算池（BEGIN IMMEDIATE 写锁内防并发超支）
            resolved_coupons: list[dict] = []
            bound_ids_to_consume: list[str] = []
            raw_coupons = p.get("coupons") or []
            has_camp_tbl = self._has_table(conn, "campaigns")
            has_bound_tbl = self._has_table(conn, "bound_coupons")

            for rc in raw_coupons:
                cid = str(rc.get("coupon_id") or "").strip() or None
                camp_id = str(rc.get("campaign_id") or "").strip() or None
                if cid and has_bound_tbl:
                    brow = conn.execute("SELECT * FROM bound_coupons WHERE coupon_id = ?", (cid,)).fetchone()
                    if brow:
                        if str(brow["status"]) != "ISSUED":
                            return 409, {"ok": False, "error": "COUPON_ALREADY_USED", "coupon_id": cid}
                        if brow["expires_at"] and str(ordered_at) > str(brow["expires_at"]):
                            return 409, {"ok": False, "error": "COUPON_EXPIRED", "coupon_id": cid}
                        camp_id = str(brow["campaign_id"])
                        crow = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (camp_id,)).fetchone()
                        if not crow:
                            return 400, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
                        if str(ordered_at) < str(crow["effective_from"]) or (
                            crow["effective_to"] and str(ordered_at) > str(crow["effective_to"])
                        ):
                            return 409, {"ok": False, "error": "CAMPAIGN_INACTIVE"}
                        resolved_coupons.append({
                            "coupon_id": cid,
                            "campaign_id": camp_id,
                            "discount_amount": brow["discount_amount"],
                            "platform_ratio": crow["platform_ratio"],
                            "agent_ratio": crow["agent_ratio"],
                            "merchant_ratio": crow["merchant_ratio"],
                            "min_order_amount": crow["min_order_amount"],
                            "allowed_categories": json.loads(crow["allowed_categories_json"] or "[]"),
                        })
                        bound_ids_to_consume.append(cid)
                        continue

                # 非预绑券或显式传入参数券
                if camp_id and has_camp_tbl:
                    crow = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (camp_id,)).fetchone()
                    if not crow:
                        return 400, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
                    if str(ordered_at) < str(crow["effective_from"]) or (
                        crow["effective_to"] and str(ordered_at) > str(crow["effective_to"])
                    ):
                        return 409, {"ok": False, "error": "CAMPAIGN_INACTIVE"}
                    resolved_coupons.append({
                        "coupon_id": cid,
                        "campaign_id": camp_id,
                        "discount_amount": rc.get("discount_amount", "0"),
                        "platform_ratio": rc.get("platform_ratio", crow["platform_ratio"]),
                        "agent_ratio": rc.get("agent_ratio", crow["agent_ratio"]),
                        "merchant_ratio": rc.get("merchant_ratio", crow["merchant_ratio"]),
                        "min_order_amount": crow["min_order_amount"],
                        "allowed_categories": rc.get("allowed_categories") or json.loads(crow["allowed_categories_json"] or "[]"),
                    })
                else:
                    resolved_coupons.append({
                        "coupon_id": cid,
                        "campaign_id": None,
                        "discount_amount": rc.get("discount_amount", "0"),
                        "platform_ratio": rc.get("platform_ratio", "0"),
                        "agent_ratio": rc.get("agent_ratio", "0"),
                        "merchant_ratio": rc.get("merchant_ratio", "1"),
                        "min_order_amount": "0",
                        "allowed_categories": rc.get("allowed_categories") or [],
                    })

            try:
                pricing_detail = prepare_order_pricing(
                    lines=p.get("lines") or [],
                    resolved_coupons=resolved_coupons,
                    delivery_pricing=p.get("delivery_pricing") or {},
                    tax_charged_raw=p.get("tax_charged"),
                    customer_paid_raw=p.get("customer_paid"),
                    fx_rate=fx_rate,
                    rule=rule,
                )
            except CalcValidationError as e:
                return 400, {"ok": False, "error": "ORDER_VALIDATION_FAILED", "detail": str(e)}

            # 4) 扣减活动预算池并核销单次券（超预算立即 409 拒绝）
            if has_camp_tbl and pricing_detail["campaign_subsidies"]:
                by_camp: dict[str, Decimal] = {}
                for sub in pricing_detail["campaign_subsidies"]:
                    by_camp[sub["campaign_id"]] = by_camp.get(sub["campaign_id"], Decimal("0")) + Decimal(sub["subsidy_amount"])
                for camp_id, need_amt in by_camp.items():
                    crow = conn.execute("SELECT budget_cap, budget_used, currency_decimals FROM campaigns WHERE campaign_id = ?", (camp_id,)).fetchone()
                    cap = Decimal(str(crow["budget_cap"]))
                    used = Decimal(str(crow["budget_used"]))
                    cdec = int(crow["currency_decimals"])
                    if used + need_amt > cap:
                        return 409, {"ok": False, "error": "CAMPAIGN_BUDGET_EXHAUSTED", "campaign_id": camp_id}
                    conn.execute(
                        "UPDATE campaigns SET budget_used = ? WHERE campaign_id = ?",
                        (fmt_ccy(used + need_amt, cdec), camp_id),
                    )
                for idx_s, sub in enumerate(pricing_detail["campaign_subsidies"]):
                    conn.execute(
                        """
                        INSERT INTO campaign_usages(usage_id, campaign_id, order_id, coupon_id, subsidy_amount, status, occurred_at, recorded_at)
                        VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?)
                        """,
                        (
                            f"CU_{order_id}_{idx_s}",
                            sub["campaign_id"],
                            order_id,
                            sub.get("coupon_id"),
                            sub["subsidy_amount"],
                            ordered_at,
                            recorded_at,
                        ),
                    )

            check_stage_fault("FAIL_MID_ORDER_CREATE")

            if has_bound_tbl:
                for cid in bound_ids_to_consume:
                    conn.execute(
                        "UPDATE bound_coupons SET status = 'USED', used_order_id = ?, used_recorded_at = ? WHERE coupon_id = ?",
                        (order_id, recorded_at, cid),
                    )

            ctr = self._resolve_contract_override(conn, store_id, merch_id, ordered_at, as_of=recorded_at)
            delay_days = int(ctr["settlement_delay_days"]) if (ctr and ctr.get("settlement_delay_days") is not None) else int(rule["settlement_delay_days"])

            # 兼容 Stage 1 最小列集合与 Stage 2/3 扩展列
            ord_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
            insert_data = {
                "order_id": order_id,
                "create_event_id": event_id,
                "channel": channel,
                "country": country,
                "store_id": store_id,
                "merchant_id_occ": merch_id,
                "agent_id_occ": agent_id,
                "rider_id": rider_id,
                "order_currency": order_ccy,
                "settlement_currency": settle_ccy,
                "currency_decimals": decimals,
                "fx_rate_used": f"{fx_rate:.4f}",
                "rule_id_used": rule["rule_id"],
                "lines_json": json.dumps(p.get("lines") or [], ensure_ascii=False),
                "coupons_json": json.dumps(resolved_coupons, ensure_ascii=False),
                "delivery_json": json.dumps(p.get("delivery_pricing") or {}, ensure_ascii=False),
                "tax_charged_ext": str(p["tax_charged"]) if p.get("tax_charged") is not None else None,
                "customer_paid_order_ccy": str(p.get("customer_paid")),
                "customer_paid_settle_ccy": pricing_detail["customer_paid_settle"],
                "status": "CREATED",
                "funds_stage": "UNSETTLED",
                "settlement_delay_days": delay_days,
                "ordered_at": ordered_at,
                "create_recorded_at": recorded_at,
                "tax_breakdown_json": json.dumps(pricing_detail["tax_breakdown"], ensure_ascii=False),
                "calc_detail_json": json.dumps(pricing_detail, ensure_ascii=False),
                "payload_hash": phash,
            }
            if "contract_id_used" in ord_cols:
                insert_data["contract_id_used"] = ctr["contract_id"] if ctr else None
            if "campaign_consumptions_json" in ord_cols:
                insert_data["campaign_consumptions_json"] = json.dumps(pricing_detail["campaign_subsidies"], ensure_ascii=False)
            if "beneficiary_merchant_id" in ord_cols:
                insert_data["beneficiary_merchant_id"] = merch_id
            if "beneficiary_agent_id" in ord_cols:
                insert_data["beneficiary_agent_id"] = agent_id

            col_names = list(insert_data.keys())
            placeholders = ", ".join("?" for _ in col_names)
            conn.execute(
                f"INSERT INTO orders ({', '.join(col_names)}) VALUES ({placeholders})",
                [insert_data[k] for k in col_names],
            )

            # 5) 自动汇合早于 create 乱序到达的 complete 或 cancel 事件！
            staged_evts = conn.execute(
                "SELECT * FROM order_lifecycle_events WHERE order_id = ? AND status = 'PENDING_CREATE' ORDER BY seq ASC",
                (order_id,),
            ).fetchall()
            final_status = "CREATED"
            for se in staged_evts:
                ep = json.loads(se["payload_json"])
                eff_rec = max(str(ep.get("recorded_at") or recorded_at), recorded_at)
                ep["recorded_at"] = eff_rec
                if str(se["action"]) == "COMPLETE":
                    self._apply_complete_in_tx(conn, order_id, ep)
                    final_status = "COMPLETED"
                elif str(se["action"]) == "CANCEL":
                    self._apply_cancel_in_tx(conn, order_id, ep)
                    final_status = "CANCELLED"
                conn.execute(
                    "UPDATE order_lifecycle_events SET status = 'APPLIED', applied_recorded_at = ? WHERE event_id = ?",
                    (eff_rec, se["event_id"]),
                )
                break

        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": final_status,
        }

    def _apply_complete_in_tx(self, conn: sqlite3.Connection, order_id: str, p: dict) -> dict:
        ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        rider_id = str(p.get("rider_id") or ord_row["rider_id"]).strip()
        completed_at = str(p.get("completed_at") or ord_row["ordered_at"]).strip()
        recorded_at = str(p.get("recorded_at") or completed_at).strip()

        rule_row = conn.execute("SELECT * FROM settlement_rules WHERE rule_id = ?", (ord_row["rule_id_used"],)).fetchone()
        rule = self._hydrate_rule(rule_row)
        ctr = self._resolve_contract_override(
            conn, ord_row["store_id"], ord_row["merchant_id_occ"], ord_row["ordered_at"], as_of=recorded_at
        )
        tiers = ctr["commission_tiers"] if ctr else rule["commission_tiers"]

        rider_info = self._get_rider_at(conn, rider_id, biz_at=ord_row["ordered_at"], as_of=recorded_at)
        rider_tier = rider_info["tier"] if rider_info else "STANDARD"

        prior_gmv = self._merchant_prior_monthly_gmv(
            conn,
            ord_row["merchant_id_occ"],
            ord_row["country"],
            str(ord_row["ordered_at"])[:7],
            exclude_order_id=order_id,
        )
        pricing_detail = json.loads(ord_row["calc_detail_json"])
        comp_res = compute_completion_splits(
            pricing_detail=pricing_detail,
            rider_tier=rider_tier,
            prior_monthly_gmv=prior_gmv,
            commission_tiers=tiers,
            ext_config=rule.get("ext_config") or {},
            progressive=(self.stage >= 2),
        )
        splits = comp_res["splits"]
        new_detail = comp_res["detail"]

        conn.execute(
            """
            UPDATE orders
            SET status = 'COMPLETED',
                funds_stage = 'PENDING',
                rider_id = ?,
                settled_at = ?,
                settled_recorded_at = ?,
                calc_detail_json = ?
            WHERE order_id = ?
            """,
            (rider_id, completed_at, recorded_at, json.dumps(new_detail, ensure_ascii=False), order_id),
        )

        check_stage_fault("FAIL_MID_SETTLEMENT")

        self._insert_ledger_entry(
            conn,
            ref_key=f"ORD_SETTLE:{order_id}",
            order_id=order_id,
            entry_type="SETTLEMENT",
            country=ord_row["country"],
            natural_period=completed_at[:7],
            currency=ord_row["settlement_currency"],
            decimals=int(ord_row["currency_decimals"]),
            store_id=ord_row["store_id"],
            merchant_id=ord_row["merchant_id_occ"],
            agent_id=ord_row["agent_id_occ"],
            rider_id=rider_id,
            merchant_delta=splits["merchant_net"],
            platform_delta=splits["platform_net"],
            agent_delta=splits["agent_net"],
            rider_delta=splits["rider_net"],
            tax_delta=splits["tax_amount"],
            customer_cash_delta=splits["customer_paid"],
            occurred_at=completed_at,
            recorded_at=recorded_at,
            explanation=f"Order completion settlement ({ord_row['rule_id_used']})",
            category_tax=new_detail.get("tax_breakdown"),
            rule_id=ord_row["rule_id_used"],
        )

        # 若有乱序提前到达的售后退款单，立即按发生时序自动补偿回冲！
        if self._has_table(conn, "refunds"):
            staged_refs = conn.execute(
                "SELECT * FROM refunds WHERE order_id = ? AND status = 'PENDING_ORDER' ORDER BY refunded_at ASC, seq ASC",
                (order_id,),
            ).fetchall()
            for sr in staged_refs:
                rp = json.loads(sr["payload_json"])
                eff_r_rec = max(str(rp.get("recorded_at") or recorded_at), recorded_at)
                rp["recorded_at"] = eff_r_rec
                self._apply_refund_in_tx(conn, order_id, rp, existing_refund_id=sr["refund_id"])

        return self._order_net_splits(conn, order_id, int(ord_row["currency_decimals"]))

    def complete_order(self, order_id: str, p: dict) -> tuple[int, dict]:
        event_id = str(p.get("event_id") or f"CMP_{order_id}").strip()
        completed_at = str(p.get("completed_at") or "").strip()
        recorded_at = str(p.get("recorded_at") or completed_at).strip()
        if not completed_at:
            return 400, {"ok": False, "error": "MISSING_COMPLETED_AT"}
        phash = _payload_hash(p, ignore_keys={"event_id", "recorded_at"})

        with self.db.transaction(immediate=True) as conn:
            ev_exist = conn.execute("SELECT status, payload_hash FROM order_lifecycle_events WHERE event_id = ?", (event_id,)).fetchone()
            ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if ev_exist:
                if ord_row and ord_row["status"] == "COMPLETED":
                    sp = self._order_net_splits(conn, order_id, int(ord_row["currency_decimals"]))
                    return 200, {
                        "ok": True,
                        "order_id": order_id,
                        "duplicate": True,
                        "status": "COMPLETED",
                        "settlement_currency": ord_row["settlement_currency"],
                        "splits": sp,
                    }
                return 202, {"ok": True, "order_id": order_id, "duplicate": True, "status": "PENDING_CREATE"}

            if not ord_row:
                conn.execute(
                    """
                    INSERT INTO order_lifecycle_events(event_id, order_id, action, payload_json, payload_hash, status, occurred_at, recorded_at)
                    VALUES (?, ?, 'COMPLETE', ?, ?, 'PENDING_CREATE', ?, ?)
                    """,
                    (event_id, order_id, json.dumps(p, ensure_ascii=False), phash, completed_at, recorded_at),
                )
                return 202, {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}

            if ord_row["status"] == "COMPLETED":
                sp = self._order_net_splits(conn, order_id, int(ord_row["currency_decimals"]))
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": "COMPLETED",
                    "settlement_currency": ord_row["settlement_currency"],
                    "splits": sp,
                }
            if ord_row["status"] == "CANCELLED":
                return 409, {"ok": False, "error": "ORDER_ALREADY_CANCELLED"}

            conn.execute(
                """
                INSERT INTO order_lifecycle_events(event_id, order_id, action, payload_json, payload_hash, status, occurred_at, recorded_at, applied_recorded_at)
                VALUES (?, ?, 'COMPLETE', ?, ?, 'APPLIED', ?, ?, ?)
                """,
                (event_id, order_id, json.dumps(p, ensure_ascii=False), phash, completed_at, recorded_at, recorded_at),
            )
            splits = self._apply_complete_in_tx(conn, order_id, p)
            settle_ccy = ord_row["settlement_currency"]

        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": "COMPLETED",
            "settlement_currency": settle_ccy,
            "splits": splits,
        }

    def _apply_cancel_in_tx(self, conn: sqlite3.Connection, order_id: str, p: dict) -> dict:
        ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        cancelled_at = str(p.get("cancelled_at") or ord_row["ordered_at"]).strip()
        recorded_at = str(p.get("recorded_at") or cancelled_at).strip()
        stage = str(p.get("stage") or "BEFORE_ACCEPT").strip().upper()
        fault_party = str(p.get("fault_party") or "CUSTOMER").strip().upper()

        rule_row = conn.execute("SELECT * FROM settlement_rules WHERE rule_id = ?", (ord_row["rule_id_used"],)).fetchone()
        rule = self._hydrate_rule(rule_row)
        ctr = self._resolve_contract_override(
            conn, ord_row["store_id"], ord_row["merchant_id_occ"], ord_row["ordered_at"], as_of=recorded_at
        )
        tiers = ctr["commission_tiers"] if ctr else rule["commission_tiers"]
        rider_info = self._get_rider_at(conn, ord_row["rider_id"], biz_at=ord_row["ordered_at"], as_of=recorded_at)
        rider_tier = rider_info["tier"] if rider_info else "STANDARD"
        prior_gmv = self._merchant_prior_monthly_gmv(
            conn,
            ord_row["merchant_id_occ"],
            ord_row["country"],
            str(ord_row["ordered_at"])[:7],
            exclude_order_id=order_id,
        )
        pricing_detail = json.loads(ord_row["calc_detail_json"])
        can_res = compute_cancellation_splits(
            pricing_detail=pricing_detail,
            stage=stage,
            fault_party=fault_party,
            rider_tier=rider_tier,
            prior_monthly_gmv=prior_gmv,
            commission_tiers=tiers,
            ext_config=rule.get("ext_config") or {},
            progressive=(self.stage >= 2),
        )
        splits = can_res["splits"]

        # 处理无责取消时的优惠券退回与活动预算回滚
        if can_res["release_coupons"]:
            if self._has_table(conn, "bound_coupons"):
                conn.execute(
                    "UPDATE bound_coupons SET status = 'ISSUED', used_order_id = NULL, used_recorded_at = NULL WHERE used_order_id = ?",
                    (order_id,),
                )
            if self._has_table(conn, "campaign_usages") and self._has_table(conn, "campaigns"):
                usages = conn.execute(
                    "SELECT usage_id, campaign_id, subsidy_amount FROM campaign_usages WHERE order_id = ? AND status = 'ACTIVE'",
                    (order_id,),
                ).fetchall()
                for u in usages:
                    crow = conn.execute(
                        "SELECT budget_used, currency_decimals FROM campaigns WHERE campaign_id = ?",
                        (u["campaign_id"],),
                    ).fetchone()
                    if crow:
                        new_used = max(Decimal("0"), Decimal(str(crow["budget_used"])) - Decimal(str(u["subsidy_amount"])))
                        conn.execute(
                            "UPDATE campaigns SET budget_used = ? WHERE campaign_id = ?",
                            (fmt_ccy(new_used, int(crow["currency_decimals"])), u["campaign_id"]),
                        )
                    conn.execute(
                        "UPDATE campaign_usages SET status = 'RELEASED', released_recorded_at = ? WHERE usage_id = ?",
                        (recorded_at, u["usage_id"]),
                    )
        elif can_res["retained_subsidy_ratio"] < Decimal("1") and self._has_table(conn, "campaign_usages"):
            # 顾客部分违约留存（30%/50%）：未消耗部分的活动补贴归还预算池
            usages = conn.execute(
                "SELECT usage_id, campaign_id, subsidy_amount FROM campaign_usages WHERE order_id = ? AND status = 'ACTIVE'",
                (order_id,),
            ).fetchall()
            for u in usages:
                crow = conn.execute(
                    "SELECT budget_used, currency_decimals FROM campaigns WHERE campaign_id = ?",
                    (u["campaign_id"],),
                ).fetchone()
                if crow:
                    cdec = int(crow["currency_decimals"])
                    orig_sub = Decimal(str(u["subsidy_amount"]))
                    keep_sub = r_ccy(orig_sub * can_res["retained_subsidy_ratio"], cdec)
                    ret_sub = max(Decimal("0"), orig_sub - keep_sub)
                    new_used = max(Decimal("0"), Decimal(str(crow["budget_used"])) - ret_sub)
                    conn.execute(
                        "UPDATE campaigns SET budget_used = ? WHERE campaign_id = ?",
                        (fmt_ccy(new_used, cdec), u["campaign_id"]),
                    )
                    conn.execute(
                        "UPDATE campaign_usages SET subsidy_amount = ? WHERE usage_id = ?",
                        (fmt_ccy(keep_sub, cdec), u["usage_id"]),
                    )

        pricing_detail["cancelled_effective_gmv"] = str(can_res["effective_gmv"])
        pricing_detail["cancelled_plat_comm"] = str(can_res["plat_comm"])
        pricing_detail["cancelled_agent_comm"] = str(can_res["agent_comm"])

        has_nonzero_leg = any(Decimal(v) != Decimal("0") for v in splits.values())
        funds_stage = "PENDING" if has_nonzero_leg else "VOID"

        conn.execute(
            """
            UPDATE orders
            SET status = 'CANCELLED',
                funds_stage = ?,
                settled_at = ?,
                settled_recorded_at = ?,
                tax_breakdown_json = ?,
                calc_detail_json = ?
            WHERE order_id = ?
            """,
            (
                funds_stage,
                cancelled_at,
                recorded_at,
                json.dumps(can_res["tax_breakdown"], ensure_ascii=False),
                json.dumps(pricing_detail, ensure_ascii=False),
                order_id,
            ),
        )

        self._insert_ledger_entry(
            conn,
            ref_key=f"ORD_CANCEL:{order_id}",
            order_id=order_id,
            entry_type="CANCELLATION",
            country=ord_row["country"],
            natural_period=cancelled_at[:7],
            currency=ord_row["settlement_currency"],
            decimals=int(ord_row["currency_decimals"]),
            store_id=ord_row["store_id"],
            merchant_id=ord_row["merchant_id_occ"],
            agent_id=ord_row["agent_id_occ"],
            rider_id=ord_row["rider_id"],
            merchant_delta=splits["merchant_net"],
            platform_delta=splits["platform_net"],
            agent_delta=splits["agent_net"],
            rider_delta=splits["rider_net"],
            tax_delta=splits["tax_amount"],
            customer_cash_delta=splits["customer_paid"],
            occurred_at=cancelled_at,
            recorded_at=recorded_at,
            explanation=f"Order cancelled ({stage}/{fault_party})",
            category_tax=can_res["tax_breakdown"],
            rule_id=ord_row["rule_id_used"],
        )
        return splits

    def cancel_order(self, order_id: str, p: dict) -> tuple[int, dict]:
        event_id = str(p.get("event_id") or f"CAN_{order_id}").strip()
        cancelled_at = str(p.get("cancelled_at") or "").strip()
        recorded_at = str(p.get("recorded_at") or cancelled_at).strip()
        stage = str(p.get("stage") or "").strip().upper()
        fault_party = str(p.get("fault_party") or "").strip().upper()
        if not cancelled_at or stage not in ("BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP") or fault_party not in ("CUSTOMER", "MERCHANT", "PLATFORM"):
            return 400, {"ok": False, "error": "INVALID_CANCEL_PAYLOAD"}
        phash = _payload_hash(p, ignore_keys={"event_id", "recorded_at"})

        with self.db.transaction(immediate=True) as conn:
            ev_exist = conn.execute("SELECT status FROM order_lifecycle_events WHERE event_id = ?", (event_id,)).fetchone()
            ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if ev_exist:
                if ord_row and ord_row["status"] == "CANCELLED":
                    sp = self._order_net_splits(conn, order_id, int(ord_row["currency_decimals"]))
                    return 200, {"ok": True, "order_id": order_id, "duplicate": True, "status": "CANCELLED", "splits": sp}
                return 202, {"ok": True, "order_id": order_id, "duplicate": True, "status": "PENDING_CREATE"}

            if not ord_row:
                conn.execute(
                    """
                    INSERT INTO order_lifecycle_events(event_id, order_id, action, payload_json, payload_hash, status, occurred_at, recorded_at)
                    VALUES (?, ?, 'CANCEL', ?, ?, 'PENDING_CREATE', ?, ?)
                    """,
                    (event_id, order_id, json.dumps(p, ensure_ascii=False), phash, cancelled_at, recorded_at),
                )
                return 202, {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}

            if ord_row["status"] == "COMPLETED":
                return 409, {"ok": False, "error": "CANNOT_CANCEL_COMPLETED_ORDER"}
            if ord_row["status"] == "CANCELLED":
                sp = self._order_net_splits(conn, order_id, int(ord_row["currency_decimals"]))
                return 200, {"ok": True, "order_id": order_id, "duplicate": True, "status": "CANCELLED", "splits": sp}

            conn.execute(
                """
                INSERT INTO order_lifecycle_events(event_id, order_id, action, payload_json, payload_hash, status, occurred_at, recorded_at, applied_recorded_at)
                VALUES (?, ?, 'CANCEL', ?, ?, 'APPLIED', ?, ?, ?)
                """,
                (event_id, order_id, json.dumps(p, ensure_ascii=False), phash, cancelled_at, recorded_at, recorded_at),
            )
            splits = self._apply_cancel_in_tx(conn, order_id, p)

        return 200, {"ok": True, "order_id": order_id, "duplicate": False, "status": "CANCELLED", "splits": splits}

    def release_settlements(self, p: dict) -> tuple[int, dict]:
        release_id = str(p.get("release_id") or "").strip()
        country = str(p.get("country") or "").strip().upper()
        release_until = str(p.get("release_until") or "").strip()
        recorded_at = str(p.get("recorded_at") or release_until).strip()
        if not release_id or not country or not release_until:
            return 400, {"ok": False, "error": "INVALID_RELEASE_PAYLOAD"}

        until_dt = _parse_iso_dt(release_until)
        with self.db.transaction(immediate=True) as conn:
            dup = conn.execute("SELECT released_count FROM release_batches WHERE release_id = ?", (release_id,)).fetchone()
            if dup:
                return 200, {
                    "ok": True,
                    "release_id": release_id,
                    "duplicate": True,
                    "released_orders_count": int(dup["released_count"]),
                }

            cand_rows = conn.execute(
                "SELECT order_id, settled_at, settlement_delay_days FROM orders WHERE country = ? AND funds_stage = 'PENDING'",
                (country,),
            ).fetchall()
            to_release: list[str] = []
            for r in cand_rows:
                sat = r["settled_at"]
                if not sat:
                    continue
                mature_dt = _parse_iso_dt(str(sat)) + datetime.timedelta(days=int(r["settlement_delay_days"] or 0))
                if mature_dt <= until_dt:
                    to_release.append(str(r["order_id"]))

            for oid in to_release:
                conn.execute(
                    "UPDATE orders SET funds_stage = 'RELEASED', released_at = ?, released_recorded_at = ? WHERE order_id = ?",
                    (release_until, recorded_at, oid),
                )

            conn.execute(
                "INSERT INTO release_batches(release_id, country, release_until, released_count, recorded_at) VALUES (?, ?, ?, ?, ?)",
                (release_id, country, release_until, len(to_release), recorded_at),
            )

        return 200, {"ok": True, "release_id": release_id, "released_orders_count": len(to_release)}

    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        ccy = str(query.get("currency") or "EUR").strip().upper()
        as_of = query.get("as_of") or None
        actor = get_actor_id()

        conn = self.db.connect()
        try:
            if not self._can_access(conn, actor, entity_id, as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}
            decimals, nums = self._compute_account_state(conn, entity_id, ccy, as_of=as_of)
            return 200, {
                "ok": True,
                "entity_id": entity_id,
                "currency": ccy,
                "as_of": as_of,
                **{k: fmt_ccy(v, decimals) for k, v in nums.items()},
            }
        finally:
            conn.close()

    def _order_net_splits(self, conn: sqlite3.Connection, order_id: str, decimals: int, as_of: str | None = None) -> dict[str, str]:
        sql = """
            SELECT merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta
            FROM ledger_entries WHERE order_id = ?
        """
        params: list = [order_id]
        if as_of:
            sql += " AND recorded_at <= ?"
            params.append(as_of)
        m = p = a = r = t = c = Decimal("0")
        for row in conn.execute(sql, params).fetchall():
            m += Decimal(str(row["merchant_delta"]))
            p += Decimal(str(row["platform_delta"]))
            a += Decimal(str(row["agent_delta"]))
            r += Decimal(str(row["rider_delta"]))
            t += Decimal(str(row["tax_delta"]))
            c += Decimal(str(row["customer_cash_delta"]))
        return {
            "customer_paid": fmt_ccy(c, decimals),
            "merchant_net": fmt_ccy(m, decimals),
            "platform_net": fmt_ccy(p, decimals),
            "agent_net": fmt_ccy(a, decimals),
            "rider_net": fmt_ccy(r, decimals),
            "tax_amount": fmt_ccy(t, decimals),
        }

    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of") or None
        actor = get_actor_id()
        conn = self.db.connect()
        try:
            ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not ord_row or (as_of and str(ord_row["create_recorded_at"]) > as_of):
                return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}

            store_id = str(ord_row["store_id"])
            if actor != str(ord_row["rider_id"]) and not self._can_access(conn, actor, store_id, as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            decimals = int(ord_row["currency_decimals"])
            # 按 as_of 还原订单状态与资金池阶段
            if as_of and (not ord_row["settled_recorded_at"] or str(ord_row["settled_recorded_at"]) > as_of):
                status_view = "CREATED"
                funds_view = "UNSETTLED"
            else:
                status_view = str(ord_row["status"])
                if status_view == "CANCELLED" and str(ord_row["funds_stage"]) == "VOID":
                    funds_view = "VOID"
                elif ord_row["released_recorded_at"] and (not as_of or str(ord_row["released_recorded_at"]) <= as_of):
                    funds_view = "RELEASED"
                else:
                    funds_view = "PENDING"

            store_cur = self._get_org_node(conn, store_id, biz_at=as_of, as_of=as_of)
            cur_merch = str(store_cur["parent_id"]) if store_cur else str(ord_row["merchant_id_occ"])
            merch_cur = self._get_org_node(conn, cur_merch, biz_at=as_of, as_of=as_of)
            cur_agent = str(merch_cur["parent_id"]) if merch_cur else str(ord_row["agent_id_occ"])

            le_sql = "SELECT * FROM ledger_entries WHERE order_id = ?"
            le_params: list = [order_id]
            if as_of:
                le_sql += " AND recorded_at <= ?"
                le_params.append(as_of)
            le_sql += " ORDER BY seq ASC"
            le_rows = conn.execute(le_sql, le_params).fetchall()

            tax_bd: dict[str, Decimal] = {}
            entries_out = []
            for lr in le_rows:
                ct = json.loads(lr["category_tax_json"] or "{}")
                for k, v in ct.items():
                    tax_bd[k] = r_ccy(tax_bd.get(k, Decimal("0")) + Decimal(str(v)), decimals)
                entries_out.append({
                    "entry_id": lr["entry_id"],
                    "order_id": lr["order_id"],
                    "entry_type": lr["entry_type"],
                    "period": lr["period"],
                    "currency": lr["currency"],
                    "merchant_id": lr["merchant_id"],
                    "agent_id": lr["agent_id"],
                    "rider_id": lr["rider_id"],
                    "merchant_delta": lr["merchant_delta"],
                    "platform_delta": lr["platform_delta"],
                    "agent_delta": lr["agent_delta"],
                    "rider_delta": lr["rider_delta"],
                    "tax_delta": lr["tax_delta"],
                    "customer_cash_delta": lr["customer_cash_delta"],
                    "occurred_at": lr["occurred_at"],
                    "recorded_at": lr["recorded_at"],
                    "explanation": lr["explanation"],
                })

            return 200, {
                "ok": True,
                "order_id": order_id,
                "status": status_view,
                "funds_stage": funds_view,
                "as_of": as_of,
                "settlement_currency": ord_row["settlement_currency"],
                "fx_rate_used": ord_row["fx_rate_used"],
                "rule_id_used": ord_row["rule_id_used"],
                "attribution": {
                    "store_id": store_id,
                    "merchant_id_at_occurrence": ord_row["merchant_id_occ"],
                    "agent_id_at_occurrence": ord_row["agent_id_occ"],
                    "current_merchant_id": cur_merch,
                    "current_agent_id": cur_agent,
                },
                "tax_breakdown": {k: fmt_ccy(v, decimals) for k, v in tax_bd.items()},
                "net_splits": self._order_net_splits(conn, order_id, decimals, as_of=as_of),
                "ledger_entries": entries_out,
            }
        finally:
            conn.close()

    # ==================== Round 2 接口实现 (#13-#28) ====================
    def upsert_campaign(self, p: dict) -> tuple[int, dict]:
        cid = str(p.get("campaign_id") or "").strip()
        country = str(p.get("country") or "").strip().upper()
        ccy = str(p.get("currency") or "EUR").strip().upper()
        eff_from = str(p.get("effective_from") or "2026-01-01T00:00:00Z").strip()
        eff_to = p.get("effective_to")
        rec_at = str(p.get("recorded_at") or eff_from).strip()
        if not cid or not country:
            return 400, {"ok": False, "error": "INVALID_CAMPAIGN"}
        try:
            cap = parse_dec(p.get("budget_cap"), "budget_cap")
            pr = parse_dec(p.get("platform_ratio", "0"), "platform_ratio")
            ar = parse_dec(p.get("agent_ratio", "0"), "agent_ratio")
            mr = parse_dec(p.get("merchant_ratio", "0"), "merchant_ratio")
            min_amt = parse_dec(p.get("min_order_amount", "0"), "min_order_amount")
        except CalcValidationError as e:
            return 400, {"ok": False, "error": "INVALID_DEC", "detail": str(e)}
        if cap < 0 or pr < 0 or ar < 0 or mr < 0 or abs((pr + ar + mr) - Decimal("1")) > Decimal("0.0001"):
            return 400, {"ok": False, "error": "INVALID_CAMPAIGN_RATIOS_OR_CAP"}

        with self.db.transaction(immediate=True) as conn:
            dec = self._currency_decimals(conn, ccy)
            cap_fmt = fmt_ccy(cap, dec)
            exist = conn.execute("SELECT budget_used FROM campaigns WHERE campaign_id = ?", (cid,)).fetchone()
            if exist:
                if cap < Decimal(str(exist["budget_used"])):
                    return 409, {"ok": False, "error": "CAP_BELOW_ALREADY_USED"}
                conn.execute(
                    """
                    UPDATE campaigns
                    SET budget_cap = ?, platform_ratio = ?, agent_ratio = ?, merchant_ratio = ?,
                        min_order_amount = ?, allowed_categories_json = ?, effective_from = ?, effective_to = ?, recorded_at = ?
                    WHERE campaign_id = ?
                    """,
                    (
                        cap_fmt,
                        str(pr),
                        str(ar),
                        str(mr),
                        fmt_ccy(min_amt, dec),
                        json.dumps(p.get("allowed_categories") or [], ensure_ascii=False),
                        eff_from,
                        eff_to,
                        rec_at,
                        cid,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO campaigns(
                        campaign_id, country, currency, currency_decimals, budget_cap, budget_used,
                        platform_ratio, agent_ratio, merchant_ratio, min_order_amount,
                        allowed_categories_json, effective_from, effective_to, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cid,
                        country,
                        ccy,
                        dec,
                        cap_fmt,
                        fmt_ccy(Decimal("0"), dec),
                        str(pr),
                        str(ar),
                        str(mr),
                        fmt_ccy(min_amt, dec),
                        json.dumps(p.get("allowed_categories") or [], ensure_ascii=False),
                        eff_from,
                        eff_to,
                        rec_at,
                    ),
                )
        return 200, {"ok": True, "campaign_id": cid, "budget_cap": cap_fmt}

    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of") or None
        conn = self.db.connect()
        try:
            crow = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
            if not crow or (as_of and str(crow["recorded_at"]) > as_of):
                return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
            dec = int(crow["currency_decimals"])
            cap = Decimal(str(crow["budget_cap"]))
            if not as_of:
                used = Decimal(str(crow["budget_used"]))
                cnt_row = conn.execute(
                    "SELECT COUNT(DISTINCT order_id) AS c FROM campaign_usages WHERE campaign_id = ? AND status = 'ACTIVE'",
                    (campaign_id,),
                ).fetchone()
                orders_cnt = int(cnt_row["c"]) if cnt_row else 0
            else:
                u_rows = conn.execute(
                    """
                    SELECT order_id, subsidy_amount, status, released_recorded_at
                    FROM campaign_usages WHERE campaign_id = ? AND recorded_at <= ?
                    """,
                    (campaign_id, as_of),
                ).fetchall()
                used = Decimal("0")
                ords = set()
                for ur in u_rows:
                    rel_rec = ur["released_recorded_at"]
                    if str(ur["status"]) == "RELEASED" and rel_rec and str(rel_rec) <= as_of:
                        continue
                    used += Decimal(str(ur["subsidy_amount"]))
                    ords.add(str(ur["order_id"]))
                orders_cnt = len(ords)
            return 200, {
                "ok": True,
                "campaign_id": campaign_id,
                "currency": crow["currency"],
                "budget_cap": fmt_ccy(cap, dec),
                "budget_used": fmt_ccy(used, dec),
                "budget_remaining": fmt_ccy(max(Decimal("0"), cap - used), dec),
                "orders_count": orders_cnt,
            }
        finally:
            conn.close()

    def bind_coupon(self, p: dict) -> tuple[int, dict]:
        coupon_id = str(p.get("coupon_id") or "").strip()
        campaign_id = str(p.get("campaign_id") or "").strip()
        user_id = str(p.get("user_id") or "")
        expires_at = p.get("expires_at")
        rec_at = str(p.get("recorded_at") or "2026-01-01T00:00:00Z").strip()
        if not coupon_id or not campaign_id:
            return 400, {"ok": False, "error": "INVALID_COUPON_BIND"}
        try:
            disc = parse_dec(p.get("discount_amount"), "discount_amount")
        except CalcValidationError as e:
            return 400, {"ok": False, "error": "INVALID_DISCOUNT", "detail": str(e)}
        if disc <= Decimal("0"):
            return 400, {"ok": False, "error": "NON_POSITIVE_DISCOUNT"}

        with self.db.transaction(immediate=True) as conn:
            dup = conn.execute("SELECT status, campaign_id FROM bound_coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()
            if dup:
                return 200, {"ok": True, "duplicate": True, "coupon_id": coupon_id, "campaign_id": dup["campaign_id"], "status": dup["status"]}
            if not conn.execute("SELECT 1 FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone():
                return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
            conn.execute(
                """
                INSERT INTO bound_coupons(coupon_id, campaign_id, discount_amount, user_id, expires_at, status, recorded_at)
                VALUES (?, ?, ?, ?, ?, 'ISSUED', ?)
                """,
                (coupon_id, campaign_id, str(disc), user_id, expires_at, rec_at),
            )
        return 200, {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id, "status": "ISSUED"}

    def override_contract(self, p: dict) -> tuple[int, dict]:
        cid = str(p.get("contract_id") or "").strip()
        tid = str(p.get("target_id") or "").strip()
        ttype = str(p.get("target_type") or "").strip().upper()
        tiers = p.get("commission_tiers") or []
        delay = p.get("settlement_delay_days")
        eff_from = str(p.get("effective_from") or "2026-01-01T00:00:00Z").strip()
        eff_to = p.get("effective_to")
        rec_at = str(p.get("recorded_at") or eff_from).strip()
        if not cid or not tid or ttype not in ("MERCHANT", "STORE") or not tiers:
            return 400, {"ok": False, "error": "INVALID_CONTRACT_OVERRIDE"}

        with self.db.transaction(immediate=True) as conn:
            if conn.execute("SELECT 1 FROM contract_overrides WHERE contract_id = ?", (cid,)).fetchone():
                return 200, {"ok": True, "duplicate": True, "contract_id": cid, "target_id": tid}
            conn.execute(
                """
                INSERT INTO contract_overrides(
                    contract_id, target_id, target_type, commission_tiers_json,
                    settlement_delay_days, effective_from, effective_to, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    tid,
                    ttype,
                    json.dumps(tiers, ensure_ascii=False),
                    int(delay) if delay is not None else None,
                    eff_from,
                    eff_to,
                    rec_at,
                ),
            )
        return 200, {"ok": True, "contract_id": cid, "target_id": tid}

    def _ensure_legacy_order_detail_upgraded(self, conn: sqlite3.Connection, ord_row: sqlite3.Row) -> dict:
        """若第 1 轮创建的老订单缺少某个二期累计字段，动态无损补齐默认值以支持老单新退。"""
        detail = json.loads(ord_row["calc_detail_json"] or "{}")
        dec = int(ord_row["currency_decimals"])
        z = fmt_ccy(Decimal("0"), dec)
        for ln in detail.get("lines") or []:
            ln.setdefault("refunded_item_cum", z)
            ln.setdefault("rev_ex_tax_cum", z)
            ln.setdefault("rev_tax_cum", z)
            ln.setdefault("rev_plat_comm_cum", z)
            ln.setdefault("rev_agent_comm_cum", z)
            ln.setdefault("rec_plat_disc_cum", z)
            ln.setdefault("rec_agent_disc_cum", z)
        summ = detail.setdefault("settled_summary", {})
        summ.setdefault("refunded_deliv_cum", z)
        summ.setdefault("rev_rider_deliv_cum", z)
        summ.setdefault("rev_plat_deliv_cum", z)
        summ.setdefault("refunded_total_cash_cum", z)
        return detail

    def _apply_refund_in_tx(
        self,
        conn: sqlite3.Connection,
        order_id: str,
        p: dict,
        existing_refund_id: str | None = None,
    ) -> str:
        ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        refund_id = existing_refund_id or str(p.get("refund_id")).strip()
        event_id = str(p.get("event_id") or f"EVT_{refund_id}").strip()
        reason = str(p.get("reason") or "FOOD_QUALITY").strip().upper()
        refunded_at = str(p.get("refunded_at") or ord_row["settled_at"] or ord_row["ordered_at"]).strip()
        recorded_at = str(p.get("recorded_at") or refunded_at).strip()

        fx_rate = (
            parse_dec(p["fx_rate"], "fx_rate")
            if p.get("fx_rate") is not None
            else parse_dec(ord_row["fx_rate_used"], "fx_rate_used")
        )
        detail = self._ensure_legacy_order_detail_upgraded(conn, ord_row)
        deltas, updated_detail = compute_partial_refund_deltas(detail, p, fx_rate=fx_rate)

        conn.execute(
            "UPDATE orders SET calc_detail_json = ? WHERE order_id = ?",
            (json.dumps(updated_detail, ensure_ascii=False), order_id),
        )

        check_stage_fault("FAIL_MID_REFUND")

        liab_merch, liab_agent = self._resolve_store_liability_owner(conn, ord_row, refunded_at, as_of=recorded_at)
        self._insert_ledger_entry(
            conn,
            ref_key=f"REFUND:{refund_id}",
            order_id=order_id,
            entry_type="REFUND",
            country=ord_row["country"],
            natural_period=refunded_at[:7],
            currency=ord_row["settlement_currency"],
            decimals=int(ord_row["currency_decimals"]),
            store_id=ord_row["store_id"],
            merchant_id=liab_merch,
            agent_id=liab_agent,
            rider_id=ord_row["rider_id"],
            merchant_delta=deltas["merchant_delta"],
            platform_delta=deltas["platform_delta"],
            agent_delta=deltas["agent_delta"],
            rider_delta=deltas["rider_delta"],
            tax_delta=deltas["tax_delta"],
            customer_cash_delta=deltas["customer_cash_delta"],
            occurred_at=refunded_at,
            recorded_at=recorded_at,
            explanation=f"Order refund {refund_id} ({reason})",
            category_tax=deltas["category_tax_delta"],
            rule_id=ord_row["rule_id_used"],
        )

        if existing_refund_id:
            conn.execute(
                """
                UPDATE refunds
                SET status = 'APPLIED', total_refund_settle_ccy = ?, applied_recorded_at = ?
                WHERE refund_id = ?
                """,
                (deltas["total_refund_settle"], recorded_at, refund_id),
            )
        else:
            phash = _payload_hash(p, ignore_keys={"event_id", "recorded_at"})
            conn.execute(
                """
                INSERT INTO refunds(
                    refund_id, event_id, order_id, reason, payload_json, payload_hash,
                    total_refund_settle_ccy, status, refunded_at, recorded_at, applied_recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'APPLIED', ?, ?, ?)
                """,
                (
                    refund_id,
                    event_id,
                    order_id,
                    reason,
                    json.dumps(p, ensure_ascii=False),
                    phash,
                    deltas["total_refund_settle"],
                    refunded_at,
                    recorded_at,
                    recorded_at,
                ),
            )
        return deltas["total_refund_settle"]

    def create_refund(self, order_id: str, p: dict) -> tuple[int, dict]:
        refund_id = str(p.get("refund_id") or "").strip()
        event_id = str(p.get("event_id") or f"EVT_{refund_id}").strip()
        reason = str(p.get("reason") or "FOOD_QUALITY").strip().upper()
        refunded_at = str(p.get("refunded_at") or "").strip()
        recorded_at = str(p.get("recorded_at") or refunded_at).strip()
        if not refund_id or not refunded_at or reason not in ("ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL"):
            return 400, {"ok": False, "error": "INVALID_REFUND_PAYLOAD"}
        phash = _payload_hash(p, ignore_keys={"event_id", "recorded_at"})

        with self.db.transaction(immediate=True) as conn:
            exist = conn.execute(
                "SELECT refund_id, status, payload_hash FROM refunds WHERE refund_id = ? OR event_id = ?",
                (refund_id, event_id),
            ).fetchone()
            if exist:
                if exist["payload_hash"] != phash:
                    return 409, {"ok": False, "error": "REFUND_IDEMPOTENCY_CONFLICT"}
                code = 200 if exist["status"] == "APPLIED" else 202
                return code, {
                    "ok": True,
                    "refund_id": exist["refund_id"],
                    "order_id": order_id,
                    "duplicate": True,
                    "status": exist["status"],
                }

            ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not ord_row or str(ord_row["status"]) == "CREATED":
                conn.execute(
                    """
                    INSERT INTO refunds(
                        refund_id, event_id, order_id, reason, payload_json, payload_hash,
                        total_refund_settle_ccy, status, refunded_at, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, '0', 'PENDING_ORDER', ?, ?)
                    """,
                    (refund_id, event_id, order_id, reason, json.dumps(p, ensure_ascii=False), phash, refunded_at, recorded_at),
                )
                return 202, {
                    "ok": True,
                    "refund_id": refund_id,
                    "order_id": order_id,
                    "duplicate": False,
                    "status": "PENDING_ORDER",
                }

            if str(ord_row["status"]) == "CANCELLED":
                return 409, {"ok": False, "error": "CANNOT_REFUND_CANCELLED_ORDER"}

            try:
                self._apply_refund_in_tx(conn, order_id, p)
            except CalcValidationError as e:
                return 409, {"ok": False, "error": "REFUND_REJECTED", "detail": str(e)}

        return 200, {
            "ok": True,
            "refund_id": refund_id,
            "order_id": order_id,
            "duplicate": False,
            "status": "APPLIED",
        }

    def list_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of") or None
        actor = get_actor_id()
        conn = self.db.connect()
        try:
            ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if ord_row:
                if actor != str(ord_row["rider_id"]) and not self._can_access(conn, actor, str(ord_row["store_id"]), as_of=as_of):
                    return 403, {"ok": False, "error": "FORBIDDEN"}
                dec = int(ord_row["currency_decimals"])
            else:
                if actor != "HQ":
                    return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}
                dec = 2

            sql = "SELECT * FROM refunds WHERE order_id = ?"
            params: list = [order_id]
            if as_of:
                sql += " AND recorded_at <= ?"
                params.append(as_of)
            sql += " ORDER BY seq ASC"
            items = []
            tot = Decimal("0")
            for r in conn.execute(sql, params).fetchall():
                app_rec = r["applied_recorded_at"]
                st_view = "APPLIED" if (app_rec and (not as_of or str(app_rec) <= as_of)) else "PENDING_ORDER"
                amt = Decimal(str(r["total_refund_settle_ccy"])) if st_view == "APPLIED" else Decimal("0")
                tot += amt
                items.append({
                    "refund_id": r["refund_id"],
                    "reason": r["reason"],
                    "total_refund_to_customer": fmt_ccy(amt, dec),
                    "status": st_view,
                    "refunded_at": r["refunded_at"],
                })
            return 200, {
                "ok": True,
                "order_id": order_id,
                "refund_count": len(items),
                "refunded_total": fmt_ccy(tot, dec),
                "refunds": items,
            }
        finally:
            conn.close()

    def adjust_delivery(self, order_id: str, p: dict) -> tuple[int, dict]:
        adj_id = str(p.get("adjustment_id") or "").strip()
        occ_at = str(p.get("occurred_at") or "").strip()
        rec_at = str(p.get("recorded_at") or occ_at).strip()
        reason = str(p.get("reason") or "")
        if not adj_id or not occ_at:
            return 400, {"ok": False, "error": "INVALID_DELIVERY_ADJUST"}
        try:
            extra = parse_dec(p.get("extra_rider_payout"), "extra_rider_payout")
            p_ratio = parse_dec(p.get("platform_share_ratio", "1"), "platform_share_ratio")
            a_ratio = parse_dec(p.get("agent_share_ratio", "0"), "agent_share_ratio")
        except CalcValidationError as e:
            return 400, {"ok": False, "error": "INVALID_DEC", "detail": str(e)}
        if extra <= 0 or p_ratio < 0 or a_ratio < 0 or abs((p_ratio + a_ratio) - Decimal("1")) > Decimal("0.0001"):
            return 400, {"ok": False, "error": "INVALID_SUBSIDY_SHARES"}

        with self.db.transaction(immediate=True) as conn:
            if conn.execute("SELECT 1 FROM delivery_adjustments WHERE adjustment_id = ?", (adj_id,)).fetchone():
                return 200, {"ok": True, "duplicate": True, "adjustment_id": adj_id, "order_id": order_id}
            ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not ord_row or str(ord_row["status"]) != "COMPLETED":
                return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED"}

            dec = int(ord_row["currency_decimals"])
            extra_q = r_ccy(extra, dec)
            plat_cost = r_ccy(extra_q * p_ratio, dec)
            agent_cost = r_ccy(extra_q - plat_cost, dec)
            z = fmt_ccy(Decimal("0"), dec)

            conn.execute(
                """
                INSERT INTO delivery_adjustments(adjustment_id, order_id, extra_rider_payout, platform_share_ratio, agent_share_ratio, reason, occurred_at, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (adj_id, order_id, fmt_ccy(extra_q, dec), str(p_ratio), str(a_ratio), reason, occ_at, rec_at),
            )
            self._insert_ledger_entry(
                conn,
                ref_key=f"DELIV_ADJ:{adj_id}",
                order_id=order_id,
                entry_type="DELIVERY_ADJUSTMENT",
                country=ord_row["country"],
                natural_period=occ_at[:7],
                currency=ord_row["settlement_currency"],
                decimals=dec,
                store_id=ord_row["store_id"],
                merchant_id=ord_row["merchant_id_occ"],
                agent_id=ord_row["agent_id_occ"],
                rider_id=ord_row["rider_id"],
                merchant_delta=z,
                platform_delta=fmt_ccy(-plat_cost, dec),
                agent_delta=fmt_ccy(-agent_cost, dec),
                rider_delta=fmt_ccy(extra_q, dec),
                tax_delta=z,
                customer_cash_delta=z,
                occurred_at=occ_at,
                recorded_at=rec_at,
                explanation=f"Extra rider delivery subsidy: {reason}",
            )
        return 200, {"ok": True, "adjustment_id": adj_id, "order_id": order_id}

    def open_dispute(self, p: dict) -> tuple[int, dict]:
        did = str(p.get("dispute_id") or "").strip()
        order_id = p.get("order_id")
        merch_id = str(p.get("merchant_id") or "").strip()
        ccy = str(p.get("currency") or "EUR").strip().upper()
        reason = str(p.get("reason") or "")
        opened_at = str(p.get("opened_at") or "").strip()
        rec_at = str(p.get("recorded_at") or opened_at).strip()
        if not did or not merch_id or not opened_at:
            return 400, {"ok": False, "error": "INVALID_DISPUTE_OPEN"}
        try:
            freeze_amt = parse_dec(p.get("freeze_amount"), "freeze_amount")
        except CalcValidationError as e:
            return 400, {"ok": False, "error": "INVALID_FREEZE_AMOUNT", "detail": str(e)}
        if freeze_amt <= Decimal("0"):
            return 400, {"ok": False, "error": "NON_POSITIVE_FREEZE"}

        with self.db.transaction(immediate=True) as conn:
            dup = conn.execute("SELECT status, freeze_amount, currency_decimals FROM disputes WHERE dispute_id = ?", (did,)).fetchone()
            if dup:
                f_now = "0" if dup["status"] == "RESOLVED" else dup["freeze_amount"]
                return 200, {
                    "ok": True,
                    "duplicate": True,
                    "dispute_id": did,
                    "status": dup["status"],
                    "frozen_amount": fmt_ccy(Decimal(str(f_now)), int(dup["currency_decimals"])),
                }
            # 若关联了具体订单且该订单门店已做 ASSUME_LIABILITIES 承债过户，自动路由至承债商家
            if order_id:
                ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (str(order_id),)).fetchone()
                if ord_row:
                    merch_id, _ = self._resolve_store_liability_owner(conn, ord_row, opened_at, as_of=rec_at)

            dec = self._currency_decimals(conn, ccy)
            f_fmt = fmt_ccy(freeze_amt, dec)
            conn.execute(
                """
                INSERT INTO disputes(
                    dispute_id, order_id, merchant_id, currency, currency_decimals,
                    freeze_amount, reason, status, opened_at, open_recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)
                """,
                (did, order_id, merch_id, ccy, dec, f_fmt, reason, opened_at, rec_at),
            )
        return 200, {"ok": True, "dispute_id": did, "status": "OPEN", "frozen_amount": f_fmt}

    def resolve_dispute(self, dispute_id: str, p: dict) -> tuple[int, dict]:
        event_id = str(p.get("event_id") or f"DRES_{dispute_id}").strip()
        verdict = str(p.get("verdict") or "").strip().upper()
        occ_at = str(p.get("occurred_at") or "").strip()
        rec_at = str(p.get("recorded_at") or occ_at).strip()
        if verdict not in ("DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY") or not occ_at:
            return 400, {"ok": False, "error": "INVALID_DISPUTE_VERDICT"}
        try:
            pen_tot = parse_dec(p.get("penalty_total", "0"), "penalty_total")
            m_ratio = parse_dec(p.get("merchant_penalty_ratio", "1"), "merchant_penalty_ratio")
        except CalcValidationError as e:
            return 400, {"ok": False, "error": "INVALID_PENALTY_DEC", "detail": str(e)}
        if pen_tot < 0 or m_ratio < 0 or m_ratio > Decimal("1"):
            return 400, {"ok": False, "error": "OUT_OF_RANGE_PENALTY"}

        with self.db.transaction(immediate=True) as conn:
            drow = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
            if not drow:
                return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
            if str(drow["status"]) == "RESOLVED":
                if str(drow["resolve_event_id"]) == event_id:
                    return 200, {"ok": True, "duplicate": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": drow["verdict"]}
                return 409, {"ok": False, "error": "DISPUTE_ALREADY_RESOLVED"}

            dec = int(drow["currency_decimals"])
            pen_q = r_ccy(Decimal("0") if verdict == "DISMISS" else pen_tot, dec)

            conn.execute(
                """
                UPDATE disputes
                SET status = 'RESOLVED', verdict = ?, penalty_total = ?, merchant_penalty_ratio = ?,
                    resolve_event_id = ?, resolved_at = ?, resolve_recorded_at = ?
                WHERE dispute_id = ?
                """,
                (verdict, fmt_ccy(pen_q, dec), str(m_ratio), event_id, occ_at, rec_at, dispute_id),
            )

            check_stage_fault("FAIL_MID_DISPUTE_RESOLVE")

            if pen_q > Decimal("0"):
                merch_id = str(drow["merchant_id"])
                if drow["order_id"]:
                    ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (str(drow["order_id"]),)).fetchone()
                    if ord_row:
                        merch_id, _ = self._resolve_store_liability_owner(conn, ord_row, occ_at, as_of=rec_at)
                m_node = self._get_org_node(conn, merch_id, biz_at=occ_at, as_of=rec_at)
                country = str((m_node or {}).get("country") or "DE")
                agent_id = str((m_node or {}).get("parent_id") or "HQ")

                if verdict == "MERCHANT_PENALTY":
                    m_pen = pen_q
                    a_pen = r_ccy(Decimal("0"), dec)
                else:
                    m_pen = r_ccy(pen_q * m_ratio, dec)
                    a_pen = r_ccy(pen_q - m_pen, dec)

                z = fmt_ccy(Decimal("0"), dec)
                self._insert_ledger_entry(
                    conn,
                    ref_key=f"DISPUTE_PENALTY:{dispute_id}",
                    order_id=drow["order_id"],
                    entry_type="DISPUTE_PENALTY",
                    country=country,
                    natural_period=occ_at[:7],
                    currency=drow["currency"],
                    decimals=dec,
                    store_id=None,
                    merchant_id=merch_id,
                    agent_id=agent_id,
                    rider_id=None,
                    merchant_delta=fmt_ccy(-m_pen, dec),
                    platform_delta=fmt_ccy(pen_q, dec),
                    agent_delta=fmt_ccy(-a_pen, dec),
                    rider_delta=z,
                    tax_delta=z,
                    customer_cash_delta=z,
                    occurred_at=occ_at,
                    recorded_at=rec_at,
                    explanation=f"Dispute {dispute_id} resolved ({verdict})",
                )

        return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": verdict}

    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of") or None
        actor = get_actor_id()
        conn = self.db.connect()
        try:
            drow = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
            if not drow or (as_of and str(drow["open_recorded_at"]) > as_of):
                return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
            if not self._can_access(conn, actor, str(drow["merchant_id"]), as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}
            dec = int(drow["currency_decimals"])
            res_rec = drow["resolve_recorded_at"]
            is_resolved = (res_rec is not None) and (not as_of or str(res_rec) <= as_of)
            return 200, {
                "ok": True,
                "dispute_id": dispute_id,
                "order_id": drow["order_id"],
                "merchant_id": drow["merchant_id"],
                "currency": drow["currency"],
                "status": "RESOLVED" if is_resolved else "OPEN",
                "verdict": drow["verdict"] if is_resolved else None,
                "frozen_amount": fmt_ccy(Decimal("0") if is_resolved else Decimal(str(drow["freeze_amount"])), dec),
                "penalty_total": fmt_ccy(Decimal(str(drow["penalty_total"])) if is_resolved else Decimal("0"), dec),
            }
        finally:
            conn.close()

    def charge_value_added(self, p: dict) -> tuple[int, dict]:
        cid = str(p.get("charge_id") or "").strip()
        merch_id = str(p.get("merchant_id") or "").strip()
        country = str(p.get("country") or "").strip().upper()
        ccy = str(p.get("currency") or "EUR").strip().upper()
        stype = str(p.get("service_type") or "VAS").strip()
        occ_at = str(p.get("occurred_at") or "").strip()
        rec_at = str(p.get("recorded_at") or occ_at).strip()
        if not cid or not merch_id or not country or not occ_at:
            return 400, {"ok": False, "error": "INVALID_VAS_CHARGE"}
        try:
            ex_tax = parse_dec(p.get("amount_ex_tax"), "amount_ex_tax")
            t_rate = parse_dec(p.get("tax_rate", "0"), "tax_rate")
        except CalcValidationError as e:
            return 400, {"ok": False, "error": "INVALID_VAS_DEC", "detail": str(e)}
        if ex_tax <= 0 or t_rate < 0:
            return 400, {"ok": False, "error": "NON_POSITIVE_VAS"}

        with self.db.transaction(immediate=True) as conn:
            dup = conn.execute("SELECT total_charged, debt_incurred FROM vas_charges WHERE charge_id = ?", (cid,)).fetchone()
            if dup:
                return 200, {
                    "ok": True,
                    "duplicate": True,
                    "charge_id": cid,
                    "total_charged": dup["total_charged"],
                    "debt_incurred": dup["debt_incurred"],
                }

            dec, before_state = self._compute_account_state(conn, merch_id, ccy)
            ex_q = r_ccy(ex_tax, dec)
            tax_q = r_ccy(ex_q * t_rate, dec)
            tot_q = r_ccy(ex_q + tax_q, dec)
            m_node = self._get_org_node(conn, merch_id, biz_at=occ_at, as_of=rec_at)
            agent_id = str((m_node or {}).get("parent_id") or "HQ")
            z = fmt_ccy(Decimal("0"), dec)

            self._insert_ledger_entry(
                conn,
                ref_key=f"VAS:{cid}",
                order_id=None,
                entry_type="VAS_CHARGE",
                country=country,
                natural_period=occ_at[:7],
                currency=ccy,
                decimals=dec,
                store_id=None,
                merchant_id=merch_id,
                agent_id=agent_id,
                rider_id=None,
                merchant_delta=fmt_ccy(-tot_q, dec),
                platform_delta=fmt_ccy(ex_q, dec),
                agent_delta=z,
                rider_delta=z,
                tax_delta=fmt_ccy(tax_q, dec),
                customer_cash_delta=z,
                occurred_at=occ_at,
                recorded_at=rec_at,
                explanation=f"Value-added service charge ({stype})",
            )

            _, after_state = self._compute_account_state(conn, merch_id, ccy)
            debt_inc = max(Decimal("0"), after_state["debt_balance"] - before_state["debt_balance"])
            conn.execute(
                """
                INSERT INTO vas_charges(
                    charge_id, merchant_id, country, currency, currency_decimals,
                    service_type, amount_ex_tax, tax_rate, tax_amount, total_charged, debt_incurred,
                    occurred_at, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    merch_id,
                    country,
                    ccy,
                    dec,
                    stype,
                    fmt_ccy(ex_q, dec),
                    str(t_rate),
                    fmt_ccy(tax_q, dec),
                    fmt_ccy(tot_q, dec),
                    fmt_ccy(debt_inc, dec),
                    occ_at,
                    rec_at,
                ),
            )
        return 200, {
            "ok": True,
            "charge_id": cid,
            "total_charged": fmt_ccy(tot_q, dec),
            "debt_incurred": fmt_ccy(debt_inc, dec),
        }

    def clawback_debt(self, p: dict) -> tuple[int, dict]:
        cb_id = str(p.get("clawback_id") or "").strip()
        merch_id = str(p.get("merchant_id") or "").strip()
        ccy = str(p.get("currency") or "EUR").strip().upper()
        rec_at = str(p.get("recorded_at") or "").strip()
        if not cb_id or not merch_id or not rec_at:
            return 400, {"ok": False, "error": "INVALID_CLAWBACK"}

        rec_dt = _parse_iso_dt(rec_at)
        with self.db.transaction(immediate=True) as conn:
            dup = conn.execute("SELECT recovered_amount, remaining_debt FROM clawbacks WHERE clawback_id = ?", (cb_id,)).fetchone()
            if dup:
                return 200, {
                    "ok": True,
                    "duplicate": True,
                    "clawback_id": cb_id,
                    "merchant_id": merch_id,
                    "recovered_amount": dup["recovered_amount"],
                    "remaining_debt": dup["remaining_debt"],
                }

            dec, before_state = self._compute_account_state(conn, merch_id, ccy)
            debt_before = before_state["debt_balance"]

            if debt_before > Decimal("0"):
                # 提前将该欠款商家名下已满担保期的在途订单释放用于冲抵欠款
                cand_orders = conn.execute(
                    """
                    SELECT DISTINCT o.order_id, o.settled_at, o.settlement_delay_days
                    FROM orders o
                    JOIN ledger_entries le ON le.order_id = o.order_id
                    WHERE le.merchant_id = ? AND o.settlement_currency = ? AND o.funds_stage = 'PENDING'
                    """,
                    (merch_id, ccy),
                ).fetchall()
                for co in cand_orders:
                    if not co["settled_at"]:
                        continue
                    mature_dt = _parse_iso_dt(str(co["settled_at"])) + datetime.timedelta(days=int(co["settlement_delay_days"] or 0))
                    if mature_dt <= rec_dt:
                        conn.execute(
                            "UPDATE orders SET funds_stage = 'RELEASED', released_at = ?, released_recorded_at = ? WHERE order_id = ?",
                            (rec_at, rec_at, co["order_id"]),
                        )

            _, after_state = self._compute_account_state(conn, merch_id, ccy)
            debt_after = after_state["debt_balance"]
            recovered = max(Decimal("0"), debt_before - debt_after)

            conn.execute(
                "INSERT INTO clawbacks(clawback_id, merchant_id, currency, recovered_amount, remaining_debt, recorded_at) VALUES (?, ?, ?, ?, ?, ?)",
                (cb_id, merch_id, ccy, fmt_ccy(recovered, dec), fmt_ccy(debt_after, dec), rec_at),
            )
        return 200, {
            "ok": True,
            "clawback_id": cb_id,
            "merchant_id": merch_id,
            "recovered_amount": fmt_ccy(recovered, dec),
            "remaining_debt": fmt_ccy(debt_after, dec),
        }

    def settle_brackets(self, p: dict) -> tuple[int, dict]:
        sid = str(p.get("settlement_id") or "").strip()
        country = str(p.get("country") or "").strip().upper()
        period = str(p.get("period") or "").strip()
        settled_at = str(p.get("settled_at") or "").strip()
        rec_at = str(p.get("recorded_at") or settled_at).strip()
        if not sid or not country or len(period) != 7 or not settled_at:
            return 400, {"ok": False, "error": "INVALID_BRACKET_SETTLE"}

        with self.db.transaction(immediate=True) as conn:
            dup = conn.execute("SELECT adjustments_json FROM bracket_settlements WHERE settlement_id = ?", (sid,)).fetchone()
            if dup:
                adjs = json.loads(dup["adjustments_json"])
                return 200, {
                    "ok": True,
                    "duplicate": True,
                    "settlement_id": sid,
                    "period": period,
                    "adjusted_merchants_count": len(adjs),
                    "adjustments": adjs,
                }

            adjs_out = self._trueup_month_brackets_in_tx(
                conn,
                country=country,
                period=period,
                as_of_time=rec_at,
                occurred_at=settled_at,
                recorded_at=rec_at,
                ref_prefix=f"BRACKET:{sid}",
                respect_assume_liabilities=False,
            )
            conn.execute(
                "INSERT INTO bracket_settlements(settlement_id, country, period, adjustments_json, settled_at, recorded_at) VALUES (?, ?, ?, ?, ?, ?)",
                (sid, country, period, json.dumps(adjs_out, ensure_ascii=False), settled_at, rec_at),
            )
        return 200, {
            "ok": True,
            "settlement_id": sid,
            "period": period,
            "adjusted_merchants_count": len(adjs_out),
            "adjustments": adjs_out,
        }

    def _trueup_month_brackets_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        country: str,
        period: str,
        as_of_time: str,
        occurred_at: str,
        recorded_at: str,
        ref_prefix: str,
        respect_assume_liabilities: bool,
    ) -> list[dict]:
        """按商家重算指定月份真实有效净成交额应缴超额累进佣金，与账本已入账佣金及前序调整轧差。"""
        ord_rows = conn.execute(
            """
            SELECT * FROM orders
            WHERE country = ? AND substr(ordered_at, 1, 7) = ?
              AND status IN ('COMPLETED', 'CANCELLED')
              AND settled_recorded_at <= ?
            ORDER BY ordered_at ASC, order_id ASC
            """,
            (country.upper(), period, as_of_time),
        ).fetchall()
        if not ord_rows:
            return []

        # 汇总每个归属商家在该月的净有效 GMV 与各单实际已入账净佣金
        merch_groups: dict[str, dict] = {}
        for r in ord_rows:
            if respect_assume_liabilities:
                owner_m, owner_a = self._resolve_store_liability_owner(conn, r, as_of_time, as_of=as_of_time)
            else:
                owner_m, owner_a = str(r["merchant_id_occ"]), str(r["agent_id_occ"])

            g = merch_groups.setdefault(owner_m, {
                "agent_id": owner_a,
                "currency": str(r["settlement_currency"]),
                "decimals": int(r["currency_decimals"]),
                "store_sample": str(r["store_id"]),
                "sample_ordered_at": str(r["ordered_at"]),
                "net_gmv": Decimal("0"),
                "booked_plat_comm": Decimal("0"),
                "booked_agent_comm": Decimal("0"),
            })
            detail = self._ensure_legacy_order_detail_upgraded(conn, r)
            if str(r["status"]) == "COMPLETED":
                summ = detail["settled_summary"]
                orig_gmv = Decimal(str(summ.get("effective_ex_tax_gmv") or "0"))
                orig_pc = Decimal(str(summ.get("plat_comm") or "0"))
                orig_ac = Decimal(str(summ.get("agent_comm") or "0"))
                rev_ex = sum((Decimal(str(ln.get("rev_ex_tax_cum") or "0")) for ln in detail.get("lines") or []), Decimal("0"))
                rev_pc = sum((Decimal(str(ln.get("rev_plat_comm_cum") or "0")) for ln in detail.get("lines") or []), Decimal("0"))
                rev_ac = sum((Decimal(str(ln.get("rev_agent_comm_cum") or "0")) for ln in detail.get("lines") or []), Decimal("0"))
                g["net_gmv"] += max(Decimal("0"), orig_gmv - rev_ex)
                g["booked_plat_comm"] += (orig_pc - rev_pc)
                g["booked_agent_comm"] += (orig_ac - rev_ac)
            elif str(r["status"]) == "CANCELLED":
                g["net_gmv"] += Decimal(str(detail.get("cancelled_effective_gmv") or "0"))
                g["booked_plat_comm"] += Decimal(str(detail.get("cancelled_plat_comm") or "0"))
                g["booked_agent_comm"] += Decimal(str(detail.get("cancelled_agent_comm") or "0"))

        adjs_out = []
        for mid in sorted(merch_groups.keys()):
            g = merch_groups[mid]
            dec = g["decimals"]
            ccy = g["currency"]

            rule = self._find_active_rule(conn, country, g["sample_ordered_at"], as_of=as_of_time)
            if not rule:
                continue
            ctr = self._resolve_contract_override(conn, g["store_sample"], mid, g["sample_ordered_at"], as_of=as_of_time)
            tiers = ctr["commission_tiers"] if ctr else rule["commission_tiers"]

            target_pc, target_ac = compute_progressive_commission(
                Decimal("0"), g["net_gmv"], tiers, dec, progressive=True
            )

            # 计入该月此前已做过的 BRACKET_TRUEUP 调整分录，确保多次执行严格幂等
            prior_adj_rows = conn.execute(
                """
                SELECT platform_delta, agent_delta FROM ledger_entries
                WHERE entry_type = 'BRACKET_TRUEUP' AND country = ? AND merchant_id = ?
                  AND explanation LIKE ? AND recorded_at <= ?
                """,
                (country.upper(), mid, f"%[MONTH:{period}]%", as_of_time),
            ).fetchall()
            already_adj_p = sum((Decimal(str(x["platform_delta"])) for x in prior_adj_rows), Decimal("0"))
            already_adj_a = sum((Decimal(str(x["agent_delta"])) for x in prior_adj_rows), Decimal("0"))

            delta_p = r_ccy(target_pc - (g["booked_plat_comm"] + already_adj_p), dec)
            delta_a = r_ccy(target_ac - (g["booked_agent_comm"] + already_adj_a), dec)
            delta_m = r_ccy(-(delta_p + delta_a), dec)

            if delta_m == Decimal("0") and delta_p == Decimal("0") and delta_a == Decimal("0"):
                continue

            z = fmt_ccy(Decimal("0"), dec)
            self._insert_ledger_entry(
                conn,
                ref_key=f"{ref_prefix}:{mid}:{period}",
                order_id=None,
                entry_type="BRACKET_TRUEUP",
                country=country,
                natural_period=period,
                currency=ccy,
                decimals=dec,
                store_id=None,
                merchant_id=mid,
                agent_id=g["agent_id"],
                rider_id=None,
                merchant_delta=fmt_ccy(delta_m, dec),
                platform_delta=fmt_ccy(delta_p, dec),
                agent_delta=fmt_ccy(delta_a, dec),
                rider_delta=z,
                tax_delta=z,
                customer_cash_delta=z,
                occurred_at=occurred_at,
                recorded_at=recorded_at,
                explanation=f"Monthly progressive bracket true-up [MONTH:{period}]",
                rule_id=rule["rule_id"],
            )
            adjs_out.append({
                "merchant_id": mid,
                "currency": ccy,
                "delta_merchant_net": fmt_ccy(delta_m, dec),
                "delta_platform_net": fmt_ccy(delta_p, dec),
                "delta_agent_net": fmt_ccy(delta_a, dec),
            })
        return adjs_out

    def get_org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        period_filter = query.get("period") or None
        as_of = query.get("as_of") or None
        attr_mode = str(query.get("attribution_mode") or "OCCURRENCE").strip().upper()
        actor = get_actor_id()
        if attr_mode not in ("OCCURRENCE", "CURRENT"):
            return 400, {"ok": False, "error": "INVALID_ATTRIBUTION_MODE"}

        conn = self.db.connect()
        try:
            nodes_now = self._all_active_org_nodes(conn, biz_at=as_of, as_of=as_of)
            if org_id not in nodes_now:
                return 404, {"ok": False, "error": "ORG_NOT_FOUND"}
            if not self._can_access(conn, actor, org_id, as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            scope_current = {org_id, *self._descendants_of(nodes_now, org_id)}
            sql = "SELECT * FROM ledger_entries WHERE 1=1"
            params: list = []
            if period_filter:
                sql += " AND period = ?"
                params.append(period_filter)
            if as_of:
                sql += " AND recorded_at <= ?"
                params.append(as_of)
            sql += " ORDER BY seq ASC"

            matched = []
            totals: dict[str, dict[str, Decimal]] = {}
            dec_by_ccy: dict[str, int] = {}

            for r in conn.execute(sql, params).fetchall():
                if org_id == "HQ":
                    include = True
                elif attr_mode == "OCCURRENCE":
                    include = (
                        (r["store_id"] in scope_current and self._was_in_subtree_at(conn, str(r["store_id"]), org_id, str(r["occurred_at"]), as_of))
                        or (r["merchant_id"] == org_id)
                        or (r["agent_id"] == org_id)
                        or (r["store_id"] is None and r["merchant_id"] and self._was_in_subtree_at(conn, str(r["merchant_id"]), org_id, str(r["occurred_at"]), as_of))
                    )
                    # 同时兼容门店过户前原归属在 org_id 名下但当前已迁出的历史分录
                    if not include and r["store_id"]:
                        include = self._was_in_subtree_at(conn, str(r["store_id"]), org_id, str(r["occurred_at"]), as_of)
                else:
                    # CURRENT 视角：按当前（或 as_of）组织树归属聚合
                    include = (
                        (r["store_id"] in scope_current)
                        or (r["store_id"] is None and r["merchant_id"] in scope_current)
                        or (r["store_id"] is None and r["merchant_id"] is None and r["agent_id"] in scope_current)
                    )
                if not include:
                    continue

                ccy = str(r["currency"])
                dec = int(r["currency_decimals"])
                dec_by_ccy[ccy] = dec
                agg = totals.setdefault(ccy, {
                    "merchant_delta": Decimal("0"),
                    "platform_delta": Decimal("0"),
                    "agent_delta": Decimal("0"),
                    "rider_delta": Decimal("0"),
                    "tax_delta": Decimal("0"),
                    "customer_cash_delta": Decimal("0"),
                })
                for k in agg:
                    agg[k] += Decimal(str(r[k]))
                matched.append({
                    "entry_id": r["entry_id"],
                    "order_id": r["order_id"],
                    "entry_type": r["entry_type"],
                    "period": r["period"],
                    "currency": ccy,
                    "merchant_delta": r["merchant_delta"],
                    "platform_delta": r["platform_delta"],
                    "agent_delta": r["agent_delta"],
                    "rider_delta": r["rider_delta"],
                    "tax_delta": r["tax_delta"],
                    "customer_cash_delta": r["customer_cash_delta"],
                    "occurred_at": r["occurred_at"],
                    "recorded_at": r["recorded_at"],
                })

            fmt_totals = {
                ccy: {k: fmt_ccy(v, dec_by_ccy[ccy]) for k, v in vals.items()}
                for ccy, vals in totals.items()
            }
            return 200, {
                "ok": True,
                "org_id": org_id,
                "attribution_mode": attr_mode,
                "entry_count": len(matched),
                "totals_by_currency": fmt_totals,
                "entries": matched,
            }
        finally:
            conn.close()

    def _was_in_subtree_at(
        self,
        conn: sqlite3.Connection,
        node_id: str,
        ancestor_id: str,
        biz_at: str,
        as_of: str | None,
    ) -> bool:
        cur = node_id
        for _ in range(8):
            if cur == ancestor_id:
                return True
            n = self._get_org_node(conn, cur, biz_at=biz_at, as_of=as_of)
            if not n or not n.get("parent_id"):
                return False
            cur = str(n["parent_id"])
        return False

    def get_rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict]:
        ccy_opt = query.get("currency")
        period_opt = query.get("period")
        as_of = query.get("as_of") or None
        actor = get_actor_id()
        conn = self.db.connect()
        try:
            r_meta = self._get_rider_at(conn, rider_id, biz_at=as_of, as_of=as_of)
            if not r_meta:
                return 404, {"ok": False, "error": "RIDER_NOT_FOUND"}
            if not self._can_access(conn, actor, rider_id, as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            if not ccy_opt:
                r_rule = self._find_active_rule(conn, r_meta["country"], as_of or "2099-12-31T00:00:00Z", as_of=as_of)
                ccy = str(r_rule["settlement_currency"]) if r_rule else "EUR"
            else:
                ccy = ccy_opt.strip().upper()

            dec, state = self._compute_account_state(conn, rider_id, ccy, as_of=as_of)

            le_sql = "SELECT entry_type, rider_delta FROM ledger_entries WHERE rider_id = ? AND currency = ?"
            le_params: list = [rider_id, ccy]
            if period_opt:
                le_sql += " AND period = ?"
                le_params.append(period_opt)
            if as_of:
                le_sql += " AND recorded_at <= ?"
                le_params.append(as_of)

            total_earned = Decimal("0")
            comp_cnt = 0
            canc_comp_cnt = 0
            for r in conn.execute(le_sql, le_params).fetchall():
                d = Decimal(str(r["rider_delta"]))
                total_earned += d
                if str(r["entry_type"]) == "SETTLEMENT":
                    comp_cnt += 1
                elif str(r["entry_type"]) == "CANCELLATION" and d > Decimal("0"):
                    canc_comp_cnt += 1

            return 200, {
                "ok": True,
                "rider_id": rider_id,
                "currency": ccy,
                "pending_balance": fmt_ccy(state["pending_balance"], dec),
                "settled_balance": fmt_ccy(state["settled_balance"], dec),
                "total_earned": fmt_ccy(total_earned, dec),
                "completed_orders_count": comp_cnt,
                "cancelled_comp_count": canc_comp_cnt,
            }
        finally:
            conn.close()

    def get_merchant_invoice_preview(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict]:
        period = str(query.get("period") or "").strip()
        ccy = str(query.get("currency") or "EUR").strip().upper()
        as_of = query.get("as_of") or None
        actor = get_actor_id()
        if len(period) != 7:
            return 400, {"ok": False, "error": "MISSING_PERIOD"}

        conn = self.db.connect()
        try:
            m_node = self._get_org_node(conn, merchant_id, biz_at=as_of, as_of=as_of)
            if not m_node or m_node["node_type"] != "MERCHANT":
                return 404, {"ok": False, "error": "MERCHANT_NOT_FOUND"}
            if not self._can_access(conn, actor, merchant_id, as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            dec = self._currency_decimals(conn, ccy, as_of=as_of)
            le_sql = "SELECT * FROM ledger_entries WHERE merchant_id = ? AND period = ? AND currency = ?"
            le_params: list = [merchant_id, period, ccy]
            if as_of:
                le_sql += " AND recorded_at <= ?"
                le_params.append(as_of)

            gross_cust = Decimal("0")
            total_tax = Decimal("0")
            net_merch = Decimal("0")
            tax_by_cat: dict[str, Decimal] = {}
            for lr in conn.execute(le_sql, le_params).fetchall():
                gross_cust += Decimal(str(lr["customer_cash_delta"]))
                total_tax += Decimal(str(lr["tax_delta"]))
                net_merch += Decimal(str(lr["merchant_delta"]))
                ct = json.loads(lr["category_tax_json"] or "{}")
                for k, v in ct.items():
                    tax_by_cat[k] = r_ccy(tax_by_cat.get(k, Decimal("0")) + Decimal(str(v)), dec)

            vas_ex = Decimal("0")
            vas_tax = Decimal("0")
            if self._has_table(conn, "vas_charges"):
                v_sql = "SELECT amount_ex_tax, tax_amount FROM vas_charges WHERE merchant_id = ? AND currency = ? AND substr(occurred_at, 1, 7) = ?"
                v_params: list = [merchant_id, ccy, period]
                if as_of:
                    v_sql += " AND recorded_at <= ?"
                    v_params.append(as_of)
                for vr in conn.execute(v_sql, v_params).fetchall():
                    vas_ex += Decimal(str(vr["amount_ex_tax"]))
                    vas_tax += Decimal(str(vr["tax_amount"]))

            return 200, {
                "ok": True,
                "merchant_id": merchant_id,
                "period": period,
                "currency": ccy,
                "gross_customer_paid": fmt_ccy(gross_cust, dec),
                "total_tax": fmt_ccy(total_tax, dec),
                "tax_by_category": {k: fmt_ccy(v, dec) for k, v in tax_by_cat.items()},
                "value_added_fees_ex_tax": fmt_ccy(vas_ex, dec),
                "value_added_tax": fmt_ccy(vas_tax, dec),
                "net_merchant_revenue": fmt_ccy(net_merch, dec),
            }
        finally:
            conn.close()

    # ==================== Round 3 接口实现 (#29-#38) ====================
    def upsert_fx_rate(self, p: dict) -> tuple[int, dict]:
        base = str(p.get("base_currency") or "").strip().upper()
        quote = str(p.get("quote_currency") or "").strip().upper()
        eff_date = str(p.get("effective_date") or "").strip()
        rec_at = str(p.get("recorded_at") or f"{eff_date}T00:00:00Z").strip()
        spread_bps = int(p.get("spread_bps", 0))
        if not base or not quote or len(eff_date) < 10 or spread_bps < 0 or spread_bps >= 10000:
            return 400, {"ok": False, "error": "INVALID_FX_PAYLOAD"}
        try:
            rate = parse_dec(p.get("rate"), "rate")
        except CalcValidationError as e:
            return 400, {"ok": False, "error": "INVALID_RATE", "detail": str(e)}
        if rate <= Decimal("0"):
            return 400, {"ok": False, "error": "NON_POSITIVE_RATE"}

        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO fx_rates(base_currency, quote_currency, effective_date, rate, spread_bps, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (base, quote, eff_date[:10], f"{rate:.4f}", spread_bps, rec_at),
            )
        return 200, {"ok": True, "base_currency": base, "quote_currency": quote, "effective_date": eff_date[:10]}

    def get_fx_quote(self, query: dict[str, str]) -> tuple[int, dict]:
        base = str(query.get("base") or "").strip().upper()
        quote = str(query.get("quote") or "").strip().upper()
        date_ymd = str(query.get("date") or "").strip()[:10]
        as_of = query.get("as_of") or None
        if not base or not quote or not date_ymd:
            return 400, {"ok": False, "error": "MISSING_FX_QUERY"}
        if base == quote:
            return 200, {
                "ok": True,
                "base_currency": base,
                "quote_currency": quote,
                "effective_date": date_ymd,
                "rate": "1.0000",
                "spread_bps": 0,
                "effective_rate_after_spread": "1.0000",
            }
        conn = self.db.connect()
        try:
            sql = "SELECT effective_date, rate, spread_bps FROM fx_rates WHERE base_currency = ? AND quote_currency = ? AND effective_date <= ?"
            params: list = [base, quote, date_ymd]
            if as_of:
                sql += " AND recorded_at <= ?"
                params.append(as_of)
            sql += " ORDER BY effective_date DESC, seq DESC LIMIT 1"
            row = conn.execute(sql, params).fetchone()
            if not row:
                return 404, {"ok": False, "error": "FX_QUOTE_NOT_FOUND"}
            mid = Decimal(str(row["rate"]))
            bps = int(row["spread_bps"])
            eff = (mid * (Decimal("1") - (Decimal(bps) / Decimal("10000")))).quantize(Decimal("0.0001"))
            return 200, {
                "ok": True,
                "base_currency": base,
                "quote_currency": quote,
                "effective_date": row["effective_date"],
                "rate": f"{mid:.4f}",
                "spread_bps": bps,
                "effective_rate_after_spread": f"{eff:.4f}",
            }
        finally:
            conn.close()

    def transfer_store(self, store_id: str, p: dict) -> tuple[int, dict]:
        tid = str(p.get("transfer_id") or "").strip()
        new_merch = str(p.get("new_merchant_id") or "").strip()
        mode = str(p.get("transfer_mode") or "").strip().upper()
        eff_from = str(p.get("effective_from") or "").strip()
        rec_at = str(p.get("recorded_at") or eff_from).strip()
        if not tid or not new_merch or mode not in ("CLEAN_CUTOFF", "ASSUME_LIABILITIES") or not eff_from:
            return 400, {"ok": False, "error": "INVALID_STORE_TRANSFER"}

        with self.db.transaction(immediate=True) as conn:
            dup = conn.execute("SELECT new_merchant_id, transfer_mode FROM store_transfers WHERE transfer_id = ?", (tid,)).fetchone()
            if dup:
                return 200, {
                    "ok": True,
                    "duplicate": True,
                    "transfer_id": tid,
                    "store_id": store_id,
                    "new_merchant_id": dup["new_merchant_id"],
                    "transfer_mode": dup["transfer_mode"],
                }

            s_node = self._get_org_node(conn, store_id, biz_at=eff_from, as_of=rec_at)
            nm_node = self._get_org_node(conn, new_merch, biz_at=eff_from, as_of=rec_at)
            if not s_node or s_node["node_type"] != "STORE" or not nm_node or nm_node["node_type"] != "MERCHANT":
                return 400, {"ok": False, "error": "STORE_OR_NEW_MERCHANT_INVALID"}
            old_merch = str(s_node["parent_id"])
            new_agent = str(nm_node["parent_id"])

            conn.execute(
                """
                INSERT INTO org_changes(change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json)
                VALUES (?, ?, 'STORE', ?, ?, ?, ?, ?)
                """,
                (f"ORG_TRF_{tid}", store_id, new_merch, s_node["country"], eff_from, rec_at, json.dumps({"transfer_id": tid})),
            )
            conn.execute(
                """
                INSERT INTO store_transfers(transfer_id, store_id, old_merchant_id, new_merchant_id, new_agent_id, transfer_mode, effective_from, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (tid, store_id, old_merch, new_merch, new_agent, mode, eff_from, rec_at),
            )

            check_stage_fault("FAIL_MID_TRANSFER")

            # ASSUME_LIABILITIES：将该门店尚未释放（PENDING）的在途订单商家权益通过清算过渡科目无损过户给新商家
            if mode == "ASSUME_LIABILITIES" and old_merch != new_merch:
                pend_ords = conn.execute(
                    "SELECT * FROM orders WHERE store_id = ? AND funds_stage = 'PENDING'",
                    (store_id,),
                ).fetchall()
                for po in pend_ords:
                    oid = str(po["order_id"])
                    dec = int(po["currency_decimals"])
                    ccy = str(po["settlement_currency"])
                    # 计算当前挂在非 new_merch 名下的该单商家净额
                    m_rows = conn.execute(
                        "SELECT merchant_id, merchant_delta FROM ledger_entries WHERE order_id = ?",
                        (oid,),
                    ).fetchall()
                    by_m: dict[str, Decimal] = {}
                    for mr in m_rows:
                        if mr["merchant_id"]:
                            by_m[str(mr["merchant_id"])] = by_m.get(str(mr["merchant_id"]), Decimal("0")) + Decimal(str(mr["merchant_delta"]))
                    for prev_m, bal_m in by_m.items():
                        if prev_m == new_merch or bal_m == Decimal("0"):
                            continue
                        z = fmt_ccy(Decimal("0"), dec)
                        # 成对清算过户分录：每行严格满足 sum(5 legs) == 0 == customer_cash_delta，平台净和为 0
                        self._insert_ledger_entry(
                            conn,
                            ref_key=f"TRF_OUT:{tid}:{oid}:{prev_m}",
                            order_id=oid,
                            entry_type="STORE_TRANSFER_OUT",
                            country=po["country"],
                            natural_period=eff_from[:7],
                            currency=ccy,
                            decimals=dec,
                            store_id=store_id,
                            merchant_id=prev_m,
                            agent_id=po["agent_id_occ"],
                            rider_id=None,
                            merchant_delta=fmt_ccy(-bal_m, dec),
                            platform_delta=fmt_ccy(bal_m, dec),
                            agent_delta=z,
                            rider_delta=z,
                            tax_delta=z,
                            customer_cash_delta=z,
                            occurred_at=eff_from,
                            recorded_at=rec_at,
                            explanation=f"Store {store_id} transfer ({mode}) out from {prev_m}",
                        )
                        self._insert_ledger_entry(
                            conn,
                            ref_key=f"TRF_IN:{tid}:{oid}:{new_merch}",
                            order_id=oid,
                            entry_type="STORE_TRANSFER_IN",
                            country=po["country"],
                            natural_period=eff_from[:7],
                            currency=ccy,
                            decimals=dec,
                            store_id=store_id,
                            merchant_id=new_merch,
                            agent_id=new_agent,
                            rider_id=None,
                            merchant_delta=fmt_ccy(bal_m, dec),
                            platform_delta=fmt_ccy(-bal_m, dec),
                            agent_delta=z,
                            rider_delta=z,
                            tax_delta=z,
                            customer_cash_delta=z,
                            occurred_at=eff_from,
                            recorded_at=rec_at,
                            explanation=f"Store {store_id} transfer ({mode}) in to {new_merch}",
                        )
                    conn.execute(
                        "UPDATE orders SET beneficiary_merchant_id = ?, beneficiary_agent_id = ? WHERE order_id = ?",
                        (new_merch, new_agent, oid),
                    )

        return 200, {
            "ok": True,
            "transfer_id": tid,
            "store_id": store_id,
            "new_merchant_id": new_merch,
            "transfer_mode": mode,
        }

    def request_withdrawal(self, p: dict) -> tuple[int, dict]:
        wid = str(p.get("withdrawal_id") or "").strip()
        entity_id = str(p.get("entity_id") or p.get("merchant_id") or "").strip()
        ccy = str(p.get("currency") or "EUR").strip().upper()
        payout_ccy = str(p.get("payout_currency") or ccy).strip().upper()
        req_at = str(p.get("requested_at") or "").strip()
        rec_at = str(p.get("recorded_at") or req_at).strip()
        if not wid or not entity_id or not req_at:
            return 400, {"ok": False, "error": "INVALID_WITHDRAWAL_REQUEST"}
        try:
            amt = parse_dec(p.get("amount"), "amount")
        except CalcValidationError as e:
            return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}
        if amt <= Decimal("0"):
            return 400, {"ok": False, "error": "NON_POSITIVE_WITHDRAWAL"}
        phash = _payload_hash(p, ignore_keys={"recorded_at"})

        with self.db.transaction(immediate=True) as conn:
            dup = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
            if dup:
                if dup["payload_hash"] != phash:
                    return 409, {"ok": False, "error": "WITHDRAWAL_IDEMPOTENCY_CONFLICT"}
                return 200, {
                    "ok": True,
                    "withdrawal_id": wid,
                    "duplicate": True,
                    "status": dup["status"],
                    "amount": dup["amount"],
                    "currency": dup["currency"],
                    "payout_currency": dup["payout_currency"],
                    "payout_amount": dup["payout_amount"],
                }

            # 判定主体类型（商家 / 代理 / 骑手）
            org_n = self._get_org_node(conn, entity_id, biz_at=req_at, as_of=rec_at)
            if org_n:
                etype = str(org_n["node_type"])
            elif self._get_rider_at(conn, entity_id, biz_at=req_at, as_of=rec_at):
                etype = "RIDER"
            else:
                etype = "MERCHANT"

            dec, state = self._compute_account_state(conn, entity_id, ccy)
            amt_q = r_ccy(amt, dec)
            if state["debt_balance"] > Decimal("0"):
                return 409, {"ok": False, "error": "OUTSTANDING_DEBT_BLOCKS_WITHDRAWAL"}
            if amt_q > state["available_balance"]:
                return 409, {"ok": False, "error": "INSUFFICIENT_AVAILABLE_BALANCE"}

            payout_dec = self._currency_decimals(conn, payout_ccy)
            if payout_ccy == ccy:
                eff_rate = Decimal("1.0000")
                payout_amt = amt_q
            else:
                fx_row = conn.execute(
                    """
                    SELECT rate, spread_bps FROM fx_rates
                    WHERE base_currency = ? AND quote_currency = ? AND effective_date <= ? AND recorded_at <= ?
                    ORDER BY effective_date DESC, seq DESC LIMIT 1
                    """,
                    (ccy, payout_ccy, req_at[:10], rec_at),
                ).fetchone()
                if not fx_row:
                    return 400, {"ok": False, "error": f"MISSING_FX_RATE:{ccy}->{payout_ccy}"}
                mid = Decimal(str(fx_row["rate"]))
                bps = int(fx_row["spread_bps"])
                eff_rate = mid * (Decimal("1") - (Decimal(bps) / Decimal("10000")))
                payout_amt = r_ccy(amt_q * eff_rate, payout_dec)

            conn.execute(
                """
                INSERT INTO withdrawals(
                    withdrawal_id, entity_id, entity_type, amount, currency, currency_decimals,
                    payout_currency, payout_decimals, payout_amount, fx_rate_after_spread,
                    status, payload_hash, requested_at, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?)
                """,
                (
                    wid,
                    entity_id,
                    etype,
                    fmt_ccy(amt_q, dec),
                    ccy,
                    dec,
                    payout_ccy,
                    payout_dec,
                    fmt_ccy(payout_amt, payout_dec),
                    f"{eff_rate:.4f}",
                    phash,
                    req_at,
                    rec_at,
                ),
            )

            # 检查是否有早于提现单乱序到达的 UNMATCHED 银行回单可立即自动核销！
            unmatched_stmts = conn.execute(
                "SELECT * FROM bank_statements WHERE entity_id = ? AND currency = ? AND status = 'UNMATCHED' ORDER BY seq ASC",
                (entity_id, payout_ccy),
            ).fetchall()
            for st_row in unmatched_stmts:
                req_wids = json.loads(st_row["requested_wids_json"]) if st_row["requested_wids_json"] else None
                eff_rec = max(str(st_row["recorded_at"]), rec_at)
                status_res, matched_ids = self._try_match_statement_in_tx(
                    conn,
                    entity_id=entity_id,
                    stmt_ccy=payout_ccy,
                    paid_amount=Decimal(str(st_row["paid_amount"])),
                    bank_fee=Decimal(str(st_row["bank_fee"])),
                    paid_at=str(st_row["paid_at"]),
                    recorded_at=eff_rec,
                    requested_wids=req_wids,
                )
                if status_res != "UNMATCHED":
                    conn.execute(
                        "UPDATE bank_statements SET status = ?, matched_wids_json = ?, matched_recorded_at = ? WHERE bank_txn_id = ?",
                        (status_res, json.dumps(matched_ids), eff_rec, st_row["bank_txn_id"]),
                    )

            cur_wd = conn.execute("SELECT status, payout_amount FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()

        return 200, {
            "ok": True,
            "withdrawal_id": wid,
            "duplicate": False,
            "status": cur_wd["status"],
            "amount": fmt_ccy(amt_q, dec),
            "currency": ccy,
            "payout_currency": payout_ccy,
            "payout_amount": cur_wd["payout_amount"],
        }

    def _try_match_statement_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        entity_id: str,
        stmt_ccy: str,
        paid_amount: Decimal,
        bank_fee: Decimal,
        paid_at: str,
        recorded_at: str,
        requested_wids: list[str] | None,
    ) -> tuple[str, list[str]]:
        payout_dec = self._currency_decimals(conn, stmt_ccy)
        gross_wire = r_ccy(paid_amount + bank_fee, payout_dec)

        if requested_wids:
            wrows = []
            for wid in requested_wids:
                wr = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
                if not wr:
                    # 存在尚未到达的乱序提现单，继续挂起等待补偿
                    return "UNMATCHED", []
                wrows.append(wr)
            if any(
                str(wr["entity_id"]) != entity_id
                or str(wr["payout_currency"]).upper() != stmt_ccy.upper()
                or str(wr["status"]) != "PENDING"
                for wr in wrows
            ):
                return "MISMATCH", []
            expected_sum = r_ccy(sum((Decimal(str(wr["payout_amount"])) for wr in wrows), Decimal("0")), payout_dec)
            if expected_sum != gross_wire:
                return "MISMATCH", []
            for wr in wrows:
                conn.execute(
                    "UPDATE withdrawals SET status = 'RECONCILED', reconciled_at = ?, reconciled_recorded_at = ? WHERE withdrawal_id = ?",
                    (paid_at, recorded_at, wr["withdrawal_id"]),
                )
            return "MATCHED", list(requested_wids)

        # 未指定 withdrawal_ids：在同主体同打款币种 PENDING 提现单中执行确定性子集和搜索
        pend_rows = conn.execute(
            """
            SELECT withdrawal_id, payout_amount FROM withdrawals
            WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
            ORDER BY requested_at ASC, withdrawal_id ASC
            """,
            (entity_id, stmt_ccy.upper()),
        ).fetchall()
        cands = [(str(r["withdrawal_id"]), Decimal(str(r["payout_amount"]))) for r in pend_rows]
        hit = find_subset_sum_withdrawals(cands, gross_wire)
        if not hit:
            return "UNMATCHED", []
        for wid in hit:
            conn.execute(
                "UPDATE withdrawals SET status = 'RECONCILED', reconciled_at = ?, reconciled_recorded_at = ? WHERE withdrawal_id = ?",
                (paid_at, recorded_at, wid),
            )
        return "MATCHED", hit

    def reconcile_bank_statements(self, p: dict) -> tuple[int, dict]:
        batch_id = str(p.get("batch_id") or "").strip()
        atomic = bool(p.get("atomic", True))
        rec_at = str(p.get("recorded_at") or "2026-01-01T00:00:00Z").strip()
        stmts = p.get("statements")
        if not batch_id or not isinstance(stmts, list):
            return 400, {"ok": False, "error": "INVALID_BANK_BATCH"}

        def _process_one(conn: sqlite3.Connection, item: dict) -> dict:
            btx_id = str(item.get("bank_txn_id") or "").strip()
            ent_id = str(item.get("entity_id") or item.get("merchant_id") or "").strip()
            ccy = str(item.get("currency") or "EUR").strip().upper()
            paid_at = str(item.get("paid_at") or rec_at).strip()
            if not btx_id or not ent_id:
                raise CalcValidationError("缺少 bank_txn_id 或 entity_id")
            paid_amt = parse_dec(item.get("paid_amount"), "paid_amount")
            fee_amt = parse_dec(item.get("bank_fee", "0"), "bank_fee")
            if paid_amt <= Decimal("0") or fee_amt < Decimal("0"):
                raise CalcValidationError("银行回单实付金额必须大于 0 且手续费不可为负")

            exist = conn.execute("SELECT status, matched_wids_json FROM bank_statements WHERE bank_txn_id = ?", (btx_id,)).fetchone()
            if exist:
                return {
                    "bank_txn_id": btx_id,
                    "duplicate": True,
                    "status": exist["status"],
                    "matched_withdrawal_ids": json.loads(exist["matched_wids_json"] or "[]"),
                }

            raw_wids = item.get("withdrawal_ids")
            req_wids = [str(x) for x in raw_wids] if raw_wids else None
            st_code, matched_ids = self._try_match_statement_in_tx(
                conn,
                entity_id=ent_id,
                stmt_ccy=ccy,
                paid_amount=paid_amt,
                bank_fee=fee_amt,
                paid_at=paid_at,
                recorded_at=rec_at,
                requested_wids=req_wids,
            )
            dec = self._currency_decimals(conn, ccy)
            conn.execute(
                """
                INSERT INTO bank_statements(
                    bank_txn_id, batch_id, entity_id, currency, paid_amount, bank_fee,
                    paid_at, requested_wids_json, matched_wids_json, status, recorded_at, matched_recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    btx_id,
                    batch_id,
                    ent_id,
                    ccy,
                    fmt_ccy(paid_amt, dec),
                    fmt_ccy(fee_amt, dec),
                    paid_at,
                    json.dumps(req_wids) if req_wids is not None else None,
                    json.dumps(matched_ids),
                    st_code,
                    rec_at,
                    rec_at if st_code != "UNMATCHED" else None,
                ),
            )
            check_stage_fault("FAIL_MID_RECONCILIATION")
            return {
                "bank_txn_id": btx_id,
                "status": st_code,
                "matched_withdrawal_ids": matched_ids,
            }

        results = []
        if atomic:
            try:
                with self.db.transaction(immediate=True) as conn:
                    for item in stmts:
                        results.append(_process_one(conn, item))
            except CalcValidationError as e:
                return 400, {"ok": False, "error": "ATOMIC_BATCH_ROLLED_BACK", "detail": str(e)}
        else:
            for item in stmts:
                try:
                    with self.db.transaction(immediate=True) as conn:
                        results.append(_process_one(conn, item))
                except CalcValidationError as e:
                    results.append({
                        "bank_txn_id": str(item.get("bank_txn_id") or ""),
                        "status": "ERROR",
                        "detail": str(e),
                        "matched_withdrawal_ids": [],
                    })

        return 200, {"ok": True, "batch_id": batch_id, "results": results}

    def handle_bank_return(self, p: dict) -> tuple[int, dict]:
        ret_id = str(p.get("return_id") or "").strip()
        wid = str(p.get("withdrawal_id") or "").strip()
        reason = str(p.get("reason") or "BANK_RETURN")
        ret_at = str(p.get("returned_at") or "").strip()
        rec_at = str(p.get("recorded_at") or ret_at).strip()
        if not ret_id or not wid or not ret_at:
            return 400, {"ok": False, "error": "INVALID_BANK_RETURN"}
        try:
            fee = parse_dec(p.get("return_fee", "0"), "return_fee")
        except CalcValidationError as e:
            return 400, {"ok": False, "error": "INVALID_RETURN_FEE", "detail": str(e)}
        if fee < Decimal("0"):
            return 400, {"ok": False, "error": "NEGATIVE_RETURN_FEE"}

        with self.db.transaction(immediate=True) as conn:
            wrow = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
            if not wrow:
                return 404, {"ok": False, "error": "WITHDRAWAL_NOT_FOUND"}
            dec = int(wrow["currency_decimals"])
            fee_q = r_ccy(fee, dec)
            if str(wrow["status"]) == "RETURNED":
                if str(wrow["return_id"]) == ret_id:
                    return 200, {
                        "ok": True,
                        "duplicate": True,
                        "return_id": ret_id,
                        "withdrawal_id": wid,
                        "status": "RETURNED",
                        "return_fee": wrow["return_fee"],
                    }
                return 409, {"ok": False, "error": "WITHDRAWAL_ALREADY_RETURNED"}

            conn.execute(
                """
                UPDATE withdrawals
                SET status = 'RETURNED', returned_at = ?, returned_recorded_at = ?, return_id = ?, return_fee = ?
                WHERE withdrawal_id = ?
                """,
                (ret_at, rec_at, ret_id, fmt_ccy(fee_q, dec), wid),
            )

            check_stage_fault("FAIL_MID_BANK_RETURN")

            if fee_q > Decimal("0"):
                ent_id = str(wrow["entity_id"])
                etype = str(wrow["entity_type"])
                ccy = str(wrow["currency"])
                org_n = self._get_org_node(conn, ent_id, biz_at=ret_at, as_of=rec_at)
                if org_n:
                    country = str(org_n["country"])
                else:
                    r_n = self._get_rider_at(conn, ent_id, biz_at=ret_at, as_of=rec_at)
                    country = str(r_n["country"]) if r_n else "DE"

                z = fmt_ccy(Decimal("0"), dec)
                neg_fee = fmt_ccy(-fee_q, dec)
                m_delta = neg_fee if etype == "MERCHANT" else z
                a_delta = neg_fee if etype == "AGENT" else z
                r_delta = neg_fee if etype == "RIDER" else z
                p_delta = neg_fee if etype == "HQ" else z

                self._insert_ledger_entry(
                    conn,
                    ref_key=f"BANK_RETURN:{ret_id}",
                    order_id=None,
                    entry_type="BANK_RETURN_FEE",
                    country=country,
                    natural_period=ret_at[:7],
                    currency=ccy,
                    decimals=dec,
                    store_id=None,
                    merchant_id=ent_id if etype == "MERCHANT" else None,
                    agent_id=ent_id if etype == "AGENT" else None,
                    rider_id=ent_id if etype == "RIDER" else None,
                    merchant_delta=m_delta,
                    platform_delta=p_delta,
                    agent_delta=a_delta,
                    rider_delta=r_delta,
                    tax_delta=z,
                    customer_cash_delta=neg_fee,
                    occurred_at=ret_at,
                    recorded_at=rec_at,
                    explanation=f"Bank wire return fee ({reason})",
                )

        return 200, {
            "ok": True,
            "return_id": ret_id,
            "withdrawal_id": wid,
            "status": "RETURNED",
            "return_fee": fmt_ccy(fee_q, dec),
        }

    def close_period(self, p: dict) -> tuple[int, dict]:
        country = str(p.get("country") or "").strip().upper()
        period = str(p.get("period") or "").strip()
        closed_at = str(p.get("closed_at") or "").strip()
        if not country or len(period) != 7 or not closed_at:
            return 400, {"ok": False, "error": "INVALID_PERIOD_CLOSE"}

        with self.db.transaction(immediate=True) as conn:
            exist = conn.execute(
                "SELECT entry_count FROM closed_periods WHERE country = ? AND period = ?",
                (country, period),
            ).fetchone()
            if exist:
                return 200, {
                    "ok": True,
                    "duplicate": True,
                    "country": country,
                    "period": period,
                    "closed": True,
                    "entry_count": int(exist["entry_count"]),
                }

            rows = conn.execute(
                """
                SELECT merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta
                FROM ledger_entries WHERE country = ? AND period = ?
                """,
                (country, period),
            ).fetchall()
            for r in rows:
                s5 = (
                    Decimal(str(r["merchant_delta"]))
                    + Decimal(str(r["platform_delta"]))
                    + Decimal(str(r["agent_delta"]))
                    + Decimal(str(r["rider_delta"]))
                    + Decimal(str(r["tax_delta"]))
                )
                if s5 != Decimal(str(r["customer_cash_delta"])):
                    return 409, {"ok": False, "error": "LEDGER_IMBALANCE_BLOCKS_CLOSE"}

            conn.execute(
                "INSERT INTO closed_periods(country, period, closed_at, entry_count) VALUES (?, ?, ?, ?)",
                (country, period, closed_at, len(rows)),
            )
        return 200, {"ok": True, "country": country, "period": period, "closed": True, "entry_count": len(rows)}

    def get_periods_status(self, query: dict[str, str]) -> tuple[int, dict]:
        country = str(query.get("country") or "").strip().upper()
        as_of = query.get("as_of") or None
        if not country:
            return 400, {"ok": False, "error": "MISSING_COUNTRY"}
        conn = self.db.connect()
        try:
            le_sql = "SELECT period, COUNT(*) AS c FROM ledger_entries WHERE country = ?"
            le_params: list = [country]
            if as_of:
                le_sql += " AND recorded_at <= ?"
                le_params.append(as_of)
            le_sql += " GROUP BY period"
            counts = {str(r["period"]): int(r["c"]) for r in conn.execute(le_sql, le_params).fetchall()}

            cp_sql = "SELECT period, closed_at FROM closed_periods WHERE country = ?"
            cp_params: list = [country]
            if as_of:
                cp_sql += " AND closed_at <= ?"
                cp_params.append(as_of)
            closed_map = {str(r["period"]): str(r["closed_at"]) for r in conn.execute(cp_sql, cp_params).fetchall()}

            all_p = sorted(set(counts.keys()) | set(closed_map.keys()))
            out = [
                {
                    "period": per,
                    "closed": per in closed_map,
                    "closed_at": closed_map.get(per),
                    "entry_count": counts.get(per, 0),
                }
                for per in all_p
            ]
            return 200, {"ok": True, "country": country, "periods": out}
        finally:
            conn.close()

    def recalculate_rebates(self, p: dict) -> tuple[int, dict]:
        recalc_id = str(p.get("recalc_id") or "").strip()
        country = str(p.get("country") or "").strip().upper()
        year_raw = p.get("year")
        recalc_at = str(p.get("recalculated_at") or "").strip()
        if not recalc_id or not country or year_raw is None or not recalc_at:
            return 400, {"ok": False, "error": "INVALID_REBATE_RECALC"}
        year = int(year_raw)
        year_prefix = f"{year:04d}-"
        year_end_iso = f"{year:04d}-12-31T23:59:59Z"

        with self.db.transaction(immediate=True) as conn:
            dup = conn.execute(
                "SELECT resolved_period, adjustments_json FROM rebate_recalculations WHERE recalc_id = ?",
                (recalc_id,),
            ).fetchone()
            if dup:
                return 200, {
                    "ok": True,
                    "duplicate": True,
                    "recalc_id": recalc_id,
                    "resolved_period": dup["resolved_period"],
                    "adjustments": json.loads(dup["adjustments_json"]),
                }

            resolved_period = self._resolve_open_period(conn, country, recalc_at[:7], recalc_at)

            ord_rows = conn.execute(
                """
                SELECT * FROM orders
                WHERE country = ? AND substr(ordered_at, 1, 5) = ?
                  AND status IN ('COMPLETED', 'CANCELLED')
                  AND settled_recorded_at <= ?
                ORDER BY ordered_at ASC, order_id ASC
                """,
                (country, year_prefix, recalc_at),
            ).fetchall()

            # 按最终责任归属商家（ASSUME_LIABILITIES 归新商家，CLEAN_CUTOFF 归原发生商家）分月统计净 GMV 与原单已扣净佣金
            by_merch: dict[str, dict] = {}
            for r in ord_rows:
                eff_cutoff = min(year_end_iso, recalc_at)
                owner_m, owner_a = self._resolve_store_liability_owner(conn, r, eff_cutoff, as_of=recalc_at)
                mg = by_merch.setdefault(owner_m, {
                    "agent_id": owner_a,
                    "currency": str(r["settlement_currency"]),
                    "decimals": int(r["currency_decimals"]),
                    "store_sample": str(r["store_id"]),
                    "monthly_gmv": {},
                    "monthly_sample_at": {},
                    "booked_plat_comm": Decimal("0"),
                    "booked_agent_comm": Decimal("0"),
                })
                ym = str(r["ordered_at"])[:7]
                mg["monthly_sample_at"].setdefault(ym, str(r["ordered_at"]))
                detail = self._ensure_legacy_order_detail_upgraded(conn, r)
                if str(r["status"]) == "COMPLETED":
                    summ = detail["settled_summary"]
                    orig_gmv = Decimal(str(summ.get("effective_ex_tax_gmv") or "0"))
                    orig_pc = Decimal(str(summ.get("plat_comm") or "0"))
                    orig_ac = Decimal(str(summ.get("agent_comm") or "0"))
                    rev_ex = sum((Decimal(str(ln.get("rev_ex_tax_cum") or "0")) for ln in detail.get("lines") or []), Decimal("0"))
                    rev_pc = sum((Decimal(str(ln.get("rev_plat_comm_cum") or "0")) for ln in detail.get("lines") or []), Decimal("0"))
                    rev_ac = sum((Decimal(str(ln.get("rev_agent_comm_cum") or "0")) for ln in detail.get("lines") or []), Decimal("0"))
                    net_ord_gmv = max(Decimal("0"), orig_gmv - rev_ex)
                    mg["monthly_gmv"][ym] = mg["monthly_gmv"].get(ym, Decimal("0")) + net_ord_gmv
                    mg["booked_plat_comm"] += (orig_pc - rev_pc)
                    mg["booked_agent_comm"] += (orig_ac - rev_ac)
                elif str(r["status"]) == "CANCELLED":
                    cgmv = Decimal(str(detail.get("cancelled_effective_gmv") or "0"))
                    mg["monthly_gmv"][ym] = mg["monthly_gmv"].get(ym, Decimal("0")) + cgmv
                    mg["booked_plat_comm"] += Decimal(str(detail.get("cancelled_plat_comm") or "0"))
                    mg["booked_agent_comm"] += Decimal(str(detail.get("cancelled_agent_comm") or "0"))

            adjustments_out = []
            for mid in sorted(by_merch.keys()):
                mg = by_merch[mid]
                dec = mg["decimals"]
                ccy = mg["currency"]
                annual_gmv = sum(mg["monthly_gmv"].values(), Decimal("0"))

                # 使用截至 recalculated_at 最新已发布的规则与最新专属协议重算各月累进佣金
                target_year_pc = Decimal("0")
                target_year_ac = Decimal("0")
                latest_rule = None
                for ym, m_gmv in sorted(mg["monthly_gmv"].items()):
                    sample_at = mg["monthly_sample_at"][ym]
                    rule = self._find_active_rule(conn, country, sample_at, as_of=recalc_at)
                    if not rule:
                        continue
                    latest_rule = rule
                    ctr = self._resolve_contract_override(conn, mg["store_sample"], mid, sample_at, as_of=recalc_at)
                    tiers = ctr["commission_tiers"] if ctr else rule["commission_tiers"]
                    mpc, mac = compute_progressive_commission(Decimal("0"), m_gmv, tiers, dec, progressive=True)
                    target_year_pc += mpc
                    target_year_ac += mac

                if not latest_rule:
                    latest_rule = self._find_active_rule(conn, country, f"{year:04d}-12-01T00:00:00Z", as_of=recalc_at)
                if not latest_rule:
                    continue

                # 计算全年达标返点（取满足 min_annual_gmv <= annual_gmv 的最高返点率，平台出资返给商家）
                rebate_rate = Decimal("0")
                for rt in (latest_rule.get("annual_rebate_tiers") or []):
                    min_a = parse_dec(rt.get("min_annual_gmv", "0"), "min_annual_gmv")
                    r_rate = parse_dec(rt.get("rebate_rate", "0"), "rebate_rate")
                    if annual_gmv >= min_a and r_rate >= rebate_rate:
                        rebate_rate = r_rate
                annual_rebate_amt = r_ccy(annual_gmv * rebate_rate, dec)

                # 目标平台净应收 = 目标全年佣金 - 全年返点；目标代理净应收 = 目标全年代理佣金
                desired_plat = r_ccy(target_year_pc - annual_rebate_amt, dec)
                desired_agent = r_ccy(target_year_ac, dec)

                # 读取该年度此前已入账的月度阶梯回补（BRACKET_TRUEUP）与前次年度追溯重算（ADJUSTMENT）
                prior_trueups = conn.execute(
                    """
                    SELECT platform_delta, agent_delta FROM ledger_entries
                    WHERE country = ? AND merchant_id = ? AND recorded_at <= ?
                      AND (
                        (entry_type = 'BRACKET_TRUEUP' AND explanation LIKE ?)
                        OR (entry_type = 'ADJUSTMENT' AND explanation LIKE ?)
                      )
                    """,
                    (country, mid, recalc_at, f"%[MONTH:{year_prefix}%", f"%[YEAR:{year}]%"),
                ).fetchall()
                prior_p_adj = sum((Decimal(str(x["platform_delta"])) for x in prior_trueups), Decimal("0"))
                prior_a_adj = sum((Decimal(str(x["agent_delta"])) for x in prior_trueups), Decimal("0"))

                current_plat = r_ccy(mg["booked_plat_comm"] + prior_p_adj, dec)
                current_agent = r_ccy(mg["booked_agent_comm"] + prior_a_adj, dec)

                delta_p = r_ccy(desired_plat - current_plat, dec)
                delta_a = r_ccy(desired_agent - current_agent, dec)
                delta_m = r_ccy(-(delta_p + delta_a), dec)

                if delta_m == Decimal("0") and delta_p == Decimal("0") and delta_a == Decimal("0"):
                    continue

                check_stage_fault("FAIL_MID_REBATE_RECALC")

                z = fmt_ccy(Decimal("0"), dec)
                actual_p = self._insert_ledger_entry(
                    conn,
                    ref_key=f"REBATE_RECALC:{recalc_id}:{mid}",
                    order_id=None,
                    entry_type="ADJUSTMENT",
                    country=country,
                    natural_period=resolved_period,
                    currency=ccy,
                    decimals=dec,
                    store_id=None,
                    merchant_id=mid,
                    agent_id=mg["agent_id"],
                    rider_id=None,
                    merchant_delta=fmt_ccy(delta_m, dec),
                    platform_delta=fmt_ccy(delta_p, dec),
                    agent_delta=fmt_ccy(delta_a, dec),
                    rider_delta=z,
                    tax_delta=z,
                    customer_cash_delta=z,
                    occurred_at=recalc_at,
                    recorded_at=recalc_at,
                    explanation=f"Annual rebate & progressive commission recalculation [YEAR:{year}]",
                    rule_id=latest_rule["rule_id"],
                )
                resolved_period = actual_p
                adjustments_out.append({
                    "merchant_id": mid,
                    "currency": ccy,
                    "delta_merchant_net": fmt_ccy(delta_m, dec),
                    "delta_platform_net": fmt_ccy(delta_p, dec),
                    "delta_agent_net": fmt_ccy(delta_a, dec),
                })

            conn.execute(
                """
                INSERT INTO rebate_recalculations(recalc_id, country, year, resolved_period, adjustments_json, recalculated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (recalc_id, country, year, resolved_period, json.dumps(adjustments_out, ensure_ascii=False), recalc_at),
            )

        return 200, {
            "ok": True,
            "recalc_id": recalc_id,
            "resolved_period": resolved_period,
            "adjustments": adjustments_out,
        }

    def get_audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of") or None
        actor = get_actor_id()
        if actor != "HQ":
            return 403, {"ok": False, "error": "FORBIDDEN_HQ_ONLY"}

        conn = self.db.connect()
        try:
            # 1) 订单列表
            o_sql = "SELECT * FROM orders"
            o_params: list = []
            if as_of:
                o_sql += " WHERE create_recorded_at <= ?"
                o_params.append(as_of)
            o_sql += " ORDER BY ordered_at ASC, order_id ASC"
            orders_out = []
            for r in conn.execute(o_sql, o_params).fetchall():
                if as_of and (not r["settled_recorded_at"] or str(r["settled_recorded_at"]) > as_of):
                    st_v, fs_v = "CREATED", "UNSETTLED"
                else:
                    st_v = str(r["status"])
                    if st_v == "CANCELLED" and str(r["funds_stage"]) == "VOID":
                        fs_v = "VOID"
                    elif r["released_recorded_at"] and (not as_of or str(r["released_recorded_at"]) <= as_of):
                        fs_v = "RELEASED"
                    else:
                        fs_v = "PENDING"
                orders_out.append({
                    "order_id": r["order_id"],
                    "country": r["country"],
                    "store_id": r["store_id"],
                    "status": st_v,
                    "funds_stage": fs_v,
                    "settlement_currency": r["settlement_currency"],
                })

            # 2) 总账分录列表
            l_sql = "SELECT * FROM ledger_entries"
            l_params: list = []
            if as_of:
                l_sql += " WHERE recorded_at <= ?"
                l_params.append(as_of)
            l_sql += " ORDER BY seq ASC"
            ledger_out = [
                {
                    "entry_id": r["entry_id"],
                    "order_id": r["order_id"],
                    "entry_type": r["entry_type"],
                    "country": r["country"],
                    "period": r["period"],
                    "currency": r["currency"],
                    "merchant_id": r["merchant_id"],
                    "agent_id": r["agent_id"],
                    "rider_id": r["rider_id"],
                    "merchant_delta": r["merchant_delta"],
                    "platform_delta": r["platform_delta"],
                    "agent_delta": r["agent_delta"],
                    "rider_delta": r["rider_delta"],
                    "tax_delta": r["tax_delta"],
                    "customer_cash_delta": r["customer_cash_delta"],
                    "occurred_at": r["occurred_at"],
                    "recorded_at": r["recorded_at"],
                }
                for r in conn.execute(l_sql, l_params).fetchall()
            ]

            # 3) 活跃主体账户快照
            entity_ccy_pairs: set[tuple[str, str]] = set()
            for le in ledger_out:
                ccy = le["currency"]
                for k in ("merchant_id", "agent_id", "rider_id"):
                    if le.get(k):
                        entity_ccy_pairs.add((str(le[k]), ccy))
            if self._has_table(conn, "disputes"):
                for dr in conn.execute("SELECT merchant_id, currency, open_recorded_at FROM disputes").fetchall():
                    if not as_of or str(dr["open_recorded_at"]) <= as_of:
                        entity_ccy_pairs.add((str(dr["merchant_id"]), str(dr["currency"])))
            if self._has_table(conn, "withdrawals"):
                for wr in conn.execute("SELECT entity_id, currency, recorded_at FROM withdrawals").fetchall():
                    if not as_of or str(wr["recorded_at"]) <= as_of:
                        entity_ccy_pairs.add((str(wr["entity_id"]), str(wr["currency"])))

            accounts_out = []
            for eid, ccy in sorted(entity_ccy_pairs):
                dec, st = self._compute_account_state(conn, eid, ccy, as_of=as_of)
                accounts_out.append({
                    "entity_id": eid,
                    "currency": ccy,
                    **{k: fmt_ccy(v, dec) for k, v in st.items()},
                })

            # 4) 营销活动池快照
            campaigns_out = []
            if self._has_table(conn, "campaigns"):
                for cr in conn.execute("SELECT campaign_id FROM campaigns ORDER BY campaign_id ASC").fetchall():
                    code, c_obj = self.get_campaign(str(cr["campaign_id"]), {"as_of": as_of} if as_of else {})
                    if code == 200:
                        campaigns_out.append({
                            "campaign_id": c_obj["campaign_id"],
                            "currency": c_obj["currency"],
                            "budget_cap": c_obj["budget_cap"],
                            "budget_used": c_obj["budget_used"],
                            "budget_remaining": c_obj["budget_remaining"],
                        })

            # 5) 已封存会计期间
            closed_out = []
            if self._has_table(conn, "closed_periods"):
                cp_sql = "SELECT country, period, closed_at FROM closed_periods"
                cp_params: list = []
                if as_of:
                    cp_sql += " WHERE closed_at <= ?"
                    cp_params.append(as_of)
                cp_sql += " ORDER BY country ASC, period ASC"
                closed_out = [dict(r) for r in conn.execute(cp_sql, cp_params).fetchall()]

            # 6) 提现与银行水单
            withdrawals_out = []
            if self._has_table(conn, "withdrawals"):
                w_sql = "SELECT * FROM withdrawals"
                w_params: list = []
                if as_of:
                    w_sql += " WHERE recorded_at <= ?"
                    w_params.append(as_of)
                w_sql += " ORDER BY withdrawal_id ASC"
                for wr in conn.execute(w_sql, w_params).fetchall():
                    ret_rec = wr["returned_recorded_at"]
                    rec_rec = wr["reconciled_recorded_at"]
                    if ret_rec and (not as_of or str(ret_rec) <= as_of):
                        st_w = "RETURNED"
                    elif rec_rec and (not as_of or str(rec_rec) <= as_of):
                        st_w = "RECONCILED"
                    else:
                        st_w = "PENDING"
                    withdrawals_out.append({
                        "withdrawal_id": wr["withdrawal_id"],
                        "entity_id": wr["entity_id"],
                        "amount": wr["amount"],
                        "currency": wr["currency"],
                        "payout_currency": wr["payout_currency"],
                        "payout_amount": wr["payout_amount"],
                        "status": st_w,
                    })

            bank_out = []
            ooo_out = []
            if self._has_table(conn, "bank_statements"):
                b_sql = "SELECT * FROM bank_statements"
                b_params: list = []
                if as_of:
                    b_sql += " WHERE recorded_at <= ?"
                    b_params.append(as_of)
                b_sql += " ORDER BY seq ASC"
                for br in conn.execute(b_sql, b_params).fetchall():
                    m_rec = br["matched_recorded_at"]
                    st_b = str(br["status"]) if (m_rec and (not as_of or str(m_rec) <= as_of)) else "UNMATCHED"
                    bank_out.append({
                        "bank_txn_id": br["bank_txn_id"],
                        "entity_id": br["entity_id"],
                        "currency": br["currency"],
                        "paid_amount": br["paid_amount"],
                        "bank_fee": br["bank_fee"],
                        "status": st_b,
                    })
                    if st_b == "UNMATCHED":
                        ooo_out.append({"kind": "BANK_STATEMENT", "id": br["bank_txn_id"], "target_id": br["entity_id"]})

            # 7) 乱序待汇合事件池（早到的 complete/cancel + 早到的 refund + 早到的银行水单）
            ev_sql = "SELECT event_id, order_id, action, status, applied_recorded_at, recorded_at FROM order_lifecycle_events"
            for er in conn.execute(ev_sql).fetchall():
                if as_of and str(er["recorded_at"]) > as_of:
                    continue
                app_r = er["applied_recorded_at"]
                if er["status"] == "PENDING_CREATE" or (as_of and app_r and str(app_r) > as_of):
                    ooo_out.append({"kind": f"ORDER_{er['action']}", "id": er["event_id"], "target_id": er["order_id"]})

            if self._has_table(conn, "refunds"):
                for rr in conn.execute("SELECT refund_id, order_id, status, applied_recorded_at, recorded_at FROM refunds").fetchall():
                    if as_of and str(rr["recorded_at"]) > as_of:
                        continue
                    app_r = rr["applied_recorded_at"]
                    if rr["status"] == "PENDING_ORDER" or (as_of and (not app_r or str(app_r) > as_of)):
                        ooo_out.append({"kind": "REFUND", "id": rr["refund_id"], "target_id": rr["order_id"]})

            return 200, {
                "ok": True,
                "as_of": as_of,
                "orders": orders_out,
                "ledger_entries": ledger_out,
                "accounts": accounts_out,
                "campaigns": campaigns_out,
                "closed_periods": closed_out,
                "withdrawals": withdrawals_out,
                "bank_statements": bank_out,
                "pending_out_of_order": ooo_out,
            }
        finally:
            conn.close()
