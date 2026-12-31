"""上下文工程核心纯函数模块。

集中承载窗口自适应、Token 校准估算、大工具结果落盘、失败日志压缩、
重复只读折叠、旧轮次图片瘦身、轻量 Repo Map、阶段推断、现场笔记与占用明细。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage


# ============================================================
# 1. 模型上下文窗口自适应与 Token 校准估算
# ============================================================

_MODEL_WINDOW_RULES: tuple[tuple[str, int], ...] = (
    ("gemini-2.5", 1_000_000),
    ("gemini-2.0", 1_000_000),
    ("gemini-1.5", 1_000_000),
    ("gpt-4.1", 1_000_000),
    ("gpt-5", 400_000),
    ("step-5", 256_000),
    ("step-3", 256_000),
    ("step-2", 128_000),
    ("mimo-v2", 256_000),
    ("qwen3", 256_000),
    ("qwen2.5", 128_000),
    ("qwen-max", 128_000),
    ("qwen-plus", 128_000),
    ("claude-4", 200_000),
    ("claude-3", 200_000),
    ("claude-sonnet", 200_000),
    ("claude-opus", 200_000),
    ("claude-haiku", 200_000),
    ("minimax-m", 200_000),
    ("kimi", 256_000),
    ("moonshot-v1-128k", 128_000),
    ("moonshot-v1-32k", 32_000),
    ("glm-4", 128_000),
    ("doubao", 128_000),
    ("deepseek-reasoner", 128_000),
    ("deepseek-chat", 128_000),
    ("deepseek-v3", 128_000),
    ("deepseek", 64_000),
    ("gpt-4o", 128_000),
    ("o1", 200_000),
    ("o3", 200_000),
    ("o4", 200_000),
)

_PROVIDER_DEFAULT_WINDOWS: dict[str, int] = {
    "stepfun": 256_000,
    "mimo": 256_000,
    "deepseek": 128_000,
    "qwen": 128_000,
    "zhipu": 128_000,
    "moonshot": 128_000,
    "minimax": 200_000,
    "openai": 128_000,
    "ollama": 32_000,
}


def infer_model_context_window(model_name: str, provider: str = "") -> int:
    """根据模型名和供应商推断真实上下文窗口上限（token）。"""
    lowered = (model_name or "").strip().lower()
    for prefix, window in _MODEL_WINDOW_RULES:
        if prefix in lowered:
            return window
    return _PROVIDER_DEFAULT_WINDOWS.get((provider or "").strip().lower(), 128_000)


def compute_adaptive_budget(
    model_name: str,
    provider: str,
    configured_budget: int,
    configured_recent: int,
    *,
    explicit_budget: bool = False,
    explicit_recent: bool = False,
) -> tuple[int, int, int]:
    """返回 (effective_input_budget, effective_recent_budget, model_window)。

    若用户未显式覆盖 CONTEXT_INPUT_BUDGET，则按模型窗口留出约 15%~20% 输出与估算余量；
    若用户已显式配置（或测试注入），则尊重配置但不超过模型窗口（当未显式超配时）。
    """
    window = infer_model_context_window(model_name, provider)
    if explicit_budget:
        eff_budget = max(2_000, int(configured_budget))
    else:
        output_reserve = min(32_000, max(4_000, int(window * 0.15)))
        eff_budget = max(4_000, min(int(configured_budget), window - output_reserve))
    if explicit_recent:
        eff_recent = max(1_000, min(int(configured_recent), max(1_000, eff_budget // 2)))
    else:
        eff_recent = max(2_000, min(int(configured_recent), int(eff_budget * 0.3)))
    return eff_budget, eff_recent, window


_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]")


def estimate_text_tokens(text: str) -> int:
    """区分中文与 ASCII/代码的轻量本地 token 估算，修正对中文的低估。"""
    if not text:
        return 0
    cjk_count = len(_CJK_RE.findall(text))
    other_count = max(0, len(text) - cjk_count)
    # 实测常见中文模型 1 个汉字约 0.7~0.85 token，英文/代码约 0.28~0.32 token/char
    return max(1, int(math.ceil(cjk_count * 0.8 + other_count * 0.30)))


def _message_text_for_estimate(message: Any) -> str:
    content = getattr(message, "content", "")
    parts: list[str] = []
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                btype = str(block.get("type") or "")
                if btype in {"image_url", "image"}:
                    # 单张图片多模态块保守按 ~1200 tokens 计（约 4000 ASCII 字符等效）
                    parts.append("x" * 4000)
                else:
                    parts.append(str(block.get("text") or block.get("content") or ""))
    tool_calls = getattr(message, "tool_calls", None)
    if tool_calls:
        try:
            parts.append(json.dumps(tool_calls, ensure_ascii=False))
        except Exception:
            parts.append(str(tool_calls))
    return "\n".join(parts)


def estimate_messages_tokens(messages: list[Any], calibration_ratio: float = 1.0) -> int:
    """估算消息列表总 token 数，并乘以实测滑动校准系数。"""
    raw = sum(estimate_text_tokens(_message_text_for_estimate(m)) + 4 for m in messages)
    ratio = min(2.5, max(0.6, float(calibration_ratio or 1.0)))
    return int(math.ceil(raw * ratio))


def update_calibration_ratio(prev_ratio: float, estimated: int, actual: int) -> float:
    """根据供应商真实返回的 input_tokens 更新滑动校准系数（EMA）。"""
    if estimated < 200 or actual < 200:
        return prev_ratio
    sample = actual / float(estimated)
    if not (0.4 <= sample <= 3.0):
        return prev_ratio
    clamped = min(2.5, max(0.6, sample))
    if prev_ratio <= 0:
        return round(clamped, 3)
    return round(prev_ratio * 0.6 + clamped * 0.4, 3)


# ============================================================
# 2. 大工具结果落盘（Offload）与失败日志结构化压缩
# ============================================================

OFFLOAD_CHAR_THRESHOLD = 12_000
_OFFLOAD_SKIP_TOOLS = frozenset({"write_todos", "search_tools", "save_memory", "delete_memory"})
_FAIL_LINE_RE = re.compile(
    r"(?:^FAILED\s|^ERROR\s|AssertionError|Traceback \(most recent|SyntaxError|TypeError|ValueError|ModuleNotFoundError|^\s*E\s{2,}|FAIL\s+)",
    re.IGNORECASE,
)


def compress_failure_log(text: str, max_chars: int = 3_000) -> str:
    """对失败的测试/编译日志提取关键报错行、失败用例名与末尾堆栈。"""
    lines = text.splitlines()
    if len(lines) <= 45 and len(text) <= max_chars:
        return text
    highlights: list[str] = []
    for idx, line in enumerate(lines, start=1):
        if _FAIL_LINE_RE.search(line):
            highlights.append(f"L{idx}: {line[:220]}")
            if len(highlights) >= 20:
                break
    tail = "\n".join(lines[-30:])
    parts: list[str] = []
    if highlights:
        parts.append("【关键报错摘录】\n" + "\n".join(highlights))
    parts.append("【末尾 30 行】\n" + tail)
    out = "\n\n".join(parts)
    if len(out) > max_chars:
        out = out[: max_chars - 1] + "…"
    return out


def offload_large_tool_output(
    content: str,
    *,
    tool_name: str,
    call_id: str,
    workspace: str,
    tool_args: dict[str, Any] | None = None,
    threshold: int = OFFLOAD_CHAR_THRESHOLD,
) -> tuple[str, dict[str, Any] | None]:
    """当工具输出过长时将完整内容落盘至 .axu/scratch/，返回精简预览与落盘元信息。"""
    if not content or len(content) <= threshold:
        return content, None
    if tool_name in _OFFLOAD_SKIP_TOOLS:
        return content, None
    # 避免对正在读取 .axu/scratch/ 落盘文件的 read_file 再次落盘造成死循环
    target_path = str((tool_args or {}).get("path") or "")
    if tool_name == "read_file" and ".axu/scratch/" in target_path.replace("\\", "/"):
        return content, None
    if not workspace:
        return content, None
    ws_root = Path(workspace).expanduser()
    if not ws_root.exists() or not ws_root.is_dir():
        return content, None

    scratch_dir = ws_root / ".axu" / "scratch"
    try:
        scratch_dir.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", call_id or hashlib.sha1(content.encode("utf-8")).hexdigest()[:12])
        rel_path = f".axu/scratch/tool_{safe_id[:48]}.txt"
        full_path = ws_root / rel_path
        full_path.write_text(content, encoding="utf-8")
    except Exception:
        return content, None

    total_lines = content.count("\n") + 1
    is_failure = bool(
        tool_name in {"run_command", "run_local_acceptance"}
        and ("FAILED" in content or "Traceback" in content or "Error" in content or "退出码" in content)
    )
    if is_failure:
        body_preview = compress_failure_log(content, max_chars=3_000)
    else:
        head = content[:1_800].rstrip()
        tail = content[-1_000:].lstrip()
        body_preview = f"{head}\n\n…（中间省略 {len(content) - 2_800} 字符）…\n\n{tail}"

    summary = (
        f"[大结果已落盘] 工具 `{tool_name}` 输出共 {len(content)} 字符（{total_lines} 行），"
        f"完整内容已保存至 `{rel_path}`。如需查看任意行段，请调用 `read_file(path=\"{rel_path}\", start_line=..., max_lines=...)`。\n\n"
        f"{body_preview}"
    )
    meta = {
        "tool": tool_name,
        "call_id": call_id,
        "path": rel_path,
        "original_chars": len(content),
        "total_lines": total_lines,
        "compressed_chars": len(summary),
    }
    return summary, meta


# ============================================================
# 3. 重复只读工具结果折叠去重
# ============================================================

_DEDUP_READ_TOOLS = frozenset({"read_file", "code_outline", "file_info", "list_files", "directory_tree"})


def deduplicate_read_tool_messages(messages: list[Any]) -> tuple[list[Any], int]:
    """折叠同一会话中对相同目标与参数重复读取的较旧只读 ToolMessage，仅保留最新一份。"""
    call_sigs: dict[str, tuple[str, str]] = {}
    for msg in messages:
        if isinstance(msg, AIMessage) and msg.tool_calls:
            for call in msg.tool_calls:
                name = str(call.get("name") or "")
                cid = str(call.get("id") or "")
                if name in _DEDUP_READ_TOOLS and cid:
                    args = call.get("args") or {}
                    try:
                        key = json.dumps(args, sort_keys=True, ensure_ascii=False)
                    except Exception:
                        key = str(args)
                    call_sigs[cid] = (name, key)

    latest_index_by_sig: dict[tuple[str, str], int] = {}
    for idx, msg in enumerate(messages):
        if isinstance(msg, ToolMessage):
            cid = str(getattr(msg, "tool_call_id", "") or "")
            sig = call_sigs.get(cid)
            if sig and getattr(msg, "status", None) != "error":
                latest_index_by_sig[sig] = idx

    deduped = 0
    result: list[Any] = []
    for idx, msg in enumerate(messages):
        if isinstance(msg, ToolMessage):
            cid = str(getattr(msg, "tool_call_id", "") or "")
            sig = call_sigs.get(cid)
            if sig and latest_index_by_sig.get(sig) != idx and len(str(msg.content or "")) > 300:
                tool_name, args_json = sig
                placeholder = f"[已折叠重复只读结果] `{tool_name}` ({args_json[:120]}) 已在后续轮次重新获取，请以最新结果为准。"
                result.append(msg.model_copy(update={"content": placeholder}))
                deduped += 1
                continue
        result.append(msg)
    return result, deduped


# ============================================================
# 4. 旧轮次图片多模态上下文瘦身
# ============================================================


def _has_image_block(message: Any) -> bool:
    content = getattr(message, "content", None)
    if not isinstance(content, list):
        return False
    return any(
        isinstance(b, dict) and str(b.get("type") or "") in {"image_url", "image"}
        for b in content
    )


def downgrade_old_image_messages(messages: list[Any]) -> tuple[list[Any], int]:
    """保留最近一条含图片的 HumanMessage 原图，将更早轮次中的图片块降级为文字占位。"""
    image_indices = [
        idx for idx, msg in enumerate(messages)
        if isinstance(msg, HumanMessage) and _has_image_block(msg)
    ]
    if len(image_indices) <= 1:
        return messages, 0
    keep_idx = image_indices[-1]
    downgraded = 0
    result: list[Any] = []
    for idx, msg in enumerate(messages):
        if idx in image_indices and idx != keep_idx and isinstance(msg.content, list):
            new_blocks: list[Any] = []
            for block in msg.content:
                if isinstance(block, dict) and str(block.get("type") or "") in {"image_url", "image"}:
                    downgraded += 1
                    new_blocks.append({
                        "type": "text",
                        "text": "[历史图片已降级为文字占位以节省上下文；原图位于本次会话上传附件中]",
                    })
                else:
                    new_blocks.append(block)
            result.append(msg.model_copy(update={"content": new_blocks}))
        else:
            result.append(msg)
    return result, downgraded


# ============================================================
# 5. 轻量工作区 Repo Map（按目录 mtime 缓存）
# ============================================================

_REPO_MAP_CACHE: dict[str, tuple[float, str]] = {}
_REPO_SKIP_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
    ".axu", "dist", "build", "target", ".next", ".mypy_cache", ".ruff_cache",
})
_CODE_EXTS = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".rs", ".go"})
_TOP_SYMBOL_RE = re.compile(
    r"^(?:async\s+def|def|class|export\s+(?:default\s+)?(?:async\s+)?(?:function|class|const)|pub\s+(?:async\s+)?(?:fn|struct|enum)|func\s+(?:\([^)]+\)\s*)?)\s*([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)


def build_repo_map(workspace: str, max_chars: int = 2_400) -> str:
    """生成紧凑的工作区代码骨架（目录 + 核心文件顶层符号），减少冷启动盲目探索。"""
    if not workspace:
        return ""
    root = Path(workspace).expanduser()
    if not root.exists() or not root.is_dir():
        return ""
    try:
        root_mtime = root.stat().st_mtime
    except OSError:
        return ""

    cache_key = str(root.resolve())
    cached = _REPO_MAP_CACHE.get(cache_key)
    if cached and cached[0] == root_mtime:
        return cached[1]

    entries: list[tuple[str, list[str]]] = []
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _REPO_SKIP_DIRS and not d.startswith("."))
        rel_dir = Path(dirpath).relative_to(root)
        if len(rel_dir.parts) > 3:
            dirnames[:] = []
            continue
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            fpath = Path(dirpath) / fname
            if fpath.suffix.lower() not in _CODE_EXTS:
                continue
            scanned += 1
            if scanned > 80:
                break
            rel = str(fpath.relative_to(root)).replace("\\", "/")
            syms: list[str] = []
            try:
                if fpath.stat().st_size <= 80_000:
                    text = fpath.read_text(encoding="utf-8", errors="ignore")[:12_000]
                    for m in _TOP_SYMBOL_RE.finditer(text):
                        sym = m.group(1)
                        if not sym.startswith("_") and sym not in syms:
                            syms.append(sym)
                            if len(syms) >= 6:
                                break
            except OSError:
                pass
            entries.append((rel, syms))
        if scanned > 80:
            break

    if not entries:
        _REPO_MAP_CACHE[cache_key] = (root_mtime, "")
        return ""

    lines = ["[工作区结构骨架 Repo Map]"]
    total = len(lines[0])
    for rel, syms in entries:
        line = f"- {rel}" + (f": {', '.join(syms)}" if syms else "")
        if total + len(line) + 1 > max_chars:
            lines.append(f"…（其余 {len(entries) - len(lines) + 1} 个源码文件省略）")
            break
        lines.append(line)
        total += len(line) + 1
    result = "\n".join(lines)
    if len(_REPO_MAP_CACHE) >= 16:
        _REPO_MAP_CACHE.pop(next(iter(_REPO_MAP_CACHE)))
    _REPO_MAP_CACHE[cache_key] = (root_mtime, result)
    return result


# ============================================================
# 6. 任务阶段推断与子 Agent 隔离引导
# ============================================================


def infer_task_phase(todos: list[dict[str, Any]] | None, instruction: str) -> tuple[str, str]:
    """根据当前待办状态与指令判断任务阶段，返回 (phase, stage_hint)。"""
    text = (instruction or "").lower()
    if any(k in text for k in ("测试", "验收", "回归", "pytest", "verify", "审查", "review", "检查结果")):
        return (
            "verification",
            "当前处于【验收/审查阶段】：优先核对实跑命令回执与修改差异，涉及代码审查可调用只读子 Agent `review_changes` 隔离上下文。",
        )
    if todos:
        statuses = [str(t.get("status") or "") for t in todos if isinstance(t, dict)]
        if statuses and all(s in {"completed", "skipped"} for s in statuses):
            return (
                "verification",
                "当前待办已全部完成，处于【收尾验收阶段】：核实成果文件与验证证据后直接交付。",
            )
        if any(s == "in_progress" for s in statuses):
            return (
                "coding",
                "当前处于【实施阶段】：聚焦进行中的步骤；若需跨多文件检索定位，优先委派 `explore_codebase` 子 Agent 避免污染主上下文。",
            )
    if any(k in text for k in ("规划", "设计", "方案", "计划", "架构", "plan", "design")):
        return (
            "planning",
            "当前处于【规划阶段】：先摸清结构与约束再拆解步骤，大范围代码调研优先用 `explore_codebase` 隔离上下文。",
        )
    return ("general", "")


# ============================================================
# 7. 结构化任务现场笔记（Handoff Note）与占用 Top 明细
# ============================================================


def build_handoff_note(
    messages: list[Any],
    *,
    todos: list[dict[str, Any]] | None = None,
    file_digests: dict[str, dict[str, Any]] | None = None,
    pinned_constraints: list[str] | None = None,
    focus: str = "",
) -> str:
    """生成结构化任务现场交接笔记，供手动 /compact 或带现场开启新会话使用。"""
    user_goals: list[str] = []
    edited_files: list[str] = []
    recent_decisions: list[str] = []
    errors: list[str] = []

    for msg in messages:
        if isinstance(msg, HumanMessage) and isinstance(msg.content, str):
            if getattr(msg, "name", None) in {"context_hint", "context_summary"}:
                continue
            compact = " ".join(msg.content.split())
            if compact:
                user_goals.append(compact[:140])
        elif isinstance(msg, AIMessage):
            if msg.tool_calls:
                for call in msg.tool_calls:
                    name = str(call.get("name") or "")
                    args = call.get("args") or {}
                    p = args.get("path")
                    if name in {"write_file", "edit_file", "append_file"} and isinstance(p, str) and p not in edited_files:
                        edited_files.append(p)
            elif isinstance(msg.content, str) and msg.content.strip():
                recent_decisions.append(" ".join(msg.content.split())[:180])
        elif isinstance(msg, ToolMessage) and getattr(msg, "status", None) == "error":
            errors.append(f"{getattr(msg, 'name', 'tool')}: {' '.join(str(msg.content).split())[:100]}")

    lines = ["# 任务现场交接笔记（Handoff）"]
    if focus.strip():
        lines.append(f"- 压缩/交接重点：{focus.strip()[:200]}")
    if pinned_constraints:
        lines.append("## 必须遵守的用户约束")
        lines.extend(f"- {c}" for c in pinned_constraints[-10:])
    if user_goals:
        lines.append("## 任务目标与近期指令")
        selected = user_goals[:2] + (user_goals[-3:] if len(user_goals) > 2 else [])
        for g in dict.fromkeys(selected):
            lines.append(f"- {g}")
    if todos:
        lines.append("## 任务计划进度")
        for item in todos[:12]:
            if isinstance(item, dict):
                lines.append(f"- [{item.get('status', 'pending')}] {item.get('content', '')}")
    if edited_files:
        lines.append("## 已修改文件")
        lines.append("- " + "、".join(edited_files[-12:]))
    if file_digests:
        lines.append("## 已读取关键文件")
        lines.append("- " + "、".join(list(file_digests.keys())[-10:]))
    if recent_decisions:
        lines.append("## 最近进展与结论")
        for d in recent_decisions[-3:]:
            lines.append(f"- {d}")
    if errors:
        lines.append("## 待处理错误/阻塞")
        for e in errors[-4:]:
            lines.append(f"- {e}")
    return "\n".join(lines)


def compute_top_context_consumers(
    *,
    system_tokens: int,
    tool_tokens: int,
    tool_count: int,
    messages: list[Any],
    dynamic_hint_tokens: int,
    calibration_ratio: float = 1.0,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """计算当前模型输入中占用 Token 最多的前 N 项，用于 UI 占用明细展示。"""
    items: list[dict[str, Any]] = []
    if system_tokens > 0:
        items.append({"label": "系统规则提示词", "kind": "system", "tokens": int(system_tokens)})
    if tool_tokens > 0:
        items.append({"label": f"工具定义（{tool_count} 个）", "kind": "tools", "tokens": int(tool_tokens)})
    if dynamic_hint_tokens > 0:
        items.append({"label": "动态上下文提示（记忆/知识/骨架）", "kind": "hint", "tokens": int(dynamic_hint_tokens)})

    ratio = min(2.5, max(0.6, float(calibration_ratio or 1.0)))
    for idx, msg in enumerate(messages):
        t = int(math.ceil((estimate_text_tokens(_message_text_for_estimate(msg)) + 4) * ratio))
        if t < 80:
            continue
        if isinstance(msg, ToolMessage):
            tname = getattr(msg, "name", "") or "tool"
            label = f"工具结果：{tname}（#{idx + 1}）"
            kind = "tool_result"
        elif isinstance(msg, HumanMessage):
            mname = getattr(msg, "name", None)
            if mname == "context_summary":
                label = "历史压缩摘要"
                kind = "summary"
            else:
                preview = " ".join(str(msg.content if isinstance(msg.content, str) else "[多模态消息]").split())[:22]
                label = f"用户消息：{preview}"
                kind = "user"
        elif isinstance(msg, AIMessage):
            label = f"助手回复（#{idx + 1}）"
            kind = "assistant"
        else:
            continue
        items.append({"label": label, "kind": kind, "tokens": t})

    items.sort(key=lambda x: x["tokens"], reverse=True)
    return items[:limit]


# ============================================================
# 8. 可选 Embedding 辅助（复用 TOOL_EMBEDDING_*，未配置零网络）
# ============================================================

_EMBED_CACHE: dict[str, list[float]] = {}


def embed_texts_optional(texts: list[str], *, timeout: float = 8.0) -> list[list[float]] | None:
    """若配置了 TOOL_EMBEDDING_MODEL 则调用 OpenAI 兼容 /embeddings 接口；否则返回 None。"""
    model = os.environ.get("TOOL_EMBEDDING_MODEL", "").strip()
    if not model or not texts:
        return None
    base_url = (
        os.environ.get("TOOL_EMBEDDING_BASE_URL", "").strip()
        or os.environ.get("LLM_BASE_URL", "").strip()
        or "https://api.openai.com/v1"
    ).rstrip("/")
    api_key = (
        os.environ.get("TOOL_EMBEDDING_API_KEY", "").strip()
        or os.environ.get("LLM_API_KEY", "").strip()
    )
    if not api_key and "127.0.0.1" not in base_url and "localhost" not in base_url:
        return None

    missing: list[str] = []
    keys: list[str] = []
    for t in texts:
        k = hashlib.sha256(f"{model}:{t[:1500]}".encode("utf-8")).hexdigest()
        keys.append(k)
        if k not in _EMBED_CACHE and t[:1500] not in missing:
            missing.append(t[:1500])

    if missing:
        try:
            import httpx

            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            resp = httpx.post(
                f"{base_url}/embeddings",
                headers=headers,
                json={"model": model, "input": missing},
                timeout=timeout,
            )
            resp.raise_for_status()
            data = resp.json().get("data") or []
            if len(data) != len(missing):
                return None
            for raw_text, item in zip(missing, data):
                vec = item.get("embedding")
                if not isinstance(vec, list) or not vec:
                    return None
                k = hashlib.sha256(f"{model}:{raw_text}".encode("utf-8")).hexdigest()
                if len(_EMBED_CACHE) >= 256:
                    _EMBED_CACHE.pop(next(iter(_EMBED_CACHE)))
                _EMBED_CACHE[k] = [float(v) for v in vec]
        except Exception:
            return None

    return [_EMBED_CACHE[k] for k in keys if k in _EMBED_CACHE] if all(k in _EMBED_CACHE for k in keys) else None


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / (na * nb)
