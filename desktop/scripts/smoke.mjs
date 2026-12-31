/**
 * 前端工作台端到端冒烟测试。
 *
 * 复用仓库 `.venv/bin/python` 中已安装的 Playwright Chromium 与本地静态服务器，
 * 通过模拟 HTTP/WS 后端验证“加载工作台 -> 发消息 -> 工具卡 -> 审批 -> 完成”
 * 及 Phase 12 交付报告/里程碑/任务笔记面板可正常打开且无控制台 JS 错误。
 */

import { spawnSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const desktopDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const repoRoot = path.resolve(desktopDir, "..");
const venvPython = process.env.AXU_SMOKE_PYTHON || path.join(repoRoot, ".venv", "bin", "python");

const pyScript = `
import functools, http.server, json, socketserver, threading, urllib.parse
from pathlib import Path
from playwright.sync_api import sync_playwright

web_dir = Path(${JSON.stringify(path.join(desktopDir, "web"))})
handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(web_dir))

class QuietTCP(socketserver.TCPServer):
    allow_reuse_address = True

class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(web_dir), **kwargs)
    def log_message(self, format, *args):
        pass

httpd = QuietTCP(("127.0.0.1", 0), QuietHandler)
port = httpd.server_address[1]
t = threading.Thread(target=httpd.serve_forever, daemon=True)
t.start()

base_url = f"http://127.0.0.1:{port}"
errors = []

FAKE_WS_JS = r"""
class MockWS {
  constructor(url) {
    this.url = url;
    this.readyState = 1;
    this._listeners = {};
    window.__mockWS = this;
    setTimeout(() => { this._emit("open", {}); }, 10);
  }
  addEventListener(type, fn, opts) {
    if (!this._listeners[type]) this._listeners[type] = [];
    const entry = { fn, once: Boolean(opts && opts.once) };
    this._listeners[type].push(entry);
  }
  removeEventListener(type, fn) {
    if (!this._listeners[type]) return;
    this._listeners[type] = this._listeners[type].filter((e) => e.fn !== fn);
  }
  _emit(type, ev) {
    const handler = this["on" + type];
    if (typeof handler === "function") handler(ev);
    const list = (this._listeners[type] || []).slice();
    this._listeners[type] = (this._listeners[type] || []).filter((e) => !e.once);
    for (const entry of list) entry.fn(ev);
  }
  send(raw) {
    const msg = JSON.parse(raw);
    if (msg.type === "run.start") {
      this._runSeq = (this._runSeq || 0) + 1;
      const emit = (ev, delay) => setTimeout(() => {
        this._emit("message", { data: JSON.stringify(ev) });
      }, delay);
      const rid = "run-smoke-" + this._runSeq;
      this._lastRunId = rid;
      if (this._runSeq === 1) {
        emit({ version: 1, type: "run.start", run_id: rid, thread_id: msg.thread_id || "thread-smoke", sequence: 1 }, 20);
        emit({ version: 1, type: "tool.start", run_id: rid, call_id: "call-1", name: "write_file", args: { path: "smoke.txt" }, sequence: 2 }, 40);
        emit({ version: 1, type: "approval.request", run_id: rid, call_id: "call-1", name: "write_file", risk_level: "workspace_write", allow_session: true, args: { path: "smoke.txt", content: "ok" }, sequence: 3 }, 60);
      } else {
        emit({ version: 1, type: "run.start", run_id: rid, thread_id: msg.thread_id || "thread-smoke", sequence: 1 }, 20);
        emit({ version: 1, type: "model.text", run_id: rid, text: "排队任务已完成：" + msg.instruction, sequence: 2 }, 40);
        emit({ version: 1, type: "run.end", run_id: rid, output: "排队任务已完成：" + msg.instruction, duration_ms: 80, messages: 2, sequence: 3 }, 60);
      }
    } else if (msg.type === "run.steer") {
      const emit = (ev, delay) => setTimeout(() => {
        this._emit("message", { data: JSON.stringify(ev) });
      }, delay);
      emit({ version: 1, type: "run.steered", run_id: msg.run_id || this._lastRunId || "run-smoke-1", instruction: msg.instruction }, 15);
    } else if (msg.type === "approval.respond") {
      const emit = (ev, delay) => setTimeout(() => {
        this._emit("message", { data: JSON.stringify(ev) });
      }, delay);
      const rid = this._lastRunId || "run-smoke-1";
      emit({ version: 1, type: "tool.end", run_id: rid, call_id: "call-1", name: "write_file", ok: true, result_preview: "ok", sequence: 4 }, 20);
      emit({ version: 1, type: "model.text", run_id: rid, text: "冒烟任务已完成。\\n\\n[未验证提醒] 测试提醒渲染。", sequence: 5 }, 40);
      emit({ version: 1, type: "run.end", run_id: rid, output: "冒烟任务已完成。\\n\\n[未验证提醒] 测试提醒渲染。", duration_ms: 120, messages: 2, sequence: 6 }, 60);
    }
  }
  close() { this.readyState = 3; this._emit("close", {}); }
}
MockWS.OPEN = 1;
MockWS.CONNECTING = 0;
MockWS.CLOSING = 2;
MockWS.CLOSED = 3;
window.WebSocket = MockWS;
"""

def handle_route(route):
    url = urllib.parse.urlparse(route.request.url)
    p = url.path
    if p.startswith(("/threads", "/artifacts", "/workspace/tree", "/previews", "/runs", "/dev-tasks", "/repair/recover", "/metrics", "/memories", "/workspaces/rules", "/skills", "/mcp", "/settings/runtime", "/data/usage", "/model/")):
        if p == "/workspace/tree":
            body = {"root": "/tmp/ws", "name": "ws", "truncated": False, "total_files": 1, "entries": [{"name": "README.md", "path": "README.md", "abs_path": "/tmp/ws/README.md", "type": "file", "size_bytes": 12}]}
        elif p == "/dev-tasks":
            body = {"items": [{"task_id": "task-smoke", "title": "冒烟任务", "status": "verified", "plan_version": 1, "scope_version": 1}]}
        elif p == "/dev-tasks/task-smoke/report":
            body = {"sync_state": "ready", "plan_version": 1, "scope_version": 1, "report": {"acceptance_items": [], "screenshots": [], "diffs": []}}
        elif p == "/dev-tasks/task-smoke/milestones":
            body = {"items": [{"id": "m1", "title": "首期里程碑", "status": "verified", "summary": "已完成"}]}
        elif p == "/dev-tasks/task-smoke/notes":
            if route.request.method == "PUT":
                payload = json.loads(route.request.post_data or "{}")
                assert isinstance(payload, dict), f"PUT /notes body must be JSON object, got {type(payload)}"
                body = {"task_id": "task-smoke", "notes": {k: payload.get(k) or [] for k in ("decisions", "contracts", "pitfalls")}}
            else:
                body = {"notes": {"decisions": ["保留现有 API"], "contracts": ["返回 JSON"], "pitfalls": []}}
        elif p == "/dev-tasks/task-smoke/sync":
            payload = json.loads(route.request.post_data or "{}")
            assert isinstance(payload, dict), f"POST /sync body must be JSON object, got {type(payload)}"
            assert payload.get("delivery_mode") == "branch"
            body = {"ok": True, "delivery_mode": "branch", "branch_name": payload.get("branch_name"), "commit_sha": "abc1234", "changelog": "mock changelog"}
        elif p == "/workspaces/rules":
            body = {"blocked_paths": ["secrets"], "read_only_paths": ["vendor"], "instructions": "smoke rule"}
        elif p == "/skills":
            body = []
        elif p == "/mcp/servers":
            body = []
        elif p == "/mcp/secrets":
            body = {"names": []}
        elif p == "/settings/runtime":
            body = {
                "max_model_calls": 40, "max_run_tokens": 0, "max_run_cost_usd": 0,
                "max_run_duration_seconds": 0, "context_input_budget": 18000,
                "recent_history_budget": 8000, "summary_max_chars": 1800,
                "available_tool_groups": ["office", "web", "notify"], "disabled_tool_groups": [],
            }
        elif p == "/data/usage":
            body = {"data_dir": "/tmp/axu-smoke", "files": ["runtime.sqlite3"], "total_bytes": 1048576}
        elif p.startswith("/model/providers/"):
            prov = p.rsplit("/", 1)[-1]
            if route.request.method == "DELETE":
                body = {"removed": prov, "ok": True}
            else:
                payload = json.loads(route.request.post_data or "{}")
                body = {
                    "provider": prov,
                    "base_url": payload.get("base_url") or "",
                    "has_api_key": bool(payload.get("api_key")),
                    "models": payload.get("models") or [],
                    "items": [],
                }
        elif p == "/model/providers":
            body = {
                "active": {"provider": "deepseek", "model": "deepseek-chat", "base_url": ""},
                "providers": [
                    {
                        "provider": "deepseek",
                        "name": "DeepSeek（深度求索）",
                        "region": "domestic",
                        "configured": True,
                        "has_api_key": True,
                        "base_url": "",
                        "default_base_url": "https://api.deepseek.com/v1",
                        "models": ["deepseek-chat", "deepseek-reasoner"],
                    },
                    {
                        "provider": "qwen",
                        "name": "通义千问（阿里云百炼）",
                        "region": "domestic",
                        "configured": False,
                        "has_api_key": False,
                        "base_url": "",
                        "default_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                        "models": [],
                    },
                    {
                        "provider": "anthropic",
                        "name": "Anthropic（Claude）",
                        "region": "international",
                        "configured": False,
                        "has_api_key": False,
                        "base_url": "",
                        "default_base_url": "https://api.anthropic.com/v1",
                        "models": [],
                    },
                ],
            }
        elif p == "/model/presets":
            body = {
                "active": {"id": "deepseek_1", "provider": "deepseek", "provider_name": "DeepSeek（深度求索）", "model": "deepseek-chat", "base_url": ""},
                "items": [
                    {"id": "deepseek_1", "label": "deepseek-chat", "provider": "deepseek", "provider_name": "DeepSeek（深度求索）", "model": "deepseek-chat", "base_url": ""},
                    {"id": "mimo_1", "label": "mimo-v2.6-flash", "provider": "mimo", "provider_name": "小米 MiMo", "model": "mimo-v2.6-flash", "base_url": ""},
                ],
            }
        else:
            if p == "/threads":
                qs = urllib.parse.parse_qs(url.query)
                lim = int(qs.get("limit", ["6"])[0])
                all_threads = [
                    {"thread_id": f"th-smoke-{i}", "title": f"示例会话 {i}", "message_count": i}
                    for i in range(1, 11)
                ]
                body = {"items": [], "threads": all_threads[:lim], "ok": True}
            else:
                body = {"items": [], "threads": [], "ok": True}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body, ensure_ascii=False))
    else:
        route.continue_()

def _launch_browser(pw):
    try:
        return pw.chromium.launch(headless=True)
    except Exception:
        cache_dir = Path.home() / "Library/Caches/ms-playwright"
        if cache_dir.is_dir():
            for cand in sorted(cache_dir.glob("chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell"), reverse=True):
                if cand.is_file():
                    return pw.chromium.launch(headless=True, executable_path=str(cand))
        return pw.chromium.launch(headless=True, channel="chrome")

try:
    with sync_playwright() as pw:
        browser = _launch_browser(pw)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
        page.add_init_script(FAKE_WS_JS)
        page.route("**/*", handle_route)
        page.goto(f"{base_url}/workbench.html?service={urllib.parse.quote(base_url)}&token=smoke", wait_until="domcontentloaded")
        page.wait_for_selector("#messageInput", timeout=5000)

        # 验证首次安装引导弹窗自动弹出、两屏切换正常、关闭后记录不再重复弹出
        page.wait_for_selector("#onboardingDialog.axu-modal-open[open]", timeout=3000)
        assert page.locator("#onboardingStep0").is_visible(), "onboarding step 0 should be visible"
        page.locator("#onboardingNextButton").click()
        assert page.locator("#onboardingStep1").is_visible(), "onboarding step 1 should be visible"
        page.locator("#onboardingNextButton").click()
        assert not page.locator("#onboardingDialog.axu-modal-open[open]").is_visible(), "onboarding should close"

        # 验证项目区标题
        assert page.locator("#sidebarThreadTitle").inner_text().strip() == "项目"

        # 发送任务并走通 工具卡 -> 执行中排队输入 -> 审批 -> 自动衔接执行
        composer = page.locator("#messageInput")
        composer.click()
        composer.fill("执行前端冒烟测试")
        composer.press("Enter")
        page.wait_for_selector("#approvalPanel:not([hidden])", timeout=3000)

        # 验证执行期间输入框保持可用、按钮二合一（空输入显示停止、有输入切回发送、隐藏暂停）
        assert composer.is_enabled(), "messageInput should stay enabled while task is running"
        assert not page.locator("#pauseButton").is_visible(), "pauseButton should stay hidden"
        assert page.locator("#cancelButton").is_visible(), "cancelButton should be visible when busy with empty input"
        assert not page.locator("#sendButton").is_visible(), "sendButton should be hidden when busy with empty input"
        composer.fill("立即插话改方向测试")
        assert page.locator("#sendButton").is_visible(), "sendButton should appear when typing while busy"
        assert not page.locator("#cancelButton").is_visible(), "cancelButton should hide when typing while busy"
        composer.press("Enter")
        assert page.locator("#cancelButton").is_visible(), "cancelButton should return after queuing"
        assert not page.locator("#sendButton").is_visible(), "sendButton should hide after queuing"
        composer.fill("排队执行的后续任务")
        composer.press("Enter")
        page.wait_for_selector("#composerQueue:not([hidden])", timeout=2000)
        assert "立即插话改方向测试" in page.locator("#composerQueue").inner_text()
        assert "排队执行的后续任务" in page.locator("#composerQueue").inner_text()
        page.locator("#composerQueue .composer-queue-item-btn.is-steer").first.click()
        page.wait_for_function("() => document.body.innerText.includes('已登记中途插话') && document.body.innerText.includes('立即插话改方向测试')", timeout=3000)
        msg_box = page.locator("#messages > .message").first.bounding_box()
        comp_box = page.locator(".composer").bounding_box()
        assert msg_box and comp_box, "bounding boxes should exist"
        assert abs(msg_box["x"] - comp_box["x"]) <= 2 and abs(msg_box["width"] - comp_box["width"]) <= 2, (
            f"message and composer width mismatch: msg={msg_box}, composer={comp_box}"
        )
        assert comp_box["height"] <= 92, f"composer too tall: {comp_box}"

        page.locator("#approvalApproveButton, button:has-text('仅允许本次'), button:has-text('允许')").first.click()
        page.wait_for_function("() => document.body.innerText.includes('[未验证提醒]')", timeout=3000)
        page.wait_for_function("() => document.body.innerText.includes('排队任务已完成：排队执行的后续任务')", timeout=3000)
        assert not page.locator("#composerQueue").is_visible(), "queue should be hidden after auto-dispatch"

        # 验证项目下默认显示 6 条会话、不显示目录路径和消息数、点击显示更多可展开剩余会话
        page.wait_for_function("() => document.querySelectorAll('#sidebarThreadList .thread-item').length === 6", timeout=3000)
        assert page.locator("#sidebarProjectPath").count() == 0, "sidebarProjectPath should be removed"
        assert page.locator("#sidebarThreadList .thread-item-meta").count() == 0, "thread message count should not be rendered"
        assert page.locator("#sidebarThreadExpandButton").is_visible(), "expand button should be visible"
        page.locator("#sidebarThreadExpandButton").click()
        page.wait_for_function("() => document.querySelectorAll('#sidebarThreadList .thread-item').length === 10", timeout=3000)

        # 额外冒烟：fetch_web_page 域名级会话放行文案
        page.evaluate("""() => {
          const ws = window.__mockWS;
          if (ws && ws._emit) {
            ws._emit("message", { data: JSON.stringify({ version: 1, type: 'run.start', run_id: 'run-smoke-web', thread_id: 'thread-smoke', sequence: 1 }) });
            ws._emit("message", { data: JSON.stringify({ version: 1, type: 'approval.request', run_id: 'run-smoke-web', call_id: 'call-web-1', name: 'fetch_web_page', risk_level: 'external_read', allow_session: true, args: { url: 'https://docs.python.org/3/' }, sequence: 2 }) });
          }
        }""")
        page.wait_for_selector("#approvalPanel:not([hidden])", timeout=3000)
        btn_text = page.locator("#approvalSessionButton").inner_text().strip()
        assert btn_text == "本会话允许同域名", f"unexpected session button text: {btn_text}"
        page.evaluate("""() => {
          const ws = window.__mockWS;
          if (ws && ws._emit) {
            ws._emit("message", { data: JSON.stringify({ version: 1, type: 'run.cancelled', run_id: 'run-smoke-web', reason: 'smoke cleanup', sequence: 3 }) });
          }
        }""")
        page.wait_for_timeout(80)

        # 打开 Phase 12 交付报告面板并验证模式选择 + 里程碑/笔记
        open_btn = page.locator("#openTaskReportButton")
        if not open_btn.is_enabled():
            raise RuntimeError("openTaskReportButton disabled")
        page.evaluate("document.getElementById('openTaskReportButton').click()")
        page.wait_for_selector("#taskDeliveryModeSelect", state="visible", timeout=5000)
        assert not page.locator("#taskBranchOptions").is_visible(), "branch options should be hidden in worktree mode"
        page.select_option("#taskDeliveryModeSelect", "branch")
        assert page.locator("#taskBranchOptions").is_visible(), "branch options should be visible"
        page.wait_for_timeout(150)
        body_text = page.locator("#taskReportBody").inner_text()
        assert "里程碑进度" in body_text, "milestones section missing"
        assert "结构化任务笔记" in body_text, "notes section missing"
        page.locator("button:has-text('保存任务笔记')").click()
        page.wait_for_timeout(120)
        page.fill("#taskBranchNameInput", "feat/smoke-branch")
        page.fill("#taskCommitMessageInput", "feat: smoke test")
        page.locator("#syncTaskReportButton").click()
        page.wait_for_timeout(150)
        status_text = page.locator("#taskReportStatus").inner_text()
        assert "feat/smoke-branch" in status_text and "abc1234" in status_text, f"unexpected status: {status_text}"
        page.locator("#closeTaskReportDialog").click()

        # 验证统一设置中心：左侧分组导航全部 10 个 Tab 均在右侧切换展示、无外跳箭头
        page.locator("#sidebarSettingsButton").click()
        page.wait_for_selector("#settingsDialog.axu-modal-open[open]", timeout=3000)
        assert page.locator("#settingsDialog .settings-nav-ext-icon").count() == 0, "settings nav should have no external jump icons"
        for tab_id, pane_name in [
            ("#openGeneralSettingsButton", "general"),
            ("#openModelSettingsButton", "model"),
            ("#openServiceSettingsButton", "service"),
            ("#openMemorySettingsButton", "memory"),
            ("#openWorkspaceRulesButton", "workspace"),
            ("#openSkillsSettingsButton", "skills"),
            ("#openMcpSettingsButton", "mcp"),
            ("#openAgentSettingsButton", "agent"),
            ("#openDataSettingsButton", "data"),
            ("#openHistorySettingsButton", "history"),
        ]:
            page.locator(tab_id).click()
            page.wait_for_selector(f'[data-settings-pane="{pane_name}"]:not([hidden])', timeout=2000)
            assert page.locator(tab_id).get_attribute("aria-selected") == "true", f"{tab_id} should be selected"
            assert page.locator("#settingsDialog.axu-modal-open[open]").is_visible(), f"settingsDialog should stay open on {pane_name}"
        page.locator("#openModelSettingsButton").click()
        page.wait_for_function('() => (document.querySelector("#providerList")?.innerText || "").includes("DeepSeek")', timeout=3000)
        # 配置模型页面仅显示已配置厂商，且默认处于折叠状态
        assert page.locator("#providerList .provider-card").count() == 1, "only configured providers should render"
        assert page.locator('#providerList .provider-card[data-expanded="true"]').count() == 0, "configured providers should default to collapsed"
        assert page.locator("#configuredProvidersView").is_visible(), "configuredProvidersView should be visible"
        assert not page.locator("#providerPickerView").is_visible(), "providerPickerView should be hidden initially"
        # 点击「＋ 添加厂商」跳转到独立选择厂商页面，原列表必须隐藏，搜索框高度正常
        page.locator("#openProviderPickerButton").click()
        assert not page.locator("#configuredProvidersView").is_visible(), "configuredProvidersView must hide in picker view"
        assert page.locator("#providerPickerView").is_visible(), "providerPickerView should be visible"
        search_box = page.locator("#providerSearchInput").bounding_box()
        assert search_box and search_box["height"] <= 44, f"search box too tall: {search_box}"
        page.fill("#providerSearchInput", "通义")
        assert page.locator("#providerPickerList .provider-picker-item").count() == 1
        # 点击厂商跳转到独立配置页面，未保存前不加入已配置列表
        page.locator("#providerPickerList .provider-picker-item").first.click()
        assert not page.locator("#providerPickerView").is_visible(), "picker view should hide in editor view"
        assert not page.locator("#configuredProvidersView").is_visible(), "configured view must stay hidden until saved"
        assert page.locator("#providerEditorView").is_visible(), "editor view should be visible"
        # 在独立配置页填写模型并点击保存配置后，才跳回已配置列表，且仍保持折叠
        page.locator("#providerEditorContainer .provider-slot-input").first.fill("qwen-max")
        page.locator("#providerEditorContainer button:has-text('保存配置')").click()
        page.wait_for_selector("#configuredProvidersView:not([hidden])", timeout=3000)
        assert not page.locator("#providerEditorView").is_visible(), "editor view should hide after save"
        assert page.locator("#providerList .provider-card").count() == 2
        assert page.locator('#providerList .provider-card[data-expanded="true"]').count() == 0, "saved provider should stay collapsed"
        # 展开第二个厂商卡片并点击删除厂商，确认从已配置列表中移除
        page.locator("#providerList .provider-card .provider-row-head").nth(1).click()
        page.locator("#providerList .provider-card").nth(1).locator("button:has-text('删除厂商')").click()
        page.wait_for_function('() => document.querySelectorAll("#providerList .provider-card").length === 1', timeout=3000)
        page.locator("#openDataSettingsButton").click()
        page.wait_for_function('() => (document.querySelector("#dataUsageSummary")?.innerText || "").includes("1.00 MB")', timeout=3000)
        page.locator("#openGeneralSettingsButton").click()
        page.locator('button[data-trigger-click="openServiceSettingsButton"]').click()
        page.wait_for_selector('[data-settings-pane="service"]:not([hidden])', timeout=2000)
        page.locator("#openGeneralSettingsButton").click()
        page.locator("#openOnboardingButton").click()
        page.wait_for_selector("#onboardingDialog.axu-modal-open[open]", timeout=2000)
        page.locator("#onboardingSkipButton").click()
        page.locator("#sidebarSettingsButton").click()
        page.wait_for_selector("#settingsDialog.axu-modal-open[open]", timeout=2000)
        page.locator("#openGeneralSettingsButton").click()
        page.select_option("#themeSelect", "dark")
        assert page.evaluate("document.documentElement.dataset.theme") == "dark"
        page.select_option("#themeSelect", "light")
        assert page.evaluate("document.documentElement.dataset.fontSize") == "auto"
        page.set_viewport_size({"width": 1440, "height": 900})
        auto_wide_size = page.evaluate("parseFloat(getComputedStyle(document.body).fontSize)")
        assert auto_wide_size > 14.5, f"expected wider auto font size on 1440px viewport, got {auto_wide_size}"
        page.select_option("#fontSizeSelect", "large")
        assert page.evaluate("document.documentElement.dataset.fontSize") == "large"
        assert page.evaluate("localStorage.getItem('axu-font-size')") == "large"
        large_size = page.evaluate("parseFloat(getComputedStyle(document.body).fontSize)")
        assert large_size > 15.5, f"expected large font size > 15.5px, got {large_size}"
        settings_label_size = page.evaluate("parseFloat(getComputedStyle(document.querySelector('.settings-row-copy strong')).fontSize)")
        assert settings_label_size > 14.0, f"expected settings label to scale with large font, got {settings_label_size}"
        page.keyboard.press("Meta+0")
        assert page.evaluate("document.documentElement.dataset.fontSize") == "auto"
        page.keyboard.press("Meta+=")
        assert page.evaluate("document.documentElement.dataset.fontSize") == "large"
        page.keyboard.press("Meta+-")
        assert page.evaluate("document.documentElement.dataset.fontSize") == "standard"
        page.keyboard.press("Meta+0")
        assert page.evaluate("document.documentElement.dataset.fontSize") == "auto"
        page.locator("#closeSettingsDialog").click()
        # 验证 ⌘N 新建会话快捷键可将当前有消息的会话重置回空态
        page.evaluate("document.querySelector('#messages')?.classList.remove('empty-state')")
        page.keyboard.press("Meta+n")
        assert page.evaluate("document.querySelector('#messages')?.classList.contains('empty-state')"), "Meta+n should trigger new chat"
        # 验证 ⌘K 直达历史会话搜索并聚焦输入框，随后 ⌘, 仍回到「外观与常规」
        page.keyboard.press("Meta+k")
        page.wait_for_selector("#settingsDialog.axu-modal-open[open]", timeout=2000)
        page.wait_for_selector('[data-settings-pane="history"]:not([hidden])', timeout=2000)
        assert page.evaluate("document.activeElement?.id") == "sessionSearchInput", "Meta+k should focus sessionSearchInput"
        page.locator("#closeSettingsDialog").click()
        page.keyboard.press("Meta+,")
        page.wait_for_selector("#settingsDialog.axu-modal-open[open]", timeout=2000)
        page.wait_for_selector('[data-settings-pane="general"]:not([hidden])', timeout=2000)
        page.locator("#closeSettingsDialog").click()
        # 验证输入栏左下角模型切换菜单按厂商分组展示
        page.locator("#modelSwitchButton").click()
        page.wait_for_selector("#modelSwitchMenu:not(.hidden)", timeout=2000)
        assert page.locator("#modelSwitchMenu .model-switch-group-label").count() == 2, "model switch menu should group by provider"
        assert "小米 MiMo" in page.locator("#modelSwitchMenu").inner_text()
        page.locator("#modelSwitchButton").click()

        # 验证「完全允许」会弹出风险提示弹窗，取消保持原模式，确认后持久化并在刷新后保持
        page.locator("#execSettingsButton").click()
        page.locator('#execSettingsMenu [data-exec-mode="allow_all"]').click()
        page.wait_for_selector("#allowAllConfirmDialog.axu-modal-open[open]", timeout=2000)
        page.locator("#cancelAllowAllButton").click()
        assert page.locator("#executionModeSelect").input_value() == "standard", "canceling allow_all should keep previous mode"
        page.locator("#execSettingsButton").click()
        page.locator('#execSettingsMenu [data-exec-mode="allow_all"]').click()
        page.wait_for_selector("#allowAllConfirmDialog.axu-modal-open[open]", timeout=2000)
        page.locator("#confirmAllowAllButton").click()
        assert page.locator("#executionModeSelect").input_value() == "allow_all", "confirming allow_all should apply mode"
        # 验证刷新后持久化的待执行队列可自动恢复（且停在待确认状态，不自动发送）
        page.evaluate("""() => {
          localStorage.setItem("axu-agent.followup-queues.v1", JSON.stringify({
            "__draft__": [{ id: "q-persist-1", instruction: "重启后恢复的排队任务", attachments: [] }]
          }));
        }""")
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector("#execSettingsButton", timeout=5000)
        page.wait_for_timeout(150)
        assert not page.locator("#onboardingDialog.axu-modal-open[open]").is_visible(), "onboarding must not reopen after seen"
        assert page.locator("#executionModeSelect").input_value() == "allow_all", "executionModeSelect should persist across reload"
        page.wait_for_selector("#composerQueue:not([hidden])", timeout=2000)
        assert "重启后恢复的排队任务" in page.locator("#composerQueue").inner_text()
        assert "已暂停自动发送" in page.locator("#composerQueue").inner_text()
        page.locator("#composerQueue button:has-text('清空')").click()
        assert not page.locator("#composerQueue").is_visible(), "clearing restored queue should hide it"
        page.locator("#execSettingsButton").click()
        page.locator('#execSettingsMenu [data-exec-mode="standard"]').click()
        browser.close()
finally:
    httpd.shutdown()

if errors:
    raise SystemExit("\\n".join(errors))
print("前端冒烟测试通过：工作台加载、事件流/审批与 Phase 12 交付面板正常。")
`;

const result = spawnSync(venvPython, ["-c", pyScript], { stdio: "inherit" });
process.exit(result.status ?? 1);
