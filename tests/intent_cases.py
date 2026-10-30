"""意图评测数据集（阶段0，2026-10-30 建）。

三个列表，用途不同：
- CASES：确定性层（寒暄正则/介绍守卫/启发式兜底）能独立决定的 case，
  离线硬断言——改任何路由词表必须先过这里，防止"修 A 坏 B"。
- LLM_CASES：只有 LLM 分类器能正确决定的 case。离线不跑（mock 出来的是
  mock 的准确率，没有意义），由 tests/eval/run_intent_eval.py 接真实
  deepseek 手动评测。
- KNOWN_GAPS：当前已知路由错误、但还没修的 hole（阶段1 的待办清单）。
  用"反转断言"钉住：测试断言它现在确实是错的——哪天修好了这条测试会翻红，
  提醒把该 case 挪进 CASES。工作流：翻车 case → 进 KNOWN_GAPS → 修复 →
  挪进 CASES，评测集就是账本。

字段：(text, expected_intent, has_plan, decided_by, note)
- decided_by: chitchat(寒暄正则) / guard(介绍守卫) / fallback(LLM 失败后兜底)
  / llm(只有真分类器能对)
"""

# ---------- 确定性层离线可验证 ----------
CASES: list[tuple[str, str, bool, str, str]] = [
    # --- chitchat：寒暄/身份正则，零 LLM 调用 ---
    ("你好", "chitchat", False, "chitchat", "寒暄"),
    ("哈喽", "chitchat", False, "chitchat", "寒暄"),
    ("在吗", "chitchat", False, "chitchat", "寒暄"),
    ("你是谁", "chitchat", True, "chitchat", "身份提问"),
    ("你是什么模型，你能干什么", "chitchat", True, "chitchat", "身份提问"),
    ("介绍一下你自己", "chitchat", True, "chitchat", "身份提问，不能因'介绍'进守卫"),

    # --- guard：介绍/查资料类 → search_ask（2026-10-30 真实翻车 case）---
    ("给我详细介绍下鼓浪屿，比如位置，以什么出名，到了那里能玩什么，游玩攻略",
     "search_ask", True, "guard", "10-30 用户原话，行程内地点也要现查"),
    ("详细介绍下鼓浪屿", "search_ask", True, "guard", "简称点名"),
    ("鼓浪屿在哪里", "search_ask", True, "guard", "位置类"),
    ("厦门有什么好玩的", "search_ask", False, "guard", "无行程也能查"),
    ("这个博物馆值得去吗", "search_ask", True, "guard", "值得去吗 → 现查背景再答"),

    # --- fallback：LLM 挂掉时启发式兜底也必须答对 ---
    # ask：行程结构/讲解（_looks_like_question 命中）
    ("为什么选这个博物馆", "ask", True, "fallback", "行程决策解释"),
    ("每个地点的推荐理由是什么", "ask", True, "fallback", "理由咨询"),
    ("详细介绍一下这个行程", "ask", True, "fallback", "行程结构词拦住介绍守卫"),
    ("这个行程好不好玩", "ask", True, "fallback", "行程主观咨询"),
    ("帮我介绍一下计划里的每一个地点", "ask", True, "fallback", "10-30 原始 explain case"),
    # modify：结构性修改（无问题词、无重开词 → modify）
    ("第二天去掉鼓浪屿", "modify", True, "fallback", "remove"),
    ("把博物馆换成一个公园", "modify", True, "fallback", "replace"),
    ("把餐厅移到第三天", "modify", True, "fallback", "move"),
    ("预算改成2000", "modify", True, "fallback", "budget_down"),
    ("调整一下第二天的顺序", "modify", True, "fallback", "reorder"),
    # new_trip：重开词/城市名
    ("重新规划，改去成都", "new_trip", True, "fallback", "重开词"),
    ("换一个城市，别去厦门了", "new_trip", True, "fallback", "换城"),
    ("我是从深圳出发去拉萨，你搞错了", "new_trip", True, "fallback", "10-30 方向翻车 case"),
    ("我想去成都吃火锅，玩两天", "new_trip", False, "fallback", "城市名+无行程"),
    ("西安3天带6岁孩子，预算3000", "new_trip", False, "fallback", "规划信号词拦住守卫"),
]

# ---------- 只有真实 LLM 分类器能决定（离线不跑） ----------
LLM_CASES: list[tuple[str, str, bool, str]] = [
    ("厦门最热门的景点", "search_ask", True, "原始 search_ask case，无守卫标记词"),
    ("帮我查查鼓浪屿", "search_ask", True, "查资料动词不在守卫词表"),
    ("我要改一下预算", "modify", True, "口语化修改，无结构词"),
    ("去掉一个景点吧", "modify", True, "省略宾语的修改"),
    ("麻烦帮我看看这几天的安排怎么样", "ask", True, "口语化行程咨询"),
    ("详细介绍一下计划里的每一个地点", "ask", True,
     "整体概述 → ask；10-30 首跑真实评测 MISS（deepseek 分成 search_ask），prompt 加'对象范围'规则后回归"),
    ("介绍一下下一个地点", "ask", True, "单点但问的是行程安排 → ask，不是资料查询"),
]

# ---------- 已知 hole（阶段1 待办，反转断言钉住） ----------
# (text, 应该是, has_plan, 现在离线会被判成, 原因)
KNOWN_GAPS: list[tuple[str, str, bool, str, str]] = [
    ("厦门哪里好玩", "search_ask", True, "ask",
     "'哪里好玩'不在守卫词表，'好玩'被 _looks_like_question 抢走"),
    ("鼓浪屿门票多少钱", "search_ask", True, "modify",
     "'门票多少钱'无问题词，落到 modify——查价是现查类"),
    ("曾厝垵怎么去", "search_ask", True, "modify",
     "'怎么去'不匹配 怎么[么样样] 也没进守卫"),
    ("介绍一下厦门最热门的景点", "search_ask", True, "ask",
     "'介绍'被 _looks_like_question 抢走——需要'城市名+泛景点'信号"),
    ("帮我查查厦门的美食", "search_ask", True, "new_trip",
     "'查查'不在任何词表，城市名被 _looks_like_replan 抢走"),
    ("行程概览", "ask", True, "modify",
     "概览/第几天 不在 _looks_like_question 词表"),
    ("第几天去鼓浪屿", "ask", True, "modify",
     "行程结构问句但无问题词"),
    ("谢谢", "chitchat", False, "new_trip",
     "谢谢不在寒暄正则，LLM 挂掉时落到 new_trip"),
]


def cases_by_layer(layer: str):
    return [(t, e, hp) for t, e, hp, d, _n in CASES if d == layer]
