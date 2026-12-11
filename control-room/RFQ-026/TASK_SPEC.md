# RFQ-026 | V1.7 临时文件治理

状态：REVIEW_REQUIRED。根据 2026-11-29 CEO 执行指令，接管 RFQ-025 装机试运行后的临时文件治理。

- 从 GitHub 确认的 develop 建执行分支，保留装机源码修复并移植已提交的临时文件补丁。
- pytest 默认使用 .tmp/pytest，核验所有常规 basetemp 参数来源及 Windows 重解析点。
- 既有 CDP 连接产物归安装 runtime，正常退出及重连回收。保留浏览器、页面及调度策略。
- 使用原 V1.7 工具链打包，完整回归并通过非业务自检及只读 CDP 循环验证产物。
- 允许向执行分支推送脱敏源码、记录与哈希。装机程序、业务数据及发布分支在本任务范围外。

[执行记录](EXECUTION_LOG.md) · [交付报告](FINAL_REPORT.md)

## Owner 最终安装授权（2026-11-30）

Owner 转发 CEO 最终指令，批准复用已封包的候选并将审核成果通过 PR 合入 develop。先核实装机版本、生产用户的 DPAPI CurrentUser 合成数据往返，以及调度器和在途状态。按现有流程正常停机、备份程序与生产数据库、校验并就地替换、核对安装哈希，使用原生产用户完整启动并观察至少两个正常周期。观察 inquiry、quotation、tp、临时产物路径及回收、用户 Temp、Sheets API、邮件和业务保护。保留 Junction、配置、台账、Chrome 9222、UNKNOWN / SENT / hold 及独立网络采样记录。main 和 release/previous 维持原指针。现状为预检受限，尚未开始停机或替换。
