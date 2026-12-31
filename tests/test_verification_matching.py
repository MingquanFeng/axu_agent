"""Phase D 单元测试：验证命令与验收项关联（修复多栈测试命令与全量测试覆盖导致的 not_run）。"""

from __future__ import annotations

from agent.verification import match_command_to_acceptance_ids


def test_full_pytest_matches_scoped_planned_pytest_and_backtracks_deps() -> None:
    todos = [
        {
            "id": "s1",
            "content": "实现折扣修复",
            "acceptance_ids": ["a1"],
            "acceptance_items": [{"id": "a1", "required": True, "action": "修复计算", "expected": "单测通过"}],
        },
        {
            "id": "s2",
            "content": "运行单测",
            "depends_on": ["s1"],
            "required_commands": [{"argv": ["pytest", "tests/test_calc.py"], "cwd": "."}],
            "acceptance_ids": ["a2"],
            "acceptance_items": [{"id": "a2", "required": True, "action": "执行 pytest", "expected": "全绿"}],
        },
    ]
    matches, matched = match_command_to_acceptance_ids(todos, ["pytest", "-q"], ".")
    assert matched is True
    acc_ids = {m[0] for m in matches}
    assert acc_ids == {"a1", "a2"}


def test_npm_and_cargo_test_backtrack_dependency_acceptance_items() -> None:
    todos = [
        {
            "id": "s1",
            "content": "修复前端模块",
            "acceptance_ids": ["a1"],
            "acceptance_items": [{"id": "a1", "required": True, "action": "修复逻辑", "expected": "测试通过"}],
        },
        {
            "id": "s2",
            "content": "运行 npm test",
            "depends_on": ["s1"],
            "required_commands": [{"argv": ["npm", "test"], "cwd": "web"}],
            "acceptance_ids": ["a2"],
            "acceptance_items": [{"id": "a2", "required": True, "action": "npm test", "expected": "通过"}],
        },
    ]
    matches, matched = match_command_to_acceptance_ids(todos, ["npm", "test"], "web")
    assert matched is True
    assert {m[0] for m in matches} == {"a1", "a2"}
