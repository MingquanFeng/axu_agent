"""
自定义中间件。

对应课件：
- 第 08 章第 5 节（courseware/langChain/尚硅谷-08-中间件.pdf）：自定义中间件。
- 第 09 章 4.1 节（courseware/langChain/尚硅谷-09-上下文与记忆.pdf）：在中间件中访问运行时上下文。

主要职责：
1. 只读闸门：只读模式下拦下写工具，并让模型改用文字回答。
2. 上下文注入：把任务名、触发来源、写权限写进系统提示词。
3. 耗时统计：一轮结束后打印模型调用次数与 token 用量。

两种写法都保留：
- 钩子式（before_model / after_model）：拿得到 state 和 runtime。
- 装饰器式（@wrap_model_call）：能包裹住下游调用，改写请求再放行。

注意：
    create_agent 收的是中间件「实例」，不是类。
    所以 CUSTOM_MIDDLEWARE 里放的是 TaskGateMiddleware() 这种实例。
"""

from __future__ import annotations

import os

# Any：typing 的任意类型标注，用于描述钩子的返回值。
import json
from typing import Any
import logging
import re
import time
import uuid

# AgentMiddleware：所有自定义中间件的基类。
# AgentState：钩子拿到的状态对象，state["messages"] 是消息列表。
from langchain.agents.middleware import AgentMiddleware, AgentState, hook_config

# AIMessage：模型的输出消息。
# SystemMessage：系统提示词消息。
# ToolMessage：工具执行结果消息。
from langchain.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.utils.function_calling import convert_to_openai_tool

# Runtime：LangGraph 的运行时对象，
# runtime.context 就是 invoke 时传进来的 AgentContext。
from langgraph.runtime import Runtime

# AgentContext：单次调用的运行时上下文结构，见 agent/context.py。
from ..config import MODEL, RUNTIME
from ..context import AgentContext, RunBudgetExceededError, check_paused
from ..knowledge import relevant_knowledge_context
from ..memory import relevant_memory_context
from ..tools.risk import TOOL_RISK_LEVELS, decide_tool_permission
from ..mcp import mcp_context_for
from ..skills import skill_context_for
from ..workspace import current_workspace_rules, workspace_scope

logger = logging.getLogger(__name__)


# ============================================================
# 1. 取运行时上下文的兜底函数
# ============================================================

def _ctx(runtime: Runtime) -> AgentContext:
    """
    取运行时上下文，取不到就退化成默认上下文。

    为什么必须有这个兜底：
        context 是 invoke 的可选参数，不传时 runtime.context 就是 None。
        中间件里直接用 runtime.context，一旦为 None 就会抛 AttributeError，
        把整个调用打挂。

    为什么判断 isinstance 而不是只判 None：
        调用方理论上可以传任意对象当 context，
        不是 AgentContext 就说明类型不对，同样退化成默认值更安全。

    注意：
        新增中间件钩子时一律用 _ctx(runtime)，
        不要直接访问 runtime.context。
    """
    ctx = runtime.context
    return ctx if isinstance(ctx, AgentContext) else AgentContext()


# ============================================================
# 2. 只读闸门
# ============================================================

class TaskGateMiddleware(AgentMiddleware):
    """
    任务闸门：只读模式下拦截写操作。

    靠 after_model 检查本轮是否产生了写工具的调用，有则拦下。

    拦截时有两个讲究：
    1. 每个被拦下的 tool_call 都要补一条对应 tool_call_id 的 ToolMessage。
       少了它，消息历史里就留着没有结果的 tool_call，OpenAI / MiniMax 这类
       兼容接口下一轮请求直接 400（tool call result does not follow tool call）。
    2. 只补 ToolMessage、不补收尾消息。agent 图的路由是看最后一条 AIMessage：
       它的 tool_call 都已有 ToolMessage 回应时，判定为"人工注入的工具消息"，
       跳回模型节点重新回答 —— 于是 agent 会改用文字给结论，而不是直接结束。
       写工具本身不会执行（pending tool call 是空的）。
    """

    @hook_config(can_jump_to=["model"])
    def after_model(self, state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
        """
        模型这一轮输出之后、工具执行之前，检查有没有写操作或未验证的源码修改。

        返回 None 表示放行，什么都不做。
        返回字典表示往消息列表里追加内容（或跳回 model 要求先验证）。
        """
        ctx = _ctx(runtime)
        # 只看最后一条消息：本轮模型刚输出的 tool_calls 一定在最后一条 AIMessage 上。
        messages = state.get("messages", [])
        last = messages[-1] if messages else None
        tool_calls = (last.tool_calls or []) if isinstance(last, AIMessage) else []
        if not tool_calls and isinstance(last, AIMessage):
            exec_mode = getattr(ctx, "execution_mode", "standard")
            can_run_check = ctx.approval_handler is not None or exec_mode == "allow_all"
            repair = getattr(ctx, "repair_session", None)
            if repair is not None:
                should_gate = (
                    getattr(repair, "edited_since_check", False)
                    and not getattr(repair, "terminal_status", None)
                    and not getattr(ctx, "verify_gate_reminded", False)
                )
            else:
                blocking_acc = ctx.plan_state.blocking_acceptance_reasons() if hasattr(ctx, "plan_state") else []
                should_gate = (
                    getattr(ctx, "verify_after_edit", False)
                    and (getattr(ctx, "pending_verify_after_edit", False) or bool(blocking_acc))
                    and not getattr(ctx, "verify_gate_reminded", False)
                )
            if exec_mode != "readonly" and can_run_check and should_gate:
                ctx.verify_gate_reminded = True
                blocking_acc = ctx.plan_state.blocking_acceptance_reasons() if hasattr(ctx, "plan_state") else []
                if blocking_acc and not getattr(ctx, "pending_verify_after_edit", False):
                    detail = "；".join(blocking_acc[:3])
                    gate_msg = (
                        f"[验收检查未通过/待复验闸门] {detail}。"
                        "无关命令成功或文件存在不能清除失败，请先运行对应检查并确认实际用例通过后再总结。"
                    )
                else:
                    files_hint = "、".join(getattr(ctx, "edited_code_files", [])[-5:]) or "源码文件"
                    gate_msg = (
                        f"[改后验证闸门] 你刚刚修改了 {files_hint}，但尚未运行并观察到检查通过结果。"
                        "请先调用 `run_command` 运行对应的单元测试或静态检查，确认通过后再总结交付。"
                    )
                try:
                    from langgraph.config import get_stream_writer

                    writer = get_stream_writer()
                    if callable(writer):
                        writer({"type": "model.gate_retry", "reason": gate_msg})
                except Exception:
                    pass
                return {
                    "messages": [HumanMessage(content=gate_msg)],
                    "jump_to": "model",
                }
            return None
        blocked = []
        plan_state = getattr(ctx, "plan_state", None)
        plan_auth = getattr(ctx, "plan_authorization", None)
        scope_ver = plan_state.snapshot()["scope_version"] if plan_state is not None else 0
        has_active_plan = scope_ver > 0 or plan_auth is not None
        has_plan_auth = plan_auth is not None and not getattr(plan_auth, "revoked", False)
        from ..config import disabled_tool_names

        disabled_now = disabled_tool_names()
        for tc in tool_calls:
            tc_name = str(tc.get("name") or "")
            if tc_name in disabled_now:
                blocked.append((tc, "disabled"))
                continue
            decision = decide_tool_permission(
                tc.get("name"),
                allow_write=ctx.allow_write,
                allow_external_read=getattr(ctx, "allow_external_read", False),
                execution_mode=getattr(ctx, "execution_mode", "standard"),
                has_active_plan=has_active_plan,
                has_plan_authorization=has_plan_auth,
            )
            if decision == "allow":
                continue
            # 有交互授权回调时，把决定留给 EventBridgeMiddleware 在执行前请求；
            # 若存在已批准的开发计划授权且当前调用命中任务边界，也交由 EventBridgeMiddleware 校验并记账。
            if decision == "require_approval":
                if ctx.approval_handler is not None:
                    continue
                if has_plan_auth:
                    from ..tools.files import SANDBOX
                    from ..workspace import current_workspace

                    isolated = getattr(ctx, "isolated_copy", None)
                    auth_ws = (
                        getattr(ctx, "workspace", None)
                        or (getattr(isolated, "source_workspace", None) if isolated is not None else None)
                        or current_workspace(SANDBOX)
                    )
                    ok, _ = plan_auth.check_tool_call(
                        str(tc.get("name") or ""),
                        tc.get("args") or {},
                        workspace=auth_ws,
                        current_scope_version=scope_ver,
                        script_workspace=getattr(isolated, "copy_root", None) if isolated is not None else auth_ws,
                    )
                    if ok:
                        continue
            blocked.append((tc, decision))

        if not blocked:
            return None

        # 逐个被拦的 tool_call 补一条 ToolMessage。
        #
        # tool_call_id 必须与原始调用对上，
        # 这是协议要求：每个 tool_call 都要有对应的工具结果。
        #
        # status="error"：告诉下游这是一次失败而不是成功结果，
        # 模型据此知道工具没真的执行。
        return {
            "messages": [
                ToolMessage(
                    content=_blocked_tool_message(
                        tc.get("name"),
                        decision,
                        execution_mode=getattr(ctx, "execution_mode", "standard"),
                    ),
                    name=str(tc.get("name", "")),
                    tool_call_id=tc["id"],
                    status="error",
                )
                for tc, decision in blocked
            ]
        }


def _blocked_tool_message(
    tool_name: str | None,
    decision: str,
    *,
    execution_mode: str = "standard",
) -> str:
    """给模型一条与拦截原因对应的工具结果。"""
    name = tool_name or "<未知>"
    if decision == "disabled":
        return f"工具 {name} 所在工具组已在设置中心禁用，未执行。"
    if decision == "deny":
        if execution_mode == "readonly":
            return f"当前处于只读执行模式，工具 {name} 已被禁止执行。"
        return f"工具 {name} 没有登记风险等级，按默认拒绝策略未执行。"
    return f"工具 {name} 需要对本次调用单独授权，但当前入口没有授权回调，未执行。"


# ============================================================
# 3. 上下文注入
# ============================================================

CONTEXT_INPUT_BUDGET = 256_000
RECENT_HISTORY_BUDGET = 64_000
SUMMARY_MAX_CHARS = 1_800


def _single_line_preview(text: Any, limit: int = 80) -> str:
    compact = " ".join(str(text or "").split())
    return compact if len(compact) <= limit else compact[: limit - 1] + "…"


def _split_turn_groups(messages: list[Any]) -> list[list[Any]]:
    """按用户轮次分组，确保 AIMessage(tool_calls) 与其 ToolMessage 始终成对保留。"""
    groups: list[list[Any]] = []
    for message in messages:
        if isinstance(message, HumanMessage) or not groups:
            groups.append([message])
        else:
            groups[-1].append(message)
    return groups


_CONSTRAINT_RE = re.compile(
    r"不要|不能|不得|禁止|别动|严禁|必须|只能|仅限|务必|不许|\b(?:don't|do not|never|must not|must|only)\b", re.IGNORECASE
)
_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?；;\n]+")


