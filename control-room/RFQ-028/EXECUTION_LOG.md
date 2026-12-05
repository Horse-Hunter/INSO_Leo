# RFQ-028 执行记录

## 1. 基线与权限

- 2026-12-03 CST。入口为指定 develop `9819f7f3de20f3347f8e51380ae6aa419109023b`，生产源码树 `889c562f344a8064f30b80b7ec7a916b2c2df80a`。核对了项目入口、CDP 规则、RFQ-027 最终审核及交接。原始工作目录有既存改动，执行使用独立 checkout。
- 本地源码提交 `737506b533526c685d45cef8bc893669043bd251`，GitHub 对应 `2dab67caecffe24718b08093d5b886630eff78a3`。两边完整 Git 树均为 `917e42c07838ba9189d5f7903229c5dc048c1b6f`，`src` 树为 `03c48ecd96886e7449f21f93db07c4accdac29fb`。
- `whoami` 为 `LEO229\CodexSandboxOffline`。CurrentUser DPAPI 合成加密失败，提示当前用户配置无法用于数据保护。WMI 进程查询拒绝访问，普通 `Get-Process` 可读到两个装机进程及 EXE 路径。装机目录可读，EXE SHA256 为 `91e8048a322acba33e46f290d5cb9ef8f022c934d8ebcd3ae521c1a21b0b09f3`，和 r5 完全一致。隔离 staging 可写。未探测实际凭据或尝试写入装机目录。
- 原端口 9222 的 HTTP 版本和浏览器级 WebSocket `Browser.getVersion` 均通过，Chrome 158.0.8127.89；本机协议列出 `background`、`focus`、`windowState`。未使用图形界面操作工具。在沙箱调用 `GetForegroundWindow` 始终为 0。未改 ACL、账户、安全设置、profile 或生产进程。

## 2. 触发链与源码

- 手动销售录入 `ProductionBackend._order_mail_worker → run_sales_header_check → maximize_order_window` 显式还原、最大化、激活 Chrome；预填上传后和 Sheets 回写后还各调用一次 `page.bring_to_front()`。这两次可在用户离开 Chrome 后发生，是源码确认的焦点抢占点。轮询路径不调用销售录入；无人值守复现的确切触发命令仍为 UNKNOWN。
- `src/launcher/sales_header.py` 移除两处预填期间的自动切回，保留手动点击销售录入时首次展示及完成后的原标签页复核。保持首次展示，因为最小化时合成页上的默认 Playwright 点击曾在稳定性等待超时；没有用未验证的 DOM 事件替换真实销售动作。
- `src/research/cdp_pages.py` 让 `Target.createTarget` 同时显式传 `background:true`、`focus:false`，覆盖询价、报价、Research、TP 的共用带所有权建页、独立读页和停泊留页。保留首个窗口按 Chrome 原生最小化参数创建，保留同一 profile、目标 ID 校验及失败清退。对现有 Chrome 的常规后台创建，CDP 协议说明缺省行为已经依赖 background，因此不能以显式字段推断找到了无人值守根因。
- ERP 粘贴为专属标签页的 DOM 对话框与 iframe，使用定位器填充和点击，未调用 OS 剪贴板或原生键鼠。共享连接保持 Chrome 和原会话，后台登录巡检禁用前台展示。手动登录按钮保留验证页展示。Research 的两个 Playwright `browser.new_page` 属于通用浏览器客户端入口，生产组合走 CDP 客户端。保留原工程的 Playwright 下载行为，避免影响 Google Web 回退读取。采购查重、保存并发送、ERP 对账、Sheets 回写和通知代码零修改。
- 定向回归改动覆盖建页参数、目标身份与清理和销售预填结束不再夺取焦点。暂存与生产目录隔离，未运行候选生产模块，未造单、重放、发送、重新登录或停止装机 r5。

## 3. 验收证据

| 场景 | 结果 |
|---|---|
| 其他应用在前台 | UNKNOWN。当前桌面无法读到有效 HWND。 |
| Chrome 最小化 | r5 与候选各三轮。原窗口 ID、完整 bounds、最小化状态一致，原页面保留。合成输入、DOM 点击、iframe 文本填充通过。 |
| 用户正在 Chrome 其他标签页操作 | UNKNOWN。当前只观察到一个最小化的现有标签页，未改变其状态。 |
| 连接、断开、专属页创建与关闭 | 在原 9222 上通过限定合成探测。每轮只新增一个有归属标签页，关闭及断开后恢复原目标集合。无有效 HWND 或真实活动标签页证据。 |
| 自然十五分钟轮询 | 只读日志确认装机 r5 在 19:05、19:20、19:35 三组询价、报价、TP 均完成。候选真实轮询及该期间前台和标签页变更为 UNKNOWN。 |

