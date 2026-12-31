# 上下文工程

## 6. 上下文工程系统

### 6.1 建设目标

在正确的时间，将正确的信息提供给模型。

上下文工程不仅包括历史聊天记录，还包括任务、记忆、工具结果、知识库及运行时信息。

### 6.2 上下文分类

| 类型 | 内容 |
|---|---|
| 系统上下文 | 系统规则、Agent 身份及安全约束 |
| 用户上下文 | 用户偏好及长期信息 |
| 会话上下文 | 当前对话历史 |
| 任务上下文 | 当前目标、任务计划及执行状态 |
| 工作空间上下文 | 当前目录、项目结构及项目规则 |
| 工具上下文 | 工具定义、参数及执行结果 |
| 知识上下文 | 检索到的相关文档 |
| 技能上下文 | 当前任务所需的技能说明 |
| 运行时上下文 | 当前时间、运行环境及权限状态 |

### 6.3 上下文构建

每次模型调用前，应根据当前任务动态构建上下文。

处理流程：

1. 获取必要的系统规则。
2. 获取当前任务信息。
3. 加载相关会话历史。
4. 检索相关用户记忆。
5. 加载工作空间信息。
6. 注入相关工具与技能。
7. 筛选必要的工具结果。
8. 检查 Token 预算。
9. 压缩或清理非必要内容。
10. 构建最终模型输入。

### 6.4 上下文预算

系统需要管理：

- 模型最大上下文长度。
- 系统提示词消耗。
- 历史消息消耗。
- 工具定义消耗。
- 工具结果消耗。
- 记忆及知识消耗。
- 模型输出预留空间。

预算不足时，优先清理无关或过期信息。

不得因为压缩上下文而丢失关键安全规则、未完成任务、用户授权范围或必要的工具调用关联信息。

### 6.5 上下文清理

支持：

- 清理旧工具输出。
- 截断过长的非关键内容。
- 对历史消息进行摘要。
- 合并重复信息。
- 按相关性筛选知识。
- 将大型工具结果保存到本地文件。
- 按需重新读取原始结果。

上下文清理与原始数据删除应当分离。

清理模型输入，不代表删除历史记录。

当前实现复用 LangChain 的 `ContextEditingMiddleware` 并结合 `ContextInjectionMiddleware` 的请求级历史预算压缩：
1. `ContextEditingMiddleware`：模型消息超过约 120k tokens 时清理较旧的只读工具结果，保留最近 8 份；仅当最新一份只读结果自身超过 60k 字符且总量超过 160k tokens 时才兜底清理它（阈值见 `agent/graph.py` 的 `CONTEXT_EDITING`；早期 12k/keep=1 会诱发重复读取死循环，已上调）。清理后的工具调用和结果仍按 ID 配对，`write_todos` 及写入、命令、通知等副作用回执保留。
2. 请求级历史摘要与预算（`agent/middleware/custom.py`）：若经过工具结果清理后，「系统提示词 + 对话消息」仍超过 `256k` 近似 tokens（默认 `CONTEXT_INPUT_BUDGET=256000`，可在设置页调整），`ContextInjectionMiddleware.wrap_model_call` 会在不修改 Checkpointer 原始历史的前提下，保留最近完整轮次（`RECENT_HISTORY_BUDGET` 默认 `64k`）及当前指令，并将更早轮次确定性压缩为带 `name="context_summary"` 的 `[历史对话摘要]` 消息（含轮次主题与 `write_todos`/副作用工具记录）。摘要开头固定「必须继续遵守的用户约束」钉住区：从被压缩轮次的用户原话中按“不要/禁止/必须/只能/never/only”等关键词确定性提取（最多 10 条、每条 ≤160 字），不受 `summary_max_chars` 截断。

可选模型补充摘要：配置 `FAST_MODEL_NAME` 后，压缩触发时由快速模型为被压缩轮次生成 ≤400 字「决策与进展」，附在规则摘要之后（`_llm_digest`，超长历史采用前 4k + 后 8k 首尾采样避免丢失早期架构决策，同一段历史按哈希缓存含失败结果；`CONTEXT_LLM_SUMMARY=0` 可关闭）。未配置、超时或任何异常都回退为纯规则摘要，钉住区不受影响。2026-12-31 在 `stepfun/step-5`（临时预算 `28k/12k`）上完成实测对照（`evals/results/context-compaction-step5-{rule,llm}-2026-12-31.json`）：规则摘要与模型补充摘要均准确保留早期禁止约束（`data/`）、早期写入路径与近期参数；规则摘要未召回早期架构决策原因（`decision_recalled=false`，7.1s），启用模型补充摘要后成功召回（`decision_recalled=true`，+100 tokens，20.6s）。

