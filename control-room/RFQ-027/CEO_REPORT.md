# RFQ-027 | CEO 最终验收报告

日期：2026-12-03（北京时间）｜执行人：`LEO229\Leo`｜分支：`codex/rfq-027-inso-query-alerts`
审核口令：`PASS_WITH_BASELINE_EXCEPTION` → 本报告为安装后真实结果验收

---

## 0. 结论

**`INSTALLED / TWO_ORDERS_PURCHASED / SCHEDULER_HEALTHY`。**

候选已就地装入 V1.7，`SHAHAB/149` 与 `SHAHAB/150` 均按既有业务流程完成查重、草稿、保存、ERP 对账与 Sheets 回写，**ERP 各生成一张单据，无重复、无漏发**；inquiry / quotation / tp 恢复正常调度；今日未产生任何误告警邮件。V1.7 保持生产试运行，未晋升 `main`，`release/previous` 未动。

两点措辞边界：这两笔是 **Owner 逐笔手动重跑**完成的，不是自然到达新单的无人值守采购——后者仍属观察项，尚未观测；「零告警邮件」只证明没有误报，不证明告警通道能投递。此外两笔是**已发出的采购询价**，不等于实物发货。

---

## 0.1 需知悉：与 CEO 审核口径的差异

CEO 最终审核固定的源码是 `3f58a414`、唯一合格候选是 `e4a22ec1…`（r4）。实际生产装机为 **r5 `91e8048a…`**，差异必须显式披露：

- r4 装机后首次真实采购即在 `prepare-paste-open` 失败（`CONTROL_NOT_FOUND`）。现场核实为**同一 ERP 迁移的第三处下游影响**：表单粘贴页 `/skins/etaoerp/product/Import.aspx` → `/product/Import`（旧地址 302）。这不是文档问题，是采购无法完成的阻断缺陷。
- 因此在 Owner 已转发的安装授权范围内做了一处**最小必要修复**（`28b8c6d2`）：把新客户端回填路径加入允许集合，并显式拒绝服务端建单页 `/YeWuXJ/Import`；未改动提交闸门、未新增并行实现、未放宽任何安全判定。
- 该修复对应 CEO 审核中「除材料性新证据或缺陷外不再开启源码复核循环」的例外条款。**r4 及更早候选不得再用于生产**；r4 → r5 的 diff 仅为该粘贴路径与两条测试。
- CEO 未检验 Windows 实际二进制；r5 的清单/哈希/装机包已在本地用既有闸门（`verify_release_candidate.ps1`、`install_release_candidate.ps1 -VerifyInstalledOnly`、冻结版 `--self-check`）逐项核验通过。

如需正式追认，请以 r5（`91e8048a…`，清单 r5 `26946993…`）作为本轮的运行候选记录。

---

## 1. 安装与版本

| 项 | 值 |
|---|---|
| 已安装 EXE | `91e8048a322acba33e46f290d5cb9ef8f022c934d8ebcd3ae521c1a21b0b09f3` |
| 发布文件 | **2872** 项，清单 `RFQ-027-INSO_V1.7-artifact-manifest-r5.sha256`（SHA256 `26946993b8dcda0cd21d4e11175d07bba53b9b0f158c23aa4cdc80bf2793e823`） |
| 校验 | `VERIFY_RESULT = PASS`（缺失/不符/多余 = 0/0/0），`INSTALL_RESULT = PASS`，冻结版 `--self-check` 通过 |
| 运行 | GUI PID **16220**（`--start-inquiry`）+ watcher PID **24588**（`--watch-runtime 624d2f8c…`） |
| 未改动 | runtime Junction → `dist\INSO_V1.4\runtime`；`production.json` `65658fba…`；SQLite 台账；Chrome 9222（PID **11364**）与 profile |
| 回退（整目录） | `dist\release-backups\RFQ-027-pre-switch-20261203T012253Z`（旧 EXE `0e8dcfe2…`，DB `DB_VERIFY_RESULT = PASS`）<br>`dist\release-backups\RFQ-027-pre-switch2-20261203T013430Z`（EXE `e4a22ec1…`，DB `6947d295…`，PASS） |
| 回退（同目录） | `INSO_V1.7.exe.prev-20261203T013614Z` + `_internal.prev-20261203T013614Z` |

两次切换的原因：首装 r4 后暴露同一迁移的第三处下游影响（粘贴入口），修复后按同一 `PASS_WITH_BASELINE_EXCEPTION` 授权重装 r5。**未改动 runtime、配置、台账与浏览器。**

> 说明：目录内另有 11 组历史 `*.prev-*` 回退产物（非产品文件）。**2872 是清单口径的产品文件数**；对整个目录递归计数会得到 34,468 个文件，差额全部是历轮回退副本。

