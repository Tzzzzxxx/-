# LLM provider 抽象层（设计文档 §9）
# 通道：deepseek（主力）/ mock（自测开关）。claude 留待后续。
# mock 不是"返回写死的假数据"，而是**确定性抽取 + 模板生成**：
#   它模拟 LLM 的两个职责（抽 brief / 写理由），绝不动任何事实数字——
#   mock 和真实 LLM 走同一条链路、同一套事实一致性测试。

from __future__ import annotations

import json
import logging
import re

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
           "广州", "深圳", "武汉", "长沙", "厦门", "大理", "洛阳"]
_INTERESTS = ["亲子", "美食", "历史", "自然", "夜景", "摄影", "文化"]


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
    m = re.search(r"[\u4e00-\u9fa5]*?([\u4e00-\u9fa5]{2,3}?)(?:市)?\s*(?:玩)?\d+\s*天", user)
    city = m.group(1) if m else next((c for c in _CITIES if c in user), None)
    if city:
        out["city"] = city
    m = re.search(r"(\d+)\s*天", user)
    if m:
        out["days"] = int(m.group(1))
    m = re.search(r"预算\s*(\d+)", user)
    if m:
        out["budget"] = float(m.group(1))
    m = re.search(r"带\s*(\d+)\s*岁", user)
    if m:
        out["party"] = {"adults": 1, "children": 1, "child_ages": [int(m.group(1))]}
    elif (m2 := re.search(r"带\s*(\d+)\s*个(?:小孩|孩子|娃)", user)):
        # "带2个小孩"：有数量没年龄——孩子数量直接影响亲子约束强度，必须抽出来
        out["party"] = {"adults": 1, "children": int(m2.group(1)), "child_ages": []}
    elif re.search(r"带娃|带孩子|亲子", user):
        out["party"] = {"adults": 1, "children": 1, "child_ages": []}
    if re.search(r"别太累|轻松|悠闲", user):
        out["pace"] = "relaxed"
    elif re.search(r"特种兵|紧凑|多玩", user):
        out["pace"] = "packed"
    hits = [t for t in _INTERESTS if t in user]
    if out.get("party", {}).get("children") and "亲子" not in hits:
        hits.append("亲子")  # §6.1 规则4：带娃 → interests 加"亲子"
    if hits:
        out["interests"] = hits
    return out
