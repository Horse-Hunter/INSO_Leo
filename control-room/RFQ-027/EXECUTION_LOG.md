# RFQ-027 | 执行记录

## 1. 接管及现场访问

- 2026-12-02 北京时间核实装机 EXE SHA256 `0e8dcfe2d5553c09e0f1618aaa082bdd5e94c9f6efab29a4b77ba0a19c56f943`。Session 1 的 PID 3176 是 GUI，8056 是该 GUI 的观察进程，均起于 11-30 17:41:57。观察进程角色由当前 run 的 observer 记录确认。Chrome PID 11364 正监听 `127.0.0.1:9222`。程序目录的 runtime Junction 指向原 V1.4 runtime。
- 命令会话 `LEO229\CodexSandboxOffline` 下，合成 DPAPI CurrentUser Protect 失败，`Get-NetTCPConnection` 拒绝访问。普通端口列表确认监听。通过已运行的生产 GUI 只读查看任务中心及异常页。SQLite 使用 URI `mode=ro` 查询。随后使用原 Sheets API 适配器尝试只读核对，构建传输时返回 `GoogleSheetsAuthorizationError`，底层为授权文件访问的 `PermissionError`。生产用户本轮 DPAPI、独立 Sheets API 认证读取及 ERP 独立查询未能验证。
- 根工作树 `main` HEAD `c3a597d963ed418e45f6c7c75249bdef1b8147b4`，原有三个跟踪文件改动及大量未跟踪内容。根工作树 develop 引用为 `7cd894e587403a205cc10741e7d048d09ac57aee`。读取 GitHub 指定 develop 修订及独立本地源 `.worktrees/v17-temp-hygiene`，后者 HEAD 为 `4b0e8c1e9e29a2437ccdca0797e8b346979343b1` 且干净。另建隔离执行目录 `.worktrees/rfq027`。

## 2. 订单与现场行为

- 装机配置启用既有 Sheets API，子表范围是 2026 和 SHAHAB。12 月 2 日 18:02:13 同轮发现并入队 SHAHAB/149、SHAHAB/150。两笔持久来源快照均记录原始日期 12 月 2 日。任务中心同时显示两行，表格投影均为未发。独立云端读回仍待做。型号、完整订单标识及其他客户数据留在生产系统。
- SHAHAB/149 多轮推进到 `DUPLICATE_CHECKING`。其间排队信息 `Research preparation requires manual handling` 由工作项释放方法写入，泛指 Research 执行前准备中断。当前事件停在重复检查启动阶段，未出现 Research 开始或查重结论。
- SHAHAB/150 保持 `QUEUED / DUPLICATE_CHECK_PENDING`。源码按行顺序处理，同一轮中第 149 行重试耗尽会结束本轮，后续行未被调用。
- 截至 19:19 两笔都无本地采购状态或回执、重复检查结果及相关告警或通知。读取未决 write intent 及相关 hold 未见两笔目标命中。无本地结果无法替代 ERP 独立历史对账。
- inquiry 在 18:11:53、18:36:26、19:00:59 三次推迟，每轮耗时约 9 分半，15 分钟后再调度。quotation、TP 在这些轮次之后完成其各自调度。异常页直接显示 `V12Fault(INSO_QUERY_RETRIES_EXHAUSTED)`、三次推迟和“本次不发邮件提醒”。任务中心仅在第 149 行详情显示泛化的英文人工处理信息，页脚显示等待 INSO 恢复。
- 已按订单状态与源码连起来确认故障点为原生重复采购历史查询，具体 ERP 页面、会话或结果校验失败原因仍为 UNKNOWN。安装源码查询适配器对未确认结果有界重试，耗尽后抛出汇总码。没有到达粘贴、保存并发送或 Sheets 写回。19:15:59 原调度器又开始一次 inquiry，第 149 行处于进行中的重复核验。
- 19:25:32 第四轮 inquiry 仍因 INSO 查询受阻推迟。quotation 19:25:38、TP 19:25:41 均结束各自轮次。随后只读复核两笔均为 QUEUED，第 149 行仍为 DUPLICATE_CHECKING，第 150 行仍为 DUPLICATE_CHECK_PENDING，均无查重结论、采购状态或通知。未观察到采购调度恢复。

