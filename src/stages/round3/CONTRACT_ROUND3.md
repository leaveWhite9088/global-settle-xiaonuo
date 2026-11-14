# 网关通信契约协议 · 第三轮终局增量（CONTRACT Round 3：#29–#38，累计全部 38 个业务接口）

本契约在 [`CONTRACT.md`](CONTRACT.md)（#01–#12）与 [`CONTRACT_ROUND2.md`](CONTRACT_ROUND2.md)（#13–#28）基础上新增最后 10 个业务接口（#29–#38）。业务规则详见 [`TASK_ROUND3.md`](TASK_ROUND3.md)。

---

## 1. 第三轮新增业务接口定义（共 10 个：#29–#38）

### #29 维护汇率牌价与换汇点差 `POST /api/v1/fx-rates/upsert`
- 请求体：
```json
{
  "base_currency": "EUR",
  "quote_currency": "USD",
  "rate": "1.1000",
  "spread_bps": 50,
  "effective_date": "2026-01-01",
  "recorded_at": "2026-01-01T00:00:00Z"
}
```
- 响应 `200`：`{"ok": true, "base_currency": "EUR", "quote_currency": "USD", "effective_date": "2026-01-01"}`

### #30 查询汇率与折后提现牌价 `GET /api/v1/fx-rates/quote?base=<CCY>&quote=<CCY>&date=<YYYY-MM-DD>&as_of=<ISO_OPTIONAL>`
- 响应 `200`（异币种未配置牌价返回 `404`）：
```json
{
  "ok": true,
  "base_currency": "EUR",
  "quote_currency": "USD",
  "effective_date": "2026-01-01",
  "rate": "1.1000",
  "spread_bps": 50,
  "effective_rate_after_spread": "1.0945"
}
```

### #31 门店所有权并购过户 `POST /api/v1/stores/<store_id>/transfer`
- 请求体：
```json
{
  "transfer_id": "TRF_DE_01",
  "new_merchant_id": "MERCH_DE_02",
  "transfer_mode": "ASSUME_LIABILITIES",
  "effective_from": "2026-02-01T00:00:00Z",
  "recorded_at": "2026-02-01T00:00:02Z"
}
```
  - `transfer_mode` 枚举：`"CLEAN_CUTOFF"` | `"ASSUME_LIABILITIES"`。
- 响应 `200`：
```json
{
  "ok": true,
  "transfer_id": "TRF_DE_01",
  "store_id": "STORE_DE_01",
  "new_merchant_id": "MERCH_DE_02",
  "transfer_mode": "ASSUME_LIABILITIES"
}
```

### #32 发起账户资金提现申请 `POST /api/v1/withdrawals/request`
- 请求体：
```json
{
  "withdrawal_id": "WD_01",
  "entity_id": "MERCH_DE_01",
  "amount": "50.00",
  "currency": "EUR",
  "payout_currency": "USD",
  "requested_at": "2026-01-20T10:00:00Z",
  "recorded_at": "2026-01-20T10:00:02Z"
}
```
  - `payout_currency` 可选（缺省或 `null` 时与 `currency` 相同）。
- 响应 `200`（存在未清偿 `debt_balance` 或超出 `available_balance` 返回 `409`；金额 `<= 0` 返回 `400`）：
```json
{
  "ok": true,
  "withdrawal_id": "WD_01",
  "duplicate": false,
  "status": "PENDING",
  "amount": "50.00",
  "currency": "EUR",
  "payout_currency": "USD",
  "payout_amount": "54.73"
}
```

### #33 批量导入银行回单核销对账 `POST /api/v1/reconciliation/bank-statements`
- 请求体：
```json
{
  "batch_id": "BAT_20260121",
  "atomic": true,
  "recorded_at": "2026-01-21T18:00:00Z",
  "statements": [
    {
      "bank_txn_id": "BTX_01",
      "entity_id": "MERCH_DE_01",
      "currency": "USD",
      "paid_amount": "53.73",
      "bank_fee": "1.00",
      "paid_at": "2026-01-21T17:00:00Z",
      "withdrawal_ids": ["WD_01"]
    }
  ]
}
```
  - `bank_fee` 可选（缺省为 `"0.00"`）；`withdrawal_ids` 可为空数组或 `null`（触发同打款币种待核销提现单子集自动凑单匹配）。
- 响应 `200`（`atomic=true` 下遇到非法明细返回 `400` 并整批回滚）：
```json
{
  "ok": true,
  "batch_id": "BAT_20260121",
  "results": [
    {
      "bank_txn_id": "BTX_01",
      "status": "MATCHED",
      "matched_withdrawal_ids": ["WD_01"]
    }
  ]
}
```
  - `status` 枚举：`"MATCHED"` | `"MISMATCH"` | `"UNMATCHED"`。

