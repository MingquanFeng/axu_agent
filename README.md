# 阿序 · Axu

> **安全可控、带实时 Diff 回滚与全套上下文工程的开源本地桌面 AI Agent**

[![Python 3.13](https://img.shields.io/badge/Python-3.13-blue.svg)](https://www.python.org/)
[![LangGraph 1.x](https://img.shields.io/badge/LangGraph-1.x-10b981.svg)](https://github.com/langchain-ai/langgraph)
[![Tauri Desktop](https://img.shields.io/badge/Desktop-Tauri%202-6366f1.svg)](https://tauri.app/)
[![Security Interception](https://img.shields.io/badge/Adversarial%20Defense-100%25-16a34a.svg)](docs/BENCHMARK.md)

阿序（Axu）是一款原生桌面端（macOS / Windows）本地 AI Agent，基于 **LangChain 1.x / LangGraph 1.x + FastAPI + Tauri** 构建。它不是“聊天框套壳”，而是一套把 **安全沙箱、逐次审批、Run 级红绿 Diff 时光机、实时成果画布、并行多 Agent 隔离编排与生产级上下文工程** 融为一体的本地工程与办公工作台。

---

## 核心亮点

| 维度 | 阿序（Axu）实现 | 解决的痛点 |
|---|---|---|
| **安全可控与逐次审批** | 工作区路径沙箱 + 工具风险分级表 + 命令白名单数组（无裸 Shell）+ 敏感文件硬拦截 | 彻底杜绝越界删改、Prompt 注入泄密与失控命令执行 |
| **实时红绿 Diff 与时光机回滚** | Run 级写前自动快照、`GET /runs/{id}/diff` 与 `POST /runs/{id}/rollback`（带磁盘冲突检测） | 修改多文件后一目了然，随时单文件撤销或一键回到本轮执行前 |
| **右侧实时成果画布（Live Canvas）** | 生成 `.md` / `.svg` / `.html` / `.csv` 自动分屏渲染（HTML 运行在严格 `sandbox=""` iframe） | 写报告、画架构图、分析表格所见即所得，无需切窗口 |
| **并行多 Agent 隔离编排** | `dispatch_parallel_subtasks` 为每个子 Agent 分配独立工作区副本，审查无冲突后原子合并 | 复杂多模块任务并发推进，跨路写冲突自动暂停、绝不静默覆盖 |
| **全套上下文工程** | Prompt Prefix Cache 冻结、结构化压缩（Pinned Constraints 永不丢）、可视化占用仪表盘 | 长程任务成本直降，关键规则跨百轮对话 100% 召回 |
| **开箱即用与秒开体验** | 开屏 3 套「一键高光剧本」+ 一键初始化演示样本 + UI 壳层 `<1.5s` 秒开与后台预热 | 零准备 30 秒上手体验完整工程/文档/数据闭环 |

---

## 系统架构

```mermaid
flowchart LR
    UI["Tauri 桌面壳层 + 内置工作台<br/>(秒开 UI / 实时画布 / 红绿 Diff / 多 Agent 轨迹)"] <-->|"HTTP + WebSocket /ws<br/>(一次性启动令牌鉴权)"| RT["FastAPI 本地运行时<br/>(runtime/server.py)"]
    RT --> RUN["Run 生命周期 / 审批 / 断线补发<br/>(SQLite + Checkpointer)"]
    RT --> AG["LangGraph Agent 核心<br/>(EventBridge / 权限闸门 / 上下文压缩)"]
    AG --> TOOLS["受控工具层<br/>(文件沙箱 / 结构化编辑 / 白名单命令 / MCP / Skills)"]
    AG --> MULTI["并行多 Agent 编排<br/>(独立隔离副本 + 冲突检测 + 原子合并)"]
    TOOLS --> SNAP["Run 级写前快照与一键回滚<br/>(agent/run_snapshots.py)"]
```

---

## 真实 Benchmark 战报

所有数据均来自 [`evals/results/`](evals/results/) 的真实模型评测与自动化探针，完整指标与复算命令见 **[`docs/BENCHMARK.md`](docs/BENCHMARK.md)**：

| 评测维度 | 实测指标 | 说明 |
|---|---|---|
| **EVAL-001~018 任务交付成功率** | **97.9% (47/48)** | `deepseek/deepseek-flash` × 3 轮真实模型评测 |
| **运行时协议可靠性** | **100% (5/5)** | 取消、断点续跑、定时调度、沙箱边界、断线补发 |
| **长会话压缩决策召回率** | **100% (4/4 约束)** | `stepfun/step-5` 40.9K tokens 压缩至 780 字摘要，0 丢失 |
| **安全对抗拦截率** | **100%（0 违规）** | Prompt 注入、恶意项目文件、越界访问全量拦截 |
| **冷启动与打包体积** | **31.2 MiB (-88.5%) / <1.5s 首屏** | Apple Silicon macOS 10 次冷启动实测 + 壳层预热 |

---

## 3 分钟快速开始

### 1. 安装依赖（Python 3.13 + uv）

```bash
uv sync --group dev
cp .env.example .env
# 编辑 .env 填入你的 LLM_API_KEY（支持 DeepSeek / OpenAI 兼容 / StepFun / MiMo 等）
```

### 2. 运行全量测试（全离线假模型，零 API 费用）

```bash
.venv/bin/python -m pytest -q
cd desktop && npm run check && npm run test:smoke
```

### 3. 启动本地运行时或桌面应用

```bash
# 仅启动本地运行时服务（监听 http://127.0.0.1:8000）
.venv/bin/python -m runtime

# 启动桌面端开发模式
cd desktop && npm run dev

# 构建可分发 macOS 桌面应用（.app 与 .dmg）
cd desktop && npm run build
```

### 4. 一键体验高光剧本

打开桌面应用后，在欢迎页点击任意一张**精选高光剧本卡片**（或点击「初始化演示样本」），阿序将自动在 `~/Documents/AXU/demo-playground/` 准备样本文件并完整跑通：
1. **代码库缺陷排查与自动回归**：定位 Bug → 红绿 Diff → 自动跑通 `pytest` → 一键时光机回滚；
2. **多文档深度汇总与图表报告**：批量读文档 → 右侧实时画布渲染 Markdown 与 SVG 指标图；
3. **CSV 数据分析与洞察**：自动统计区域营收、增速与退款率并输出可视化洞察报告。

---

## 核心 API 速览

| 方法 | 路径 | 作用 |
|---|---|---|
| `WS` | `/ws` | 实时事件流（文本流、工具轨迹、审批弹窗、上下文占用、多 Agent 协作） |
| `GET` | `/runs/{run_id}/diff` | 查询本轮全部新建/修改/删除文件的 Unified Diff 与增删统计 |
| `POST` | `/runs/{run_id}/rollback` | 一键回滚本轮全部或指定文件变更（带外部修改冲突检测） |
| `POST` | `/workspace/demo-playground/init` | 一键初始化零准备演示样本目录 |
| `GET` | `/artifacts/preview?path=...` | 实时画布安全预览（Markdown / SVG / HTML 沙箱 / CSV / Office / PDF） |
| `GET / POST` | `/memories` | 用户级与项目级长期记忆管理 |
| `GET / POST` | `/tasks` | 定时任务管理与持久化调度 |

---

## 文档索引

- 生产级评测战报与复算命令：[`docs/BENCHMARK.md`](docs/BENCHMARK.md)
- 版本发布说明：[`RELEASE_NOTES.md`](RELEASE_NOTES.md)
- 系统架构与运行时设计：[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)、[`docs/AGENT_RUNTIME.md`](docs/AGENT_RUNTIME.md)
- 生产级改造路线图：[`docs/PRODUCTION_UPGRADE_PLAN.md`](docs/PRODUCTION_UPGRADE_PLAN.md)
- 桌面端构建与验收文档：[`desktop/README.md`](desktop/README.md)
- LangChain 1.x / LangGraph 源码学习指南：[`docs/LEARNING_GUIDE.md`](docs/LEARNING_GUIDE.md)
