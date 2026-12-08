# RFQ-029 · 执行记录

2026-12-08（北京时间）。基线 `7284793fafd04032323821b793db307872175999`。独立执行分支 `codex/rfq-029-findchips-purchase-foreground`。RFQ-028 保持结案。本轮使用公开 HTTP 只读来源和本地离线测试，未使用 GUI 自动化。

## F1 · 网页厂牌和报价证据

两次抽样六个 Findchips 搜索入口，共 1,097 条报价行都含 `data-mfr`。24 条为空、2 条为 `UNKNOWN`。真实 UTC 标签为 `Unisonic Technologies Co Ltd`。官方资料补足等值名单，归一化仅折叠 Unicode、大小写及空白并按确切名单处理，保留厂牌分隔符。用例 `test_ordinary_findchips_filters_wrong_manufacturer_and_labels_price_break` 与 `test_ordinary_findchips_with_unconfirmed_brand_only_accepts_complete_model` 涵盖异厂牌相似型号、异厂牌同型号、同厂牌后缀、缺失厂牌及价格阶梯。

`18N25` 查询确曾返回 Spectrum Control `18N25W-03`。完整型号复核仍可见库存 0 和 1,009 件价阶 US$245.31。供货行随请求变化。未复核到 UTC `18N25L-TF3-T` 的 Findchips 市售报价。保留原网页属性的脱敏片段及官方型号说明见 [SOURCE_EVIDENCE.md](SOURCE_EVIDENCE.md)。

## F2 · 普通调研调用链

普通询价续程先读取 IC.net。Findchips 入口优先使用原始有效厂牌。原厂牌缺失时，只接受 IC.net 标明 `brand_source=ic.net` 的明确识别结果。仍无厂牌时，只接受完整型号。普通询价和普通读取入口明确调用 `search_for_brand`，定向用例把无厂牌过滤的 `search` 设为失败哨兵。带库存和无库存两类候选继续分别比较最低换算价并显示对应价阶。价阶数量是网站公开的价格分界，不能证明该数量可供货。原价阶选择、汇率换算、聚合优先级、其他价格来源及 TP 策略保持。

## P1 · 草稿准入

已配置新入口时，缺失 guard、缺失旧会话、缺失登录凭据、guard 创建异常和登录未成功均阻止草稿。只有成功登录或恢复、菜单及身份核验并完成新页 lease 绑定之后才可准备草稿。保留未配置新入口的旧调用兼容性。

## P2 · 页面交接和清理顺序

成功顺序为撤下旧会话引用 → 核验旧只读页身份、归属和保护状态 → 必要时确保有其他 Chrome 标签 → 关闭旧页并确认 → 新建后台页 → 原方式登录并验证菜单 → 核验新页原生归属、绑定新 lease → 草稿。原生关闭、焦点测试或业务提交均未在生产重放。

| 失败点 | 订单与资源处理 |
|---|---|
| 旧页归属不明或受保护 | 不关闭页面，隔离共享页准入，模块清理只允许分离客户端 |
| 旧页关闭异常或结果未证实 | 旧 lease 不再供任何操作使用，隔离准入，finally 不二次关闭 |
| 新后台页创建失败 | 已关闭的旧页不回退。复用 CDP 创建／清理故障分类，保留无法证明的目标，只分离客户端 |
| 普通登录失败 | 仅在原生归属、页面标记和保护状态均可核验时回收新页，回收未确认时停止后续页操作 |
| 人工挑战、菜单或会话身份不明 | 保护新页，停止当前草稿，保持可供人工核对，保留 Chrome |
| 重新绑定失败或新页归属不明 | 保留新页及原浏览器。绑定失败由调用方处理，旧 lease 不参与后续清理 |

覆盖用例包括 `test_configured_entry_guard_never_falls_back_when_factory_fails`、`test_purchase_entry_and_module_cleanup` 和 `test_failed_purchase_reattach_keeps_page_and_attachment_for_caller`。同一测试表执行失败后的订单页清理和浏览器释放，验证无草稿、无重复关闭、客户端只分离一次。

## 安全与验证

源差异无 `src/inso/`、`src/workflow/`、`src/sheets/` 和打包脚本变化。采购查重入口、写入授权、保存并发送、`SAVE_DISPATCH_ARMED`、UNKNOWN 防重、ERP 对账及 Sheets 回写保持原有路径。使用原 CDP 9222 和持久 profile。本轮生产装机 EXE 仍为 `27bcbd11`，运行进程的启动时间保留，未构建、安装、重启、造单、重放或删除备份。

