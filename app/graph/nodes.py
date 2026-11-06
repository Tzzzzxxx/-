# 6 个图节点（设计文档 §3.2）。类型分工：
#   extract_brief/ask_missing/compose → LLM（表达类）
#   gather_facts → 纯代码工具调用（事实类）
#   rank_and_plan → 纯规则（判断类，ranker + scheduler）

from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime, timedelta

from langchain_core.messages import AIMessage

from app.config import settings
from app.graph.prompts import (EXTRACT_BRIEF_SYSTEM, COMPOSE_SYSTEM,
                               EXPLAIN_SYSTEM, INTENT_CLASSIFY_SYSTEM,
                               CHITCHAT_SYSTEM, SEARCH_QUERY_SYSTEM,
                               SEARCH_REPLY_SYSTEM)
from app.llm import LLMError, chat_json
from app.models.brief import PlanningBrief
from app.models.facts import Poi, SourceRef
from app.models.plan import AlternateItem, DayPlan, TripPlan
from app.services.scheduler import schedule_day
from app.tools.amap import geocode, search_poi
from app.tools.weather import get_weather

logger = logging.getLogger(__name__)

# interests → 高德关键词/types 映射（§4.1 关键词策略）
INTEREST_QUERIES: dict[str, tuple[list[str], str | None]] = {
    "亲子": (["博物馆", "科技馆", "动物园", "公园"], "110000|110200"),
    "历史": (["博物馆", "名胜古迹"], None),
    "美食": (["美食街", "小吃", "餐厅"], "050000"),
    "自然": (["公园", "风景区"], None),
    "夜景": (["夜景", "步行街"], None),
    "摄影": (["风景区", "步行街"], None),
    "文化": (["博物馆", "寺庙"], None),
}
DEFAULT_QUERIES = (["景点"], None)


async def extract_brief(state: dict) -> dict:
    """LLM 抽取需求 → 增量合并进 brief。抽取失败降级为空 patch（brief 原样保留）。
    注意：本函数是 async——图运行在事件循环里，同步节点里 asyncio.run 会炸。"""
    user_text = state["messages"][-1].content if state["messages"] else ""
    try:
        patch_raw = await chat_json(EXTRACT_BRIEF_SYSTEM, user_text)
    except LLMError as e:
        logger.warning("[extract] 降级为空 patch: %s", e)
        patch_raw = {}
    patch = _safe_brief(patch_raw)
    _apply_direction_guard(patch, user_text)
    note = _slot_pending_answer(patch, user_text, state.get("messages", []))
    brief = state["brief"].model_copy(deep=True)
    brief.merge(patch)
    out = {"brief": brief}
    if note:
        out["messages"] = [AIMessage(content=note)]
    return out


# "从X出发 / 从X过来 / 我从X来"——X 是出发地，绝不是目的地。
# 2026-10-30 实测：用户答"从哪个城市出发？"→"深圳"，被白名单命中成 city
# 覆盖了已确认的拉萨，后续全链路（怎么到深圳→排深圳行程）集体方向反了。
_ORIGIN_RE = re.compile(r"从([\u4e00-\u9fa5]{2,6}?)(?:市)?\s*(?:出发|过来|过来玩|飞过来|[来过])")


def _apply_direction_guard(patch: PlanningBrief, user_text: str) -> None:
    """确定性方向守卫：用户文本里的"从X出发/从X来"强制 slot 到 origin；
    如果抽取器把 X 当成了 city，撤销覆盖（目的地只能由用户明说"去X/X玩"得出）。"""
    m = _ORIGIN_RE.search(user_text)
    if not m:
        return
    patch.origin = m.group(1)
    if patch.city == m.group(1):
        patch.city = None


_DATE_PHRASE_RE = re.compile(
    r"下周|下个?星期|这周|这个?星期|周[一二三四五六日天]|星期[一二三四五六日天]"
    r"|明天|后天|大后天|\d{1,2}月\d{1,2}[日号]|\d{1,2}[日号]"
    r"|国庆|五一|寒假|暑假|周末")


def _slot_pending_answer(patch: PlanningBrief, user_text: str,
                         messages: list) -> str | None:
    """追问上下文槽位：用户在回答"从哪个城市出发？"时，简短的城市名答案
    应该填 origin 而不是 city。判定依据是上一条 AI 消息问的是什么。
    返回值是需要追加给用户的说明文案（如"票价查不了"的诚实告知），没有则 None。"""
    last_ai = ""
    for m in reversed(messages[:-1]):
        if getattr(m, "type", "") == "ai":
            last_ai = m.content or ""
            break
    if ("从哪个城市" in last_ai or "哪天出发" in last_ai) \
            and _DATE_PHRASE_RE.search(user_text) and "出发" not in user_text:
        # "下周三"是在报日期，不是在报出发地——2026-11-05 实测链 A：
        # 问"从哪个城市"、答"下周三"，模型把它抽成城市再搬成 origin，
        # 后面整条链错位（从没问过日期，出发地还变成了"下周三"）。
        if patch.city and _DATE_PHRASE_RE.search(patch.city):
            patch.city = None
        if patch.origin and _DATE_PHRASE_RE.search(patch.origin):
            patch.origin = None
    # 只对"光秃秃一个城市名"做搬运（"深圳"答"从哪个城市走"）。合并追问后
    # 同一个问句里既有"想去哪个城市"又有"从哪个城市走"，用户答"成都3天…"
    # 时不能再把目的地搬成出发地——2026-11-05 全量测试抓到的回归。
    only_place = (patch.city is not None and patch.days is None
                  and patch.date_start is None and patch.origin is None
                  and patch.intercity is None and patch.transport is None
                  and len(user_text.strip()) <= 8)
    if "从哪个城市" in last_ai and only_place:
        patch.origin = patch.city
        patch.city = None
    if "怎么到" in last_ai and patch.intercity:
        # 用户在答大交通问题时顺带问票价——我们没有票价事实源，诚实告知
        if re.search(r"查|多少[钱块元]|价格", user_text):
            return "票价没有可查的数据源，我不能编数字——需要你在 12306 / 航司 App 看一眼；查到后告诉我数额，我帮你算进预算。"
    return None


