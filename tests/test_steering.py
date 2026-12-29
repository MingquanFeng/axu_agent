"""中途插话（Steering）后端单元测试：上下文、中间件、RunManager 与 WS 命令分发。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from langchain.messages import AIMessage, HumanMessage

from agent.context import AgentContext
from agent.middleware.steering import SteeringMiddleware
from runtime.events import EVENT_CLASSES, RunError, RunSteered
from runtime.runs import RunHandle, RunManager
from runtime.ws import WS_COMMAND_TYPES, _handle_ws_steer


def test_agent_context_steering_queue_consume_once():
    ctx = AgentContext()
    assert ctx.enqueue_steering("   ") is False
    assert ctx.enqueue_steering("先不要改前端") is True
    assert ctx.enqueue_steering("优先修后端单测") is True

    first = ctx.consume_steering()
    assert first == ["先不要改前端", "优先修后端单测"]
    assert ctx.consume_steering() == []


def test_steering_middleware_before_and_after_model():
    ctx = AgentContext()
    runtime = SimpleNamespace(context=ctx)
    mw = SteeringMiddleware()

    # before_model：有插话时注入 HumanMessage
    ctx.enqueue_steering("改用弹窗而不是首页表单")
    out = mw.before_model({"messages": []}, runtime)
    assert out is not None
    assert len(out["messages"]) == 1
    assert isinstance(out["messages"][0], HumanMessage)
    assert "改用弹窗而不是首页表单" in out["messages"][0].content
    assert mw.before_model({"messages": []}, runtime) is None

    # after_model：若模型已发起 tool_calls，不抢跑，留待下轮 before_model
    ctx.enqueue_steering("顺便检查权限")
    tool_ai = AIMessage(content="", tool_calls=[{"name": "read_file", "args": {}, "id": "c1"}])
    assert mw.after_model({"messages": [tool_ai]}, runtime) is None
    assert ctx.consume_steering() == ["顺便检查权限"]

    # after_model：若模型准备结束回答（无 tool_calls）且有未消费插话，应 jump_to model
    ctx.enqueue_steering("等等，补一条单元测试再结束")
    final_ai = AIMessage(content="已完成")
    jump = mw.after_model({"messages": [final_ai]}, runtime)
    assert jump is not None
    assert jump.get("jump_to") == "model"
    assert "补一条单元测试再结束" in jump["messages"][0].content


def test_ws_steer_handler_and_event_registry():
    assert "run.steer" in WS_COMMAND_TYPES
    assert EVENT_CLASSES["run.steered"] is RunSteered

    manager = RunManager()
    ctx = AgentContext()
    handle = RunHandle(
        run_id="run-steer-1",
        owner="conn-1",
        thread_id="thread-1",
        instruction="原始任务",
        task_name="原始任务",
        ctx=ctx,
    )
    manager._runs[handle.run_id] = handle

    async def scenario():
        q: asyncio.Queue = asyncio.Queue()
        await _handle_ws_steer(
            manager=manager,
            queue=q,
            conn_id="conn-1",
            instruction="中途改方向：只改 CSS",
            run_id="run-steer-1",
        )
        ev = await q.get()
        assert isinstance(ev, RunSteered)
        assert ev.run_id == "run-steer-1"
        assert ev.instruction == "中途改方向：只改 CSS"
        assert ctx.consume_steering() == ["中途改方向：只改 CSS"]

        # 不存在的 run_id 返回可恢复错误
        await _handle_ws_steer(
            manager=manager,
            queue=q,
            conn_id="conn-1",
            instruction="无效插话",
            run_id="run-missing",
        )
        err = await q.get()
        assert isinstance(err, RunError)
        assert err.recoverable is True

    asyncio.run(scenario())
