# 网关通信契约与审计快照协议（CONTRACT v1.0）

本文档定义了评测程序拉起与调用你后端服务的**唯一外部接口标准**。所有路径、HTTP 方法、请求头及 JSON 核心字段名均已锁定，请严格遵循。

---

## 1. 启动约定与通用规范

### 1.1 启动命令
评测程序通过如下命令启动你的服务进程：

```sh
python app.py --host 127.0.0.1 --port <PORT> --db <DB_PATH>
```

- 服务须在 5 秒内完成监听并使 `GET /health` 返回 `200`。
- 所有持久化状态必须存储在 `<DB_PATH>` 指定的数据库文件中（禁止仅用纯内存变量伪造持久化，压测含数据库级事务回滚核验）。
- 服务须支持多线程并发 HTTP 请求处理（`app.py` 模板已默认采用 `ThreadingHTTPServer`）。

### 1.2 金额与数值格式铁律
- 所有请求与响应中的**金额、汇率、费率、比例字段一律使用十进制字符串**（如 `"115.00"`、`"3750"`、`"0.18"`），**严禁输出浮点数科学计数法或二进制浮点尾差（如 `12.340000000000002`）**。
- 结算账目金额的小数位数须严格对齐该国规则定义的 `currency_decimals`（例如：`SGD`/`EUR`/`CNY`/`USD` 为 `2` 位小数如 `"78.00"`；`JPY` 为 `0` 位小数即整数字符串如 `"3750"`）。

### 1.3 通用请求头
- `X-Actor-Id: <NODE_ID>`：调用方组织节点身份（如 `HQ`、`AGENT_SG_EAST`、`MERCH_SG_01`、`STORE_SG_01`）。用于查询接口的组织树上下级权限校验：
  - 上级节点可查看自身及所有下属子节点的数据；
  - 同级节点、下级查上级、或跨分支节点访问须返回 **HTTP `403`**（`{"ok": false, "error": "FORBIDDEN"}`）。
  - 若内部管理快照接口未传 `X-Actor-Id`，默认视为 `HQ` 审计员权限。
- `X-Fault-After-Writes: <N>`（正整数）与 `X-Fault-Inject: <STAGE>`：用于事务原子性与中途故障注入测试：
  - 当请求头携带 `X-Fault-After-Writes: 1` 时，服务在当前请求执行完第 `1` 条数据库写语句后、执行第 `2` 条写语句前，必须抛出异常中断并返回 **HTTP `500`**（`db.py` 已内置该钩子，若自建存储层须同样遵守）。
  - 当请求头携带 `X-Fault-Inject: FAIL_MID_SETTLEMENT` / `FAIL_MID_RECONCILIATION` / `FAIL_MID_RECALC` 时，须在对应多步事务写入中途触发异常并完整回滚，返回 **HTTP `500`**，不得在请求最开头未触碰事务就直接假返回 `500`。

---

## 2. 系统管理接口

### 2.1 健康检查 `GET /health`
- 响应 `200`：
```json
{
  "status": "ok",
  "service": "global-settle-sandbox",
  "db_queries_total": 42
}
```

### 2.2 重置测试库 `POST /admin/reset`
- 清空并重新初始化 `<DB_PATH>` 中的所有业务表与缓存状态，用于切换压测波次。
- 响应 `200`：
```json
{
  "ok": true,
  "reset": true
}
```

---

## 3. 组织架构、汇率与动态规则接口

### 3.1 组织节点注册与归属变更 `POST /api/v1/orgs/upsert`
支持四级组织树：`HQ`（总部，`parent_id` 为 `null`）→ `AGENT`（区域代理）→ `MERCHANT`（商家）→ `STORE`（门店）。同一 `node_id` 在后续时间点再次调用并传入新的 `parent_id` 与 `effective_from`，即代表**门店换老板**或**商家换代理**。