def _extract_user_constraints(groups: list[list[Any]], limit: int = 10) -> list[str]:
    """从用户原话中确定性提取禁止/必须类约束，压缩时钉在摘要最前，避免早期口头约定丢失。"""
    found: list[str] = []
    for group in groups:
        for message in group:
            if not isinstance(message, HumanMessage) or not isinstance(message.content, str):
                continue
            if getattr(message, "name", None) in {"context_hint", "context_summary"}:
                continue
            for sentence in _SENTENCE_SPLIT_RE.split(message.content):
                sentence = " ".join(sentence.split())
                if len(sentence) >= 4 and _CONSTRAINT_RE.search(sentence):
                    sentence = sentence[:160]
                    if sentence in found:
                        found.remove(sentence)
                    found.append(sentence)
    return found[-limit:]


def _summarize_turn_groups(
    groups: list[list[Any]],
    *,
    file_digests: dict[str, dict[str, Any]] | None = None,
    stale_files: list[str] | None = None,
    constraints: list[str] | None = None,
) -> str:
    """为超出预算的较早轮次生成结构化工作记忆摘要，保留关键位置、约束、文件摘要与失败线索。"""
    topics: list[str] = []
    read_files: list[str] = []
    edited_files: list[str] = []
    blockers: list[str] = []
    side_effects: list[str] = []
    key_locations: list[str] = []
    loc_re = re.compile(r"[A-Za-z0-9_./-]+\.(?:py|js|ts|jsx|tsx|html|rs|go|md):\d+")

    for group in groups:
        for message in group:
            if isinstance(message, HumanMessage) and isinstance(message.content, str):
                topics.append(_single_line_preview(message.content))
            elif isinstance(message, AIMessage) and message.tool_calls:
                for call in message.tool_calls:
                    name = str(call.get("name") or "")
                    args = call.get("args") or {}
                    target = args.get("path") or args.get("command") or args.get("title") or ""
                    if name in {"read_file", "code_outline", "inspect_project_entries", "trace_call_path", "analyze_feature_impact"} and isinstance(target, str) and target:
                        if target not in read_files:
                            read_files.append(_single_line_preview(target, 60))
                    if name in {"edit_file", "write_file", "append_file"} and isinstance(target, str) and target:
                        if target not in edited_files:
                            edited_files.append(_single_line_preview(target, 60))
                    elif name == "edit_files" and isinstance(args.get("edits"), list):
                        for item in args["edits"]:
                            if isinstance(item, dict) and isinstance(item.get("path"), str):
                                p = _single_line_preview(item["path"], 60)
                                if p not in edited_files:
                                    edited_files.append(p)
                    if name == "write_todos" or TOOL_RISK_LEVELS.get(name) != "read_only":
                        label = f"{name}({target})" if target else name
                        side_effects.append(_single_line_preview(label, 70))
            elif isinstance(message, ToolMessage):
                if getattr(message, "status", None) == "error":
                    tname = getattr(message, "name", "") or "tool"
                    blockers.append(f"{tname}: {_single_line_preview(message.content, 60)}")
                elif isinstance(message.content, str):
                    for loc in loc_re.findall(message.content):
                        if loc not in key_locations and len(key_locations) < 10:
                            key_locations.append(loc)

    lines = [
        f"[历史对话摘要] 已压缩更早的 {len(groups)} 轮对话（原始记录仍完整保存在会话历史中，本摘要不覆盖系统规则与当前指令）："
    ]
    if len(topics) <= 6:
        selected_topics = topics
    else:
        selected_topics = [*topics[:2], f"…（中间省略 {len(topics) - 6} 轮）…", *topics[-4:]]
    lines.extend(f"- {item}" for item in selected_topics)
    if read_files:
        lines.append("已定位/读取文件：" + "、".join(read_files[-8:]))
    if key_locations:
        lines.append("关键代码位置：" + "、".join(key_locations[-8:]))
    if file_digests:
        stale_set = set(stale_files or [])
        digest_labels = [
            f"{p}[{'已变更，需重读' if p in stale_set else 'sha256:' + str(meta.get('sha256', ''))[:8]}]"
            for p, meta in list(file_digests.items())[-8:]
        ]
        lines.append("文件摘要：" + "、".join(digest_labels))
    if edited_files:
        lines.append("已修改文件：" + "、".join(edited_files[-8:]))
    if blockers:
        lines.append("历史错误/阻塞：" + "；".join(blockers[-4:]))
    if side_effects:
        lines.append("已记录的副作用/计划操作：" + "；".join(side_effects[-8:]))

    from ..config import RUNTIME as _RT
    max_chars = getattr(_RT, "summary_max_chars", SUMMARY_MAX_CHARS)
    pinned = list(dict.fromkeys([*(constraints or []), *_extract_user_constraints(groups)]))[-10:]
    head = lines[0]
    if pinned:
        # 钉住区不受 summary_max_chars 截断，仅截断其后的普通摘要。
        head += "\n【必须继续遵守的用户约束】\n" + "\n".join(f"- {item}" for item in pinned)
    rest = "\n".join(lines[1:])
    room = max(400, max_chars - len(head))
    if len(rest) > room:
        rest = rest[: room - 1] + "…"
    return head + ("\n" + rest if rest else "")


_LLM_DIGEST_CACHE: dict[str, str] = {}
LLM_DIGEST_MAX_CHARS = 1_200