def _safe_brief(raw: dict) -> PlanningBrief:
    """LLM 输出不可信：只挑认识的字段构造 BriefPatch，多余的直接丢弃。"""
    from app.models.brief import Party

    allowed = {"city", "date_start", "days", "party", "budget",
               "pace", "interests", "transport", "origin", "intercity",
               "intercity_cost", "must_go", "avoid"}
    data = {k: v for k, v in raw.items() if k in allowed and v is not None}
    if "party" in data:
        # deepseek 会按 prompt 指令返回 {"adults": null, "children": null}——
        # null 值先滤掉；全空/不是 dict 则整个丢弃（拿默认值冒充"用户说过"会污染记忆）
        if isinstance(data["party"], dict):
            party_data = {k: v for k, v in data["party"].items()
                          if k in ("adults", "children", "child_ages") and v is not None}
            if party_data:
                data["party"] = Party(**party_data)
            else:
                data.pop("party")
        else:
            data.pop("party")
    if data.get("days") is not None:
        data["days"] = max(1, min(7, int(data["days"])))  # 现实区间钳制
    if data.get("budget") is not None:
        data["budget"] = float(data["budget"])
    if data.get("intercity_cost") is not None:
        data["intercity_cost"] = float(data["intercity_cost"])
    if data.get("date_start"):
        try:
            data["date_start"] = date.fromisoformat(str(data["date_start"]))
        except ValueError:
            data.pop("date_start")  # 模型猜的非法日期 → 当没说
    return PlanningBrief(**data)


def route_after_extract(state: dict) -> str:
    """条件边：有 critical 缺失 → 追问；齐了 → 采集事实。
    坑：返回值必须是节点名字符串，写错会静默走默认分支。"""
    if state["brief"].missing_critical():
        return "ask_missing"
    # 软性三项（出发地/大交通/市内交通）没说且没问过 → 也追问一轮；
    # 问过就不再缠（用户回"默认"即走兜底），追问次数记录在 asked_extras
    asked = set(state.get("asked_extras") or [])
    # 日期不阻塞（天气链路支持 weather=None）：只在已经要追问时顺带问一次，
    # 不因为它多开一轮。2026-11-05：链 A 的"下周三"没入口，是因为它压根
    # 不在追问链上——现在合并进第 1 组问句里。
    for key in ("origin", "intercity", "transport"):
        if getattr(state["brief"], key) is None and key not in asked:
            return "ask_missing"
    return "gather_facts"


async def recall_memory(state: dict) -> dict:
    """M2-1：取 TOP-K 历史偏好回填 brief——只填本次没说的字段，
    本次明说的需求永远优先（TASKS M2-1 坑提示）。
    记忆是增益不是依赖：存储坏了照常出行程，只记 warning。"""
    from app.store.memory import apply_preferences, get_store

    brief = state["brief"].model_copy(deep=True)
    try:
        prefs = await get_store().top_k()
        hits = await apply_preferences(brief, prefs)
    except Exception as e:  # noqa: BLE001 — 任何存储异常都降级为"无记忆"
        logger.warning("[recall_memory] 偏好存储不可用，按无记忆继续: %s", e)
        return {"memory_hits": []}
    if hits:
        logger.info("[recall_memory] 生效历史偏好: %s", hits)
        # 透明化（M3 修复）：之前只在日志里写回填了什么，用户完全看不到，
        # 曾导致旧测试残留的 relaxed/亲子 偏好悄悄把行程变垃圾还没法排查
        labels = []
        for h in hits:
            val = h.split(":", 1)[1] if ":" in h else h
            labels.append({"relaxed": "节奏轻松", "packed": "行程紧凑"}.get(val, val))
        return {"brief": brief, "memory_hits": hits,
                "messages": [AIMessage(content=f"（参考了你的历史偏好：{'、'.join(labels)}；"
                                       f"本次没提的字段才会用记忆补，明说的需求优先）")]}
    return {"brief": brief, "memory_hits": hits}


async def remember(state: dict) -> dict:
    """M2-1：行程生成成功后，把 brief 里的稳定偏好打分入库。
    plan 为 None（追问/失败）不记——只有真正产出过行程的偏好才算数。"""
    from app.store.memory import get_store, tags_from_brief

    if state.get("plan") is None:
        return {}
    tags = tags_from_brief(state["brief"])
    if not tags:
        return {}
    try:
        await get_store().record_hits(tags)
    except Exception as e:  # noqa: BLE001 — 写失败不影响本次结果
        logger.warning("[remember] 偏好入库失败: %s", e)
    return {}


# ---- 统一意图分类（2026-10-30 用户要求）----
# 寒暄/身份提问走启发式（零成本、零误判，不值得一次 LLM 调用）
_GREETING_RE = re.compile(r"^(你好|您好|哈喽|嗨|hello|hi|在吗|早上好|晚上好)[~！!。～.,，\s]*$", re.I)
_IDENTITY_RE = re.compile(
    r"你(是|叫)(个?)(什么|啥).{0,4}(模型|ai|机器人|谁|助手)|你是谁"
    r"|你能.{0,2}(干|做)什么|你会什么|介绍(一下)?你自己", re.I)

