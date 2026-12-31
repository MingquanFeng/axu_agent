# Release Notes — 阿序 · Axu v1.0.0（生产级开源代表作版）

发布日期：2026-12-31

## 核心新特性

### 1. Run 级红绿 Diff 视图 + 一键时光机回滚 + 实时成果画布（Phase A）
- **Run 级自动快照**：在任意文件写工具执行前自动捕获首次基线，支持同一文件多次修改合并计算完整 Unified Diff；
- **安全一键回滚**：新增 `GET /runs/{run_id}/diff` 与 `POST /runs/{run_id}/rollback`，支持单文件撤销与整轮一键回滚；内置工作区边界校验与磁盘外部修改冲突检测，绝不静默覆盖用户手工改动；
- **右侧双标签工作区**：侧栏升级为 `变更 Diff` + `实时画布（Live Canvas）`，生成 `.md` / `.svg` / `.html` / `.csv` 成果时自动分屏实时渲染（HTML 在严格 `sandbox=""` iframe 中预览）。

### 2. 开屏一键高光剧本与演示样本库（Phase B）
- 空会话欢迎页升级为 3 张**精选一键高光剧本卡片**（代码库缺陷排查与自动回归 / 多文档深度汇总与图表报告 / CSV 数据分析与洞察）；
- 支持将当前跑顺的会话提示词「存为自定义剧本」；
- 新增 `POST /workspace/demo-playground/init`，一键在 `~/Documents/AXU/demo-playground/` 初始化 3 套零准备演示样本。

### 3. 并行多 Agent 隔离编排与可视化协作轨迹（Phase C）
- 新增受控工具 `dispatch_parallel_subtasks`：将复杂任务拆分为 1~3 个子任务，在各自独立工作区隔离副本中并发执行，支持 `fail_fast` 联动取消与总耗时/Token 汇总；
- **零静默覆盖合并**：自动检测跨子任务写冲突与原工作区基线外部变更，发现冲突立即暂停交由人工确认；无冲突时原子合并并自动接入 Run 级 Diff 快照账本；
- 桌面端新增「多 Agent 并行协作卡片」，实时并排展示每个子 Agent 的角色、状态、耗时、Token、改动文件与快捷查看 Diff 入口。

### 4. 冷启动秒开优化与真实 Benchmark 战报（Phase D）
- **UI 秒开 + 后台预热**：桌面壳层启动时立即预加载内置工作台，并从本地缓存秒显最近会话列表，Python sidecar 在后台异步预热就绪后无缝接管，将感知首屏压至 `< 1.5s`；
- **修复多栈验证命令关联**：扩展测试命令回溯关联至 `pytest` / `unittest` / `npm test` / `vitest` / `cargo test` / `go test` 与全量测试覆盖，消除“测试已通过但报告仍标 `not_run`”的误判；
- 发布真实可复算的 [`docs/BENCHMARK.md`](docs/BENCHMARK.md) 评测战报。

## 质量与安全核查
- 全仓库零真实 API Key / 凭据泄露；
- 全量后端单元测试、前端校验与冒烟测试、离线协议基线均 100% 通过；
- 已完成 macOS 桌面应用（`阿序 · Axu.app` 及可分发 `.dmg` 安装包）重建与校验。
