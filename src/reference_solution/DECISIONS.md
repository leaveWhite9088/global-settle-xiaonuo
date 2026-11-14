# 业务歧义决策与三轮演进架构说明（DECISIONS）

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  1. 同一笔订单支持多税率品类行（如基础餐饮低税率、酒水饮品标准税率、包材免税）。当营销活动限定了 `allowed_categories` 时，券面折扣仅在命中的商品行之间按剩余可抵扣金额比例分摊；未限定时在全部正金额行间按比例分摊，并通过 `allocate_proportional` 将最后一分钱畸零尾差闭合在末个非零权重行。
  2. **税务对价与抽成基数区分**：商家自担折扣（`merchant_ratio`）属于商业折让，直接降低商品成交对价与税基（`consideration = gross - merch_disc`）；而平台与代理出资补贴（`platform_ratio + agent_ratio`）本质是代顾客支付的现金等价物，不降低商品税基，默认也不降低平台对商家的抽成基数（同时支持通过规则 `ext_config.commission_base_mode = "GROSS_EX_TAX"` 无代码切换为折前不含税基数）。
- **商业与税务理由**：符合欧盟增值税（VAT）与亚太消费税（GST）对“第三方补贴券（Third-party Consideration）与卖方商业折扣”的标准税法界定，且使含税价与价外税统一收敛于恒等式 `CustomerPaid = ExTax + Tax - PlatSubsidy - AgentSubsidy + CustDeliveryFee`。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  1. **分阶段取消矩阵**：接单前取消（`BEFORE_ACCEPT`）或平台责任取消全额无责退回，并将已核销单次券重置为 `ISSUED`、归还活动预算池；商家责任且骑手已取餐（`RIDER_PICKED_UP`）时顾客全退，由违约商家向骑手赔付 `rider_base_fee`；顾客违约在备餐中留存 30% 商品额，骑手取餐后留存 50% 商品额 + 100% 配送费并照付骑手全额配送收入（含金牌激励），未消耗比例的活动补贴同步退回预算池。
  2. **多次部分退款累计目标值轧差**：按每行累计已退金额占该行可退上限的比例 `new_cum / max_item` 计算累计应冲销目标值，减去历史已冲销累计值得到当次分录变动；当累计退满 100% 且原因为 `ORDER_ABORTED` 时，强制取原单精确值轧差，保证五方净额 `100%` 归零无尾差。对 `FOOD_QUALITY` / `MISSING_ITEM` / `MERCHANT_DELAY`，骑手履约收入受保护不扣回，退还运费由商家承担；对 `GOODWILL` 则由平台全额吸收。
- **商业理由与权衡**：既杜绝了分次退单常见的 ±0.01 元死账残留，又避免骑手因商家出餐品质问题无辜背锅损失跑腿费。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  1. 自第 2 轮起采用分段超额累进计费（`compute_progressive_commission`）；月底执行 `periods/settle-brackets` 时按当月扣除退款后的真实净有效不含税 GMV 重算应缴总佣金，与账本已入账佣金及前序回补分录求净差额写入 `BRACKET_TRUEUP`（三方和严格为 0）。
  2. 当已释放总账净额扣除已提现及提现冻结后小于 0 时，缺口计入 `debt_balance` 且 `available_balance` 归零拦截一切新提现；后续 `settlements/release` 批量释放或风控主动调用 `debt/clawback`（提前结转该商家已满担保期的在途单）时优先填平欠款窟窿。
- **商业理由与权衡**：彻底堵住“月初刷大单跨阶梯蹭低费率、月底退大单套利”的清结算漏洞，同时防止商家提现跑路后产生无法追索的坏账。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  1. `CLEAN_CUTOFF` 下过户前历史老单的待释放款、售后退款、争议扣罚与年度返点重算严格锚定 `merchant_id_at_occurrence`；`ASSUME_LIABILITIES` 下通过成对清算过渡分录（`STORE_TRANSFER_OUT` / `STORE_TRANSFER_IN`，单行均满足五方守恒且平台净和为 0）将在途 `PENDING` 权益平滑过户给新商家，并将过户后新发退款、关联争议与年度重算整体归入新商家。
  2. 跨币种订单按 `ordered_at` 当日及之前最新中间价锁定（退款默认沿用原单锁汇）；跨币种提现按 `rate * (1 - spread_bps / 10000)` 扣点差折算打款额；银行水单以 `paid_amount + bank_fee` 对齐打款额并支持无单号子集和凑单及退汇 `BANK_RETURN_FEE` 入总账。