# 2026-10-30 实测："详细介绍下鼓浪屿，位置/以什么出名/游玩攻略"——鼓浪屿明明在
# 行程里，deepseek 却分类成 ask 走 explain；explain 只有行程 JSON 的字段，
# 没有位置/背景/玩法，LLM 一写就撞数字审计 → 降级成全程概述模板（答非所问）。
# 这类"要地点介绍资料"的问题无论地点在不在行程里都该现查——行程 JSON 里
# 根本没有这些数据。守卫在 LLM 分类之前，不信任分类器的措辞判断。
_SEARCH_ASK_RE = re.compile(
    r"详细介绍|以什么出名|为什么出名|游玩攻略|旅游攻略|怎么玩|好玩吗|值得去吗"
    r"|位置在哪|在哪里|在哪个位置|有什么好玩")
# 带这些词是在提"规划需求"（天数/人数/预算），不是查资料 → 交给 LLM 分类
_PLANNING_HINT_RE = re.compile(
    r"\d+\s*天|[一二两三四五六七]天|预算|大人|孩子|带娃|亲子|出发|人均")
# 问的是行程结构本身（第几天/概览/为什么这么排）→ 仍走 explain
_ITIN_RE = re.compile(r"行程|计划|安排|第.{1,3}天|概览|天数")

# ---- 指代消解（2026-11-05 实测）----
# 用户问过"计划内的第三个地点"后接着说"他有多少年历史了"。这句话里没有地点名，
# 而 classify_intent / explain / search_reply 三个节点都只读 messages[-1]，
# 于是同时失去先行词：分类器只能瞎猜，讲解员不知道讲谁，最致命的是 search_reply
# 抽不出关键词 → 回落成 ["景点"] + brief.city → 查回评分最高的鼓浪屿，
# 再被数字审计"合法地"背出来（审计保证"说的都对"，保证不了"说的是对的东西"）。
# 解法是确定性消解：先行词只能来自事实层已采到的地名，不花 LLM 调用。
_PRONOUN_RE = re.compile(r"他|她|它")
_DEICTIC_RE = re.compile(r"这个|那个|这里|那里|这儿|那儿|上面说的|刚才")
# 有了明确的先行词之后，还要判断"这句话在问什么"——问资料类就直接现查
_FACT_SEEK_RE = re.compile(
    r"多少年|几年|历史|建于|哪一年|什么时候建|门票|票价|多少钱"
    r"|多大|多高|多长|几点|营业时间|开放时间|地址|在哪")


def _needs_reference_resolution(text: str, names: list[str],
                                city: str | None) -> bool:
    """这句话是不是"只有代词、没有先行词"。三个排除条件都是为了不误伤：
    已经点名（说了地点全名/简称）、已经说了城市、问的是行程结构（"这个行程"）。"""
    if not text:
        return False
    if not (_PRONOUN_RE.search(text) or _DEICTIC_RE.search(text)):
        return False
    if any(n and _mentions(n, text) for n in names):
        return False
    if city and city in text:
        return False
    if _ITIN_RE.search(text):
        return False
    return True


def _focus_entity(messages: list, facts: dict) -> str | None:
    """取最近一条 AI 消息里的注意力焦点：第一个出现的地点名。
    只看最近一条——上一条没提具体地点（比如在问"玩几天"）就说明焦点不明，
    继续往前翻会翻出早已过期的主题。"""
    for m in reversed(messages[:-1]):
        if getattr(m, "type", "") != "ai":
            continue
        content = m.content or ""
        hit = min(((content.find(p.name), p.name) for p in facts.values()
                   if p.name and p.name in content), default=None)
        return hit[1] if hit else None
    return None


def resolve_reference(state: dict) -> dict:
    """把"他/这个/刚才那个"补上先行词，写回 resolved_question。
    不改 messages（用户原话必须原样留档），只给下游节点一个自包含的问题版本。"""
    text = state["messages"][-1].content if state["messages"] else ""
    facts = {p.poi_id: p for p in state.get("candidates") or []}
    city = getattr(state.get("brief"), "city", None)
    if not facts or not _needs_reference_resolution(
            text, [p.name for p in facts.values()], city):
        return {"resolved_question": text, "resolved_reference": None}
    focus = _focus_entity(state["messages"], facts)
    if not focus:
        return {"resolved_question": text, "resolved_reference": None}
    return {"resolved_question": f"{text}（指：{focus}）",
            "resolved_reference": focus}


async def classify_intent(state: dict) -> dict:
    """入口统一意图分类：modify / ask / new_trip / chitchat。
    LLM 分类失败或 mock 模式拿不到结果 → 确定性启发式兜底，
    绝不让分类层挂掉时丢消息。产出供 route_after_classify 分流。"""
    text = (state.get("resolved_question")
            or (state["messages"][-1].content if state["messages"] else ""))
    has_plan = state.get("plan") is not None

    if _GREETING_RE.fullmatch(text.strip()) or _IDENTITY_RE.search(text):
        return {"intent": "chitchat"}
    # 确定性守卫：要地点介绍资料（详细介绍/出名/攻略/怎么玩）→ 现查现答。
    # 规划需求（带天数/预算）和行程结构问题不拦，交给 LLM 分类。
    if (_SEARCH_ASK_RE.search(text) and not _PLANNING_HINT_RE.search(text)
            and not _ITIN_RE.search(text)):
        return {"intent": "search_ask"}
    # 代词被消解出实体 + 在问资料（历史/门票/几点开门）→ 现查。
    # 只对"发生过消解"的消息生效，普通消息一条都不受影响（零回归面）。
    if state.get("resolved_reference") and _FACT_SEEK_RE.search(text):
        return {"intent": "search_ask"}
    try:
        raw = await chat_json(INTENT_CLASSIFY_SYSTEM,
                              f"{'已有行程' if has_plan else '还没有行程'}\n用户消息：{text}")
        intent = raw.get("intent")
    except LLMError as e:
        logger.warning("[intent] LLM 分类失败，走启发式: %s", e)
        intent = None
    if intent not in ("modify", "ask", "new_trip", "chitchat", "search_ask"):
        if has_plan and _looks_like_question(text):
            intent = "ask"
        elif _looks_like_replan(text):
            intent = "new_trip"
        else:
            intent = "modify" if has_plan else "new_trip"
    return {"intent": intent}


