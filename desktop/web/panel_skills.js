/**
 * 设置中心「Skills 技能」面板逻辑。
 */

export function createSkillsPanel({ elements, serviceFetch }) {
  const {
    skillsDialog,
    closeSkillsDialogButton,
    skillsStatus,
    skillsList,
    installSkillButton,
    skillInstallForm,
    skillInstallSourceInput,
    skillInstallIdInput,
    skillInstallUrlInput,
    cancelInstallSkillButton,
    newSkillButton,
    skillForm,
    skillSourceInput,
    skillIdInput,
    skillContentInput,
    skillEnabledInput,
    cancelSkillFormButton,
  } = elements;

  function renderSkillsList(items) {
    skillsList.innerHTML = "";
    if (!items.length) {
      skillsList.innerHTML = '<div class="memory-empty">当前没有已发现的 Skill。</div>';
      return;
    }
    const sourceLabels = { builtin: "内置", user: "用户", workspace: "工作区" };
    for (const item of items) {
      const card = document.createElement("article");
      card.className = "memory-item";
      const head = document.createElement("div");
      head.className = "memory-item-head";
      const badge = document.createElement("span");
      badge.className = "memory-badge";
      badge.textContent = `${sourceLabels[item.source] || item.source} · ${item.enabled ? "已启用" : "已停用"}`;
      const metaId = document.createElement("span");
      metaId.className = "memory-item-time";
      metaId.textContent = item.id;
      head.append(badge, metaId);

      const body = document.createElement("p");
      body.className = "memory-item-content";
      body.textContent = `${item.name}：${item.description}`;

      const meta = document.createElement("div");
      meta.className = "memory-item-meta";
      meta.textContent = item.valid
        ? `路径：${item.path}${item.triggers && item.triggers.length ? ` · 触发词：${item.triggers.join("、")}` : ""}`
        : `校验失败：${item.error || "无效 SKILL.md"}`;

      const actions = document.createElement("div");
      actions.className = "memory-item-actions";
      const toggleBtn = document.createElement("button");
      toggleBtn.type = "button";
      toggleBtn.className = "memory-action";
      toggleBtn.textContent = item.enabled ? "停用" : "启用";
      toggleBtn.disabled = !item.valid && !item.enabled;
      toggleBtn.addEventListener("click", async () => {
        skillsStatus.textContent = "更新中…";
        try {
          const resp = await serviceFetch(`/skills/${encodeURIComponent(item.source)}/${encodeURIComponent(item.id)}`, {
            method: "PUT",
            body: { enabled: !item.enabled },
          });
          const data = await resp.json();
          if (!resp.ok) throw new Error(data.detail || "更新 Skill 失败");
          await loadSkills();
        } catch (err) {
          skillsStatus.textContent = err instanceof Error ? err.message : "更新 Skill 失败";
        }
      });
      actions.append(toggleBtn);

      if (item.source !== "builtin") {
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "memory-action danger";
        delBtn.textContent = "删除";
        delBtn.addEventListener("click", async () => {
          skillsStatus.textContent = "删除中…";
          try {
            const resp = await serviceFetch(`/skills/${encodeURIComponent(item.source)}/${encodeURIComponent(item.id)}`, {
              method: "DELETE",
            });
            const data = await resp.json();
            if (!resp.ok) throw new Error(data.detail || "删除 Skill 失败");
            await loadSkills();
          } catch (err) {
            skillsStatus.textContent = err instanceof Error ? err.message : "删除 Skill 失败";
          }
        });
        actions.append(delBtn);
      }

      card.append(head, body, meta, actions);
      skillsList.append(card);
    }
  }

  async function loadSkills() {
    skillsStatus.textContent = "加载中…";
    try {
      const resp = await serviceFetch("/skills");
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || "加载 Skills 失败");
      renderSkillsList(Array.isArray(data) ? data : []);
      skillsStatus.textContent = `共 ${Array.isArray(data) ? data.length : 0} 项`;
    } catch (err) {
      skillsStatus.textContent = err instanceof Error ? err.message : "加载 Skills 失败";
    }
  }

  closeSkillsDialogButton?.addEventListener("click", () => skillsDialog?.close());
  installSkillButton.addEventListener("click", () => {
    skillForm.hidden = true;
    skillInstallForm.reset();
    skillInstallForm.hidden = false;
    skillInstallIdInput.focus();
  });
  cancelInstallSkillButton.addEventListener("click", () => { skillInstallForm.hidden = true; });
  skillInstallForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    skillsStatus.textContent = "正在安装外部 Skill…";
    try {
      const resp = await serviceFetch("/skills/install", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          source: skillInstallSourceInput.value,
          id: skillInstallIdInput.value.trim(),
          url: skillInstallUrlInput.value.trim(),
        }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.detail || "安装失败");
      skillInstallForm.hidden = true;
      skillsStatus.textContent = `已安装 ${data.id}（默认停用，需手动启用）`;
      await loadSkills();
    } catch (err) {
      skillsStatus.textContent = err instanceof Error ? err.message : "安装失败";
    }
  });
  newSkillButton.addEventListener("click", () => {
    skillInstallForm.hidden = true;
    skillForm.reset();
    skillForm.hidden = false;
    skillIdInput.focus();
  });
  cancelSkillFormButton.addEventListener("click", () => { skillForm.hidden = true; });
  skillForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    skillsStatus.textContent = "保存中…";
    try {
      const resp = await serviceFetch("/skills", {
        method: "POST",
        body: {
          source: skillSourceInput.value,
          id: skillIdInput.value.trim(),
          content: skillContentInput.value,
          enabled: skillEnabledInput.checked,
        },
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || "保存 Skill 失败");
      skillForm.hidden = true;
      await loadSkills();
    } catch (err) {
      skillsStatus.textContent = err instanceof Error ? err.message : "保存 Skill 失败";
    }
  });

  return { loadSkills };
}