- **商业理由与权衡**：成对清算过渡分录保证了总账单源真相不被绕过，任何历史 `as_of` 时点均可无损还原过户前后的双方余额。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略**：独立封装在 `schema.py:ensure_schema` 中，全程严禁 `DROP TABLE`；升级时通过 `PRAGMA table_info` 检查既有列并幂等执行 `ALTER TABLE orders ADD COLUMN` 增补扩展列，同时在 `service.py:_ensure_legacy_order_detail_upgraded` 中对第 1 轮历史老单动态补齐累计退款追踪字段，确保老单可直接发起第 2/3 轮部分退款、争议与跨期重算。
- **动态规则与协议覆盖设计**：采用“门店协议 > 商家协议 > 国家规则”三级优先级（`_resolve_contract_override` + `_find_active_rule`），全部携带 `effective_from` 与 `recorded_at/published_at` 双时间轴；关账后通过 `_resolve_open_period` 自动从 `max(自然归属月, 系统记录月)` 起顺延寻找首个未封存会计月落账。
- **模块拆分与克制设计**：拆分为 `db.py`（连接与故障注入钩子）、`schema.py`（三轮非破坏性迁移与索引）、`calculator.py`（纯函数定点数算账引擎）、`service.py`（事务编排与双时间线查询）、`app.py`（薄网关路由）五层，不引入任何重型 DSL 或反射元框架。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计**：所有写操作统一运行在 SQLite WAL 模式 + `BEGIN IMMEDIATE` 排他写事务（`DatabaseManager.transaction(immediate=True)`）内，确保 30 路并发抢活动预算池或并发提现/退款/争议冻结交叉竞争时串行校验 `budget_used + need <= budget_cap` 与 `available_balance`，绝不穿仓超扣。
- **数据库索引与查询抑制**：针对 `orders(country, status, funds_stage)`、`ledger_entries(merchant_id, currency, recorded_at)`、`ledger_entries(country, period, recorded_at)`、`withdrawals(entity_id, payout_currency, status)` 等建立覆盖复合索引，单次请求平均 SQL 交互控制在个位数。
- **多步写链路中途故障注入与原子回滚**：所有跨表更新（建单扣券、完单冲销暂存退单、仲裁扣罚入账、原子批量水单对账、退汇扣费、承债过户、年度追溯重算）均包裹在单次 `BEGIN IMMEDIATE` 事务内并设置显式 `check_stage_fault` 注入点；一旦触发 `X-Fault-After-Writes` 或异常立即 `conn.rollback()`，零脏数据残留。
- **已知工程边界与局限**：单机 SQLite `BEGIN IMMEDIATE` 为库级写串行锁，单节点吞吐受限于磁盘 fsync 延迟；银行无单号自动凑单子集搜索（`find_subset_sum_withdrawals`）在单主体同时挂起上百笔同金额同币种未核销提现的极端退化场景下最坏复杂度高于显式传单号模式（已加后缀和与死状态记忆化剪枝优化）。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | 所有总账写入统一收口于 `_insert_ledger_entry`，落库前强制断言五方变动之和严格等于 `customer_cash_delta`；多次部分退款通过累计目标值轧差确保 100% `ORDER_ABORTED` 退满时五方净额精确归零 | `service.py:SettlementService._insert_ledger_entry`、`calculator.py:compute_partial_refund_deltas` | 分三次不整除比例退满含多税率与三方券订单，核验 `explain` 与 `audit/snapshot` 五方全为 `0.00` |
| C2 | 三轮在线表结构升级绝不删表，通过 `PRAGMA table_info` + `ALTER TABLE ADD COLUMN` 与老单结构无损补齐支持直接对 Round 1 历史订单执行售后退款、争议与重算 | `schema.py:ensure_schema`、`schema.py:_add_column_if_missing`、`service.py:SettlementService._ensure_legacy_order_detail_upgraded` | 以 `GS_SCHEMA_STAGE=1` 写入订单后切换 `STAGE=2/3` 挂载同库启动并执行部分退款与阶梯重算 |
| C3 | 营销活动预算扣减与多主体提现风控均在 `BEGIN IMMEDIATE` 事务内实时重算校验 `budget_used <= budget_cap`、`debt_balance == 0` 且 `amount <= available_balance`，并发抢单/提现零超支 | `service.py:SettlementService.create_order`、`service.py:SettlementService.request_withdrawal`、`service.py:SettlementService._compute_account_state` | 16 线程并发抢有限预算活动券及同时发起超额提现与退款交叉竞争压测 |
| C4 | 完整实现门店 `CLEAN_CUTOFF` 与 `ASSUME_LIABILITIES` 双模式过户（含成对清算过渡分录）、封账期间保护及无 `target_period` 提示下的自动未关账期间寻址重算 | `service.py:SettlementService.transfer_store`、`service.py:SettlementService._resolve_open_period`、`service.py:SettlementService.recalculate_rebates` | 封闭全年会计期后对两类过户门店执行跨期退款与年度返点重算，核验原期间零篡改且新旧商家归属准确 |
| C5 | 支持建单前乱序完单/取消、完单前乱序退款、提现前乱序银行水单三类多阶段暂存自动汇合，且所有多步写事务支持 `X-Fault-After-Writes` 中途故障完整回滚 | `service.py:SettlementService.create_order`、`service.py:SettlementService._apply_complete_in_tx`、`service.py:SettlementService.reconcile_bank_statements`、`db.py:DatabaseManager.transaction` | 逆序投递事件流验证最终态收敛一致，注入 `X-Fault-After-Writes: 1` 验证 500 回滚后重试幂等成功 |
