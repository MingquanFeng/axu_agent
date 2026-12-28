"""模型预设管理与热切换路由单元测试。"""

from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

from agent import config as config_mod
from agent import secrets as secrets_mod
from runtime import routes_models, server as server_mod


@pytest.fixture()
def isolated_model_env(tmp_path, monkeypatch):
    """隔离 presets JSON、.env 与 Keychain。"""
    presets_file = tmp_path / "model_presets.json"
    env_file = tmp_path / ".env"
    fake_secrets: dict[str, str] = {}
    reloaded: list[str] = []

    monkeypatch.setattr(routes_models, "_presets_path", lambda: presets_file)
    monkeypatch.setattr(routes_models, "_providers_path", lambda: tmp_path / "provider_configs.json")
    monkeypatch.setattr(server_mod, "_env_file_path", lambda: env_file)
    monkeypatch.setattr(server_mod, "reload_agent", lambda: reloaded.append("reload"))
    monkeypatch.setattr(secrets_mod, "is_keychain_supported", lambda: True)
    monkeypatch.setattr(secrets_mod, "get_secret", lambda k: fake_secrets.get(k))
    monkeypatch.setattr(secrets_mod, "set_secret", lambda k, v: fake_secrets.__setitem__(k, v))
    monkeypatch.setattr(secrets_mod, "delete_secret", lambda k: fake_secrets.pop(k, None) is not None)

    orig_provider = config_mod.MODEL.provider
    orig_model = config_mod.MODEL.model
    orig_base_url = config_mod.MODEL.base_url
    orig_api_key = config_mod.MODEL.api_key
    object.__setattr__(config_mod.MODEL, "provider", "deepseek")
    object.__setattr__(config_mod.MODEL, "model", "deepseek-chat")
    object.__setattr__(config_mod.MODEL, "base_url", "")
    object.__setattr__(config_mod.MODEL, "api_key", "sk-deepseek-test")

    prev_access = getattr(server_mod.app.state, "desktop_access", None)
    server_mod.app.state.desktop_access = None
    prev_run_manager = getattr(server_mod.app.state, "run_manager", None)

    try:
        yield {
            "client": TestClient(server_mod.app),
            "env_file": env_file,
            "secrets": fake_secrets,
            "reloaded": reloaded,
        }
    finally:
        server_mod.app.state.desktop_access = prev_access
        server_mod.app.state.run_manager = prev_run_manager
        object.__setattr__(config_mod.MODEL, "provider", orig_provider)
        object.__setattr__(config_mod.MODEL, "model", orig_model)
        object.__setattr__(config_mod.MODEL, "base_url", orig_base_url)
        object.__setattr__(config_mod.MODEL, "api_key", orig_api_key)


def test_presets_crud_and_secret_redaction(isolated_model_env):
    client = isolated_model_env["client"]
    secrets = isolated_model_env["secrets"]

    # 首次查询自动种入当前 MODEL
    r = client.get("/model/presets")
    assert r.status_code == 200
    data = r.json()
    assert data["active"]["model"] == "deepseek-chat"
    assert len(data["items"]) == 1
    assert data["items"][0]["id"] == "default"

    # 参数校验
    assert client.post("/model/presets", json={"provider": "bad", "model": "x"}).status_code == 422
    assert client.post("/model/presets", json={"provider": "openai", "model": "gpt-4o", "base_url": "ftp://x"}).status_code == 422

    # 新增带独立 Key 的预设，不回显明文
    created = client.post(
        "/model/presets",
        json={
            "id": "gpt4o",
            "label": "GPT-4o",
            "provider": "openai",
            "model": "gpt-4o",
            "base_url": "https://api.openai.com/v1",
            "api_key": "sk-secret-test",
        },
    )
    assert created.status_code == 200
    body = created.json()
    assert body["has_api_key"] is True
    assert "api_key" not in body
    assert "sk-secret-test" not in created.text
    assert secrets["model_preset:gpt4o"] == "sk-secret-test"

    # 切换到 gpt4o 预设
    class IdleManager:
        def active(self):
            return False

    server_mod.app.state.run_manager = IdleManager()
    switched = client.post("/model/switch", json={"preset_id": "gpt4o"})
    assert switched.status_code == 200
    assert isolated_model_env["reloaded"] == ["reload"]
    assert secrets["LLM_API_KEY"] == "sk-secret-test"
    env_text = isolated_model_env["env_file"].read_text(encoding="utf-8")
    assert "LLM_PROVIDER=openai" in env_text
    assert "LLM_MODEL=gpt-4o" in env_text
    assert "sk-secret-test" not in env_text

    # 有活跃任务时拒绝切换
    class BusyManager:
        def active(self):
            return True

    server_mod.app.state.run_manager = BusyManager()
    blocked = client.post("/model/switch", json={"preset_id": "default"})
    assert blocked.status_code == 409

    # 删除预设同步清理 Keychain
    deleted = client.delete("/model/presets/gpt4o")
    assert deleted.status_code == 200
    assert "model_preset:gpt4o" not in secrets
    assert client.delete("/model/presets/gpt4o").status_code == 404


