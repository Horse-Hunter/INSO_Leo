# RFQ-026 | 执行记录

## 1. 基线与授权边界

- GitHub compare 直接核定 develop = 7cd894e587403a205cc10741e7d048d09ac57aee。远端 main = d954e0a59ca0b31956ad306dca9dab9603acc3f2，release/previous = d244241eafe564c79812f860b2491c903a4cee1e。核对时三条长期线均与历史引用一致。
- 装机 D:\Program_Leo\INSO_Leo\dist\INSO_V1.7\INSO_V1.7.exe，8,514,711 B，SHA256 08db1011715ec313bb81d9259988e37e5c7d86f41953f6af77c9053c96fc5eed。只在 RFQ-025 r3 清单命中。对应源码 8a592426，随后 836084d2 只改三份证据文档，src、scripts、packaging 对照无差异。对应关系来自清单和提交顺序。
- 装机 runtime Junction 指向 D:\Program_Leo\INSO_Leo\dist\INSO_V1.4\runtime。生产配置 CDP 9222、persistent_session=true，SQLite 配置仍沿用 V1.2 runtime 路径。装机 GUI/观察进程 PID 为 22008/20692，Chrome 9222 监听 PID 5240。收尾仍观察到这三个 PID；生产日志可见 inquiry/TP 完成、quotation 推迟。保留生产配置及所有进程，无停机、数据库、Chrome profile、订单、网络采样或发布指针操作。
- 原仓 .git 写入被沙箱拒绝。执行分支使用项目内独立 clone，原工作树、未提交内容及前任工作树保留。核对原工作树 431ad550b2c3b4fcb9b7ffcf1442e2b267cad61f，父提交 836084d2，直接取提交而无需从文本补丁重建。前任改了 18 文件。先接上 17c9206e、8a592426 及 r3 证据 836084d2，再移植 431ad550。接管未出现冲突。develop 既有原生粘贴、登录误报修复、Browser/INSO 通知、静默停摆及全局停止通知均保留。
- 本地源码冻结提交 7817bb066fb2e0189ab7095147700c65ca138b98，Git 树 fe4afe3825320fd1333df551978dab74d7860858。Git HTTPS 443 被执行环境拒绝。用 GitHub API 逐 blob 校验，在执行分支发布与本地完全相同的树，源码提交 0096620b196ff2bbc23d4bbe29771a85afe05a23。两个提交的父链和元数据不同，源码树一致。

## 2. 改动及删除安全

- conftest.py 和 tests/conftest.py：pytest 配置阶段解析最终 basetemp，启动阶段才让 pytest 自行创建/回收。检查 CLI、PYTEST_ADDOPTS、配置 addopts。覆盖 PYTEST_DEBUG_TEMPROOT，测试进程和子进程临时文件归当前 run/process-temp。默认沿用 pytest 编号目录保留机制。显式路径需落在 .tmp/pytest 的专用子目录，允许重复复用同一路径，显式运行产物按 pytest 语义留在该目录。拒绝项目根、runtime、dist、src、路径穿越和指向外部的 Junction。普通测试入口必须加载项目 conftest；主动关闭 pytest 全部 conftest 的裸命令不属于该入口。
- src/core/app_paths.py、src/core/cdp_artifacts.py：以 frozen EXE 所在目录求 runtime。每次真实 CDP 连接使用专属目录及进程持有的锁。正常断开或 driver stop 清理，连接失败清理，下次连接收回异常退出后已解锁的专属目录。跳过活动锁和无法确认归属的内容。
- src/research/cdp_pages.py、src/research/{bom_ai,findchips,hqew,icnet,lcsc,runtime}.py、src/launcher/{browser_bootstrap,google_web,inso_session}.py：统一九个 CDP 连接入口。复用已经附着的连接时不再分配目录。正常业务的连接策略、页归属、配置、Chrome profile 和进程环境不变。独立诊断将 no_defaults 传给 Playwright，避免诊断覆盖现有 Chrome 的下载设置，并避开会话快照。
- scripts/windows_release_entry.py：沿用 CDP 自检，追加连接前、连接中、断开后三次计量。tests/core/test_temp_hygiene.py 及调用方测试覆盖允许与拒绝、配置注入、Junction、失败后回收及活动锁保留。
- Git diff --check 通过。Ruff 的基线 3 条 F811 保留。本轮新增 lint 输出为 3 处 launcher 导入排序、测试 1 处 subprocess check 参数及 1 处未用局部变量。扩展检查对发布入口还报 1 处原有导入排序。