## 3. 通知修复与生产保护

- 装机 `src/launcher/backend.py` 的只读耗尽分支显式传入 `notify=False`。该路径只写运行态诊断，未进入持久通知队列。原程序仍按正常周期重试。
- 执行分支为询价的同一故障增加明确的采购前查询提示，并复用既有持久事件及负责人通知审核。故障持续 45 分钟且仍未恢复才可发送，重复轮次沿用同一事件，已核实恢复时撤销待发。未扩大采购或登录权限。
- 定向测试先复现缺少专用诊断，修复后调度及 GUI 245 项、故障诊断及通知台账等 89 项通过。新用例核对同一事件只有一条负责人通知、44 分钟仍等待、45 分钟进入可发审核、恢复后不可发。本轮未发送验证邮件。
- 独立构建：`.worktrees/rfq027/build/windows-release-stage-1.7/dist/INSO_V1.7/INSO_V1.7.exe`。原发布脚本的构建、frozen GUI 依赖自检和发布扫描均通过。EXE SHA256 `769eecb706ff170d6fe66875de8e2c0a218ad0c71320df8be0fd604fd98eb258`。本地清单 `.tmp/RFQ-027-INSO_V1.7-artifact-manifest.sha256` SHA256 `bf0233a440dfebf0aec07d5ba6bf22cbc3d37c8ffdb0cc0b1fa852c053c040a0`，核验 2876 项，缺失、不符、多余均为零。报 CEO 审核，未覆盖正式装机。
- 源码本地提交 `d496384e90eb8b6749fd32cfb424a6d127e55a80`。Git HTTPS 连接 443 被执行环境拒绝，改用已连接的 GitHub API 发布 `df3bfae43d89284eb022ad3d056c88962fc6fa02`，Git 树与本地逐字节一致。执行分支 `codex/rfq-027-inso-query-alerts`，未触及长期分支。
- 本次现场仅执行只读核对，并切换现有 GUI 的查看页面。未新增采购、Sheets 写回、邮件、生产进程、Chrome 会话或 SQLite 写操作。在 ERP 独立对账及完整防重复查询建立前保留现有流程与保护。

## 4. 接管复核与真实根因（LEO229\Leo，2026-12-02 19:38 起）

- 会话身份为 `LEO229\Leo`，不再是 CodexSandboxOffline。工作树 `.worktrees/rfq027` 属主仍是 CodexSandboxOffline，已登记 `safe.directory` 后正常读取；未改动其文件所有权。
- 现场：生产 `INSO_V1.7.exe` PID 3176（GUI）/8056（观察），起于 11-30 17:41；Chrome PID 11364 监听 127.0.0.1:9222；台账 `dist/INSO_V1.2/runtime/production/workflow.sqlite3`；两笔仍为 `QUEUED`（149 尝试 1 次），无 purchase_state、无 duplicate_result、无 write_intent、无 hold。
- 第 5、6 轮询价分别于 19:50:02（570s）和 20:14:49（587s）再次推迟，报价随后正常完成。装机日志只有汇总码 `INSO_WAITING_RECOVERY`，仍无底层原因。
- **真实根因（已复现，非推测）**：ERP 于 2026-12-02 改版，查重所依赖的「采临时询价」页面契约同时有四处变化：
  1. 列表查询由 `/services/innerenquiry/yewuxj.ashx?action=List_Detail` 改为 `/api/innerenquiry/yewuxj/actions?action=List_Detail`；
  2. 采购历史由 `/services/stock/select.ashx?action=Stock_VenQuote` 改为 `/api/stock/support/selection?action=Stock_VenQuote`，并新增同页的 `action_GetCount` 计数请求；
  3. 型号输入模型改为隐藏的 `#DetailFieldValue`；`#DetailFieldValue_layout` 降级为显示副本，`search()` 只把隐藏值复制到显示框。适配器仍在 `fill` 显示框，隐藏模型为空 → 列表未过滤；
  4. 页签随后用列表首行型号发 `para`，永远不等于目标型号，`expect_response` 等不到匹配响应，4 次重试耗尽后抛汇总码。