def test_fetch_provider_models(isolated_model_env, monkeypatch):
    import httpx

    client = isolated_model_env["client"]
    secrets = isolated_model_env["secrets"]
    secrets["model_preset:demo"] = "sk-fetch-key"
    captured: dict[str, object] = {}

    class FakeResp:
        status_code = 200

        def json(self):
            return {"data": [{"id": "deepseek-reasoner"}, {"id": "deepseek-chat"}, {"id": "deepseek-chat"}]}

    def fake_get(url, headers=None, timeout=None):
        captured["url"] = url
        captured["auth"] = (headers or {}).get("Authorization")
        return FakeResp()

    monkeypatch.setattr(httpx, "get", fake_get)

    r = client.post("/model/fetch", json={"provider": "deepseek", "preset_id": "demo"})
    assert r.status_code == 200
    data = r.json()
    assert data["models"] == ["deepseek-chat", "deepseek-reasoner"]
    assert data["count"] == 2
    assert captured["url"] == "https://api.deepseek.com/v1/models"
    assert captured["auth"] == "Bearer sk-fetch-key"
    assert "sk-fetch-key" not in r.text

    # 鉴权失败不泄露 Key
    class UnauthResp:
        status_code = 401

        def json(self):
            return {"error": "bad key"}

    monkeypatch.setattr(httpx, "get", lambda *a, **kw: UnauthResp())
    bad = client.post("/model/fetch", json={"provider": "deepseek", "api_key": "sk-bad"})
    assert bad.status_code == 400
    assert "sk-bad" not in bad.text