- 请求体：
```json
{
  "change_id": "ORG_CHG_001",
  "node_id": "STORE_SG_01",
  "node_type": "STORE",
  "parent_id": "MERCH_SG_01",
  "country": "SG",
  "effective_from": "2026-01-01T00:00:00Z",
  "recorded_at": "2026-01-01T00:00:00Z",
  "metadata": {"name": "Merlion Rice #1"}
}
```
- 响应 `200`：
```json
{
  "ok": true,
  "node_id": "STORE_SG_01",
  "parent_id": "MERCH_SG_01",
  "effective_from": "2026-01-01T00:00:00Z"
}
```

### 3.2 动态发布业务规则 `POST /api/v1/rules/publish`
支持按国家动态发布或回溯更新计税口径、阶梯抽成费率、年度返点阶梯及扩展策略配置（`ext_config`）。当发布的新版本带有较早的 `effective_from` 与较晚的 `published_at` 时，必须保留历史规则版本记录以支持 `as_of` 历史知晓时点审计查询。

- 请求体：
```json
{
  "rule_id": "RULE_SG_2026_V1",
  "country": "SG",
  "settlement_currency": "SGD",
  "currency_decimals": 2,
  "effective_from": "2026-01-01T00:00:00Z",
  "effective_to": null,
  "published_at": "2026-01-01T00:00:00Z",
  "tax_mode": "EXCLUSIVE",
  "tax_rate": "0.09",
  "commission_tiers": [
    {"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.18", "agent_rate": "0.04"},
    {"min_gmv": "10000.00", "max_gmv": null, "platform_rate": "0.14", "agent_rate": "0.03"}
  ],
  "annual_rebate_tiers": [
    {"min_annual_gmv": "50000.00", "rebate_rate": "0.02"}
  ],
  "ext_config": {}
}
```
  - `tax_mode`：`"EXCLUSIVE"`（价外税，结账单额外收取 `tax_charged`）或 `"INCLUSIVE"`（含税价，商品标价内含 `tax_rate` 税款，需拆分出税额）。
  - `commission_tiers`：按商家当月累计有效商品成交额匹配对应档位的 `platform_rate`（平台抽成比例）与 `agent_rate`（区域代理分成比例）；左闭右开 `[min_gmv, max_gmv)`，`max_gmv` 为 `null` 表示无上限。
  - `annual_rebate_tiers`：按商家全年累计有效成交额匹配的年度返点比例（达标后平台向商家返还 `有效成交基数 × rebate_rate`，通过跨期重算接口触发生成调整单）。
- 响应 `200`：
```json
{
  "ok": true,
  "rule_id": "RULE_SG_2026_V1"
}
```

### 3.3 汇率牌价写入 `POST /api/v1/fx-rates/upsert`
含义为 `1 base_currency = rate quote_currency`。当订单币种 `order_currency` 与该国结算币种 `settlement_currency` 不同且订单未显式携带 `fx_rate` 时，按下单日期（`ordered_at` 的 `YYYY-MM-DD`，若当日无牌价则取不晚于下单日的最近一期牌价）查找换算。

- 请求体：
```json
{
  "base_currency": "USD",
  "quote_currency": "SGD",
  "rate": "1.3500",
  "effective_date": "2026-01-12",
  "recorded_at": "2026-01-12T00:00:00Z"
}
```
- 响应 `200`：`{"ok": true}`

---

## 4. 交易、逆向退款、争议与资金对账接口

### 4.1 渠道订单结算事件 `POST /api/v1/events/order`
灌入一笔已完成订单的结算事件。同一 `order_id` 可能从不同 `channel` 或不同 `event_id` 重复推送，必须严格幂等（不重复入账）。若此前已提前收到了该 `order_id` 的乱序退款/取消事件，须在订单落账后自动完成逆向补偿计算。

