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
  （§6 现场 A/B 修正：未选中行时页签读取的是下方面板副本，`para` 其实正确；直接失败原因是旧接口 404，上述第 4 点仅在“已选中其他行”时成立。）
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

## 6. CEO 要求的独立 A/B 对照（2026-12-02 23:03–23:20，只读）

条件：同一 `LEO229\Leo` 账号、同一生产 Chrome（PID 11364，9222）、同一原生业务询价文档（`/YeWuXJ/List`，即生产 iframe 加载的同一文档）、同一型号 `SRP4020FA-2R0M`。本轮未发采购、未改源码、未重建、未覆盖 EXE。请求摘要只保留路径与业务参数；页面身份头、Cookie、Token 均未记录。

### 6.1 旧版适配器（独立检出 `7e3ddbc6`，不含修复）→ 复现失败

| 项目 | 实测 |
|---|---|
| 落地页面 | `/YeWuXJ/List`，标题 `1.业务询价`，`#DetailField_FenLan=PartNo` |
| 旧适配器填入的框 | 下方面板副本 `#DetailFieldValue_layout` = `SRP4020FA-2R0M` |
| 顶部搜索模型 | `#DetailFieldValue` 仍为空（未被写入） |
| 页签实际发出 | `POST /api/stock/support/selection?action=Stock_VenQuote&para=SRP4020FA-2R0M&pageindex=1&pagesize=10&DetailField=PartNo&BillPage=Stock_VenQuote` → **200**；另有同页 `action_GetCount=true` → 200 |
| 旧适配器等不到 | `/services/stock/select.ashx?action=Stock_VenQuote&para=…`（该路径单独请求返回 **404**） |
| 失败环节 | `expect_response` 等待已退役的旧路径，59.9s 超时；`tab_b_id=4` 正常 |
| 结果 | `TimeoutError`；但页面已渲染 `共 1 条` 与目标行 |

关键修正：旧版失败的直接原因是**接口路径迁移**；它的 `para` 参数其实正确（下方面板副本被页签读取）。顶部搜索模型为空只导致上方列表未过滤，是次要且真实的不兼容。

### 6.2 新版适配器（`ead94f49`）→ 复现成功

| 项目 | 149 `SRP4020FA-2R0M` | 150 `T510X687K006AGA023` |
|---|---|---|
| 发出请求 | 同上新路径，`para` 为目标型号 | 同上，`para` 为目标型号 |
| 响应 | 200 | 200 |
| 返回行数 | 1 | 0 |
| 分页总数 | 共 1 条 | 共 0 条 |
| 行摘要 | id 20007510 / BillID 13219317 / Qty 0 / 2024-07-18 17:54 / YIN | 无 |
| 耗时 | 0.4s | 0.7s |

### 6.3 人工原生页面操作（真实键鼠，无脚本注入）

路径：在顶部 `#DetailFieldValue` 键入型号 → 点「查询」→ 点「采临时询价」页签 → 读网格与分页。

| 型号 | 查询后主列表 | 页签请求 | 分页 | 可见行 | 与新版适配器 |
|---|---|---|---|---|---|
| SRP4020FA-2R0M | 0 行（该型号无询价单） | `para=SRP4020FA-2R0M` → 200 | 共 1 条 | 20007510 / 2024-07-18 17:54 / Qty 0 / YIN | 完全一致 |
| T510X687K006AGA023 | 0 行 | `para=T510X687K006AGA023` → 200 | 共 0 条 | 无 | 完全一致 |

人工键入后 `#DetailFieldValue` 与 `#DetailFieldValue_layout` 的职责也得到确认：顶部框是模型，下方框是下方面板副本；点「查询」会用模型覆盖下方副本。

### 6.4 是否存在新旧页面并行或错误入口

