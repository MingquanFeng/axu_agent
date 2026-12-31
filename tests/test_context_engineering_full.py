"""上下文工程全量能力单元测试（窗口自适应、校准、落盘、去重、图片瘦身、Repo Map、滚动摘要、记忆/知识混合检索、服务端接口）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.store.memory import InMemoryStore

from agent import context_ops
from agent.knowledge import search_knowledge_index
from agent.memory import (
    list_memory_records,
    relevant_memory_context,
    save_memory_record,
)
from agent.middleware.custom import _compact_messages_for_budget


def test_adaptive_window_and_token_calibration():
    assert context_ops.infer_model_context_window("step-5", "stepfun") == 256_000
    assert context_ops.infer_model_context_window("deepseek-chat", "deepseek") == 128_000
    assert context_ops.infer_model_context_window("moonshot-v1-32k", "moonshot") == 32_000

    eff_b, eff_r, win = context_ops.compute_adaptive_budget(
        "moonshot-v1-32k", "moonshot", 256_000, 64_000, explicit_budget=False, explicit_recent=False
    )
    assert win == 32_000
    assert eff_b < 32_000
    assert eff_r < eff_b

    # 中文 token 估算比纯 len//4 更贴近真实
    cn_tokens = context_ops.estimate_text_tokens("这是一段中文测试文本用于核对估算权重" * 10)
    assert cn_tokens >= 120

    ratio = context_ops.update_calibration_ratio(1.0, estimated=10_000, actual=15_000)
    assert 1.1 <= ratio <= 1.3


def test_large_tool_offload_and_failure_log_compression(tmp_path: Path):
    fail_log = "\n".join(
        [f"INFO step {i} running..." for i in range(400)]
        + ["FAILED tests/test_demo.py::test_a - AssertionError: expected 1 == 2"]
        + ["E   AssertionError: boom"]
        + [f"tail line {i}" for i in range(40)]
    )
    assert len(fail_log) > 8_000

    out, meta = context_ops.offload_large_tool_output(
        fail_log,
        tool_name="run_command",
        call_id="call-fail-1",
        workspace=str(tmp_path),
        threshold=2_000,
    )
    assert meta is not None
    assert (tmp_path / meta["path"]).is_file()
    assert "大结果已落盘" in out
    assert "FAILED tests/test_demo.py::test_a" in out
    assert "read_file" in out

    # 读取 .axu/scratch/ 自身不得再次落盘造成死循环
    out2, meta2 = context_ops.offload_large_tool_output(
        "x" * 20_000,
        tool_name="read_file",
        call_id="call-read-scratch",
        workspace=str(tmp_path),
        tool_args={"path": ".axu/scratch/tool_call-fail-1.txt"},
        threshold=2_000,
    )
    assert meta2 is None and len(out2) == 20_000


def test_dedup_read_tools_and_downgrade_old_images():
    msgs = [
        HumanMessage(content=[
            {"type": "text", "text": "看第一张图"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
        ]),
        AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": "a.py"}, "id": "c1", "type": "tool_call"}]),
        ToolMessage(content="old content " * 80, name="read_file", tool_call_id="c1"),
        AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": "a.py"}, "id": "c2", "type": "tool_call"}]),
        ToolMessage(content="new content " * 80, name="read_file", tool_call_id="c2"),
        HumanMessage(content=[
            {"type": "text", "text": "再看第二张图"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,BBB"}},
        ]),
    ]
    deduped, d_cnt = context_ops.deduplicate_read_tool_messages(msgs)
    assert d_cnt == 1
    assert "已折叠重复只读结果" in deduped[2].content
    assert "new content" in deduped[4].content

    slim, img_cnt = context_ops.downgrade_old_image_messages(deduped)
    assert img_cnt == 1
    assert all(b.get("type") == "text" for b in slim[0].content)
    assert any(b.get("type") == "image_url" for b in slim[-1].content)


def test_repo_map_task_phase_and_top_consumers(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("class Engine:\n    pass\n\ndef run_pipeline():\n    return 1\n", encoding="utf-8")
    rmap = context_ops.build_repo_map(str(tmp_path))
    assert "src/app.py" in rmap and "Engine" in rmap and "run_pipeline" in rmap

    phase, hint = context_ops.infer_task_phase([{"status": "in_progress", "content": "写代码"}], "继续实现")
    assert phase == "coding" and "explore_codebase" in hint

    top = context_ops.compute_top_context_consumers(
        system_tokens=1500,
        tool_tokens=4000,
        tool_count=20,
        messages=[HumanMessage(content="hello"), ToolMessage(content="log " * 800, name="run_command", tool_call_id="t1")],
        dynamic_hint_tokens=300,
    )
    assert top and top[0]["kind"] == "tools"


def test_rolling_summary_prefix_stability_and_incremental_merge():
    sys_msg = SystemMessage(content="sys")
    msgs = []
    for i in range(25):
        msgs += [HumanMessage(content=f"轮次 {i}：" + "背景内容" * 200), AIMessage(content=f"答复 {i}")]
    rolling: dict = {}

    out1 = _compact_messages_for_budget(msgs, sys_msg, budget=3_000, recent_budget_override=800, rolling_state=rolling)
    assert out1[0].name == "context_summary"
    first_summary = out1[0].content
    first_cutoff = rolling["cutoff"]

    # 截断点不变时，摘要字节级不变（保障前缀缓存命中）
    out2 = _compact_messages_for_budget(msgs, sys_msg, budget=3_000, recent_budget_override=800, rolling_state=rolling)
    assert out2[0].content == first_summary

    # 新增轮次继续溢出时，走增量合并保留旧摘要
    msgs_more = [*msgs, HumanMessage(content="新增轮次 A：" + "详情" * 300), AIMessage(content="ok A")]
    out3 = _compact_messages_for_budget(msgs_more, sys_msg, budget=3_000, recent_budget_override=800, rolling_state=rolling)
    assert rolling["cutoff"] > first_cutoff
    assert "[增量压缩合并]" in out3[0].content


def test_memory_conflict_supersede_decay_and_hybrid_knowledge(tmp_path: Path, monkeypatch):
    store = InMemoryStore()
    save_memory_record(
        store,
        scope="project",
        memory_kind="preference",
        content="本项目后端框架一律使用 Flask 开发",
        source="settings",
    )
    # 极性冲突的新记忆应自动归档旧记忆，而非保留两条矛盾偏好
    save_memory_record(
        store,
        scope="project",
        memory_kind="preference",
        content="本项目后端框架不要使用 Flask 开发",
        source="settings",
    )
    active = list_memory_records(store, scope="project", include_disabled=False)["items"]
    assert len(active) == 1
    assert "不要使用 Flask" in active[0]["content"]

    # 时间衰减权重验证
    now = datetime.now(timezone.utc)
    old_item = SimpleNamespace(updated_at=now - timedelta(days=365))
    fresh_item = SimpleNamespace(updated_at=now)
    from agent.memory import _memory_decay_weight
    assert _memory_decay_weight(old_item, "fact", now) < _memory_decay_weight(fresh_item, "fact", now)

    # 知识库可选向量混合检索（离线 mock embedding，零真实网络请求）
    (tmp_path / "arch.md").write_text("# 存储架构\n采用轻量级本地数据库方案实现零配置持久化。\n", encoding="utf-8")
    monkeypatch.setattr(
        context_ops,
        "embed_texts_optional",
        lambda texts, **_kw: [[1.0, 0.0] for _ in texts],
    )
    hits = search_knowledge_index(tmp_path, "完全不同的语义词查询", limit=3)
    assert hits and hits[0]["rel_path"] == "arch.md"

    ctx_text = relevant_memory_context(store, "后端框架选型")
    assert "不要使用 Flask" in ctx_text


def test_thread_context_endpoints_pin_compact_and_handoff(tmp_path: Path, monkeypatch):
    from runtime import server as server_mod
    from runtime.storage import RuntimeStore

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    monkeypatch.setattr(server_mod.app.state, "runtime_store", store, raising=False)

    class _FakeAgent:
        def get_state(self, _cfg):
            return SimpleNamespace(values={
                "messages": [
                    HumanMessage(content="请重构 auth 模块，不要动 data/ 目录"),
                    AIMessage(content="已完成 auth 入口分析。"),
                ],
                "todos": [{"id": "t1", "content": "补充单测", "status": "in_progress"}],
            })

    monkeypatch.setattr(server_mod, "get_agent", lambda: _FakeAgent())
    client = TestClient(server_mod.app)
    headers = {"x-axu-token": server_mod.API_TOKEN} if getattr(server_mod, "API_TOKEN", None) else {}

    r1 = client.post("/threads/t-demo/pin-constraint", json={"text": "严禁修改 data/ 目录"}, headers=headers)
    assert r1.status_code == 200
    assert "严禁修改 data/ 目录" in r1.json()["pinned_constraints"]

    r2 = client.post("/threads/t-demo/compact", json={"focus": "保留 auth 鉴权方案"}, headers=headers)
    assert r2.status_code == 200
    assert r2.json()["compacted"] is True
    assert "保留 auth 鉴权方案" in r2.json()["summary"]

    r3 = client.post("/threads/t-demo/handoff", json={"focus": "继续补单测"}, headers=headers)
    assert r3.status_code == 200
    new_tid = r3.json()["new_thread_id"]
    assert new_tid.startswith("task-")
    assert "严禁修改 data/ 目录" in r3.json()["pinned_constraints"]

    r4 = client.get(f"/threads/{new_tid}/context-state", headers=headers)
    assert r4.status_code == 200
    assert "继续补单测" in r4.json()["compact_summary"]

    r5 = client.delete(
        "/threads/t-demo/pin-constraint",
        params={"text": "严禁修改 data/ 目录"},
        headers=headers,
    )
    assert r5.status_code == 200
    assert r5.json()["pinned_constraints"] == []
