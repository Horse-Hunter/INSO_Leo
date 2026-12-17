# RFQ-030 · CEO 独立 Review R3 · 2026-12-17 (CST)

**结论：`PASS_SOURCE_AND_OFFLINE_CANDIDATE / PRODUCTION_RECOVERY_BLOCKED`。** R3 的两项定点源码整改通过；离线开发冻结，不开 R4 全面整改、不重建、不重复全量测试。唯一后续工作是下午未知写入的受控处置、原 Windows 用户下的复产门禁和实际验收。**尚未批准实际结算、Stop、覆盖安装或业务 Start；不能宣称两项生产问题已彻底修复。** 本次先决定处置路径及恢复次序，不要求 Owner 自己搜集历史业务记录。

## 一、现场优先决策（16:24:51 唯一 GOOGLE_WRITE UNKNOWN）

### 事实与证据边界

- R3 23:19 Executor 只读复核：原 GUI 20880、observer 21884、Chrome 16560 响应，日志仍止于 16:40:52 的 GOOGLE_TAB_IDENTITY_UNCONFIRMED；SQLite quick_check OK，44 SETTLED / 1 UNKNOWN，4 active holds，收件人 251 SENT / 46 SUPPRESSED / 2 UNKNOWN。09:32、16:40 两次是业务安全暂停，非已证实的进程崩溃；具体 guard 历史触发 UNKNOWN，未知写入与第二次暂停之间因果未证。
- 唯一 intent 摘要 `635781aeb7`，16:24:51.487721，GOOGLE_WRITE_UNCONFIRMED、未结算，文档摘要 `d820357f0c`；45 条 intent 均系同文档。16:24:56.410 同一源行的通知/review/item/record identity/hold 摘要 `fde2107a87`、episode 1，ROW_FAILED / effect_uncertain=true / popup_timeout=false，源状态「发给采购」。16:24:58 的 SENT 仅是告警，12-16 SAVED 为此前采购；均非本次报价回执。
- 已审原正式源码：v13_quote_update 先写 14 格，输入不明不点报价；begin_dispatch 预留 hold；google_quote_update 在实际 click **之前**领取文档意图。本笔同文档、时间强相关，原生更新为较强候选而非已证身份，hold 不证明点击或效果。意图表不存行/范围/动作/回执，当前表值不能替代历史版本。R3 搜索本地日志及留档未找到同期回执，原会话最小化且执行环境未能读取版本历史/ERP 原记录。

### CEO 决定：优先一次性受控核对，不重放、不无据结算，不把停机无限期变成研发

1. **立即执行（既有 GREEN 只读授权，不再向 Owner 索要记录）**：唯一原 Executor 接续同一隔离树。复查最新现场（不是直接采用 23:19），获取原授权 Windows 用户上下文的实际 GUI/受支持 CLI/API 能力，优先利用原合法会话的原生版本/编辑历史、已有审计渠道、ERP 同业务原记录及本地同时间证据；只读检查 16:24:40–16:25:15 CST、源行/14 格、具体动作与实际持久结果。先检查无在途交互，遵守 CDP 9222 唯一 profile/原操作 owned-target 协议，不关闭/替换不明页面，不新建浏览器或 profile，不触发外部写。若沙箱能力不足，在原已授权的 Windows 登录上下文使用可用的正常工具；不得提权绕过。集中做一次有界取证（建议 30 分钟有效操作时间，遇能力阻断即记录），不能让 Owner 手工寻找版本/ERP 资料；确需人在场的登录/权限交互才请求一个具体最小动作。输出脱敏的 intent 与外部记录关联证据、时间、准确对象/动作、结果、来源和是否尚有在途效果；缺失也明确缺哪项。
2. **正面证据判定分支**（仅当原 intent 的准确操作身份、对象和结果得到独立证据，且能排除仍在途的后发效果）：
   - `APPLIED`：外部持久记录/可信历史回执证明确已执行。仅核对本笔，严禁重做；确认报价 hold 的关联及对应业务结果，保留独立未确认的保护。
   - `NOT_APPLIED`：权威、完整且可定位该请求的证据正面证明未执行，且无残余在途操作。仅结清文档意图，不等于批准重试报价；原行 hold 保留，除非该 hold 自身经独立证据及另行授权处理。不能以「没看到记录」推断未执行。
   - R3 已证实无现成事后受控结算入口。底层 `settle(intent_id)` 并非业务核验，`confirm_dispatch` 只认可具体同次 token 与原结果，不能当成通用解锁。**CEO批准准备（不执行）仅针对精确一笔的离线审计/干跑方案**：优先复用现有 journal/hold 原语；若确需辅助工具，以独立一次性恢复工具、隔离数据库副本验证，不修改 R3 冻结生产源码。必须绑定真实 ledger/config、精确 intent ID/文档/旧状态 UNKNOWN/创建时间/预期计数、外部证据及明确 APPLIED/NOT_APPLIED 结论；原子 compare-and-set，幂等，错对象/并发/不明结果/异常全部拒绝，记录审计与前后不变量。先证明无在途并在获正常停止授权后取得一致的原状态取证备份（含 WAL 一致数据、身份/校验、哈希和计数，能保留 UNKNOWN；不冒充通过发布门禁）。将确证材料、备份证明、干跑差异和单笔实际结算授权范围一起提交审核；实际变更须有明确 Owner 授权及 CEO 核验，不许直接 SQL UPDATE、删除记录、伪造 SENT/回执或清除无关 hold。结算状态仅表示该已知效果不再不确定，审计区分实际执行与未执行。所有其他 UNKNOWN、SENT、采购、报价保护不动。