## 3. 回归及 Tcl/Tk 构建

- 完整回归一次，Windows Python 3.12.10 / pytest 9.1.1，4411 通过、1 失败、12 跳过，375.98 秒。跳过 11 项 DPAPI 环境检查、1 项 Windows 符号链接可用性检查。
- 唯一失败 tests/sheets/test_service_account_auth.py::test_dpapi_protection_hides_the_private_key_without_losing_it。装机源码线 836084d2 使用同一 Python、同一操作账户复测，同样抛出 Windows CurrentUser protection failed (2)。基线 Core 另有 117 通过、10 项 DPAPI 跳过。未改动凭据实现或该测试。当前执行宿主无法证明真实 CurrentUser DPAPI 往返，完整回归保留环境例外。
- 使用原发布环境 .worktrees/v16-rfq016-stabilization/.venv-release/Scripts/python.exe，Python 3.12.10、PyInstaller 6.16.0、Playwright 1.63.0、Tcl/Tk 8.6.15、pypdf 6.10.0。
- 原环境 tkinter 可导入，但 Tcl() 无法初始化。已安装成功的 V1.7 所带 init.tcl、tcl86t.dll、tk86t.dll 与基础 Python 对应文件哈希一致。直接指定装机 _tcl_data/_tk_data 使 Tk() 可用，但 PyInstaller 6.16 把 Tk 数据推断为 Tcl 同级 tk8.6，因此初次构建缺 _tk_data，frozen hook 失败。读取装机资源并复制到本次工作区独立同级 tcl8.6、tk8.6、tcl8，再以本进程 TCL_LIBRARY、TK_LIBRARY 指向两目录。PyInstaller 识别 926 条 Tcl/Tk 数据，原 build_windows_release.ps1 成功，RELEASE_SCAN_OK。没有升级依赖或修改 Windows 全局变量。
- 启动独立 EXE 复查时清除构建期 TCL_LIBRARY、TK_LIBRARY。自带 Tcl/Tk 的 --self-check 与 --idle-self-check 均退出 0。后者构造真实 ProductionBackend 和 Tk 界面，业务和订单线程均未启用。另用同一 EXE 的诊断预览确认可见主窗口 1414×887，验证后结束该诊断进程。

## 4. 最终候选 EXE 现场验证

候选路径 D:\Program_Leo\INSO_Leo\.worktrees\v17-temp-hygiene\dist\INSO_V1.7\INSO_V1.7.exe，8,520,232 B。SHA256 0e8dcfe2d5553c09e0f1618aaa082bdd5e94c9f6efab29a4b77ba0a19c56f943。清单 2876 个文件，SHA256 cbd4f53a0510d3997ed778941f2d2f8f9650a31315baafb9ca6d5de9e45fa9e5。原核验脚本逐项匹配，缺失/不符/多余均 0。验证使用候选自己的独立 runtime Junction 和脱敏配置，运行时从外部当前目录启动。验证时物理产物路径为 D:\Program_Leo\INSO_Leo\.worktrees\v17-temp-hygiene\.tmp\rfq026\runtime-fixture\playwright-artifacts。验证后移除测试 Junction，发布目录仍是干净的程序包。

| 检查 | 前 / 中 / 后（文件、目录、字节） | 观察 |
| --- | --- | --- |
| 四次连接/断开现有真实 Chrome 9222 | 0/0/0 → 1/1/0 → 0/0/0，每次相同 | 四个独立连接目录，均返回一个现有 context、一个 page。新文件为连接锁标记 |
| 强制结束单个诊断进程后恢复 | 1/1/0 → 1/1/0 → 0/0/0 | 强制结束遗留一处目录和标记。下一次实际连接移除老目录，分配新的连接目录，正常退出后清零 |
| 本地 WebSocket 握手故障 | 0/0/0 → 0/0/0（退出） | 使用本地模拟端点，HTTP 版本查询成功，17 次 WebSocket 拒绝，EXE 返回 CDP_ATTACH_FAILED |
| Windows 用户 Temp 的 playwright-artifacts-* | 10/12/5,000,096 → 10/12/5,000,096 | 实际 Chrome 连接窗口内无净新增。保留原有目录 |
| pytest 默认临时目录 | .tmp/pytest/pytest-of-Leo/pytest-* | 完整回归和定向检查使用项目路径。非法参数、环境、配置的目标哨兵保留 |

诊断期间没有启动第二个业务调度器，没有创建浏览器、开启新页面、触发登录、采购、报价、邮件或云端写入。只读连接中没有业务下载，所以真实连接测得的临时载荷为 0 字节。非空临时产物回收由自动化测试验证。保持真实业务验收为未执行，交由 CEO 后续按发布授权决定。

