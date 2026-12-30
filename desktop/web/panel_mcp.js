/**
 * 设置中心「MCP 服务」面板与 Keychain 密钥管理逻辑。
 */

function parseKvLines(text) {
  const result = {};
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line) continue;
    const eq = line.indexOf("=");
    if (eq <= 0) throw new Error(`格式应为 Key=Value：${line}`);
    result[line.slice(0, eq).trim()] = line.slice(eq + 1).trim();
  }
  return result;
}

export function createMcpPanel({ elements, serviceFetch }) {
  const {
    mcpDialog,
    closeMcpDialogButton,
    mcpStatus,
    mcpList,
    mcpSecretsList,
    newMcpSecretButton,
    mcpSecretForm,
    mcpSecretNameInput,
    mcpSecretValueInput,
    cancelMcpSecretButton,
    newMcpButton,
    mcpForm,
    mcpNameInput,
    mcpTransportInput,
    mcpEnabledInput,
    mcpHttpFields,
    mcpStdioFields,
    mcpUrlInput,
    mcpHeadersInput,
    mcpCommandInput,
    mcpArgsInput,
    mcpEnvInput,
    cancelMcpFormButton,
  } = elements;

  function syncMcpTransportFields() {
    const isStdio = mcpTransportInput.value === "stdio";
    mcpHttpFields.hidden = isStdio;
    mcpStdioFields.hidden = !isStdio;
  }
  mcpTransportInput.addEventListener("change", syncMcpTransportFields);

  function renderMcpList(items) {
    mcpList.innerHTML = "";
    if (!items.length) {
      mcpList.innerHTML = '<div class="memory-empty">暂无已配置的 MCP 服务。</div>';
      return;
    }
    for (const item of items) {
      const card = document.createElement("article");
      card.className = "memory-item";
      const head = document.createElement("div");
      head.className = "memory-item-head";
      const badge = document.createElement("span");
      badge.className = "memory-badge";
      const origin = item.source === "builtin" ? "内置" : "受控配置";
      badge.textContent = `${origin} · ${item.transport} · ${item.enabled ? "已启用" : "已停用"}`;
      const title = document.createElement("span");
      title.className = "memory-item-time";
      title.textContent = item.name;
      head.append(badge, title);

      const body = document.createElement("p");
      body.className = "memory-item-content";
      body.textContent = item.transport === "streamable_http"
        ? `URL：${item.url}`
        : `命令：${item.command} ${(item.args || []).join(" ")}`.trim();

      const meta = document.createElement("div");
      meta.className = "memory-item-meta";
      const tools = (item.cached_tools || []).map((t) => t.name).join("、");
      const probeText = item.last_probe_status === "ok"
        ? `探测成功（工具：${tools || "无"}）`
        : item.last_probe_status === "error"
          ? `探测失败：${item.last_probe_error || "连接异常"}`
          : "尚未探测工具清单";
      meta.textContent = probeText;

      const actions = document.createElement("div");
      actions.className = "memory-item-actions";
      if (item.source !== "builtin") {
        const toggleBtn = document.createElement("button");
        toggleBtn.type = "button";
        toggleBtn.className = "memory-action";
        toggleBtn.textContent = item.enabled ? "停用" : "启用";
        toggleBtn.addEventListener("click", async () => {
          mcpStatus.textContent = "更新中…";
          try {
            const resp = await serviceFetch(`/mcp/servers/${encodeURIComponent(item.name)}`, {
              method: "PUT",
              body: { enabled: !item.enabled },
            });
            const data = await resp.json();
            if (!resp.ok) throw new Error(data.detail || "更新 MCP 失败");
            await loadMcpServers();
          } catch (err) {
            mcpStatus.textContent = err instanceof Error ? err.message : "更新 MCP 失败";
          }
        });

        const probeBtn = document.createElement("button");
        probeBtn.type = "button";
        probeBtn.className = "memory-action";
        probeBtn.textContent = "探测工具";
        probeBtn.addEventListener("click", async () => {
          mcpStatus.textContent = `正在探测 ${item.name}…`;
          try {
            const resp = await serviceFetch(`/mcp/servers/${encodeURIComponent(item.name)}/probe`, {
              method: "POST",
            });
            const data = await resp.json();
            if (!resp.ok) throw new Error(data.detail || "探测失败");
            await loadMcpServers();
          } catch (err) {
            mcpStatus.textContent = err instanceof Error ? err.message : "探测失败";
          }
        });

        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "memory-action danger";
        delBtn.textContent = "删除";
        delBtn.addEventListener("click", async () => {
          mcpStatus.textContent = "删除中…";
          try {
            const resp = await serviceFetch(`/mcp/servers/${encodeURIComponent(item.name)}`, {
              method: "DELETE",
            });
            const data = await resp.json();
            if (!resp.ok) throw new Error(data.detail || "删除 MCP 失败");
            await loadMcpServers();
          } catch (err) {
            mcpStatus.textContent = err instanceof Error ? err.message : "删除 MCP 失败";
          }
        });
        actions.append(toggleBtn, probeBtn, delBtn);
      }

      card.append(head, body, meta, actions);
      mcpList.append(card);
    }
  }

  async function loadMcpServers() {
    mcpStatus.textContent = "加载中…";
    try {
      const resp = await serviceFetch("/mcp/servers");
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || "加载 MCP 服务失败");
      renderMcpList(Array.isArray(data) ? data : []);
      mcpStatus.textContent = `共 ${Array.isArray(data) ? data.length : 0} 项`;
    } catch (err) {
      mcpStatus.textContent = err instanceof Error ? err.message : "加载 MCP 服务失败";
    }
  }

  async function loadMcpSecrets() {
    try {
      const resp = await serviceFetch("/secrets/mcp");
      const data = await resp.json();
      if (!resp.ok) return;
      newMcpSecretButton.disabled = !data.supported;
      const keys = Array.isArray(data.keys) ? data.keys : [];
      mcpSecretsList.replaceChildren();
      if (!data.supported) {
        mcpSecretsList.textContent = "当前系统不支持 macOS Keychain。";
        return;
      }
      if (!keys.length) {
        mcpSecretsList.textContent = "当前尚未在 Keychain 登记 MCP 密钥。";
        return;
      }
      const label = document.createElement("span");
      label.textContent = "已存 Keychain 变量：";
      mcpSecretsList.append(label);
      for (const keyName of keys) {
        const chip = document.createElement("button");
        chip.type = "button";
        chip.className = "memory-action danger";
        chip.style.marginLeft = "6px";
        chip.textContent = `${keyName} ×`;
        chip.title = `从 Keychain 删除 ${keyName}`;
        chip.addEventListener("click", async () => {
          await serviceFetch(`/secrets/mcp/${encodeURIComponent(keyName)}`, { method: "DELETE" });
          await loadMcpSecrets();
        });
        mcpSecretsList.append(chip);
      }
    } catch { /* 忽略 Keychain 列表读取异常，不阻塞服务管理。 */ }
  }

  closeMcpDialogButton?.addEventListener("click", () => mcpDialog?.close());
  newMcpSecretButton.addEventListener("click", () => {
    mcpSecretForm.hidden = !mcpSecretForm.hidden;
    if (!mcpSecretForm.hidden) {
      void loadMcpSecrets();
      mcpSecretNameInput.focus();
    }
  });
  cancelMcpSecretButton.addEventListener("click", () => { mcpSecretForm.hidden = true; });
  mcpSecretForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    mcpStatus.textContent = "正在写入 Keychain…";
    try {
      const resp = await serviceFetch("/secrets/mcp", {
        method: "POST",
        body: { name: mcpSecretNameInput.value.trim(), value: mcpSecretValueInput.value },
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || "写入 Keychain 失败");
      mcpSecretValueInput.value = "";
      mcpSecretNameInput.value = "";
      mcpStatus.textContent = `已存入 Keychain：\${${data.name}}`;
      await loadMcpSecrets();
    } catch (err) {
      mcpStatus.textContent = err instanceof Error ? err.message : "写入 Keychain 失败";
    }
  });
  newMcpButton.addEventListener("click", () => {
    mcpForm.reset();
    syncMcpTransportFields();
    mcpForm.hidden = false;
    mcpNameInput.focus();
  });
  cancelMcpFormButton.addEventListener("click", () => { mcpForm.hidden = true; });
  mcpForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    mcpStatus.textContent = "保存中…";
    try {
      const transport = mcpTransportInput.value;
      const body = {
        name: mcpNameInput.value.trim(),
        transport,
        enabled: mcpEnabledInput.checked,
        url: transport === "streamable_http" ? mcpUrlInput.value.trim() : "",
        headers: transport === "streamable_http" ? parseKvLines(mcpHeadersInput.value) : {},
        command: transport === "stdio" ? mcpCommandInput.value.trim() : "",
        args: transport === "stdio" ? mcpArgsInput.value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean) : [],
        env: transport === "stdio" ? parseKvLines(mcpEnvInput.value) : {},
      };
      const resp = await serviceFetch("/mcp/servers", { method: "POST", body });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || "保存 MCP 服务失败");
      mcpForm.hidden = true;
      await loadMcpServers();
    } catch (err) {
      mcpStatus.textContent = err instanceof Error ? err.message : "保存 MCP 服务失败";
    }
  });

  return { syncMcpTransportFields, loadMcpServers, loadMcpSecrets };
}
