# 把 docs/ 下的评测报告（Markdown 表格）转成 PPT 可直接插入的图
#
# 数据源（不重新跑评测，只解析已有报告）：
#   docs/eval.md     端到端评测（30 条用例 × 四指标 + 逐 case 延迟）
#   docs/ablation.md 消融实验 + 违规维度分布
#   docs/tuning.md   kid_boost 参数扫描
#
# 用法（项目根目录）：
#   venv\Scripts\python -m tests.eval.plots
# 依赖：matplotlib（pip install matplotlib）
# 产物：docs/figs/fig1_ablation.png / fig2_latency.png / fig3_tuning.png

from __future__ import annotations

import math
import re
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
OUT = DOCS / "figs"

BLUE = "#2F6BE0"
ORANGE = "#E8833A"
GRAY = "#9AA7B8"
INK = "#1F2937"
MUTED = "#6B7280"

SHORT = {
    "baseline（完整链路）": "基线\n完整链路",
    "消融 A：关闭营业时间对齐": "消融 A\n关闭营业时间对齐",
    "消融 B：关闭预算硬过滤": "消融 B\n关闭预算硬过滤",
    "消融 C：关闭亲子加成": "消融 C\n关闭亲子加成",
}


def setup_style() -> None:
    """优先用微软雅黑/黑体，找不到就回退默认字体（中文会变方块，打印提示）。"""
    for cand in ("Microsoft YaHei", "SimHei", "Noto Sans CJK SC", "PingFang SC"):
        try:
            font_manager.findfont(cand, fallback_to_default=False)
        except Exception:
            continue
        plt.rcParams["font.sans-serif"] = [cand, "DejaVu Sans"]
        break
    else:
        print("[warn] 未找到中文字体，图中中文可能显示为方块")
    plt.rcParams["axes.unicode_minus"] = False
    plt.rcParams["figure.facecolor"] = "white"
    plt.rcParams["axes.facecolor"] = "white"


def parse_eval() -> tuple[list[dict], dict]:
    """解析 docs/eval.md：逐 case 行 + 汇总指标。"""
    text = (DOCS / "eval.md").read_text(encoding="utf-8")
    cases = []
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 6 and re.fullmatch(r"c\d+", cells[0]):
            try:
                cases.append({
                    "id": cells[0],
                    "generated": cells[1] == "✓",
                    "latency": float(cells[5]),
                })
            except ValueError:
                continue
    m = re.search(r"\| \*\*P95 延迟\*\* \| ([0-9.]+)s（中位 ([0-9.]+)s）", text)
    summary = {"p95": float(m.group(1)), "median": float(m.group(2))} if m else {}
    if len(cases) != 30:
        raise SystemExit(f"docs/eval.md 解析到 {len(cases)} 条 case（应为 30），请检查表格是否被改动")
    return cases, summary


def parse_ablation() -> tuple[list[dict], list[tuple[str, int]]]:
    """解析 docs/ablation.md：消融矩阵 + 违规维度分布。"""
    text = (DOCS / "ablation.md").read_text(encoding="utf-8")
    groups: list[dict] = []
    dims: list[tuple[str, int]] = []
    section = ""
    for line in text.splitlines():
        if line.startswith("## "):
            section = line
            continue
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if "消融矩阵" in section and len(cells) == 6 and "/" in cells[1]:
            groups.append({
                "name": cells[0],
                "cons": float(cells[3].rstrip("%")) / 100,
            })
        elif "消融效应" in section and len(cells) == 4 and "消融" in cells[0]:
            for k, v in re.findall(r"([\u4e00-\u9fa5]+)×(\d+)", cells[2]):
                dims.append((k, int(v)))
    if len(groups) != 4:
        raise SystemExit(f"docs/ablation.md 消融矩阵解析到 {len(groups)} 组（应为 4）")
    return groups, dims


def parse_tuning() -> list[tuple[float, float]]:
    """解析 docs/tuning.md：kid_boost 扫描曲线。"""
    text = (DOCS / "tuning.md").read_text(encoding="utf-8")
    pts: list[tuple[float, float]] = []
    in_scan = False
    for line in text.splitlines():
        if line.startswith("## "):
            in_scan = "kid_boost" in line
            continue
        if in_scan and line.startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) == 2 and re.fullmatch(r"[0-9.]+", cells[0]) and cells[1].endswith("%"):
                pts.append((float(cells[0]), float(cells[1].rstrip("%"))))
    if len(pts) < 4:
        raise SystemExit("docs/tuning.md 未解析到 kid_boost 扫描表")
    return pts


