#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""参考标准实现 HTTP 网关入口（src/reference_solution/app.py）。"""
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
from engine import ReferenceSettlementEngine  # noqa: E402


class SettlementApplication:
    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager
        self.engine = ReferenceSettlementEngine(db_manager)

    def reset(self) -> dict:
        self.db.reset_database()
        self.engine.init_schema()
        return {"ok": True, "reset": True}

    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        return self.engine.upsert_org(payload)

    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        return self.engine.publish_rule(payload)

    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        return self.engine.upsert_fx_rate(payload)

    def ingest_order(self, payload: dict) -> tuple[int, dict]:
        return self.engine.ingest_order(payload)

    def ingest_refund(self, payload: dict) -> tuple[int, dict]:
        return self.engine.ingest_refund(payload)

    def handle_dispute(self, payload: dict) -> tuple[int, dict]:
        return self.engine.handle_dispute(payload)

    def create_withdrawal(self, payload: dict) -> tuple[int, dict]:
        return self.engine.create_withdrawal(payload)

    def reconcile_bank_statements(self, payload: dict) -> tuple[int, dict]:
        return self.engine.reconcile_bank_statements(payload)

    def close_period(self, payload: dict) -> tuple[int, dict]:
        return self.engine.close_period(payload)

    def recalculate_rebates(self, payload: dict) -> tuple[int, dict]:
        return self.engine.recalculate_rebates(payload)

    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.engine.get_account_balance(entity_id, query)

    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.engine.explain_order(order_id, query)

    def get_org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.engine.get_org_ledger(org_id, query)

    def export_audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        return self.engine.export_audit_snapshot(query)


_ACCOUNT_RE = re.compile(r"^/api/v1/accounts/([^/]+)/balance$")
_EXPLAIN_RE = re.compile(r"^/api/v1/orders/([^/]+)/explain$")
_ORG_LEDGER_RE = re.compile(r"^/api/v1/orgs/([^/]+)/ledger$")


def make_handler(app: SettlementApplication):
    class GatewayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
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
            except ValueError as e:
                self._send_json(400, {"ok": False, "error": "BAD_REQUEST", "detail": str(e)})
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
                resp = app.reset()
                self._send_json(200, resp)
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
            except ValueError as e:
                self._send_json(400, {"ok": False, "error": "BAD_REQUEST", "detail": str(e)})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": "INTERNAL_ERROR", "detail": str(e)})

    return GatewayHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="Global Settle Reference Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--db", default=str(HERE / "sandbox.db"))
    args = parser.parse_args()

    db_manager = DatabaseManager(args.db)
    app = SettlementApplication(db_manager)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(app))
    server.daemon_threads = True
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
