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
