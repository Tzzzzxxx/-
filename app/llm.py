# LLM provider 抽象层（设计文档 §9）
# 通道：deepseek（主力）/ mock（自测开关）。claude 留待后续。
# mock 不是"返回写死的假数据"，而是**确定性抽取 + 模板生成**：
#   它模拟 LLM 的两个职责（抽 brief / 写理由），绝不动任何事实数字——
#   mock 和真实 LLM 走同一条链路、同一套事实一致性测试。

from __future__ import annotations

import json
import logging
import re
from datetime import date, timedelta

import httpx

from app.config import settings

logger = logging.getLogger(__name__)


class LLMError(RuntimeError):
    """LLM 调用最终失败。调用方走降级（extract→空 patch；compose→模板文案）。"""


async def chat_json(system: str, user: str) -> dict:
    """按 provider 路由，返回解析后的 JSON dict。失败抛 LLMError。"""
    provider = settings.LLM_PROVIDER
    if provider == "mock":
        return _mock_chat_json(system, user)
    if provider == "deepseek":
        return await _deepseek_json(system, user)
    raise LLMError(f"未知 LLM_PROVIDER: {provider}（可用: mock / deepseek）")


# ---- deepseek：OpenAI 兼容协议，JSON mode ----

async def _deepseek_json(system: str, user: str) -> dict:
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{settings.DEEPSEEK_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {settings.DEEPSEEK_API_KEY}"},
                json={
                    "model": settings.LLM_MODEL,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    "response_format": {"type": "json_object"},
                    "temperature": 0,  # 抽取和措辞都不要随机性
                },
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            return json.loads(content)
    except (httpx.HTTPError, KeyError, ValueError) as e:
        raise LLMError(f"deepseek 调用失败: {type(e).__name__}: {e}") from e


# ---- mock：正则抽取 brief；compose 的 mock 走 nodes 里的模板通道 ----

_CITIES = ["西安", "成都", "杭州", "北京", "上海", "南京", "重庆", "苏州",
           "广州", "深圳", "武汉", "长沙", "厦门", "大理", "洛阳",
           "拉萨", "丽江", "桂林", "三亚", "青岛", "天津", "西宁", "银川", "贵阳",
           "昆明", "哈尔滨", "沈阳", "郑州", "福州", "济南", "合肥"]
_INTERESTS = ["亲子", "美食", "历史", "自然", "夜景", "摄影", "文化"]

# "从X出发 / 从X过来 / 从X走" —— X 是出发地，不是目的地
_ORIGIN_FROM_RE = re.compile(
    r"从([\u4e00-\u9fa5]{2,5}?)(?:市)?\s*"
    r"(?:(?:坐|乘|搭|开|自驾)?(?:车|高铁|动车|火车|飞机|航班)?\s*)?"
    r"(?:出发|走|过去|过来|来玩|来|飞)")


def guess_city(text: str) -> str | None:
    """确定性城市识别（白名单）。既是 mock 抽取的来源，也是真实 LLM
    漏抽城市时的兜底。

    2026-11-15 c10 实测：deepseek 抽到了天数/人数/预算，却漏了「广州」，
    整条链路停在"想去哪个城市"，生成率从 30/30 掉到 29/30。
    LLM 靠不住的槽位必须用确定性规则钉死。

    排除"从X出发/从X来"里的 X：那是出发地，填进 city 会让后续全链路反向
    （与 nodes._apply_direction_guard 同口径）。
    """
    m = _ORIGIN_FROM_RE.search(text)
    origin = m.group(1) if m else None
    return next((c for c in _CITIES if c in text and c != origin), None)


_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}


def guess_date(text: str, today: date | None = None) -> date | None:
    """确定性相对日期解析：今天/明天/后天/大后天/周X/下周X/M月D日。

    2026-12-20 实测：用户答"明天"，deepseek 受"不要推测日期"约束没换算，
    追问又把已经答过的"哪天出发"重问一遍。和城市一样，LLM 不稳的槽位用规则钉死。
    """
    today = today or date.today()
    t = (text or "").strip()
    if not t:
        return None
    if "大后天" in t:
        return today + timedelta(days=3)
    if "后天" in t:
        return today + timedelta(days=2)
    if re.search(r"明天|明日|明早|明晚", t):
        return today + timedelta(days=1)
    if re.search(r"今天|今日|当天", t):
        return today
    m = re.search(r"(\d{1,2})月(\d{1,2})[日号]", t)
    if m:
        mo, d = int(m.group(1)), int(m.group(2))
        try:
            cand = date(today.year, mo, d)
            if cand < today - timedelta(days=180):  # 说的大概率是明年初
                cand = date(today.year + 1, mo, d)
            return cand
        except ValueError:
            return None
    m = re.search(r"(下+个?|这|本)?(?:周|星期|礼拜)([一二三四五六日天])", t)
    if m:
        prefix = m.group(1) or ""
        wd = _WEEKDAY[m.group(2)]
        monday = today - timedelta(days=today.weekday())
        if "下" in prefix:
            return monday + timedelta(weeks=prefix.count("下"), days=wd)
        cand = monday + timedelta(days=wd)
        if not prefix and cand < today:  # 光说"周三"已过 → 指下一个周三
            cand += timedelta(days=7)
        return cand
    return None

