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
                               CHITCHAT_SYSTEM, GREETING_REPLY,
                               IDENTITY_REPLY, SEARCH_QUERY_SYSTEM,
                               SEARCH_REPLY_SYSTEM)
from app.llm import LLMError, chat_json, guess_city, guess_date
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

# 同一个追问槽位最多问几次（首次 + 重问一次）。用户连续不答就按默认值继续，
# 避免一句"先不管"被无限追问。
MAX_ASK_ATTEMPTS = 2

# 明确放弃回答的短句（"随便/默认/不知道…"）。只在上一句确实问了问题、
# 且该槽位还没被抽出来时才生效。
_WAIVE_TOKEN_RE = re.compile(
    r"随便(?!吃|逛|玩|看|走|转)|都行|都可以|无所谓|不限|默认|不知道|没想好"
    r"|你定|你看着办|跳过|不设|没有?预算")
_SOLO_RE = re.compile(r"一个人|单人|独自|就我|我自己|1\s*个?人")

# 槽位 → 是否已从用户回答里拿到值（口径与 route_after_extract 一致）
def _slot_filled(brief: PlanningBrief, slot: str) -> bool:
    if slot == "party":
        return brief.party.adults > 1 or brief.party.children > 0
    return getattr(brief, slot) is not None  # budget/date_start/origin/intercity/transport


def _waived_pending_slots(pending: list[str], brief: PlanningBrief,
                          user_text: str) -> list[str]:
    """上一句合并问了两项、用户只答一项时，判断哪几项可以当作"了结"。

    返回的是**用户放弃回答**（说了"随便/默认/不知道"）或**一个人出行**这类
    默认值与原值同形（adults=1）的槽位——它们记进 asked_extras 不再重问。
    真正没答、也没说随便的槽位不返回，下一轮会被单独重问。
    """
    text = user_text.strip()
    still = [s for s in pending if not _slot_filled(brief, s)]
    if not still:
        return []
    waived: list[str] = []
    waive_all = len(text) <= 20 and bool(_WAIVE_TOKEN_RE.search(text))
    for slot in still:
        if waive_all or (slot == "party" and _SOLO_RE.search(text)):
            waived.append(slot)
    return waived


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
    if patch.date_start is None:
        # LLM 漏抽相对日期（"明天"→具体日期）→ 确定性规则兜底，避免已经答过
        # 出发日期还被重问"哪天出发"（2026-12-20 实测）。
        d = guess_date(user_text)
        if d:
            patch.date_start = d
            logger.info("[extract] LLM 未给出出发日期，规则兜底: %s", d)
    if not patch.city:
        # LLM 漏抽城市 → 确定性兜底（白名单）。城市是硬门槛，漏了就整条链路
        # 停在"想去哪个城市"，而原文里明明写着（2026-11-15 c10 实测）。
        guess = guess_city(user_text)
        if guess:
            patch.city = guess
            logger.info("[extract] LLM 未给出城市，白名单兜底: %s", guess)
    _apply_direction_guard(patch, user_text)
    if not patch.city:
        # 方向守卫撤销了误填的出发地（"从广州走"被填成 city=广州）后，
        # 原文里若还明说了目的地（"去深圳"）再兜一次。
        guess = guess_city(user_text)
        if guess:
            patch.city = guess
            logger.info("[extract] 撤销误填出发地后，白名单兜底目的地: %s", guess)
    note = _slot_pending_answer(patch, user_text, state.get("messages", []))
    brief = state["brief"].model_copy(deep=True)
    brief.merge(patch)
    # 上一轮问过的槽位：用户明确说"随便/默认/不知道"或只答了一部分时，
    # 只把真正了结的记进 asked_extras；没答的留给 route_after_extract 重问。
    pending = list(state.get("pending_asks") or [])
    asked = list(state.get("asked_extras") or [])
    waived = _waived_pending_slots(pending, brief, user_text)
    for slot in waived:
        if slot not in asked:
            asked.append(slot)
    out: dict = {"brief": brief, "pending_asks": []}
    if waived:
        out["asked_extras"] = asked
    if note:
        out["messages"] = [AIMessage(content=note)]
    return out


# "从X出发 / 从X过来 / 从X走 / 从X坐高铁来"——X 是出发地，绝不是目的地。
# 2026-12-20 实测：用户答"从广州走"，旧正则不认"走"（只认 出发/过来/飞过来/[来过]），
# 抽取器把广州填成 city，覆盖掉已确认的目的地深圳，下一轮追问变成"到广州坐高铁…"。
_ORIGIN_RE = re.compile(
    r"从([\u4e00-\u9fa5]{2,5}?)(?:市)?\s*"
    r"(?:(?:坐|乘|搭|开|自驾)?(?:车|高铁|动车|火车|飞机|航班)?\s*)?"
    r"(?:出发|走|过去|过来|来玩|来|飞)")