| 入口 | 结果 |
|---|---|
| `/YeWuXJ/List` | 200，完整业务询价页（型号分栏、`#tab_b_li2`、采购页签） |
| `/innerenquiry/yewuxj/list.aspx` | 302 → `/YeWuXJ/List`，同一当前文档 |
| `/skins/etaoerp//InnerEnquiry/YeWuXJ/List.aspx` | 200 但为**降级变体**：同名标题、382,226 字节、含新接口字符串，但无 `#DetailField_FenLan`、无 `#tab_b_li2`，不能做采购查重——属错误入口，旧适配器的 `list_url` 常量仍指向它 |
| `/Stock/VenQuote/List`、`/Stock/VenQuote`、`/stock/venquote/list.aspx`、`/Stock/VenQuote/List.aspx` | 均 HTTP 错误（404），无独立采购临时询价页面 |

结论：不是两套业务系统并行，而是**同一代接口迁移**——旧接口 404、新接口 200；页面侧只有一个完整入口 `/YeWuXJ/List`，旧 skins 路径是残留的降级文档，不构成可用的第二入口。

### 6.5 对照结论

旧接口确已不适用（404），新适配器在 149/150 上的行数与分页总数与人工原生查询逐项一致；未发现新旧页面并行可用的情况。本轮无采购、无写入、无构建。

## 7. CEO R2 收尾整改（2026-12-03）

R2 结论：根因与对照证据接受（`ROOT_CAUSE_ACCEPTED / READ_ADAPTER_EVIDENCE_ACCEPTED`），仅剩告警生命周期与下游读取核对。

### 7.1 告警恢复的残余耦合（已修，未新增框架）

- `_site_recovered("INSO")` 不再对全部 INSO 恢复提前返回：通用 INSO 故障仍可由报价/TP/Research 的成功读取清除，但其模块级 `resolve_incidents` 在采购查询受阻时跳过，改由 `_resolve_faults(site=..., skip_codes=(_PROCUREMENT_QUERY_FAULT,))` 按诊断逐条结算。这样通用故障恢复独立，采购事件不被误关。
- `_inquiry_query_recovered()` 只结算自己的诊断（`_resolve_faults(reason=_PROCUREMENT_QUERY_FAULT)`），不再 `_site_recovered` 式清整站；仅当没有其他活动 INSO 故障且不在人工登录等待时，才移除为本次失败建立的 outage 条目，`_site_manual_wait` 一律不动。
- `_resolve_faults_after_success()` 对 INSO 传入 `skip_codes`。这正是 R2 指出的重启路径：重启后 `_site_outages` 为空，报价完成曾会 `_resolve_faults(site="INSO")` 把仍在受阻的采购事件持久化为已恢复。
- 恢复前先 `_hydrate_fault_diagnostics()`，确保重启后的专用时钟与诊断都来自持久 incident，而不是进程内存。
- 测试补充：重启 → 报价完成 → 通用 `INSO_WAITING_RECOVERY` 被结算、采购诊断仍活动、45 分钟通知仍可发；随后查重自身成功才转 `EVENT_NOT_CURRENT`；同一故障仍只有 1 条 incident 命令。

### 7.2 同一迁移的下游读取（已修）

- 采购对账与保存前基线 `PlaywrightReadOnlySaveReconciler` 使用的是**客户询价列表**精确查询（`PlaywrightDuplicateHistoryPage`），其匹配器仍等 `/services/innerEnquiry/yewuxj.ashx?action=List_Detail`。实测该路径已 **404**，新路径 `/api/innerenquiry/yewuxj/actions?action=List_Detail` 返回 200。若不修，即使查重恢复，每次采购都会在 `submission_baseline` 以 `RECONCILIATION_UNREADABLE` 被拒绝。
- 已把匹配器改到新路径，并排除同页只返 `{total}` 的 `action_GetCount` 兄弟请求；`EXACT_HISTORY_REQUEST_URL` 与 `research/inso_history.py` 的证据 URL 标签同步更新。
- 只读实测（真实页面）：`SRP4020FA-2R0M` → 0 行，`complete=true / matched=true`；`AMPLA1004S-R22MT` → 1 行，BillID `6048945`，同样 `complete/matched=true`。保存基线和对账读取恢复可用。