_CN_DIGIT = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn2int(s: str) -> int:
    """中文数字 → 整数（覆盖口语区间 1~9999，够 travel 场景用）。
    「三」→3、「两」→2、「十」→10、「十五」→15、「两千」→2000。"""
    if s.isdigit():
        return int(s)
    total, cur = 0, 0
    for ch in s:
        if ch in _CN_DIGIT:
            cur = _CN_DIGIT[ch]
        elif ch == "十":
            total += (cur or 1) * 10
            cur = 0
        elif ch == "百":
            total += (cur or 1) * 100
            cur = 0
        elif ch == "千":
            total += (cur or 1) * 1000
            cur = 0
    return total + cur


# ---- 大交通票价（用户口述/填报的数字；我们没有票价事实源，绝不替用户估价）----
# 只认紧跟在大交通关键词后面的金额，避免把"高铁来深圳玩3天""预算3000"误认成票价。
_INTERCITY_COST_PATTERNS = (
    re.compile(
        r"(?:高铁|动车|火车|飞机|机票|航班|大交通|车票|票价)"
        r"(?:票|费)?(?:花了?|大约|大概|约|一共|总共|往返|来回)?\s*"
        r"([一二两三四五六七八九十百千\d]{2,6})"
        r"(?!\s*(?:个?人|天|号|日|岁|点|折|月|晚|间|张|座))\s*(?:块|元)?"
    ),
    # 关键词和金额中间夹了"票/2个人/一共"之类：必须带 元/块 才算，防误抓预算
    re.compile(
        r"(?:高铁|动车|火车|飞机|机票|航班|大交通|车票|票价)"
        r"[^，。,\n]{0,10}?"
        r"([一二两三四五六七八九十百千\d]{2,6})\s*(?:块|元)"
    ),
    # 带"几个人/往返/一共"的整单价，可不带单位
    re.compile(
        r"(?:高铁|动车|火车|飞机|机票|航班|大交通|车票|票价)"
        r"[^，。,\n]{0,8}?(?:\d+\s*个?人|往返|来回|一共|总共)"
        r"[^，。,\n]{0,4}?([一二两三四五六七八九十百千\d]{2,6})"
        r"(?!\s*(?:个?人|天|号|日|岁|点|折|月|晚|间|张|座))"
    ),
)


def extract_intercity_cost(text: str) -> float | None:
    """从用户消息里抽大交通票价（整单总价）。抽不到返回 None，不猜。"""
    for pat in _INTERCITY_COST_PATTERNS:
        m = pat.search(text or "")
        if m:
            v = _cn2int(m.group(1))
            if v >= 10:   # 两位起；低于 10 块不像城际票价，防把"2人"之类当钱
                return float(v)
    return None


def _mock_chat_json(system: str, user: str) -> dict:
    """extract_brief 用确定性正则抽取；compose 不走这里（节点里直接模板化），
    这里返回空 dict 以便 compose 判断"LLM 无输出 → 模板兜底"。"""
    if "旅行需求抽取器" in system:
        return _mock_extract(user)
    return {}