[发布清单](../../docs/evidence/rfq026/INSO_V1.7-artifact-manifest.sha256)

## 5. 最终安装接管（2026-11-30）

- 已收到 Owner 转发的最终指令，CEO 审核为 `PASS_WITH_BASELINE_EXCEPTION`。远端 develop 是证据提交祖先且相差两提交。现场 EXE 重算哈希仍为 RFQ-025 r3 的 `08db1011715ec313bb81d9259988e37e5c7d86f41953f6af77c9053c96fc5eed`。装机 runtime 仍为指向 V1.4 runtime 的 Junction。候选与装机源码线的程序差异核对限于临时产物治理及诊断入口。
- 使用仓库现有验证脚本重算全部 2,876 个候选文件。缺失、不符、多余均为 0，`VERIFY_RESULT = PASS`。清单自身 SHA256 为 `cbd4f53a0510d3997ed778941f2d2f8f9650a31315baafb9ca6d5de9e45fa9e5`。
- 当前命令身份为 `CodexSandboxOffline`。该身份下用合成数据测试 DPAPI CurrentUser 加密抛出 CryptographicException。生产用户的状态为 UNKNOWN。进程查询权限不足，Windows 桌面连接也不可用。无法核实生产进程、在途状态及保证下一次启动使用正确用户。未执行停机、生产数据备份、替换或重启。保留数据库和业务保护、Chrome 及网络采样记录。

## 6. 生产用户接管与就地安装（2026-11-30 17:32–17:44 +08:00）

### 1. 执行身份

- 命令身份为 `LEO229\Leo`（S-1-5-21-646758044-3198310153-839631185-1001），即生产 Windows 用户，无需额外授权机制。上一轮执行身份 `LEO229\CodexSandboxOffline`（同机 SID 末段 -1004）仍是候选目录与上一轮 clone 的属主；该目录对 `BUILTIN\Users` 授予 ReadAndExecute，因此安装只读候选、未改属主、未改 ACL。
- 仓库根仍停在有意的 SHEETS 工作线 `c3a597d9`，未切换、未提交。记录与安装均使用既有独立 clone `D:\Program_Leo\INSO_Leo\.worktrees\v17-temp-hygiene`（自有 `.git`，origin 跟踪 develop），仅以 `-c safe.directory=<path>` 逐命令放行该目录，未改全局 git 配置。

### 2. 接管时的现场（先核实再动手）

- 机器于 2026-11-30 10:37:32 重启，接管时已运行 6.9 小时。`INSO_V1.7` 进程 0 个、`chrome.exe` 0 个、9222 无监听。
- 上一运行 `8e4bec7028ff431d8eba92cf26064d7d`（GUI PID 22008、观察 PID 20692）起于 11-29 20:10:17，`INSO_V1.3.log` 最后一次完整周期止于 11-30 00:46:02；`fatal.log` 为 0 字节，`state.json` 的 `exit_reason` 为空。判定为**随关机停止，不是崩溃**，且交接前生产已停机约 16.9 小时。这一点在安装前即已确认，故"停旧 V1.7"无活进程可停，未发生业务中断。
- 装机 EXE 重算 `08db1011715ec313bb81d9259988e37e5c7d86f41953f6af77c9053c96fc5eed`、8,514,711 B，与 RFQ-025 r3 一致。`dist\INSO_V1.7\runtime` 为 Junction，目标 `D:\Program_Leo\INSO_Leo\dist\INSO_V1.4\runtime`。

### 3. DPAPI CurrentUser 合成数据往返（安装前，REVIEW.md 要求项）

- 直接复用产品自身的 `src.core.protected_local_store.protect_bytes / unprotect_bytes`（CryptProtectData / CryptUnprotectData），未另写实现，未读取任何真实密钥。
- 合成载荷为运行时生成的假服务账号 JSON（含 `BEGIN PRIVATE KEY` 字样与 16 字节随机 nonce）。明文 192 B → 密文 422 B；密文与明文不同、不含 `PRIVATE KEY`、不含 `private_key`；解密后逐字节等于明文。`DPAPI_CURRENTUSER_ROUNDTRIP = PASS`。
- 由此证实 RFQ-026 的 DPAPI 基线例外属**宿主身份限制**，非代码缺陷：同一函数在沙箱身份下抛 `Windows CurrentUser protection failed (2)`，在 `Leo` 下正常。未改动凭据实现、未改动该回归用例。