### 7.3 生产入口与下游影响核对

- 生产真实链路：登录 → 首页原生菜单 `a#iframe_YeWuXJ_menu` → `iframe#iframe_YeWuXJ_frame`，落到 `/YeWuXJ/List`；`is_inso_list_url` 接受 `/yewuxj/list`。`InsoDuplicateHistoryReader.list_url` 里的 `/skins/etaoerp/…` 只是 shell_frame 分支的元数据标签，不参与导航（R2 判断一致）。
- 受同一迁移影响的下游读取只有上述客户列表精确查询；采购粘贴导入依赖页面自身 `pasteImport`（源码中只有注释提到旧 `/services/product/import.ashx`，未硬编码请求），保存/发送由页面按钮完成，本次未改动。
- 未发现需要第二条 ERP 写路径或页面重写。

### 7.4 包数量 2876 → 2872 与回归失败基线

- 逐文件对比两版清单，减少的正好 4 个文件，均为 Microsoft API-set 转发 DLL，不是产品模块：`api-ms-win-core-fibers-l1-1-0/1-1-1`、`api-ms-win-core-kernel32-legacy-l1-1-1`、`api-ms-win-core-sysinfo-l1-2-0`；无新增文件。证据：`evidence/package-delta-20261203.txt`。
- 回归：同一命令在改动前后各跑一次，失败 nodeid **逐条相同**（34/34，`nodeids identical: True`），且 `tests/order_mail/test_inspection.py` 单独运行即通过——属多目录共进程时的环境干扰；另有 1 项 core 用例被沙箱阻止 PowerShell 子进程。早前记录的 “33” 是同一环境在另一种临时目录状态下的计数（32+1），不是代码回归。完整 nodeid 见 `evidence/regression-baseline-20261203.txt`。
- 本轮相关目录：`tests/inso + tests/launcher` 2108 passed；`tests/research/test_inso_history.py` 15 passed；定向 102 passed；`ruff` 全过。

### 7.5 最终候选

- `build/windows-release-stage-1.7/dist/INSO_V1.7/INSO_V1.7.exe`，SHA256 `e4a22ec174931ffe359e8df6c8ef384ae2f07f8b83d6b5caf3b442a5431ae807`。
- 2872 文件；清单 `RFQ-027-INSO_V1.7-artifact-manifest-r4.sha256`（SHA256 `1c1e9907…aa1e`），`VERIFY_RESULT = PASS`；`--self-check` 与发布扫描通过。
- 未安装、未覆盖生产 EXE、未晋升 main/release；等待 Owner 安装授权后复核两笔资格并按原流程执行。





## 8. 最终安装与生产恢复（2026-12-03 09:20–09:45）

