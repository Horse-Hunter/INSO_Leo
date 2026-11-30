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