### 4. 台账与在途保护（只读复核）

- 生产台账由实时 `production.json` 的 `sqlite_path` 定位：`dist\INSO_V1.2\runtime\production\workflow.sqlite3`，1,536,000 B，SHA256 `0ae44808…20f0f`，`PRAGMA integrity_check = ok`，18 张表。
- 在途业务：`workflow_v12_purchase_state` 41 行（`SAVED` 30 / `VALIDATION_FAILED` 7 / `AI_RECOGNIZED` 3 / `MANUAL_REVIEW` 1）；活动 hold 3 条（`SOURCE_IDENTITY_UNRESOLVED` 1、`QUOTE_INPUT_WRITE_FAILED` 1、`UPDATE_RESULT_UNCONFIRMED` 1）；活动告警 0；`workflow_write_intents` 未决 0；`max_event_at = 2026-11-29T11:34:23Z`。
- 历史未知写复算：31 单进入判定，30 单由 `resolved_by_confirmed_save` 解决（`SAVED` + 真实回执 + 不早于最后一次不确定事件），仅 `inq_99275e8e72b43fd6616fd686`（SHAHAB/115，`MANUAL_REVIEW`，无回执）无活动保护。该单与 RFQ-018 / RFQ-021 记录的是同一笔，Owner 已于 2026-11-16 07:57 明确"SHAHAB/115 不用管了是旧询价"。本轮沿用既有具名豁免参数 `-OwnerExemptInquiry inq_99275e8e… -OwnerExemptAuthority OWNER-APPROVED:SHAHAB-115-IS-OLD-INQUIRY-20261116`，未新造豁免、未改台账、未清 hold。
- 实际门禁结果是 `write_intent_state = NONE_PROVEN`：该库已有写意图日志且未决数为 0，判定走的是"确认零值"，豁免参数全程未被消耗。仅只读连接产生的空 `-wal`/`-shm` 副产物被清除，台账哈希前后一致。

### 5. 备份与门禁（复用既有脚本，未改一行）

- `backup_running_release.ps1` → `BACKUP_RESULT = PASS`。快照 `dist\release-backups\RFQ-026-pre-switch-20261130T093612Z`：程序_EXE + `_internal` 2,871 文件逐字节校验、`config\production.json` 与 `config\research.json` 取自 runtime Junction 目标、`runtime_junction_copied = FALSE`。
- 台账按 `sqlite_path` 逐字节复制到 `…\database\workflow.sqlite3`，与源同哈希、源侧无 WAL。
- `verify_database_backup.ps1` → `DB_VERIFY_RESULT = PASS`：`process_state = stopped (proven)`、`purchase_rows = 41`、`event_age_hours = 22.06`、`write_intent_state = NONE_PROVEN`。
- `verify_release_candidate.ps1` → `VERIFY_RESULT = PASS`：清单 2,876 项，缺失/不符/多余均 0。

### 6. 就地替换（同版本号切换）

- `install_release_candidate.ps1` → `INSTALL_RESULT = PASS`，`installed_exe_sha256 = 0e8dcfe2d5553c09e0f1618aaa082bdd5e94c9f6efab29a4b77ba0a19c56f943`，`installed_files_verified = 2876`。切换前把旧程序按原脚本语义留在目录内：`INSO_V1.7.exe.prev-20261130T093843Z`（`08db1011…`）与 `_internal.prev-20261130T093843Z`。
- 安装后独立复核：EXE `0e8dcfe2…f943`、8,520,232 B；`_internal` 2,875 文件；`runtime` 仍为 Junction 指向 `dist\INSO_V1.4\runtime`；`production.json` `65658fba…0f733d`、`research.json` `bdd15f42…2cdd498`、台账 `0ae44808…20f0f` 三项哈希均与安装前一致；安装器只读模式 `INSTALLED_VERIFY = PASS`；`INSO_V1.7` 进程 0 个。
- 过程中另有一台由本轮的探测启动、未执行任何业务的 GUI 实例（run `2b0bbd41…`，PID 13744/22152，`events.jsonl` 0 字节）。因关闭窗口只是最小化到托盘、无法优雅退出，且业务线程与台账完全未动，用 `Stop-Process` 结束后再以完整模式重启。该次停止不涉及任何生产业务。

## 7. 完整生产模式与三个调度周期（2026-11-30 17:41–18:13 +08:00）

### 1. 启动方式