def _mock_extract(user: str) -> dict:
    """从用户消息确定性抽取。brief 是'用户明说的约束'不是事实数字，
    正则抽取不违反铁律——mock 模拟的是 LLM 的抽取行为本身。"""
    out: dict = {}
    # 出发地先认（"从广州走 / 从重庆坐高铁来"），城市兜底时排除它，防止出发地冒充目的地
    m_origin = _ORIGIN_FROM_RE.search(user)
    origin = m_origin.group(1) if m_origin else None
    # 城市：只查白名单（覆盖主流目的地）。不搞正则兜底——口语反例
    # （"不是说了三天吗"）会误抓前缀当城市名，宁可留给追问/真实 LLM
    city = next((c for c in _CITIES if c in user and c != origin), None)
    if city:
        out["city"] = city
    if origin:
        out["origin"] = origin
    gd = guess_date(user)
    if gd:
        out["date_start"] = gd.isoformat()
    # 天数：阿拉伯数字或中文数字（"3天" / "三天" / "不是说了三天吗" 都要命中）
    m = re.search(r"([一二两三四五六七八九十\d]{1,3})\s*天", user)
    if m:
        out["days"] = _cn2int(m.group(1))
    # 预算：「预算2000」/「预算两千」/「2000以内」/「两千以内」
    m = (re.search(r"预算\s*([一二两三四五六七八九十百千\d]+)", user)
         or re.search(r"([一二两三四五六七八九十百千\d]+)\s*(?:以内|块以内|元以内)", user))
    if m:
        out["budget"] = float(_cn2int(m.group(1)))
    elif (mb := re.fullmatch(
            r"\s*(?:大概|大约|差不多|预算)?\s*([一二两三四五六七八九十百千\d]{2,7})\s*"
            r"(?:块|元|左右|就行|吧|以内)?\s*", user)):
        # 追问"预算大概多少"之后，用户常只回一个钱数（"3000" / "三千左右"），
        # 整句没有"预算"二字。用 fullmatch 要求整句只有一个金额，
        # 避免把"3天"（1 位数 + 单位）误抓成预算。
        out["budget"] = float(_cn2int(mb.group(1)))
    # 人数：门票/餐饮要乘人数、住宿要算房间数，所以人数不是可选项。
    # 追问会主动问，抽取必须接住"3个人""两大一小"这类回答——
    # 之前这里只认"带N岁/带N个小孩"，成人恒为 1，问了也白问。
    adults: int | None = None
    children: int | None = None
    child_ages: list[int] = []
    # ① "两大一小" / "2大1小" / "两个大人一个孩子"（最明确，优先）
    if (mp := re.search(r"([一二两三四五六七八九十\d]+)\s*个?大(?:人)?\s*[，,、]?\s*"
                        r"([一二两三四五六七八九十\d]*)\s*个?\s*(?:小|小孩|孩子)", user)):
        adults = _cn2int(mp.group(1))
        children = _cn2int(mp.group(2)) if mp.group(2) else 1
    else:
        # ② "3个人" / "三个人" / "我们4人"；排除"人均""人多"这类非计数用法
        if (mt := re.search(r"(?:我们|一共)?\s*([一二两三四五六七八九十\d]{1,2})\s*个?人"
                            r"(?!均|多|少|手|为)", user)):
            adults = _cn2int(mt.group(1))
        elif re.search(r"一家三口", user):
            adults, children = 2, 1
        elif re.search(r"和(?:老婆|老公|媳妇|先生|太太|女朋友|男朋友)", user):
            adults = 2
    # ③ 孩子信息：带年龄的最具体，其次说数量，最后只说"带娃"
    m = re.search(r"带\s*个?\s*(\d+)\s*岁", user)
    if m:
        children = 1
        child_ages = [int(m.group(1))]
    elif (m2 := re.search(r"带\s*([一二两三四五六七八九十\d]+)\s*个(?:小孩|孩子|娃)", user)):
        children = _cn2int(m2.group(1))
    elif re.search(r"带娃|带孩子|亲子", user):
        children = 1 if children is None else children
    # 不去猜"N个人"是否已含孩子：宁可多算一人（费用偏高），也不要漏算。
    if adults is not None or children is not None:
        out["party"] = {"adults": adults or 1,
                        "children": children or 0,
                        "child_ages": child_ages}
    if re.search(r"别太累|轻松|悠闲", user):
        out["pace"] = "relaxed"
    elif re.search(r"特种兵|紧凑|多玩", user):
        out["pace"] = "packed"
    # 市内交通（影响排程路线模式与交通费口径）
    if re.search(r"地铁|公交|公共交通", user):
        out["transport"] = "transit"
    elif re.search(r"打车|出租车|包车|开车", user):
        out["transport"] = "drive"
    elif re.search(r"步行|走路", user):
        out["transport"] = "walk"
    # 大交通：怎么到达目的地城市
    if re.search(r"高铁|动车|火车", user):
        out["intercity"] = "rail"
    elif re.search(r"飞机|航班|飞过去", user):
        out["intercity"] = "flight"
    elif re.search(r"自驾|开车过去|自己开车", user):
        out["intercity"] = "drive"
    # 大交通花费：用户自己报的数（我们没有票价事实源，绝不替用户估价）
    cost = extract_intercity_cost(user)
    if cost is not None:
        out["intercity_cost"] = cost
    # 出发城市已在上面用 _ORIGIN_FROM_RE 抽过（origin），这里不再重复匹配
    hits = [t for t in _INTERESTS if t in user]
    if out.get("party", {}).get("children") and "亲子" not in hits:
        hits.append("亲子")  # §6.1 规则4：带娃 → interests 加"亲子"
    if hits:
        out["interests"] = hits
    return out
