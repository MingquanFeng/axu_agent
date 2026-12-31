"""只读代码探索子代理工具（P1 长程任务上下文隔离）。

允许主 Agent 派发轻量子任务在独立上下文中完成跨文件定位、大纲分析或 Git 排查，
仅返回简洁的 `文件路径:行号` 与结论摘要，不污染主会话上下文。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import difflib
import hashlib
from pathlib import Path
import threading
import time
from typing import Any
import uuid

from langchain.agents import create_agent
from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from langgraph.config import get_stream_writer
from langgraph.errors import GraphRecursionError

from ..change_tracking import snapshot_copy
from ..config import build_fast_model
from ..context import (
    AgentContext,
    RunBudgetExceededError,
    TaskCancelledError,
    check_current_cancelled,
    get_current_context,
    resolve_runtime_store,
)
from ..isolated_copy import (
    cleanup_isolated_workspace_copy,
    create_isolated_workspace_copy,
)
from ..redaction import redact_sensitive_text
from ..run_snapshots import capture_pre_write_baselines, finalize_post_write_snapshots
from ..workspace import workspace_scope
from . import files as files_mod
from .code_nav import (
    CODE_NAV_TOOLS,
    _run_git,
    code_outline,
    git_diff,
    git_status,
    review_copy_changes,
)
from .edits import edit_file
from .files import (
    delete_file,
    directory_tree,
    file_info,
    list_files,
    read_file,
    search_files,
    search_text,
    write_file,
)

MAX_SUBAGENT_RESULT_CHARS = 6_000
MAX_SUBAGENT_RECURSION = 16
MAX_REVIEW_RECURSION = 8

_READONLY_EXPLORE_TOOLS = [
    list_files,
    directory_tree,
    search_files,
    search_text,
    read_file,
    file_info,
    *CODE_NAV_TOOLS,
]
_READONLY_REVIEW_TOOLS = [
    read_file,
    code_outline,
    git_status,
    git_diff,
    review_copy_changes,
]

_EXPLORE_SYSTEM_PROMPT = """你是一个只读代码库探索子代理。你的职责是快速定位代码、分析结构与排查只读 Git 状态。

严格遵守以下规则：
1. 你只有只读工具，禁止尝试修改任何文件或执行写操作。
2. 优先使用 `inspect_project_entries` 识别项目入口、多子项目工作目录与测试方式，用 `trace_call_path` 从页面文案或端点反查调用链（区分已证实调用与待验证动态引用），用 `analyze_feature_impact` 形成拟改文件、需核对调用方、测试、受保护路径与关键行为约束，再结合 `code_outline`、`batch_search_text`、`list_files` 按行号精准调用 `read_file`。
3. 最终回复必须简洁结构化：列出关键 `文件路径:行号`、符号名与核心结论，不要粘贴大段源码。"""


_REVIEW_SYSTEM_PROMPT = """你是一个独立只读代码审查子代理（Reviewer）。你的职责是在隔离副本交付前做风险排查。

严格遵守以下规则：
1. 你只有只读工具，禁止尝试修改任何文件或执行写操作。
2. 优先用 `git_diff`、`git_status`、`review_copy_changes` 与 `read_file` 核对当前变更，对照计划候选文件与验收项重点检查：
   - 是否存在计划范围外的越界修改；
   - 是否遗漏关键测试或有未验证逻辑；
   - 是否存在调试残留（print/console.log/pdb/debugger）、硬编码凭据或未处理的异常边界。
