# M3-3 端到端评测（TASKS：python -m tests.eval.run 输出四指标表格）
#
# 与 M2-4 离线调参（tune.py）的分工：
#   tune.py  = ranker 级、纯离线合成数据，回答"参数怎么调"
#   run.py   = 完整链路（真实高德事实 + LLM provider），回答"系统实际表现如何"
#
# 环境控制（评测确定性）：
#   - LLM_PROVIDER 沿用 .env（当前 mock = 确定性正则抽取 + 模板理由；切 deepseek 可评真实模型）
#   - 天气由 harness 注入（force_weather），否则评测结果随当天真实预报漂移；
#     "none" 同时覆盖"天气服务不可用 → 行程照出"的降级路径
#   - date_start 固定，避免"今天跑和明天跑结果不同"
# 指标（TASKS 点名四项）：事实一致率 / 约束满足率 / 落选解释覆盖率 / P95 延迟

from __future__ import annotations

import asyncio
import json
import math
import time
from datetime import date
from pathlib import Path

from langchain_core.messages import HumanMessage

import app.graph.nodes as nodes
from app.config import settings
from app.graph.build import build_graph
from app.models.brief import PlanningBrief
from app.models.facts import Weather
from tests.eval.audit import audit_plan
from tests.eval.plan_checks import evaluate as eval_constraints

CASES_PATH = Path(__file__).parent / "cases.jsonl"
REPORT_PATH = Path(__file__).resolve().parents[2] / "docs" / "eval.md"