3. **不能证明则选 `STILL_UNKNOWN / RECOVERY_BLOCKED`**：永久禁止盲目续跑这一历史动作，并持续保护该文档和关联行；不以“放弃旧动作”“重启动”“已经隔了很久”释放文档锁。R3 现有事实不足以单独隔离具体行；不得把 1 UNKNOWN 改为 0 或人为跳过安装脚本。若有可验证的替代恢复路线，限于既有支持的独立无副作用/隔离模式，先证明其 startup/周期/手工/恢复不会写这个文档、重放该笔或触及其他保护；只读/部分能力不是正常生产，不得作为已恢复交付。若要正式搁置历史未知且恢复其他业务，必须先证明其外部效果停止、精确隔离边界、持久保留并阻断风险文档/行及旧动作、跨重启与既有发布门禁兼容；当前全部 45 intent 同文档、未能定位具体操作，**不批准以行级隔离或改账本状态来放行**。没有现成可靠路径即据实报告，不能继续漫无边际查因/开发；不反复要求 Owner 手工取证。
4. **复产路径选择：优先固定 R3 候选一次切换，而非旧版盲目重启再停机。** 先处理上述唯一文档意图（其他 4 holds、2 UNKNOWN 收件人照常保留），确认实际 open_write_intents=0 且其余业务不变量。独立核查 scripts/verify_database_backup.ps1:408–445，非数字、非零、OPEN_WRITE_INTENTS 均拒绝，故当前无法取得符合门禁的发布用快照。R3 的 2,876/2,876 旧程序文件回查不是数据库回滚备份。Win32_Process 合法枚举/进程路径、CurrentUser DPAPI/凭据仍未过，须在原用户正常工具环境核验，不能提权或修改检查来过关。分开记录：取证备份保存未知原状；真正发布回滚快照必须通过原验证门禁。
5. **执行顺序及权限**：先只读取证／核查权限／准备单笔干跑和维护方案 → 必要时在独立 Owner 正常 Stop 授权下正常 drain，原业务与 watcher 真退出、Chrome 保持原保护、无在途效果、WAL/SHM 一致、取证备份 → 若确证且获专笔授权，执行已审核单笔处置/复核 → 原安装/数据库/兼容/回滚门禁全部 PASS 后，另有 Owner 覆盖安装授权才安装唯一候选（不要重打包）→ 逐文件复核、正常 GUI 启动入口及既有预览自检 → Owner 单独批准业务 Start 后按原正常生产启动。上述必要各阶段可集中请 Owner 一次明确分别授权；已有明确范围授权不重复询问。遇实际失败/新 UNKNOWN 即保持原防重及现场，停止下一阶段，按原受控回退规则处理；禁止强杀 Chrome、清理保护、擅自重启旧版。无 Owner 授权/无通过证据，不执行对应动作。
6. 生产观察至少实际确认正常 GUI、调度三个模块的正常轮次及真实 Google/ERP/Chrome 身份；持久状态与通知故障显示、去重及旧 holds 不丢。在自然合法新重要询价中核对真实收件人详细报告/六源实际可得结果、价量身份、原期限及一次发送；无新单记 NOT_VERIFIED、不造单、不重发旧邮件。历史暂停具体触发只做自然观察；若再发，使用新增原因链精确定位并只修确证缺陷。目前不可承诺不再暂停或六站永远可查。生产确认后按既有规则另行合入 develop；main、previous、正式标签不移动。

