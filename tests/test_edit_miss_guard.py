"""同文件编辑失配防死循环提示与预览失败入库统计单元测试。"""

from __future__ import annotations

from agent.context import AgentContext
from agent.middleware.events import EventBridgeMiddleware


def test_edit_miss_guidance_triggers_on_second_miss_and_clears_on_success():
    ctx = AgentContext()
    raw_err = "edits[1] (frontend/src/App.vue)：文件中找不到 old_text（共 375 行）；请先用 read_file 读取目标范围后使用完全一致的原文。"
    args = {"edits": [{"path": "frontend/src/App.vue", "old_text": "a", "new_text": "b"}]}

    first = EventBridgeMiddleware._augment_edit_miss_guidance(ctx, "edit_files", args, raw_err)
    assert first == raw_err
    assert ctx.edit_miss_counts["frontend/src/App.vue"] == 1

    second = EventBridgeMiddleware._augment_edit_miss_guidance(ctx, "edit_files", args, raw_err)
    assert "[防反复失配提示]" in second
    assert "write_file(overwrite=True)" in second
    assert ctx.edit_miss_counts["frontend/src/App.vue"] == 2

    EventBridgeMiddleware._clear_edit_miss_counts(ctx, "edit_files", args)
    assert "frontend/src/App.vue" not in ctx.edit_miss_counts


def test_preview_call_failure_records_failed_tool_call():
    recorded: list[dict] = []
    ctx = AgentContext(run_id="run-preview-1", on_call_record=recorded.append)

    EventBridgeMiddleware._record_preview_call_failure(
        ctx,
        call_id="call-edit-1",
        name="edit_files",
        duration_ms=12,
    )

    assert len(recorded) == 1
    assert recorded[0] == {
        "run_id": "run-preview-1",
        "call_id": "call-edit-1",
        "kind": "tool",
        "name": "edit_files",
        "status": "failed",
        "duration_ms": 12,
        "error_type": "preview_error",
    }


def test_read_file_repeat_does_not_force_final_answer_and_resets_after_edit():
    from types import SimpleNamespace
    from langchain_core.messages import ToolMessage

    ctx = AgentContext(allow_write=True, execution_mode="allow_all")
    mw = EventBridgeMiddleware()

    def make_req(name: str, args: dict, call_id: str):
        return SimpleNamespace(
            tool_call={"name": name, "args": args, "id": call_id},
            runtime=SimpleNamespace(context=ctx),
        )

    def ok_handler(req):
        tc = req.tool_call
        return ToolMessage(content="ok", name=tc["name"], tool_call_id=tc["id"])

    read_args = {"path": "frontend/src/App.vue"}
    for i in range(1, 4):
        res = mw.wrap_tool_call(make_req("read_file", read_args, f"r{i}"), ok_handler)
        assert res.status != "error"

    # 第 4、5 次重复读取仅温和拦截提示，不触发 force_final_answer 误杀整轮开发任务
    r4 = mw.wrap_tool_call(make_req("read_file", read_args, "r4"), ok_handler)
    r5 = mw.wrap_tool_call(make_req("read_file", read_args, "r5"), ok_handler)
    assert r4.status == "error" and "请勿重复读取" in str(r4.content)
    assert r5.status == "error" and "请勿重复读取" in str(r5.content)
    assert ctx.force_final_answer is False

    # 发生文件修改后，清空只读探测计数，允许改后重新读取复核
    w1 = mw.wrap_tool_call(make_req("write_file", {"path": "frontend/src/App.vue", "content": "x"}, "w1"), ok_handler)
    assert w1.status != "error"
    r6 = mw.wrap_tool_call(make_req("read_file", read_args, "r6"), ok_handler)
    assert r6.status != "error"
