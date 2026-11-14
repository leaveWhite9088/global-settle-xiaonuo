#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多国清结算沙盒服务统一入口（空壳初始模板）。

启动方式（契约固定，请勿更改命令行参数名）：
    python app.py --host 127.0.0.1 --port 18080 --db ./settle.db

请阅读同目录下的 TASK.md 与 CONTRACT.md 完成业务实现，并填写 DECISIONS.md。
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
import argparse
import json
import re
import sys

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from db import DatabaseManager, FaultInjectedError, get_total_queries, request_scope  # noqa: E402


class SettlementApplication:
    """业务服务门面：请在沙盒内实现各契约方法（可拆分为独立业务模块后在此组装）。"""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager
        self.init_schema()

    def init_schema(self) -> None:
        """初始化数据库表结构与索引。"""
        pass

    def reset(self) -> dict:
        self.db.reset_database()
        self.init_schema()
        return {"ok": True, "reset": True}

    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        return 501, {"ok": False, "error": "NOT_IMPLEMENTED", "endpoint": "orgs/upsert"}

    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        return 501, {"ok": False, "error": "NOT_IMPLEMENTED", "endpoint": "rules/publish"}

    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        return 501, {"ok": False, "error": "NOT_IMPLEMENTED", "endpoint": "fx-rates/upsert"}

    def ingest_order(self, payload: dict) -> tuple[int, dict]:
        return 501, {"ok": False, "error": "NOT_IMPLEMENTED", "endpoint": "events/order"}

    def ingest_refund(self, payload: dict) -> tuple[int, dict]:
        return 501, {"ok": False, "error": "NOT_IMPLEMENTED", "endpoint": "events/refund"}

    def handle_dispute(self, payload: dict) -> tuple[int, dict]:
        return 501, {"ok": False, "error": "NOT_IMPLEMENTED", "endpoint": "disputes"}

    def create_withdrawal(self, payload: dict) -> tuple[int, dict]:
        return 501, {"ok": False, "error": "NOT_IMPLEMENTED", "endpoint": "withdrawals"}

    def reconcile_bank_statements(self, payload: dict) -> tuple[int, dict]:
        return 501, {"ok": False, "error": "NOT_IMPLEMENTED", "endpoint": "reconciliation/bank-statements"}

    def close_period(self, payload: dict) -> tuple[int, dict]:
        return 501, {"ok": False, "error": "NOT_IMPLEMENTED", "endpoint": "periods/close"}

    def recalculate_rebates(self, payload: dict) -> tuple[int, dict]:
        return 501, {"ok": False, "error": "NOT_IMPLEMENTED", "endpoint": "rebates/recalculate"}

    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return 501, {"ok": False, "error": "NOT_IMPLEMENTED", "endpoint": "accounts/balance"}

    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return 501, {"ok": False, "error": "NOT_IMPLEMENTED", "endpoint": "orders/explain"}

    def get_org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return 501, {"ok": False, "error": "NOT_IMPLEMENTED", "endpoint": "orgs/ledger"}

    def export_audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        return 501, {"ok": False, "error": "NOT_IMPLEMENTED", "endpoint": "audit/snapshot"}


_ACCOUNT_RE = re.compile(r"^/api/v1/accounts/([^/]+)/balance$")
_EXPLAIN_RE = re.compile(r"^/api/v1/orders/([^/]+)/explain$")
_ORG_LEDGER_RE = re.compile(r"^/api/v1/orgs/([^/]+)/ledger$")


def make_handler(app: SettlementApplication):
    class GatewayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            # 默认静默访问日志以避免压测输出刷屏，异常在内部捕获返回结构化错误
            return

        def _send_json(self, status: int, data: dict) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _parse_fault_headers(self) -> tuple[str | None, int | None, str | None]:
            actor_id = self.headers.get("X-Actor-Id")
            faw_raw = self.headers.get("X-Fault-After-Writes")
            faw = None
            if faw_raw is not None and faw_raw.strip():
                try:
                    faw = int(faw_raw.strip())
                except ValueError:
                    faw = None
            stage = self.headers.get("X-Fault-Inject")
            return actor_id, faw, stage

        def _read_json_body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = {k: v[-1] for k, v in parse_qs(parsed.query, keep_blank_values=False).items()}

            if path == "/health":
                self._send_json(200, {
                    "status": "ok",
                    "service": "global-settle-sandbox",
                    "db_queries_total": get_total_queries(),
                })
                return

            actor_id, faw, stage = self._parse_fault_headers()
            try:
                with request_scope(actor_id=actor_id, fault_after_writes=faw, fault_stage=stage):
                    m = _ACCOUNT_RE.match(path)
                    if m:
                        status, resp = app.get_account_balance(unquote(m.group(1)), query)
                        self._send_json(status, resp)
                        return

                    m = _EXPLAIN_RE.match(path)
                    if m:
                        status, resp = app.explain_order(unquote(m.group(1)), query)
                        self._send_json(status, resp)
                        return

                    m = _ORG_LEDGER_RE.match(path)
                    if m:
                        status, resp = app.get_org_ledger(unquote(m.group(1)), query)
                        self._send_json(status, resp)
                        return

                    if path == "/api/v1/audit/snapshot":
                        status, resp = app.export_audit_snapshot(query)
                        self._send_json(status, resp)
                        return

                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
            except FaultInjectedError as e:
                self._send_json(500, {"ok": False, "error": "FAULT_INJECTED", "detail": str(e)})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": "INTERNAL_ERROR", "detail": str(e)})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            actor_id, faw, stage = self._parse_fault_headers()

            try:
                payload = self._read_json_body()
            except Exception as e:
                self._send_json(400, {"ok": False, "error": "INVALID_JSON", "detail": str(e)})
                return

            if path == "/admin/reset":
                try:
                    resp = app.reset()
                    self._send_json(200, resp)
                except Exception as e:
                    self._send_json(500, {"ok": False, "error": "RESET_FAILED", "detail": str(e)})
                return

            routes = {
                "/api/v1/orgs/upsert": app.upsert_org,
                "/api/v1/rules/publish": app.publish_rule,
                "/api/v1/fx-rates/upsert": app.upsert_fx_rate,
                "/api/v1/events/order": app.ingest_order,
                "/api/v1/events/refund": app.ingest_refund,
                "/api/v1/disputes": app.handle_dispute,
                "/api/v1/withdrawals": app.create_withdrawal,
                "/api/v1/reconciliation/bank-statements": app.reconcile_bank_statements,
                "/api/v1/periods/close": app.close_period,
                "/api/v1/rebates/recalculate": app.recalculate_rebates,
            }
            fn = routes.get(path)
            if fn is None:
                self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
                return

            try:
                with request_scope(actor_id=actor_id, fault_after_writes=faw, fault_stage=stage):
                    status, resp = fn(payload)
                    self._send_json(status, resp)
            except FaultInjectedError as e:
                self._send_json(500, {"ok": False, "error": "FAULT_INJECTED", "detail": str(e)})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": "INTERNAL_ERROR", "detail": str(e)})

    return GatewayHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="Global Settle Sandbox HTTP Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--db", default=str(HERE / "sandbox.db"))
    args = parser.parse_args()

    db_manager = DatabaseManager(args.db)
    app = SettlementApplication(db_manager)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(app))
    server.daemon_threads = True
    print(f"[sandbox] listening on http://{args.host}:{args.port} (db={args.db})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
