# M4-1 消融实验 + 分桶分析
#
# 回答两个问题（run.py 的四个总量指标回答不了）：
#   1. 消融：关掉某一层，指标掉多少 —— 每个设计决策的边际贡献
#   2. 分桶：总量 100% 是否是"平均出来的假象" —— 哪类用例最差
#
# 纪律：消融只关"系统实现"，评测器（plan_checks.py）始终不变。
# 如果连评测器一起关，指标只会变好，那是自欺欺人。
#
# 用法（项目根目录）：
#   venv\Scripts\python -m tests.eval.ablation            # 全量 4 组 × 30 条
#   venv\Scripts\python -m tests.eval.ablation --limit 3  # 冒烟：每组只跑 3 条
#
# 产物：docs/ablation.md

from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter, defaultdict
from pathlib import Path

import app.ablate
from app.config import settings
from app.graph.build import build_graph
from tests.eval.run import load_cases, p95, run_case

OUT_PATH = Path(__file__).resolve().parents[2] / "docs" / "ablation.md"
EVAL_DB = Path(__file__).resolve().parents[2] / "data" / "eval_memory.db"

# (组名, 要关的开关, kid_boost 覆盖值)
GROUPS: list[tuple[str, set[str], float]] = [
    ("baseline（完整链路）", set(), settings.RANK_KID_BOOST),
    ("消融 A：关闭营业时间对齐", {"open_hours"}, settings.RANK_KID_BOOST),
    ("消融 B：关闭预算硬过滤", {"budget_filter"}, settings.RANK_KID_BOOST),
    ("消融 C：关闭亲子加成", set(), 0.0),
]


def isolate_memory() -> None:
    """每组都从空偏好库开始，否则上一组的 remember 会污染下一组。"""
    import app.store.memory as mem

    if EVAL_DB.exists():
        EVAL_DB.unlink()
    mem._store = mem.PreferenceStore(str(EVAL_DB))


def set_kid_boost(v: float) -> None:
    try:
        settings.RANK_KID_BOOST = v
    except Exception:  # pydantic 冻结模型兜底
        object.__setattr__(settings, "RANK_KID_BOOST", v)


def summarize(results: list[dict]) -> dict:
    gen = [r for r in results if r["generated"]]
    n = len(gen)
    fact_ok = sum(1 for r in gen if not r["fact_problems"])
    cons_bad = [r for r in gen if r["constraint_problems"]]
    dims = Counter(p for r in gen for p in r["constraint_problems"])
    alt_total = sum(r["alt_total"] for r in gen)
    alt_ok = sum(r["alt_explained"] for r in gen)
    lat = [r["elapsed"] for r in results]
    return {
        "n_total": len(results), "n_gen": n,
        "fact_rate": fact_ok / n if n else 0.0,
        "cons_rate": (n - len(cons_bad)) / n if n else 0.0,
        "alt_rate": alt_ok / alt_total if alt_total else 1.0,
        "dims": dims,
        "p95": p95(lat),
    }


def bucket_keys(case: dict) -> list[str]:
    """一条 case 会落进多个桶；桶之间不互斥，分开看每个维度。"""
    exp = case["expects"]
    keys = []
    w = case.get("force_weather")
    keys.append({"rainy": "天气·雨天", "sunny": "天气·晴天",
                 None: "天气·不可用", "none": "天气·不可用"}.get(w, "天气·其他"))
    keys.append("预算·有" if exp.get("budget") else "预算·无")
    keys.append("亲子·有" if exp.get("children") else "亲子·无")
    d = exp.get("days") or 1
    keys.append("天数·1天" if d == 1 else ("天数·2-3天" if d <= 3 else "天数·4天+"))
    return keys


def bucket_table(cases: list[dict], results: list[dict]) -> list[tuple[str, dict]]:
    by_key: dict[str, list[dict]] = defaultdict(list)
    rmap = {r["id"]: r for r in results}
    for c in cases:
        r = rmap.get(c["id"])
        if r is None:
            continue
        for k in bucket_keys(c):
            by_key[k].append(r)
    rows = []
    for k in sorted(by_key):
        rows.append((k, summarize(by_key[k])))
    return rows