def _llm_digest(groups: list[list[Any]]) -> str:
    """可选：用 FAST_MODEL_* 为被压缩轮次生成“决策与进展”补充。未配置、关闭或任何失败都返回空串，调用方回退到规则摘要。"""
    import hashlib
    import os

    from ..config import build_fast_model, has_fast_model_configured

    if os.environ.get("CONTEXT_LLM_SUMMARY", "1").strip().lower() in {"0", "false", "off", "no"}:
        return ""
    if not has_fast_model_configured():
        return ""
    lines: list[str] = []
    for message in (m for group in groups for m in group):
        if isinstance(message, ToolMessage):
            lines.append(f"[工具结果 {getattr(message, 'name', '')}] {_single_line_preview(message.content, 200)}")
        elif isinstance(message, (HumanMessage, AIMessage)) and isinstance(message.content, str) and message.content.strip():
            role = "用户" if isinstance(message, HumanMessage) else "助手"
            lines.append(f"[{role}] {_single_line_preview(message.content, 400)}")
    full_transcript = "\n".join(lines)
    if len(full_transcript) > 12_000:
        # 首尾采样：保留早期目标/架构决策（前 4k）与较近进展（后 8k），避免尾部切片丢掉早期决策
        transcript = full_transcript[:4_000] + "\n…（中间省略较早背景）…\n" + full_transcript[-8_000:]
    else:
        transcript = full_transcript
    if not transcript:
        return ""
    key = hashlib.sha256(transcript.encode("utf-8")).hexdigest()
    if key in _LLM_DIGEST_CACHE:  # 同一段历史每次模型调用都会触发压缩，必须缓存（含失败）
        return _LLM_DIGEST_CACHE[key]
    digest = ""
    try:
        reply = build_fast_model().invoke(
            "下面是一段即将从上下文中移除的早期对话。请用不超过 400 字的简体中文要点概括："
            "已做出的决策及原因、当前进展、未完成事项、被否决的方案。"
            "只写对话中明确出现的事实，不要猜测；不要转述禁止/必须类约束。\n\n" + transcript
        )
        digest = str(getattr(reply, "content", "") or "").strip()[:LLM_DIGEST_MAX_CHARS]
    except Exception:  # noqa: BLE001 - 摘要仅为增强，任何异常都不能影响主流程
        digest = ""
    if len(_LLM_DIGEST_CACHE) >= 32:
        _LLM_DIGEST_CACHE.pop(next(iter(_LLM_DIGEST_CACHE)))
    _LLM_DIGEST_CACHE[key] = digest
    return digest


def _compact_messages_for_budget(
    messages: list[Any],
    system_message: SystemMessage,
    *,
    budget: int | None = None,
    recent_budget_override: int | None = None,
    file_digests: dict[str, dict[str, Any]] | None = None,
    stale_files: list[str] | None = None,
    constraints: list[str] | None = None,
    extra_messages: list[Any] | None = None,
    calibration_ratio: float = 1.0,
    rolling_state: dict[str, Any] | None = None,
    manual_summary: str = "",
) -> list[Any]:
    """当单次请求消息与系统提示超过预算时，仅对本次请求压缩较早轮次（支持增量滚动摘要与前缀缓存稳定）。"""
    from ..config import RUNTIME as _RT
    from ..context_ops import estimate_messages_tokens

    effective_budget = int(budget if budget is not None else getattr(_RT, "context_input_budget", CONTEXT_INPUT_BUDGET))
    recent_budget = int(
        recent_budget_override
        if recent_budget_override is not None
        else getattr(_RT, "recent_history_budget", RECENT_HISTORY_BUDGET)
    )
    tail = list(extra_messages or [])

    def _est(msgs: list[Any]) -> int:
        # 结合 LangChain 近似计数与校准后的中英/代码加权估算，取保守偏大值防止超窗
        approx = count_tokens_approximately(msgs)
        if calibration_ratio != 1.0:
            return max(approx, estimate_messages_tokens(msgs, calibration_ratio=calibration_ratio))
        return approx

    if not manual_summary and _est([system_message, *messages, *tail]) <= effective_budget:
        return messages

    groups = _split_turn_groups(messages)
    if len(groups) <= 1:
        if manual_summary:
            return [HumanMessage(content=manual_summary, name="context_summary"), *messages]
        return messages

    kept_groups = [groups[-1]]
    split_index = len(groups) - 1
    while split_index > 0:
        candidate_group = groups[split_index - 1]
        candidate_kept = [msg for group in [candidate_group, *kept_groups] for msg in group]
        if _est(candidate_kept) > recent_budget:
            break
        summary_preview = HumanMessage(
            content=_summarize_turn_groups(
                groups[: split_index - 1],
                file_digests=file_digests,
                stale_files=stale_files,
                constraints=constraints,
            ),
            name="context_summary",
        )
        if _est([system_message, summary_preview, *candidate_kept, *tail]) > effective_budget:
            break
        kept_groups.insert(0, candidate_group)
        split_index -= 1

    if split_index == 0:
        if manual_summary:
            return [HumanMessage(content=manual_summary, name="context_summary"), *messages]
        return messages

    # 增量滚动摘要 + 固定前缀缓存稳定：若截断点未变且无新增约束变化，直接复用字节级一致的旧摘要
    prev_summary = str((rolling_state or {}).get("summary") or "")
    prev_cutoff = int((rolling_state or {}).get("cutoff") or 0)
    prev_constraints = list((rolling_state or {}).get("constraints") or [])
    cur_constraints = list(constraints or [])

    if (
        rolling_state is not None
        and not manual_summary
        and prev_summary
        and prev_cutoff == split_index
        and prev_constraints == cur_constraints
    ):
        summary_text = prev_summary
    elif (
        rolling_state is not None
        and not manual_summary
        and prev_summary
        and 0 < prev_cutoff < split_index
    ):
        # 增量合并：保留已有滚动摘要并仅压缩新增溢出轮次，避免全量重算和丢失中段信息
        delta_groups = groups[prev_cutoff:split_index]
        delta_text = _summarize_turn_groups(
            delta_groups,
            file_digests=file_digests,
            stale_files=stale_files,
            constraints=cur_constraints,
        )
        delta_digest = _llm_digest(delta_groups)
        if delta_digest:
            delta_text += "\n【新增轮次模型补充摘要】\n" + delta_digest
        summary_text = (prev_summary + "\n\n[增量压缩合并]\n" + delta_text)[-4_500:]
    else:
        summary_text = _summarize_turn_groups(
            groups[:split_index],
            file_digests=file_digests,
            stale_files=stale_files,
            constraints=cur_constraints,
        )
        digest = _llm_digest(groups[:split_index])
        if digest:
            summary_text += "\n【模型补充摘要（仅供参考，与用户约束冲突时以约束为准）】\n" + digest
        if manual_summary:
            summary_text = manual_summary + "\n\n" + summary_text

    if rolling_state is not None:
        rolling_state["summary"] = summary_text
        rolling_state["cutoff"] = split_index
        rolling_state["constraints"] = cur_constraints

    summary_message = HumanMessage(
        content=summary_text,
        name="context_summary",
    )
    return [summary_message, *(msg for group in kept_groups for msg in group)]


_CORE_READ_TOOLS = frozenset({
    "directory_tree", "search_files", "search_text", "search_knowledge",
    "list_files", "file_info", "read_file", "read_json", "read_csv",
    "list_memories", "save_memory", "search_tools", "write_todos",
})
_CORE_WRITE_TOOLS = frozenset({"write_file", "edit_file", "edit_files", "run_command"})
_CODING_TOOLS = frozenset({
    "inspect_project_entries", "trace_call_path", "analyze_feature_impact",
    "code_outline", "find_symbol", "repo_map", "batch_search_text", "git_status", "git_diff",
    "review_copy_changes", "git_log", "list_file_backups", "restore_file_backup",
    "run_command", "install_python_dependency", "run_local_acceptance",
    "start_local_preview", "stop_local_preview", "git_stage", "git_commit",
    "git_branch", "explore_codebase", "review_changes", "create_directory", "move_file", "delete_file",
})
_FILE_MGMT_TOOLS = frozenset({
    "append_file", "save_json", "create_directory", "copy_file", "move_file",
    "delete_file", "copy_directory", "move_directory", "delete_directory",
})
_DOC_TOOLS = frozenset({"read_docx", "read_xlsx", "read_pdf", "ocr_document"})
_DOC_WRITE_TOOLS = frozenset({"write_docx", "write_xlsx"})
_CHART_TOOLS = frozenset({"generate_chart"})
_WEB_TOOLS = frozenset({"web_search", "fetch_web_page", "github_source", "deepwiki_structure", "deepwiki_question"})
_MCP_CAP_TOOLS = frozenset({"install_skill", "configure_mcp_server", "call_mcp_tool", "read_mcp_resource", "get_mcp_prompt"})
_NOTIFY_TOOLS = frozenset({"notify", "notify_summary"})
_SCHEDULE_TOOLS = frozenset({"list_scheduled_tasks", "save_scheduled_task", "update_scheduled_task", "delete_scheduled_task", "run_scheduled_task"})
_MEMORY_ADMIN_TOOLS = frozenset({"delete_memory"})

_CODING_HINT_RE = re.compile(
    r"(?:开发|实现|修复|重构|调试|代码|源码|函数|接口|后端|前端|测试|依赖|项目|功能|仓库|"
    r"bug|fix|feat|test|pytest|npm|cargo|git|python|typescript|javascript|rust|api|sql|页面|组件|模块)",
    re.IGNORECASE,
)
_FILE_MGMT_HINT_RE = re.compile(r"(?:整理|归类|移动|复制|重命名|删除|清理目录|创建目录|追加|json)", re.IGNORECASE)
_DOC_HINT_RE = re.compile(r"(?:word|docx|excel|xlsx|pdf|ocr|扫描|图片文字|表格|文档解析)", re.IGNORECASE)
_CHART_HINT_RE = re.compile(r"(?:图表|chart|svg|柱状图|折线图|饼图|可视化|画图)", re.IGNORECASE)
_WEB_HINT_RE = re.compile(r"(?:网页|联网|搜索|检索|url|https?://|github|deepwiki|官网|文档查证)", re.IGNORECASE)
_CAP_HINT_RE = re.compile(r"(?:skill|技能|mcp)", re.IGNORECASE)
_NOTIFY_HINT_RE = re.compile(r"(?:通知|提醒|webhook|推送)", re.IGNORECASE)
_SCHEDULE_HINT_RE = re.compile(r"(?:定时|cron|调度|计划任务|每天|每周|每月|每隔|周期任务|自动执行)", re.IGNORECASE)
_MEMORY_DEL_HINT_RE = re.compile(r"(?:删除记忆|清理记忆|忘记|移除记忆)", re.IGNORECASE)
_BACKUP_HINT_RE = re.compile(r"(?:备份|恢复|回滚|backup|restore)", re.IGNORECASE)

