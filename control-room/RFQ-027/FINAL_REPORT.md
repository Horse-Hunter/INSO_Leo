# RFQ-027 | 执行报告（最终：已安装并完成两笔真实采购）

日期：2026-12-03（北京时间）。执行人：LEO229\Leo。分支：`codex/rfq-027-inso-query-alerts`。
状态：`INSTALLED / TWO_ORDERS_PURCHASED / SCHEDULER_HEALTHY`。CEO 验收报告见 [CEO_REPORT.md](CEO_REPORT.md)。

## 1. ERP 查重失败的真实根因

不是登录、不是超时、不是网络，而是 **ERP 于 2026-12-02 迁移了查重所依赖的接口与页面结构**（已用旧/新适配器 + 人工原生操作三方对照，见执行记录 §6）：

| # | 旧契约（适配器假设） | 现网实际（实测） |
|---|---|---|
| 1 | 列表查询 `/services/innerenquiry/yewuxj.ashx?action=List_Detail` | `/api/innerenquiry/yewuxj/actions?action=List_Detail` |
| 2 | 采购历史 `/services/stock/select.ashx?action=Stock_VenQuote` | `/api/stock/support/selection?action=Stock_VenQuote`（同页另有 `action_GetCount` 计数请求） |
| 3 | 页面只有一个型号输入框 | 顶部 `#DetailFieldValue` 才是搜索模型；下方 `#DetailFieldValue_layout` 是下方面板副本 |
| 4 | — | 旧接口已 **404**；旧页面路径 `/skins/etaoerp/…` 仍 200，但为无采购页签的降级变体 |

同一迁移还影响下游：采购对账/保存基线使用的客户询价列表接口
`/services/innerEnquiry/yewuxj.ashx?action=List_Detail` 也已 404，新路径为
`/api/innerenquiry/yewuxj/actions`。不改的话，查重恢复后每次采购仍会在保存前基线被拒。

**直接失败原因**：旧适配器等待已退役的 `/services/stock/select.ashx`，而 ERP 在 `/api/stock/support/selection` 返回 200；`expect_response` 59.9 秒超时，4 次重试耗尽后抛 `INSO_QUERY_RETRIES_EXHAUSTED`。

旧适配器填的是下方副本，顶部模型为空 → 上方列表未过滤；这是次要且真实的不兼容。它的 `para` 参数本身是正确的（页签读取下方副本），这一点由 §6 的现场请求记录修正了早前判断。

只读复现证据：同一页面、同一型号下，旧适配器 59.9s 超时且旧路径 404；新适配器 0.4s 返回 1 行；人工键鼠操作得到同一行与同一分页总数。

## 2. 两笔采购单是否实际发送

**安装前：均未发送、无任何外部写入。安装并经 Owner 逐笔触发后：均已按流程发出，ERP 各一张单据，无重复。**

安装前核实（12-03 08:59）：

| 项目 | SHAHAB/149 | SHAHAB/150 |
|---|---|---|
| 型号 / 品牌 / 数量 | SRP4020FA-2R0M / BOURNS / 73 | T510X687K006AGA023 / KEMET / 20 |
| ERP 168h 内采购历史 | 无（仅 2024-07-18 一条） | 无 |
| 查重结论（真实 Reader） | `CONFIRMED / repeated=false` | `CONFIRMED / repeated=false` |
| ERP 采购单据 | 无 | 无 |
| 本地 purchase_state / write_intent | 无 / 无 | 无 / 无 |

原因：装机 EXE 构建于 11-29，早于 ERP 12-02 改版，无任何版本能在旧契约下完成查重。**没有绕过查重，也没有把查询失败当成无重复记录。**

安装后结果（12-03 09:51 / 10:10 逐笔重跑）：

| 项目 | SHAHAB/149 | SHAHAB/150 |
|---|---|---|
| ERP BillID / PENO | **6050405** / `XJ-261203-152002` | **6050409** / `XJ-261203-152006` |
| PEDate | 2026-12-03 09:56 | 2026-12-03 10:15 |
| 同型号精确查询 | 1 行（`complete/matched = true`） | 1 行（同） |
| purchase_state | `SAVED` / `PURCHASE_RECORDED` | 同 |
| Sheets | 149 行 → **发给采购** | 150 行 → **发给采购** |
| 通知 | 无 | 无 |

## 3. 是否有其他订单被阻塞

**是，但不是第 149 行特有。** 这是共享页面契约故障：任何订单的采购前查重都会以同样方式失败，第 150 行只是排在其后。按 CEO 规则，共享故障维持正常等待恢复，未越过 149 强行采购，也未改调度架构。

## 4. 告警跨模块问题是否修复

已修复。原缺陷：报价成功走 `_site_recovered("INSO")`，清掉 `_site_outages["INSO"]` 与故障时钟，令仍在持续的采购查询故障被判定「已恢复」，45 分钟计时重置，待发通知被判 `EVENT_NOT_CURRENT`。