## 二、源码与候选独立复核（开发冻结）

- 固定 R3 源码 `c6b12012af1086dd029b56e08237df77609a6f98`；最终证据 `16c613ffb820991d408db10c29baa4d66bf2d049`。CEO 比较确认源码→证据仅六个文档/证据路径；相对 R2 证据 `b38447798592272b29411824574f29370fd23ca1` 仅三项生产源码、一个测试文件及证据/文档变化。当前 develop 复核前 `731f8bb763a026def644da58e5111b053dc439bc`，候选领先 8、落后 0。main `22d196bb96a62311c7cb1905773d18ae1fe50e9f`、release/previous `d954e0a59ca0b31956ad306dca9dab9603acc3f2` 未移动。
- **B1 PASS：** 审读 purchase_completion.py:57–107,123–146 与 backend.py:3028–3050，真实调用内重置并绑定本次结果、确证首次状态回写/确证读取，关页后复核持久状态及 SAVED；待回写、排除、历史旧确证、取证异常不获借用。重复/人工完成还需同持久状态、不等待及无采购记录。不改变原关页/采购处理。测试使用真实 PurchaseCompletion 持久测试账本及假 Google，非仅 mock process 返回值。
- **B2 PASS：** 审读 mail_research_composition.py:73–115，本次借用 checkpoint 明确 ResearchDeferred 时持有 revoked 证据，退出清理后不让吞掉/转义的结果写入实际进度，真正完成清理的观察可保留；PageTargetCleanupError 仍优先处理。等价适配器模拟 swallowed/translated 及 cancel_cleanup 覆盖。保留原通知截止、终态收件人、防重、来源身份、SMTP、正常闲时及旧保护。本轮四个新负向反例按报告修前红、修后通过。
- R3 affected 238/238。全量 4492 = 4478 PASS + 2 FAIL + 12 SKIP + 0 ERROR；失败/跳过 nodeid 与 R2 相同，沿用 R2 **离线基线例外**（DPAPI 1 fail/11 skip、历史文字扫描 1 fail、symlink 1 skip），非 100% 全绿；DPAPI 实际装机门禁不免除。报告六项旧版回退兼容用例及 23 项 R3 场景通过。真实自然来信仍未验证，模拟 +40→+74.5 秒获得 detailed 并非实际每日市场成功率；真实无价/不可用仍应如实降级。历史暂停具体触发未证，A 仅接受诊断增强及证据上限。
- 唯一候选 EXE SHA-256 `7f1b71efc00a20432b1dfb64040f2856ac7a8bfd2e92319a67bd524ad49e5e45`。CEO 独立复算 R3_FILES SHA `26f480a18f6476c81cea1d3e4302601ae40760d1d891ee96a07b02dc3360f107`（2876 条唯一项，EXE 条目匹配）、R3_MODULES SHA `c1d00773f3dd54bc4e7e3414f876b0a74f2cff65904052b51dc111f717b59fa8`（137 条唯一项=135 modules+entry+vault），均匹配；三项改动生产源码从 GitHub 转 CRLF 计算均匹配模块清单。实际 Windows candidate 逐文件/嵌入源码/scan/self-check 与进程、测试结果为 Executor 实测报告，CEO 不能直接读实机文件或证明实际业务完成。R1/R2 候选不得装机。

## 三、交接

**唯一后续指令：** `继续执行 RFQ-030 R3 复产处置，源码及现有候选已冻结通过 CEO Review。按最新 REVIEW.md 第一节，优先自行核对并按证据分支处置 16:24:51 未知写入，完成原 Windows 用户门禁及受控复产准备；不重放、不重构、不重复构建；集中汇报确证结果及必须的授权，满足全部门禁后按获批步骤恢复。`

[固定执行日志](https://github.com/Horse-Hunter/INSO_Leo/blob/16c613ffb820991d408db10c29baa4d66bf2d049/control-room/RFQ-030/EXECUTION_LOG.md) · [R3_RESULTS](https://github.com/Horse-Hunter/INSO_Leo/blob/16c613ffb820991d408db10c29baa4d66bf2d049/control-room/RFQ-030/R3_RESULTS.json) · [历史 CEO R2](https://github.com/Horse-Hunter/INSO_Leo/blob/731f8bb763a026def644da58e5111b053dc439bc/control-room/RFQ-030/REVIEW.md)