_TOOL_SCHEMA_CHAR_CACHE: dict[tuple[str, int], int] = {}


def _tool_schema_chars(tools: list[Any]) -> int:
    total = 0
    for tool in tools:
        name = str(getattr(tool, "name", "") or "")
        desc_len = len(str(getattr(tool, "description", "") or ""))
        key = (name, desc_len)
        cached = _TOOL_SCHEMA_CHAR_CACHE.get(key)
        if cached is None:
            try:
                cached = len(json.dumps(convert_to_openai_tool(tool), ensure_ascii=False))
            except Exception:
                cached = len(name) + desc_len
            _TOOL_SCHEMA_CHAR_CACHE[key] = cached
        total += cached
    return total


def _select_run_tool_profile(instruction: str, ctx: AgentContext) -> tuple[str, frozenset[str]]:
    """Run 启动前确定性工具分流：整次 Run 内保持工具列表稳定以命中前缀缓存。"""
    mode = getattr(ctx, "execution_mode", "standard")
    if mode == "readonly":
        readonly_base = {
            name for name, level in TOOL_RISK_LEVELS.items()
            if level == "read_only" and name not in _DOC_TOOLS
        }
        readonly_base.add("search_tools")
        readonly_base.add("write_todos")
        if _DOC_HINT_RE.search(instruction):
            readonly_base.update(_DOC_TOOLS)
        return "readonly", frozenset(readonly_base)

    is_coding = bool(
        _CODING_HINT_RE.search(instruction)
        or ctx.plan_state.todos
        or getattr(ctx, "dev_task_id", "")
        or getattr(ctx, "isolated_copy", None) is not None
        or ctx.repair_session is not None
    )
    selected = set(_CORE_READ_TOOLS) | set(_CORE_WRITE_TOOLS)
    profile = "lightweight"
    if is_coding:
        selected.update(_CODING_TOOLS)
        profile = "coding"

    has_office = False
    if _FILE_MGMT_HINT_RE.search(instruction):
        selected.update(_FILE_MGMT_TOOLS)
    if _DOC_HINT_RE.search(instruction):
        selected.update(_DOC_TOOLS)
        selected.update(_DOC_WRITE_TOOLS)
        has_office = True
    if _CHART_HINT_RE.search(instruction):
        selected.update(_CHART_TOOLS)
        has_office = True
    if _WEB_HINT_RE.search(instruction):
        selected.update(_WEB_TOOLS)
    if _CAP_HINT_RE.search(instruction):
        selected.update(_MCP_CAP_TOOLS)
    elif mcp_context_for():
        selected.update({"call_mcp_tool", "read_mcp_resource", "get_mcp_prompt"})
    if _NOTIFY_HINT_RE.search(instruction):
        selected.update(_NOTIFY_TOOLS)
    if _SCHEDULE_HINT_RE.search(instruction):
        selected.update(_SCHEDULE_TOOLS)
    if _MEMORY_DEL_HINT_RE.search(instruction):
        selected.update(_MEMORY_ADMIN_TOOLS)
    if _BACKUP_HINT_RE.search(instruction):
        selected.update({"list_file_backups", "restore_file_backup"})

    if profile == "lightweight" and has_office:
        profile = "office"
    return profile, frozenset(selected)