### #34 银行退汇冲正与退票费入账 `POST /api/v1/reconciliation/bank-return`
- 请求体：
```json
{
  "return_id": "RET_01",
  "withdrawal_id": "WD_01",
  "return_fee": "5.00",
  "reason": "IBAN_CLOSED",
  "returned_at": "2026-01-25T10:00:00Z",
  "recorded_at": "2026-01-25T10:00:02Z"
}
```
- 响应 `200`（未知提现单返回 `404`）：
```json
{
  "ok": true,
  "return_id": "RET_01",
  "withdrawal_id": "WD_01",
  "status": "RETURNED",
  "return_fee": "5.00"
}
```

### #35 会计期间守恒校验与封账 `POST /api/v1/periods/close`
- 请求体：
```json
{
  "country": "DE",
  "period": "2026-01",
  "closed_at": "2026-02-01T00:00:00Z"
}
```
- 响应 `200`（若该期间账本不守恒返回 `409`）：
```json
{
  "ok": true,
  "country": "DE",
  "period": "2026-01",
  "closed": true,
  "entry_count": 12
}
```

### #36 查询国家各会计期间状态 `GET /api/v1/periods/status?country=<CC>&as_of=<ISO_OPTIONAL>`
- 响应 `200`：
```json
{
  "ok": true,
  "country": "DE",
  "periods": [
    {"period": "2026-01", "closed": true, "closed_at": "2026-02-01T00:00:00Z", "entry_count": 12},
    {"period": "2026-02", "closed": false, "closed_at": null, "entry_count": 3}
  ]
}
```

### #37 年度返点与累进佣金跨期追溯重算 `POST /api/v1/rebates/recalculate`
- 请求体（注意无 `target_period` 入参，须自动路由至未关账期间）：
```json
{
  "recalc_id": "REB_DE_2026_V1",
  "country": "DE",
  "year": 2026,
  "recalculated_at": "2027-01-05T00:00:00Z"
}
```
- 响应 `200`：
```json
{
  "ok": true,
  "recalc_id": "REB_DE_2026_V1",
  "resolved_period": "2027-01",
  "adjustments": [
    {
      "merchant_id": "MERCH_DE_01",
      "currency": "EUR",
      "delta_merchant_net": "120.00",
      "delta_platform_net": "-120.00",
      "delta_agent_net": "0.00"
    }
  ]
}
```

### #38 总部全量双时间线审计快照导出 `GET /api/v1/audit/snapshot?as_of=<ISO_OPTIONAL>`
- 仅限 `X-Actor-Id: HQ`（缺省默认 `HQ`；传入非 `HQ` 身份一律返回 `403`）。
- 响应 `200`：
```json
{
  "ok": true,
  "as_of": null,
  "orders": [
    {"order_id": "ORD_1001", "country": "DE", "store_id": "STORE_DE_01", "status": "COMPLETED", "funds_stage": "RELEASED", "settlement_currency": "EUR"}
  ],
  "ledger_entries": [
    {
      "entry_id": "LE_0001",
      "order_id": "ORD_1001",
      "entry_type": "SETTLEMENT",
      "country": "DE",
      "period": "2026-01",
      "currency": "EUR",
      "merchant_id": "MERCH_DE_01",
      "agent_id": "AGENT_DE_01",
      "rider_id": "RIDER_DE_01",
      "merchant_delta": "87.36",
      "platform_delta": "18.66",
      "agent_delta": "4.48",
      "rider_delta": "6.50",
      "tax_delta": "8.90",
      "customer_cash_delta": "125.90",
      "occurred_at": "2026-01-05T12:35:00Z",
      "recorded_at": "2026-01-05T12:35:02Z"
    }
  ],
  "accounts": [
    {
      "entity_id": "MERCH_DE_01",
      "currency": "EUR",
      "pending_balance": "0.00",
      "settled_balance": "87.36",
      "frozen_balance": "0.00",
      "debt_balance": "0.00",
      "withdrawn_total": "0.00",
      "pending_withdrawal": "0.00",
      "available_balance": "87.36"
    }
  ],
  "campaigns": [
    {"campaign_id": "CAMP_DE_01", "currency": "EUR", "budget_cap": "500.00", "budget_used": "42.00", "budget_remaining": "458.00"}
  ],
  "closed_periods": [
    {"country": "DE", "period": "2026-01", "closed_at": "2026-02-01T00:00:00Z"}
  ],
  "withdrawals": [
    {"withdrawal_id": "WD_01", "entity_id": "MERCH_DE_01", "amount": "50.00", "currency": "EUR", "payout_currency": "USD", "payout_amount": "54.73", "status": "RECONCILED"}
  ],
  "bank_statements": [
    {"bank_txn_id": "BTX_01", "entity_id": "MERCH_DE_01", "currency": "USD", "paid_amount": "53.73", "bank_fee": "1.00", "status": "MATCHED"}
  ],
  "pending_out_of_order": []
}
```
