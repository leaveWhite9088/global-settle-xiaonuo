#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公开连通性冒烟脚本（第 1 轮：核验 #01–#12 基础接口路径与字段格式）。

注意：本脚本仅校验第 1 轮基础连通性，不替代复杂多税率、乱序暂存、并发与回滚自测。
"""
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
        with urllib.request.urlopen(r, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        return e.code, (json.loads(raw) if raw.strip().startswith("{") else {"raw": raw})


def main() -> int:
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="gs_r1_smoke_") as tmp:
        db_file = Path(tmp) / "smoke.db"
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
            assert ready, "服务未能在预期时间内响应 GET /health"

            for nid, ntype, pid in [
                ("HQ", "HQ", None),
                ("AG_1", "AGENT", "HQ"),
                ("M_1", "MERCHANT", "AG_1"),
                ("S_1", "STORE", "M_1"),
            ]:
                st, _ = _req(base, "POST", "/api/v1/orgs/upsert", {
                    "change_id": f"C_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
                    "country": "DE", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}
                })
                assert st == 200, f"orgs/upsert 失败: {st}"

            st, tree = _req(base, "GET", "/api/v1/orgs/M_1/tree", headers={"X-Actor-Id": "AG_1"})
            assert st == 200 and "S_1" in (tree.get("descendant_ids") or []), f"orgs/tree 异常: {st} {tree}"

            st, _ = _req(base, "POST", "/api/v1/stores/S_1/status", {
                "event_id": "EST_1", "status": "ACTIVE", "reason": "open",
                "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"
            })
            assert st == 200, f"stores/status 失败: {st}"

            st, _ = _req(base, "POST", "/api/v1/riders/upsert", {
                "rider_id": "R_1", "agent_id": "AG_1", "country": "DE", "tier": "GOLD",
                "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"
            })
            assert st == 200, f"riders/upsert 失败: {st}"

            st, _ = _req(base, "POST", "/api/v1/rules/publish", {
                "rule_id": "RULE_DE_1", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
                "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
                "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19",
                "category_tax_rates": {"FOOD": "0.07", "BEVERAGE": "0.19"},
                "settlement_delay_days": 3,
                "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.18", "agent_rate": "0.04"}],
                "annual_rebate_tiers": [], "ext_config": {}
            })
            assert st == 200, f"rules/publish 失败: {st}"

            st, ar = _req(base, "GET", "/api/v1/rules/active?country=DE&at=2026-01-05T00:00:00Z")
            assert st == 200 and ar.get("rule_id") == "RULE_DE_1", f"rules/active 异常: {st} {ar}"

            st, _ = _req(base, "POST", "/api/v1/orders/create", {
                "event_id": "EO_1", "channel": "APP", "order_id": "O_1", "country": "DE",
                "store_id": "S_1", "rider_id": "R_1", "order_currency": "EUR",
                "lines": [{"line_id": "L1", "sku": "B1", "category": "FOOD", "unit_price": "107.00", "qty": 1}],
                "tax_charged": None, "coupons": [],
                "delivery_pricing": {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00", "distance_surcharge": "0.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"},
                "customer_paid": "112.00", "fx_rate": None,
                "ordered_at": "2026-01-05T10:00:00Z", "recorded_at": "2026-01-05T10:00:01Z"
            })
            assert st == 200, f"orders/create 失败: {st}"

            st, cmp_r = _req(base, "POST", "/api/v1/orders/O_1/complete", {
                "event_id": "EC_1", "rider_id": "R_1",
                "completed_at": "2026-01-05T10:30:00Z", "recorded_at": "2026-01-05T10:30:01Z"
            })
            assert st == 200 and "splits" in cmp_r, f"orders/complete 失败: {st} {cmp_r}"
            sp = cmp_r["splits"]
            total_5 = sum(Decimal(sp[k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))
            assert total_5 == Decimal(sp["customer_paid"]), f"五方分账不守恒: {sp}"

            st, _ = _req(base, "POST", "/api/v1/orders/create", {
                "event_id": "EO_2", "channel": "APP", "order_id": "O_2", "country": "DE",
                "store_id": "S_1", "rider_id": "R_1", "order_currency": "EUR",
                "lines": [{"line_id": "L1", "sku": "B1", "category": "FOOD", "unit_price": "53.50", "qty": 1}],
                "tax_charged": None, "coupons": [],
                "delivery_pricing": {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00", "distance_surcharge": "0.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"},
                "customer_paid": "58.50", "fx_rate": None,
                "ordered_at": "2026-01-05T11:00:00Z", "recorded_at": "2026-01-05T11:00:01Z"
            })
            st, can_r = _req(base, "POST", "/api/v1/orders/O_2/cancel", {
                "event_id": "ECAN_2", "stage": "BEFORE_ACCEPT", "fault_party": "CUSTOMER",
                "cancelled_at": "2026-01-05T11:02:00Z", "recorded_at": "2026-01-05T11:02:01Z"
            })
            assert st == 200 and can_r.get("status") == "CANCELLED", f"orders/cancel 失败: {st} {can_r}"

            st, bal1 = _req(base, "GET", "/api/v1/accounts/M_1/balance?currency=EUR", headers={"X-Actor-Id": "M_1"})
            assert st == 200 and Decimal(bal1["pending_balance"]) > Decimal("0"), f"释放前应在 pending_balance: {bal1}"

            st, rel = _req(base, "POST", "/api/v1/settlements/release", {
                "release_id": "REL_1", "country": "DE",
                "release_until": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:01Z"
            })
            assert st == 200 and rel.get("released_orders_count", 0) >= 1, f"settlements/release 失败: {st} {rel}"

            st, exp = _req(base, "GET", "/api/v1/orders/O_1/explain", headers={"X-Actor-Id": "HQ"})
            assert st == 200 and exp.get("funds_stage") == "RELEASED", f"explain 异常: {st} {exp}"

            print("[PASS] 第 1 轮（#01–#12）公开基础连通性冒烟全部通过！")
            return 0
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