def route_after_classify(state: dict) -> str:
    """意图 → 节点。search_ask 是查计划外信息（不依赖行程存在）；
    无行程时 modify/ask 都当新需求处理（explain/patch 需要行程）。"""
    intent = state.get("intent")
    if intent == "chitchat":
        return "chitchat_reply"
    if intent == "search_ask":
        return "search_reply"
    if state.get("plan") is not None:
        return {"ask": "explain", "new_trip": "extract_brief"}.get(intent, "patch_plan")
    return "extract_brief"


async def chitchat_reply(state: dict) -> dict:
    """寒暄/身份提问：全图唯一不约束事实的节点——没有行程上下文，
    不产数字就没有幻觉面。回应完把会话放回可继续规划的状态。"""
    text = state["messages"][-1].content if state["messages"] else ""
    try:
        raw = await chat_json(CHITCHAT_SYSTEM, text)
        reply = raw.get("reply")
        if not isinstance(reply, str) or not reply.strip():
            raise LLMError("chitchat 回复为空")
    except LLMError as e:
        logger.warning("[chitchat] 降级为固定文案: %s", e)
        reply = ("我是行程规划助手，直接说需求就行——比如「西安3天带6岁孩子，预算3000」。"
                 "行程生成后可以改（「第二天去掉XX」），也可以问我行程细节。")
    has_plan = state.get("plan") is not None
    return {"messages": [AIMessage(content=reply)],
            "stage": "done" if has_plan else "new"}


def _looks_like_replan(text: str) -> bool:
    """增量修改失败时判断是不是"重开/重新规划"意图。
    启发式：明确的重开词，或消息里带城市名（说明用户在讲新需求而非改行程）。"""
    from app.llm import _CITIES

    if re.search(r"重新规划|重新来|重开|重来|换(个|一个|座)[城地]|不对|搞错|错了", text):
        return True
    return any(c in text for c in _CITIES)


def route_after_patch(state: dict) -> str:
    """patch_plan 后的三向条件边：重规划 → 回 extract；讲解类问题 → explain；
    正常修改 → compose 重写理由。"""
    if state.get("replan"):
        return "extract_brief"
    return "explain" if state.get("explain") else "compose"


def _looks_like_question(text: str) -> bool:
    """讲解/咨询类问题（"介绍一下每个地点""为什么选这里"）——既不是修改
    也不是重开，走 explain 通道而不是回"没听懂"。"""
    return bool(re.search(
        r"介绍|讲讲|说说|为什么|怎么[么样样]|值得|好玩|推荐|哪些|是什么|啥样", text))


async def explain(state: dict) -> dict:
    """讲解节点：LLM 按天介绍行程里的地点，只准用事实字段。
    输出过数字审计（intro 里出现的数字必须都在行程 JSON 里出现过），
    失败/越权 → 事实模板兜底。2026-10-30 实测："帮我介绍一下计划里的
    每一个地点"落进修改分支被回"没听懂"——系统缺一个咨询入口。"""
    plan: TripPlan | None = state.get("plan")
    if plan is None:
        return {"messages": [AIMessage(content="还没有行程可介绍，先生成一份吧")],
                "stage": "done"}
    facts = {p.poi_id: p for p in state["candidates"]}
    view = _readonly_view(plan, facts)
    # 把用户原话传给模型——"介绍一下下一个地点"和"整体讲讲"的回答范围完全不同
    question = (state.get("resolved_question")
                or (state["messages"][-1].content if state["messages"]
                    else "介绍一下这个行程"))
    try:
        raw = await chat_json(EXPLAIN_SYSTEM, f"用户问题：{question}\n\n行程JSON：{view}")
        intro = raw.get("intro")
        if not isinstance(intro, str) or not intro.strip():
            raise LLMError("explain 输出为空")
        intro, dropped = _audit_text(intro, view)
        if dropped:
            logger.info("[explain] 审计裁掉 %d 句不可溯源数字，保留其余", dropped)
        if len(intro) < 30:
            raise LLMError("explain 裁剪后有效内容不足，改走模板")
    except LLMError as e:
        logger.warning("[explain] 降级为模板介绍: %s", e)
        intro = _template_intro(plan, facts, question)
    return {"messages": [AIMessage(content=intro)], "stage": "done"}


_NUM_RE = re.compile(r"\d+(?:\.\d+)?")

# 句子边界：中文句号/感叹/问号/分号 + 换行（英文标点防模型混输出）
_SENT_SPLIT_RE = re.compile(r"(?<=[。！？；!?;\n])")


def _num_key(tok: str) -> str:
    """数字归一化：08 == 8，4.90 == 4.9，00 == 0。
    2026-11-05 实测：事实里写 08:30，模型写 8:30 就被判"编造"，整段介绍作废——
    这是格式差异，不是事实差异。"""
    try:
        return f"{float(tok):g}"
    except ValueError:
        return tok


def _num_keys(text: str) -> set[str]:
    return {_num_key(t) for t in _NUM_RE.findall(text)}


def _numbers_in_facts(text: str, view: str) -> bool:
    """数字审计（布尔版）：text 里每个数字都必须能在 view 里找到（归一化后）。
    view 本身就是事实全集（评分/人均/时间/花费都在里面），比逐字段比对更稳。"""
    return _num_keys(text) <= _num_keys(view)