集中定向回归为 **740 通过，1 跳过**，Ruff、差异检查通过。覆盖 Research Findchips、报价聚合、普通／TP 续程、市场读取及报告、后端采购入口、登录会话、页面让行、采购写入与回写、工作流和持久防重。未重跑全量测试。前轮 431 项为历史证据。

12 月 8 日采购现场抢前台的直接触发仍为 UNKNOWN。RFQ-028 仅证明旧 ERP 页重新导航可以触发离页确认。CEO 复审及 Owner 授权装机后，下一笔自然采购需同时监听 Windows 前台与 Chrome 选中标签，核对 ERP、Sheets、SQLite 及单次派发。

## R3 · 异常与通知

基于 `0a1b459bcf7143da7679bcc22308ccbd4ba43e1c`，仅调整故障分类及通知。创建、归属和关闭使用原有 CDP 分类。明确受保护及重新绑定失败各有说明，并仍作为页面归属故障执行共享停机保护。正常登录证据不足、菜单未核验、明确凭据被拒和本地缺凭据得到各自的说明。只有确认出现人工验证时才发人工验证提示。验证码控件查询歧义或无响应只证明页面核验未完成。

定向测试从 RUNNING 执行实际模块边界、finally、订单页清理、浏览器释放和通知工作流，验证资源故障停止共享业务、专属页只按原归属回收、Chrome 只分离客户端，且没有草稿或错误登录通知。确认人工验证时保留页面并生成原有人工验证通知。本轮 **93 项通过**，静态与差异检查通过。前轮 740 通过、1 跳过为已接受的历史证据。生产进程启动时间和 EXE `27bcbd11` 核验保留。

## 最终审核、构建及安装 · 2026-12-08（UTC+8）

- CEO 批准冻结提交 `73f99e70ea571e078bc8b363efccae1d31d25dbc`。Git 树 `05406cf13b18196df10512408ecf000a328e1d18`，`src` 树 `6f28f87d7a26eb0bd294ef80b4c71883300dd230`。R2 740 通过、1 跳过，R3 93 通过，沿用已审核记录。
- 采用 V1.7 正式脚本 `scripts/build_windows_release.ps1 -BuildOnly -Version 1.7` 构建一次。Python 3.12.10、PyInstaller 6.16.0、Tcl 8.6.15。候选路径为工作树下 `build/windows-release-stage-1.7/dist/INSO_V1.7/INSO_V1.7.exe`，清单为工作树下 `.tmp/RFQ-029-INSO_V1.7-artifact-manifest.sha256`。
- 初始产物共 2,871 个文件。按已验收 V1.7 清单，从构建用 Python 的标准 Tcl 目录补入 5 个 `.tm`，逐项与上一版清单核对，EXE 哈希一致。最终 2,876 个文件全部复核，无缺失、差异或额外文件。复核发布扫描、隔离依赖自检、预览自检、空闲界面自检均通过。
- 解析 PyInstaller 归档并与冻结源码编译结果逐模块核对，135 个 `src` Python 模块、启动入口以及单独打包的 `CredentialVault.psm1` 一致。
- 候选 EXE SHA-256 `350d7907045a76c36c9b53bfbce232a75569e79c84984e0bba20cc40ba174312`。最终清单 SHA-256 `2a01b321f10292ccb6c317d715c2eba22a22f64ff5a198ca411e4534cf9f1ed1`。
- 原版 `27bcbd110eecbb0c67e6fb0bee16e55f325dbba7ea152847507c88838e546dd9` 于 15:07:25 收到退出请求并正常退出，退出码 0。Owner 另行授权后执行标准安装。切换前后配置及静止 SQLite 台账逐字节一致，台账核验通过且无未决写入意图。装机 2,876 个文件复核一致，装机依赖自检和空闲界面自检通过。
- 回退快照为生产根目录下 `dist/release-backups/RFQ-029-pre-switch-20261208T071207Z`。安装器保留 `INSO_V1.7.exe.prev-20261208T071325Z` 和 `_internal.prev-20261208T071325Z`。如后续需要回退，经 Owner 授权后在静止状态恢复旧 EXE 和配套资源，按旧清单验签，保留现有业务配置和台账。已发送及结果未知订单继续按现有规则禁止自动重放。
- 15:13:48 启动新版调度。原 Chrome 9222 会话持续运行。启动时 INSO 界面曾短暂成为前台，没有观察到 Chrome 被带到前台。15:13:53 至 15:14:38，询价、报价、TP 启动轮先后完成。启动轮没有符合条件的自然采购。
- 下一笔自然采购现场验收待完成。验收项为 Windows 前台、Chrome 选中标签、ERP 保存和对账、Sheets 回写及 SQLite 单次派发。12 月 8 日采购抢前台的直接触发仍为 UNKNOWN。RFQ-028 维持结案。发布分支及历史备份保留。