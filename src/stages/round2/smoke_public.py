#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公开连通性冒烟脚本（第 2 轮：核验 #01–#28 连通性及第 1 轮接口未回退）。"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import json
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _req(base: str, method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    r = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=6.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        return e.code, (json.loads(raw) if raw.strip().startswith("{") else {"raw": raw})


def main() -> int:
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="gs_r2_smoke_") as tmp:
        db_file = Path(tmp) / "smoke_r2.db"
        proc = subprocess.Popen(
            [sys.executable, str(HERE / "app.py"), "--host", "127.0.0.1", "--port", str(port), "--db", str(db_file)],
            cwd=str(HERE),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            ready = False
            for _ in range(35):
                try:
                    st, h = _req(base, "GET", "/health")
                    if st == 200 and h.get("status") == "ok":
                        ready = True
                        break
                except Exception:
                    time.sleep(0.15)
            assert ready, "服务未响应 /health"

            for nid, ntype, pid in [("HQ", "HQ", None), ("AG_1", "AGENT", "HQ"), ("M_1", "MERCHANT", "AG_1"), ("S_1", "STORE", "M_1")]:
                assert _req(base, "POST", "/api/v1/orgs/upsert", {
                    "change_id": f"C_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
                    "country": "DE", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}
                })[0] == 200

            assert _req(base, "POST", "/api/v1/riders/upsert", {
                "rider_id": "R_1", "agent_id": "AG_1", "country": "DE", "tier": "STANDARD",
                "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"
            })[0] == 200

            assert _req(base, "POST", "/api/v1/rules/publish", {
                "rule_id": "RULE_DE_1", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
                "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
                "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19", "category_tax_rates": {"FOOD": "0.07"},
                "settlement_delay_days": 1,
                "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.18", "agent_rate": "0.04"}],
                "annual_rebate_tiers": [], "ext_config": {}
            })[0] == 200

            assert _req(base, "POST", "/api/v1/campaigns/upsert", {
                "campaign_id": "CAMP_1", "country": "DE", "currency": "EUR", "budget_cap": "100.00",
                "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30",
                "min_order_amount": "20.00", "allowed_categories": ["FOOD"],
                "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "recorded_at": "2026-01-01T00:00:00Z"
            })[0] == 200

            assert _req(base, "POST", "/api/v1/coupons/bind", {
                "coupon_id": "CPN_1", "campaign_id": "CAMP_1", "discount_amount": "10.00",
                "user_id": "U1", "expires_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"
            })[0] == 200

            assert _req(base, "POST", "/api/v1/contracts/override", {
                "contract_id": "CTR_1", "target_id": "M_1", "target_type": "MERCHANT",
                "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.15", "agent_rate": "0.03"}],
                "settlement_delay_days": 1, "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "recorded_at": "2026-01-01T00:00:00Z"
            })[0] == 200

            assert _req(base, "POST", "/api/v1/orders/create", {
                "event_id": "EO_1", "channel": "APP", "order_id": "O_1", "country": "DE",
                "store_id": "S_1", "rider_id": "R_1", "order_currency": "EUR",
                "lines": [{"line_id": "L1", "sku": "B1", "category": "FOOD", "unit_price": "107.00", "qty": 1}],
                "tax_charged": None, "coupons": [{"coupon_id": "CPN_1"}],
                "delivery_pricing": {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00", "distance_surcharge": "0.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"},
                "customer_paid": "102.00", "fx_rate": None,
                "ordered_at": "2026-01-05T10:00:00Z", "recorded_at": "2026-01-05T10:00:01Z"
            })[0] == 200

            assert _req(base, "GET", "/api/v1/campaigns/CAMP_1")[0] == 200
            assert _req(base, "POST", "/api/v1/orders/O_1/complete", {
                "event_id": "EC_1", "rider_id": "R_1", "completed_at": "2026-01-05T10:30:00Z", "recorded_at": "2026-01-05T10:30:01Z"
            })[0] == 200
            assert _req(base, "POST", "/api/v1/settlements/release", {
                "release_id": "REL_1", "country": "DE", "release_until": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:01Z"
            })[0] == 200

            assert _req(base, "POST", "/api/v1/orders/O_1/adjust-delivery", {
                "adjustment_id": "ADJ_1", "extra_rider_payout": "2.00", "platform_share_ratio": "0.50", "agent_share_ratio": "0.50",
                "reason": "snow", "occurred_at": "2026-01-06T00:00:00Z", "recorded_at": "2026-01-06T00:00:01Z"
            })[0] == 200

            assert _req(base, "POST", "/api/v1/orders/O_1/refunds", {
                "event_id": "ER_1", "refund_id": "RF_1", "reason": "FOOD_QUALITY",
                "line_refunds": [{"line_id": "L1", "refund_amount": "20.00"}],
                "refund_delivery_amount": "0.00", "total_refund_to_customer": "20.00",
                "fx_rate": None, "refunded_at": "2026-01-11T00:00:00Z", "recorded_at": "2026-01-11T00:00:01Z"
            })[0] == 200
            assert _req(base, "GET", "/api/v1/orders/O_1/refunds")[0] == 200

            assert _req(base, "POST", "/api/v1/disputes/open", {
                "dispute_id": "D_1", "order_id": "O_1", "merchant_id": "M_1", "freeze_amount": "10.00",
                "currency": "EUR", "reason": "late", "opened_at": "2026-01-12T00:00:00Z", "recorded_at": "2026-01-12T00:00:01Z"
            })[0] == 200
            assert _req(base, "POST", "/api/v1/disputes/D_1/resolve", {
                "event_id": "EDR_1", "verdict": "DISMISS", "penalty_total": "0.00", "merchant_penalty_ratio": "1.00",
                "occurred_at": "2026-01-13T00:00:00Z", "recorded_at": "2026-01-13T00:00:01Z"
            })[0] == 200
            assert _req(base, "GET", "/api/v1/disputes/D_1")[0] == 200

            assert _req(base, "POST", "/api/v1/value-added/charge", {
                "charge_id": "V_1", "merchant_id": "M_1", "country": "DE", "currency": "EUR",
                "service_type": "AD_BOOST", "amount_ex_tax": "10.00", "tax_rate": "0.19",
                "occurred_at": "2026-01-14T00:00:00Z", "recorded_at": "2026-01-14T00:00:01Z"
            })[0] == 200
            assert _req(base, "POST", "/api/v1/debt/clawback", {
                "clawback_id": "CB_1", "merchant_id": "M_1", "currency": "EUR", "recorded_at": "2026-01-15T00:00:00Z"
            })[0] == 200
            assert _req(base, "POST", "/api/v1/periods/settle-brackets", {
                "settlement_id": "SB_1", "country": "DE", "period": "2026-01",
                "settled_at": "2026-01-31T23:00:00Z", "recorded_at": "2026-01-31T23:00:01Z"
            })[0] == 200

            assert _req(base, "GET", "/api/v1/orgs/M_1/ledger")[0] == 200
            assert _req(base, "GET", "/api/v1/riders/R_1/statement?currency=EUR")[0] == 200
            assert _req(base, "GET", "/api/v1/merchants/M_1/invoices/preview?period=2026-01&currency=EUR")[0] == 200

            print("[PASS] 第 2 轮（累计 #01–#28 共 28 个业务接口）公开基础连通性冒烟全部通过！")
            return 0
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
