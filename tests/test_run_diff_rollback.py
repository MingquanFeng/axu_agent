"""Phase A 单元测试：Run 级文件变更快照、Unified Diff 生成、一键回滚与冲突保护。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from agent.run_snapshots import (
    capture_pre_write_baselines,
    finalize_post_write_snapshots,
    rollback_run_snapshots,
)
from agent.tools import edits as edits_mod
from runtime import server as server_mod
from runtime.storage import RuntimeStore


def _setup_store(tmp_path: Path, monkeypatch) -> tuple[RuntimeStore, Path]:
    ws = tmp_path / "workspace"
    ws.mkdir()
    backup_dir = tmp_path / "backups"
    monkeypatch.setattr(edits_mod, "BACKUP_DIR", backup_dir)
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()
    store.start_run(
        run_id="run-diff-1",
        thread_id="thread-diff-1",
        task_name="diff_test",
        trigger="api",
        instruction="修改并新建文件",
        workspace=str(ws),
    )
    return store, ws


def test_added_modified_deleted_diff_and_rollback(tmp_path: Path, monkeypatch) -> None:
    store, ws = _setup_store(tmp_path, monkeypatch)

    # 准备已有文件：一个待修改，一个待删除
    (ws / "app.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    (ws / "obsolete.txt").write_text("bye\n", encoding="utf-8")

    # 1. 新建文件
    rels_new = capture_pre_write_baselines(
        store=store, run_id="run-diff-1", workspace=ws,
        tool_name="write_file", args={"path": "notes/report.md"},
    )
    (ws / "notes").mkdir()
    (ws / "notes/report.md").write_text("# Report\nHello\n", encoding="utf-8")
    finalize_post_write_snapshots(store=store, run_id="run-diff-1", workspace=ws, rel_paths=rels_new)

    # 2. 修改已有文件（模拟连续修改两次，基线必须保持最初版本）
    rels_mod = capture_pre_write_baselines(
        store=store, run_id="run-diff-1", workspace=ws,
        tool_name="edit_file", args={"path": "app.py"},
    )
    (ws / "app.py").write_text("x = 10\ny = 2\n", encoding="utf-8")
    finalize_post_write_snapshots(store=store, run_id="run-diff-1", workspace=ws, rel_paths=rels_mod)

    rels_mod2 = capture_pre_write_baselines(
        store=store, run_id="run-diff-1", workspace=ws,
        tool_name="edit_file", args={"path": "app.py"},
    )
    (ws / "app.py").write_text("x = 100\ny = 2\nz = 3\n", encoding="utf-8")
    finalize_post_write_snapshots(store=store, run_id="run-diff-1", workspace=ws, rel_paths=rels_mod2)

    # 3. 删除已有文件
    rels_del = capture_pre_write_baselines(
        store=store, run_id="run-diff-1", workspace=ws,
        tool_name="delete_file", args={"path": "obsolete.txt"},
    )
    (ws / "obsolete.txt").unlink()
    finalize_post_write_snapshots(store=store, run_id="run-diff-1", workspace=ws, rel_paths=rels_del)

    rows = {r["path"]: r for r in store.list_run_file_snapshots("run-diff-1", workspace=str(ws))}
    assert rows["notes/report.md"]["kind"] == "added"
    assert rows["notes/report.md"]["additions"] == 2
    assert rows["app.py"]["kind"] == "modified"
    assert "-x = 1" in rows["app.py"]["diff"]
    assert "+x = 100" in rows["app.py"]["diff"]
    assert "+z = 3" in rows["app.py"]["diff"]
    assert rows["obsolete.txt"]["kind"] == "deleted"
    assert "-bye" in rows["obsolete.txt"]["diff"]

    # 4. 一键回滚全部变更
    res = rollback_run_snapshots(store=store, run_id="run-diff-1", workspace=ws)
    assert res["ok"] is True
    assert not res["conflicts"]
    assert len(res["rolled_back"]) == 3
    assert not (ws / "notes/report.md").exists()
    assert (ws / "app.py").read_text(encoding="utf-8") == "x = 1\ny = 2\n"
    assert (ws / "obsolete.txt").read_text(encoding="utf-8") == "bye\n"


def test_rollback_conflict_protection_and_force(tmp_path: Path, monkeypatch) -> None:
    store, ws = _setup_store(tmp_path, monkeypatch)
    (ws / "config.py").write_text("DEBUG = False\n", encoding="utf-8")

    rels = capture_pre_write_baselines(
        store=store, run_id="run-diff-1", workspace=ws,
        tool_name="edit_file", args={"path": "config.py"},
    )
    (ws / "config.py").write_text("DEBUG = True\n", encoding="utf-8")
    finalize_post_write_snapshots(store=store, run_id="run-diff-1", workspace=ws, rel_paths=rels)

    # 外部修改了文件
    (ws / "config.py").write_text("DEBUG = 'manual_override'\n", encoding="utf-8")

    res = rollback_run_snapshots(store=store, run_id="run-diff-1", workspace=ws)
    assert res["ok"] is False
    assert len(res["conflicts"]) == 1
    assert "外部修改" in res["conflicts"][0]["reason"]
    # 外部修改必须被保留，不能静默覆盖
    assert (ws / "config.py").read_text(encoding="utf-8") == "DEBUG = 'manual_override'\n"

    # 显式 force=True 才覆盖
    res_force = rollback_run_snapshots(store=store, run_id="run-diff-1", workspace=ws, force=True)
    assert res_force["ok"] is True
    assert (ws / "config.py").read_text(encoding="utf-8") == "DEBUG = False\n"


def test_http_diff_and_rollback_endpoints(tmp_path: Path, monkeypatch) -> None:
    store, ws = _setup_store(tmp_path, monkeypatch)
    (ws / "demo.md").write_text("old\n", encoding="utf-8")
    rels = capture_pre_write_baselines(
        store=store, run_id="run-diff-1", workspace=ws,
        tool_name="write_file", args={"path": "demo.md"},
    )
    (ws / "demo.md").write_text("new line 1\nnew line 2\n", encoding="utf-8")
    finalize_post_write_snapshots(store=store, run_id="run-diff-1", workspace=ws, rel_paths=rels)

    monkeypatch.setattr(server_mod.app.state, "runtime_store", store, raising=False)
    monkeypatch.setattr(server_mod.app.state, "desktop_access", None, raising=False)

    client = TestClient(server_mod.app)
    resp = client.get("/runs/run-diff-1/diff")
    assert resp.status_code == 200
    data = resp.json()
    assert data["changed_count"] == 1
    assert data["total_additions"] == 2
    assert data["total_deletions"] == 1
    assert data["files"][0]["path"] == "demo.md"

    rb = client.post("/runs/run-diff-1/rollback", json={"paths": ["demo.md"]})
    assert rb.status_code == 200
    assert rb.json()["ok"] is True
    assert (ws / "demo.md").read_text(encoding="utf-8") == "old\n"
