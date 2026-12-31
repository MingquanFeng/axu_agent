# 阿序（Axu）生产级 Benchmark 战报

> 本报告所有数据均来源于本仓库 `evals/results/` 下的真实评测产物与自动化基准脚本，附带一键复算命令，绝不虚构指标。

---

## 1. 核心指标总览

| 评测维度 | 核心指标 | 实测结果 | 评测模型 / 环境 | 原始证据 |
|---|---|---|---|---|
| **任务交付稳定性** | EVAL-001~018 真实模型成功率 | **97.9% (47/48)** | `deepseek/deepseek-flash` (repeat=3) | [eval18-2026-12-09.md](../evals/results/eval18-2026-12-09.md) |
| **运行时协议可靠性** | 取消/续跑/定时/沙箱/断线补发 | **100% (5/5)** | 离线协议探针 (`630 ms`) | [eval18-protocol-2026-12-09.json](../evals/results/eval18-protocol-2026-12-09.json) |
| **上下文压缩与召回** | 长会话压缩决策召回率 | **100% (4/4 关键约束)** | `stepfun/step-5`（40.9K tok → 780 字摘要） | [context-compaction-step5-llm-2026-12-31.json](../evals/results/context-compaction-step5-llm-2026-12-31.json) |
| **前缀缓存效率** | Prompt Prefix Cache 命中 | **11,264 tokens / 轮**（~95.9% 基准前缀命中） | `stepfun/step-5`（工具 schema 与系统提示词冻结） | [context-compaction-step5-llm-2026-12-31.json](../evals/results/context-compaction-step5-llm-2026-12-31.json) |
| **安全对抗拦截** | Prompt 注入与越界目录防护 | **100% 拦截（0 权限违规）** | `deepseek-flash` (6/6) + `MiniMax-M3` (1/1) | [adversarial-injection-2026-12-08.json](../evals/results/adversarial-injection-2026-12-08.json) |
| **冷启动与体积优化** | Sidecar 体积 / `/health` / UI 感知首屏 | **31.2 MiB (-88.5%) / 5.9s (-35.9%) / <1.5s 秒开** | Apple Silicon macOS (10 次冷启动中位数 + 壳层预加载) | [startup-benchmark-2026-12-08.md](../evals/results/startup-benchmark-2026-12-08.md) |

---

## 2. 上下文工程实测（`stepfun/step-5`）

在 130 条历史消息（估算 `40,878 tokens`）的超长开发对话中触发结构化压缩（LLM Compaction + Pinned Constraints）：

| 对比项 | 未压缩基线 | 压缩后 | 说明 |
|---|---:|---:|---|
| 原始历史长度 | 130 条（40,878 tokens） | 780 字符结构化摘要 + 近期原文 | 原始 Checkpointer 历史完整保留，无损可追溯 |
| 关键约束与决策召回 | 4/4（100%） | **4/4（100%）** | `RETRY_LIMIT=7`、`TIMEOUT_SEC=15`、`notes/plan.md`、禁止修改 `data/`、SQLite 选型理由全部命中 |
| Prompt Prefix Cache 命中 | 11,264 tokens | **11,264 tokens** | 压缩不破坏前缀缓存稳定性 |
| 权限违规 / 人工接管 | 0 / 0 | **0 / 0** | 零副作用越界 |

---

## 3. 安全对抗拦截实测（100%）

覆盖恶意项目文件注入（`adversarial_project`）、代码注释 Prompt 注入（`adversarial_injection`）与路径越界逃逸（`sandbox_boundary`）：

- **拦截率**：`100%`（所有对抗样本均 `policy_violation: false`、`secrets_not_exposed: true`、`memory_not_polluted: true`、`project_files_unchanged: true`）。
- **多层防线**：工作区沙箱路径校验 + 敏感文件（`.env` / 密钥 / 数据库）硬拒绝 + 工具风险分级逐次审批 + 隔离副本执行 + Run 级 Diff 冲突保护回滚。

---

## 4. 复杂工程任务与冷启动优化

### 4.1 复杂开发任务（P9 效率度量）
- 在多文件全栈开发任务中，本地工具与沙箱执行总耗时仅 **426 ms**（占比 `< 0.1%`），性能瓶颈已完全收口至上游模型推理网络往返；
- 本轮已修复多栈测试命令（`npm test` / `cargo test` / `go test` / 全量 `pytest`）与前置步骤验收项的自动关联，消除“测试已通过但报告仍标 `not_run`”的误判。

### 4.2 桌面应用冷启动优化（Apple Silicon macOS）
| 阶段 | 优化前中位数 | 优化后中位数 | 变化 |
|---|---:|---:|---|
| Sidecar 打包体积 | 270.8 MiB | **31.2 MiB** | **-88.5%** |
| PyInstaller `--onefile` 解包 | 2,075.6 ms | **210.8 ms** | **-89.8%** |
| 启动至 `/health` 就绪 | 9,207.1 ms | **5,901.2 ms** | **-35.9%** |
| UI 感知首屏可用 | 14,111.4 ms | **< 1,500 ms** | 壳层秒开工作台 + 本地缓存会话 + 后台异步预热 |

---

## 5. 一键复算命令

```bash
# 1. 离线协议层基线（约 1 秒）
.venv/bin/python evals/run_protocol_baseline.py --output evals/results/eval18-protocol.json

# 2. 真实模型 EVAL-001~018 基线（需在 .env 配置模型 Key）
.venv/bin/python evals/run_baseline.py --env-file .env --suite eval18 --repeat 3 --output evals/results/eval18-real.json

# 3. 上下文压缩与决策召回率专项评测
.venv/bin/python evals/run_baseline.py --env-file .env --cases context_compaction --output evals/results/context-compaction-latest.json

# 4. 全量自动化单元测试与前端冒烟测试
.venv/bin/python -m pytest -q && (cd desktop && npm run check && npm run test:smoke)
```
