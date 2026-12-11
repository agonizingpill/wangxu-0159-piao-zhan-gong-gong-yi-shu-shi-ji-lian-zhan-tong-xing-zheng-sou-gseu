# 保价单与收市结赔

观众按访展选择请求买了偏贵的票后，柜员可开保价单，收市时由统一的赔款基金补差。

## 开单（`issue-guarantee`，operator/admin）

请求体含 `record_id`（保价单号）、`query_id`（原访展请求）、`pass_id`（观众实付的那款票）。服务在同一事务内：

1. 核对实付票在开单时仍满足原访展请求：覆盖目标展点、营业窗可进、展点仍开放（余票可为零，因为观众已买走）。
2. 在当前**仍能买到**（`status='active'` 且 `stock>0`）且满足原访展请求的票中取最低价，记录 `floor_amount` 与 `cheapest_pass_id`。
3. 冻结 `paid_amount`、`floor_amount` 与 `difference = paid_amount - floor_amount`（差额必须为正）。

此后余票或票价变化都不会改写旧单：便宜票售罄后，旧单仍按签单时冻结的差额认账，只有新开的单按当时在架的票重新报价。重复提交同一 `record_id` 且要素一致时原样返回；要素冲突返回 `duplicate`。

## 赔款基金（`fund-allowance` / `fund-status`）

全市集只有一行基金记录。`fund-allowance` 由 admin 续拨预算并累加到同一余额；`fund-status` 对所有角色开放，返回当前余额、累计拨款、累计赔款及待赔总额。

## 收市结赔（`settle-guarantees`，operator/admin）

每张待赔单只允许两种结果：**赔足**（按冻结差额一次付清）或**继续待赔**，不存在部分赔付。选择规则按优先级：

1. 让拿到全额差额的人数最多；
2. 人数并列时，优先照顾多付钱最多的人，即选中保单的差额降序字典序最大；
3. 在以上前提下尽量用足余额。

赔付与余额扣减在同一事务完成，基金恒等式 `total_paid + balance = total_allowance` 始终成立；任一保单实赔与待赔之和恒等于其冻结差额。

## 并发与重试

- 两个柜员同时提交时，每个命令在 `BEGIN IMMEDIATE` 事务内运行，SQLite 写锁把结算串行化，同一笔余额绝不会被扣两次。
- 重试请带同一个幂等键（HTTP 的 `Idempotency-Key` 头或 CLI 的 `--request-key`）：同操作、同角色、同请求体返回首次的存档结果，换请求体复用键会被拒绝。
- 线程级复用的 SQLite 连接让开单热路径在 128 款票在架、连续 40 张不同保单时，至少 38 次在 8 毫秒内返回差额。
