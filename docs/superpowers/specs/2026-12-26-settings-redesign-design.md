# 阿序（Axu）设置页面结构重做与间距体系设计

日期：2026-12-26  
范围：`desktop/web/workbench.html`、`desktop/web/workbench.css`、`desktop/web/workbench.js`、`desktop/web/index.html`

---

## 1. 目标与动机

参照三条核心间距设计原则与 `ui-ux-pro-max` 界面规范，重做阿序所有设置页面的信息结构与视觉节奏：

1. **建立 4px 基准间距档位**：全部内边距、外边距与布局间隙统一取 4 的倍数（`4 / 8 / 12 / 16 / 20 / 24 / 32px`），同级同类使用同一档，由外向内逐级减小，彻底清除现有 `3 / 5 / 6 / 7 / 9 / 10 / 11 / 13 / 14 / 18 / 21 / 23px` 等零散数值。
2. **遵循亲密性原则**：先按内容关联分组，再分配间距（组内紧凑、组间疏朗，如左栏组内 `4px` / 组间 `24px`；表单卡片内字段 `12px` / 卡片之间 `24px`）。
3. **核算可见边缘实际总留白**：消除多层容器叠加 padding/margin 与 HTML 内联 `style`，保证弹窗页头、左侧导航、右侧正文、底部操作区到可见边框的留白在浅色和深色主题下完全一致。

### 非目标与反目标

- **非目标**：不改动任何后端 HTTP/WebSocket API、不重写 Tauri IPC 通信协议、不改动聊天主工作台与侧边栏会话布局。
- **反目标**：不破坏现有表单控件 ID 与事件绑定；不使用 emoji 或符号字符（`✦ ◐ ⌘ ◇ ▤ ❖ ⇄ ◷ ⚙`）充当结构图标；不降低深色模式文字对比度或 macOS WKWebView 无障碍树兼容性（继续沿用 `openModalDialog` 非 top-layer 模式）。

---

## 2. 方案对比与决策

- **方案 A（已选定）**：将工作台内的 7 个设置页整合为单个「左侧分组导航 + 右侧内容区」统一设置中心弹窗（`#settingsDialog`），同时将外层 Tauri 弹窗（`#modelDialog`、`#setupCard`、`#desktopSettingsDialog`）与宽幅独立弹窗（`#historyDialog`、`#tasksDialog`、`#directoryDialog`）统一对齐到同一套 4px 间距 Token 与视觉规范。
- **方案 B（未采用）**：保留“设置总入口 → 独立子弹窗”两级跳转结构，仅做间距修补。无法消除频繁切换设置时的关闭/重开割裂感。

---

## 3. 间距体系与可见边缘核算

在 `workbench.css` 与 `index.html` 共同定义 4px 间距 Token：

| Token | 像素值 | 用途层级（由外向内递减） |
| :--- | :--- | :--- |
| `--sp-8` | `32px` | 独立大区块间留白（如大表单分区、空状态上下留白） |
| `--sp-6` | `24px` | 弹窗外层安全边距、左侧导航组间间距、右侧分组卡片间距 |
| `--sp-5` | `20px` | 弹窗页头上下留白、独立表单卡片内边距（宽幅） |
| `--sp-4` | `16px` | 常规设置卡片内边距、工具栏水平内边距、页头标题与正文间隔 |
| `--sp-3` | `12px` | 卡片内表单行间距、列表项卡片内边距与项间距、工具栏控件间距 |
| `--sp-2` | `8px` | 标签与输入框间距、按钮组间距、图标与文字间距 |
| `--sp-1` | `4px` | 标题与副标题间距、同组导航项间距、元信息行间距 |

**可见边缘核算规则**：
- 统一设置中心（`#settingsDialog`）：宽 `min(920px, calc(100vw - 32px))`，高 `min(82vh, 720px)`。
  - 左侧导航栏固定宽 `224px`：四周可见内边距统一 `20px 12px 20px 16px`（导航项自身左右内边距 `12px`，视觉文字左对齐距弹窗边缘 `28px`）。
  - 右侧内容区：页头固定不滚动，内边距 `20px 24px 16px`；正文滚动区内边距 `20px 24px 24px`，底部保留完整 `24px` 留白，避免最后一张卡片贴底。
- 独立弹窗（`#modelDialog`、`#setupCard`、`#historyDialog`、`#tasksDialog`、`#directoryDialog`）：统一采用 `20px 24px 16px` 页头 + `20px 24px 24px` 正文边缘留白，清零 HTML 内联 `style`。

