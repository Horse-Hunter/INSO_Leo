# RFQ-026 | V1.7 最终安装执行报告（2026-11-30）

## 正在实现什么：

将已审核的临时文件治理包安装到 V1.7，并在正常生产模式下验证至少两个调度周期。

## 理想变化是什么：

生产 Playwright 产物写入 `runtime\playwright-artifacts`，连接断开后回收。inquiry、quotation、tp 按既有规则运行，继续使用现有凭据、通知和业务保护。

## 以前是什么：

现场装机 EXE SHA256 为 `08db1011715ec313bb81d9259988e37e5c7d86f41953f6af77c9053c96fc5eed`，匹配 RFQ-025 r3。装机 runtime Junction 指向 V1.4 runtime。

## 现在是什么：

`TEMP_HYGIENE_REVIEW_PASS / V1_7_INSTALLED / PRODUCTION_RUNNING`。

已由生产 Windows 用户 `LEO229\Leo` 就地安装候选。装机 EXE 现为 `0e8dcfe2d5553c09e0f1618aaa082bdd5e94c9f6efab29a4b77ba0a19c56f943`，8,520,232 B，2,876 个发布文件逐项复核通过。完整生产模式已启动（GUI PID 3176、观察 PID 8056），inquiry / quotation / tp 三个模块连续两轮完整周期无错误。runtime Junction、生产配置、SQLite 台账、业务 hold 与 UNKNOWN 保护、原有凭据机制均未改动。

## 做完了什么：

- **执行身份。** 命令身份为生产用户 `LEO229\Leo`。候选目录仍属上一轮的 `LEO229\CodexSandboxOffline`；该目录对 `BUILTIN\Users` 授予只读执行权限，故安装只读取候选，未改属主、未改 ACL。此前两个 Codex 窗口装不下去的原因即为此身份差异，不是安装脚本或候选问题。
- **DPAPI 前置项。** 复用产品自身 `protect_bytes / unprotect_bytes`，以运行时生成的合成载荷完成真实 CurrentUser 加密解密往返：192 B → 422 B，密文不含 `PRIVATE KEY`，解密逐字节还原。`DPAPI_CURRENTUSER_ROUNDTRIP = PASS`。证实 RFQ-026 的 DPAPI 基线例外是宿主身份限制，不是代码缺陷。
- **接管现场。** 接管时机器已于 10:37:32 重启，`INSO_V1.7` 与 `chrome.exe` 进程均为 0、9222 无监听。上一运行最后一次完整周期止于 00:46:02，`fatal.log` 0 字节、`exit_reason` 为空 —— 随关机停止，非崩溃；生产在交接前已停机约 16.9 小时。
- **在途保护。** 台账 `0ae44808…20f0f`，`integrity_check = ok`，41 行采购状态（`SAVED` 30）、活动 hold 3 条、活动告警 0、写意图未决 0，全部原样保留。
- **备份与门禁。** `backup_running_release.ps1` 快照 `RFQ-026-pre-switch-20261130T093612Z`（2,871 个 `_internal` 逐字节校验，`runtime_junction_copied = FALSE`）；台账逐字节复制并 `DB_VERIFY_RESULT = PASS`（`process_state = stopped (proven)`、`write_intent_state = NONE_PROVEN`、`event_age_hours = 22.06`）；`VERIFY_RESULT = PASS`（2,876 项，缺失/不符/多余均 0）。
- **就地安装。** `INSTALL_RESULT = PASS`。旧程序按脚本语义留在目录内：`INSO_V1.7.exe.prev-20261130T093843Z` 与 `_internal.prev-20261130T093843Z`。全目录回滚另见上述快照与数据库副本。
- **安装后复核。** EXE `0e8dcfe2…f943`、8,520,232 B；`_internal` 2,875 文件；`runtime` 仍为 Junction 指向 `dist\INSO_V1.4\runtime`；`production.json` `65658fba…0f733d`、`research.json` `bdd15f42…2cdd498`、台账 `0ae44808…20f0f` 三项哈希与安装前完全一致；`INSTALLED_VERIFY = PASS`。

## 测试结果：

**未重跑回归**（CEO 已审 4,411 通过 / 1 基线 DPAPI 失败 / 12 跳过），本轮只做安装与生产验收。

| 验收项 | 结果 |
| --- | --- |
| 两个调度周期 | 轮 1 于 17:42:07 / 17:42:14 / 17:42:16 完成；轮 2 于 17:57:10 / 17:57:22 / 17:57:24 完成。inquiry、quotation、tp 均 `phase=completed`，无 ERROR |
| Google Sheets | 无 `SHEETS_*` / `GOOGLE_*` 错误；quotation 逐行给出报价时效判定（46 条 `QUOTE_AGE_EXPIRED` 等），inquiry 判定当前无 `未发` 单，均以真实读表为前提 |
| Playwright 产物落点 | `runtime\playwright-artifacts` 未被创建 —— 两轮均无需 CDP（无 `未发` 单），Chrome 未拉起，属于按需启动而非失败 |
| Windows 用户 Temp | 轮 1、轮 2 后均为 18 目录 / 10 文件 / 5,000,096 B，`NEW_TEMP_DIRS = 0`，与安装前基线完全一致 |
| 邮件 / UNKNOWN / SENT / hold | 30 条 `SAVED` 及回执完整；3 条活动 hold 保持；历史 UNKNOWN 未被清除或重放 |
| 新增事件 | 1 条真实通知失败：`inq_f39d38e9…` 的 11-18 遗留通知指令在本轮启动时重试，返回 `NOTIFICATION_UNKNOWN`（信封已发出、结果不可确认），程序按规则记为终态、**未重试**并挂活动告警 |

`tp` 两轮耗时近 0：其 `read_orders` 使用同一轮询作用域内已取得的 `read_discovery` 快照，紧随 quotation 之后属设计内复用；无待核对项、无告警、无异常。

## 你接下来需要做什么：

版本晋升（V1.7 转正、发布指针）由 Owner 单独决定，本任务未推进。两项遗留需 Owner 处置，均不由程序自动处理：`inq_f39d38e9…` 的 `NOTIFICATION_UNKNOWN`（确认该通知是否需人工补发），以及 SHAHAB/115（`inq_99275e8e…`）继续按旧询价隔离、不得重放。

[审核记录](REVIEW.md) · [执行记录](EXECUTION_LOG.md) · [发布清单](../../docs/evidence/rfq026/INSO_V1.7-artifact-manifest.sha256)