def _audit_text(text: str, view: str) -> tuple[str, int]:
    """逐句审计：只删掉含"不可溯源数字"的句子，保留其余。

    2026-11-05 实测的问题：原先整段否决，模型每次写好一点就被打回，
    最终只剩抄字段的列表。介绍类回答的信息量恰恰在非数字句子上
    （在哪、为什么出名、怎么玩），一个字不合规就全丢太粗暴。
    返回 (裁剪后的文本, 被删句子数)；裁完太短由调用方决定是否整体兜底。
    """
    allowed = _num_keys(view)
    kept: list[str] = []
    dropped = 0
    for sent in _SENT_SPLIT_RE.split(text):
        if not sent.strip():
            continue
        if _num_keys(sent) <= allowed:
            kept.append(sent)
        else:
            dropped += 1
    return "".join(kept).strip(), dropped


def _hm(t) -> str:
    """time → HH:MM（strftime 顺手去掉秒：原先 f"{b.start}" 会输出 09:00:00）。"""
    return t.strftime("%H:%M")


def _slot(hour: int) -> str:
    if hour < 8:
        return "早上"
    if hour < 12:
        return "上午"
    if hour < 14:
        return "中午"
    if hour < 18:
        return "下午"
    return "晚上"


def _template_intro(plan: TripPlan, facts: dict[str, Poi], question: str = "") -> str:
    """讲解兜底：只拼事实字段 + 已审计过的 reason，天然过审计。

    2026-11-05 实测：兜底文案长成"第1天 09:00-11:00 A（4.7分）；第1天
    11:48-12:48 B"，等于把行程卡念一遍——用户要的是"这是什么、为什么
    这么排"。改成按天 + 时段 + 推荐理由的口语概述；点名某地时只讲那个点。
    """
    named = [p for p in facts.values()
             if question and _mentions(p.name, question)]
    if named:
        lines = []
        for p in named:
            hit = None
            for i, d in enumerate(plan.days, 1):
                for b in d.blocks:
                    if b.poi_id == p.poi_id:
                        hit = (i, b)
            if hit is None:
                lines.append(f"{p.name}不在这次的行程里。")
                continue
            i, b = hit
            score = f"评分{p.rating}分" if p.rating is not None else ""
            why = f"选它的理由是：{b.reason}" if b.reason else ""
            lines.append(f"{p.name}排在第{i}天 {_hm(b.start)}-{_hm(b.end)}"
                         f"（{_slot(b.start.hour)}），{score}。{why}")
        return (f"{'；'.join(lines)}。营业时间、人均和位置看右侧行程卡。"
                "想要更细的来历和玩法，我可以现查一下。")

    lines = []
    for i, d in enumerate(plan.days, 1):
        items = []
        for b in d.blocks:
            p = facts.get(b.poi_id)
            if p is None:
                continue
            bit = f"{_slot(b.start.hour)}{p.name}"
            if p.rating is not None:
                bit += f"（{p.rating}分）"
            if b.reason:
                bit += f"，{b.reason}"
            items.append(bit)
        if items:
            lines.append(f"第{i}天：{'；'.join(items)}")
    body = "；".join(lines) if lines else "暂无可介绍的安排"
    return f"{body}。完整时段和营业信息看右侧行程卡。"


# 问题里出现这些词不代表在点名某个地点
_MENTION_STOP = {"介绍", "详细", "一下", "行程", "计划", "地点", "安排",
                 "推荐", "每个", "哪些", "什么", "怎么", "为什么", "出名",
                 "攻略", "位置", "好玩", "讲讲", "说说", "景点"}


def _mentions(name: str, question: str) -> bool:
    """简称匹配：问题与地点名共享 ≥2 字片段即算点名（"鼓浪屿" ⊂
    "鼓浪屿风景名胜区"；"详细介绍下鼓浪屿"里"下"字会把整段黏成一个词，
    所以从地点名取片段去问题里找，从长到短，命中即 True）。"""
    n = len(name)
    frags = sorted({name[i:j] for i in range(n - 1)
                    for j in range(i + 2, n + 1)} - _MENTION_STOP,
                   key=len, reverse=True)
    return any(f in question for f in frags)


async def search_reply(state: dict) -> dict:
    """查询介绍节点（第五意图 search_ask）："厦门最热门的景点""你自己查了再介绍"
    ——行程外信息。纪律与 explain 一致：高德现查事实 → LLM 只准用搜索结果组稿
    → 数字审计，编数字即降级为事实列表。2026-10-30 实测：这类消息此前被分进
    ask，explain 只能讲行程内的点，用户要查计划外的就答偏。"""
    question = state.get("resolved_question") or (
        state["messages"][-1].content if state["messages"] else "")

    # 1) 抽查询：城市 + 高德关键词（一次 LLM 调用）
    try:
        q = await chat_json(SEARCH_QUERY_SYSTEM, question)
        city = q.get("city") or state["brief"].city
        keywords = q.get("keywords") or []
    except LLMError as e:
        logger.warning("[search_reply] 查询抽取降级: %s", e)
        city, keywords = state["brief"].city, []
    if not city:
        return {"messages": [AIMessage(content="查哪个城市的？说了城市我马上去查。")],
                "stage": "done"}
    if not keywords:
        keywords = ["景点"]

    # 2) 高德现查事实——唯一事实源，查不到就直说，绝不编
    try:
        pois = await search_poi(city, keywords, limit=12)
    except Exception as e:
        logger.warning("[search_reply] 高德搜索失败: %s", e)
        pois = []
    if not pois:
        return {"messages": [AIMessage(
                    content=f"{city}没查到相关结果，换个说法试试（比如\"博物馆\"\"夜景\"）。")],
                "stage": "done"}

    # 3) 只喂事实字段；评分高的排前面，帮模型聚焦
    import json as _json
    ranked = sorted(pois, key=lambda p: (p.rating or 0), reverse=True)[:8]
    view = _json.dumps({"city": city, "results": [
        {"name": p.name, "type": p.category, "rating": p.rating,
         "price_avg": p.price_avg, "address": p.address or None,
         "hours": p.open_hours}
        for p in ranked], "query": question}, ensure_ascii=False)

    # 4) LLM 组稿 + 逐句审计：只有含"搜不到的数字"的句子被删，其余保留
    try:
        raw = await chat_json(SEARCH_REPLY_SYSTEM, f"用户问题：{question}\n\n搜索结果：{view}")
        intro = raw.get("intro")
        if not isinstance(intro, str) or not intro.strip():
            raise LLMError("search_reply 输出为空")
        intro, dropped = _audit_text(intro, view)
        if dropped:
            logger.info("[search_reply] 审计裁掉 %d 句不可溯源数字，保留其余", dropped)
        if len(intro) < 30:
            raise LLMError("search_reply 裁剪后有效内容不足，改走事实列表")
    except LLMError as e:
        logger.warning("[search_reply] 降级为事实列表: %s", e)
        intro = _poi_list_text(city, ranked)
    # 带出本轮查到的地点图：前端在回答气泡下挂图片条，纯展示，不动文案
    photos = [{"id": p.poi_id, "name": p.name, "url": p.photo_url}
              for p in ranked if p.photo_url]
    return {"messages": [AIMessage(content=intro)], "stage": "done",
            "poi_photos": photos}