隔离上下文探针 `evals/run_context_baseline.py` 2026-12-07 复测结果为 3/3 通过：大工具输出清理（`7241` tokens）、80 轮长对话预算控制（由 `51048` 压缩至 `12444` tokens，`<= 32k`）与跨工作区记忆隔离均通过，原始 Checkpointer 消息完整保留。此探针使用离线假模型，后续仍需在真实模型任务基线上对照摘要后的任务质量与用量。

### 6.6 上下文调试

开发者模式下应能够查看：

- 当前模型输入的信息来源。
- 各类上下文的 Token 占用。
- 记忆检索结果。
- 工具结果清理记录。
- 上下文压缩记录。

敏感凭据不得在调试界面明文展示。

### 6.7 前缀缓存与工具分流（2026-12-19 Phase 1 已落地）

为降低单轮无效输入 token 并提升服务端自动前缀缓存（Prompt Cache）命中率，运行时已落地以下机制：

1. **静态 `SystemMessage` + 尾部动态提示**：`SystemMessage` 仅保留静态 `SYSTEM_PROMPT`，保证跨轮字节级一致；每轮动态上下文（记忆、Skill、MCP 提示、工作区知识片段、过期文件警告及语言规则）改为作为最后一条 `HumanMessage(..., name="context_hint")` 注入，并在后续轮次过滤历史 `context_hint`。
2. **Run 级确定性工具分流 + `search_tools` 只增不减兜底**：在 `agent/middleware/custom.py` 启动单次 Run 时按场景路由为固定档位（`lightweight`、`coding`、`office`、`readonly`），同一 Run 内保持工具集稳定；跨界需求通过只读工具 `search_tools` 按需解锁并追加到当前 Run 工具集。
3. **观测埋点**：`RunMetrics` 与 `context_debug` 新增 `cached_tokens`、`cache_hit_rate`、`tool_count`、`tool_schema_chars`、`dynamic_hint_chars`、`tool_profile`、`top_consumers`、`offloaded_count`、`deduped_count`、`downgraded_images`、`calibration_ratio`、`model_window`。

### 6.8 上下文工程全量增强（2026-12-31 已落地）

核心纯函数集中在 `agent/context_ops.py`，由 `agent/middleware/custom.py`、`agent/memory.py`、`agent/knowledge.py`、`runtime/routes_history.py` 与桌面端工作台协同提供：

1. **模型窗口自适应与 Token 滑动校准**：按模型名/供应商自动推断上下文窗口并留出 15%～20% 输出余量；结合中英文/代码加权估算与供应商实测 `input_tokens` 做 EMA 滑动校准（`token_calibration_ratio`）。
2. **大工具结果落盘（Offloading）与失败日志压缩**：超过 `CONTEXT_OFFLOAD_CHARS`（默认 `16,000` 字符）的工具输出自动写入 `.axu/scratch/tool_<call_id>.txt`，模型侧仅保留头尾预览/失败堆栈摘录与 `read_file` 按行回读指引（读取 `.axu/scratch/` 自身跳过以防死循环）。
3. **重复只读折叠与旧轮次图片瘦身**：请求级折叠同一目标参数的较旧只读 `ToolMessage`，仅保留最新一份；仅保留最近一条含图消息的原图多模态块，更早轮次图片自动降级为文字占位。
4. **增量滚动摘要与前缀缓存稳定**：截断点未变时字节级复用已生成摘要以保持前缀缓存命中；新轮次溢出时仅将旧摘要与新增溢出轮次增量合并。
5. **轻量工作区 Repo Map 与阶段动态指引**：编码档首轮自动注入 `<=2.4k` 字符的工作区源码骨架（按目录 mtime 缓存）；按 `todos` 与指令推断规划/实施/验收阶段，引导跨多文件调研优先委派 `explore_codebase` / `review_changes` 只读子 Agent 隔离上下文。
6. **记忆与知识混合检索及生命周期**：记忆写入时对高相似/极性冲突的旧记录自动归档禁用（`superseded_by`）；记忆检索引入时间衰减权重，并与工作区知识索引共同支持可选 Embedding（复用 `TOOL_EMBEDDING_*`，未配置零网络开销）混合重排。
7. **可操作上下文控制面板与交接接口**：新增 `GET /threads/{id}/context-state`、`POST/DELETE /threads/{id}/pin-constraint`、`POST /threads/{id}/compact`、`POST /threads/{id}/handoff`；桌面端上下文窗口弹窗支持查看缓存命中率、Top 占用明细、手动钉住/移除规则、一键「压缩上下文」（及输入框 `/compact [关注点]`）和「带现场开新会话」。

---