# "从这里走 / 从家里走 / 从下周走" 不是出发城市名，别把代词/时间当 origin。
_NOT_ORIGIN_RE = re.compile(
    r"^[这那哪]|家里|公司|学校|机场|车站|明天|后天|下周|今天|周末")


def _apply_direction_guard(patch: PlanningBrief, user_text: str) -> None:
    """确定性方向守卫：用户文本里的"从X出发/从X来/从X走"强制 slot 到 origin；
    如果抽取器把 X 当成了 city，撤销覆盖（目的地只能由用户明说"去X/X玩"得出）。"""
    m = _ORIGIN_RE.search(user_text)
    if not m:
        return
    origin = m.group(1)
    if _NOT_ORIGIN_RE.search(origin):
        return
    patch.origin = origin
    if patch.city == origin:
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
    # 只对"光秃秃一个城市名"做搬运（"广州"答"从哪个城市走？"）。合并追问后
    # 同一个问句里既有"想去哪个城市"又有"从哪个城市走"，用户答"成都3天…"
    # 时不能再把目的地搬成出发地——2026-11-05 全量测试抓到的回归。
    # 2026-12-20 实测：LLM 有时会同时输出 city=广州、origin=广州，旧条件要求
    # patch.origin is None 直接失效，广州覆盖掉已确认的深圳 → 追问变成"到广州…"。
    # 现在只要上一句问的是出发城市、用户回的是不含"去/到/玩"的短城市名，
    # 就把 city 搬去 origin（两者相同也清 city）。
    only_place = (patch.city is not None
                  and len(user_text.strip()) <= 8
                  and not re.search(r"去|到|玩|逛|游|目的地|前往", user_text)
                  and (patch.origin is None or patch.origin == patch.city)
                  and patch.intercity is None and patch.transport is None)
    if ("从哪个城市" in last_ai or "从哪走" in last_ai
            or "从哪出发" in last_ai) and only_place:
        patch.origin = patch.origin or patch.city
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
    坑：返回值必须是节点名字符串，写错会静默走默认分支。

    2026-12-20 改：asked_extras 只记录"已了结"（答了 / 明确说随便 / 重问用尽），
    不能像以前那样问出就把整组 key 记进去——用户只答了半句（"两个大人"没答预算）
    时，没答的那项会被当成"问过了"直接默认掉。没答的由 ask_attempts 计数重问，
    每个槽位最多问 MAX_ASK_ATTEMPTS 次，用尽后走默认值兜底。"""
    if state["brief"].missing_critical():
        return "ask_missing"
    asked = set(state.get("asked_extras") or [])
    attempts = state.get("ask_attempts") or {}
    # 2026-11-15：人数与预算是费用的两个乘数（门票/餐饮乘人数、住宿算房间数），
    # 缺一个后面每个金额都是错的，所以排在所有软性项之前。
    # 判断口径与 ask_missing / PlanningBrief.merge 一致：默认 1 成人 0 孩子 = 没说过。
    party = state["brief"].party
    if not (party.adults > 1 or party.children > 0) and "party" not in asked \
            and attempts.get("party", 0) < MAX_ASK_ATTEMPTS:
        return "ask_missing"
    if state["brief"].budget is None and "budget" not in asked \
            and attempts.get("budget", 0) < MAX_ASK_ATTEMPTS:
        return "ask_missing"
    # 日期不阻塞（天气链路支持 weather=None）：只在已经要追问时顺带问一次，
    # 不因为它多开一轮。2026-11-05：链 A 的"下周三"没入口，是因为它压根
    # 不在追问链上——现在合并进第 3 组问句里。
    for key in ("origin", "intercity", "transport"):
        if getattr(state["brief"], key) is None and key not in asked \
                and attempts.get(key, 0) < MAX_ASK_ATTEMPTS:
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
        # 透明化（M4 改造）：回填结果只进 memory_hits，由 chat.py 的 stage 事件
        # 渲染到前端的思考链里；不再往 messages 塞「（参考了你的历史偏好…）」——
        # 那是系统元信息，混进助手正文会变成模型在自我解释，读起来很怪。
        return {"brief": brief, "memory_hits": hits}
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
# 问这家店本身（菜/人均/好不好吃）：消解后走 explain，不猜菜名（见 EXPLAIN_SYSTEM 规则4）
_POI_ASK_RE = re.compile(
    r"招牌菜|特色菜|菜单|有什么菜|推荐菜|好吃吗|好不好吃|好吃不|人均多少|营业到几点")
# 指代具体某类地点（空会话实测：发"这个餐厅有什么招牌菜"时没有任何可指对象）
_POI_WORD_RE = re.compile(r"餐厅|饭店|酒店|宾馆|民宿|景点|博物馆|公园|步行街|景区|寺庙|小吃店|这家店|那家店")
# 搜索关键词里的泛类词：没点名具体地点时别对用户说「景点」在哪个城市
_GENERIC_SEARCH_WORDS = {"景点", "博物馆", "公园", "餐厅", "饭店", "美食", "小吃",
                         "夜景", "酒店", "民宿", "步行街", "寺庙", "景区", "本地菜"}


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


def _focus_entity(messages: list, facts: dict, last_focus: str | None = None,
                  plan: TripPlan | None = None) -> str | None:
    """取最近的注意力焦点（地点名）。

    ① 最近一次增量修改动过的点优先：替换确认文案是"旧点 → 新点"，旧名字
       排在前面，单靠扫文案会指到已不在行程里的旧点（用户说"把第一天餐厅
       换了，这个餐厅有什么招牌菜"被解成旧餐厅）。last_focus 只认还在当前
       行程里的点——重排/重新规划后旧焦点自动失效。
    ② 否则退回旧逻辑：最近一条 AI 消息里第一个出现的地点名。
       只看最近一条——上一条没提具体地点（比如在问"玩几天"）就说明焦点不明，
       继续往前翻会翻出早已过期的主题。"""
    if last_focus and last_focus in facts:
        in_plan = plan is not None and any(
            b.poi_id == last_focus for d in plan.days for b in d.blocks)
        if in_plan:
            return facts[last_focus].name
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
    focus = _focus_entity(state["messages"], facts,
                          state.get("last_focus"), state.get("plan"))
    if not focus:
        return {"resolved_question": text, "resolved_reference": None}
    return {"resolved_question": f"{text}（指：{focus}）",
            "resolved_reference": focus}


def _pending_city_reply(text: str) -> str | None:
    """上一轮在问"哪个城市"时，这句是不是只回了城市（短句且含白名单城市）。
    2026-12-21 实测：空会话发「介绍下鼓楼清真餐厅」→ 回「哪个城市」；用户回
    「西安」若被分类器当新需求，就会掉进"玩几天/预算"追问，餐厅查询丢了。"""
    from app.llm import guess_city

    t = text.strip().strip("。！!？?，, ")
    t = re.sub(r"^(?:在|去|到|是|就|嗯)\s*", "", t)
    t = re.sub(r"(?:市|吧|呀|啊|呢|的)+$", "", t)
    if (not t or len(t) > 6
            or re.search(r"天|玩|预算|出发|号|日|月|介绍|查|换个|算了|不用", t)):
        return None
    return guess_city(t)


async def clarify_reply(state: dict) -> dict:
    """没有可对应的行程/地点（或指代没消解出来）时，明确让用户点名。
    不再把「这个餐厅」交给 search_reply 去问"查哪个城市的"。"""
    text = state["messages"][-1].content if state["messages"] else ""
    m = re.search(r"(餐厅|饭店|酒店|宾馆|民宿|博物馆|景点|公园|步行街|景区|寺庙|小吃店)", text)
    what = m.group(1) if m else "地点"
    if state.get("plan") is None:
        reply = (f"我还不知道你说的「这个{what}」具体是哪一家——现在还没有生成行程，"
                 f"没有可以对应的{what}。\n\n"
                 f"先把你的旅行需求发我（比如「西安2天带6岁孩子，预算3000」），"
                 f"或者直接发{what}全名和城市（比如「西安 鼓楼清真餐厅」），我再帮你查。")
    else:
        reply = (f"我还不知道你说的「这个{what}」是哪一家——当前行程里没有能对应上的{what}。\n\n"
                 f"直接发{what}全名（或说清第几天哪一餐），我再帮你查。")
    return {"messages": [AIMessage(content=reply)], "stage": "done"}


async def classify_intent(state: dict) -> dict:
    """入口统一意图分类：modify / ask / new_trip / chitchat。
    LLM 分类失败或 mock 模式拿不到结果 → 确定性启发式兜底，
    绝不让分类层挂掉时丢消息。产出供 route_after_classify 分流。"""
    text = (state.get("resolved_question")
            or (state["messages"][-1].content if state["messages"] else ""))
    has_plan = state.get("plan") is not None

    if _GREETING_RE.fullmatch(text.strip()) or _IDENTITY_RE.search(text):
        return {"intent": "chitchat", "pending_search": None}
    # 上一轮在等城市（search_reply 的 pending_search）：短句回城市 → 接着查，
    # 不再让分类器把"西安"当新旅行需求。其他消息一律放弃待查，避免污染后续。
    if state.get("pending_search"):
        if _pending_city_reply(text):
            return {"intent": "search_ask"}
        stale = {"pending_search": None}
    else:
        stale = {}
    # 确定性守卫：要地点介绍资料（详细介绍/出名/攻略/怎么玩）→ 现查现答。
    # 规划需求（带天数/预算）和行程结构问题不拦，交给 LLM 分类。
    if (_SEARCH_ASK_RE.search(text) and not _PLANNING_HINT_RE.search(text)
            and not _ITIN_RE.search(text)):
        return {"intent": "search_ask", **stale}
    # 有代词/指示词但没有消解出先行词（空会话或行程里没对应点）→ 澄清，
    # 不调分类器也不问城市（"这个餐厅有什么招牌菜"必须说清指哪一家）。
    # 问"为什么选这个"是在问排程理由（explain 的活），不是指代不明 → 不澄清
    if (not state.get("resolved_reference")
            and not _ITIN_RE.search(text)
            and not _PLANNING_HINT_RE.search(text)
            and not re.search(r"为什么|为啥|怎么选|理由|凭什么|怎么排", text)
            and (_PRONOUN_RE.search(text) or _DEICTIC_RE.search(text))
            and (_POI_ASK_RE.search(text) or _FACT_SEEK_RE.search(text)
                 or _POI_WORD_RE.search(text))):
        return {"intent": "clarify_ref", **stale}
    # 代词被消解出实体 + 在问资料（历史/门票/几点开门）→ 现查。
    # 只对"发生过消解"的消息生效，普通消息一条都不受影响（零回归面）。
    if state.get("resolved_reference") and _FACT_SEEK_RE.search(text):
        return {"intent": "search_ask", **stale}
    # 代词被消解出实体 + 问的是这家店本身（招牌菜/菜单/人均/好吃吗）→ 讲解。
    # 既不进修改分支、也不泛搜"景点"；explain 拿着行程里这家店的事实字段
    # 正确点名回答，菜单这类 JSON 里没有的按纪律说查不到，不猜菜名。
    if state.get("resolved_reference") and _POI_ASK_RE.search(text):
        return {"intent": "ask", **stale}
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
    return {"intent": intent, **stale}


def route_after_classify(state: dict) -> str:
    """意图 → 节点。search_ask 是查计划外信息（不依赖行程存在）；
    无行程时 modify/ask 都当新需求处理（explain/patch 需要行程）。"""
    intent = state.get("intent")
    if intent == "chitchat":
        return "chitchat_reply"
    if intent == "clarify_ref":
        return "clarify_reply"
    if intent == "search_ask":
        return "search_reply"
    if state.get("plan") is not None:
        return {"ask": "explain", "new_trip": "extract_brief"}.get(intent, "patch_plan")
    return "extract_brief"


async def chitchat_reply(state: dict) -> dict:
    """寒暄/身份提问：全图唯一不约束事实的节点——没有行程上下文，
    不产数字就没有幻觉面。回应完把会话放回可继续规划的状态。

    2026-12-20：打招呼 / 自我介绍走固定文案（零 LLM、口径稳定）；
    其他闲聊（道谢、告别等）才交给 LLM，失败再降级到固定文案。"""
    text = (state["messages"][-1].content if state["messages"] else "").strip()
    if _GREETING_RE.fullmatch(text):
        reply = GREETING_REPLY
    elif _IDENTITY_RE.search(text):
        reply = IDENTITY_REPLY
    else:
        try:
            raw = await chat_json(CHITCHAT_SYSTEM, text)
            reply = raw.get("reply")
            if not isinstance(reply, str) or not reply.strip():
                raise LLMError("chitchat 回复为空")
        except LLMError as e:
            logger.warning("[chitchat] 降级为固定文案: %s", e)
            reply = ("我是 Trip Agent，你的行程规划助手。直接说需求就行——"
                     "比如「西安3天带6岁孩子，预算3000」；也可以让我改已生成的行程。")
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
    """patch_plan 后的四向条件边：重规划 → 回 extract；讲解类问题 → explain；
    改失败（patch_failed）→ 直接收尾；正常修改 → compose 重写理由。"""
    if state.get("replan"):
        return "extract_brief"
    if state.get("explain"):
        return "explain"
    return "end" if state.get("patch_failed") else "compose"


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
# 类别通用词（餐厅/酒店/博物馆…）必须排除：否则"这个餐厅有什么招牌菜"会因为
# name 里含"餐厅"被 _mentions 误判成"已经点名"，指代消解直接跳过（2026-12-21 实测）
_MENTION_STOP = {"介绍", "详细", "一下", "行程", "计划", "地点", "安排",
                 "推荐", "每个", "哪些", "什么", "怎么", "为什么", "出名",
                 "攻略", "位置", "好玩", "讲讲", "说说", "景点",
                 "餐厅", "饭店", "酒店", "宾馆", "民宿", "住宿", "博物馆",
                 "公园", "景区", "步行街", "小吃", "美食", "寺庙"}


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
    raw_text = (state["messages"][-1].content.strip()
                if state["messages"] else "")
    pending = state.get("pending_search") or {}

    # 1) 抽查询：城市 + 高德关键词（一次 LLM 调用）
    try:
        q = await chat_json(SEARCH_QUERY_SYSTEM, question)
        city = q.get("city") or state["brief"].city
        keywords = q.get("keywords") or []
    except LLMError as e:
        logger.warning("[search_reply] 查询抽取降级: %s", e)
        city, keywords = state["brief"].city, []
    from app.llm import guess_city

    if not city:
        city = guess_city(question)
    # 上一轮追问城市、用户只回了个城市名：沿用上一轮的关键词接着查，
    # 不能丢掉"鼓楼清真餐厅"重新泛搜景点（2026-12-21 实测）
    replied_city = _pending_city_reply(raw_text) if pending else None
    if replied_city:
        city = replied_city
        keywords = list(pending.get("keywords") or []) or (keywords or ["景点"])
    if not city:
        keywords = keywords or ["景点"]
        named = [k for k in keywords if k not in _GENERIC_SEARCH_WORDS]
        if named:
            hint = f"「{'、'.join(named[:3])}」在哪个城市？说了城市我马上帮你查。"
        else:
            hint = "查哪个城市的？说了城市我马上去查。"
        # 记住待查对象：下一轮用户回城市后接着查它，不再当新旅行需求
        return {"messages": [AIMessage(content=hint)], "stage": "done",
                "pending_search": {"keywords": keywords, "question": question}}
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
                "stage": "done", "pending_search": None}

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
            "poi_photos": photos, "pending_search": None}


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


def _apply_intercity_price(plan: TripPlan, state: dict, price: float) -> dict:
    """用户在对话里报大交通票价（"高铁票1200"）：只更新预算口径，不重排行程。

    大交通是整单总价（不乘人数），和前端"填票价"走同一个 restate_intercity，
    保证两个入口算法一致。同步写 brief 与 plan.brief_snapshot，后续重规划沿用。
    """
    from app.services.budget import restate_intercity

    brief = state["brief"].model_copy(deep=True)
    brief.intercity_cost = price
    new_plan = plan.model_copy(deep=True)
    new_plan.brief_snapshot = new_plan.brief_snapshot.model_copy(
        update={"intercity_cost": price})
    if new_plan.cost is not None:
        new_cost = restate_intercity(new_plan.cost, intercity_cost=price,
                                     unpriced=False)
        new_plan.cost = new_cost
        new_plan.estimated_cost = new_cost.total
    msg = f"已把大交通 ¥{price:.0f} 计入预算（你报的价，整单总计，不乘人数）。"
    c = new_plan.cost
    if c is not None and c.total is not None:
        msg += f"现在已计价合计 ¥{c.total:.0f}"
        if c.budget:
            left = c.budget - c.total
            msg += (f"，已超预算约 ¥{-left:.0f}" if left < 0
                    else f"，预算 ¥{c.budget:.0f}、余量 ¥{left:.0f}")
        msg += "（市内交通按估算另计）。"
    return {"plan": new_plan, "brief": brief, "stage": "modify",
            "messages": [AIMessage(content=msg)]}


async def patch_plan(state: dict) -> dict:
    """M2-2 增量修改（§5.4）：规则分类 + 结构化 patch，不重新生成整份 plan。
    budget_down 是唯一全量重排的 op——改 brief 后重跑 rank_and_plan，版本 +1。
    被清空 reason 的 block 由后续 compose 节点重写（其余 reason 原样沿用）。"""
    from app.llm import extract_intercity_cost
    from app.services.patcher import PatchError, apply_patch, classify_patch

    plan: TripPlan | None = state.get("plan")
    text = state["messages"][-1].content if state["messages"] else ""
    facts = {p.poi_id: p for p in state["candidates"]}

    if plan is None:
        return {"messages": [AIMessage(content="还没有可修改的行程，先生成一份吧")],
                "stage": "done", "patch_failed": True}
    # 报大交通票价（"高铁票1200"）：先于 patch 分类，避免被当成"没听懂的修改"
    price = extract_intercity_cost(text)
    if price is not None and not re.search(r"预算|改成|换成|去掉|删", text):
        return _apply_intercity_price(plan, state, price)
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
        # patch_failed 让条件边直接收尾：否则会继续跑 compose，把"改不了：…"
        # 和"行程已生成/更新至 v1"并排吐出来，用户以为改成功了
        return {"messages": [AIMessage(content=str(e))], "stage": "done",
                "patch_failed": True}

    if op.op == "budget_down":
        # §5.4：降/改预算影响全局打分与预算过滤 → 全量重排（唯一要全量的）
        if not op.budget or op.budget <= 0:
            return {"messages": [AIMessage(content="预算请给一个正数（元）")],
                    "stage": "done", "patch_failed": True}
        brief = state["brief"].model_copy(deep=True)
        brief.budget = float(op.budget)
        replan = await rank_and_plan({**state, "brief": brief})
        new_plan: TripPlan | None = replan.get("plan")
        if new_plan is None:
            return {"plan": None, "brief": brief,
                    "errors": list(state.get("errors", [])) + replan.get("errors", []),
                    "stage": "done"}
        new_plan.version = plan.version + 1  # 全量重排也是一次版本演进
        return {"plan": new_plan, "brief": brief, "stage": "modify",
                "last_focus": None}

    try:
        new_plan = await apply_patch(plan, op, facts)
    except PatchError as e:
        return {"messages": [AIMessage(content=f"改不了：{e}")], "stage": "done",
                "patch_failed": True}
    return {"plan": new_plan, "stage": "modify",
            "last_focus": _patched_focus(plan, new_plan) if op.op == "replace" else None,
            "messages": [AIMessage(
                content=f"已修改，现在是 v{new_plan.version}。"
                        f"{_patch_summary(plan, new_plan, facts)}")]}


def _patched_focus(old: TripPlan, new: TripPlan) -> str | None:
    """替换操作换来的新点（poi_id）。下一句"这个餐厅/这家怎么样"指代优先指向它——
    替换确认文案里旧点名排在新点前面，单靠扫文案会指到已经不在行程里的旧点。"""
    for d0, d1 in zip(old.days, new.days):
        if len(d0.blocks) != len(d1.blocks):
            continue
        for b0, b1 in zip(d0.blocks, d1.blocks):
            if b0.poi_id != b1.poi_id:
                return b1.poi_id
    return None


def _patch_summary(old: TripPlan, new: TripPlan, facts: dict,
                   op: "object | None" = None) -> str:
    """一句话点明改了什么。只说结构差异，不解释理由（理由在行程卡里）。

    op.slot 指定的时段在旧行程里没有任何 block 时补一句说明（patcher 会退一步
    换当天唯一同类的那个块，见 _resolve_replace_target）：用户说"晚上"却被换掉
    中午那家，必须讲清楚，否则看起来像换错了。
    """
    for di, (d0, d1) in enumerate(zip(old.days, new.days)):
        if len(d0.blocks) != len(d1.blocks):
            return f"第{di + 1}天 从 {len(d0.blocks)} 个安排改为 {len(d1.blocks)} 个。其余天没动。"
        for b0, b1 in zip(d0.blocks, d1.blocks):
            if b0.poi_id != b1.poi_id:
                a, b = facts.get(b0.poi_id), facts.get(b1.poi_id)
                note = ""
                if getattr(op, "slot", None):
                    from app.services.patcher import _SLOT_WINDOW, _tmin
                    lo, hi = _SLOT_WINDOW[op.slot]
                    if not any(lo <= _tmin(x.start) <= hi for x in d0.blocks):
                        note = (f"（第{di + 1}天{op.slot}没有单独安排，换的是当天 "
                                f"{b0.start.strftime('%H:%M')} 那一段）")
                return (f"第{di + 1}天 {b1.start.strftime('%H:%M')}："
                        f"{a.name if a else b0.poi_id} → {b.name if b else b1.poi_id}。"
                        f"{note}其余天没动。")
    return "其余天没动。"


def ask_missing(state: dict) -> dict:
    """追问：把还缺的槽位合并成 1-2 句问完，按"缺了会不会算错"排序。

    2026-11-05 用户实测链 A：`我想去厦门玩 → 3天 → 下周三 → 高铁500` 被拆成
    四轮，而且 date_start 根本不在追问链上（模板写了但不可达），用户答的
    "下周三"被当成出发城市，后面全错位。

    2026-11-15 补：人数和预算原先根本不在追问链上，导致 Party 永远停在
    1 成人 0 孩子、budget 永远 None —— 门票餐饮全按一人算，预算也无从比对。
    这两项决定所有费用的口径，所以提到第 2 组先问；而"从哪走""步行还是地铁"
    缺了不影响正确性，能靠默认值撑住，排到最后。

    分组（缺哪个问哪个，同组一次问完）：
      ① 城市 / 天数   —— 没有这两项出不了行程，答不上就一直问
      ② 人数 / 预算   —— 费用的两个乘数，问一次答不全就单独补齐
      ③ 日期 / 出发城市 / 交通方式 —— 答不全的下一轮只重问漏掉的那项

    2026-12-20 修：以前问出就把整组 key 写进 asked_extras（视作"问过不再问"），
    合并问句用户只答一半时，另一半被默认掉（实测"几个人…、预算"只答"两个大人"，
    预算再也没问）。现在只有答上/明确放弃才进了结，没答的按 ask_attempts
    单独重问，上限 MAX_ASK_ATTEMPTS 次后走默认值。
    """
    brief = state["brief"]
    asked = list(state.get("asked_extras") or [])
    attempts = dict(state.get("ask_attempts") or {})
    missing = brief.missing_critical()

    def _open(slot: str, filled: bool) -> bool:
        return (not filled and slot not in asked
                and attempts.get(slot, 0) < MAX_ASK_ATTEMPTS)

    def _emit(text: str, slots: list[str]) -> dict:
        for slot in slots:
            attempts[slot] = attempts.get(slot, 0) + 1
        return {"messages": [AIMessage(content=text)], "stage": "clarify",
                "asked_extras": asked, "ask_attempts": attempts,
                "pending_asks": list(slots)}

    # ① 骨架：答不上就一直问（不进 asked_extras）
    parts: list[str] = []
    if "city" in missing:
        parts.append("想去哪个城市")
    if "days" in missing:
        parts.append("玩几天")
    if parts:
        return {"messages": [AIMessage(content="、".join(parts) + "？")],
                "stage": "clarify", "asked_extras": asked,
                "ask_attempts": attempts, "pending_asks": []}

    # ② 人数与预算：缺一个，后面每个金额都是错的；已答的不重复问
    money: list[str] = []
    slots: list[str] = []
    if _open("party", _slot_filled(brief, "party")):
        money.append("几个人出行（几个大人、孩子多大）")
        slots.append("party")
    if _open("budget", brief.budget is not None):
        money.append("预算大概多少")
        slots.append("budget")
    if money:
        return _emit("、".join(money) + "？", slots)

    # ③ 日期与出发城市：缺哪个问哪个；只答了一项的下一轮只补另一项
    parts, slots = [], []
    if _open("date_start", brief.date_start is not None):
        parts.append("哪天出发")
        slots.append("date_start")
    if _open("origin", brief.origin is not None):
        parts.append("从哪个城市走")
        slots.append("origin")
    if parts:
        return _emit("、".join(parts) + "？", slots)

    # ④ 交通方式：最后问，答不上也按默认值继续
    move: list[str] = []
    slots = []
    if _open("intercity", brief.intercity is not None):
        move.append(f"到{brief.city or '目的地'}坐高铁、飞机还是自驾"
                    "（大交通费要不要算进预算，要就说个大概数）")
        slots.append("intercity")
    if _open("transport", brief.transport is not None):
        move.append("到了之后步行、地铁还是打车")
        slots.append("transport")
    if move:
        return _emit("？".join(move) + "？", slots)
    return {"stage": "clarify", "asked_extras": asked,
            "ask_attempts": attempts, "pending_asks": []}  # 路由保证不会走到这（防御性兜底）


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
    # 费用先按"一个成人"累加（scheduler 的口径），最后统一乘人数：
    # 分开记门票和餐饮，才能解释这笔钱花在哪（2026-11-15）。
    ticket_unit = 0.0
    meal_unit = 0.0
    has_ticket = False
    has_meal = False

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
        if res.ticket_cost is not None:
            ticket_unit += res.ticket_cost
            has_ticket = True
        if res.meal_cost is not None:
            meal_unit += res.meal_cost
            has_meal = True
        if not res.day.blocks:
            errors.append(f"第{i + 1}天没有可排的候选，已跳过")
            continue
        days.append(DayPlan(date=d, weather=w,
                            blocks=res.day.blocks, warnings=res.day.warnings))

    if not days:
        errors.append("未能生成任何行程，请放宽条件后重试")
        return {"plan": None, "errors": errors, "stage": "done"}

    # 整单费用：乘人数 + 分类目 + 和预算比对，一处算清（见 services/budget.py）
    from app.services.budget import estimate
    from app.services.fare import estimate_leg_fare

    cost = estimate(tickets_unit=ticket_unit if has_ticket else None,
                    meals_unit=meal_unit if has_meal else None,
                    party=brief.party,
                    intercity_cost=brief.intercity_cost,
                    budget=brief.budget)
    # 市内交通是估算值（前端标"估"），但它是真实要花的钱：住宿上限和
    # 预算剩余都必须先扣掉它，否则"剩余 ¥2880"和"交通 ¥156"自相矛盾。
    transport_est = round(sum(
        estimate_leg_fare(b.travel_from_prev)
        for d in days for b in d.blocks if b.travel_from_prev), 1)
    # 说了从外地来却没报票价：大交通必须显式列为缺口，不能默认 0 元。
    intercity_unpriced = (brief.intercity_cost is None
                          and (brief.intercity is not None
                               or brief.origin is not None))

    # ---- 住宿层（2026-11-15）：白天行程定完，才知道"住哪合适"----
    # 顺序不能反：酒店要服务白天动线，先定酒店会让所有景点围着它转。
    # 预算也是最后才倒推的——先把门票餐饮算出来，剩下的钱才是住宿能用的。
    from app.services.lodging import (centroid, fetch_hotels, nightly_cap,
                                     nights_of, pick, rooms_of)

    n_nights = nights_of(n_days)
    rooms = rooms_of(brief.party)
    cap = nightly_cap(budget=brief.budget,
                      known_total=(cost.total or 0.0) + transport_est,
                      rooms=rooms, nights=n_nights)
    lodging_pois: dict[str, Poi] = {}
    lodging_total = 0.0
    priced_nights = 0
    hotel_pool: list[Poi] = []
    if n_nights:
        # 全城酒店池只搜一次，每天从同一池里按距离挑——避免 N 天 N 次请求
        hotel_pool, pool_note = await fetch_hotels(brief.city)
        if pool_note:
            errors.append(pool_note)
        last_date = (brief.date_start + timedelta(days=n_days - 1)
                     if brief.date_start else None)
        for idx, day in enumerate(days):
            # 最后一晚不订：用户当天返程。date_start 缺失时按位置兜底
            if ((last_date is not None and day.date == last_date)
                    or (last_date is None and idx == len(days) - 1)):
                continue
            day_pois = [cmap[b.poi_id] for b in day.blocks if b.poi_id in cmap]
            center = centroid(day_pois) or gather.get("center")
            hotel, note = pick(center=center, hotels=hotel_pool, cap=cap)
            if note:
                day.warnings.append(note)
            if hotel is None:
                continue
            # 不自动填价：高德不返回房价，参考价估算由用户在前端手动触发（估算不是报价）
            day.lodging_poi_id = hotel.poi_id
            lodging_pois[hotel.poi_id] = hotel
            if hotel.price_avg is not None:
                # 有价时是"每间夜价 × 房间数"，不是 × 人数。
                lodging_total += hotel.price_avg * rooms
                priced_nights += 1

    # 重算一次把每间夜预算带上：它由 total 倒推，第一次算 total 时还不知道
    cost = estimate(tickets_unit=ticket_unit if has_ticket else None,
                    meals_unit=meal_unit if has_meal else None,
                    party=brief.party,
                    intercity_cost=brief.intercity_cost,
                    budget=brief.budget,
                    lodging_total=lodging_total if priced_nights else None,
                    lodging_cap=cap,
                    lodging_unpriced=(n_nights - priced_nights) if priced_nights else 0,
                    intercity_unpriced=intercity_unpriced)

    plan = TripPlan(
        version=1,
        brief_snapshot=brief.model_copy(deep=True),
        days=days,
        alternates=list(all_alternates.values()),
        sources=state.get("sources", []),
        estimated_cost=cost.total,
        cost=cost,
    )
    # 酒店不进 candidates：它不参与 rank/schedule，进了 pool 会被当景点排进去。
    # 放在 gather_meta 里，trip 端点再把 id 展开成可渲染的 POI。
    return {"plan": plan, "errors": errors, "stage": "plan",
            "last_focus": None,
            "gather_meta": {**gather, "lodgings": lodging_pois}}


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
        reasons = _sanitize_reasons(raw, facts, plan)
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


def _sanitize_reasons(raw: dict, facts: dict[str, Poi],
                      plan: TripPlan | None = None) -> dict[str, str]:
    """输出后审计（§12）：①只接受已知 poi_id ②数字必须来自事实字段 ③≤30 字截断。
    违规 reason 丢弃（走模板兜底），绝不放行编造数字。

    plan 传进来时，额外放行「停留时长」和「上一段路程耗时」——这两个数也是
    行程自身算出来的（block.end-start、travel_from_prev.minutes），不是模型编的。
    不这么放，提示词要求写"停留时长"，审计又不认，写出来的理由全被丢掉。
    """
    allowed_by_poi: dict[str, set[float]] = {}
    for poi_id, p in facts.items():
        allowed_by_poi[poi_id] = set()
        for v in (p.rating, p.price_avg):
            if v is not None:
                allowed_by_poi[poi_id].add(round(float(v), 1))
                allowed_by_poi[poi_id].add(float(int(float(v))))
    if plan is not None:
        for day in plan.days:
            for b in day.blocks:
                nums = allowed_by_poi.setdefault(b.poi_id, set())
                nums.add(float(_dur_of(b)))
                if b.travel_from_prev and b.travel_from_prev.minutes:
                    nums.add(float(b.travel_from_prev.minutes))

    ok: dict[str, str] = {}
    for poi_id, text in raw.items():
        if poi_id not in facts or not isinstance(text, str):
            continue
        allowed = allowed_by_poi.get(poi_id, set())
        clean_ok = True
        for tok in _NUM_RE.findall(text):
            if float(tok) not in allowed:
                clean_ok = False
                break
        if not clean_ok:
            continue
        ok[poi_id] = text[:30]
    return ok


def _dur_of(b) -> int:
    """block 的停留分钟数（不跨午夜）。"""
    return (b.end.hour * 60 + b.end.minute) - (b.start.hour * 60 + b.start.minute)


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