def test_provider_shared_config_and_latest_fetch_order(isolated_model_env, monkeypatch):
    import httpx

    client = isolated_model_env["client"]
    secrets = isolated_model_env["secrets"]

    saved = client.post(
        "/model/providers/mimo",
        json={
            "base_url": "https://token-plan-cn.xiaomimimo.com/v1",
            "api_key": "sk-mimo-shared",
            "models": ["mimo-v2.6-flash", "mimo-v2.6-pro", "mimo-v2.6-pro-ultra"],
        },
    )
    assert saved.status_code == 200
    assert saved.json()["has_api_key"] is True
    assert "sk-mimo-shared" not in saved.text
    assert secrets["model_provider:mimo"] == "sk-mimo-shared"

    listed = client.get("/model/providers")
    assert listed.status_code == 200
    mimo = next(p for p in listed.json()["providers"] if p["provider"] == "mimo")
    assert mimo["base_url"] == "https://token-plan-cn.xiaomimimo.com/v1"
    assert mimo["models"] == ["mimo-v2.6-flash", "mimo-v2.6-pro", "mimo-v2.6-pro-ultra"]
    assert mimo["has_api_key"] is True

    # 验证国内外热门模型厂商均已注册并返回 region 与默认 Base URL
    all_providers = {p["provider"]: p for p in listed.json()["providers"]}
    for expected in (
        "deepseek", "qwen", "zhipu", "moonshot", "doubao", "minimax",
        "stepfun", "mimo", "siliconflow", "baichuan", "hunyuan", "ernie",
        "openai", "anthropic", "gemini", "xai", "groq", "openrouter", "mistral",
        "ollama", "custom",
    ):
        assert expected in all_providers, f"missing provider {expected}"
    assert all_providers["qwen"]["region"] == "domestic"
    assert all_providers["anthropic"]["region"] == "international"
    assert all_providers["ollama"]["region"] == "local"
    assert all_providers["deepseek"]["configured"] is True
    assert all_providers["qwen"]["configured"] is False

    # 验证新增厂商（如 qwen / anthropic）通过 OpenAI 兼容层构建默认 base_url
    captured_build: dict[str, object] = {}
    import langchain.chat_models as chat_models_mod

    monkeypatch.setattr(chat_models_mod, "init_chat_model", lambda **kw: captured_build.update(kw) or object())
    config_mod.ModelConfig(provider="qwen", model="qwen-max", api_key="sk-qwen").build()
    assert captured_build["model_provider"] == "openai"
    assert captured_build["base_url"] == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    captured_build.clear()
    config_mod.ModelConfig(provider="ollama", model="qwen2.5:14b", api_key="").build()
    assert captured_build["model_provider"] == "openai"
    assert captured_build["base_url"] == "http://127.0.0.1:11434/v1"
    assert captured_build["api_key"] == "ollama"
    with pytest.raises(ValueError, match="未配置模型名称"):
        config_mod.ModelConfig(provider="mimo", model="", api_key="sk-mimo").build()
    presets = client.get("/model/presets").json()["items"]
    assert [p["model"] for p in presets if p["provider"] == "mimo"] == [
        "mimo-v2.6-flash",
        "mimo-v2.6-pro",
        "mimo-v2.6-pro-ultra",
    ]

    # 拉取复用厂商共用 Key，并按 created 倒序返回最新模型在前
    class CreatedResp:
        status_code = 200

        def json(self):
            return {
                "data": [
                    {"id": "old-model", "created": 100},
                    {"id": "newest-model", "created": 300},
                    {"id": "mid-model", "created": 200},
                ]
            }

    monkeypatch.setattr(httpx, "get", lambda *a, **kw: CreatedResp())
    fetched = client.post("/model/fetch", json={"provider": "mimo"})
    assert fetched.status_code == 200
    assert fetched.json()["models"] == ["newest-model", "mid-model", "old-model"]
    assert fetched.json()["latest_models"] == ["newest-model", "mid-model", "old-model"]

    # 无 created 时间戳时，过滤 asr/tts/voiceclone 并按版本号倒序返回最新 3 个对话模型
    class MimoResp:
        status_code = 200

        def json(self):
            return {
                "data": [
                    {"id": "mimo-v2.5-asr"},
                    {"id": "mimo-v2.5-tts"},
                    {"id": "mimo-v2.5-tts-voiceclone"},
                    {"id": "mimo-v2.6-flash"},
                    {"id": "mimo-v2.6-pro"},
                    {"id": "mimo-v2.6-pro-ultraspeed"},
                ]
            }

    monkeypatch.setattr(httpx, "get", lambda *a, **kw: MimoResp())
    mimo_fetch = client.post("/model/fetch", json={"provider": "mimo"})
    assert mimo_fetch.status_code == 200
    assert mimo_fetch.json()["latest_models"] == [
        "mimo-v2.6-flash",
        "mimo-v2.6-pro",
        "mimo-v2.6-pro-ultraspeed",
    ]
    assert mimo_fetch.json()["models"][:3] == mimo_fetch.json()["latest_models"]


def test_win32_dpapi_secret_store_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(secrets_mod.sys, "platform", "win32")
    monkeypatch.setattr(secrets_mod, "APP_HOME", tmp_path)
    monkeypatch.setattr(secrets_mod, "_dpapi_protect", lambda raw: b"dpapi:" + raw)
    monkeypatch.setattr(
        secrets_mod,
        "_dpapi_unprotect",
        lambda cipher: cipher.removeprefix(b"dpapi:"),
    )

    assert secrets_mod.is_keychain_supported() is True
    secrets_mod.set_secret("model_provider:mimo", "sk-win-test")
    assert secrets_mod.get_secret("model_provider:mimo") == "sk-win-test"
    stored_text = (tmp_path / "secrets.win32.json").read_text(encoding="utf-8")
    assert "sk-win-test" not in stored_text
    assert secrets_mod.delete_secret("model_provider:mimo") is True
    assert secrets_mod.get_secret("model_provider:mimo") is None


