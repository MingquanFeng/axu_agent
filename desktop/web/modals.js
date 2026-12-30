/**
 * 桌面工作台通用弹窗与确认对话框管理。
 *
 * 统一用非 top-layer 的 dialog.show() + 独立遮罩，规避 macOS WKWebView 中
 * showModal() 对多弹窗/flex 弹窗剪枝导致 Accessibility 子树丢失的问题。
 */

let modalBackdropEl = null;
const boundModalDialogs = new WeakSet();

function syncModalBackdropState() {
  const anyOpen = Boolean(document.querySelector("dialog.axu-modal-open[open]"));
  if (modalBackdropEl) modalBackdropEl.hidden = !anyOpen;
  const mainApp = document.querySelector("main.chat-app");
  if (mainApp) mainApp.inert = anyOpen;
}

function ensureModalBackdrop() {
  if (modalBackdropEl) return modalBackdropEl;
  modalBackdropEl = document.createElement("div");
  modalBackdropEl.className = "axu-modal-backdrop";
  modalBackdropEl.hidden = true;
  modalBackdropEl.addEventListener("click", () => {
    const openDialogs = Array.from(document.querySelectorAll("dialog.axu-modal-open[open]"));
    const top = openDialogs[openDialogs.length - 1];
    if (top && typeof top.close === "function") top.close();
  });
  document.body.appendChild(modalBackdropEl);
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    const openDialogs = Array.from(document.querySelectorAll("dialog.axu-modal-open[open]"));
    const top = openDialogs[openDialogs.length - 1];
    if (!top) return;
    event.preventDefault();
    if (typeof top.close === "function") top.close();
    else {
      top.removeAttribute("open");
      top.classList.remove("axu-modal-open");
      syncModalBackdropState();
    }
  });
  return modalBackdropEl;
}

export function openModalDialog(dialog) {
  if (!dialog) return;
  ensureModalBackdrop();
  document.querySelectorAll("dialog.axu-modal-open[open]").forEach((other) => {
    if (other !== dialog) {
      other.classList.remove("axu-modal-open");
      if (typeof other.close === "function") other.close();
      else other.removeAttribute("open");
    }
  });
  if (!boundModalDialogs.has(dialog)) {
    boundModalDialogs.add(dialog);
    dialog.addEventListener("close", () => {
      if (dialog.open) return;
      dialog.classList.remove("axu-modal-open");
      syncModalBackdropState();
    });
  }
  dialog.setAttribute("role", "dialog");
  dialog.removeAttribute("aria-modal");
  dialog.classList.add("axu-modal-open");
  if (!dialog.open) {
    if (typeof dialog.show === "function") dialog.show();
    else dialog.setAttribute("open", "");
  }
  syncModalBackdropState();
  const focusTarget = dialog.querySelector("h2, .settings-close, .memory-close, button, input, textarea, select");
  if (focusTarget instanceof HTMLElement) {
    if (!focusTarget.hasAttribute("tabindex") && focusTarget.tagName === "H2") {
      focusTarget.setAttribute("tabindex", "-1");
    }
    focusTarget.focus({ preventScroll: true });
  }
}

export function switchModalDialog(fromDialog, toDialog) {
  if (fromDialog?.open) {
    fromDialog.classList.remove("axu-modal-open");
    fromDialog.close();
  }
  openModalDialog(toDialog);
}

export function showInAppModal({ title, message, confirmText = "确认", cancelText = "取消", danger = false, isPrompt = false, defaultValue = "" }) {
  return new Promise((resolve) => {
    const dialog = document.createElement("dialog");
    dialog.className = "app-modal-dialog";
    dialog.tabIndex = -1;
    const body = document.createElement("form");
    body.className = "app-modal-body";
    body.method = "dialog";
    const h = document.createElement("h3");
    h.className = "app-modal-title";
    h.textContent = title || (isPrompt ? "输入" : "确认操作");
    const p = document.createElement("p");
    p.className = "app-modal-message";
    p.textContent = message || "";
    body.append(h, p);
    let input = null;
    if (isPrompt) {
      input = document.createElement("input");
      input.type = "text";
      input.className = "app-modal-input";
      input.value = defaultValue;
      body.append(input);
    }
    const actions = document.createElement("div");
    actions.className = "app-modal-actions";
    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.className = "settings-btn";
    cancelBtn.textContent = cancelText;
    const okBtn = document.createElement("button");
    okBtn.type = "submit";
    okBtn.className = `settings-btn ${danger ? "settings-btn-danger" : "settings-btn-primary"}`;
    okBtn.textContent = confirmText;
    actions.append(cancelBtn, okBtn);
    body.append(actions);
    dialog.append(body);
    document.body.append(dialog);

    let settled = false;
    const finish = (val) => {
      if (settled) return;
      settled = true;
      if (dialog.open) dialog.close();
      dialog.remove();
      resolve(val);
    };
    cancelBtn.addEventListener("click", () => finish(isPrompt ? null : false));
    dialog.addEventListener("cancel", (e) => { e.preventDefault(); finish(isPrompt ? null : false); });
    dialog.addEventListener("click", (e) => { if (e.target === dialog) finish(isPrompt ? null : false); });
    body.addEventListener("submit", (e) => {
      e.preventDefault();
      finish(isPrompt ? input.value : true);
    });
    dialog.showModal();
    if (input) { input.focus(); input.select(); } else { dialog.focus(); }
  });
}

export function showConfirmDialog(message, { title = "确认操作", confirmText = "确认", danger = true } = {}) {
  return showInAppModal({ title, message, confirmText, danger, isPrompt: false });
}

export function showPromptDialog(message, defaultValue = "", { title = "重命名", confirmText = "保存" } = {}) {
  return showInAppModal({ title, message, confirmText, danger: false, isPrompt: true, defaultValue });
}
