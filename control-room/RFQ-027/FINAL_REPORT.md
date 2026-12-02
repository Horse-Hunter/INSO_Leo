# RFQ-027 | 执行报告（CEO R2 整改）

日期：2026-12-02（北京时间）。执行人：LEO229\Leo。分支：`codex/rfq-027-inso-query-alerts`。

## 1. ERP 查重失败的真实根因

不是登录、不是超时、不是网络，而是 **ERP 于 2026-12-02 改版，查重页面契约同时变了四处**：

| # | 旧契约（适配器假设） | 现网实际（已复现） |
|---|---|---|
| 1 | 列表查询 `/services/innerenquiry/yewuxj.ashx?action=List_Detail` | `/api/innerenquiry/yewuxj/actions?action=List_Detail` |
| 2 | 采购历史 `/services/stock/select.ashx?action=Stock_VenQuote` | `/api/stock/support/selection?action=Stock_VenQuote`，并新增同页 `action_GetCount` 计数请求 |
| 3 | `#DetailFieldValue_layout` 是查询模型 | 模型改为隐藏的 `#DetailFieldValue`；显示框只是副本，`search()` 单向复制 |
| 4 | 页签用搜索框型号发 `para` | 列表未过滤时，页签改用**列表首行**型号发 `para` |

适配器仍在 `fill` 显示框 → 隐藏模型为空 → 列表未过滤 → 页签请求 `para=AMPLA1004S-R22MT`（首行）≠ 目标 `SRP4020FA-2R0M` → `expect_response` 等不到匹配响应 → 4 次重试耗尽 → `INSO_QUERY_RETRIES_EXHAUSTED`。

只读复现证据：真实页面 `tab_b_id=4`、页签新建 `#tabs_b_panel_2/#_id_tabs_b_2`，但 60 秒内**没有任何** `select.ashx` 请求；ERP 页面身份 `CheckPageIdentity` 返回 200 OK，会话正常。修正后同一页面 0.4 秒返回 1 条 2024 年记录。装机日志只有汇总码，因为汇总码来自旧构建的重试循环。

## 2. 两笔采购单是否实际发送

**均未发送，也未产生任何外部写入。** 核实结果：

| 项目 | SHAHAB/149 | SHAHAB/150 |
|---|---|---|
| 型号 / 品牌 / 数量 | SRP4020FA-2R0M / BOURNS / 73 | T510X687K006AGA023 / KEMET / 20 |
| ERP 168h 内采购历史 | 无（仅 2024-07-18 一条） | 无 |
| 查重结论（真实 Reader） | `CONFIRMED / repeated=false` | `CONFIRMED / repeated=false` |
| ERP 采购单据 | 无 | 无 |
| 本地 purchase_state / write_intent | 无 / 无 | 无 / 无 |
| 实际发送 | 否 | 否 |

原因：装机 EXE 构建于 11-29，早于 ERP 12-02 改版，无任何版本能在旧契约下完成查重。**没有绕过查重，也没有把查询失败当成无重复记录。**

## 3. 是否有其他订单被阻塞

**是，但不是第 149 行特有。** 这是共享页面契约故障：任何订单的采购前查重都会以同样方式失败，第 150 行只是排在其后。按 CEO 规则，共享故障维持正常等待恢复，未越过 149 强行采购，也未改调度架构。

## 4. 告警跨模块问题是否修复

已修复。原缺陷：报价成功走 `_site_recovered("INSO")`，清掉 `_site_outages["INSO"]` 与故障时钟，令仍在持续的采购查询故障被判定「已恢复」，45 分钟计时重置，待发通知被判 `EVENT_NOT_CURRENT`。

修复后：
- 采购查询使用独立时钟 `_inquiry_query_blocked_at` 与独立事件 `program-blocked:INSO:procurement-query`（证据位 `procurement_query`）。
- 报价/TP/Research 等任何其他 INSO 读取成功，都不再清除该故障。
- 只有查重查询自身成功（`_inquiry_query_recovered`）才撤销待发通知并保留历史记录。
- 45 分钟门槛、同故障去重、重启后由持久 incident `first_seen` 恢复计时，均有测试覆盖。
- 其他 INSO 告警行为保持不变。

## 5. 界面现在如何提示

- 异常页：`询价采购受阻 · ERP 查询重试耗尽`，并说明「采购前的 ERP 查询多次失败，待处理订单仍在队列中」及处理步骤。
- 健康摘要：`询价采购等待 ERP 查询恢复`。
- 任务中心：不再显示英文 `Research preparation requires manual handling`，改为「询价采购受阻：采购前 ERP 采购历史查询未完成，本单仍在队列；程序会自动重试，查重通过前不会提交采购。原因与处理见“异常与通知”。」

## 6. 当前生产调度是否恢复

**否。** 生产仍是 11-29 的 EXE（旧契约），第 5、6 轮询价分别于 19:50:02、20:14:49 再次推迟（570s / 587s）。报价、TP 各自正常。未停机、未替换生产 EXE。

## 7. 交付物与未决事项

- 源码提交：见本分支最新提交（适配器 + 告警隔离 + 投影文案 + 回归测试）。
- 构建：`build/windows-release-stage-1.7/dist/INSO_V1.7/INSO_V1.7.exe`
  - SHA256 `60c238c68d4f277418f5ebe0f57d00b9dc59d5091f53a0aa035775496956da04`
  - 2872 个文件；清单 `.tmp/RFQ-027-INSO_V1.7-artifact-manifest-r2.sha256`（SHA256 `a26cac43…efee1`）；`VERIFY_RESULT = PASS`（缺失/不符/多余均为 0）；`--self-check` 通过。
- 测试：4393 passed / 1 skipped；33 failed 全部为环境或既有问题（32 项在基线代码上同样失败，1 项为沙箱阻止 PowerShell 子进程），与本次改动无关。
- **未决**：两笔采购要真正发出，必须让修复后的代码进入生产。当前未获安装授权，未覆盖生产 EXE。授权后可安装本候选，第 149、150 行会在下一轮询价按原流程完成查重、采购、ERP 对账与 Sheets 回写；无需人工补单。