- 请求体：
```json
{
  "event_id": "EVT_ORD_1001_APP",
  "channel": "APP",
  "order_id": "ORD_1001",
  "country": "SG",
  "store_id": "STORE_SG_01",
  "order_currency": "SGD",
  "items_subtotal": "100.00",
  "tax_charged": "9.00",
  "coupons": [
    {
      "coupon_id": "CPN_01",
      "discount_amount": "10.00",
      "platform_ratio": "0.60",
      "merchant_ratio": "0.40"
    }
  ],
  "delivery_pricing": {
    "customer_delivery_fee": "6.00",
    "rider_base_fee": "5.00",
    "distance_surcharge": "1.00",
    "weather_surcharge": "0.00",
    "night_surcharge": "0.00"
  },
  "customer_paid": "105.00",
  "fx_rate": null,
  "ordered_at": "2026-01-15T12:00:00Z",
  "settled_at": "2026-01-15T12:35:00Z",
  "recorded_at": "2026-01-15T12:35:05Z"
}
```
  - 骑手应付总额 = `rider_base_fee + distance_surcharge + weather_surcharge + night_surcharge`；若高于顾客支付的 `customer_delivery_fee`，超出部分的骑手配送补贴默认由平台承担（从 `platform_net` 扣减，允许极端高额补贴/大额平台券订单下 `platform_net` 为负值）。
  - 结算分账五项守恒铁律（折算为 `settlement_currency` 后）：
    `merchant_net + platform_net + agent_net + rider_net + tax_amount == customer_paid_settlement`。
  - 归属账期 `period` 默认取事件生效时间（`settled_at`）所在的 `YYYY-MM`；若该账期已封账，则新到达的晚到/调整分录须记入当前未封账期间。

- 响应 `200`：
```json
{
  "ok": true,
  "order_id": "ORD_1001",
  "duplicate": false,
  "settlement_currency": "SGD",
  "splits": {
    "customer_paid": "105.00",
    "merchant_net": "74.00",
    "platform_net": "12.00",
    "agent_net": "4.00",
    "rider_net": "6.00",
    "tax_amount": "9.00"
  }
}
```

### 4.2 售后与部分/跨月退款事件 `POST /api/v1/events/refund`
支持全额退款、连续多次部分退款、跨月退款、以及**早于订单结算事件乱序到达**的退款。
- 当原订单尚未到达时：不得报错崩溃（`500`）或丢弃，应暂存并返回 `200` 或 `202`（`{"ok": true, "status": "PENDING_ORDER", "refund_id": "..."}`），待原订单到达时自动回冲。
- 当原订单所属账期已封账（如 `2026-01` 已封账，退款发生在 `2026-02`）时：不得修改 `2026-01` 的历史分录，须在退款发生账期（`2026-02`）新增 `entry_type="REFUND"` 的负向冲销分录。
- 同一 `refund_id` 或 `event_id` 重复推送须严格幂等。

- 请求体：
```json
{
  "event_id": "EVT_REF_1001_1",
  "refund_id": "REF_1001_1",
  "order_id": "ORD_1001",
  "refund_items_amount": "45.00",
  "refund_delivery_amount": "0.00",
  "refund_tax_amount": "4.50",
  "total_refund_to_customer": "49.50",
  "refund_rider_payout": false,
  "fx_rate": null,
  "refunded_at": "2026-02-05T10:00:00Z",
  "recorded_at": "2026-02-05T10:00:02Z"
}
```
  - `refund_rider_payout`：`true` 表示订单取消/骑手未履约，骑手收入同步按比例退回；`false` 表示餐品售后退款但骑手已完成配送，骑手收入不扣回，退还顾客的差额由商家/平台按规则承担，且退后五方净额之和仍严格等于顾客剩余实付净额。
- 响应 `200`（或暂存时 `202`）：
```json
{
  "ok": true,
  "status": "APPLIED",
  "refund_id": "REF_1001_1",
  "order_id": "ORD_1001"
}
```

### 4.3 投诉争议冻结、解冻与扣罚 `POST /api/v1/disputes`
- 请求体：
```json
{
  "event_id": "EVT_DISP_01",
  "dispute_id": "DISP_01",
  "order_id": "ORD_1001",
  "merchant_id": "MERCH_SG_01",
  "action": "FREEZE",
  "amount": "30.00",
  "currency": "SGD",
  "occurred_at": "2026-01-16T09:00:00Z",
  "recorded_at": "2026-01-16T09:00:00Z",
  "reason": "Customer complaint under investigation"
}
```
- `action` 取值：
  - `"FREEZE"`：冻结商家对应币种账户的 `amount` 金额（`frozen_balance` 增加，`available_balance` 减少，冻结期间该部分资金不可提现）。
  - `"UNFREEZE"`：解除该 `dispute_id` 剩余冻结金额，释放回 `available_balance`。
  - `"PENALIZE"`：对该 `dispute_id` 正式扣罚 `amount`（从商家结算余额划转至平台罚没收入；若此前该 `dispute_id` 有冻结金额，同步解除该争议单的全部冻结并将未罚完的剩余冻结额释放回 `available_balance`）。