3. 最终回复仅输出简洁结构化审查意见（`结论`、`越界风险`、`测试与遗漏`、`具体建议`），你只给风险提示，不代替运行时权限与验收闸门。"""


def _build_explorer_agent():
    return create_agent(
        model=build_fast_model(),
        tools=_READONLY_EXPLORE_TOOLS,
        system_prompt=_EXPLORE_SYSTEM_PROMPT,
        context_schema=AgentContext,
    )


def _build_reviewer_agent():
    return create_agent(
        model=build_fast_model(),
        tools=_READONLY_REVIEW_TOOLS,
        system_prompt=_REVIEW_SYSTEM_PROMPT,
        context_schema=AgentContext,
    )


def _extract_final_text(result: object) -> str:
    messages = result.get("messages", []) if isinstance(result, dict) else []
    for msg in reversed(messages):
        if isinstance(msg, AIMessage):
            content = msg.content
            if isinstance(content, str) and content.strip():
                return content.strip()
            if isinstance(content, list):
                parts = [
                    str(item.get("text", ""))
                    for item in content
                    if isinstance(item, dict) and item.get("type") == "text"
                ]
                joined = "\n".join(p for p in parts if p.strip()).strip()
                if joined:
                    return joined
    return "只读探索子代理未返回有效文本结论。"


@tool(parse_docstring=True)
def explore_codebase(task: str, path: str = ".") -> str:
    """派发只读探索子代理在工作区内进行跨文件代码定位或日志/Git 排查，仅返回精简结论摘要。

    Args:
        task: 具体的探索目标，例如“找出审批弹窗在前端和后端的完整处理链路”。
        path: 探索起点目录（相对于工作区），默认 '.'。

    Returns:
        精简的 `文件路径:行号` 定位与结论摘要。
    """
    cleaned_task = (task or "").strip()
    if not cleaned_task:
        return "task 不能为空。"
    if len(cleaned_task) > 2000:
        return "task 不能超过 2000 个字符。"

    root, err = files_mod._scan_root(path)
    if root is None:
        return err

    check_current_cancelled()
    ws = files_mod.workspace_root()
    rel_root = str(root.relative_to(ws)) or "."
    explorer = _build_explorer_agent()
    ctx = AgentContext(
        task_name="explore_codebase",
        trigger="subagent",
        allow_write=False,
        execution_mode="readonly",
        workspace=ws,
    )
    prompt = f"探索目录：{rel_root}\n探索任务：{cleaned_task}"
    try:
        result = explorer.invoke(
            {"messages": [HumanMessage(content=prompt)]},
            config={"recursion_limit": MAX_SUBAGENT_RECURSION},
            context=ctx,
        )
    except GraphRecursionError:
        return (
            f"只读探索达到步数预算上限（{MAX_SUBAGENT_RECURSION} 步），未能完整遍历 `{rel_root}`。"
            "请缩小 path 目录范围或将探索任务拆分为更具体的问题。"
        )
    except RunBudgetExceededError as exc:
        return f"只读探索超出运行预算，已停止：{exc}"
    except TaskCancelledError:
        return "只读探索已取消，未继续扫描工作区。"
    except PermissionError as exc:
        return f"只读探索因权限受限未完成：{exc}"
    text = redact_sensitive_text(_extract_final_text(result))
    if len(text) > MAX_SUBAGENT_RESULT_CHARS:
        return text[:MAX_SUBAGENT_RESULT_CHARS] + "\n…[子代理摘要已截断]"
    return text


@tool(parse_docstring=True)
def review_changes(
    focus: str = "",
    runtime: ToolRuntime[AgentContext, dict] = None,
) -> str:
    """派发独立只读审查子代理检查当前工作区/隔离副本的代码变更范围、测试覆盖与潜在风险。

    Args:
        focus: 可选重点审查方向（如“检查权限边界与测试覆盖”）。

    Returns:
        结构化审查结论摘要（仅作风险提示，不替代运行时权限与核验闸门）。
    """
    check_current_cancelled()
    parent_ctx = getattr(runtime, "context", None) if runtime is not None else None
    if not isinstance(parent_ctx, AgentContext):
        parent_ctx = get_current_context()

    ws = files_mod.workspace_root()
    has_isolated_copy = isinstance(parent_ctx, AgentContext) and getattr(parent_ctx, "isolated_copy", None) is not None
    git_code, git_stat = _run_git(["status", "--short"])
    if not has_isolated_copy and (git_code is None or git_code != 0):
        return "结论：当前工作区不是 Git 仓库且未启用隔离开发副本，无代码变更 diff 可供审查（无需重试）。"
    if not has_isolated_copy and not (git_stat or "").strip():
        return "结论：当前 Git 工作区无未提交变更，无需额外代码审查。"

    scope_lines: list[str] = []
    if (git_stat or "").strip():
        scope_lines.append("当前 Git 变更摘要：\n" + "\n".join(git_stat.splitlines()[:40]))
    if isinstance(parent_ctx, AgentContext):
        todos = parent_ctx.plan_state.snapshot().get("todos") or []
        candidate_files: list[str] = []
        acceptance_ids: list[str] = []
        for todo in todos:
            if isinstance(todo, dict):
                candidate_files.extend(str(f) for f in (todo.get("candidate_files") or []) if f)
                acceptance_ids.extend(str(a) for a in (todo.get("acceptance_ids") or []) if a)
        if candidate_files:
            scope_lines.append("计划候选文件：" + "、".join(dict.fromkeys(candidate_files)))
        if acceptance_ids:
            scope_lines.append("关联验收项：" + "、".join(dict.fromkeys(acceptance_ids)))

    reviewer = _build_reviewer_agent()
    ctx = AgentContext(
        task_name="review_changes",
        trigger="subagent",
        allow_write=False,
        execution_mode="readonly",
        workspace=ws,
    )
    prompt = "请审查当前工作区/隔离副本的全部代码变更。"
    if scope_lines:
        prompt += "\n" + "\n".join(scope_lines)
    if str(focus or "").strip():
        prompt += f"\n重点关注：{str(focus).strip()[:500]}"

    try:
        result = reviewer.invoke(
            {"messages": [HumanMessage(content=prompt)]},
            config={"recursion_limit": MAX_REVIEW_RECURSION},
            context=ctx,
        )
    except GraphRecursionError:
        return f"只读审查达到步数预算上限（{MAX_REVIEW_RECURSION} 步），已根据既有变更摘要停止；请勿重试。"
    except RunBudgetExceededError as exc:
        return f"只读审查超出运行预算，已停止：{exc}"
    except TaskCancelledError:
        return "只读审查已取消。"
    except PermissionError as exc:
        return f"只读审查因权限受限未完成：{exc}"

    text = redact_sensitive_text(_extract_final_text(result))
    if len(text) > MAX_SUBAGENT_RESULT_CHARS:
        text = text[:MAX_SUBAGENT_RESULT_CHARS] + "\n…[审查摘要已截断]"
    if isinstance(parent_ctx, AgentContext):
        parent_ctx.last_code_review = text
    return text


_WORKER_SYSTEM_PROMPT = """你是一个在独立隔离工作区副本中执行受控子任务的协作 Agent。

