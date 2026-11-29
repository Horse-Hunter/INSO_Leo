# RFQ-026 | V1.7 候选交付

## 正在实现什么：

让 INSO 连接 Chrome 和运行测试时，把自己产生的临时文件留在项目范围内，并及时回收。

## 理想变化是什么：

正式程序使用安装目录的 runtime\playwright-artifacts。测试使用 .tmp\pytest。异常退出后，下次连接会收回已失去进程锁的专属目录。

## 以前是什么：

装机 V1.7 的 EXE SHA256 为 08db1011715ec313bb81d9259988e37e5c7d86f41953f6af77c9053c96fc5eed，对应 8a592426。前任 431ad550 把临时文件移入项目，但显式 pytest 临时路径的删除边界和 Playwright 自定义目录回收仍需补齐。

## 现在是什么：

TEMP_PATH_FIXED / CLEANUP_VERIFIED / RELEASE_CANDIDATE_READY / READY_FOR_CEO_REVIEW。完整回归带一项基线环境例外，未标 REGRESSION_PASS。装机 V1.7 保持运行。

## 做完了什么：

在 GitHub 最新 develop 上接入装机业务修复及前任补丁。校验 pytest 临时路径，统一九个浏览器连接入口，恢复 Tcl/Tk 打包。候选 EXE 位于 D:\Program_Leo\INSO_Leo\.worktrees\v17-temp-hygiene\dist\INSO_V1.7\INSO_V1.7.exe，SHA256 0e8dcfe2d5553c09e0f1618aaa082bdd5e94c9f6efab29a4b77ba0a19c56f943。远端源码提交 0096620b196ff2bbc23d4bbe29771a85afe05a23，与本地构建提交 7817bb066fb2e0189ab7095147700c65ca138b98 的 Git 树一致。

## 测试结果：

4411 项通过、12 项跳过，唯一失败为装机基线也复现的 Windows DPAPI 错误。2,876 个发布文件哈希匹配。EXE 两项自检和窗口渲染通过。真实 Chrome 完成四次连接/断开及一次强制退出后的恢复，下线后候选产物归零。模拟握手失败 17 次后归零。Windows 用户 Temp 内既有 Playwright 目录 12 个、文件 10 个、5,000,096 字节，前后数值一致。本轮只读实测无真实业务写入。

## 你接下来需要做什么：

CEO 审阅 RFQ-026。发布及切换装机版本由 Owner 单独决定。

[执行记录](EXECUTION_LOG.md) · [发布清单](../../docs/evidence/rfq026/INSO_V1.7-artifact-manifest.sha256)
