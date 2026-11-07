"""评测消融开关。

生产路径恒为空集——只有 tests/eval/ablation.py 会往集合里塞名字。
用可变集合而不是布尔配置，是为了让消融脚本一次只关一层、跑完立刻清空。

名字约定（与 ablation.py 的 GROUPS 一一对应）：
    open_hours      排程器的营业时间对齐（scheduler._fit_open_hours）
    budget_filter   ranker 的单点票价日均预算拦截（规则5）
"""

from __future__ import annotations

ABLATE: set[str] = set()


def enabled(name: str) -> bool:
    return name in ABLATE