def _poi_list_text(city: str, pois: list[Poi], limit: int = 5) -> str:
    """search_reply 兜底：比"（4.9分）"多给类型/地址/营业时间，至少能当决策依据。
    仍然是纯事实拼装，零编造。"""
    lines = []
    for p in pois[:limit]:
        bits = [p.category or "地点"]
        if p.rating is not None:
            bits.append(f"{p.rating}分")
        if p.price_avg:
            bits.append(f"人均¥{p.price_avg:.0f}")
        if p.address:
            bits.append(p.address)
        lines.append(f"{p.name}（{'·'.join(bits)}）")
    if not lines:
        return f"{city}没查到相关结果，换个说法试试。"
    return (f"在{city}查到这些（按评分排序）：{'；'.join(lines)}。"
            "想细讲哪一个，说名字我再查。")


async def patch_plan(state: dict) -> dict:
    """M2-2 增量修改（§5.4）：规则分类 + 结构化 patch，不重新生成整份 plan。
    budget_down 是唯一全量重排的 op——改 brief 后重跑 rank_and_plan，版本 +1。
    被清空 reason 的 block 由后续 compose 节点重写（其余 reason 原样沿用）。"""
    from app.services.patcher import PatchError, apply_patch, classify_patch

    plan: TripPlan | None = state.get("plan")
    text = state["messages"][-1].content if state["messages"] else ""
    facts = {p.poi_id: p for p in state["candidates"]}

    if plan is None:
        return {"messages": [AIMessage(content="还没有可修改的行程，先生成一份吧")],
                "stage": "done"}
    try:
        op = await classify_patch(text, facts)
    except PatchError as e:
        if _looks_like_replan(text):
            # 2026-10-30 实测："我是从深圳出发去拉萨，你搞错了"落在增量分支被
            # 回"没听懂"。patch 分类器只认结构化指令，整段新需求该走重规划
            return {"replan": True, "stage": "new",
                    "messages": [AIMessage(content="好，按新需求重新规划。")]}
        if _looks_like_question(text):
            # 2026-10-30 实测："帮我介绍一下计划里的每一个地点"也被回"没听懂"
            # ——咨询类问题走 explain 通道
            return {"explain": True, "stage": "done"}
        # PatchError 自带"没听懂…试试…"完整文案，别再包一层（曾经双重前缀）
        return {"messages": [AIMessage(content=str(e))], "stage": "done"}

    if op.op == "budget_down":
        # §5.4：降/改预算影响全局打分与预算过滤 → 全量重排（唯一要全量的）
        if not op.budget or op.budget <= 0:
            return {"messages": [AIMessage(content="预算请给一个正数（元）")],
                    "stage": "done"}
        brief = state["brief"].model_copy(deep=True)
        brief.budget = float(op.budget)
        replan = await rank_and_plan({**state, "brief": brief})
        new_plan: TripPlan | None = replan.get("plan")
        if new_plan is None:
            return {"plan": None, "brief": brief,
                    "errors": list(state.get("errors", [])) + replan.get("errors", []),
                    "stage": "done"}
        new_plan.version = plan.version + 1  # 全量重排也是一次版本演进
        return {"plan": new_plan, "brief": brief, "stage": "modify"}

    try:
        new_plan = await apply_patch(plan, op, facts)
    except PatchError as e:
        return {"messages": [AIMessage(content=f"改不了：{e}")], "stage": "done"}
    return {"plan": new_plan, "stage": "modify",
            "messages": [AIMessage(
                content=f"已修改，现在是 v{new_plan.version}。其余天没动。")]}


