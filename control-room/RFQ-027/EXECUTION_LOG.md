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