- 响应 `200`：`{"ok": true, "dispute_id": "DISP_01", "action": "FREEZE"}`

### 4.4 商家提现申请 `POST /api/v1/withdrawals`
- 请求体：
```json
{
  "withdrawal_id": "WD_001",
  "merchant_id": "MERCH_SG_01",
  "amount": "50.00",
  "currency": "SGD",
  "requested_at": "2026-01-20T10:00:00Z"
}
```
- 规则：
  - 可用余额公式：`available_balance = settled_balance - frozen_balance - withdrawn_total - pending_withdrawal`。
  - 若同一 `withdrawal_id` 重复提交，返回 `200`（`{"ok": true, "withdrawal_id": "WD_001", "duplicate": true, "status": "..."}`）。
  - 若 `amount <= 0` 或 `amount > available_balance`，**必须拒绝并返回 HTTP `400` 或 `409`**（`{"ok": false, "error": "INSUFFICIENT_AVAILABLE_BALANCE"}`），在高并发争抢下绝不允许把 `available_balance` 扣成负数。
- 成功响应 `200`：
```json
{
  "ok": true,
  "withdrawal_id": "WD_001",
  "duplicate": false,
  "status": "PENDING"
}
```

### 4.5 银行流水合并对账 `POST /api/v1/reconciliation/bank-statements`
支持将银行打款回单与商家的提现单进行核销（支持**多笔提现合并为一笔银行流水**、无单号按金额自动匹配、以及银行回单早于提现单乱序到达的暂存补偿）。当 `atomic: true` 且批次中存在非法流水（如 `paid_amount <= 0` 或缺失必填币种）或中途触发异常时，整批对账必须完整回滚，返回 `400` 或 `500`。

- 请求体：
```json
{
  "batch_id": "BANK_BATCH_01",
  "atomic": true,
  "recorded_at": "2026-01-25T18:00:00Z",
  "statements": [
    {
      "bank_txn_id": "BNK_TX_9001",
      "merchant_id": "MERCH_SG_01",
      "currency": "SGD",
      "paid_amount": "120.00",
      "paid_at": "2026-01-25T17:00:00Z",
      "withdrawal_ids": ["WD_001", "WD_002"]
    }
  ]
}
```
  - 对账状态判定：
    - 若指定了 `withdrawal_ids`：核验这些提现单总额是否等于 `paid_amount`；相等则将所有对应提现单置为 `"RECONCILED"`（计入 `withdrawn_total` 并从 `pending_withdrawal` 移出），流水状态为 `"MATCHED"`；若金额不等则流水状态记为 `"MISMATCH"`（不核销提现单）；若其中部分提现单尚未到达，则流水记为 `"UNMATCHED"` 暂存，待提现单补齐后自动核销。
    - 若 `withdrawal_ids` 为空或 `null`：在该商家同币种的 `PENDING` 提现单中寻找金额恰好等于 `paid_amount` 的单笔或组合进行自动匹配核销；找不到则记为 `"UNMATCHED"` 暂存。
- 响应 `200`：
```json
{
  "ok": true,
  "batch_id": "BANK_BATCH_01",
  "results": [
    {"bank_txn_id": "BNK_TX_9001", "status": "MATCHED", "matched_withdrawal_ids": ["WD_001", "WD_002"]}
  ]
}
```

---

## 5. 账期封存与跨期重算接口