---

## 2. 两笔真实采购结果

两笔均由 Owner 在任务中心用程序自带的「重跑采购流程」触发；程序不接受脚本替代该入口。

| | SHAHAB/149 | SHAHAB/150 |
|---|---|---|
| 型号 / 品牌 / 数量 | `SRP4020FA-2R0M` / BOURNS / 73 | `T510X687K006AGA023` / KEMET / 20 |
| 重跑起 | 09:51:31 | 10:10:40 |
| 查重 | `DUPLICATE_CHECK_CONFIRMED`（无 168h 内重复） | 同 |
| 保存 | `SAVED` | `SAVED` |
| **ERP 单据** | **BillID 6050405**，PENO `XJ-261203-152002`，PEDate 2026-12-03 09:56 | **BillID 6050409**，PENO `XJ-261203-152006`，PEDate 2026-12-03 10:15 |
| **单据数量核对** | 同型号精确查询仅 **1** 行，`complete/matched = true` | 同，仅 **1** 行 |
| Sheets | 第 149 行 → **发给采购** | 第 150 行 → **发给采购** |
| Google 写意图 | `wi_dc127b0c…` `SETTLED` | `wi_5440e4ac…` `SETTLED` |
| 台账 | purchase `SAVED`，`business_state = PURCHASE_RECORDED` | 同 |
| 告警 | `PURCHASE_EXCEPTION` `active = 0` | `PURCHASE_EXCEPTION` `active = 0` |
| 通知 | 无（不产生误报） | 无 |

**每笔都走完整安全链，不是盲发**：

```
SAVE_DISPATCH_ARMED → SAVE_CLICK_COMPLETED → SAVE_OUTCOME_UNKNOWN
  → RECONCILIATION_STARTED（只读 ERP 对账）
  → RECONCILIATION_CONFIRMED_SAVED（新增记录 + 提交时间 + 型号一致）
  → ALERT_RECOVERED → PURCHASE_DATA_SAVED
```

对账判据取自 ERP 页面本身：目标型号精确查询返回的新增行、`BillID` 不在提交前基线内、`PEDate` 与提交时间在 30 分钟容差内、型号一致——任一条不满足即判 `UNREADABLE`，不会写成 `SAVED`。

**未重发**：149/150 各只有一次 `SAVE_DISPATCH_ARMED`，ERP 各一张单据；历史 `UNKNOWN` 单未做任何重试或补发。

---

## 3. 根因与修复（三处，同一迁移）

ERP 于 2026-12-02 迁移了接口与页面路由，前两处已由 R2 审核接受，第三处在本轮安装后才暴露：

| # | 影响 | 旧契约 → 现网 |
|---|---|---|
| 1 | 采购前查重 | `/services/stock/select.ashx?action=Stock_VenQuote`（404）→ `/api/stock/support/selection?action=Stock_VenQuote`（200） |
| 2 | 保存前基线与对账 | `/services/innerEnquiry/yewuxj.ashx?action=List_Detail`（404）→ `/api/innerenquiry/yewuxj/actions?action=List_Detail`（200，需排除只返 `{total}` 的 `action_GetCount` 兄弟请求） |
| 3 | **采购草稿粘贴入口** | `/skins/etaoerp/product/Import.aspx` → **`/product/Import`**（旧地址 302） |

第 3 处是首装后采购在 `prepare-paste-open` 报 `CONTROL_NOT_FOUND` 的原因。现场核对确认新地址仍是**客户端回填**（`pasteImport(1)` → `returnSet`，无服务端建单），因此只把它加入允许路径；**没有**把适配器指向 `/YeWuXJ/Import`——那是表单同标题的批量导入对话框，其「保存数据」`Import()` 会 `POST action=Import` 并返回 `BillID`，属明令禁止的服务端建单入口，代码中单独列为 `SERVER_IMPORT_PATH` 显式拒绝。

告警生命周期（R2 已改）：采购查询有独立时钟与事件；报价/TP/Research 成功不再清除该故障；重启后由持久 incident 恢复计时，报价完成路径跳过采购诊断。

---

## 4. 调度恢复

| 时间 | 模块 | 耗时 |
|---|---|---|
| 09:36:56 | inquiry / quotation / tp | 8.5s / 5.5s / 0.03s |
| 10:07:49 | inquiry | 5.28s（旧版为 570s 且失败） |
| 10:08:04 | quotation | 15.19s |
| 10:08:22 | tp | 0.03s |

连续三个模块每 15 分钟正常轮转；quotation 仍有既有的逐单 `QUOTE_AGE_*` / `UPDATE_RESULT_UNCONFIRMED` 提示，属正常业务判定，不构成停机，也不影响本轮采购。