async def run_group(name: str, ablate: set[str], kid_boost: float,
                    cases: list[dict], limit: int | None,
                    verbose: bool = True) -> tuple[list[dict], list[dict]]:
    app.ablate.ABLATE.clear()
    app.ablate.ABLATE |= ablate
    set_kid_boost(kid_boost)
    isolate_memory()
    graph = build_graph()

    subset = cases[:limit] if limit else cases
    results = []
    for i, c in enumerate(subset, 1):
        r = await run_case(graph, c)
        results.append(r)
        if verbose:
            flag = "✓" if r["generated"] else "✗"
            bad = len(r.get("fact_problems", [])) + len(r.get("constraint_problems", []))
            print(f"   [{i:02d}] {c['id']} {flag} {r['elapsed']:5.1f}s"
                  + (f"  违规{bad}" if bad else "")
                  + ("" if r["generated"] else f"  {r['errors'][:1]}"))

    app.ablate.ABLATE.clear()
    set_kid_boost(GROUPS[0][2])
    return results, subset


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None, help="每组只跑前 N 条（冒烟用）")
    ap.add_argument("--only", default=None, help="只跑组名含该关键词的组（如 baseline）")
    args = ap.parse_args()

    cases = load_cases()
    groups = [g for g in GROUPS if not args.only or args.only in g[0]]
    print(f"provider={settings.LLM_PROVIDER}  cases={len(cases)}  "
          f"消融组={len(groups)}\n")

    rows: list[tuple[str, dict]] = []
    base_results: list[dict] | None = None
    used_cases: list[dict] = []

    for name, ablate, kid in groups:
        print(f"== {name} ==")
        results, used_cases = await run_group(name, ablate, kid, cases, args.limit)
        s = summarize(results)
        rows.append((name, s))
        print(f"   生成 {s['n_gen']}/{s['n_total']}  事实 {s['fact_rate']:.0%}  "
              f"约束 {s['cons_rate']:.0%}  违规维度 {dict(s['dims'])}  "
              f"P95 {s['p95']:.1f}s")
        if base_results is None:
            base_results = results

    # ---- 控制台：相对 baseline 的落差 ----
    base = rows[0][1]
    print("\n==== 消融效应（Δ vs baseline）====")
    for name, s in rows[1:]:
        print(f"{name:<28} 约束 {s['cons_rate'] - base['cons_rate']:+.0%}  "
              f"事实 {s['fact_rate'] - base['fact_rate']:+.0%}  "
              f"落选解释 {s['alt_rate'] - base['alt_rate']:+.0%}")

    # ---- docs/ablation.md ----
    lines = [
        "# 消融实验与分桶分析（tests/eval/ablation.py 生成）",
        "",
        f"- 环境：LLM_PROVIDER={settings.LLM_PROVIDER}，POI/路径=真实高德，天气受控注入",
        f"- 用例：`tests/eval/cases.jsonl` {len(used_cases)} 条"
        + ("（冒烟模式）" if args.limit else ""),
        "- 纪律：只关闭系统实现，评测器（plan_checks.py 四维度）保持不变",
        "",
        "## 一、消融矩阵",
        "",
        "| 组 | 生成率 | 事实一致率 | 约束满足率 | 落选解释 | P95 |",
        "|---|---|---|---|---|---|",
    ]
    for name, s in rows:
        lines.append(
            f"| {name} | {s['n_gen']}/{s['n_total']} | {s['fact_rate']:.0%} | "
            f"{s['cons_rate']:.0%} | {s['alt_rate']:.0%} | {s['p95']:.1f}s |")

    lines += ["", "## 二、消融效应（相对 baseline）", "",
              "| 组 | Δ约束满足率 | 违规维度分布 | 结论 |", "|---|---|---|---|"]
    for name, s in rows[1:]:
        delta = s["cons_rate"] - base["cons_rate"]
        dims = "、".join(f"{k}×{v}" for k, v in s["dims"].most_common()) or "无违规"
        verdict = "该层当前贡献为 0，说明用例集未触达" if delta == 0 else \
                  f"该层挡下 {abs(delta):.0%} 的用例"
        lines.append(f"| {name} | {delta:+.0%} | {dims} | {verdict} |")

    lines += ["", "## 三、分桶分析（baseline 结果按用例属性切片）", "",
              "| 桶 | 用例数 | 生成率 | 事实一致率 | 约束满足率 |",
              "|---|---|---|---|---|"]
    for key, s in bucket_table(used_cases, base_results or []):
        lines.append(f"| {key} | {s['n_total']} | {s['n_gen']}/{s['n_total']} | "
                     f"{s['fact_rate']:.0%} | {s['cons_rate']:.0%} |")

    bt = bucket_table(used_cases, base_results or [])
    lines += ["", "## 四、结论", ""]
    missing = [r["id"] for r in (base_results or []) if not r["generated"]]
    if missing:
        lines.append(f"- baseline 未生成：{', '.join(missing)} —— "
                     f"需单独排查是抽取失败、候选为空还是排程全被过滤。")
    if bt and all(s["cons_rate"] >= 1.0 for _, s in bt):
        lines.append("- 所有桶约束满足率均为 100%：**用例集已饱和**，当前 30 条无法区分模块差异。"
                     "下一步应补更难的边界用例（该拒答的问题、多轮改口），"
                     "否则评测只是在重复验证已知结论。")
    elif bt:
        worst = min(bt, key=lambda kv: kv[1]["cons_rate"])
        lines.append(f"- 约束满足率最低的桶：**{worst[0]}**（{worst[1]['cons_rate']:.0%}，"
                     f"{worst[1]['n_total']} 条）—— 这是下一个要修的场景。")
    for name, s in rows[1:]:
        delta = s["cons_rate"] - base["cons_rate"]
        if delta < 0:
            lines.append(f"- {name}：关闭后约束满足率下降 {abs(delta):.0%}，"
                         f"说明该层在用例集上确实在起作用。")
        else:
            lines.append(f"- {name}：关闭后指标无变化，用例集未覆盖到该层的边界，"
                         f"需要补针对性用例。")

    OUT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n报告已写入 {OUT_PATH}")


if __name__ == "__main__":
    asyncio.run(main())