现场补验应在生产 Windows 用户桌面内进行。按五场景以 Windows 前台句柄及 Chrome 选中标签页标识采样，同时关联自然轮询起止及已归属专属目标的创建和关闭。前台句柄为 0 或标签页身份未读到时，结果记为不可判定。合成验证只在原 9222 上操作探测自建标签页。候选首次生产切换需要独立 CEO 审核和 Owner 对确切哈希授权。

## 4. 回归与候选

- 最终定向测试 363 通过，Ruff 与 git diff 检查通过。初次定向运行 2 条冻结自检测试因 Tcl 环境失败，使用已核验的 Tcl 路径后通过。
- 全量基线与候选均为 4,405 通过、7 失败、4 项测试初始化错误、14 跳过。逐一比对 JUnit 测试名称和结论完全一致。既有未过项目涉及 Tk/桌面、DPAPI/密钥标记扫描、历史回退夹具。明细保存在隔离工作目录的 .tmp/baseline.xml 与 .tmp/candidate.xml。
- 初次打包因 Tcl 环境指向旧冻结目录的改名路径，PyInstaller 未收集 Tk 数据。关闭本次独立 staging 的自检错误框，官方脚本拒收该产物。以独立的标准 Tcl/Tk 目录重试后，通过既有 BuildOnly 门禁。最终制品补齐五个已按 r5 清单核验的 Tcl 标准模块，四个 API-set DLL 由本次 PyInstaller 额外收集，较 r5 多四个文件。未修改项目打包代码。
- EXE SHA256 `cd062f1eb5a13a05bf5ec4df1d7f2eebdc4ecbc85e1f80404751efa736ee94d7`。清单 SHA256 `6c7b77e38af5eb09d1dcfc8824285d76e1c217ef10a1197268b93ee55ef14c1a`。2,876 文件，缺失、哈希不符、多余均为 0。冻结依赖自检退出码 0，发布扫描通过。在隔离副本上运行冻结预览自检，两轮均通过，未启动业务或邮件线程。
- 产物位于该独立 checkout 的 `build/windows-release-stage-1.7/dist/INSO_V1.7`；清单位于 `.tmp/RFQ-028-INSO_V1.7-artifact-manifest.sha256`。现行安装、main、release/previous 与开发基线未推进。直接 Git 网络连接被环境限制，通过 GitHub 写入同树独立执行分支。

## 5. CEO R2 现场验证交接 · 2026-12-03 CST

**状态：`DESKTOP_PREFLIGHT_BLOCKED / CODEX_EXECUTOR_STOPPED / WORKBUDDY_TAKEOVER_PENDING / NOT_APPROVED_FOR_INSTALL`。** 已查阅本分支 CEO [审核](REVIEW.md)（blob `41384c803f16d849d05d96215e30a80d4b7d23a2`，标题 R1，正文含 R2 接续要求）。

- 重新预检，实际 Windows 身份为 `LEO229\CodexSandboxOffline`。只读打开输入桌面句柄成功，`GetForegroundWindow()` 返回 `0`，因此人工选中标签页无从可靠确认。CurrentUser DPAPI 对合成数据加密失败（`CryptographicException`），本轮未读取真实凭据。
- 复核装机 r5 SHA256 `91e8048a322acba33e46f290d5cb9ef8f022c934d8ebcd3ae521c1a21b0b09f3`，既有候选 SHA256 `cd062f1eb5a13a05bf5ec4df1d7f2eebdc4ecbc85e1f80404751efa736ee94d7`。本轮在预检后停止，未启动焦点监测、旧新对照、第二调度器或候选安装，没有后台执行进程由本轮遗留。未重建候选，未改生产或晋升分支。
- WorkBuddy 是下一位唯一现场 Executor。先在原生产机器的 `LEO229\Leo` 交互桌面独立验证非零 HWND、人工选中标签页身份以及 CurrentUser 合成 DPAPI 往返。然后对现有 r5 被动订阅 `EVENT_SYSTEM_FOREGROUND`，记录时间、HWND、进程及无敏感内容的选中标签页和目标生命周期标识。关联 r5 自然轮询与连接、建页、导航、DOM 操作、关页和断开阶段，逐项区分 Windows 前台变化与 Chrome 标签页选择变化。勿将轮询的前后采样或只观察 Target 列表当作短暂激活证据。
- 在同一桌面和原 Chrome 用只读、无订单探测对照 r5 与候选，覆盖其他应用在前台、Chrome 已最小化及用户正在使用另一个 Chrome 标签页。证据显示有其他触发链才做最小源码修正。否则依据现场证据决定复用已核验候选，并如实报告未复现或仍不可判定的场景。证据提交 CEO 独立复审，取得明确安装授权前保持 r5。授权安装后观察新版自然轮询。