class ContextInjectionMiddleware(AgentMiddleware):
    """
    动态提示词：把运行时上下文注入系统提示词。

    对应课件 09 章 4.1 节（courseware/langChain/尚硅谷-09-上下文与记忆.pdf）。区别是课件用 before_model 提前退出，
    这里用 wrap_model_call 改写请求的 system prompt，不中断流程。

    wrap_model_call 把上下文信息追加到系统提示词末尾。
    权限提示不再作为 AIMessage 插入历史，避免供应商将它当作已完成的回答。
    """

    def before_agent(self, state: AgentState, runtime: Runtime) -> None:
        """从本轮用户指令启用单次命令或安装约束，不继承上轮已消耗的次数。"""
        ctx = _ctx(runtime)
        latest = next((m for m in reversed(state["messages"]) if isinstance(m, HumanMessage)), None)
        instruction = latest.content if latest is not None and isinstance(latest.content, str) else ""
        ctx.single_command = ctx.repair_session is None and bool(re.search(
            r"(?:只|仅)(?:运行|执行)(?:一|1)次", instruction,
        ))
        ctx.single_install = ctx.repair_session is None and bool(re.search(
            r"(?:只|仅)调用(?:一|1)次\s*install_python_dependency", instruction,
        ))
        ctx.command_attempted = False
        ctx.unlocked_tools.clear()
        ctx.tool_discovery_log.clear()
        ctx.tool_profile, ctx.base_tool_names = _select_run_tool_profile(instruction, ctx)

    def wrap_model_call(self, request, handler):
        """
        包裹模型调用：改写请求的系统提示词，再交给下游执行。

        为什么用 wrap_model_call 而不是 before_model：
            before_model 只能往消息列表里追加内容，
            改不了「这一次请求用哪个系统提示词」。
            wrap_model_call 能拿到 request，改造完再交给 handler 继续往下走。

        注意：
            system_prompt 只是只读 property，直接赋值会抛 DeprecationWarning，
            要改得用 override() 造一个新的 request。
        """
        ctx = _ctx(request.runtime)
        check_paused(ctx)

        # 要追加到系统提示词末尾的上下文信息。
        mode = getattr(ctx, "execution_mode", "standard")
        if mode == "readonly":
            permission_text = "只读模式（禁止所有写入、命令及外部访问）"
        elif mode == "allow_all":
            permission_text = "完全允许（所有已登记工具直接执行，无需审批；仍受工作区边界与 OS 沙箱约束）"
        elif mode == "strict":
            permission_text = "严格审批（所有有副作用及外部访问工具均需逐次审批，禁用会话级自动放行）"
        else:
            permission_text = (
                "需要逐次授权"
                if not ctx.allow_write and ctx.approval_handler is not None
                else "允许" if ctx.allow_write else "禁止"
            )
        scope = getattr(ctx, "execution_scope", "workspace")
        scope_text = (
            "此计算机（本机模式：可访问本机非敏感路径与已安装 CLI；~/.ssh、Keychains、浏览器凭据与 APP_HOME 等敏感目录仍硬禁止访问。"
            "查找本机工具/软件时优先用 `which -a` 或查看常见安装目录 `/opt/homebrew/bin`、`/usr/local/bin`、`~/.local/bin`、`/Applications`，"
            "定位到明确结果后立即汇总回复，不要对 `~/Desktop`、`~/Documents`、`~/Downloads` 等大目录执行全盘 `mdfind` 或深层递归 `find`）"
            if scope == "host"
            else "当前项目工作区"
        )
        extra = (
            f"\n\n[运行时上下文]\n"
            f"任务名：{ctx.task_name}\n"
            f"触发方式：{ctx.trigger}\n"
            f"执行范围：{scope_text}\n"
            f"执行模式：{mode}\n"
            f"写权限：{permission_text}"
        )
        if mode != "readonly" and callable(ctx.approval_handler):
            extra += (
                "\n本轮有逐次审批入口。任务范围明确后，直接调用对应工具提交审批；"
                "无需在普通回复里询问是否允许开始。若开发计划需要范围授权，"
                "仍须按计划流程等待授权后再修改。单次调用被拒绝后，"
                "只可继续不依赖该调用且仍在有效授权范围内的步骤；"
                "未运行的检查不得声称通过。"
            )
        latest = next((message for message in reversed(request.messages)
                       if isinstance(message, HumanMessage) and isinstance(message.content, str)), None)
        # 只按本轮用户指令选择已启用 Skill。工具结果与普通文件
        # 都不能决定加载什么系统级说明，也不会写入会话历史。
        skill_part = skill_context_for(latest.content, workspace=ctx.workspace) if latest is not None else ""
        extra += skill_part
        mcp_part = mcp_context_for()
        extra += mcp_part
        if ctx.single_install:
            extra += (
                "\n本轮只调用一次 install_python_dependency。该工具会先展示实际解释器、"
                "安装命令和版本供审批；不要用 run_command 探测解释器或复查安装。"
            )
        with workspace_scope(ctx.workspace):
            rules = current_workspace_rules()
            if rules.blocked_paths or rules.read_only_paths or rules.instructions:
                rule_lines = ["\n\n[工作区规则]"]
                if rules.blocked_paths:
                    rule_lines.append("禁止访问路径：" + "、".join(rules.blocked_paths))
                if rules.read_only_paths:
                    rule_lines.append("只读路径：" + "、".join(rules.read_only_paths))
                if rules.instructions:
                    rule_lines.append("项目说明：" + rules.instructions)
                extra += "\n".join(rule_lines)
        memory_part = ""
        if request.runtime.store is not None and latest is not None:
            try:
                with workspace_scope(ctx.workspace):
                    memory_part = relevant_memory_context(request.runtime.store, latest.content)
                    extra += memory_part
            except Exception:
                # Store 暂时不可读时继续当前任务；不退回其他工作目录的记忆。
                logger.exception("读取相关长期记忆失败，本轮跳过注入")
        knowledge_part = ""
        if latest is not None and ctx.workspace is not None:
            try:
                with workspace_scope(ctx.workspace):
                    knowledge_part = relevant_knowledge_context(ctx.workspace, latest.content)
                    extra += knowledge_part
            except Exception:
                logger.exception("读取工作区知识索引失败，本轮跳过注入")
        extra += ctx.plan_state.consume_prompt_guidance()
        # P5：注入验收检查状态、问题修复轮次与任务预算剩余量，避免模型盲目重跑或越界写入。
        if ctx.plan_state.acceptance_checks or getattr(ctx, "dev_task_id", ""):
            p5_lines: list[str] = []
            if ctx.plan_state.acceptance_checks:
                checks_text = "；".join(
                    f"{ev.get('acceptance_id')}[{ev.get('status')}]"
                    for ev in list(ctx.plan_state.acceptance_checks.values())[-8:]
                )
                p5_lines.append(f"验收检查状态：{checks_text}")
            store = getattr(ctx, "runtime_store", None)
            if getattr(ctx, "dev_task_id", "") and store is not None and hasattr(store, "list_task_issues"):
                issues = [
                    iss for iss in store.list_task_issues(ctx.dev_task_id)
                    if iss.get("status") != "resolved"
                ]
                if issues:
                    issue_text = "；".join(
                        f"{iss['acceptance_id']}/{iss['test_id']}(已用 {iss['rounds_used']}/3 轮, {iss['status']})"
                        for iss in issues[:5]
                    )
                    p5_lines.append(f"待修复问题轮次：{issue_text}")
            if getattr(ctx, "dev_task_id", "") or ctx.plan_state.todos:
                b = ctx.task_budget_summary()
                rem = b["remaining"]
                cost_label = (
                    f"已用 ${b['used']['cost_usd']:.4f}"
                    if b["cost_status"] == "known" and b["used"]["cost_usd"] is not None
                    else "费用未知"
                )
                p5_lines.append(
                    f"任务总预算剩余：模型 {rem['model_calls']}/{b['max_model_calls']} 次、"
                    f"工具 {rem['tool_calls']}/{b['max_tool_calls']} 次、"
                    f"Token {rem['tokens'] if rem['tokens'] is not None else '未知'}/{b['max_run_tokens']}、"
                    f"时长 {rem['duration_seconds']}s/{b['max_run_duration_seconds']}s（{cost_label}）"
                )
            if p5_lines:
                extra += "\n\n[验证与预算状态]\n" + "\n".join(p5_lines)
        # Phase 12.1：跨轮压缩与重启续跑时优先注入任务级结构化笔记与里程碑状态。
        store_for_notes = getattr(ctx, "runtime_store", None)
        dev_task_id_val = getattr(ctx, "dev_task_id", "")
        if dev_task_id_val and store_for_notes is not None:
            p12_lines: list[str] = []
            if hasattr(store_for_notes, "list_dev_task_milestones"):
                ms_list = store_for_notes.list_dev_task_milestones(dev_task_id_val)
                if ms_list:
                    ms_text = "；".join(
                        f"{m.get('id')}:{m.get('title')}[{m.get('status')}]"
                        for m in ms_list[:8]
                    )
                    p12_lines.append(f"里程碑进度：{ms_text}")
            if hasattr(store_for_notes, "get_dev_task_notes"):
                notes = store_for_notes.get_dev_task_notes(dev_task_id_val)
                for label, key in (("已确认设计决策", "decisions"), ("接口约定", "contracts"), ("踩坑记录", "pitfalls")):
                    items = notes.get(key) or []
                    if items:
                        p12_lines.append(f"{label}：" + "；".join(items[-6:]))
            if p12_lines:
                extra += "\n\n[结构化任务笔记与里程碑]\n" + "\n".join(p12_lines)
        # 工作台批准范围后会在同一轮中切换执行副本。把当前真实状态逐次注入模型，
        # 避免模型沿用批准前的“副本不存在”结论而手工复制或改写原目录。
        isolated_copy = getattr(ctx, "isolated_copy", None)
        authorization = getattr(ctx, "plan_authorization", None)
        if isolated_copy is not None and authorization is not None and not authorization.revoked:
            extra += (
                "\n\n[开发任务隔离副本已就绪]\n当前计划范围已获批准。运行时已经创建隔离副本，"
                "文件工具和开发检查命令会自动在副本中执行。继续传项目根目录的相对路径；"
                "不要手工创建或复制另一份项目，也不要把 p4-work/ 等前缀加到路径或命令 cwd。"
                "仅更新计划步骤进度时原样保留候选文件、命令、验收项与步骤说明；"
                "改变这些字段会使当前范围授权失效。本轮结束后授权失效；"
                "每批写入后用 review_copy_changes 核对。"
            )
        workspace_switched = ctx.sync_observation_workspace(ctx.workspace)
        stale_files = ctx.detect_stale_files(ctx.workspace)
        if workspace_switched:
            extra += (
                "\n\n[工作区切换隔离]\n检测到工作区已切换，已清空旧工作区的文件摘要与约束缓存；"
                "禁止复用旧工作区文件内容，请基于当前工作区重新读取。"
            )
        if stale_files:
            extra += (
                "\n\n[文件变更提醒]\n以下已读文件自上次读取后在磁盘上已发生变化（或被删除）："
                + "、".join(stale_files[:8])
                + "。修改或引用前请先重新调用 read_file 获取最新内容。"
            )
        # Phase 8：本轮图片附件处理。Checkpointer 仅存路径引用；
        # 支持视觉的模型临时注入 base64 image_url（仅限本次调用），否则提示调用 ocr_document。
        vision_attachment_blocks: list[dict[str, Any]] = []
        raw_attachments = list(getattr(ctx, "attachments", None) or [])
        if raw_attachments:
            from agent.config import MODEL
            import base64
            import mimetypes
            from agent.tools import files as files_mod

            if MODEL.supports_vision_effective():
                with workspace_scope(ctx.workspace):
                    for rel_path in raw_attachments[:4]:
                        resolved, err = files_mod._resolve_safe(rel_path)
                        if err or resolved is None or not resolved.is_file():
                            continue
                        try:
                            raw_bytes = resolved.read_bytes()
                        except OSError:
                            continue
                        if len(raw_bytes) > 5 * 1024 * 1024:
                            continue
                        mime, _ = mimetypes.guess_type(resolved.name)
                        if not mime or not mime.startswith("image/"):
                            mime = "image/png"
                        b64 = base64.b64encode(raw_bytes).decode("ascii")
                        vision_attachment_blocks.append({
                            "type": "image_url",
                            "image_url": {"url": f"data:{mime};base64,{b64}"},
                        })
                if vision_attachment_blocks:
                    extra += (
                        "\n\n[本轮图片附件]\n已为支持视觉的模型附带以下图片："
                        + "、".join(raw_attachments[:4])
                        + "。"
                    )
            else:
                extra += (
                    "\n\n[本轮图片附件（当前模型不支持直接看图）]\n"
                    "用户本轮上传了图片："
                    + "、".join(raw_attachments[:4])
                    + "。请先调用 ocr_document 工具识别图片中的文字后再回答，不要臆测图片内容。"
                )

        # 部分兼容模型在工具调用前仍会用英文叙述行动。每次模型调用都把语言规则
        # 放在动态上下文末尾，覆盖长会话里旧消息或工具输出的语言惯性。
        extra += (
            "\n\n[本轮输出语言]\n除非用户明确要求其他语言，所有可见的进度说明、"
            "Markdown 标题和最终答复都用简体中文；不要先用英文叙述行动。"
            "源码、命令、路径、技术标识符及引用的日志或工具输出保持原文。"
            "\n若需更新执行清单（write_todos）或调用其他收尾工具，请先完成全部工具调用，"
            "再在最后一轮单独输出最终总结，不要在输出完整总结的同一轮末尾附带工具调用。"
        )

        # system_prompt 只是只读 property，直接赋值已废弃；改用 override 造新 request
        base = request.system_message
        content = base.text if base is not None else ""

        # override 是「替换」语义，不是「追加」语义。
        #
        # 所以必须把原提示词的内容拼回去，
        # 否则原提示词会被冲掉 ——
        # 模型就不知道自己该怎么扮演了。
        available_tools = list(request.tools)
        tool_names_in_request = {getattr(t, "name", "") for t in available_tools}
        is_full_registry = len(available_tools) >= 40 or "search_tools" in tool_names_in_request
        if ctx.base_tool_names is None:
            instruction = latest.content if latest is not None and isinstance(latest.content, str) else ""
            ctx.tool_profile, ctx.base_tool_names = _select_run_tool_profile(instruction, ctx)

        active_profile = ctx.tool_profile or "all"
        if ctx.single_install:
            active_profile = "single_install"
            available_tools = [
                tool for tool in available_tools if (
                    tool.name == "install_python_dependency"
                    or decide_tool_permission(tool.name, allow_write=False) == "allow"
                )
            ]
        elif ctx.single_command:
            active_profile = "single_command"
        elif is_full_registry and ctx.base_tool_names is not None:
            allowed_names = set(ctx.base_tool_names) | set(ctx.unlocked_tools)
            available_tools = [tool for tool in available_tools if tool.name in allowed_names]
        if (ctx.single_command or ctx.single_install) and ctx.command_attempted:
            available_tools = []
        if ctx.plan_state.terminated_by_user or getattr(ctx, "force_final_answer", False):
            available_tools = []

        from ..config import MODEL, RUNTIME, disabled_tool_names
        from ..context_ops import (
            build_repo_map,
            compute_adaptive_budget,
            compute_top_context_consumers,
            deduplicate_read_tool_messages,
            downgrade_old_image_messages,
            estimate_text_tokens,
            infer_task_phase,
        )

        # 按任务阶段动态注入阶段提示 + 子 Agent 上下文隔离引导
        instruction_text = latest.content if latest is not None and isinstance(latest.content, str) else ""
        req_state = getattr(request, "state", None)
        task_phase, phase_hint = infer_task_phase(req_state.get("todos") if isinstance(req_state, dict) else None, instruction_text)
        if phase_hint:
            extra += f"\n\n[任务阶段指引]\n{phase_hint}"

        # 轻量 Repo Map：仅在开发/全量工具档且尚无大量已读文件时注入工作区骨架
        repo_map_part = ""
        if active_profile in {"coding", "all"} and ctx.workspace and len(ctx.file_digests) < 4:
            repo_map_part = build_repo_map(ctx.workspace, max_chars=2_400)
            if repo_map_part:
                extra += f"\n\n{repo_map_part}"

        # 加载会话持久化元数据中的手动钉住约束与手动 /compact 摘要（零异常回退）
        all_pinned = list(dict.fromkeys([*ctx.pinned_constraints, *ctx.key_constraints]))
        if ctx.thread_id:
            try:
                from runtime.storage import get_runtime_store
                meta = get_runtime_store().get_thread_context_state(ctx.thread_id)
                for c in meta.get("pinned_constraints") or []:
                    if c and c not in all_pinned:
                        all_pinned.append(c)
                if meta.get("compact_summary") and not ctx.manual_compact_summary:
                    ctx.manual_compact_summary = str(meta["compact_summary"])
            except Exception:
                pass
        if all_pinned:
            extra += "\n\n[用户手动钉住的必须遵守规则]\n" + "\n".join(f"- {c}" for c in all_pinned[-10:])

        disabled_now = disabled_tool_names()
        if disabled_now:
            available_tools = [tool for tool in available_tools if getattr(tool, "name", "") not in disabled_now]

        # 保持 SystemMessage 为静态前缀，动态上下文放到请求末尾 context_hint 以命中前缀缓存。
        system_message = SystemMessage(content=content or "")
        hint_text = extra.strip()
        dynamic_hint = HumanMessage(content=hint_text, name="context_hint") if hint_text else None
        filtered_messages = [
            message for message in request.messages
            if not (
                isinstance(message, (AIMessage, HumanMessage))
                and message.name == "context_hint"
                and not getattr(message, "tool_calls", None)
            )
            and not (
                isinstance(message, AIMessage)
                and not getattr(message, "tool_calls", None)
                and not (message.content if isinstance(message.content, str) else "").strip()
                and not (isinstance(message.content, list) and message.content)
            )
        ]
        # 1) 折叠重复只读工具结果；2) 将更早轮次图片降级为文字占位
        deduped_messages, deduped_count = deduplicate_read_tool_messages(filtered_messages)
        slim_messages, downgraded_images = downgrade_old_image_messages(deduped_messages)

        # 按当前模型上下文窗口自适应预算（若环境变量显式指定或测试注入了非默认值，则以配置为准）
        cfg_budget = int(getattr(RUNTIME, "context_input_budget", CONTEXT_INPUT_BUDGET))
        cfg_recent = int(getattr(RUNTIME, "recent_history_budget", RECENT_HISTORY_BUDGET))
        explicit_budget = bool(os.environ.get("CONTEXT_INPUT_BUDGET")) or cfg_budget != CONTEXT_INPUT_BUDGET
        explicit_recent = bool(os.environ.get("RECENT_HISTORY_BUDGET")) or cfg_recent != RECENT_HISTORY_BUDGET
        eff_budget, eff_recent, model_window = compute_adaptive_budget(
            MODEL.model,
            MODEL.provider,
            cfg_budget,
            cfg_recent,
            explicit_budget=explicit_budget,
            explicit_recent=explicit_recent,
        )

        rolling_state = {
            "summary": ctx.rolling_summary,
            "cutoff": ctx.rolling_summary_cutoff,
            "constraints": list(all_pinned),
        }
        compacted_messages = _compact_messages_for_budget(
            slim_messages,
            system_message,
            budget=eff_budget,
            recent_budget_override=eff_recent,
            file_digests=ctx.file_digests,
            stale_files=stale_files,
            constraints=all_pinned,
            extra_messages=[dynamic_hint] if dynamic_hint is not None else None,
            calibration_ratio=ctx.token_calibration_ratio,
            rolling_state=rolling_state,
            manual_summary=ctx.manual_compact_summary,
        )
        ctx.rolling_summary = str(rolling_state.get("summary") or "")
        ctx.rolling_summary_cutoff = int(rolling_state.get("cutoff") or 0)
        sent_messages = [*compacted_messages, dynamic_hint] if dynamic_hint is not None else compacted_messages
        summary_msg = next(
            (m for m in compacted_messages if isinstance(m, HumanMessage) and m.name == "context_summary"),
            None,
        )
        schema_chars = _tool_schema_chars(available_tools)
        system_tokens_approx = count_tokens_approximately([system_message])
        tool_tokens_approx = max(0, schema_chars // 3)
        estimated_input_tokens = count_tokens_approximately([system_message, *sent_messages])
        instructions_and_tools_tokens = system_tokens_approx + tool_tokens_approx
        conversation_tokens = max(0, estimated_input_tokens - system_tokens_approx)
        budget_tokens = eff_budget
        metrics_snap = ctx.metrics.snapshot()
        dynamic_hint_tokens = estimate_text_tokens(hint_text) if hint_text else 0
        top_consumers = compute_top_context_consumers(
            system_tokens=system_tokens_approx,
            tool_tokens=tool_tokens_approx,
            tool_count=len(available_tools),
            messages=compacted_messages,
            dynamic_hint_tokens=dynamic_hint_tokens,
            calibration_ratio=ctx.token_calibration_ratio,
        )
        ctx.context_debug = {
            "system_chars": len(system_message.text or ""),
            "system_tokens_approx": system_tokens_approx,
            "tool_tokens_approx": tool_tokens_approx,
            "instructions_and_tools_tokens": instructions_and_tools_tokens,
            "conversation_tokens": conversation_tokens,
            "dynamic_hint_chars": len(hint_text),
            "skill_injected": bool(skill_part),
            "skill_chars": len(skill_part),
            "mcp_injected": bool(mcp_part),
            "mcp_chars": len(mcp_part),
            "memory_injected": bool(memory_part),
            "memory_chars": len(memory_part),
            "knowledge_injected": bool(knowledge_part),
            "knowledge_chars": len(knowledge_part),
            "repo_map_chars": len(repo_map_part),
            "task_phase": task_phase,
            "raw_messages_count": len(request.messages),
            "filtered_messages_count": len(filtered_messages),
            "sent_messages_count": len(sent_messages),
            "compacted": summary_msg is not None,
            "compacted_summary_chars": len(str(summary_msg.content)) if summary_msg is not None else 0,
            "estimated_input_tokens": estimated_input_tokens,
            "budget_tokens": budget_tokens,
            "model_window": model_window,
            "calibration_ratio": ctx.token_calibration_ratio,
            "deduped_count": deduped_count,
            "downgraded_images": downgraded_images,
            "offloaded_count": len(ctx.offloaded_tools),
            "offloaded_tools": list(ctx.offloaded_tools[-8:]),
            "pinned_constraints": list(all_pinned[-10:]),
            "top_consumers": top_consumers,
            "available_tools_count": len(available_tools),
            "tool_count": len(available_tools),
            "tool_schema_chars": schema_chars,
            "tool_profile": active_profile,
            "unlocked_tools": sorted(ctx.unlocked_tools),
            "tool_discovery_log": list(ctx.tool_discovery_log),
            "cached_tokens": metrics_snap.get("cached_tokens"),
        }
        if vision_attachment_blocks:
            # 仅替换发给模型的临时用户消息副本（跳过末尾 context_hint），不修改 state["messages"] 或 Checkpointer。
            updated_messages = list(sent_messages)
            for idx in range(len(updated_messages) - 1, -1, -1):
                msg = updated_messages[idx]
                if isinstance(msg, HumanMessage) and getattr(msg, "name", None) != "context_hint":
                    text_content = msg.content if isinstance(msg.content, str) else str(msg.content)
                    updated_messages[idx] = HumanMessage(
                        content=[{"type": "text", "text": text_content}, *vision_attachment_blocks],
                        id=getattr(msg, "id", None),
                    )
                    break
            sent_messages = updated_messages

        new_request = request.override(
            system_message=system_message,
            # 首次尝试结束后不再给模型工具，要求它直接汇报。
            # 执行层仍会拦截忽略此工具清单的模型或并行调用。
            tools=available_tools,
            # 旧会话仍有内部提示；仅过滤并按预算压缩本次模型请求，不改持久化历史。
            # 保留带 tool_calls 的消息，避免破坏调用与结果的协议配对。
            messages=sent_messages,
        )
        return handler(new_request)


# ============================================================
# 4. 耗时与用量统计
# ============================================================

class TimingMiddleware(AgentMiddleware):
    """在本轮调用边界统计模型与工具，而非重复累计会话旧消息。"""

    @staticmethod
    def _save_call(ctx: AgentContext, record: dict[str, Any]) -> None:
        """轨迹故障不改变已完成的模型或工具操作，也不保存输入输出。"""
        if not ctx.run_id or ctx.on_call_record is None:
            return
        try:
            ctx.on_call_record({"run_id": ctx.run_id, **record})
        except Exception:
            logger.exception("无法保存调用轨迹：%s", ctx.run_id)

    @staticmethod
    def _enforce_hard_budget(ctx: AgentContext, *, for_tool: bool = False) -> None:
        """在模型/工具调用前强制校验单轮硬预算与任务级总预算（P5.4）。"""
        snap = ctx.metrics.snapshot()
        if not for_tool:
            token_limit = ctx.max_run_tokens if ctx.max_run_tokens is not None else RUNTIME.max_run_tokens
            total_tokens = snap.get("total_tokens")
            if token_limit > 0 and isinstance(total_tokens, int) and total_tokens >= token_limit:
                raise RunBudgetExceededError(f"已达到单轮 Token 硬预算上限（{total_tokens}/{token_limit}）。")

            cost_limit = ctx.max_run_cost_usd if ctx.max_run_cost_usd is not None else RUNTIME.max_run_cost_usd
            in_tok = snap.get("input_tokens")
            out_tok = snap.get("output_tokens")
            if cost_limit > 0 and isinstance(in_tok, int) and isinstance(out_tok, int):
                from runtime.storage import estimate_run_cost

                cost = estimate_run_cost(
                    provider=MODEL.provider,
                    model=MODEL.model,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                )
                if cost is not None and cost >= cost_limit:
                    raise RunBudgetExceededError(f"已达到单轮费用硬预算上限（${cost:.6f}/${cost_limit:.6f}）。")

        # 任务级总预算控制（含探索与续跑）：仅在关联开发任务或显式配置了工具上限时启用。
        if getattr(ctx, "dev_task_id", "") or getattr(ctx, "max_tool_calls", None) is not None:
            summary = ctx.task_budget_summary()
            if summary.get("exhausted"):
                reason = "任务总预算已耗尽：" + "；".join(summary.get("exhausted_reasons") or ["达到上限"])
                ctx.budget_exhausted_reason = reason
                ctx.pause_reason = reason
                if getattr(ctx, "plan_authorization", None) is not None and not ctx.plan_authorization.revoked:
                    ctx.plan_authorization.revoke(reason)
                    store = getattr(ctx, "runtime_store", None)
                    if store is not None and hasattr(store, "revoke_plan_authorization"):
                        store.revoke_plan_authorization(
                            ctx.plan_authorization.authorization_id, status="revoked", reason=reason,
                        )
                if hasattr(ctx, "persist_plan_version") and ctx.plan_state.version > 0:
                    ctx.persist_plan_version(actor="model", action="budget_exhausted", summary=reason)
                raise RunBudgetExceededError(reason)

    def wrap_model_call(self, request, handler):
        ctx = _ctx(request.runtime)
        check_paused(ctx)
        self._enforce_hard_budget(ctx)
        started = time.perf_counter()
        call_id = f"model-{uuid.uuid4().hex}"
        try:
            response = handler(request)
        except Exception as exc:
            duration_ms = int((time.perf_counter() - started) * 1000)
            ctx.metrics.record_model(None, duration_ms, error=True)
            self._save_call(ctx, {"call_id": call_id, "kind": "model", "name": "",
                                  "status": "failed", "duration_ms": duration_ms,
                                  "error_type": type(exc).__name__})
            raise
        usages = [message.usage_metadata for message in response.result if isinstance(message, AIMessage)]
        usage = {
            key: sum(item[key] for item in usages)
            if usages and all(isinstance(item, dict) and isinstance(item.get(key), int)
                              and item[key] >= 0 for item in usages) else None
            for key in ("input_tokens", "output_tokens", "total_tokens")
        }
        cached_values: list[int] = []
        for item in usages:
            if not isinstance(item, dict):
                continue
            details = item.get("input_token_details")
            val = details.get("cache_read") if isinstance(details, dict) else None
            if not isinstance(val, int) or val < 0:
                val = item.get("cached_tokens")
            if isinstance(val, int) and val >= 0:
                cached_values.append(val)
        usage["cached_tokens"] = sum(cached_values) if usages and len(cached_values) == len(usages) else None
        duration_ms = int((time.perf_counter() - started) * 1000)
        ctx.metrics.record_model(usage, duration_ms)
        if isinstance(ctx.context_debug, dict):
            ctx.context_debug["cached_tokens"] = ctx.metrics.snapshot().get("cached_tokens")
            budget_tokens = int(ctx.context_debug.get("budget_tokens") or getattr(RUNTIME, "context_input_budget", CONTEXT_INPUT_BUDGET))
            inst_tools = int(ctx.context_debug.get("instructions_and_tools_tokens") or 0)
            est_total = int(ctx.context_debug.get("estimated_input_tokens") or 0) + int(ctx.context_debug.get("tool_tokens_approx") or 0)
            actual_in = usage.get("input_tokens")
            if isinstance(actual_in, int) and actual_in > 0 and est_total > 0:
                from ..context_ops import update_calibration_ratio
                ctx.token_calibration_ratio = update_calibration_ratio(
                    ctx.token_calibration_ratio, est_total, actual_in
                )
            used_tokens = int(actual_in) if isinstance(actual_in, int) and actual_in > 0 else est_total
            if inst_tools > used_tokens:
                inst_tools = used_tokens
            conv_tokens = max(0, used_tokens - inst_tools)
            avail_tokens = max(0, budget_tokens - used_tokens)
            cached_now = usage.get("cached_tokens")
            cache_hit_rate = (
                round(min(1.0, cached_now / float(used_tokens)), 3)
                if isinstance(cached_now, int) and cached_now >= 0 and used_tokens > 0
                else None
            )
            ctx.context_debug["last_input_tokens"] = used_tokens
            ctx.context_debug["instructions_and_tools_tokens"] = inst_tools
            ctx.context_debug["conversation_tokens"] = conv_tokens
            ctx.context_debug["available_tokens"] = avail_tokens
            ctx.context_debug["cache_hit_rate"] = cache_hit_rate
            ctx.context_debug["calibration_ratio"] = ctx.token_calibration_ratio
            try:
                from langgraph.config import get_stream_writer

                writer = get_stream_writer()
                if callable(writer):
                    writer({
                        "type": "context.usage",
                        "used_tokens": used_tokens,
                        "budget_tokens": budget_tokens,
                        "model_window": int(ctx.context_debug.get("model_window") or budget_tokens),
                        "instructions_and_tools_tokens": inst_tools,
                        "conversation_tokens": conv_tokens,
                        "available_tokens": avail_tokens,
                        "compacted": bool(ctx.context_debug.get("compacted")),
                        "cached_tokens": cached_now,
                        "cache_hit_rate": cache_hit_rate,
                        "calibration_ratio": ctx.token_calibration_ratio,
                        "offloaded_count": int(ctx.context_debug.get("offloaded_count") or 0),
                        "deduped_count": int(ctx.context_debug.get("deduped_count") or 0),
                        "downgraded_images": int(ctx.context_debug.get("downgraded_images") or 0),
                        "top_consumers": list(ctx.context_debug.get("top_consumers") or []),
                        "pinned_constraints": list(ctx.context_debug.get("pinned_constraints") or []),
                        "tool_count": int(ctx.context_debug.get("tool_count") or 0),
                        "sent_messages_count": int(ctx.context_debug.get("sent_messages_count") or 0),
                    })
            except Exception:
                pass
        self._save_call(ctx, {"call_id": call_id, "kind": "model", "name": "",
                              "status": "succeeded", "duration_ms": duration_ms,
                              "input_tokens": usage["input_tokens"],
                              "output_tokens": usage["output_tokens"],
                              "total_tokens": usage["total_tokens"]})
        return response

    def wrap_tool_call(self, request, handler):
        ctx = _ctx(request.runtime)
        check_paused(ctx)
        self._enforce_hard_budget(ctx, for_tool=True)
        started = time.perf_counter()
        tool_call = getattr(request, "tool_call", None)
        tool_call = tool_call if isinstance(tool_call, dict) else {}
        call_id = str(tool_call.get("id") or f"tool-{uuid.uuid4().hex}")[:256]
        name = str(tool_call.get("name") or "")[:128]
        try:
            result = handler(request)
        except Exception as exc:
            duration_ms = int((time.perf_counter() - started) * 1000)
            ctx.metrics.record_tool(duration_ms, error=True)
            self._save_call(ctx, {"call_id": call_id, "kind": "tool", "name": name,
                                  "status": "failed", "duration_ms": duration_ms,
                                  "error_type": type(exc).__name__})
            raise
        duration_ms = int((time.perf_counter() - started) * 1000)
        failed = getattr(result, "status", None) == "error"
        if not failed and ctx.workspace is not None:
            args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
            if name in {"read_file", "code_outline"} and isinstance(args.get("path"), str):
                ctx.record_file_digest(ctx.workspace, args["path"])
            elif name == "analyze_feature_impact" and isinstance(getattr(result, "content", None), str):
                for raw_line in result.content.splitlines():
                    if raw_line.startswith("- **") and ("先筛选后分页" in raw_line or "工作区隔离" in raw_line or "前端翻页状态" in raw_line):
                        ctx.record_constraint(raw_line.lstrip("- ").strip())
        # 超大工具输出自动落盘至 .axu/scratch/（含失败日志结构化压缩），避免撑爆上下文或诱发重读死循环
        if isinstance(result, ToolMessage) and isinstance(result.content, str) and ctx.workspace:
            from ..context_ops import offload_large_tool_output
            threshold = int(os.environ.get("CONTEXT_OFFLOAD_CHARS", "16000") or 16000)
            args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
            offloaded_text, meta = offload_large_tool_output(
                result.content,
                tool_name=name,
                call_id=call_id,
                workspace=ctx.workspace,
                tool_args=args,
                threshold=threshold,
            )
            if meta is not None:
                ctx.offloaded_tools.append(meta)
                if len(ctx.offloaded_tools) > 20:
                    ctx.offloaded_tools = ctx.offloaded_tools[-20:]
                result = result.model_copy(update={"content": offloaded_text})
        ctx.metrics.record_tool(duration_ms, error=failed)
        self._save_call(ctx, {"call_id": call_id, "kind": "tool", "name": name,
                              "status": "failed" if failed else "succeeded",
                              "duration_ms": duration_ms,
                              "error_type": "ToolMessageError" if failed else None})
        return result

    def after_agent(self, state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
        """
        整个 Agent 跑完之后，打印用量统计。

        注意：
            token 用量来自 AIMessage 上的 usage_metadata，
            而有些供应商的流式响应不返回它（比如 MiniMax）。
            这种情况下宁可不报，也不能报假的 0 ——
            「调用 0 次」会让人误以为模型根本没被调用。
        """
        if not isinstance(getattr(runtime, "context", None), AgentContext):
            print("本轮 token 用量不可用（未提供运行上下文）")
            return None
        ctx = _ctx(runtime)
        from ..redaction import redact_sensitive_text
        task_label = redact_sensitive_text(ctx.task_name)
        metrics = ctx.metrics.snapshot()
        if metrics["total_tokens"] is not None:
            print(
                f"[{task_label}] 本轮模型调用 {metrics['model_calls']} 次，"
                f"累计 token {metrics['total_tokens']}"
            )
        else:
            # 任何一次模型请求缺用量时，不能把其余请求之和称为整轮用量。
            print(
                f"[{task_label}] 本轮模型调用 {metrics['model_calls']} 次，"
                "token 用量不可用（供应商未完整返回）"
            )
        return None


# ============================================================
# 5. 模型降级（Phase 9.1：复用 FAST_MODEL_*，仅在重试耗尽后触发）
# ============================================================

_TRANSIENT_FALLBACK_ERRORS = frozenset({
    "RateLimitError", "APITimeoutError", "TimeoutError", "ReadTimeout",
    "APIConnectionError", "InternalServerError", "ServiceUnavailableError",
    "BadGatewayError", "GatewayTimeoutError",
})


def _is_fallback_eligible_error(exc: Exception) -> bool:
    """仅对 429/402/5xx/超时/限流等瞬态故障降级；取消信号绝不降级。"""
    if exc.__class__.__name__ in {"RunCancelledError", "RunPausedError", "KeyboardInterrupt"}:
        return False
    if exc.__class__.__name__ in _TRANSIENT_FALLBACK_ERRORS:
        return True
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int) and (status_code in {402, 429} or status_code >= 500):
        return True
    text = str(exc).lower()
    return any(tok in text for tok in ("429", "402", "rate limit", "too many requests", "timeout", "timed out", "502", "503", "504", "500"))


class ModelFallbackMiddleware(AgentMiddleware):
    """主模型在重试耗尽后仍遇瞬态故障时，自动降级至已配置的 FAST_MODEL_*。"""

    def wrap_model_call(self, request, handler):
        from ..config import MODEL, FAST_MODEL, build_fast_model, has_fast_model_configured

        try:
            return handler(request)
        except Exception as exc:
            if not has_fast_model_configured() or not _is_fallback_eligible_error(exc):
                raise
            ctx = _ctx(request.runtime)
            cancel_ev = getattr(ctx, "cancel_event", None)
            pause_ev = getattr(ctx, "pause_requested", None)
            if (cancel_ev is not None and cancel_ev.is_set()) or (pause_ev is not None and pause_ev.is_set()):
                raise
            fallback_model = build_fast_model()
            from_name = str(MODEL.model or "")
            to_name = str(FAST_MODEL.model or "")
            reason = f"{type(exc).__name__}"
            started = time.perf_counter()
            ok = False
            try:
                result = handler(request.override(model=fallback_model))
                ok = True
                return result
            finally:
                duration_ms = int((time.perf_counter() - started) * 1000)
                if callable(ctx.on_call_record):
                    try:
                        ctx.on_call_record({
                            "call_id": f"fallback-{int(time.time() * 1000)}",
                            "kind": "model",
                            "name": f"fallback:{to_name}",
                            "status": "succeeded" if ok else "failed",
                            "duration_ms": duration_ms,
                            "error_type": None if ok else reason,
                        })
                    except Exception:
                        logger.exception("记录模型降级调用失败")
                try:
                    from langgraph.config import get_stream_writer

                    writer = get_stream_writer()
                    if callable(writer):
                        writer({
                            "type": "model.fallback",
                            "from_model": from_name,
                            "to_model": to_name,
                            "reason": reason,
                            "duration_ms": duration_ms,
                        })
                except Exception:
                    pass


# ============================================================
# 6. 中间件清单
# ============================================================

# CUSTOM_MIDDLEWARE：本项目自定义的中间件实例列表。
#
# create_agent 接收中间件实例，这里集中构造。
#
# 顺序的意义（见 agent/graph.py）：
#   中间件栈是 LIMITS → RETRY → TODO → CONTEXT_EDITING → CUSTOM_MIDDLEWARE。
#   放在最后意味着它能看到前面所有中间件处理过的状态，
#   比如只读闸门拦截后，统计中间件统计到的就是被拦之后的结果。
#
# 注意：EventBridgeMiddleware 不在这个列表里 ——
#   它要放在重试中间件的外层，所以单独在 graph.py 的栈首装配。
CUSTOM_MIDDLEWARE = [
    TaskGateMiddleware(),
    ContextInjectionMiddleware(),
    TimingMiddleware(),
]