def ask_missing(state: dict) -> dict:
    """追问：把还缺的槽位**合并成 1-2 句问完**，不再一轮一个。

    2026-11-05 用户实测链 A：`我想去厦门玩 → 3天 → 下周三 → 高铁500` 被拆成
    四轮，而且 date_start 根本不在追问链上（模板写了但不可达），用户答的
    "下周三"被当成出发城市，后面全错位。

    现在分两组：
      第 1 组（行程本身）：城市 / 天数 / 哪天出发 / 从哪走
      第 2 组（怎么去）：大交通 + 预算是否含、到了之后怎么走
    critical（城市/天数）不记 asked——没答上就一直问；日期/出发地问过就过。
    """
    brief = state["brief"]
    asked = list(state.get("asked_extras") or [])
    missing = brief.missing_critical()

    parts: list[str] = []
    if "city" in missing:
        parts.append("想去哪个城市")
    if "days" in missing:
        parts.append("玩几天")
    if brief.date_start is None and "date_start" not in asked:
        parts.append("哪天出发")
        asked.append("date_start")
    if brief.origin is None and "origin" not in asked:
        parts.append("从哪个城市走")
        asked.append("origin")
    if parts:
        return {"messages": [AIMessage(content="、".join(parts) + "？")],
                "stage": "clarify", "asked_extras": asked}

    move: list[str] = []
    if brief.intercity is None and "intercity" not in asked:
        move.append(f"到{brief.city or '目的地'}坐高铁、飞机还是自驾"
                    "（大交通费要不要算进预算，要就说个大概数）")
        asked.append("intercity")
    if brief.transport is None and "transport" not in asked:
        move.append("到了之后步行、地铁还是打车")
        asked.append("transport")
    if move:
        return {"messages": [AIMessage(content="？".join(move) + "？")],
                "stage": "clarify", "asked_extras": asked}
    return {"stage": "clarify"}  # 路由保证不会走到这（防御性兜底）


async def gather_facts(state: dict) -> dict:
    """并发采集 POI/天气。唯一事实源，失败走降级矩阵，绝不编造。"""
    brief = state["brief"]
    errors: list[str] = []
    sources: list[SourceRef] = []

    try:
        geo = await geocode(brief.city)
    except Exception as e:
        geo = None
        errors.append(f"城市定位失败，请稍后重试（{e}）")
    if geo is None:
        return {"candidates": [], "errors": errors, "stage": "done"}

    adcode, center = geo
    sources.append(SourceRef(tool="amap.geocode", query=brief.city,
                             fetched_at=datetime.now()))

    # 到达点（M4-交通需求）：坐高铁/飞机来的话，第一天的起点是站/机场而不是市中心。
    # 到达点本身是工具事实（POI 搜索第一名），定位失败降级市中心并明说
    arrival_loc: tuple[float, float] | None = None
    if brief.intercity in ("rail", "flight"):
        kw = "高铁站" if brief.intercity == "rail" else "机场"
        try:
            hits = await search_poi(brief.city, [kw], limit=1)
            if hits:
                arrival_loc = hits[0].location
                sources.append(SourceRef(tool="amap.search_poi", query=f"{brief.city} {kw}",
                                         fetched_at=datetime.now()))
        except Exception as e:  # noqa: BLE001 — 到达点定位失败不阻塞，降级市中心
            errors.append(f"到达点（{kw}）定位失败，第一天改从市中心出发")
            logger.warning("[gather] 到达点定位失败: %s", e)

    # interests → 关键词组，并集搜索；无 interests 用默认词
    queries: list[tuple[list[str], str | None]] = []
    for tag in brief.interests:
        if tag in INTEREST_QUERIES:
            queries.append(INTEREST_QUERIES[tag])
    if not queries:
        queries.append(DEFAULT_QUERIES)
    queries.append((["美食", "餐厅"], None))  # 餐厅候选单独保底

    jobs = [search_poi(brief.city, kws, types=types, limit=40)
            for kws, types in queries]
    results = await asyncio.gather(*jobs, return_exceptions=True)

    pois: dict[str, Poi] = {}
    for res in results:
        if isinstance(res, Exception):
            errors.append(f"POI 检索部分失败，已跳过（{type(res).__name__}）")
            continue
        for p in res:
            pois.setdefault(p.poi_id, p)

    if not pois:
        errors.append("未检索到任何候选地点，请稍后重试")  # §4.2：不许编 POI
        return {"candidates": [], "errors": errors, "stage": "done"}

    # 天气：一次拿 date_start 当天的（多天行程每天各查，超出预报范围自然为 None）
    weathers: dict[date, object] = {}
    if brief.date_start:
        for i in range(brief.days or 1):
            d = brief.date_start + timedelta(days=i)
            try:
                w = await get_weather(adcode, d)
            except Exception as e:
                w = None
                errors.append(f"天气服务不可用，已跳过（{e}）")
            weathers[d] = w

    return {
        "candidates": list(pois.values()),
        "stage": "gather",
        "errors": errors,
        "gather_meta": {"adcode": adcode, "center": center,
                        "weathers": weathers, "arrival_loc": arrival_loc},
        "sources": sources,
    }