## 6. Codex 独立继续预检 · 2026-12-03 CST

Owner 要求由 Codex 独立完成，暂停交接。通过授权的桌面观察接口只读复核，可见当时的生产 Chrome 窗口及单一空白标签页，标题带 INSO 创建标记。该静态快照无法证明发生过 Windows 前台切换，也未识别任何人工标签页。Win32 复核明确显示命令运行线程在独立的 `CodexSandboxDesktop-*`，真实输入桌面为 `Default`。在命令执行侧，`GetForegroundWindow()` 为 0，且 `IsWindow` 无法识别桌面观察接口返回的 Chrome HWND，进程归属解析结果也为 0。进程和真实桌面处于同一 Windows Session ID 仍不能解决桌面隔离。

当前授权接口仅提供窗口或无障碍快照，未提供真实桌面的连续前台事件流。未安装监测器或把快照当作事件采集，未切换窗口、启动第二调度器、安装、重建或改动生产。解锁条件为 Codex 受支持的本地执行会话实际运行于 `LEO229\Leo` 的交互桌面，通过 R2 预检后由 Codex 本身继续，无生产安装授权变更。

## 7. Codex 本地 Windows 现场复核 · 2026-12-03 CST

- 复用 `.worktrees/rfq028` 的 `codex/rfq-028-chrome-focus`，起始 HEAD 为 `bd24e18689b95c8a4c253706bbf3063c92da8cbc`，工作树无既有改动。第 5、6 节从 GitHub 同分支执行记录恢复到本地。已核对 CEO [审核](https://github.com/Horse-Hunter/INSO_Leo/blob/codex/rfq-028-chrome-focus/control-room/RFQ-028/REVIEW.md)（blob `41384c803f16d849d05d96215e30a80d4b7d23a2`）。
- `whoami` 为 `LEO229\Leo`，Windows Session 1。Win32 实测真实前台 HWND `88346010`，进程 `msedge.exe`。CurrentUser 合成 DPAPI 往返通过。Chrome 9222 原窗口 HWND `1509130`，UI Automation 读到唯一选中标签页 Runtime ID `42.1509130.4.0.0.637`。装机 r5 和现有候选 EXE 复算 SHA256 均与第 1、4 节一致。
- 21:09:39 起在真实桌面注册被动 `EVENT_SYSTEM_FOREGROUND`，同时订阅浏览器级 CDP 目标生命周期。21:12:16 起以 UI Automation 采样选中标签页及最小化状态，21:14:29 起订阅选中标签页事件。证据只写入本工作树 `.tmp`，不记录窗口标题、页面地址、键盘输入或页面内容。
- 21:11:18–21:11:33，Chrome 保持最小化，其他应用在前台。r5 源码与现有候选源码各两轮，均在原 9222 上走连接、专属页创建、合成导航、DOM 填写、按钮、iframe 文本、关闭、断开。每轮只创建并关闭一个合成目标，原选中标签页在各阶段检查点一致。Windows 捕获一次 Edge 切至 ChatGPT，未捕获 Chrome 前台事件；窗口标识与边界及最小化状态一致。这里只验证两版源码的同桌面合成调用，候选冻结程序未启动。
- 自然轮询现场观察：21:09:39–21:29:39 的 Win32/CDP 监听正常退出，记录 7 次 Windows 前台切换，0 次切入 Chrome。21:12:46–21:12:48 有一次约 2.1 秒的 INSO GUI 前台停留，位于合成对照之外，无同期生产模块日志；原 Chrome 目标短暂 attach 后释放，不能据此确定触发者。所读装机日志末条为 21:08:34.443 的询价完成，之前报价、TP 同组亦完成。三个模块配置均为 900 秒，但采集期间没有新的轮询开始或结束记录，未判定原因。装机 GUI PID 16220 与其观察器 PID 24588 仍在运行。窗口内无可关联的自然轮询，生产抢焦点及其根因仍未判定。
- Chrome 前台场景等候两次，均未检测到原生产 Chrome 窗口进入前台，因此这一场景未执行探测，未改变其窗口状态。UIA 采样仍读到原选中标签页，选中事件订阅 21:14:29–21:25:49 无事件；事件源未经手动换页验证。Windows 前台事件与 Chrome 选中标签页证据分别判定。收尾确认原页面目标仍在，新增的四个合成目标均已清理。
- 证据（工作树内）：`.tmp/focus-monitor-20261203-local.jsonl`、`.tmp/rfq028-local-ab.jsonl`、`.tmp/rfq028-selection-monitor.jsonl`、`.tmp/rfq028-selection-event.log`；关联复查脚本 `.tmp/rfq028-correlate.py`。执行和输入桌面均为 `Default`；候选清单 SHA256 也与第 4 节一致。未重建或安装候选，未启停装机程序或开启第二调度器。继续现场复审所需证据为新的自然轮询和 Chrome 在前台时的选中标签页对照。

## 8. Owner 确认停机与补验状态 · 2026-12-03 CST

- Owner 确认主动停止了生产运行。这解释 21:08 后的轮询日志空窗。21:43 只读复核确认装机 r5 界面进程与其观察器仍在，装机日志最后一条仍为 21:08:34.443 的询价完成。基于本次停机区间无法评估恢复运行后是否有调度停滞。
- CEO 接受真实桌面权限预检，由当前 Codex 继续。暂不启动候选或重启生产；等 Owner 恢复装机 r5 或明确授权恢复后，以被动事件监听关联一组自然轮询。原 Chrome 9222 仍在且最小化。Chrome 非最小化、用户使用其他标签页的对照及 CEO 最终审核待补。

## 9. Owner 授权现场试装 · 2026-12-03 CST

- Owner 明确要求直接安装现有 RFQ-028 候选并启动监测。既有 CEO 结论为 CHANGES_REQUESTED，现场补验及独立最终审核仍待完成，本次按 Owner 最新指示进行可回退试装。
- 安装目标为现有 `dist/INSO_V1.7`，旧 r5 EXE SHA256 `91e8048a322acba33e46f290d5cb9ef8f022c934d8ebcd3ae521c1a21b0b09f3`，候选 EXE SHA256 `cd062f1eb5a13a05bf5ec4df1d7f2eebdc4ecbc85e1f80404751efa736ee94d7`。候选清单 2,876 项已重新逐文件核验通过。旧版界面和观察器 PID 16220/24588 仍在，轮询由 Owner 停止。只读 SQLite 快速检查为 ok，未结算写意图为 0。
- 切换前需正常退出旧程序，核对完整回退快照及静止台账备份。由原安装脚本只替换程序文件，沿用原运行配置和 Chrome 9222，保留已有业务保护。本次只启动常规运行并观察调度，未获授权的单笔人工派发或重跑不在范围内。
- 回退快照路径：D:\Program_Leo\INSO_Leo\dist\release-backups\RFQ-028-pre-switch-20261203T134741Z。

- 旧 GUI 与观察器已正常退出。DB_VERIFY_RESULT = PASS，未结算写意图 0。INSTALL_RESULT = PASS，装机 2,876 项校验一致，配置与台账切换前后逐字节相同。Chrome 9222 前台监听从 21:48:50 起已就绪。将在装机依赖及空闲界面自检均通过后，用旧版同一入口启动单一实例。

- 装机依赖和空闲界面自检均退出 0；空闲界面已渲染，业务及订单线程当时均未启动。21:50:13 按既有 `--start-inquiry` 入口启动，GUI PID 17960、观察器 PID 23164，Chrome 9222 仍为 PID 11364。启动轮询价和 TP 完成，报价记为 `deferred / GOOGLE_WAITING_RECOVERY`。21:52 另有一组询价、报价、TP 完成；报价日志仍有 `QUOTE_INPUT_WRITE_FAILED`，同错误亦见于旧版 21:08。21:51 后只读查询台账开放写意图为 0，未人为重放订单。
- Owner 确认 21:51:22 进入 Chrome 并选标签页是本人操作，另报告当天已两次手动登录 Google、仍发生抢前台。另一次实测为 21:52:12.887，报价轮内 Chrome 从最小化进入 Windows 前台，原选中标签页采样未变；至 21:52:14.180 回到 INSO，持续 1.293 秒。此事件发生在下一次可见 CDP attach 和建页之前，且首次写入失败在 21:52:14.300 记入日志。21:52:32 另有同 Chrome 进程窗口进入前台，归因未判定。已排除把已确认的 21:51 人工切换归为程序。确切浏览器命令、登录与焦点因果仍无证明，本次试装焦点验收未通过。
- 21:53:37–21:53:43，在同一生产 Chrome 最大化、ChatGPT 保持前台的间隔，r5 源码与候选源码各一轮合成探测。两轮均完成连接、独有页创建、导航、DOM 填写与 iframe、关闭、断开，Windows 前台保持、所选原标签页标识一致、原目标集合恢复。未直接触碰 Google 登录标签页。用户使用 Chrome 标签页时的完整两版并行条件对照仍待补。

## 10. Google Sheets 恢复等待复核 · 2026-12-03 CST

- 装机脱敏日志确认 15:29:48（r5）和 21:50:47（RFQ-028）两次 `GOOGLE_WAITING_RECOVERY`，均在报价模块，原因字段仅有 `V12Fault`。报价轮标记推迟，TP 随后完成。新版 21:52:36 的报价轮标记完成，并仍有个别行的写入失败。Owner 确认两次手动登录；历史日志无法断定每次验证的具体挑战、认证失效原因或与窗口激活的因果。Chrome 9222 的浏览器进程早于这两次事件启动，未见进程更换；只读核查未见临时会话启动标志或 Google 专用的清除 Cookie 配置。未读取 Cookie 或凭据。
- 修复已证实的诊断缺口。恢复等待日志保留脱敏的源 `V12Fault` 稳定码；在明确识别到浏览器登录或访问权限要求时，异常与通知页指导用户在原 Chrome 完成核验。通用等待提示保留证据限制。未调整浏览器登录策略、代理、轮询或外部写入。四个定向测试文件共 92 通过，Ruff 与 `git diff --check` 通过。此补丁为待审源码，正在运行的装机 EXE 仍为第 9 节试装哈希。

- 22:07:08 定时询价按 21:52:08 完成后的 900 秒启动，22:07:12 完成。22:07:36–22:08:01 报价完成（期间个别行 `QUOTE_INPUT_WRITE_FAILED`），22:08:01 TP 完成。首组完整定时轮排除了本窗口内的调度停滞。
- 22:07:57.006–22:07:57.054 报价过程中，前台从 Explorer 切入 Chrome 主窗口、同 Chrome 进程的第二 HWND，再返回 Chrome 主窗口。安静期同两版后台建页对照均未复现；这次前台切换发生在非 Google 分类目标创建后约 11 秒、关闭前约 4.5 秒。主选中标签页在该定时轮缺有效采样，Google 分类监听未发现 Google 登录或 Docs 新页面，无法归因为登录。Chrome 前台场景的主动对照在前置条件退回最小化时中止，未创建页。现场试装焦点验收未通过，触发具体命令 UNKNOWN。装机候选继续运行。待 CEO 复核试装证据和脱敏诊断源码。
- 本地证据：`.tmp/focus-monitor-rfq028-trial-20261203-214849.jsonl`、`.tmp/rfq028-selection-after-stop-20261203-214344.jsonl`、`.tmp/rfq028-trial-cdp-routes.jsonl`、`.tmp/rfq028-local-ab-restored.jsonl`。GitHub 仅同步脱敏摘要和源码，原始运行日志未上传。

- 22:10:55–22:10:56，原 Chrome 自然位于 Windows 前台、有一个现存可见标签页。补做 r5 与候选的同桌面合成对照各一轮。现存页只读检查 `document.visibilityState` 为 `visible`，两版合成页操作时均为 `hidden`，均成功执行自建页输入和 iframe 填写并清理，WinEvent 无前台切换，CDP 各记录一次创建和回收。本轮没有记录用户输入，未验证具体键鼠操作是否同时发生。已覆盖原 Chrome 非最小化且已有选中标签页的技术场景；该对照无法否定 22:07 定时报价的实际切换。原始证据 `.tmp/rfq028-live-visible-tab.jsonl`。

## 11. 前台问题再核实 · 2026-12-04 CST

- 线上候选仍为上一节的冻结版本，装机报价、TP、询价持续有定时完成记录。22:49:51 起在原 Windows 桌面与 9222 被动采集，增加窗口类、窗口所有者、根 HWND 及原生窗口显示信号。只记录进程名、窗口元数据与脱敏目标分类。
- 对照确认生产 `_v13_browser` 使用 `acquire_cdp_browser` 的默认连接参数，装机 Playwright 会在默认上下文打开 CDP 焦点模拟。前次合成对照使用 `no_defaults=True`，跳过此行为。22:52 在自建页验证，开启焦点模拟使 `document.hasFocus()` 由 false 变 true、`visibilityState` 由 hidden 变 visible，Win32 前台 HWND 保持。22:53 在自建页分别开关焦点模拟，合成 DOM alert 均被 CDP 接到并关闭，Win32 前台保持；关模拟时原生 Playwright 点击曾在稳定性检查超时。由此仅证明对照参数差异和直接切换的兼容性风险，未证明焦点模拟造成实际 Windows 抢前台。
- 两个合成探测均仅操作并清理自建标签页。继续定位实际窗口类型和相邻报价步骤；没有变更正在运行的候选。

- 23:02:27–23:02:54 自然报价轮再次复现。生产 Chrome 在 23:02:49.715 从最小化恢复至前台，23:02:49.751 一个归属原 Chrome 主窗的 `Chrome_WidgetWin_1` 子窗口短暂取得前台，.766 回到 Chrome 主窗。23:02:37–54 的唯一新增页面导航至 INSO ERP，附近未识别到 Google 登录或表格页面。报价、TP、询价均完成。子窗口的具体内容和发起者仍未验证。
- 找到并移除 ERP 下方查询中重复的原生 `fill()`，它明确把焦点移入型号字段。保留布局字段的可见检查、原生查询按钮、隐藏模型与可见布局值核对、分页和回包校验。原 9222 自建合成页面用相同焦点模拟设置对照，旧路径发出字段 `focusin`，新路径未发出，两者均设置并核对两字段及 input 事件。定向 181 项通过，Ruff 与 `git diff --check` 通过。此改动已在源码中移除一个可证聚焦动作，未经候选真实轮询验证能否消除整个 Windows 抢前台现象。
- 原始本地证据 `.tmp/rfq028-native-window-20261204-224951.jsonl`、`.tmp/rfq028-native-window-route-20261204.jsonl`、`.tmp/rfq028-query-focus-compare.jsonl`。沿用同一 Chrome、登录和装机进程，未构建或安装本次修改。

## 12. Owner 授权焦点修复试装 · 2026-12-05 CST

- Owner 授权安装 INSO 只读查询输入去焦点修复，现场验收目标为自然轮询时 Windows 前台与用户 Chrome 标签页保持。沿用原 9222、生产目录和业务保护。安装前已验证旧版正常完成周期、SQLite 快检为 ok、未结算写意图为 0。
- 本轮候选 EXE SHA256 `87a9e17f006f4b70aa083bdae1b66630385419c215462e9f525a2657310e9b13`，清单 SHA256 `eaf3047eda7f2b709d1cdbf1976826449f2618f19978eb1503c226b67fbe0d18`，2,876 项逐文件校验通过。BuildOnly、冻结依赖自检、产物扫描通过。程序回退快照已通过，作业在检测旧版通过托盘正常退出后验证静止台账并安装。

- 10:14 旧版经托盘正常退出，程序回退快照及静止台账验证通过。安装后全部 2,876 项与候选清单一致，配置和台账在切换前后逐字节相同，两个装机自检退出 0。10:15:13 以原入口启动，GUI PID 26276，观察器 PID 27964。启动方式请求最小化，WinEvent 仍观察到一次 INSO 启动前台切换。
- 启动轮询价、报价、TP 完成，报价含实际完成回执与个别历史同型写入失败。10:16:16.677 报价期间 Chrome 进入前台，归属其主窗的子 HWND 短暂取得焦点，随后返回 Chrome 主窗。此时 INSO ERP 与 Google Docs 两种页面均在生命周期内，10:16:14 记录到一笔报价成功回执，无法从时间关系确认具体触发命令。装机后首轮焦点验收未通过，继续等待完整自然轮询。

- 10:30:26 起完整自然轮的询价、报价和 TP 均完成。Owner 告知轮询前手动打开 Chrome，并确认自然报价轮内再次被抢前台。10:31:58.124 由 Edge 切至生产 Chrome，.173 归属 Chrome 主窗、有原生 popup 样式的子窗取得焦点，.189 回 Chrome 主窗。附近 10:31:56.134 与 10:32:01.000 均为 `PRICE_UNCHANGED`。该时 INSO ERP 查询页活动，Google Docs 是既有目标，本段无可见 Google 登录页或新的 Docs 建页。未结论为具体 DOM 命令，焦点验收失败。
- 后续源码将 INSO 只读下部查询、切页控件从 Playwright 原生鼠标点击改为可见、启用控件的页面内点击。原生按钮、型号、分页、精确回包及空结果的保护照旧。原 9222 自建合成页验证三个操作均触发，禁用和隐藏控件被阻止、页面 focusin 与 Win32 前台均无变化。181 项定向测试、Ruff 和差异校验通过。下一候选未获真实报价轮验证。
- 本地脱敏证据 `.tmp/rfq028-new-trial-20261205-101233.jsonl`、`.tmp/rfq028-focus-fix-popup-metadata-20261205.jsonl`、`.tmp/rfq028-focus-fix-runtime-route-20261205.jsonl`、`.tmp/rfq028-query-controls-dom-probe-20261205.jsonl`。

- 后续候选 BuildOnly、冻结依赖检查、发布扫描及 2,876 文件清单验证通过。EXE SHA256 `9cdad2a584c79dcfb48bf9965edfce1bd0c6d14bd6127a7739b4603547bcfd2e`，清单 SHA256 `1e041d58fe900ae5cfcb9ad73ed98eaea146663e8db4c85fa04f809c57f14a02`。本次观察后未再次切换装机；现行仍为 87a9e17f 开头的输入焦点候选。验收需要新候选在真实报价期间保持其他应用前台，同时完成询价、报价和 TP。

## 13. Owner 授权只读查询控件修复试装 · 2026-12-05 CST

- Owner 明确授权安装、运行并监测，且已从托盘退出旧版。10:41 进程查询证实旧 GUI 与观察器均退出。现有装机 87a9e17f，候选 9cdad2a5 与上一节完整 SHA256 一致。启动前已挂接 WinEvent/CDP，并以只读方式观测 Chrome 选中标签页。按项目安装门禁进行静止台账核验，保留旧版及原 9222。

- 安装门禁 `DB_VERIFY_RESULT = PASS / INSTALL_RESULT = PASS`，未结算写意图 0，装机 2,876 文件复哈希一致，配置和台账切换前后逐字节相同。回退快照 `dist/release-backups/RFQ-028-dom-query-pre-switch-20261205T024157Z`。装机依赖及空闲界面自检退出 0。10:42:51 用原入口并请求最小化启动 GUI PID 26980。
- 启动轮询价、报价、TP 均完成。10:43:21.312 报价期间前台从 Edge 切到 Chrome，Chrome 子窗在 .334 短暂取得前台并返回主窗。同期原选中标签页被切到另一个标签页，随后原标签页恢复。原 9222 期间只新增一个 INSO ERP 页、未见新的 Google 页，抢焦点发生于 10:43:20.404 与 10:43:23.599 的两条 `PRICE_UNCHANGED` 之间。查询控件去原生鼠标点击后，启动轮焦点验收仍失败。

- 定时轮询价 10:58:04–10:58:10、报价 10:58:24–10:59:00、TP 10:59:03 均完成，报价存在历史同型的单行 `QUOTE_INPUT_WRITE_FAILED`。Owner 确认此轮再度抢前台。10:58:56.783，Edge 前台被归属原 Chrome 主窗的原生 popup HWND 113970612 取得，17 ms 后切到 Chrome 主窗。WinEvent 观察到选中项切换，UI Automation 采到原选中标签 ID 被 ERP 操作期间的另一标签 ID 替换，后续恢复。该自然轮未新增或打开 Google 登录页。
- 脱敏 CDP 将事件缩至同轮保留 ERP 页的第二次会话核验。首条 `PRICE_UNCHANGED` 10:58:54.604，Chrome 前台事件 10:58:56.783，ERP 页切至登录入口 10:58:56.836，回到 ERP shell 10:58:57.138。源码保留页复用 `_reopen()` 当前调用 `InsoSessionGuard.ensure_authenticated()`，会对同页执行登录入口导航。观察证明关联到这段流程，原生弹窗来源和确切触发仍 UNKNOWN。试装未通过无感验收，继续运行装机 9cdad2a5 候选，未再次切换、重启或动会话保护。
- 本地留存 Windows、Chrome 选中项和脱敏路由证据 `.tmp/rfq028-dom-focus-20261205-104123.jsonl`、`.tmp/rfq028-dom-selection-20261205-104123.jsonl`、`.tmp/rfq028-dom-route-stages-20261205.jsonl` 和 `.tmp/rfq028-dom-popup-types-20261205.jsonl`。

## 14. 离页确认的受控复现与针对性修复 · 2026-12-05 CST

- 装机仍运行 9cdad2a5，未再次切换。原 9222 自建标签页使用环回本地 HTTP 夹具，重现内嵌页面带 `beforeunload` 确认时，从 Edge 切到 Chrome 主窗与其原生子窗。第一次复现证实仅监听窗口前后快照可能漏掉短时事件。第二次旧新盲区对照均开启生产同类焦点模拟：导航离开旧页时确实收到 `beforeunload`，持续监听捕获 Windows 前台切换；沿用正常关闭已完成只读页再开新后台页，合成验证完成，既没有 `beforeunload` 事件，也没有前台事件，原 Chrome 目标集合恢复。
- 源码仅修订报价轮内 INSO 已逻辑释放的只读页重用。确认证明旧页的归属并用原回收机制关闭，再以原入口在同一 Chrome 会话创建后台页，逐笔进行真实登录/菜单/身份核验；页被保护、归属丢失或关闭未证明时保留并拒绝继续。本次未变更发布环境、授权、报价或采购写入。194 项定向回归、Ruff 和差异检查通过。
- 受控证据 `.tmp/rfq028-root-beforeunload-probe-20261205.jsonl`、`.tmp/rfq028-root-close-reopen-ab-20261205.jsonl` 和 `.tmp/rfq028-root-caption-20261205.jsonl`。原生窗标题仅保留进程内加盐摘要以比较是否相同，未保存标题正文。下一组自然轮用同一观察器与受控弹窗比较。

- 11:14 定时报价的第一笔 `PRICE_UNCHANGED` 在 11:14:15.395，第二笔在 11:14:20.335。保留 ERP 页在 11:14:17.568 回到登录入口，11:14:17.864 回到 ERP shell。11:14:17.407 实际抢前台的 Chrome 子窗与 11:09:19.511 受控 `beforeunload` 弹窗，在同一观察器中的加盐标题摘要、窗口类、主窗归属及原生样式均一致。此证据把实况与离页确认复现相连。生产未附加会处理该弹窗的调试客户端，也未进行额外的手工报价。

- 新候选 BuildOnly、冻结依赖自检、发布扫描、2,876 项哈希核验通过。候选 EXE SHA256 `27bcbd110eecbb0c67e6fb0bee16e55f325dbba7ea152847507c88838e546dd9`，清单 SHA256 `3e1ca0af6b900efb685472cb357712063514b5a7633713d0c2497bd6f86a7078`。程序回退快照已备妥，安装门禁等待 Owner 通过托盘正常退出当前版本，并再次核验静止台账。

- Owner 已正常退出旧版，静止台账、未结算写意图 0、程序回退备份均验证。装机 2,876 文件复哈希一致，配置和台账切换前后逐字节一致，两个装机自检退出 0。11:22:10 用原入口启动 27bcbd11，GUI PID 24396。回退快照 `dist/release-backups/RFQ-028-fresh-quote-pre-switch-20261205T031605Z`。
- 11:22 启动轮询价、报价、TP 均完成。报价轮两次 `PRICE_UNCHANGED` 分别通过新建的 ERP 后台页核验，两页均回收。WinEvent 无前台切换，Edge 持续在前台；Chrome 保持最小化，UI Automation 仅观察到原选中标签页，零选中变化信号。个别行仍有既有类型报价警告。新版本继续等待首组自然定时轮。

- **自然轮焦点验收通过（Edge 前台、Chrome 最小化场景）。** 11:37:24–11:38:14 定时询价、报价和 TP 均完成。报价轮两笔 `PRICE_UNCHANGED` 分别使用两个独立 ERP 后台目标，首个目标于 11:38:07.894 回收，第二个于 .908 才创建并重新走登录核验。原 9222、原窗口与选中标签保留。全过程零 Windows 前台切换、零 Chrome 选中变化信号，UI Automation 在前后及报价期间均只读到同一原标签。该轮仍有一条既有类型报价输入写入告警，单笔告警不作成功处理。现行 27bcbd11 继续运行。
- 本次自然轮脱敏证据保存在 `.tmp/rfq028-fresh-monitor-paths.json` 所指 Windows、CDP 与选中标签页记录。安装后旧弹窗触发点已经过真实启动轮与一组定时轮验证。