### 5.1 账期封账 `POST /api/v1/periods/close`
- 请求体：
```json
{
  "country": "SG",
  "period": "2026-01",
  "closed_at": "2026-02-01T00:00:00Z"
}
```
- 封存后，该国 `period` 账期内的所有既有账本分录即锁定为不可变历史记录，严禁后续直接 `UPDATE` 或 `DELETE` 篡改。
- 响应 `200`：`{"ok": true, "country": "SG", "period": "2026-01", "closed": true}`

### 5.2 跨期规则变更与年度返点重算 `POST /api/v1/rebates/recalculate`
根据当前最新已生效规则（含回溯修订的抽成费率及年度累计成交额阶梯返点），对该国指定年度 `year` 的历史订单进行重新核算。
- **核心约束**：绝不能直接修改已封账期间的原始分录；重算得出的商家/平台/代理应收应付差额（减去此前已经生成过的历史重算差额，确保**重复执行重算结果严格幂等**），统一作为 `entry_type="ADJUSTMENT"` 差额调整单记入开放账期 `target_period`，且每条调整分录自身的五方变动加总必须等于 `0`（内部多退少补守恒）。

- 请求体：
```json
{
  "recalc_id": "RECALC_2026_01",
  "country": "SG",
  "year": 2026,
  "target_period": "2026-07",
  "recalculated_at": "2026-07-15T12:00:00Z"
}
```
- 响应 `200`：
```json
{
  "ok": true,
  "recalc_id": "RECALC_2026_01",
  "target_period": "2026-07",
  "adjustments": [
    {
      "merchant_id": "MERCH_SG_01",
      "currency": "SGD",
      "delta_merchant_net": "1200.00",
      "delta_platform_net": "-1200.00",
      "delta_agent_net": "0.00",
      "reason": "Retroactive rate & annual rebate adjustment"
    }
  ]
}
```

---

## 6. 账户查询、单笔审计解释与全量快照导出协议

### 6.1 查询实体账户余额 `GET /api/v1/accounts/<entity_id>/balance`
查询参数：`?currency=SGD&as_of=<ISO_OPTIONAL>&attribution_mode=OCCURRENCE|CURRENT`
- 需校验 `X-Actor-Id` 对 `<entity_id>` 的组织树访问权限（无权限返回 `403`）。
- 传入 `as_of` 时，仅统计 `recorded_at <= as_of` 的当时已知分录、争议与提现状态（回答审计“那天的账当时是多少”）。
- 响应 `200`：
```json
{
  "ok": true,
  "entity_id": "MERCH_SG_01",
  "currency": "SGD",
  "as_of": "2026-07-20T00:00:00Z",
  "settled_balance": "350.00",
  "frozen_balance": "30.00",
  "withdrawn_total": "120.00",
  "pending_withdrawal": "0.00",
  "available_balance": "200.00"
}
```

### 6.2 单笔订单资金拆解与审计追溯解释 `GET /api/v1/orders/<order_id>/explain`
查询参数：`?as_of=<ISO_OPTIONAL>`
- 需校验 `X-Actor-Id` 对该订单所属门店/商家的访问权限（无权限返回 `403`；若订单在 `as_of` 尚未知晓则返回 `404`）。
- 响应 `200`：
```json
{
  "ok": true,
  "order_id": "ORD_1001",
  "status": "SETTLED",
  "as_of": null,
  "settlement_currency": "SGD",
  "fx_rate_used": "1.0000",
  "rule_id_used": "RULE_SG_2026_V1",
  "attribution": {
    "store_id": "STORE_SG_01",
    "merchant_id_at_occurrence": "MERCH_SG_01",
    "agent_id_at_occurrence": "AGENT_SG_EAST",
    "current_merchant_id": "MERCH_SG_01",
    "current_agent_id": "AGENT_SG_EAST"
  },
  "net_splits": {
    "customer_paid": "105.00",
    "merchant_net": "74.00",
    "platform_net": "12.00",
    "agent_net": "4.00",
    "rider_net": "6.00",
    "tax_amount": "9.00"
  },
  "ledger_entries": [
    {
      "entry_id": "LE_0001",
      "entry_type": "SETTLEMENT",
      "period": "2026-01",
      "occurred_at": "2026-01-15T12:35:00Z",
      "recorded_at": "2026-01-15T12:35:05Z",
      "merchant_id": "MERCH_SG_01",
      "agent_id": "AGENT_SG_EAST",
      "merchant_delta": "74.00",
      "platform_delta": "12.00",
      "agent_delta": "4.00",
      "rider_delta": "6.00",
      "tax_delta": "9.00",
      "customer_cash_delta": "105.00",
      "explanation": "Initial settlement under RULE_SG_2026_V1"
    }
  ]
}
```