def test_delete_model_provider_clears_config_presets_and_secrets(isolated_model_env):
    client = isolated_model_env["client"]
    secrets = isolated_model_env["secrets"]

    saved = client.post(
        "/model/providers/qwen",
        json={
            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "api_key": "sk-qwen-del",
            "models": ["qwen-max"],
        },
    )
    assert saved.status_code == 200
    assert secrets["model_provider:qwen"] == "sk-qwen-del"

    deleted = client.delete("/model/providers/qwen")
    assert deleted.status_code == 200
    assert deleted.json() == {"removed": "qwen", "ok": True}
    assert "model_provider:qwen" not in secrets

    listed = client.get("/model/providers").json()["providers"]
    qwen = next(p for p in listed if p["provider"] == "qwen")
    assert qwen["configured"] is False
    assert qwen["models"] == []
    assert qwen["has_api_key"] is False


def test_switch_model_missing_key_and_delete_active_provider_do_not_500(isolated_model_env, monkeypatch):
    client = isolated_model_env["client"]
    secrets = isolated_model_env["secrets"]

    # 仅保存模型槽但未配置 API Key 时，即使旧厂商有 LLM_API_KEY，跨厂商切换也应返回 422 提示而非误用旧 Key
    saved = client.post(
        "/model/providers/mimo",
        json={"base_url": "https://token-plan-cn.xiaomimimo.com/v1", "models": ["mimo-v2.6-flash"]},
    )
    assert saved.status_code == 200
    monkeypatch.setenv("LLM_API_KEY", "sk-old-deepseek")
    secrets["LLM_API_KEY"] = "sk-old-deepseek"
    missing = client.post("/model/switch", json={"preset_id": "mimo_1"})
    assert missing.status_code == 422
    assert "API Key" in missing.json()["detail"]

    # reload_agent 抛出异常时，switch_model 应返回 422 并回滚 .env 与内存 MODEL
    def failing_reload():
        object.__setattr__(config_mod.MODEL, "provider", "mimo")
        object.__setattr__(config_mod.MODEL, "model", "mimo-v2.6-flash")
        raise RuntimeError("Missing credentials")

    monkeypatch.setattr(server_mod, "reload_agent", failing_reload)
    client.post(
        "/model/providers/mimo",
        json={"api_key": "sk-mimo-valid", "models": ["mimo-v2.6-flash"]},
    )
    failed_switch = client.post("/model/switch", json={"preset_id": "mimo_1"})
    assert failed_switch.status_code == 422
    assert "切换模型失败" in failed_switch.json()["detail"]
    assert config_mod.MODEL.provider == "deepseek"
    assert config_mod.MODEL.model == "deepseek-chat"
    assert secrets["LLM_API_KEY"] == "sk-old-deepseek"
    env_text = isolated_model_env["env_file"].read_text(encoding="utf-8")
    assert "LLM_PROVIDER=deepseek" in env_text
    assert "LLM_MODEL=deepseek-chat" in env_text

    # 删除当前激活厂商时，即使 reload_agent 失败也不应 500
    secrets["LLM_API_KEY"] = "sk-active"
    monkeypatch.setattr(config_mod, "reload_model_config", lambda: config_mod.MODEL)
    deleted_active = client.delete("/model/providers/deepseek")
    assert deleted_active.status_code == 200
    assert deleted_active.json() == {"removed": "deepseek", "ok": True}
    assert "LLM_API_KEY" not in secrets


def test_update_env_file_deduplicates_keys(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("LLM_MODEL=\nLLM_PROVIDER=openai\nLLM_MODEL=\n", encoding="utf-8-sig")
    monkeypatch.setattr(server_mod, "_env_file_path", lambda: env_file)
    server_mod._update_env_file({"LLM_PROVIDER": "mimo", "LLM_MODEL": "mimo-v2.6-flash"})
    lines = [l for l in env_file.read_text(encoding="utf-8").splitlines() if l.startswith("LLM_MODEL=")]
    assert lines == ["LLM_MODEL=mimo-v2.6-flash"]


def test_model_singleton_shared_across_agent_and_graph():
    import agent as agent_pkg
    from agent import graph as graph_mod

    assert agent_pkg.MODEL is config_mod.MODEL
    assert graph_mod.MODEL is config_mod.MODEL
    assert agent_pkg.RUNTIME is config_mod.RUNTIME
    assert graph_mod.RUNTIME is config_mod.RUNTIME
