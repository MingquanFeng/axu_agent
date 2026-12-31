"""Phase C 单元测试：并行多 Agent 编排（独立隔离副本、失败取消、冲突拦截与预算汇总）。"""

from __future__ import annotations

from pathlib import Path
import threading
import time

from langchain_core.messages import AIMessage

from agent.tools import subagent as subagent_mod
from agent.workspace import workspace_scope


class _FakeWorkerAgent:
    """离线假模型子 Agent：按子任务描述在当前隔离副本中直接改文件。"""

    def __init__(self, handler):
        self._handler = handler

    def invoke(self, state, config=None, context=None):
        prompt = state["messages"][0].content
        return self._handler(prompt, context)


def test_parallel_subtasks_merge_cleanly(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "a.py").write_text("A = 1\n", encoding="utf-8")
    (ws / "b.py").write_text("B = 1\n", encoding="utf-8")
    monkeypatch.setenv("AXU_WORKCOPIES_DIR", str(tmp_path / "copies"))

    def _handler(prompt: str, ctx):
        root = Path(ctx.workspace)
        if "模块 A" in prompt:
            (root / "a.py").write_text("A = 10\n", encoding="utf-8")
            msg = AIMessage(content="已更新 a.py", usage_metadata={"input_tokens": 50, "output_tokens": 20, "total_tokens": 70})
            return {"messages": [msg]}
        (root / "b.py").write_text("B = 20\n", encoding="utf-8")
        (root / "c.txt").write_text("created\n", encoding="utf-8")
        msg = AIMessage(content="已更新 b.py 并新建 c.txt", usage_metadata={"input_tokens": 60, "output_tokens": 30, "total_tokens": 90})
        return {"messages": [msg]}

    monkeypatch.setattr(subagent_mod, "_build_parallel_worker_agent", lambda: _FakeWorkerAgent(_handler))

    with workspace_scope(ws):
        out = subagent_mod.dispatch_parallel_subtasks.func(
            subtasks=[
                {"id": "w1", "role": "后端", "task": "修改模块 A"},
                {"id": "w2", "role": "测试", "task": "修改模块 B 并新建文件"},
            ]
        )

    assert "已安全合并 3 个文件" in out
    assert "总 Token 160" in out
    assert (ws / "a.py").read_text(encoding="utf-8") == "A = 10\n"
    assert (ws / "b.py").read_text(encoding="utf-8") == "B = 20\n"
    assert (ws / "c.txt").read_text(encoding="utf-8") == "created\n"
    # 隔离副本应已自动清理
    assert list((tmp_path / "copies").iterdir()) == []


def test_parallel_subtasks_conflict_blocks_merge(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "shared.py").write_text("VAL = 0\n", encoding="utf-8")
    monkeypatch.setenv("AXU_WORKCOPIES_DIR", str(tmp_path / "copies"))

    def _handler(prompt: str, ctx):
        root = Path(ctx.workspace)
        val = "1" if "路1" in prompt else "2"
        (root / "shared.py").write_text(f"VAL = {val}\n", encoding="utf-8")
        return {"messages": [AIMessage(content=f"改为 {val}")]}

    monkeypatch.setattr(subagent_mod, "_build_parallel_worker_agent", lambda: _FakeWorkerAgent(_handler))

    with workspace_scope(ws):
        out = subagent_mod.dispatch_parallel_subtasks.func(
            subtasks=[
                {"id": "w1", "role": "角色1", "task": "路1 修改 shared.py"},
                {"id": "w2", "role": "角色2", "task": "路2 修改 shared.py"},
            ]
        )

    assert "检测到 1 处冲突" in out
    assert "shared.py" in out
    # 原工作区绝不被静默覆盖
    assert (ws / "shared.py").read_text(encoding="utf-8") == "VAL = 0\n"


def test_parallel_subtasks_fail_fast_cancels_sibling(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "ok.py").write_text("OK = 0\n", encoding="utf-8")
    monkeypatch.setenv("AXU_WORKCOPIES_DIR", str(tmp_path / "copies"))

    seen_cancel = threading.Event()

    def _handler(prompt: str, ctx):
        if "立刻失败" in prompt:
            raise RuntimeError("模拟子任务异常")
        for _ in range(30):
            if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                seen_cancel.set()
                return {"messages": [AIMessage(content="收到取消")]}
            time.sleep(0.02)
        (Path(ctx.workspace) / "ok.py").write_text("OK = 1\n", encoding="utf-8")
        return {"messages": [AIMessage(content="完成")]}

    monkeypatch.setattr(subagent_mod, "_build_parallel_worker_agent", lambda: _FakeWorkerAgent(_handler))

    with workspace_scope(ws):
        out = subagent_mod.dispatch_parallel_subtasks.func(
            subtasks=[
                {"id": "w-fail", "role": "异常路", "task": "立刻失败"},
                {"id": "w-slow", "role": "慢速路", "task": "耗时修改"},
            ],
            fail_fast=True,
        )

    assert "未合并" in out
    assert seen_cancel.is_set()
    assert (ws / "ok.py").read_text(encoding="utf-8") == "OK = 0\n"