def style_axes(ax, ygrid: bool = True) -> None:
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color("#D1D5DB")
    ax.tick_params(colors=MUTED, labelsize=11)
    if ygrid:
        ax.grid(axis="y", color="#EEF1F5", linewidth=1)
        ax.set_axisbelow(True)


def source(fig, text: str) -> None:
    fig.text(0.985, 0.015, text, ha="right", va="bottom", fontsize=8.5, color="#9CA3AF")


def header(fig, title: str, subtitle: str, title_y: float = 0.965, sub_y: float = 0.89) -> None:
    fig.text(0.065, title_y, title, ha="left", va="top", fontsize=15.5,
             fontweight="bold", color=INK)
    fig.text(0.065, sub_y, subtitle, ha="left", va="top", fontsize=10.5, color=MUTED)


def fig_ablation(groups: list[dict], dims: list[tuple[str, int]]) -> None:
    fig, (ax1, ax2) = plt.subplots(
        1, 2, figsize=(11.5, 5.4), gridspec_kw={"width_ratios": [1.55, 1]})
    fig.subplots_adjust(left=0.065, right=0.985, top=0.775, bottom=0.135, wspace=0.28)
    header(fig, "消融实验：规则层的边际贡献",
           "30 条端到端用例 · LLM=DeepSeek · 只关系统实现，评测器不变")

    # 左：约束满足率
    labels = [SHORT.get(g["name"], g["name"]) for g in groups]
    vals = [round(g["cons"] * 100) for g in groups]
    colors = [BLUE if i == 0 else (ORANGE if v < 100 else GRAY) for i, v in enumerate(vals)]
    bars = ax1.bar(range(len(vals)), vals, width=0.58, color=colors, zorder=3)
    for i, (b, v) in enumerate(zip(bars, vals)):
        ax1.text(b.get_x() + b.get_width() / 2, v + 2, f"{v}%",
                 ha="center", va="bottom", fontsize=13, fontweight="bold", color=INK)
        if i > 0:
            d = v - vals[0]
            tag = "±0%" if d == 0 else f"Δ {d:+d}%"
            ax1.text(b.get_x() + b.get_width() / 2, v / 2, tag, ha="center", va="center",
                     fontsize=10.5, color="white" if abs(d) > 5 else INK,
                     fontweight="bold")
    ax1.set_xticks(range(len(vals)))
    ax1.set_xticklabels(labels, fontsize=10.5, color=INK)
    ax1.set_ylim(0, 118)
    ax1.set_ylabel("约束满足率（%）", fontsize=11, color=INK)
    ax1.set_title("关掉某一层后，约束满足率掉多少", fontsize=13, color=INK, loc="left", pad=10)
    style_axes(ax1)
    ax1.axhline(100, color="#D1D5DB", linewidth=1, linestyle=":", zorder=1)

    # 右：违规维度分布（只统计被削弱的层引发的违规）
    if dims:
        dims_sorted = sorted(dims, key=lambda kv: kv[1])
        names = [k for k, _ in dims_sorted]
        counts = [v for _, v in dims_sorted]
        hb = ax2.barh(range(len(counts)), counts, height=0.5, color=ORANGE, zorder=3)
        for b, c in zip(hb, counts):
            ax2.text(c + 0.25, b.get_y() + b.get_height() / 2, str(c),
                     va="center", ha="left", fontsize=12.5, fontweight="bold", color=ORANGE)
        ax2.set_yticks(range(len(counts)))
        ax2.set_yticklabels(names, fontsize=11.5, color=INK)
        ax2.set_xlim(0, max(counts) + 3)
        ax2.set_xlabel("违规用例数（共 30 条）", fontsize=11, color=INK)
        ax2.set_title("被削弱层引发的违规类型", fontsize=13, color=INK, loc="left", pad=10)
        style_axes(ax2, ygrid=False)
        ax2.grid(axis="x", color="#EEF1F5", linewidth=1)
        ax2.set_axisbelow(True)

    source(fig, "数据来源：docs/ablation.md · tests/eval/ablation.py")
    fig.savefig(OUT / "fig1_ablation.png", dpi=200)
    plt.close(fig)


