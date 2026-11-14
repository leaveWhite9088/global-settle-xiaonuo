# -*- coding: utf-8 -*-
"""非破坏性三轮在线数据库迁移层（schema.py）。

设计原则：
1. 严禁使用 DROP TABLE 清理线上表，确保 Round 1 -> Round 2 -> Round 3 挂载已有 SQLite 库平滑升级；
2. 通过 PRAGMA table_info 动态检查已有表列，幂等执行 ALTER TABLE ADD COLUMN 为历史老订单补充默认列；
3. 记录 schema_migrations 版本台账，并为高频过滤维度建立复合索引，避免 N+1 全表扫描。
"""
from __future__ import annotations

import datetime
import os
import sqlite3

STAGE_LEVEL = int(os.environ.get("GS_SCHEMA_STAGE") or 3)


def _existing_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(r[1]) for r in rows}


def _add_column_if_missing(conn: sqlite3.Connection, table_name: str, col_name: str, col_ddl: str) -> None:
    cols = _existing_columns(conn, table_name)
    if col_name not in cols:
        conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_ddl}")


def ensure_schema(conn: sqlite3.Connection, stage: int | None = None) -> None:
    """按目标轮次幂等初始化或在线升级数据库表结构。"""
    target_stage = int(stage if stage is not None else STAGE_LEVEL)
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            stage INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )

    # ==================== Round 1 核心表 (#01-#12) ====================
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS org_changes (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            change_id TEXT UNIQUE NOT NULL,
            node_id TEXT NOT NULL,
            node_type TEXT NOT NULL,
            parent_id TEXT,
            country TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}'
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_org_node ON org_changes(node_id, effective_from, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_org_parent ON org_changes(parent_id, effective_from)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS store_status_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT UNIQUE NOT NULL,
            store_id TEXT NOT NULL,
            status TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_store_status ON store_status_events(store_id, effective_from, recorded_at)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS riders (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            rider_id TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            country TEXT NOT NULL,
            tier TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rider_lookup ON riders(rider_id, effective_from, recorded_at)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS settlement_rules (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_id TEXT UNIQUE NOT NULL,
            country TEXT NOT NULL,
            settlement_currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL,
            effective_from TEXT NOT NULL,
            effective_to TEXT,
            published_at TEXT NOT NULL,
            tax_mode TEXT NOT NULL,
            default_tax_rate TEXT NOT NULL,
            category_tax_rates_json TEXT NOT NULL DEFAULT '{}',
            settlement_delay_days INTEGER NOT NULL DEFAULT 3,
            commission_tiers_json TEXT NOT NULL DEFAULT '[]',
            annual_rebate_tiers_json TEXT NOT NULL DEFAULT '[]',
            ext_config_json TEXT NOT NULL DEFAULT '{}'
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rules_country ON settlement_rules(country, effective_from, published_at)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            create_event_id TEXT UNIQUE NOT NULL,
            channel TEXT NOT NULL,
            country TEXT NOT NULL,
            store_id TEXT NOT NULL,
            merchant_id_occ TEXT NOT NULL,
            agent_id_occ TEXT NOT NULL,
            rider_id TEXT NOT NULL,
            order_currency TEXT NOT NULL,
            settlement_currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL,
            fx_rate_used TEXT NOT NULL,
            rule_id_used TEXT NOT NULL,
            lines_json TEXT NOT NULL,
            coupons_json TEXT NOT NULL DEFAULT '[]',
            delivery_json TEXT NOT NULL,
            tax_charged_ext TEXT,
            customer_paid_order_ccy TEXT NOT NULL,
            customer_paid_settle_ccy TEXT NOT NULL,
            status TEXT NOT NULL,
            funds_stage TEXT NOT NULL,
            settlement_delay_days INTEGER NOT NULL DEFAULT 3,
            ordered_at TEXT NOT NULL,
            create_recorded_at TEXT NOT NULL,
            settled_at TEXT,
            settled_recorded_at TEXT,
            released_at TEXT,
            released_recorded_at TEXT,
            tax_breakdown_json TEXT NOT NULL DEFAULT '{}',
            calc_detail_json TEXT NOT NULL DEFAULT '{}',
            payload_hash TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_country_stage ON orders(country, status, funds_stage)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_merch_time ON orders(merchant_id_occ, ordered_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_store_time ON orders(store_id, ordered_at)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS order_lifecycle_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT UNIQUE NOT NULL,
            order_id TEXT NOT NULL,
            action TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            payload_hash TEXT NOT NULL,
            status TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            applied_recorded_at TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_lifecycle_ord ON order_lifecycle_events(order_id, status, seq)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS release_batches (
            release_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            release_until TEXT NOT NULL,
            released_count INTEGER NOT NULL,
            recorded_at TEXT NOT NULL
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ledger_entries (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_id TEXT UNIQUE NOT NULL,
            ref_key TEXT UNIQUE NOT NULL,
            order_id TEXT,
            entry_type TEXT NOT NULL,
            country TEXT NOT NULL,
            period TEXT NOT NULL,
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL,
            store_id TEXT,
            merchant_id TEXT,
            agent_id TEXT,
            rider_id TEXT,
            merchant_delta TEXT NOT NULL,
            platform_delta TEXT NOT NULL,
            agent_delta TEXT NOT NULL,
            rider_delta TEXT NOT NULL,
            tax_delta TEXT NOT NULL,
            customer_cash_delta TEXT NOT NULL,
            category_tax_json TEXT NOT NULL DEFAULT '{}',
            rule_id TEXT,
            occurred_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            explanation TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_le_order ON ledger_entries(order_id, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_le_merch_ccy ON ledger_entries(merchant_id, currency, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_le_agent_ccy ON ledger_entries(agent_id, currency, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_le_rider_ccy ON ledger_entries(rider_id, currency, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_le_country_period ON ledger_entries(country, period, recorded_at)")

    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(stage, applied_at) VALUES (1, ?)",
        (now_iso,),
    )

    # ==================== Round 2 在线平滑升级 (#13-#28) ====================
    if target_stage >= 2:
        _add_column_if_missing(conn, "orders", "contract_id_used", "TEXT")
        _add_column_if_missing(conn, "orders", "campaign_consumptions_json", "TEXT NOT NULL DEFAULT '[]'")
        _add_column_if_missing(conn, "orders", "commission_mode", "TEXT NOT NULL DEFAULT 'PROGRESSIVE'")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS campaigns (
                campaign_id TEXT PRIMARY KEY,
                country TEXT NOT NULL,
                currency TEXT NOT NULL,
                currency_decimals INTEGER NOT NULL,
                budget_cap TEXT NOT NULL,
                budget_used TEXT NOT NULL DEFAULT '0',
                platform_ratio TEXT NOT NULL,
                agent_ratio TEXT NOT NULL,
                merchant_ratio TEXT NOT NULL,
                min_order_amount TEXT NOT NULL DEFAULT '0',
                allowed_categories_json TEXT NOT NULL DEFAULT '[]',
                effective_from TEXT NOT NULL,
                effective_to TEXT,
                recorded_at TEXT NOT NULL
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS campaign_usages (
                usage_id TEXT PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                order_id TEXT NOT NULL,
                coupon_id TEXT,
                subsidy_amount TEXT NOT NULL,
                status TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                released_recorded_at TEXT
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_camp_usage ON campaign_usages(campaign_id, status, recorded_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_camp_ord ON campaign_usages(order_id)")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bound_coupons (
                coupon_id TEXT PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                discount_amount TEXT NOT NULL,
                user_id TEXT NOT NULL DEFAULT '',
                expires_at TEXT,
                status TEXT NOT NULL,
                used_order_id TEXT,
                recorded_at TEXT NOT NULL,
                used_recorded_at TEXT
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS contract_overrides (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                contract_id TEXT UNIQUE NOT NULL,
                target_id TEXT NOT NULL,
                target_type TEXT NOT NULL,
                commission_tiers_json TEXT NOT NULL,
                settlement_delay_days INTEGER,
                effective_from TEXT NOT NULL,
                effective_to TEXT,
                recorded_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_contracts_target ON contract_overrides(target_type, target_id, effective_from, recorded_at)")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS refunds (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                refund_id TEXT UNIQUE NOT NULL,
                event_id TEXT UNIQUE NOT NULL,
                order_id TEXT NOT NULL,
                reason TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                total_refund_settle_ccy TEXT NOT NULL DEFAULT '0',
                status TEXT NOT NULL,
                refunded_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                applied_recorded_at TEXT
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_refunds_ord ON refunds(order_id, status, seq)")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS delivery_adjustments (
                adjustment_id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                extra_rider_payout TEXT NOT NULL,
                platform_share_ratio TEXT NOT NULL,
                agent_share_ratio TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'APPLIED',
                occurred_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS disputes (
                dispute_id TEXT PRIMARY KEY,
                order_id TEXT,
                merchant_id TEXT NOT NULL,
                currency TEXT NOT NULL,
                currency_decimals INTEGER NOT NULL,
                freeze_amount TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                verdict TEXT,
                penalty_total TEXT NOT NULL DEFAULT '0',
                merchant_penalty_ratio TEXT,
                resolve_event_id TEXT,
                opened_at TEXT NOT NULL,
                open_recorded_at TEXT NOT NULL,
                resolved_at TEXT,
                resolve_recorded_at TEXT
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_disputes_merch ON disputes(merchant_id, currency, open_recorded_at)")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS vas_charges (
                charge_id TEXT PRIMARY KEY,
                merchant_id TEXT NOT NULL,
                country TEXT NOT NULL,
                currency TEXT NOT NULL,
                currency_decimals INTEGER NOT NULL,
                service_type TEXT NOT NULL,
                amount_ex_tax TEXT NOT NULL,
                tax_rate TEXT NOT NULL,
                tax_amount TEXT NOT NULL,
                total_charged TEXT NOT NULL,
                debt_incurred TEXT NOT NULL DEFAULT '0',
                occurred_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_vas_merch_period ON vas_charges(merchant_id, currency, recorded_at)")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS clawbacks (
                clawback_id TEXT PRIMARY KEY,
                merchant_id TEXT NOT NULL,
                currency TEXT NOT NULL,
                recovered_amount TEXT NOT NULL,
                remaining_debt TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bracket_settlements (
                settlement_id TEXT PRIMARY KEY,
                country TEXT NOT NULL,
                period TEXT NOT NULL,
                adjustments_json TEXT NOT NULL,
                settled_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
            """
        )

        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(stage, applied_at) VALUES (2, ?)",
            (now_iso,),
        )

    # ==================== Round 3 在线平滑升级 (#29-#38) ====================
    if target_stage >= 3:
        _add_column_if_missing(conn, "orders", "beneficiary_merchant_id", "TEXT")
        _add_column_if_missing(conn, "orders", "beneficiary_agent_id", "TEXT")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS fx_rates (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                base_currency TEXT NOT NULL,
                quote_currency TEXT NOT NULL,
                effective_date TEXT NOT NULL,
                rate TEXT NOT NULL,
                spread_bps INTEGER NOT NULL DEFAULT 0,
                recorded_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_fx_lookup ON fx_rates(base_currency, quote_currency, effective_date, recorded_at)")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS store_transfers (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                transfer_id TEXT UNIQUE NOT NULL,
                store_id TEXT NOT NULL,
                old_merchant_id TEXT NOT NULL,
                new_merchant_id TEXT NOT NULL,
                new_agent_id TEXT NOT NULL,
                transfer_mode TEXT NOT NULL,
                effective_from TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_transfers_store ON store_transfers(store_id, effective_from, recorded_at)")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS withdrawals (
                withdrawal_id TEXT PRIMARY KEY,
                entity_id TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                amount TEXT NOT NULL,
                currency TEXT NOT NULL,
                currency_decimals INTEGER NOT NULL,
                payout_currency TEXT NOT NULL,
                payout_decimals INTEGER NOT NULL,
                payout_amount TEXT NOT NULL,
                fx_rate_after_spread TEXT NOT NULL,
                status TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                requested_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                reconciled_at TEXT,
                reconciled_recorded_at TEXT,
                returned_at TEXT,
                returned_recorded_at TEXT,
                return_id TEXT,
                return_fee TEXT NOT NULL DEFAULT '0'
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_wd_entity_ccy ON withdrawals(entity_id, currency, status, recorded_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_wd_payout_ccy ON withdrawals(entity_id, payout_currency, status)")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bank_statements (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                bank_txn_id TEXT UNIQUE NOT NULL,
                batch_id TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                currency TEXT NOT NULL,
                paid_amount TEXT NOT NULL,
                bank_fee TEXT NOT NULL DEFAULT '0',
                paid_at TEXT NOT NULL,
                requested_wids_json TEXT,
                matched_wids_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                matched_recorded_at TEXT
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_bank_entity ON bank_statements(entity_id, currency, status)")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS closed_periods (
                country TEXT NOT NULL,
                period TEXT NOT NULL,
                closed_at TEXT NOT NULL,
                entry_count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (country, period)
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rebate_recalculations (
                recalc_id TEXT PRIMARY KEY,
                country TEXT NOT NULL,
                year INTEGER NOT NULL,
                resolved_period TEXT NOT NULL,
                adjustments_json TEXT NOT NULL,
                recalculated_at TEXT NOT NULL
            )
            """
        )

        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(stage, applied_at) VALUES (3, ?)",
            (now_iso,),
        )
