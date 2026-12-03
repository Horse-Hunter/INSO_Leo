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