def fig_latency(cases: list[dict], summary: dict) -> None:
    cases_sorted = sorted(cases, key=lambda c: c["latency"])
    n = len(cases_sorted)
    lats = [c["latency"] for c in cases_sorted]
    ids = [c["id"] for c in cases_sorted]
    median = summary.get("median") or (lats[n // 2] if n % 2 else (lats[n // 2 - 1] + lats[n // 2]) / 2)
    p95 = summary.get("p95") or lats[math.ceil(0.95 * n) - 1]

    fig, ax = plt.subplots(figsize=(11.5, 5.4))
    fig.subplots_adjust(left=0.08, right=0.985, top=0.775, bottom=0.15)
    colors = [ORANGE if v >= p95 else BLUE for v in lats]
    ax.bar(range(n), lats, width=0.72, color=colors, zorder=3)
    ax.axhline(median, color="#374151", linestyle="--", linewidth=1.2, zorder=4)
    ax.axhline(p95, color=ORANGE, linestyle="--", linewidth=1.2, zorder=4)
    ax.text(0.2, median + 1.0, f"中位 {median:.1f}s", ha="left", va="bottom",
            fontsize=10.5, color="#374151", fontweight="bold")
    ax.text(0.2, p95 + 1.0, f"P95 {p95:.1f}s", ha="left", va="bottom",
            fontsize=10.5, color=ORANGE, fontweight="bold")
    ax.annotate(f"最长 {lats[-1]:.1f}s（{ids[-1]}）", xy=(n - 1, lats[-1]),
                xytext=(n - 5.6, lats[-1] + 1.0), fontsize=10.5, color=ORANGE,
                arrowprops=dict(arrowstyle="-", color=ORANGE, linewidth=1.2))
    ax.set_xticks(range(n))
    ax.set_xticklabels(ids, rotation=90, fontsize=8.5, color=MUTED)
    ax.set_ylabel("端到端耗时（秒）", fontsize=11, color=INK)
    ax.set_ylim(0, max(lats) * 1.16)
    style_axes(ax)
    header(fig, "30 条端到端用例的耗时分布（按耗时升序）",
           f"中位 {median:.1f}s · P95 {p95:.1f}s · 最小 {min(lats):.1f}s · 最大 {max(lats):.1f}s"
           "　—— 耗时主要来自高德网络请求 + DeepSeek 两次调用",
           sub_y=0.895)
    source(fig, "数据来源：docs/eval.md · tests/eval/run.py")
    fig.savefig(OUT / "fig2_latency.png", dpi=200)
    plt.close(fig)


def fig_tuning(points: list[tuple[float, float]]) -> None:
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    fig, ax = plt.subplots(figsize=(10.5, 5.2))
    fig.subplots_adjust(left=0.085, right=0.975, top=0.775, bottom=0.16)
    ax.plot(xs, ys, color=BLUE, marker="o", markersize=7, linewidth=2.2, zorder=3)
    for x, y in zip(xs, ys):
        ax.text(x, y + 2.2, f"{y:.0f}%", ha="center", va="bottom", fontsize=10.5,
                color=INK if y < 100 else BLUE, fontweight="bold" if y >= 100 or x == 0 else "normal")
    ax.axhline(100, color="#D1D5DB", linewidth=1, linestyle=":")
    ax.set_xlim(min(xs) - 0.06, max(xs) + 0.06)
    ax.set_ylim(min(ys) - 4, 108)
    ax.set_xticks(xs)
    ax.set_xlabel("kid_boost（亲子类目加成权重）", fontsize=11, color=INK)
    ax.set_ylabel("约束满足率（%）", fontsize=11, color=INK)
    style_axes(ax)
    ax.annotate("0.7 起进入平台期，取 0.7", xy=(0.69, 100.4), xytext=(0.02, 104.8),
                fontsize=10.5, color=BLUE, fontweight="bold", va="center",
                arrowprops=dict(arrowstyle="->", color=BLUE, linewidth=1.3))
    header(fig, "排序权重扫描：kid_boost 从 0 → 0.7，约束满足率 73% → 100%",
           "离线 30 条用例（tests/eval/tune.py）· 其余权重固定为基线")
    source(fig, "数据来源：docs/tuning.md · tests/eval/tune.py")
    fig.savefig(OUT / "fig3_tuning.png", dpi=200)
    plt.close(fig)


def main() -> None:
    setup_style()
    OUT.mkdir(parents=True, exist_ok=True)
    cases, summary = parse_eval()
    groups, dims = parse_ablation()
    scan = parse_tuning()

    fig_ablation(groups, dims)
    fig_latency(cases, summary)
    fig_tuning(scan)
    for p in sorted(OUT.glob("fig*.png")):
        print("已生成", p.relative_to(ROOT))


if __name__ == "__main__":
    main()
