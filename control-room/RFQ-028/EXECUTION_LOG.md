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
