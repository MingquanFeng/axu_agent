/**
 * 桌面工作台外观设置（浅/深主题与字体大小自适应/持久化）。
 */

const THEME_STORAGE_KEY = "axu-theme";
const FONT_SIZE_STORAGE_KEY = "axu-font-size";
const VALID_FONT_SIZES = new Set(["auto", "small", "standard", "large", "xlarge"]);
const FONT_SIZE_STEPS = ["small", "standard", "large", "xlarge"];

export function createAppearanceController({ themeSelect, fontSizeSelect } = {}) {
  function applyTheme(theme) {
    const selected = theme === "dark" ? "dark" : "light";
    document.documentElement.dataset.theme = selected;
    if (themeSelect) themeSelect.value = selected;
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.content = selected === "dark" ? "#111a28" : "#f3f5f8";
    if (window.parent !== window) {
      try {
        window.parent.postMessage({ type: "axu-agent.theme-changed", theme: selected }, window.location.origin);
      } catch { /* 忽略跨域通知异常。 */ }
    }
  }

  function applyFontSize(size) {
    const selected = VALID_FONT_SIZES.has(size) ? size : "auto";
    document.documentElement.dataset.fontSize = selected;
    if (fontSizeSelect) fontSizeSelect.value = selected;
  }

  function persistFontSize(size) {
    applyFontSize(size);
    try { localStorage.setItem(FONT_SIZE_STORAGE_KEY, document.documentElement.dataset.fontSize); } catch { /* 本轮仍保留所选字体大小。 */ }
  }

  function stepFontSize(delta) {
    const cur = document.documentElement.dataset.fontSize || "auto";
    let idx = FONT_SIZE_STEPS.indexOf(cur);
    if (idx < 0) {
      idx = window.innerWidth >= 1680 ? 2 : 1;
    }
    const next = FONT_SIZE_STEPS[Math.max(0, Math.min(FONT_SIZE_STEPS.length - 1, idx + delta))];
    persistFontSize(next);
  }

  try { applyTheme(localStorage.getItem(THEME_STORAGE_KEY)); } catch { applyTheme("light"); }
  try { applyFontSize(localStorage.getItem(FONT_SIZE_STORAGE_KEY)); } catch { applyFontSize("auto"); }

  themeSelect?.addEventListener("change", () => {
    applyTheme(themeSelect.value);
    try { localStorage.setItem(THEME_STORAGE_KEY, themeSelect.value); } catch { /* 本轮仍保留所选主题。 */ }
  });
  fontSizeSelect?.addEventListener("change", () => {
    persistFontSize(fontSizeSelect.value);
  });

  return { applyTheme, applyFontSize, persistFontSize, stepFontSize };
}
