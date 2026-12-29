"""任务执行中途的用户插话（Steering）注入中间件。

在安全边界（下一轮模型思考前，或模型刚打算结束回答时）把用户在运行期间
通过 `run.steer` 发来的纠偏/补充指令作为 HumanMessage 注入对话状态，
不强杀正在执行的工具，同时确保每条插话都会被模型看到并写入会话记忆。
"""

from __future__ import annotations

from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain.messages import HumanMessage


def _build_steering_messages(items: list[str]) -> list[HumanMessage]:
    return [
        HumanMessage(
            content=f"[用户中途插话补充/纠偏]\n{text}\n请优先结合以上最新指示调整接下来的执行方向。",
            name="user_steering",
        )
        for text in items
    ]


class SteeringMiddleware(AgentMiddleware):
    """在模型调用边界消费 AgentContext 中暂存的用户中途插话。"""

    def before_model(self, state: dict[str, Any], runtime: Any) -> dict[str, Any] | None:
        ctx = getattr(runtime, "context", None)
        if ctx is None or not hasattr(ctx, "consume_steering"):
            return None
        items = ctx.consume_steering()
        if not items:
            return None
        return {"messages": _build_steering_messages(items)}

    def after_model(self, state: dict[str, Any], runtime: Any) -> dict[str, Any] | None:
        ctx = getattr(runtime, "context", None)
        if ctx is None or not hasattr(ctx, "consume_steering"):
            return None
        messages = state.get("messages") or []
        last = messages[-1] if messages else None
        # 若模型已发起 tool_calls，待工具执行完后由下一轮 before_model 注入即可；
        # 仅当模型准备结束本轮回答（无 tool_calls）且刚好有未消费插话时，才跳回 model 立即响应。
        if getattr(last, "tool_calls", None):
            return None
        items = ctx.consume_steering()
        if not items:
            return None
        return {
            "messages": _build_steering_messages(items),
            "jump_to": "model",
        }