def load_cases() -> list[dict]:
    cases = [json.loads(line) for line in
             CASES_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(cases) == 30, f"评测集应 30 条，实际 {len(cases)}"
    return cases


def make_fake_weather(kind: str | None):
    """kind: 'sunny' | 'rainy' | 'none'（none = 天气不可用，走降级）。"""
    async def fake(adcode, day: date) -> Weather | None:
        if kind == "none":
            return None
        if kind == "rainy":
            return Weather(date=day, day_weather="中雨", night_weather="小雨",
                           day_temp=16, night_temp=10)
        return Weather(date=day, day_weather="晴", night_weather="晴",
                       day_temp=22, night_temp=12)
    return fake


async def run_case(graph, case: dict) -> dict:
    """跑单条 case，返回原始结果（生成与否/违规清单/耗时/抽取校验）。"""
    # 天气注入：替换 nodes 模块里的引用（gather_facts 经此调用）
    nodes.get_weather = make_fake_weather(case.get("force_weather"))

    brief = PlanningBrief(
        date_start=date.fromisoformat(case["date_start"]),
    )
    t0 = time.perf_counter()
    state = await graph.ainvoke({
        "messages": [HumanMessage(content=case["query"])],
        "brief": brief, "candidates": [], "plan": None,
        "memory_hits": [], "stage": "new", "errors": [],
        "gather_meta": {}, "sources": [],
        # 评测只考察行程质量，软性项（出发地/大交通/市内交通）视为已问过，
        # 走兜底值——否则 30 条 case 全部停在追问分支，生成率归零。
        # 2026-11-15 起人数/预算也在必问链上，同样视为"问过没答"：
        # 按默认 1 成人、无预算继续（本评测不验费用口径，费用由 budget 单测覆盖）。
        "asked_extras": ["party", "budget",
                         "origin", "intercity", "transport"],
    })
    elapsed = time.perf_counter() - t0

    plan = state.get("plan")
    out: dict = {"id": case["id"], "query": case["query"],
                 "elapsed": elapsed, "plan": plan,
                 "brief": state["brief"], "errors": state.get("errors", [])}
    if plan is None:
        out["generated"] = False
        return out

    out["generated"] = True
    facts = {p.poi_id: p for p in state["candidates"]}
    out["facts"] = facts
    out["fact_problems"] = audit_plan(plan, facts)
    out["constraint_problems"] = eval_constraints(plan, state["brief"], facts)
    alts = plan.alternates
    out["alt_total"] = len(alts)
    out["alt_explained"] = sum(1 for a in alts if a.reason)

    # 抽取校验：brief 是否符合 case 预期（mock 抽取器能力的回归哨兵）
    exp = case["expects"]
    b = state["brief"]
    mismatch = []
    if b.city != exp.get("city"):
        mismatch.append(f"city={b.city!r}≠{exp.get('city')!r}")
    if b.days != exp.get("days"):
        mismatch.append(f"days={b.days}≠{exp.get('days')}")
    if b.budget != exp.get("budget"):
        mismatch.append(f"budget={b.budget}≠{exp.get('budget')}")
    if (b.party.children if b.party else 0) != exp.get("children", 0):
        mismatch.append(f"children={b.party.children}≠{exp.get('children')}")
    # pace：用户没提时 brief.pace=None 是正确状态（排程器内部才落 normal 兜底），
    # 只有"提到了但抽错"才算异常
    if b.pace not in (None, exp.get("pace", "normal")):
        mismatch.append(f"pace={b.pace}≠{exp.get('pace', 'normal')}")
    got_int = set(b.interests or [])
    if not set(exp.get("interests_min", [])) <= got_int:
        mismatch.append(f"interests缺{sorted(set(exp.get('interests_min', [])) - got_int)}")
    out["extract_mismatch"] = mismatch
    return out


def p95(xs: list[float]) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[math.ceil(0.95 * len(xs)) - 1]


async def main() -> None:
    # 评测隔离：偏好记忆指向独立空库。不隔离的话，recall_memory 会把
    # 开发期间真实运行留下的偏好（如 relaxed）回填进所有 case——
    # 本次首跑实测踩过：29/30 case 被历史偏好改成 pace=relaxed
    import app.store.memory as mem

    eval_db = Path(__file__).resolve().parents[2] / "data" / "eval_memory.db"
    if eval_db.exists():
        eval_db.unlink()
    mem._store = mem.PreferenceStore(str(eval_db))

    cases = load_cases()
    graph = build_graph()
    print(f"provider={settings.LLM_PROVIDER}  cases={len(cases)}  "
          f"天气=受控注入  日期=固定 2026-11-01\n")

    results = []
    for case in cases:
        r = await run_case(graph, case)
        results.append(r)
        flag = "✓" if r["generated"] else "✗"
        n_prob = len(r.get("fact_problems", [])) + len(r.get("constraint_problems", []))
        print(f"  {r['id']} {flag} {r['elapsed']:5.1f}s"
              + (f"  违规{n_prob}" if r["generated"] and n_prob else ""))

    generated = [r for r in results if r["generated"]]
    n_gen = len(generated)
    fact_ok = sum(1 for r in generated if not r["fact_problems"])
    cons_ok = sum(1 for r in generated if not r["constraint_problems"])
    alt_total = sum(r["alt_total"] for r in generated)
    alt_ok = sum(r["alt_explained"] for r in generated)
    lat = [r["elapsed"] for r in results]
    extract_bad = [r["id"] for r in results if r.get("extract_mismatch")]

    # ---- 控制台汇总 ----
    print("\n==== 汇总 ====")
    print(f"行程生成率     {n_gen}/{len(results)}")
    print(f"事实一致率     {fact_ok}/{n_gen}"
          + ("  = 100%" if fact_ok == n_gen and n_gen else ""))
    print(f"约束满足率     {cons_ok}/{n_gen}")
    print(f"落选解释覆盖率 {alt_ok}/{alt_total}"
          if alt_total else "落选解释覆盖率  N/A（无落选项）")
    print(f"延迟           中位 {sorted(lat)[len(lat)//2]:.1f}s / P95 {p95(lat):.1f}s")
    if extract_bad:
        print(f"抽取校验异常   {extract_bad}")

    # ---- docs/eval.md ----
    lines = [
        "# 端到端评测报告（tests/eval/run.py 生成）", "",
        f"- 运行环境：LLM_PROVIDER={settings.LLM_PROVIDER}，"
        f"POI/路径=真实高德，天气=受控注入，date_start 固定 2026-11-01",
        f"- 评测集：`tests/eval/cases.jsonl` 30 条（覆盖无预算/无兴趣/预算紧张/"
        f"暴雨/带2娃/非热门城市/慢节奏）", "",
        "## 汇总指标", "",
        "| 指标 | 结果 |",
        "|---|---|",
        f"| 行程生成率 | {n_gen}/{len(results)} |",
        f"| **事实一致率** | **{fact_ok}/{n_gen}**"
        + (f" = {fact_ok/n_gen:.0%}" if n_gen else "") + " |",
        f"| **约束满足率**（plan 级四维度） | **{cons_ok}/{n_gen}**"
        + (f" = {cons_ok/n_gen:.0%}" if n_gen else "") + " |",
        f"| **落选解释覆盖率** | "
        + (f"{alt_ok}/{alt_total} = {alt_ok/alt_total:.0%}" if alt_total else "N/A")
        + " |",
        f"| **P95 延迟** | {p95(lat):.1f}s（中位 {sorted(lat)[len(lat)//2]:.1f}s） |",
        "",
        "## 逐 case 明细", "",
        "| case | 生成 | 事实违规 | 约束违规 | 落选解释 | 耗时s |",
        "|---|---|---|---|---|---|",
    ]
    for r in results:
        if r["generated"]:
            lines.append(
                f"| {r['id']} | ✓ | {len(r['fact_problems'])} | "
                f"{'+'.join(r['constraint_problems']) or '—'} | "
                f"{r['alt_explained']}/{r['alt_total']} | {r['elapsed']:.1f} |")
        else:
            reason = "；".join(r["errors"])[:60] or "追问分支"
            lines.append(f"| {r['id']} | ✗（{reason}） | — | — | — | {r['elapsed']:.1f} |")

    detail = []
    for r in generated:
        for p in r["fact_problems"]:
            detail.append(f"- [{r['id']}] 事实: {p}")
        for p in r["constraint_problems"]:
            detail.append(f"- [{r['id']}] 约束: {p}")
    if detail:
        lines += ["", "## 违规明细", ""] + detail
    if extract_bad:
        lines += ["", "## 抽取校验异常（mock 抽取器与 case 预期不符）", ""]
        for rid in extract_bad:
            r = next(x for x in results if x["id"] == rid)
            lines.append(f"- {rid}: {'；'.join(r['extract_mismatch'])}")

    REPORT_PATH.parent.mkdir(exist_ok=True)
    REPORT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n报告已写入 {REPORT_PATH}")


if __name__ == "__main__":
    asyncio.run(main())