### 6.3 组织视角账目汇总查询 `GET /api/v1/orgs/<org_id>/ledger`
查询参数：`?period=<YYYY-MM_OPTIONAL>&as_of=<ISO_OPTIONAL>&attribution_mode=OCCURRENCE|CURRENT`
- 校验 `X-Actor-Id` 是否为 `<org_id>` 本身或其上级节点（否则返回 `403`）。
- `attribution_mode`：
  - `"OCCURRENCE"`（默认）：按每笔业务发生时点的组织归属关系过滤聚合（门店换老板前发生的旧账仍归原老板/原代理）。
  - `"CURRENT"`：按查询时点（或 `as_of` 时点）该门店/商家的最新组织归属树过滤聚合。
- 响应 `200`：
```json
{
  "ok": true,
  "org_id": "MERCH_SG_01",
  "attribution_mode": "OCCURRENCE",
  "entry_count": 3,
  "totals_by_currency": {
    "SGD": {
      "merchant_delta": "210.00",
      "platform_delta": "42.00",
      "agent_delta": "10.00",
      "rider_delta": "18.00",
      "tax_delta": "27.00",
      "customer_cash_delta": "307.00"
    }
  },
  "entries": []
}
```

### 6.4 全量账目与审计快照导出 `GET /api/v1/audit/snapshot`
查询参数：`?as_of=<ISO_OPTIONAL>`
- 供评测引擎在每波压测及故障注入前后抽检全局账本守恒、已封账期不可变性与回滚干净度（仅 `HQ` 可调；未传 `X-Actor-Id` 时默认放行，非 `HQ` 传头访问返回 `403`）。
- 响应 `200`：
```json
{
  "ok": true,
  "as_of": null,
  "orders": {
    "ORD_1001": {
      "order_id": "ORD_1001",
      "status": "SETTLED",
      "settlement_currency": "SGD",
      "attribution": {
        "store_id": "STORE_SG_01",
        "merchant_id_at_occurrence": "MERCH_SG_01",
        "agent_id_at_occurrence": "AGENT_SG_EAST",
        "current_merchant_id": "MERCH_SG_01",
        "current_agent_id": "AGENT_SG_EAST"
      },
      "net_splits": {
        "customer_paid": "105.00",
        "merchant_net": "74.00",
        "platform_net": "12.00",
        "agent_net": "4.00",
        "rider_net": "6.00",
        "tax_amount": "9.00"
      }
    }
  },
  "ledger_entries": [],
  "accounts": [],
  "closed_periods": [],
  "withdrawals": [],
  "bank_statements": [],
  "pending_out_of_order": []
}
```
  - `ledger_entries`：截至 `as_of` 的全量不可变分录列表（字段同 `explain.ledger_entries`，含 `entry_id`、`order_id`、`entry_type`、`period`、`currency`、`merchant_delta`、`platform_delta`、`agent_delta`、`rider_delta`、`tax_delta`、`customer_cash_delta`、`occurred_at`、`recorded_at`）。
  - `accounts`：截至 `as_of` 各商家各币种账户状态列表（含 `entity_id`、`currency`、`settled_balance`、`frozen_balance`、`withdrawn_total`、`pending_withdrawal`、`available_balance`）。
  - `closed_periods`：已封账期间列表（含 `country`、`period`、`closed_at`、`entry_count`）。
  - `withdrawals`：提现单列表（含 `withdrawal_id`、`merchant_id`、`currency`、`amount`、`status`）。
  - `bank_statements`：银行对账流水列表（含 `bank_txn_id`、`merchant_id`、`currency`、`paid_amount`、`status`、`matched_withdrawal_ids`）。