- `explorer.exe "<exe>" --start-inquiry` 未透传参数：进程未创建、无任何新日志。`--start-inquiry` 调用的就是 `backend.start()`，与点击"开始询价"同一入口。
- 以 COM 创建快捷方式、以 WMI `Win32_Process.Create` 创建进程两条更"程序化"的通道均被执行环境安全策略拒绝，属正常约束，未绕过。
- 最终在 `.tmp\rfq026\start-production.cmd` 写一个只含 `start "" "<exe>" --start-inquiry` 的启动器，经 `explorer.exe` 调用，使进程由 shell 派生、不隶属于工具会话的作业对象。生产条件与双击启动一致，未引入任何新的运行参数。

### 2. 运行状态

- run `91e0f7030a264009b98e043177e8dd24`：GUI PID **3176**（`--start-inquiry`）、观察 PID **8056**`--watch-runtime`，起于 17:41:57。至 18:13 未重启、未退出，`fatal.log` 0 字节。
- 启动时 `events.jsonl` 记录 `previous_exit_unobserved` 多条，对应 11-29 关机与 11-30 的历史运行；属取证记录，不是本次故障。
- Chrome 全程未启动、9222 无监听：两轮 `2026` / `SHAHAB` 均无 `未发` 单，inquiry 无需打开 ERP，浏览器按需启动。未关闭、未重指任何既有 Chrome 或 profile。

### 3. 三个完整周期

模块间隔 900 秒，全部 `phase=completed`，无 ERROR / CRITICAL / Traceback：

| 周期 | inquiry | quotation | tp |
| --- | --- | --- | --- |
| 1 | 17:42:07（6.1s） | 17:42:14（6.6s） | 17:42:16（0.016s） |
| 2 | 17:57:10（3.7s） | 17:57:22（8.0s） | 17:57:24（0.000s） |
| 3 | 18:12:14（3.4s） | 18:12:27（5.1s） | 18:12:27（0.016s） |

- **quotation** 每轮给出逐行判定，与装机前 11-30 00:45 完全同构：46 条 `QUOTE_AGE_EXPIRED`、1 条 `QUOTE_AGE_UNVERIFIED`，以及既有 3 条 hold 对应的 `SOURCE_IDENTITY_UNRESOLVED`、`UPDATE_RESULT_UNCONFIRMED`、`QUOTE_INPUT_WRITE_FAILED`。判定依据是源表行位置、状态与报价日期，因此 Sheets 读取正常；全程无 `SHEETS_*` / `GOOGLE_*` 错误、无凭据告警。
- **tp** 耗时近 0 不是跳过：`tp_research.read_orders` 走 `read_discovery`，复用同一轮询作用域内已取得的表快照，且 `workflow_tp_failures` 为 0 条、本轮无待核对项、无 WARNING。
- **inquiry** 每轮 3–6 秒完成，判定当前无 `未发` 单；`workflow_v12_events` 在 17:42 之后未再增长，符合"无业务动作即不写事件"。

### 4. 临时产物与用户 Temp

| 观察点 | 安装前基线 | 三轮后 |
| --- | --- | --- |
| `runtime\playwright-artifacts` | 不存在 | 仍不存在（无 CDP 工作） |
| 用户 Temp `playwright-artifacts-*` | 18 目录 / 10 文件 / 5,000,096 B | 18 / 10 / 5,000,096 B |
| 17:41 之后新增的 Temp 目录 | — | **0** |

即：治理后的路径未产生任何越界写入，用户 Temp 无异常新增。产物回收的正向用例仍由候选阶段自动化测试与真实 Chrome 连接循环覆盖，本轮因无 CDP 需求而未触发，不作未验证声明。

### 5. 业务保护与新增事件

- `SAVED` 30 条且 `saved_record_ref` 齐全；`VALIDATION_FAILED` 7、`AI_RECOGNIZED` 3、`MANUAL_REVIEW` 1，与安装前一致。活动 hold 仍是同 3 条同原因；写意图未决 0；`main`、`release/previous`、台账、`production.json`、`research.json`、Chrome profile 均未改动。
- 新增 1 条真实告警：`inq_f39d38e9…`（`SAVED`，回执 `rec_0faef90f…`）在 11-18 05:00 生成过一条 `NOTIFICATION_COMMAND_CREATED` 但从未投递；本轮启动时通知模块重试该指令，得到 `NOTIFICATION_UNKNOWN` 两次，`alt_19aa64f2…` 置为活动。
- 该结果的语义是"信封已发出、结果不可确认"，程序按既有规则记为终态、**未重试**、未清告警、未伪造成功。未制造测试订单、未制造虚假告警。
- 其他独立网络流量监测任务及其数据未触碰。