---

## 4. 统一设置中心结构（`#settingsDialog`）

### 4.1 左侧分组导航（亲密性 3 分组 + 16px 统一线性 SVG 图标）

1. **常规与外观**
   - `外观与常规`（内置面板，默认选中）：主题切换（浅色/深色）、当前连接与配置说明
   - `配置模型 ↗`（快捷入口：关闭设置中心并发送 `automation-agent.open-model-settings` 唤起外层 `#modelDialog`）
   - `服务设置 ↗`（快捷入口：关闭设置中心并发送 `automation-agent.open-settings` 唤起外层 `#setupCard`）
2. **工作区与能力**（与上一组间隔 `24px`）
   - `长期记忆`（内置面板，保留 `#memoryScope`、`#memorySearchInput`、`#memoryForm`、`#memoryList` 等全部 ID）
   - `工作区规则`（内置面板，保留 `#workspaceRulesForm` 等全部 ID）
   - `Skills 技能`（内置面板，保留 `#skillInstallForm`、`#skillForm`、`#skillsList` 等全部 ID）
   - `MCP 服务`（内置面板，保留 `#mcpSecretForm`、`#mcpForm`、`#mcpList` 等全部 ID）
3. **运行与数据**（与上一组间隔 `24px`）
   - `Agent 与工具`（内置面板，将原平铺表单拆分为 6 张语义卡片：**执行预算**、**上下文预算**、**启用工具组**、**工具向量混合检索**、**模型单价表**、**通知推送**，卡片间 `24px`，卡片内字段 `12px`，底部操作栏固定/对齐）
   - `数据备份与清理`（内置面板，拆分为 **存储占用** 与 **备份与清理操作** 两张语义卡片）
   - `运行历史 ↗`（快捷入口：切换至宽幅独立 `#historyDialog`，保持现有 `historyDialog.open` 监听与跨处调用零回归）

### 4.2 交互与响应式细节

- **按需加载**：点击左栏某个内置 Tab 时，切换右侧对应 `[data-settings-pane]`，并触发该面板的刷新函数（如 `loadMemories()`、`loadWorkspaceRules()`、`loadSkills()`、`loadMcpServers()`、`loadAgentSettings()`、`loadDataUsage()`），记忆上次选中的 Tab（同一会话内）。
- **无障碍与键盘导航**：左栏使用 `role="tablist"` + `role="tab"` + `aria-selected`，右侧面板使用 `role="tabpanel"`；所有关闭按钮与图标按钮具备 `aria-label` 与清晰 `focus-visible` 焦点环；支持 `Esc` 关闭、`prefers-reduced-motion` 降级动效。
- **窄屏适配**（`<= 720px`）：左栏自动转为顶部可横向滚动的分组标签栏，避免横向挤压或出现水平滚动条。

---

## 5. 外层与独立弹窗对齐

- **`desktop/web/index.html`**：
  - `#modelDialog`（配置模型）：`20px 24px 16px` 页头 + `20px 24px 24px` 主体；厂商卡片间距 `12px`，卡片内字段组 `12px`，标签与输入框 `4px`/`8px`，深浅色主题同步适配（从 `localStorage["axu-theme"]` 或 `postMessage` 同步）。
  - `#setupCard`（服务设置）：统一 `24px` 内边距、表单区与运维操作区/开关区按亲密性分块（组间 `20px`，组内 `8px/12px`），去掉内联 `style`。
  - `#desktopSettingsDialog`：同步 4px 间距档位与 SVG 图标。
- **`desktop/web/workbench.html` & `workbench.css`**：
  - `#historyDialog`、`#tasksDialog`、`#directoryDialog`、`#artifactPreviewDialog`、`#taskReportDialog`：统一页头/正文边缘留白、列表卡片 `12px` 间距、清除内联 `style`。

---

## 6. 验收与回归标准

1. `cd desktop && npm run check` 语法检查全绿。
2. `cd desktop && npm run test:smoke` 端到端冒烟测试全绿（并补充设置中心 Tab 切换验证）。
3. 使用 Playwright 对浅色 + 深色主题下的设置中心（各主要 Tab）与外层配置模型/服务设置页面进行实际渲染与边界/对比度检查。
4. 回归通过后执行 `cd desktop && npm run build` 重建并更新桌面上的 `阿序 · Axu.app`。