修复后：
- 采购查询使用独立时钟 `_inquiry_query_blocked_at` 与独立事件 `program-blocked:INSO:procurement-query`（证据位 `procurement_query`）。
- 报价/TP/Research 等任何其他 INSO 读取成功，都不再清除该故障；通用 INSO 故障仍按自己的证据清除，两者互不覆盖。
- 只有查重查询自身成功（`_inquiry_query_recovered`）才撤销待发通知并保留历史记录。
- 重启后先恢复持久 incident 的时钟；报价完成走 `_resolve_faults_after_success` 时跳过采购诊断，不再把仍在受阻的事件写成“已恢复”。
- 45 分钟门槛、同故障去重、重启 + 报价完成 + 待发通知的组合场景，均有测试覆盖。
- 其他 INSO 告警行为保持不变。

## 5. 界面现在如何提示

- 异常页：`询价采购受阻 · ERP 查询重试耗尽`，并说明「采购前的 ERP 查询多次失败，待处理订单仍在队列中」及处理步骤。
- 健康摘要：`询价采购等待 ERP 查询恢复`。
- 任务中心：不再显示英文 `Research preparation requires manual handling`，改为「询价采购受阻：采购前 ERP 采购历史查询未完成，本单仍在队列；程序会自动重试，查重通过前不会提交采购。原因与处理见“异常与通知”。」

## 6. 当前生产调度是否恢复

**是。** 授权安装后（装机 `91e8048a…`），inquiry 由 559.75–570s 失败降为 **5.28s 成功**：

| 时间 | 模块 | 耗时 |
|---|---|---|
| 09:36:56 | inquiry / quotation / tp | 8.5s / 5.5s / 0.03s |
| 10:07:49 | inquiry | 5.28s |
| 10:08:04 | quotation | 15.19s |
| 10:08:22 | tp | 0.03s |

quotation 仍有逐单 `QUOTE_AGE_*` / `UPDATE_RESULT_UNCONFIRMED`，属既有业务判定，不停机、不影响采购。详见 [CEO_REPORT.md](CEO_REPORT.md)。

## 7. 交付物与未决事项

- 源码提交：见本分支最新提交（适配器 + 告警隔离 + 投影文案 + 回归测试）。
- 已安装构建：`dist\INSO_V1.7\INSO_V1.7.exe`
  - SHA256 `91e8048a322acba33e46f290d5cb9ef8f022c934d8ebcd3ae521c1a21b0b09f3`
  - 2872 个文件；清单 `.tmp/RFQ-027-INSO_V1.7-artifact-manifest-r5.sha256`（SHA256 `26946993b8dcda0cd21d4e11175d07bba53b9b0f158c23aa4cdc80bf2793e823`）；`VERIFY_RESULT = PASS`（缺失/不符/多余均为 0）；`INSTALL_RESULT = PASS`；`--self-check` 通过。
  - `r4 → r5` 仅新增粘贴入口修复：`PASTE_ENTRY_PATHS = ("/product/Import", "/skins/etaoerp/product/Import.aspx")`，并显式拒绝 `/YeWuXJ/Import`。
  - 2876→2872 的差异是 4 个 Microsoft API-set 转发 DLL（`api-ms-win-core-fibers-*`、`kernel32-legacy`、`sysinfo`），无新增文件；见 `evidence/package-delta-20261203.txt`。
  - 口径说明：2872 是**清单产品文件数**；目录递归计数为 34,468，差额是 11 组历史 `*.prev-*` 回退副本。
- 测试（按 CEO 指令不重复全量）：`tests/inso + tests/launcher` 2108 passed；`test_v12_purchase_writer.py` 84 passed；定向四文件 128 passed；`tests/research/test_inso_history.py` 15 passed；`ruff` 全过。回归失败集合在改动前后逐条相同（34/34，nodeid 见 `evidence/regression-baseline-20261203.txt`），另 1 项为沙箱阻止 PowerShell 子进程，均与本次改动无关。
- 独立 A/B 对照（CEO 要求，只读）：旧适配器 59.9s 超时、旧路径 404；新适配器 149/150 分别 1 行/共 1 条、0 行/共 0 条；人工原生键鼠操作结果逐项一致；旧页面路径为降级变体、无独立采购页。详见执行记录 §6。
- 下游读取（R2 补查）：客户询价列表旧接口同为本 404 迁移，对账/保存基线的匹配器已改到新路径；真实页面实测 0 行与 1 行均 `complete/matched=true`，保存基线恢复可用。
- 与 CEO 审核口径的差异：CEO 固定 `3f58a414` / 候选 r4 `e4a22ec1…`；r4 装机后首轮采购即暴露第三处迁移（粘贴页 302），按「材料性新缺陷」例外做了最小修复 `28b8c6d2` 并重建 r5。**r4 及更早候选不得再用于生产**，r5 为实际运行版本，已在报告中显式披露（[CEO_REPORT.md](CEO_REPORT.md) §0.1）。
- **未决（已闭环）**：两笔已于 12-03 09:52 / 10:11 实际完成，ERP 单据 6050405 / 6050409，Sheets 均回写「发给采购」，台账 `SAVED`，今日误告警 0 封。可安装、可恢复真实采购已由真实结果验证，详见 [CEO_REPORT.md](CEO_REPORT.md)。
- 遗留（不阻断）：目录内 11 组历史 `*.prev-*` 回退产物待单独立项清理；RFQ-026 两条 Owner 待办状态未变。
