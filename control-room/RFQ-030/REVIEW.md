# RFQ-030 · CEO 独立 Review R2 · 2026-12-17

**结论：`CHANGES_REQUESTED / PRODUCTION_RECOVERY_BLOCKED`。** 本轮接受历史故障调查的证据上限、诊断链、邮件截止/收件人终态修复、主要并发方向及回归归因；不要求重复追查无证据的历史触发。不接受当前候选安装：两处紧邻本轮变更的源码边界仍须修补，更紧急的是下午新增一笔未结算外部写入及 Windows 安装门禁未通过。不得以“故障已找出”或“测试大部分通过”代替恢复。

## 一、固定输入与独立核验

- R1 证据 `5073e5a0ee850509f88302ac1d86d1e80683cdc0`；R2 固定源码 `3e0bd24ca7f0b1ddc288b76bc430f162d0521246`；R2 证据 `b38447798592272b29411824574f29370fd23ca1`。已通过 GitHub 比较确认固定源码→证据提交只变 6 个文档/证据路径；与 develop `1562c39a29d743a6aa5d03c5250ac1eef2c10bac` 比较领先 6、落后 0，打包/脚本未变。main `22d196bb96a62311c7cb1905773d18ae1fe50e9f`、release/previous `d954e0a59ca0b31956ad306dca9dab9603acc3f2` 未移动。
- [R2 执行日志](https://github.com/Horse-Hunter/INSO_Leo/blob/b38447798592272b29411824574f29370fd23ca1/control-room/RFQ-030/EXECUTION_LOG.md) / [R2_RESULTS](https://github.com/Horse-Hunter/INSO_Leo/blob/b38447798592272b29411824574f29370fd23ca1/control-room/RFQ-030/R2_RESULTS.json)。CEO 独立读取清单并复算两个 SHA256：2,876 条唯一有效文件路径、137 条唯一有效模块/入口/vault 路径；两清单哈希分别匹配报告 `6b30c8cec5db1ef6caaa01c5fba6e450a4d0d000ebb3184c859fb6ecbfc3a1a8`、`7e33a53186c41796e25d777f4145bf85225f049c5ef0990754b59b720dfdc7f9`；7 个修改过的生产文件 GitHub 内容转 CRLF 后复算匹配模块清单。清单 EXE 条目 `44d759e7f92ddf7acf9f8579c4c0b7c30b942c13db73a91eb0c42092bd456493` 匹配报告。仅证明已提交清单和关键源码对应，不证明 CEO 亲自核验 Windows EXE/所有文件字节；实际打包、自检、进程及现场状态均为 Executor 测量。

## 二、R1 整改复核

### A — 诊断验收，历史触发未结案，恢复被真实未知写入阻断

Executor 报告 morning 09:32、afternoon 16:40 两次报价轮 `GOOGLE_TAB_IDENTITY_UNCONFIRMED`，GUI/observer 持续响应，没有异常退出/重启证据；两次为业务安全暂停，不是两次进程崩溃。16:22 有恢复后的新轮，谁发起恢复未知；16:24:51 同文档新增 `GOOGLE_WRITE_UNCONFIRMED`，16:40 再暂停，时间相近不能证明前者导致后者。21:03 据报原 EXE c4a8edff…、GUI 20880/observer 21884 与 Chrome 9222 不变，无后续轮；SQLite quick_check OK，44 SETTLED + 1 UNKNOWN 写入，4 active holds、2 UNKNOWN 收件人。不能以之前 39/3 的数字覆盖现在保护。

已审读实际 guard 审计及 `test_guard_to_disk`，直接/包装/清理路径通过真实 GUI 日志过滤器与文件 handler 且保留原停止/告警机制。接受 P0-A 的取证、隐私及**诊断性改进**，不再要求从不存在的历史记录还原具体标签页。不能声称故障根治，亦不能放宽真实身份或写入保护。两次历史具体 guard `HISTORICAL_TRIGGER_UNKNOWN`；新诊断用于后续自然验证。

### B — 邮件链路主体通过定向审查，剩余两点最小修正

认可 R2 在领取和逐站/会话 checkpoint 用原 command 创建时间、PENDING/SENDING/RETRYABLE_FAILURE、50ms 查询锁等待与 generation 复查；终态或截止不继续借用，普通空闲期及补充邮件政策不变。提交的实际 composition、原 wait、真实二线程、fake SMTP 差分测试有说服力：常规旧路径 two basic，新路径 mixed case 六站（模拟 +40→+74.5 秒）two detailed；119 秒领取后只完成第一站。真实网站并发、实际自然新邮件仍未验证；不能承诺永远提供六站价格。

**P0-B1（真实生产结算判据）**：`backend.py:3035-3047` 将 `PurchaseCompletion.process() is True` + **调用前** V12FlowResult.business_state 当作已结算。实际 `src/launcher/purchase_completion.py:56-92, 95-117` 的 True 是“可结束当前 INSO 页面”，不是“来源状态已确认”：`_write_back` 捕获 Google 写回异常，写入持久 `STATUS_WRITE_PENDING` 后仍返回 True；原 V12FlowResult 在 `v12_flow.py:1227-1238` 早已构造，仍可能为 PURCHASE_RECORDED。R2 的 `test_original_wait_and_worker` 将 process mock 为 True/False，无法覆盖此真实分支。修正仅借用门禁：依据 completion **之后**的持久业务状态及原有确证状态/写回结果，排除待回写、未结算或无法证明（不把 True 当回执），相同订单/本次结果关联；确认为 DUPLICATE_STOPPED/HUMAN_COMPLETED 等无待处理效果才借用。不得为此改变原正常采购/回写/关页流程或全局阻断无关历史 hold。新增真实 PurchaseCompletion + 假 Google 失败/成功路径的两端测试，证明失败后仍按原流程处理但不借用；正常路径仍 detailed。只影响新借用条件。

**P0-B2（中断不是来源失败）**：`mail_research_composition.py:78-96` / `mail_session.py:65-72` 在 borrow 时允许完成清理后的观察穿越 deadline/foreground preemption，这是合理的；但真实站点适配器会捕获异常、转化成失败结果（例：`cdp_pages.py:738` 在新建 owned target 前调用 checkpoint，`icnet.py:687-691` 会把该异常包装为 BROWSER_FAILURE，`icnet.py:804-827` 将 IcNetError 转为 SOURCE_UNAVAILABLE；其他 CDP 适配器也可能包装）。R2 borrow 的 read_complete 只看 admission，外层不再检查 budget。若在 session 初始 checkpoint 到 adapter 建页间撤销，checkpoint 已阻止读，但适配器吞掉后可能被当作实际完成的来源失败写入 progress；如果有其他有效站，则错误地展示未查询站为不可用，亦失去下一安全窗口重读机会。请在当前借用 checkpoint 包装**保留本次明确撤销/deferred 证据**，如惰性标记及清理后复核；一旦曾因 generation/期限/终态/准入而抛出 deferred，绝不把被翻译的结果当已完成，不丢弃真正已经读取且成功清理的事实。共享/owned cleanup 不明仍优先按原保护处理。不跨站重构：测试真实 adapter 错误翻译或同等可复核 seam，在撤销时模拟包装/吞掉确认不 checkpoint 假不可用；原无价/确证不可用结果、完成后自然过期与正例不变。保留 original SMTP、deadline、source identity、防重。

### C — 回归归因与装机

4,487 = 4,473 PASS + 2 FAIL + 12 SKIP + 0 ERROR。R1 安全相关四项（3 个 safe_yield、1 个 wrong-origin）已修复旧 FakePage 缺失 #YZM 识别，保留原断言与当前生产登录/关闭规则；接受。六项真实旧版兼容测试通过。R2_RESULTS 列出全部 12 跳过原因。RFQ-026 历史日志扫描命中描述合成载荷的文字，CEO 已直接检查原行及扫描测试，确认为文字命中而非发现真实凭据；接受该**既有测试异常**，不删历史或削弱测试。Symlink 跳过为既有环境限制，与本次修改无关，接受为离线例外。DPAPI 相关 11 skip + 1 fail 与 Windows 用户上下文有关，源码未变，接受为**离线基线限制**，但不代替真实装机 Windows CurrentUser/凭据及安装门禁验证；尤其 `verify_database_backup.ps1` 正确拒绝无法执行 Win32_Process 枚举的环境。当前无有效验证备份报告，生产安装禁止绕过进程检查。无需为无关历史问题扩大代码重构；仅 B1/B2 确证回归后冻结，执行受影响测试及一次全量/有证据的例外，构建一次新候选，核验清单。R2 候选 44d759e7… 已被新源码更改需求取代，禁止安装。

## 三、紧急现场处置与下一步（同一窗口、两条并行工作线但唯一 Executor）

1. **恢复工作优先于打包**：先现场只读取证 16:24:51 唯一未知 write intent 与新增报价 hold 的精确关联：原本业务操作/文档/对应行或 14 格输入与报价动作、当时请求/回执、来源表版本/改动历史、ERP 原记录及原 SQLite 事件，核查当前状态及未知影响是否能正面证明。保留原页面及所有旧保护。若可靠外部证据不能确定该 intent 的具体对象或结果，明确 UNKNOWN 与阻断，绝不凭现有单元格状态、时间接近或重启推断；不执行原写入/点击、不手改库、不清除 hold。先给出可恢复/不可恢复的具体条件。任何实际结算使用既有受控机制且有针对该笔的明确授权、证据、备份和复核；没有受控机制时报告给 CEO 决策，不发明绕过。
2. 原程序 21:03 据报仍暂停。可以只读盘点并准备恢复方案；在原 Windows 登录用户上下文确认合法进程枚举及备份门禁可用（权限受限，不从隔离环境绕过，不擅自提权、终止或启动程序）。若恢复需要 Owner 操作或明确授权，集中说明一次，区分“恢复原程序日常业务”和“安装修复版”，并明确是否存在未知写入阻断。若可证明其他只读模块安全但该文档未结算，须保持该文档写入保护，不能宣称正常生产；不要通过全局禁用功能冒充恢复。
3. 同一独立工作树完成 B1/B2 的两项窄修与必要回归；不再重复已接受 A 历史查因、测试基线、受审其他模块。固定源码/新候选、实机门禁与未知处置证据交 CEO。R2 已完成的持久检查、真实差分复演、日志等不重做，除非相关源确有变动。Owner 原意是彻底修好；真实自然新重要询价验收仍在授权试运行后，无新单不造单。
4. **本 Review 不批准 Stop/安装/Start/结算未知真实效果、不移动 main/previous/tag、不重发历史邮件或订单。** 仅只读取证与隔离修复/候选准备。待现场可安全恢复的证据、源码复核及明确 Owner 授权，再进行既有正常切换/恢复；不能因为长期停机略过未知效果保护。

R2 关闭 R1 绝大多数缺项；上述是依据本轮源码审阅新发现的精确边界，而非再一轮全面重构。执行者仅需 `继续执行 RFQ-030 R3，按 CEO 最新 REVIEW.md 优先核实下午未知写入及恢复条件，并完成两项窄修。`

历史审核：[R1 独立 Review（固定提交）](https://github.com/Horse-Hunter/INSO_Leo/blob/1562c39a29d743a6aa5d03c5250ac1eef2c10bac/control-room/RFQ-030/REVIEW.md)。
