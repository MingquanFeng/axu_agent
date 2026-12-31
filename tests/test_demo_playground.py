"""Phase B 单元测试：演示样本目录初始化与幂等/重置逻辑。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from agent.demo_playground import DEMO_FILES, init_demo_playground
from runtime import server as server_mod


def test_init_demo_playground_idempotent_and_reset(tmp_path: Path) -> None:
    root = tmp_path / "demo-playground"
    res1 = init_demo_playground(root)
    assert res1["created_count"] == len(DEMO_FILES)
    assert (root / "bugfix_demo/calculator.py").is_file()
    assert (root / "docs_demo/q1_growth.md").is_file()
    assert (root / "data_demo/sales_q1_q4.csv").is_file()

    # 修改其中一个文件，默认初始化不覆盖
    (root / "bugfix_demo/calculator.py").write_text("# modified\n", encoding="utf-8")
    res2 = init_demo_playground(root, reset=False)
    assert res2["created_count"] == 0
    assert (root / "bugfix_demo/calculator.py").read_text(encoding="utf-8") == "# modified\n"

    # reset=True 恢复初始样本
    res3 = init_demo_playground(root, reset=True)
    assert res3["created_count"] == len(DEMO_FILES)
    assert "apply_discount" in (root / "bugfix_demo/calculator.py").read_text(encoding="utf-8")


def test_http_demo_playground_init_endpoint(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "playground"
    monkeypatch.setattr("agent.demo_playground.DEFAULT_DEMO_ROOT", target)
    monkeypatch.setattr(server_mod.app.state, "desktop_access", None, raising=False)
    client = TestClient(server_mod.app)
    resp = client.post("/workspace/demo-playground/init", json={"reset": False})
    assert resp.status_code == 200
    data = resp.json()
    assert data["created_count"] == len(DEMO_FILES)
    assert Path(data["root"]) == target.resolve()
