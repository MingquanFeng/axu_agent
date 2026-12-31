"""Phase B：一键初始化演示样本目录（~/Documents/AXU/demo-playground/）。

提供 3 套零准备开箱即用的演示样本：
1. bugfix_demo/：含明确边界缺陷的 Python 模块与 pytest 用例，用于体验定位、Diff、回归与一键回滚；
2. docs_demo/：多份季度复盘 Markdown 文档，用于体验多文档汇总与实时画布渲染；
3. data_demo/：季度区域销售 CSV，用于体验数据分析与可视化洞察。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


DEFAULT_DEMO_ROOT = Path.home() / "Documents" / "AXU" / "demo-playground"


DEMO_FILES: dict[str, str] = {
    "bugfix_demo/calculator.py": '''"""演示项目：简易折扣与阶梯运费计算器（含 1 处边界 Bug）。"""

from __future__ import annotations


def apply_discount(price: float, discount_percent: float) -> float:
    """计算折后价格；折扣范围应为 0~100。"""
    if price < 0:
        raise ValueError("price must be non-negative")
    if not 0 <= discount_percent <= 100:
        raise ValueError("discount_percent must be between 0 and 100")
    # BUG: 误把 discount_percent 当成折扣系数直接相乘，而非减去折扣比例
    return round(price * (discount_percent / 100.0), 2)


def calc_shipping(order_total: float) -> float:
    """满 199 包邮，否则固定 12 元运费。"""
    if order_total < 0:
        raise ValueError("order_total must be non-negative")
    return 0.0 if order_total >= 199.0 else 12.0
''',
    "bugfix_demo/test_calculator.py": '''"""演示项目回归测试：运行 pytest 将暴露 apply_discount 边界缺陷。"""

import pytest
from calculator import apply_discount, calc_shipping


def test_apply_discount_normal():
    assert apply_discount(100.0, 20.0) == 80.0
    assert apply_discount(250.0, 10.0) == 225.0


def test_apply_discount_edges():
    assert apply_discount(100.0, 0.0) == 100.0
    assert apply_discount(100.0, 100.0) == 0.0


def test_apply_discount_invalid():
    with pytest.raises(ValueError):
        apply_discount(-5.0, 10.0)
    with pytest.raises(ValueError):
        apply_discount(100.0, 120.0)


def test_calc_shipping():
    assert calc_shipping(199.0) == 0.0
    assert calc_shipping(198.99) == 12.0
''',
    "docs_demo/q1_growth.md": '''# Q1 增长复盘（2026）

- 新增注册用户：42,800（环比 +18.4%）
- 核心转化漏斗：访问 → 试用 14.2%，试用 → 付费 6.8%
- 关键亮点：推出本地桌面客户端，开发者社区口碑带来 38% 自然流量
- 主要风险：首次启动等待时间偏长（约 4.5s），导致 11% 用户在冷启动阶段流失
''',
    "docs_demo/q2_retention.md": '''# Q2 留存与质量复盘（2026）

- 次月留存率：46.5%（环比 +5.1pp）
- 用户最认可的三大能力：权限分级审批、本地文件安全沙箱、长期记忆
- 高频反馈：希望在修改多文件后能直接看到红绿 Diff 并一键回滚，降低试错心理负担
- 故障记录：上下文超长导致 2 次长会话压缩丢失关键约束，后续已引入 Pinned Constraints
''',
    "docs_demo/q3_infra.md": '''# Q3 工程效能与成本复盘（2026）

- Prompt Prefix Cache 命中率提升至 74.2%，单任务平均 Token 成本下降 31%
- 自动化回归套件覆盖 620+ 用例，安全对抗拦截率保持 100%
- 下季度目标：上线实时成果画布、一键高光剧本与并行多 Agent 编排，向开源社区发布 v1.0
''',
    "data_demo/sales_q1_q4.csv": '''quarter,region,product,revenue_k,orders,refund_rate
Q1,华东,Pro桌面版,320,1280,0.018
Q1,华北,Pro桌面版,215,860,0.022
Q1,华南,Pro桌面版,260,1040,0.019
Q1,华东,团队版,410,164,0.011
Q2,华东,Pro桌面版,385,1540,0.016
Q2,华北,Pro桌面版,248,992,0.020
Q2,华南,Pro桌面版,302,1208,0.017
Q2,华东,团队版,520,208,0.009
Q3,华东,Pro桌面版,440,1760,0.015
Q3,华北,Pro桌面版,290,1160,0.018
Q3,华南,Pro桌面版,355,1420,0.016
Q3,华东,团队版,640,256,0.008
Q4,华东,Pro桌面版,510,2040,0.014
Q4,华北,Pro桌面版,342,1368,0.017
Q4,华南,Pro桌面版,418,1672,0.015
Q4,华东,团队版,790,316,0.007
''',
}


def init_demo_playground(
    root: str | Path | None = None,
    *,
    reset: bool = False,
) -> dict[str, Any]:
    """幂等初始化演示样本目录；reset=True 时将样本恢复初始内容。"""
    base = Path(root).expanduser().resolve() if root is not None else DEFAULT_DEMO_ROOT.resolve()
    base.mkdir(parents=True, exist_ok=True)
    created: list[str] = []
    skipped: list[str] = []
    for rel, content in DEMO_FILES.items():
        target = (base / rel).resolve()
        if not target.is_relative_to(base):
            raise ValueError(f"非法演示样本路径：{rel}")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and not reset:
            skipped.append(rel)
            continue
        target.write_text(content, encoding="utf-8")
        created.append(rel)
    return {
        "root": str(base),
        "files": sorted(DEMO_FILES.keys()),
        "created": created,
        "skipped": skipped,
        "created_count": len(created),
    }
