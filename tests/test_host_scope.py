"""「此计算机（host）」本机模式单元测试与安全边界验证。"""

from __future__ import annotations

from pathlib import Path

from agent import config as config_mod
from agent.context import AgentContext, run_context_scope
from agent.tools import commands as commands_mod
from agent.tools import files as files_mod
from runtime.ws import StartCommand


def test_start_command_supports_execution_scope_default_and_host():
    cmd_default = StartCommand(type="run.start", instruction="检查状态")
    assert cmd_default.execution_scope == "workspace"

    cmd_host = StartCommand(type="run.start", instruction="查找本机 cua", execution_scope="host")
    assert cmd_host.execution_scope == "host"


def test_host_scope_allows_outside_files_and_commands_while_protecting_secrets(tmp_path: Path, monkeypatch):
    ws = tmp_path / "project_ws"
    host_dir = tmp_path / "other_host_dir"
    app_home = tmp_path / "axu_app_home"
    ws.mkdir()
    host_dir.mkdir()
    app_home.mkdir()

    host_note = host_dir / "note.txt"
    host_note.write_text("hello from host", encoding="utf-8")
    host_env = host_dir / ".env"
    host_env.write_text("SECRET=123", encoding="utf-8")
    app_secret = app_home / ".env"
    app_secret.write_text("OPENAI_API_KEY=sk-secret", encoding="utf-8")
    app_plain = app_home / "notes.txt"
    app_plain.write_text("internal app file", encoding="utf-8")

    monkeypatch.setattr(files_mod, "SANDBOX", ws.resolve())
    monkeypatch.setattr(config_mod, "APP_HOME", app_home.resolve())
    monkeypatch.setattr(
        commands_mod.shutil,
        "which",
        lambda name, path=None: f"/usr/local/bin/{name}",
    )

    # 1. 默认 workspace 模式禁止越界读取和越界 cwd
    ws_ctx = AgentContext(workspace=str(ws), execution_scope="workspace")
    with run_context_scope(ws_ctx):
        out_read = files_mod.read_file.invoke({"path": str(host_note)})
        assert "路径超出允许范围" in out_read
        _, cwd_err = commands_mod.prepare_command_preview({"argv": ["cua", "--help"], "cwd": str(host_dir)})
        assert "当前工作目录内" in cwd_err

    # 2. host 模式允许读取/列举本机非敏感路径与运行本机 CLI（如 cua / which）
    host_ctx = AgentContext(workspace=str(ws), execution_scope="host")
    with run_context_scope(host_ctx):
        ok_read = files_mod.read_file.invoke({"path": str(host_note)})
        assert "hello from host" in ok_read

        ok_list = files_mod.directory_tree.invoke({"path": str(host_dir)})
        assert "note.txt" in ok_list
        assert ".env" not in ok_list

        # 敏感文件（.env）和 APP_HOME 内任意文件仍必须硬拦截
        blocked_env = files_mod.read_file.invoke({"path": str(host_env)})
        assert "安全原因" in blocked_env

        blocked_app_plain = files_mod.read_file.invoke({"path": str(app_plain)})
        assert "禁止访问" in blocked_app_plain or "安全原因" in blocked_app_plain

        blocked_app_env = files_mod.read_file.invoke({"path": str(app_secret)})
        assert "禁止访问" in blocked_app_env or "安全原因" in blocked_app_env

        # 本机命令：允许 which cua、which -a cua cua-driver、cua --help 及本机目录作为 cwd
        for probe in (["which", "cua"], ["which", "-a", "cua"], ["which", "cua", "cua-driver"]):
            probe_prev, probe_err = commands_mod.prepare_command_preview({"argv": probe, "cwd": "."})
            assert not probe_err and probe_prev["category"] == "env_probe"

        for bad_which in (["which", "-a", "sudo"], ["which", "cua", "sudo"]):
            _, bad_which_err = commands_mod.prepare_command_preview({"argv": bad_which, "cwd": "."})
            assert bad_which_err

        cua_prev, cua_err = commands_mod.prepare_command_preview({"argv": ["cua", "--help"], "cwd": str(host_dir)})
        assert not cua_err and cua_prev["category"] == "workspace_dev_command"
        assert cua_prev["cwd"] == str(host_dir.resolve())

        # 本机模式下仍硬拦截敏感目录 cwd、敏感路径参数与高危命令
        _, app_cwd_err = commands_mod.prepare_command_preview({"argv": ["cua", "--help"], "cwd": str(app_home)})
        assert "敏感" in app_cwd_err

        _, app_arg_err = commands_mod.prepare_command_preview({"argv": ["cua", str(app_plain)], "cwd": "."})
        assert "敏感" in app_arg_err

        for bad_cmd in (["sudo", "cua"], ["sh", "-c", "ls"], ["rm", "-rf", str(host_dir)]):
            _, bad_err = commands_mod.prepare_command_preview({"argv": bad_cmd, "cwd": "."})
            assert bad_err

        # host 模式下的计划预览自动禁用隔离副本
        preview = host_ctx.plan_permission_preview()
        assert preview["execution_scope"] == "host"
        assert preview["os_sandbox_supported"] is False