严格遵守以下规则：
1. 你只在分配给你的隔离副本中工作，完成分配的 `子任务目标`，不要修改无关文件。
2. 修改文件前先用 `read_file` 确认上下文；尽量使用 `edit_file` 或 `write_file` 完成最小、准确的改动。
3. 完成后用简洁的中文总结：修改了哪些文件、完成了什么、以及是否存在未解决的边界问题。"""

_PARALLEL_WORKER_TOOLS = [
    list_files,
    directory_tree,
    search_files,
    search_text,
    read_file,
    file_info,
    code_outline,
    write_file,
    edit_file,
    delete_file,
]

MAX_PARALLEL_WORKERS = 3
MAX_WORKER_RECURSION = 16


def _build_parallel_worker_agent():
    return create_agent(
        model=build_fast_model(),
        tools=_PARALLEL_WORKER_TOOLS,
        system_prompt=_WORKER_SYSTEM_PROMPT,
        context_schema=AgentContext,
    )


def _emit_multi_agent_event(payload: dict[str, Any]) -> None:
    try:
        writer = get_stream_writer()
        writer({"type": "multi_agent.update", **payload})
    except Exception:
        pass


def _extract_tokens_from_result(result: object) -> int:
    total = 0
    messages = result.get("messages", []) if isinstance(result, dict) else []
    for msg in messages:
        usage = getattr(msg, "usage_metadata", None)
        if isinstance(usage, dict):
            tok = usage.get("total_tokens")
            if isinstance(tok, int):
                total += tok
            else:
                total += int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
    return total


def _sha256_file_bytes(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _diff_copy_against_baseline(copy_root: Path, baseline: dict[str, str]) -> dict[str, dict[str, Any]]:
    """计算隔离副本相对基线的所有新建/修改/删除文件。"""
    current = snapshot_copy(copy_root)
    changes: dict[str, dict[str, Any]] = {}
    for rel in sorted(baseline.keys() | current.keys()):
        old_sha = baseline.get(rel)
        new_sha = current.get(rel)
        if old_sha == new_sha:
            continue
        if old_sha is None:
            kind = "added"
        elif new_sha is None:
            kind = "deleted"
        else:
            kind = "modified"
        content: bytes | None = None
        if new_sha is not None:
            content = (copy_root / rel).read_bytes()
        changes[rel] = {
            "kind": kind,
            "before_sha256": old_sha,
            "after_sha256": new_sha,
            "content": content,
        }
    return changes


def _run_single_isolated_worker(
    *,
    worker_id: str,
    role: str,
    task: str,
    allowed_paths: list[str],
    source_ws: Path,
    shared_cancel: threading.Event,
    parent_cancel: threading.Event | None,
    batch_id: str,
) -> dict[str, Any]:
    started = time.perf_counter()
    if shared_cancel.is_set() or (parent_cancel is not None and parent_cancel.is_set()):
        return {
            "id": worker_id,
            "role": role,
            "status": "cancelled",
            "duration_ms": 0,
            "tokens": 0,
            "changed_files": [],
            "changes": {},
            "summary": "因并行批次取消而跳过执行。",
            "error": "",
        }
    copy = None
    try:
        copy = create_isolated_workspace_copy(
            source_ws,
            task_id=f"{batch_id}-{worker_id}",
            authorization_id=batch_id,
            prepare_env=False,
        )
        worker_agent = _build_parallel_worker_agent()
        worker_cancel = threading.Event()

        def _is_cancelled() -> bool:
            if shared_cancel.is_set() or (parent_cancel is not None and parent_cancel.is_set()):
                worker_cancel.set()
                return True
            return False

        if _is_cancelled():
            raise TaskCancelledError("并行子任务已被取消")

        worker_ctx = AgentContext(
            task_name=f"parallel:{worker_id}",
            trigger="subagent",
            allow_write=True,
            execution_mode="allow_all",
            workspace=Path(copy.copy_root),
            cancel_event=shared_cancel,
        )
        prompt = f"角色：{role}\n子任务目标：{task}"
        if allowed_paths:
            prompt += "\n建议关注/修改的文件范围：" + "、".join(allowed_paths)
        with workspace_scope(copy.copy_root, rules=copy.inherited_rules):
            result = worker_agent.invoke(
                {"messages": [HumanMessage(content=prompt)]},
                config={"recursion_limit": MAX_WORKER_RECURSION},
                context=worker_ctx,
            )
        if _is_cancelled():
            raise TaskCancelledError("并行子任务已被取消")

        changes = _diff_copy_against_baseline(Path(copy.copy_root), copy.copied_files)
        summary = redact_sensitive_text(_extract_final_text(result))[:1200]
        tokens = _extract_tokens_from_result(result)
        duration_ms = int((time.perf_counter() - started) * 1000)
        return {
            "id": worker_id,
            "role": role,
            "status": "succeeded",
            "duration_ms": duration_ms,
            "tokens": tokens,
            "changed_files": sorted(changes.keys()),
            "changes": changes,
            "baseline": copy.copied_files,
            "summary": summary,
            "error": "",
        }
    except TaskCancelledError:
        return {
            "id": worker_id,
            "role": role,
            "status": "cancelled",
            "duration_ms": int((time.perf_counter() - started) * 1000),
            "tokens": 0,
            "changed_files": [],
            "changes": {},
            "summary": "子任务已取消。",
            "error": "",
        }
    except Exception as exc:
        return {
            "id": worker_id,
            "role": role,
            "status": "failed",
            "duration_ms": int((time.perf_counter() - started) * 1000),
            "tokens": 0,
            "changed_files": [],
            "changes": {},
            "summary": "",
            "error": redact_sensitive_text(f"{type(exc).__name__}: {exc}")[:400],
        }
    finally:
        cleanup_isolated_workspace_copy(copy)


@tool(parse_docstring=True)
def dispatch_parallel_subtasks(
    subtasks: list[dict[str, Any]],
    fail_fast: bool = False,
    runtime: ToolRuntime[AgentContext, dict] = None,
) -> str:
    """将复杂任务拆分为 1~3 个独立子任务，在各自隔离工作区副本中并发执行，经冲突检测与审查后安全合并。

    Args:
        subtasks: 子任务列表（1~3 项），每项包含 `role`（角色名）、`task`（子任务目标），可选 `id` 与 `allowed_paths`。
        fail_fast: 任一子任务失败时是否立即取消其余未完成子任务，默认 False。

    Returns:
        包含各子 Agent 状态、耗时、Token、合并 Diff 或冲突拦截说明的结构化摘要。
    """
    check_current_cancelled()
    if not isinstance(subtasks, list) or not (1 <= len(subtasks) <= MAX_PARALLEL_WORKERS):
        return f"subtasks 必须是包含 1~{MAX_PARALLEL_WORKERS} 个子任务的列表。"

    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(subtasks, 1):
        if not isinstance(item, dict):
            return f"subtasks[{idx}] 必须是包含 role 与 task 的对象。"
        role = str(item.get("role") or f"子任务 {idx}").strip()[:40]
        task_desc = str(item.get("task") or "").strip()
        if not task_desc:
            return f"subtasks[{idx}] 的 task 不能为空。"
        wid = str(item.get("id") or f"worker-{idx}").strip()[:24]
        raw_paths = item.get("allowed_paths")
        allowed_paths = [str(p).strip() for p in raw_paths if isinstance(p, str) and p.strip()] if isinstance(raw_paths, list) else []
        normalized.append({"id": wid, "role": role, "task": task_desc[:2000], "allowed_paths": allowed_paths})

    parent_ctx = getattr(runtime, "context", None) if runtime is not None else None
    if not isinstance(parent_ctx, AgentContext):
        parent_ctx = get_current_context()
    parent_cancel = getattr(parent_ctx, "cancel_event", None) if parent_ctx is not None else None
    source_ws = files_mod.workspace_root().resolve()
    batch_id = f"ma-{uuid.uuid4().hex[:8]}"
    shared_cancel = threading.Event()

    worker_states: dict[str, dict[str, Any]] = {
        spec["id"]: {
            "id": spec["id"],
            "role": spec["role"],
            "status": "running",
            "duration_ms": 0,
            "tokens": 0,
            "changed_files": [],
            "summary": "",
            "error": "",
        }
        for spec in normalized
    }

    def _public_workers() -> list[dict[str, Any]]:
        return [
            {
                "id": w["id"],
                "role": w["role"],
                "status": w["status"],
                "duration_ms": w["duration_ms"],
                "tokens": w["tokens"],
                "changed_files": list(w.get("changed_files") or []),
                "summary": w.get("summary") or "",
                "error": w.get("error") or "",
            }
            for w in worker_states.values()
        ]

    _emit_multi_agent_event({
        "batch_id": batch_id,
        "status": "running",
        "workers": _public_workers(),
        "conflicts": [],
        "merged_files": [],
    })

    raw_results: dict[str, dict[str, Any]] = {}
    batch_started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=len(normalized)) as pool:
        future_map = {
            pool.submit(
                _run_single_isolated_worker,
                worker_id=spec["id"],
                role=spec["role"],
                task=spec["task"],
                allowed_paths=spec["allowed_paths"],
                source_ws=source_ws,
                shared_cancel=shared_cancel,
                parent_cancel=parent_cancel,
                batch_id=batch_id,
            ): spec["id"]
            for spec in normalized
        }
        for fut in as_completed(future_map):
            wid = future_map[fut]
            res = fut.result()
            raw_results[wid] = res
            worker_states[wid] = res
            if fail_fast and res["status"] == "failed":
                shared_cancel.set()
            _emit_multi_agent_event({
                "batch_id": batch_id,
                "status": "running",
                "workers": _public_workers(),
                "conflicts": [],
                "merged_files": [],
            })

    total_duration_ms = int((time.perf_counter() - batch_started) * 1000)
    total_tokens = sum(int(r.get("tokens") or 0) for r in raw_results.values())
    failed_workers = [r for r in raw_results.values() if r["status"] != "succeeded"]

    # 1. 存在失败或取消的子任务 -> 不合并，保持原工作区洁净
    if failed_workers:
        _emit_multi_agent_event({
            "batch_id": batch_id,
            "status": "failed",
            "total_duration_ms": total_duration_ms,
            "total_tokens": total_tokens,
            "workers": _public_workers(),
            "conflicts": [],
            "merged_files": [],
        })
        lines = [f"并行编排批次 `{batch_id}` 未合并（存在失败/取消子任务，原工作区未改动）："]
        for w in _public_workers():
            detail = w["error"] or w["summary"] or w["status"]
            lines.append(f"- [{w['status']}] {w['role']} ({w['id']}, {w['duration_ms']}ms, {w['tokens']} tok)：{detail}")
        return "\n".join(lines)

    # 2. 冲突检测：跨子任务写冲突 + 原工作区基线外部变更冲突
    owners_by_path: dict[str, list[str]] = {}
    planned_changes: dict[str, tuple[str, dict[str, Any]]] = {}
    conflicts: list[dict[str, str]] = []

    for wid, res in raw_results.items():
        for rel, chg in (res.get("changes") or {}).items():
            owners_by_path.setdefault(rel, []).append(wid)
            planned_changes[rel] = (wid, chg)

    for rel, owners in sorted(owners_by_path.items()):
        if len(owners) > 1:
            conflicts.append({
                "path": rel,
                "reason": f"多个子任务同时修改了同一文件（{', '.join(owners)}），已暂停合并等待人工裁决",
            })

    if not conflicts:
        for rel, (wid, chg) in sorted(planned_changes.items()):
            target = (source_ws / rel).resolve()
            if not target.is_relative_to(source_ws):
                conflicts.append({"path": rel, "reason": "目标路径越界"})
                continue
            expected_before = chg["before_sha256"]
            exists_now = target.is_file()
            cur_sha = _sha256_file_bytes(target) if exists_now else None
            if expected_before != cur_sha:
                conflicts.append({
                    "path": rel,
                    "reason": "原工作区文件在子任务执行期间已被外部修改，拒绝静默覆盖",
                })

    if conflicts:
        _emit_multi_agent_event({
            "batch_id": batch_id,
            "status": "conflict",
            "total_duration_ms": total_duration_ms,
            "total_tokens": total_tokens,
            "workers": _public_workers(),
            "conflicts": conflicts,
            "merged_files": [],
        })
        lines = [f"并行编排批次 `{batch_id}` 检测到 {len(conflicts)} 处冲突，已暂停合并（原工作区未改动）："]
        for c in conflicts:
            lines.append(f"- 冲突 `{c['path']}`：{c['reason']}")
        for w in _public_workers():
            lines.append(f"- {w['role']} ({w['id']}) 改动：{', '.join(w['changed_files']) or '无'}")
        return "\n".join(lines)

    # 3. 安全合并写回原工作区，并接入 Run 级快照账本
    store = resolve_runtime_store(parent_ctx) if parent_ctx is not None else None
    run_id = getattr(parent_ctx, "run_id", "") or ""
    merged_files = sorted(planned_changes.keys())
    captured_rels: list[str] = []
    if store is not None and run_id and merged_files:
        for rel in merged_files:
            captured_rels.extend(
                capture_pre_write_baselines(
                    store=store,
                    run_id=run_id,
                    workspace=source_ws,
                    tool_name="write_file",
                    args={"path": rel},
                )
            )

    diff_snippets: list[str] = []
    for rel in merged_files:
        _, chg = planned_changes[rel]
        target = (source_ws / rel).resolve()
        before_bytes = target.read_bytes() if target.is_file() else b""
        if chg["kind"] == "deleted":
            target.unlink(missing_ok=True)
            after_bytes = b""
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            after_bytes = chg["content"] or b""
            files_mod._atomic_write_bytes(target, after_bytes)
        try:
            u = list(difflib.unified_diff(
                before_bytes.decode("utf-8").splitlines(),
                after_bytes.decode("utf-8").splitlines(),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
                lineterm="",
            ))
            if u:
                diff_snippets.append("\n".join(u[:40]))
        except UnicodeDecodeError:
            pass

    if store is not None and run_id and captured_rels:
        finalize_post_write_snapshots(
            store=store,
            run_id=run_id,
            workspace=source_ws,
            rel_paths=list(dict.fromkeys(captured_rels)),
        )

    _emit_multi_agent_event({
        "batch_id": batch_id,
        "status": "merged",
        "total_duration_ms": total_duration_ms,
        "total_tokens": total_tokens,
        "workers": _public_workers(),
        "conflicts": [],
        "merged_files": merged_files,
    })

    lines = [
        f"并行编排批次 `{batch_id}` 全部完成并已安全合并 {len(merged_files)} 个文件（总耗时 {total_duration_ms}ms，总 Token {total_tokens}）：",
    ]
    for w in _public_workers():
        lines.append(
            f"- {w['role']} ({w['id']}, {w['duration_ms']}ms, {w['tokens']} tok)："
            f"改动 [{', '.join(w['changed_files']) or '无'}] — {w['summary'][:200]}"
        )
    if diff_snippets:
        lines.append("\n合并 Diff 摘要：\n```diff\n" + "\n\n".join(diff_snippets)[:2500] + "\n```")
    return "\n".join(lines)


SUBAGENT_TOOLS = [explore_codebase, review_changes, dispatch_parallel_subtasks]