---

## 5. 安全边界执行情况

| 约束 | 结果 |
|---|---|
| 不重复发送采购单 | 各 1 次派发、各 1 张 ERP 单据 |
| 不处理历史 `UNKNOWN` | 未触碰，未重试 |
| 不干扰网络监测专项 | 未改动代理、监测配置或 Chrome |
| 不覆盖生产程序（未经授权） | 安装均在 Owner 转发的书面授权内执行，并留有整目录与同目录双回退 |
| 不晋升 `main`、不改 `release/previous` | `main` = V1.6 `d954e0a5`，`release/previous` 未动 |
| 仅本地/既有流程 | 无新增并行实现，修复全部落在原适配器与报文匹配器 |

---

## 6. 测试与基线例外（口径更正）

按 CEO 指令**不再重复全量回归**，本轮以目录级与定向测试为准：

- `tests/inso + tests/launcher`：**2108 passed**
- `tests/inso/test_v12_purchase_writer.py`（含新增粘贴路径用例）：**84 passed**
- 定向四文件（`test_v12_duplicate_history` / `test_procurement_duplicate_history` / `test_operation_progress` / `test_site_outage_recovery`）：**128 passed**
- `tests/research/test_inso_history.py`：**15 passed**
- `ruff check` 修改文件：全过；`git diff --check` 无空白错误

基线例外：同一命令在改动前后各跑一次，失败 nodeid **逐条相同（34/34）**，`nodeids identical: True`；`tests/order_mail/test_inspection.py` 单文件单独运行即通过，说明是多目录共进程时的环境干扰；另有 1 项 core 用例被沙箱阻止 PowerShell 子进程（`SystemExit`）。nodeid 全表见 `evidence/regression-baseline-20261203.txt`。

---

## 7. 遗留事项（不阻断）

1. 台账目录内 11 组历史 `*.prev-*` 回退产物占磁盘；清理需单独立项，本轮未动。
2. `quotation` 侧的 `QUOTE_INPUT_WRITE_FAILED` / `UPDATE_RESULT_UNCONFIRMED` 等逐单提示属既有业务判定，不是本次迁移引入，建议后续专项观察。
3. RFQ-026 交接中两条待 Owner 处置项（11-18 遗留通知 `NOTIFICATION_UNKNOWN`、SHAHAB/115 隔离行）状态未变，本轮未触碰。

---

## 8. 证据索引与源码/二进制对应关系

- 执行记录：[EXECUTION_LOG.md](EXECUTION_LOG.md)（§6 只读 A/B 对照、§8 安装与恢复、§9 两笔闭环）
- 包差异：`evidence/package-delta-20261203.txt`（2876→2872 = 4 个 Microsoft API-set 转发 DLL，无新增）
- 回归基线：`evidence/regression-baseline-20261203.txt`
- 审核结论：[REVIEW.md](REVIEW.md)（R1 / R2 / final review / `129723d0` 生产验收）

**源码与 r5 二进制的对应关系（rebase 后哈希）**

| 环节 | 提交 |
|---|---|
| CEO 固定源码 / 候选 r4 | `3f58a414` → r4 `e4a22ec1…` |
| 粘贴入口最小修复（r5 构建提交） | `28b8c6d2` |
| 安装与状态记录 | `bd8d57dd` |
| CEO 验收报告 + 交接同步 | `67e42807` |
| r4→r5 偏差披露 | `927ff2db` |
| CEO 生产验收 | `129723d0` |

- `28b8c6d2` 是 r5 的构建提交。rebase 前同一提交的旧哈希为 `72be4112`（`09fc2a6d`→`bd8d57dd`、`04fa8de9`→`67e42807`）；rebase 只换了父提交，**内容未变**：`src` 树 `889c562f344a8064f30b80b7ec7a916b2c2df80a`、`tests` 树 `0dce024ed34415146de36f006495bb1efa9f2206` 在 rebase 前后逐字节相同。
- `28b8c6d2` 之后的所有提交只改 `control-room/` 文档，`git diff 28b8c6d2 HEAD -- src tests` 为空，因此**没有任何源码改动晚于 r5 构建**。
- r5 清单中 EXE 行：`91e8048a322acba33e46f290d5cb9ef8f022c934d8ebcd3ae521c1a21b0b09f3  INSO_V1.7.exe`，与装机哈希、`-VerifyInstalledOnly` 结果三方一致。
- **补充说明**：149/150 是 Owner 逐笔手动重跑完成的，**不等同于**自然到达的新单被自动采购；自然到达新单的自动处理仍是观察项，尚未观测到。本轮「零告警邮件」只证明没有误报，不证明告警通道能投递。