async def rank_and_plan(state: dict) -> dict:
    """纯规则：每天独立 rank → schedule，候选跨天不重复（餐厅除外）。"""
    from app.services.ranker import RankParams, rank

    brief = state["brief"]
    candidates = state["candidates"]
    gather = state.get("gather_meta", {})
    weathers: dict = gather.get("weathers", {})
    errors = list(state.get("errors", []))

    cmap = {p.poi_id: p for p in candidates}
    used_sight_ids: set[str] = set()
    used_meal_ids: set[str] = set()   # 跨天餐厅记录：优先换新店，避免三天吃同一家
    all_alternates: dict[str, AlternateItem] = {}
    days: list[DayPlan] = []
    total_cost = 0.0
    has_cost = False

    n_days = brief.days or 1
    for i in range(n_days):
        d = brief.date_start + timedelta(days=i) if brief.date_start else None
        w = weathers.get(d)
        # 锚点：坐高铁/飞机到达时，第一天从站/机场开始玩，之后回到市中心
        anchor = (gather.get("arrival_loc") if i == 0 else None) \
            or gather.get("center")
        # 餐厅不跨天排除（每天的午餐都要用）
        pool = [p for p in candidates
                if p.poi_id not in used_sight_ids or p.category == "restaurant"]
        res = await schedule_day(pool, brief, weather=w,
                                 anchor=anchor,
                                 params=RankParams.from_settings(),
                                 used_meal_ids=used_meal_ids)
        for b in res.day.blocks:
            used_sight_ids.add(b.poi_id)
            bp = cmap.get(b.poi_id)
            if bp is not None and bp.category == "restaurant":
                used_meal_ids.add(b.poi_id)  # 跨天优先换新店（scheduler 兜底可复用）
        for alt_poi, why in res.alternates:
            all_alternates.setdefault(alt_poi.poi_id, AlternateItem(
                poi_id=alt_poi.poi_id, reason=why))
        if res.estimated_cost is not None:
            total_cost += res.estimated_cost
            has_cost = True
        if not res.day.blocks:
            errors.append(f"第{i + 1}天没有可排的候选，已跳过")
            continue
        days.append(DayPlan(date=d, weather=w,
                            blocks=res.day.blocks, warnings=res.day.warnings))

    if not days:
        errors.append("未能生成任何行程，请放宽条件后重试")
        return {"plan": None, "errors": errors, "stage": "done"}

    plan = TripPlan(
        version=1,
        brief_snapshot=brief.model_copy(deep=True),
        days=days,
        alternates=list(all_alternates.values()),
        sources=state.get("sources", []),
        estimated_cost=total_cost if has_cost else None,
    )
    return {"plan": plan, "errors": errors, "stage": "plan"}


async def compose(state: dict) -> dict:
    """LLM 只写理由文案，不改结构。输入只读事实，输出 dict[poi_id, reason]；
    失败/越权 → 模板兜底。返回 plan 的 reason 已回填版本。"""
    plan: TripPlan | None = state.get("plan")
    if plan is None:
        return {"stage": "done"}
    facts = {p.poi_id: p for p in state["candidates"]}

    try:
        view = _readonly_view(plan, facts)
        raw = await chat_json(COMPOSE_SYSTEM, view)
        reasons = _sanitize_reasons(raw, facts)
    except LLMError as e:
        logger.warning("[compose] 降级为模板文案: %s", e)
        reasons = {}
    _fill_reasons(plan, facts, reasons)
    return {"plan": plan, "stage": "done"}


def _readonly_view(plan: TripPlan, facts: dict[str, Poi]) -> str:
    """给模型的输入：结构 + 事实字段打包成 JSON。模型看不到'可以改结构'的接口。
    day/n_days/n_blocks 是结构性数字——不放进来的话，intro 里一句"第1天"
    就会被数字审计误杀（2026-10-30 实锤：explain 因此从未走过 LLM）。"""
    import json as _json

    total_blocks = sum(len(d.blocks) for d in plan.days)
    payload = {
        "n_days": len(plan.days),
        "n_blocks": total_blocks,
        "days": [
            {
                "day": i + 1,
                "n_blocks": len(d.blocks),
                "date": str(d.date) if d.date else None,
                "weather": d.weather.day_weather if d.weather else None,
                "blocks": [
                    {
                        "poi_id": b.poi_id,
                        "time": f"{b.start}-{b.end}",
                        "name": facts[b.poi_id].name,
                        "category": facts[b.poi_id].category,
                        "rating": facts[b.poi_id].rating,
                        "price_avg": facts[b.poi_id].price_avg,
                        "indoor": facts[b.poi_id].indoor,
                    }
                    for b in d.blocks
                ],
            }
            for i, d in enumerate(plan.days)
        ],
        "budget": plan.brief_snapshot.budget,
        "estimated_cost": plan.estimated_cost,
        "interests": plan.brief_snapshot.interests,
    }
    return _json.dumps(payload, ensure_ascii=False)


def _sanitize_reasons(raw: dict, facts: dict[str, Poi]) -> dict[str, str]:
    """输出后审计（§12）：①只接受已知 poi_id ②数字必须来自事实字段 ③≤30 字截断。
    违规 reason 丢弃（走模板兜底），绝不放行编造数字。"""
    ok: dict[str, str] = {}
    for poi_id, text in raw.items():
        if poi_id not in facts or not isinstance(text, str):
            continue
        p = facts[poi_id]
        allowed = set()
        for v in (p.rating, p.price_avg):
            if v is not None:
                allowed.add(round(float(v), 1))
                allowed.add(int(float(v)))
        clean_ok = True
        for tok in _NUM_RE.findall(text):
            if float(tok) not in {float(a) for a in allowed}:
                clean_ok = False
                break
        if not clean_ok:
            continue
        ok[poi_id] = text[:30]
    return ok


def _fill_reasons(plan: TripPlan, facts: dict[str, Poi], reasons: dict[str, str]) -> None:
    """把 reason 回填进 plan。LLM 缺席/被审计丢弃的 block 用模板兜底——
    模板只用事实字段拼装，天然通过一致性审计。"""
    for day in plan.days:
        for b in day.blocks:
            if b.reason:
                continue
            r = reasons.get(b.poi_id)
            if not r:
                r = _template_reason(facts.get(b.poi_id), day.weather)
            b.reason = r


def _template_reason(poi: Poi | None, weather) -> str:
    """事实模板：只拼 Poi/Weather 字段，一个多余数字都没有。"""
    if poi is None:
        return "时间允许下的备选安排"
    parts: list[str] = []
    if poi.rating is not None:
        parts.append(f"{poi.rating}分")
    if poi.category == "museum":
        parts.append("室内慢慢看，适合安排在上午" if weather and weather.is_rainy
                     else "内容多，留足两小时")
    elif poi.category == "park":
        parts.append("露天散步轻松" if not (weather and weather.is_rainy) else "雨天改室内更合适")
    elif poi.category == "restaurant":
        parts.append("就近解决用餐")
    else:
        parts.append("顺路安排，节省移动时间")
    return "，".join(parts)[:30]
