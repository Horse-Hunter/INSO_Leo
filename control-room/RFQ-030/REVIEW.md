# RFQ-030 · CEO 独立 Review R1 · 2026-12-17

**结论：`CHANGES_REQUESTED / NOT_READY_FOR_INSTALL`。** 两个问题分别审核；接受已确认的故障分类和详细报告延迟的因果证据，**不接受“完全修复”或安装候选**。生产据 Executor 最近记录仍安全暂停；本次 CEO 通过 GitHub 核验源码/提交/测试代码/执行报告，不能独立进入 Windows、读取实际 EXE 字节/日志数据库、验证真实邮件或执行测试。因此现场数字均是 Executor 报告，而非 CEO 实机确认。

## 1. 固定审核输入

- 基线 `develop=366fc3bcb48b1e5a7aef38f1d4f93ecdd8a596d1`，候选功能提交 `3bcde2750369d05605724b0646df16e663e94772`，测试整理后 `cefd2b1c5d1e5407ba16b9e55b0f18b07909adf0`；证据提交/远端工作分支 HEAD `5073e5a0ee850509f88302ac1d86d1e80683cdc0`。CEO 核对比较：领先 3、落后 0、11 路径（6 生产源码、2 测试、3 管理/报告文件），无打包/脚本差异。正式 `main=22d196bb96a62311c7cb1905773d18ae1fe50e9f`、正式标签、`release/previous=d954e0a59ca0b31956ad306dca9dab9603acc3f2` 未动。
- [执行证据](https://github.com/Horse-Hunter/INSO_Leo/blob/5073e5a0ee850509f88302ac1d86d1e80683cdc0/control-room/RFQ-030/EXECUTION_LOG.md) · [交付报告](https://github.com/Horse-Hunter/INSO_Leo/blob/5073e5a0ee850509f88302ac1d86d1e80683cdc0/control-room/RFQ-030/FINAL_REPORT.md)。据报候选 EXE `3084314327c5383720e74348ae5ee27e6b71f2bbfd3ffb8b71ef9489bd10b8d0`，2,876 文件、135 模块；此哈希不构成 CEO 已核验二进制的证明。上次正式 EXE 保留，不能用这次候选的成功自检代替生产验证。

## 2. 已接受的事实与方向

A. 据现场 12-17 09:32:14 报价失败、09:32:17 `GOOGLE_TAB_IDENTITY_UNCONFIRMED`、09:32:18 一封安全暂停通知 SENT，GUI 20880 / observer 21884 存活、无 exit/fatal 或同期系统崩溃证据，随后无调度轮。故确认的是**业务安全暂停（并非已证明的进程崩溃）**。09:31 报价输入故障不能直接证明是同一触发原因。接受新中文诊断（`fault_diagnostics.py`）、定位字段及保留真正保护的方向；未修复暂停根因，具体 guard/底层触发仍 UNKNOWN。日志中的说法与 Owner 已收到邮件一致，未独立获取原收件箱原文。

B. 据现场 12-16 20:31:41 原通知创建、20:31:42 建任务，20:33:43/44 两收件人 basic SENT；整个 inquiry 20:30:57–20:53:32；报告 20:53:33 开始、20:54:07 READY，报告四来源 SUCCESS、一来源无有效价、一来源不可用。已证实前后台准入造成历史机会错失（具体原时点六站可用性仍 UNKNOWN）。借用既有订单间 120 秒安全等待、仅本来待处理的原重要通知、保留 120 秒兜底/15 分钟新鲜度、原 outbox/共享 browser 和禁用补充邮件，是合理最小方向。新增测试确实穿过原业务通知准备、账本和 fake QQSMTPTransport；不能把它当实机发送或完整并发集成证明。

## 3. R2 必须完成的整改（一次性，不扩张 RFQ）

### P0-A — 业务暂停的根因与安全恢复（当前仅诊断，不能关闭）

1. 现有修复 `backend.py::_google_identity_stage/_runtime_error` 和 `fault_diagnostics.py` 只改日志/展示，不改变发生同样事件后仍全业务停止的行为。对**同一次**暂停做一次有边界的调用链审计：结合现场 09:31-09:32 全部已存在日志（特别是脱敏 step/class、报价事件、页面/写入持久证据、owner/target registry 若可只读得到；不要读取密码、关闭页面或重试真实订单），逐一排除 `google_quote_update.py`、`google_web.py`、backend 退出清理处同 reason 的可能 guard。重用现有 RFQ-028/029 真实保护与 `GoogleReadTargetUnavailable`、隔离读错误、现有有界恢复；只对能**正面证明无写入、无未知、确切只读目标的暂态**修复分类/安全重新取证，真实 target/document/ownership mismatch、detach/cleanup 不明、保护页、提交/报价不确定仍硬停止。禁止基于单一 reason_code 一律放宽，禁止清除/改写历史 hold 或盲目重试。
2. 若现场证据确实不足，不猜根因：说明逐支排除结果及哪些无法排除；针对已证实的具体安全误停分支才改行为，否则保持 `HISTORICAL_TRIGGER_UNKNOWN / DIAGNOSTIC_ONLY`，将该部分列为未完全闭环。证明可通过原授权范围正常恢复业务的条件，但在 Owner 正常停/启动授权与现场门禁前不执行。务必把“程序恢复运行”和“历史触发根因已修好”区分。
3. 新 stage 字段目前仅 test synthetic LogRecord 且直接调用 `_retain_google_entry`；用已有真实日志过滤器（`src/gui/main.py::_SafeRuntimeLogFilter`）/落盘链验证实际 guard 的脱敏阶段和真实告警显示，覆盖直接、包装及清理传播的典型分支；一次告警、真实 hard hold、正常不误报、原程序退出分类不变。不能仅凭行号推断页面身份或暴露 target ID。

### P0-B — 借用窗口必须与原通知寿命、资源安全闭环

1. 可复核缺陷：`mail_research_store.py:223-242` 的借用 claim 仅在领取时查 `c.created_at` 和 recipient PENDING；`mail_research.py:274-287` 后续逐站只有通用 `review_business_job` 与 `admit_important`，后者只看窗口/停止等，未复核原通知期限/仍待发送收件人。`review_business_job` 只查 original recipient 名单/原订单（`notification_command` 返回全部收件人，不是待发送状态）。例如在第 119 秒领取、第一站跨截止、原信已按 basic 发出但 closed-row 还在，下一站仍可继续借用。此为新增加的权限范围超出声明，并抢占有限资源，不是已发现重复 SMTP。修复为借用初始和逐站/已有 checkpoint 的有界只读、同一原 command/收件人待处理与 deadline 复核，截止或已全 SENT/UNKNOWN/SUPPRESSED 不再发起新站；已开始的隔离只读按现有所有权安全退场并保存真实进度，不强杀/关他人页。不改通知 dispatch/retry 语义；PENDING/SENDING/RETRYABLE_FAILURE 的真实竞争需按原账本语义准确定义和证明，避免暂态领信本身无谓饿死研究，绝不重新发送。非借用普通空闲期/IMAP/followup/TP 保持原行为；补充邮件仍关闭。
2. `ResearchBudget.closed_row` 用 generation 使未来 checkpoint 无效，并不等待已进入的 native call 或 cleanup 完成；原 `foreground` 特意不阻塞于背景 gate。该设计不自动等同不安全，但新窗口把这种重叠从自然空闲期扩大至询价轮内，并可能嵌套报价、TP/新订单。**证明**实际原 `_wait_between_rows` 调用点只发生在已结束且安全释放的订单之间，且原页面/文档写入保护、共享 PageResourceAdmission + 精确 owned target/读资源清理足以保护真正并发（不要新建浏览器、阻塞前台节奏或动交易安全）。需覆盖 foreground 复入、窗口截止、stop/手动请求、后台在 native call 中/清理失败、同时 due quotation/TP、既有 hold、浏览器外部/他属页、跨线程竞争、现有独立服务不产生额外业务动作；证实失效停止后续站点、已开始的操作只安全收尾。若实证原门禁不能隔离，则在原边界精确修补，不把 generation 当成已排空事实。
3. 当前提交的新集成测试 `test_important_mail_during_long_inquiry_uses_only_closed_row_wait` 手工替换 `admit_important`、手工 `budget.closed_row()`、同一线程连续调用，6 次源读取后的时钟直接跳到 +75s；未经过实际 `build_mail_research` production admission wiring 或 `_wait_between_rows` 及真实并发启动/退出。日志另声称运行了完整 differential rehearsal，但没有提交其可复现脚本/脱敏机器结果。把**那次实际的生产接线差分复演**变为可运行回归（或提交同等证据），照昨日相对时间/订单/来源结果复现 before basic→after detailed，展示每站耗时/实际 120 秒门禁、完整双格式及逐收件人证据、窗口抢占/过期/终态/部分成功/全不可用、身份或新鲜度错配、重启与重复领取都不改变既有安全。若正常状态无法在真实窗口完成，明确仍可能 fallback 的条件和比例证据，不以改 timeout 掩盖。当前没有授权实际发测试邮件或重放昨日单；真实新单仍标未验证，后续自然邮件验收。

### P0-C — 候选回归/发布证据

全量 4469=4447 pass+6 fail+4 error+12 skip；报告称十 nodeid 在基线复现，补旧 commit 后 4 setup error 对应回退套件已通过。接受“报告不隐瞒”的做法，不接受全量 PASS。特别 `test_safe_yield_surfaces.py` 的三个失败正涉及被本次借用新增重叠的前台交接/关闭，不能因为同 ID 基线失败就当无安全意义。给出 baseline/candidate 同一环境同一失败断言和 class、最小复现，区分真实保护缺口、旧契约夹具错误、环境限制；如为真缺口且本次影响，闭合；若确证仅旧夹具、环境则提供等价当前保护的正/负验证。不为全绿删除/跳过/弱化断言，不顺带做无关重构。DPAPI 权限与历史 marker 同理说明；列 12 个 skip nodeid/reason，补齐回退固定对象后冻结源再运行一次全量；无关已证明的环境例外可由 CEO 逐项接受，当前未批准例外。提供最小机器可读脱敏结果（before/after、测试命令、nodeid、原因、digest、源树对应、候选文件/模块清单和自检/安装门禁的证据）；勿把本地哈希清单的哈希直接当 CEO 核验文件内容。

## 4. 下一行动与权限

继续**原 RFQ-030 独立分支/原隔离工作树**，执行 R2 三项、提交 source freeze 与证据至独立分支；合并最新 CEO 文档时 preserve 所有旧工作树。不要重复无效构建；仅在源冻结并完成回归后正式构建候选。初始候选 30843143… 暂不批准安装。修正后的 source diff 和证据交 `Review RFQ-030`。若底层历史触发未知，报告如实保留并将可安全恢复/自然观察与根因结案分开，CEO 不会要求为了归因造单或使生产再次崩溃。

生产据报仍处于安全暂停。优先只读核对现场是否仍暂停、当前进程/退出意图、真实外部写入及 39 settled / 3 holds / 2 UNKNOWN recipient 等现存保护（数字是时点快照，不能以旧值代替实时核验），报告可恢复门禁。未有单独 Owner 停/启动、覆盖安装授权，**本 Review 不授权生产切换或恢复运行**。如 Owner 需要尽快恢复现行版本，先提交真实安全门禁核验再取得对应授权，不因停机时间而跳过持久保护。不得重放真实订单/邮件；不晋升 main，不动 previous/tag；既有 RFQ-028/029/历史 UNKNOWN 保留。