- 安装前：身份 `LEO229\Leo`；生产 GUI 3176 + 观察 8056（`--start-inquiry` / `--watch-runtime`），起于 11-30；Chrome 9222 仍为 PID 11364；台账 `workflow.sqlite3` integrity ok、41 条采购记录、无未决 write intent；149/150 均为 QUEUED 且无派发证据。空闲窗口内停止两个进程（程序只有托盘退出、无 IPC，关窗仅最小化），WAL checkpoint 后哈希 `7a4dc3c1…f49a`。
- 备份：`backup_running_release.ps1` → PASS，快照 `dist\release-backups\RFQ-027-pre-switch-20261203T012253Z`（EXE `0e8dcfe2…` + `_internal` 2875 + config，runtime junction 未复制）；台账逐字节复制，`DB_VERIFY_RESULT = PASS`（stopped proven、purchase_rows 41、event_age 0.28h）。
- 首次安装：r4 清单 2872 项 PASS，`INSTALL_RESULT = PASS`，装机 `e4a22ec1…`，旧程序留 `.prev-20261203T012509Z`；runtime junction、production.json `65658fba…`、research.json `bdd15f42…`、台账哈希均未变。
- 启动后首个周期：查重通过（150 在 3 秒内 `DUPLICATE_CHECK_CONFIRMED`），全周期 80.9s，不再是 570s。**但采购在 `prepare-paste-open` 失败**：ERP 把表单的粘贴页从 `/skins/etaoerp/product/Import.aspx` 迁到 `/product/Import`（旧地址 302 到新地址），适配器仍按旧路径认 frame，15s 等不到 → `CONTROL_NOT_FOUND / PURCHASE_EXCEPTION`。
- 现场核实：`/product/Import` 仍是**客户端回填**（`pasteImport(1)` 本地 `returnSet`，无服务端 POST）；`/YeWuXJ/Import` 是**服务端建单**（`Import()` → `?action=Import` → BillID），继续列为禁止入口。149 被启动隔离为 `INTERRUPTED_UNSENT / MANUAL_REVIEW`（历史多轮查重事件），150 为 `PURCHASE_EXCEPTION / VALIDATION_FAILED`；两者均无 `SAVE_DISPATCH_ARMED` 等派发证据。
- 最小修复：`PASTE_ENTRY_PATHS = ("/product/Import", "/skins/etaoerp/product/Import.aspx")`，并显式拒绝 `SERVER_IMPORT_PATH = "/YeWuXJ/Import"`；新增两条测试。84 项采购写入测试通过。
- 二次备份/安装：`RFQ-027-pre-switch2-20261203T013430Z`（EXE `e4a22ec1…`、DB `6947d295…`，DB verify PASS）；候选 B 2872 项、EXE `91e8048a322acba33e46f290d5cb9ef8f022c934d8ebcd3ae521c1a21b0b09f3`、清单 r5 `26946993…`，`INSTALL_RESULT = PASS`，旧程序留 `.prev-20261203T013614Z`。
- 候选 B 启动于 09:36:52（GUI 16220 / 观察 24588）。09:36:56 周期：inquiry 8.5s、quotation 5.5s、tp 0.03s，调度正常；两笔因持久状态（149 MANUAL_REVIEW、150 COMPLETED）不会被自动重取。
- 实时 Sheets（独立服务账号只读）：SHAHAB 149/150 均为 `未发`。ERP 无两笔单据，无派发事件。
- 待办：程序的唯一单笔重跑入口是任务中心右键菜单「重跑采购流程」，需人工点两次；完成后复核 ERP 回执、Sheets 回写与台账。

## 9. 两笔真实采购闭环（2026-12-03 09:51–10:15）

入口：Owner 在任务中心逐行右键「重跑采购流程」（程序唯一受支持的单笔重跑入口；GUI 坐标受 DPI/遮挡影响，助手未用脚本盲点，避免误命中「安全停止」或其它订单）。两次均先写 `HUMAN_RESOLUTION_RECORDED` 再起 `DUPLICATE_CHECK_STARTED`。

| | SHAHAB/149 | SHAHAB/150 |
|---|---|---|
| 重跑起 | 09:51:31 | 10:10:40 |
| 查重 | `DUPLICATE_CHECK_CONFIRMED` | `DUPLICATE_CHECK_CONFIRMED` |
| 派发 | `SAVE_DISPATCH_ARMED` 09:52:36（仅 1 次） | `SAVE_DISPATCH_ARMED` 10:11:29（仅 1 次） |
| 对账 | `RECONCILIATION_CONFIRMED_SAVED` 09:52:43 | `RECONCILIATION_CONFIRMED_SAVED` 10:11:35 |
| 落账 | `PURCHASE_DATA_SAVED` 09:52:43 | `PURCHASE_DATA_SAVED` 10:11:35 |
| ERP BillID / PENO | **6050405** / `XJ-261203-152002` | **6050409** / `XJ-261203-152006` |
| PEDate | 2026-12-03 09:56 | 2026-12-03 10:15 |
| ERP 同型号精确查询 | 1 行，`complete/matched = true` | 1 行，`complete/matched = true` |
| Sheets 回写 | 第 149 行 → 发给采购 | 第 150 行 → 发给采购 |
| Google 写意图 | `wi_dc127b0c…` SETTLED 09:52:45 | `wi_5440e4ac…` SETTLED 10:11:37 |
| 告警 | `PURCHASE_EXCEPTION` active=0 | 两条 `PURCHASE_EXCEPTION`（CONTROL_NOT_FOUND / SAVE_OUTCOME_UNKNOWN）均 active=0 |
| 通知 | 无 | 无 |