- 只读复现：`PlaywrightProcurementHistoryPage` 在真实页面上 `tab_b_id=4`、页签新建 `#tabs_b_panel_2/#_id_tabs_b_2`，但 60s 内没有任何 `select.ashx` 请求；修正后同一页面 0.4s 返回 1 条 2024 年记录。ERP 页面身份 `CheckPageIdentity` 返回 200 OK，会话本身正常。
- 业务判定（只读）：SHAHAB/149 `SRP4020FA-2R0M` 仅 2024-07-18 一条历史，168h 内无记录；SHAHAB/150 `T510X687K006AGA023` 无历史。两者 `CONFIRMED / repeated=false`。ERP 未出现两笔的采购单据，本地也无采购状态，确认**均未发送**。
- **告警跨模块缺陷（CEO 指出，已复现于代码路径）**：报价成功走 `_site_recovered("INSO")`，会清掉 `_site_outages["INSO"]` 与 `_site_fault_since`，因而清除仍在持续的采购查询故障、重置 45 分钟计时并令待发通知 `EVENT_NOT_CURRENT`。已改为独立故障：`_inquiry_query_blocked_at` 专用时钟 + 独立 incident（`program-blocked:INSO:procurement-query`）+ `procurement_query` 证据位；只有查重查询自身成功（`_inquiry_query_recovered`）才撤销。重启后由持久 incident 的 `first_seen` 恢复该时钟。
- **队列阻塞**：该故障是共享页面契约失败，不是第 149 行特有。任何订单的采购前查重都会同样失败，第 150 行只是排在其后。按 CEO 规则维持等待恢复机制，未做越过 149 强行采购或调度重构。
- 任务中心投影：`last_error` 的内部哨兵不再原样显示，改为中文说明「哪项业务受阻、为什么、下一步」；健康摘要改为「询价采购等待 ERP 查询恢复」。

## 5. 验证、候选与交付（2026-12-02 21:50）

- 定向回归：`tests/inso/test_procurement_duplicate_history.py`、`tests/inso/test_v13_quotation_read.py`、`tests/launcher/test_operation_progress.py` 全绿（36 + 65 项）。
- 全量回归按目录执行（整轮一次跑在第 22% 处被环境挂起，已改用覆盖全部目录的分段方式）：
  core 134、gui 124、inso 311、launcher 1796、workflow 1150（1 skip）、order_mail/quotation/research/sheets/v1_integration 878。
  合计 **4393 passed / 1 skipped**；33 failed 全部与本次改动无关：32 项在 `git stash` 后的基线代码上同样失败（research 的 openpyxl 临时文件删除被沙箱拦截、sheets 的既有私钥扫描告警），1 项为沙箱阻止 PowerShell 子进程的 core 用例。
- 构建仅一次（源码冻结后）：`build/windows-release-stage-1.7/dist/INSO_V1.7/INSO_V1.7.exe`，`--self-check` 与 `scan_release_artifact` 通过；EXE SHA256 `60c238c68d4f277418f5ebe0f57d00b9dc59d5091f53a0aa035775496956da04`，2872 文件。
- 清单 `.tmp/RFQ-027-INSO_V1.7-artifact-manifest-r2.sha256`，SHA256 `a26cac43ecc0258cacba3cc69c71614d575ca52af0143e04e048e27e310efee1`；`verify_release_candidate.ps1` 结果 `VERIFY_RESULT = PASS`（2872/2872，缺失、不符、多余均为 0）。
- 11-29 装机 EXE 与 12-02 上午的 `769eec…` 候选均早于本次适配器修复，已被本候选取代；未重复构建淘汰候选，未覆盖生产 EXE。