- 对账判据（只读 ERP）：目标型号精确查询返回的新增行、`BillID` 不在提交前基线、`PEDate` 与提交时间在 30 分钟容差内、型号 `mpn_matches`。不满足即 `RECONCILIATION_UNREADABLE`，不会写 `SAVED`。
- 重复发送核对：两笔各仅 1 次派发事件、ERP 各 1 张单据；历史 `UNKNOWN` 单未重试、未补发。
- 台账：`workflow_write_intents` 未决 0 条；今日 `notification_commands` 0 条。
- 调度：10:07:49 inquiry 5.281s、10:08:04 quotation 15.187s、10:08:22 tp 0.031s；三个模块每 15 分钟正常轮转（对比旧版 559.75–570s 失败）。
- 现场：GUI 16220 / watcher 24588（候选 B），装机 EXE `91e8048a…`，Chrome 9222 仍 PID 11364，runtime junction、`production.json` `65658fba…` 未变。
- 未晋升 `main`、未改 `release/previous`、未清理历史回退副本。

## 10. 收尾与合入（2026-12-03 10:15–10:25）

- 同步 CEO 审核：`129723d0`（`R5_TECHNICAL_REVIEW_PASS / TWO_TARGET_PURCHASES_VERIFIED_FROM_EXECUTOR_EVIDENCE / DEVELOP_INTEGRATION_PENDING`），已快进到本地分支并以只读方式复核其结论。
- 源码/二进制对应：`28b8c6d2` 为 r5 构建提交（rebase 前旧哈希 `72be4112`）。rebase 只换父提交，`src` 树 `889c562f…`、`tests` 树 `0dce024e…` 逐字节相同；`git diff 28b8c6d2 HEAD -- src tests` 为空，即无源码晚于构建。r5 清单 EXE 行与装机哈希、`-VerifyInstalledOnly` 三方一致（`91e8048a…`）。
- 报告修正：`CEO_REPORT.md` §8 证据索引改用 live 哈希（`28b8c6d2` / `bd8d57dd` / `67e42807` / `927ff2db` / `129723d0`）并写明 rebase 关系；同时补上「手动重跑 ≠ 自然新单自动采购」「零告警邮件 ≠ 投递已验证」两条措辞边界。
- PR #12 合入检查：`MERGEABLE / CLEAN`；19 个文件（`src/inso`、`src/launcher`、`src/research`、`tests`、`control-room`），无二进制、无构建产物、无 `.tmp`；`develop` 是 PR HEAD 的祖先；仓库未配置 CI（无 checks）。
- 合并：PR #12 → `develop`，merge commit **33e2bafa**（10:20:22 CST）。合并后 `develop:src` 树 = `889c562f…`，与 r5 构建树一致。
- 未动：`main` = `d954e0a5`（V1.6）、`release/previous` = `d244241e`；生产进程 GUI 16220 / watcher 24588（起于 09:36:52）、装机 EXE `91e8048a…`、Chrome 9222 PID 11364 全部未变，**未重启**。
- 任务结束，转入正常生产观察：下一笔自然到达且符合条件的新单按原流程自动处理，不另造测试单；自然新单的无人值守采购仍为**未观测**项。
