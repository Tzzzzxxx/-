# -*- coding: utf-8 -*-
"""以学校《考试答题纸》为封面模板，生成期末大作业论文 docx。

用法（项目根目录）：
    隔离环境 python paper/build_paper.py
输入：
    模板  C:/Users/TZX/xwechat_files/.../考试答题纸.docx
    docs/figs/fig0_architecture.png（本脚本自动生成）+ fig1~3（tests/eval/plots.py 生成）
输出：
    paper/大作业论文.docx
"""

from __future__ import annotations

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch

from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

ROOT = Path(__file__).resolve().parents[1]
FIGS = ROOT / "docs" / "figs"
TEMPLATE = Path(
    r"C:\Users\TZX\xwechat_files\wxid_aw4894o7kook22_725d\msg\file\2026-12\考试答题纸.docx"
)
OUT = ROI = Path(__file__).resolve().parent / "大作业论文.docx"

INK = "#1F2937"
BLUE = "#2F6BE0"
MUTED = "#6B7280"


# --------------------------------------------------------------------------- #
# 一、系统架构图（matplotlib）
# --------------------------------------------------------------------------- #
def _font() -> None:
    for cand in ("Microsoft YaHei", "SimHei", "Noto Sans CJK SC"):
        try:
            font_manager.findfont(cand, fallback_to_default=False)
        except Exception:
            continue
        plt.rcParams["font.sans-serif"] = [cand, "DejaVu Sans"]
        break
    plt.rcParams["axes.unicode_minus"] = False


def draw_architecture(out_path: Path) -> None:
    _font()
    fig = plt.figure(figsize=(11.4, 6.0), dpi=200)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, 100)
    ax.set_ylim(-1.5, 62)
    ax.axis("off")

    style = {
        "llm": ("#DCE9FB", "#2F6BE0", "#123C8C"),
        "rule": ("#FFFFFF", "#5B6472", INK),
        "data": ("#F1F3F5", "#9AA7B8", "#374151"),
        "container": ("#FBFCFE", "#C3CCDA", None),
    }

    def box(x, y, w, h, title, sub="", kind="rule", tsize=10.2, ssize=8.4, lw=1.2):
        fc, ec, tc = style[kind]
        ax.add_patch(
            FancyBboxPatch(
                (x, y), w, h,
                boxstyle="round,pad=0,rounding_size=0.9",
                linewidth=lw, edgecolor=ec, facecolor=fc, zorder=2,
            )
        )
        if sub:
            ax.text(x + w / 2, y + h - 2.6, title, ha="center", va="center",
                    fontsize=tsize, fontweight="bold", color=tc or INK, zorder=3)
            ax.text(x + w / 2, y + (h - 4.2) / 2 - 0.3, sub, ha="center", va="center",
                    fontsize=ssize, color=tc or INK, linespacing=1.45, zorder=3)
        else:
            ax.text(x + w / 2, y + h / 2, title, ha="center", va="center",
                    fontsize=tsize, color=tc or INK, zorder=3)

    def arrow(p1, p2, dashed=False, color="#4B5563"):
        ax.add_patch(
            FancyArrowPatch(
                p1, p2, arrowstyle="-|>", mutation_scale=13,
                linewidth=1.25, color=color, zorder=4,
                linestyle=(0, (4, 3)) if dashed else "-",
                shrinkA=0, shrinkB=0,
            )
        )

    # 接入层
    box(2, 52, 96, 8, "", kind="data")
    ax.text(50, 57.6, "接入层：web 前端（原生 HTML/JS，对话 + 行程双栏）→ FastAPI",
            ha="center", va="center", fontsize=10.2, fontweight="bold", color=INK, zorder=3)
    ax.text(50, 54.4,
            "POST /api/chat（SSE 流式）· GET /api/trip · POST /api/trip/{id}/patch · GET /api/poi/{id}",
            ha="center", va="center", fontsize=8.4, color="#374151", zorder=3)

    # 编排层容器
    box(1.5, 25, 97, 24, "", kind="container", lw=1.0)
    ax.text(3.2, 46.6, "编排层：LangGraph 工作流（5 节点主链 + 1 个修改支路）",
            ha="left", va="center", fontsize=9.6, fontweight="bold", color="#1E4FA8", zorder=3)

    nodes = [
        ("extract_brief", "（LLM）\n自然语言 → PlanningBrief", "llm"),
        ("recall_memory", "（SQLite）\n偏好记忆 · 14 天半衰期", "data"),
        ("ranker", "（规则）\n硬过滤 · 加权排序\n天气修正 · kid_boost", "rule"),
        ("scheduler", "（规则）\n时间轴排程 · 午晚餐\n营业时间感知", "rule"),
        ("compose", "（LLM）\n只写推荐理由\n不产生任何事实数字", "llm"),
    ]
    x0, w, gap, y = 3.2, 15.8, 4.0, 29.5
    h = 14.5
    xs = []
    for i, (title, sub, kind) in enumerate(nodes):
        x = x0 + i * (w + gap)
        xs.append(x)
        box(x, y, w, h, title, sub, kind=kind, tsize=9.8, ssize=8.0)
        if i:
            arrow((x - gap + 0.15, y + h / 2), (x - 0.15, y + h / 2))

    # 修改支路
    box(26, 14.2, 48, 8.8,
        "patch_plan（规则）：结构化增量修改",
        "remove / replace / move / reorder / budget_down\n由 POST /api/trip/{id}/patch 触发",
        kind="rule", tsize=9.4, ssize=7.9)
    arrow((50, 25), (50, 22.6), dashed=True)

    # 事实与存储层
    facts = [
        ("高德 POI 搜索", "景点 / 餐饮 / 类目 / 营业时间"),
        ("高德路径规划", "距离与通行时间"),
        ("高德天气", "失败降级返回 None"),
        ("SQLite 偏好记忆", "衰减权重 · 评测用独立空库"),
    ]
    fx0, fw, fgap, fy, fh = 2.0, 22.5, 2.0, 2.5, 8.0
    for i, (title, sub) in enumerate(facts):
        x = fx0 + i * (fw + fgap)
        box(x, fy, fw, fh, title, sub, kind="data", tsize=9.4, ssize=7.9)

    arrow((20, fy + fh), (20, 25))
    arrow((80, fy + fh), (80, 25))
    ax.text(50, 11.9, "工具事实与偏好记忆注入编排层", ha="center", va="center",
            fontsize=8.4, color="#374151", zorder=3)

    ax.text(2, -0.9, "浅蓝 = LLM 节点　　白色 = 规则引擎　　灰色 = 外部工具 / 存储",
            ha="left", va="center", fontsize=8.2, color=MUTED)

    fig.savefig(out_path, dpi=200, facecolor="white")
    plt.close(fig)


# --------------------------------------------------------------------------- #
# 二、docx 写入辅助
# --------------------------------------------------------------------------- #
def set_run(run, east="宋体", ascii_="Times New Roman", size=12, bold=False, color=None, italic=False):
    run.font.name = ascii_
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.append(rfonts)
    rfonts.set(qn("w:ascii"), ascii_)
    rfonts.set(qn("w:hAnsi"), ascii_)
    rfonts.set(qn("w:eastAsia"), east)
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.italic = italic
    if color:
        run.font.color.rgb = RGBColor.from_string(color)


def add_par(doc, text="", east="宋体", size=12, bold=False, align=None, indent=True,
            before=0, after=0, line=1.5, color=None, style=None):
    p = doc.add_paragraph(style=style) if style else doc.add_paragraph()
    pf = p.paragraph_format
    pf.line_spacing = line
    pf.space_before = Pt(before)
    pf.space_after = Pt(after)
    if indent:
        pf.first_line_indent = Pt(size * 2)
    if align is not None:
        p.alignment = align
    if text:
        r = p.add_run(text)
        set_run(r, east=east, size=size, bold=bold, color=color)
    return p


def _set_outline(p, lvl):
    pPr = p._p.get_or_add_pPr()
    el = OxmlElement("w:outlineLvl")
    el.set(qn("w:val"), str(lvl))
    pPr.append(el)


def heading1(doc, text):
    p = add_par(doc, text, east="黑体", size=14, bold=False, indent=False, before=12, after=6, line=1.3)
    p.paragraph_format.keep_with_next = True
    _set_outline(p, 0)
    return p


def heading2(doc, text):
    p = add_par(doc, text, east="黑体", size=12, bold=False, indent=False, before=6, after=3, line=1.3)
    p.paragraph_format.keep_with_next = True
    _set_outline(p, 1)
    return p


def add_toc(doc):
    """插入 TOC 目录域（Word/WPS 打开时更新域即可生成页码）。"""
    p = doc.add_paragraph()
    p.paragraph_format.line_spacing = 1.5
    r = p.add_run()
    fld = OxmlElement("w:fldChar")
    fld.set(qn("w:fldCharType"), "begin")
    fld.set(qn("w:dirty"), "true")
    r._r.append(fld)

    r2 = p.add_run()
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = r' TOC \o "1-3" \h \z \u '
    r2._r.append(instr)

    r3 = p.add_run()
    sep = OxmlElement("w:fldChar")
    sep.set(qn("w:fldCharType"), "separate")
    r3._r.append(sep)

    r4 = p.add_run("（请在 Word / WPS 中右键此处选择“更新域”生成目录）")
    set_run(r4, east="宋体", size=10.5, color="808080")

    r5 = p.add_run()
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    r5._r.append(end)

    # 打开文档时提示更新域
    settings = doc.settings.element
    uf = settings.find(qn("w:updateFields"))
    if uf is None:
        uf = OxmlElement("w:updateFields")
        settings.append(uf)
    uf.set(qn("w:val"), "true")


def setup_margins(sec):
    sec.top_margin = Cm(2.5)
    sec.bottom_margin = Cm(2.5)
    sec.left_margin = Cm(2.5)
    sec.right_margin = Cm(2.5)


def add_body(doc, text):
    return add_par(doc, text, east="宋体", size=12, indent=True, line=1.5, after=0)


def _borders(table):
    tblPr = table._tbl.tblPr
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:val"), "single")
        el.set(qn("w:sz"), "4")
        el.set(qn("w:space"), "0")
        el.set(qn("w:color"), "808080")
        borders.append(el)
    anchor = None
    for tag in ("w:shd", "w:tblLayout", "w:tblCellMar", "w:tblLook", "w:tblCaption"):
        anchor = tblPr.find(qn(tag))
        if anchor is not None:
            break
    if anchor is not None:
        anchor.addprevious(borders)
    else:
        tblPr.append(borders)


def add_table(doc, caption, headers, rows, widths, left_cols=(), size=10.5):
    cap = add_par(doc, caption, east="宋体", size=10.5, bold=True,
                  align=WD_ALIGN_PARAGRAPH.CENTER, indent=False, before=6, after=3, line=1.2)
    cap.paragraph_format.keep_with_next = True

    t = doc.add_table(rows=1 + len(rows), cols=len(headers))
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    t.autofit = False
    _borders(t)
    for ci, wcm in enumerate(widths):
        t.columns[ci].width = Cm(wcm)
    for ri in range(len(rows) + 1):
        for ci in range(len(headers)):
            cell = t.cell(ri, ci)
            cell.width = Cm(widths[ci])
            p = cell.paragraphs[0]
            p.paragraph_format.space_before = Pt(1.5)
            p.paragraph_format.space_after = Pt(1.5)
            p.paragraph_format.line_spacing = 1.15
            p.alignment = WD_ALIGN_PARAGRAPH.LEFT if (ci in left_cols and ri > 0) else WD_ALIGN_PARAGRAPH.CENTER
            text = headers[ci] if ri == 0 else rows[ri - 1][ci]
            r = p.add_run(str(text))
            set_run(r, east="宋体", size=size, bold=(ri == 0))
            if ri == 0:
                tcPr = cell._tc.get_or_add_tcPr()
                shd = OxmlElement("w:shd")
                shd.set(qn("w:val"), "clear")
                shd.set(qn("w:fill"), "E9EDF4")
                tcPr.append(shd)
    # 表头跨页重复
    trPr = t.rows[0]._tr.get_or_add_trPr()
    th = OxmlElement("w:tblHeader")
    th.set(qn("w:val"), "true")
    trPr.append(th)
    add_par(doc, "", size=6, indent=False, line=1.0)


def add_figure(doc, caption, filename, width_cm=15.0):
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_before = Pt(6)
    p.paragraph_format.space_after = Pt(3)
    p.paragraph_format.keep_with_next = True
    p.add_run().add_picture(str(FIGS / filename), width=Cm(width_cm))
    add_par(doc, caption, east="宋体", size=10.5, bold=True,
            align=WD_ALIGN_PARAGRAPH.CENTER, indent=False, after=6, line=1.2)


def fill_cell(cell, text, size=12, align=WD_ALIGN_PARAGRAPH.CENTER, bold=False):
    p = cell.paragraphs[0]
    for r in list(p.runs):
        r.text = ""
    p.alignment = align
    r = p.add_run(text)
    set_run(r, east="楷体_GB2312", ascii_="Times New Roman", size=size, bold=bold)


def fill_cover(doc):
    # 学年度与学期
    for p in doc.paragraphs:
        if "学年度第" not in p.text:
            continue
        prev_hit = False
        for r in p.runs:
            if r.text == "二○":
                r.text = "二○二六"
            elif r.text == "～二○":
                r.text = "～二○二七"
            elif "学年度第" in r.text:
                r.text = "学年度第一"
                prev_hit = True
            elif prev_hit and not r.text.strip():
                r.text = ""
            else:
                prev_hit = False
    tbl = doc.tables[0]
    values = {
        "课程编号": "IB00308",
        "课程名称": "人工智能导论",
        "姓名": "陶振兴",
        "专业年级": "数据科学与大数据技术 2024 级",
        "题目：": "基于工具调用与规则引擎的旅游规划智能体",
    }
    labels = {"课程编号", "课程名称", "主讲教师", "姓名", "学    号", "专业年级", "题目："}
    for row in tbl.rows:
        cells, seen = [], set()
        for c in row.cells:
            if id(c._tc) not in seen:
                seen.add(id(c._tc))
                cells.append(c)
        for i, c in enumerate(cells):
            key = c.text.strip()
            # 标签可能是 "题目：" 或 "学    号"
            norm = key.replace(" ", "").replace("　", "")
            hit = None
            for k in labels:
                if norm == k.replace(" ", "").replace("　", ""):
                    hit = k
                    break
            if hit and hit in values and i + 1 < len(cells):
                nxt = cells[i + 1]
                if not nxt.text.strip():
                    fill_cell(nxt, values[hit], size=12 if hit != "题目：" else 12)


# --------------------------------------------------------------------------- #
# 三、正文
# --------------------------------------------------------------------------- #
def build_docx():
    FIGS.mkdir(parents=True, exist_ok=True)
    draw_architecture(FIGS / "fig0_architecture.png")

    doc = Document(str(TEMPLATE))
    fill_cover(doc)

    # ---- 目录页 ----
    sec_toc = doc.add_section(WD_SECTION.NEW_PAGE)
    setup_margins(sec_toc)
    add_par(doc, "目　录", east="黑体", size=16, align=WD_ALIGN_PARAGRAPH.CENTER,
            indent=False, before=0, after=14, line=1.3)
    add_toc(doc)

    # ---- 正文 ----
    sec = doc.add_section(WD_SECTION.NEW_PAGE)
    setup_margins(sec)
    add_par(doc, "基于工具调用与规则引擎的旅游规划智能体", east="黑体", size=18, bold=False,
            align=WD_ALIGN_PARAGRAPH.CENTER, indent=False, before=0, after=4, line=1.25)
    add_par(doc, "A Tool-Augmented LLM Agent with Rule-Based Scheduling for Urban Day-Trip Planning",
            east="宋体", size=10.5, align=WD_ALIGN_PARAGRAPH.CENTER, indent=False,
            after=4, line=1.2, color="595959")
    add_par(doc, "陶振兴（组长）　黄俊伟", east="宋体", size=10.5,
            align=WD_ALIGN_PARAGRAPH.CENTER, indent=False, after=2, line=1.2)
    add_par(doc, "深圳技术大学　数据科学与大数据技术", east="宋体", size=10.5,
            align=WD_ALIGN_PARAGRAPH.CENTER, indent=False, after=8, line=1.2, color="595959")

    # ---- 摘要 ----
    p = doc.add_paragraph()
    p.paragraph_format.line_spacing = 1.4
    p.paragraph_format.space_after = Pt(4)
    p.paragraph_format.first_line_indent = Pt(21)
    r = p.add_run("摘要：")
    set_run(r, east="黑体", size=10.5, bold=True)
    r = p.add_run(
        "大语言模型（LLM）直接生成行程时，很容易把景点、营业时间、门票和距离写错，因为这些内容只能靠参数记忆去猜。本文实现的 Trip Agent v2 面向市内一日游：用 LangGraph 串起六个节点，LLM 只出现在需求抽取（extract_brief）与推荐理由生成（compose）两处，不接触任何数字；景点召回、加权排序、营业时间感知排程与预算控制交给规则引擎，名称、坐标、价格、耗时、天气等字段一律取自高德 Web 服务的 POI、路径规划与天气接口。系统还实现了基于 SQLite 的衰减偏好记忆（14 天半衰期）、五种结构化增量修改，以及多轮槽位追问、指代消解和分项透明的费用说明。评测方面，构造 30 条端到端用例，覆盖无预算、预算紧张、暴雨、带娃、非热门城市等场景，以行程生成率、事实一致率、约束满足率（预算、天数、闭馆、儿童适宜四个维度）与落选解释覆盖率四项指标，配合共享事实审计器自动判定。接入 DeepSeek 实测，30 条用例全部生成成功，事实一致率与约束满足率均为 100%，441 条落选解释全部给出原因；耗时中位 8.6 s，P95 36.8 s。参数扫描发现，把亲子类目加成 kid_boost 从 0 调到 0.7，约束满足率可从 73% 升至 100%；消融实验中，关闭营业时间对齐少 43 个百分点，关闭亲子加成少 7 个百分点，关闭预算硬过滤则没有变化，原因是用例尚未触达该层边界。结果说明，把事实来源从模型转移到工具与规则，是抑制规划类智能体事实幻觉的一条可验证路径。",
        )
    set_run(r, east="宋体", size=10.5)

    p = doc.add_paragraph()
    p.paragraph_format.line_spacing = 1.4
    p.paragraph_format.space_after = Pt(10)
    p.paragraph_format.first_line_indent = Pt(21)
    r = p.add_run("关键词：")
    set_run(r, east="黑体", size=10.5, bold=True)
    r = p.add_run("大语言模型；智能体；工具调用；规则引擎；行程规划；事实一致性")
    set_run(r, east="宋体", size=10.5)

    # ---- 1 引言 ----
    heading1(doc, "1　引言")
    add_body(doc,
        "随着 LLM 推理与工具调用能力的成熟，旅行规划成了智能体落地最典型的场景之一：用户用自然语言说明城市、天数、预算、同行人和喜好，系统要返回一份可执行的逐时段行程。行程规划的输出和开放域文本不同，里面全是硬事实——景点名称与坐标、营业时间、门票价格、两点间的距离与通行时间、当日天气。这些内容错一处，轻则行程作废，重则影响出行安全与体验。问题在于，让 LLM 一次写完行程，它只能依靠参数化记忆去估：可能把已闭馆的景点排进上午，把门票价格写错，或者编造一家不存在的店铺，而用户当场很难察觉。")
    add_body(doc,
        "常见的补救办法集中在提示词层面：告诉模型“只写确定的信息”，或者把检索结果塞进上下文。这终究是软约束。模型可以违反，违反了也不容易自动判出来，更谈不上统计。本文想回答的是：能不能从系统结构上想办法，让 LLM 参与规划过程，却没有机会编出事实数字？")
    add_body(doc,
        "为此我们实现旅游规划智能体 Trip Agent v2，做了三件事。用 LangGraph 编排六节点工作流，LLM 只在需求抽取和推荐理由生成两处出现，选景、排序、排程、预算控制都交给规则引擎，事实字段全部来自高德 Web 服务；写了共享事实审计器和四维约束检查器，把“不编造”变成机器能判的指标，并配了 30 条覆盖典型与边界场景的端到端用例；在真实 DeepSeek 调用下跑完评测，再用排序参数扫描和消融实验看每个规则层贡献了多少，同时把用例饱和、预算层没被触达这些短板如实写出来。")

    # ---- 2 相关工作 ----
    heading1(doc, "2　相关工作")
    heading2(doc, "2.1　工具增强的 LLM 智能体")
    add_body(doc,
        "ReAct[1] 的思路是交替生成推理轨迹和动作，把环境观察写回上下文，让模型在推理途中调用外部工具；Toolformer[2] 则用自监督的方式让模型自己学会何时调用什么 API、参数怎么填。再往后，Function Calling 把工具的定义、参数与返回值标准化，模型在受约束的格式里发起请求，结果再注入上下文。这些工作定下了一个分工：工具出事实，模型管语言。本文沿用这个分工，但把界限再推了一步——行程里的数值不经过模型输出，而由确定性规则引擎直接组装，模型从结构上就没有写错数字的机会。")
    heading2(doc, "2.2　可控编排与结构化输出")
    add_body(doc,
        "思维链提示[3]说明，把推理拆成步骤能明显改善模型在复杂任务上的表现，但一次生成整段长文本，中间状态不受控制。LangGraph[4] 用显式状态图编排多节点流程，模型节点之间可以插入确定性代码、分支与校验，适合要审计、要回滚的业务链路；Pydantic[8] 这类结构化输出工具则把模型输出的字段和类型卡死。本文借这两样东西，把规划过程拆成六个职责单一的节点，用 PlanningBrief 约束抽取结果，每一步的输入输出都是看得见的中间状态。")
    heading2(doc, "2.3　幻觉评测")
    add_body(doc,
        "Ji 等[5] 系统梳理过自然语言生成中幻觉的类型、成因和测法，其中一条结论是，事实性评估必须拿外部知识源来对照。现有评测大多依赖人工抽查或让另一个模型当裁判，成本高，也很难塞进日常的开发迭代。我们在系统内部放了一个共享事实审计器，直接拿工具返回的结果比对行程里的每个数值字段。这样一来，事实一致率每次评测都能自动重算，不必等一次性的抽样结论。")

    # ---- 3 系统设计 ----
    heading1(doc, "3　系统设计与实现")
    heading2(doc, "3.1　总体架构")
    add_body(doc,
        "系统分三层：接入层、编排层、事实与存储层，结构见图 1。接入层是一个原生 HTML/JS 写的前端加 FastAPI 服务，前端左右分栏，左边聊天，右边行程；后端提供会话创建（POST /api/session）、对话（POST /api/chat，SSE 流式返回）、行程查询（GET /api/trip/{session_id}）、结构化修改（POST /api/trip/{session_id}/patch）和 POI 详情等接口。编排层是基于 LangGraph 的有向工作流，主链五个节点，另有一个修改支路。事实与存储层包了高德 Web 服务[7] 的 POI 搜索、路径规划、天气查询三类工具，以及 SQLite 偏好记忆库。外部调用统一经过 Semaphore 限并发并带失败重试；天气查不到就降级返回空值，不卡住主流程。")
    add_figure(doc, "图1　系统总体架构（浅蓝为 LLM 节点，白色为规则引擎，灰色为外部工具与存储）",
               "fig0_architecture.png", width_cm=15.2)

    heading2(doc, "3.2　LangGraph 工作流")
    add_body(doc,
        "一次规划从用户的自然语言请求开始，到一份结构化的行程（policy plan）结束。主链顺序是 extract_brief → recall_memory → ranker → scheduler → compose。用户说“把下午提前”“换掉某一站”这类修改时，请求走 patch_plan 支路，只改指定的位置。各节点做什么、怎么实现、用不用 LLM，列在表 1。")
    add_table(doc, "表1　工作流节点职责",
        ["节点", "实现方式", "输入 → 输出", "是否调用 LLM"],
        [
            ["extract_brief", "LLM + 结构化校验", "自然语言请求 → PlanningBrief（城市、天数、预算、同行人、兴趣、节奏）", "是"],
            ["recall_memory", "SQLite 读取", "用户标识 → 带衰减权重的历史偏好", "否"],
            ["ranker", "规则引擎", "候选 POI 池 + 需求 + 偏好 + 天气 → 排序结果与落选原因", "否"],
            ["scheduler", "规则引擎", "排序结果 → 带时段、用餐与营业时间约束的行程", "否"],
            ["compose", "LLM", "事实字段 + 行程骨架 → 推荐理由文本（不含数字事实）", "是"],
            ["patch_plan", "规则引擎", "修改指令 + 当前行程 → 新增量行程", "否"],
        ],
        widths=[2.6, 3.1, 7.3, 2.0], left_cols=(2,), size=9.5)

    heading2(doc, "3.3　“LLM 不产事实”的约束设计")
    add_body(doc,
        "整个系统里 LLM 只出现在两个地方，另有三层设计让它碰不到事实数字。需求抽取节点的输出被 PlanningBrief 模型框死，只有城市、天数、预算、同行人、兴趣、节奏这些意图字段，不装任何景点或价格；行程的基本单元 Block 只存 poi_id 和时间范围，前端要显示的名称、地址、门票、建议游玩时长、营业时间，全部由事实层按 poi_id 回填，引用完整性由模型结构保证；推荐理由节点拿到的是一组事实字段，只让它写说明文字，不要求也不允许它给出新数字。这样一来，行程里的每个数字只有高德工具返回值这一个出处。共享事实审计器（tests/eval/audit.py）就照这个来源逐项核对，对上的比例就是后面的事实一致率。")

    heading2(doc, "3.4　规则排序与营业时间感知排程")
    add_body(doc,
        "ranker 先做硬过滤：超出预算上限、处于闭馆状态、不符合类目约束的 POI 直接出局，剩下的按五个维度加权打分排序。基线权重是偏好 0.30、质量 0.25、距离 0.20、新颖度 0.15、预算适配 0.10，再叠加天气修正和亲子类目加成（kid_boost）。每个被过滤或落选的 POI 都留一句能读的原因，前端可以展开查看，落选解释覆盖率量的就是这件事有没有做全。scheduler 拿到排序结果后往时间轴上放游览块和午、晚餐，要求整个游览块落在确证的营业区间内，别出现“人到了门没开”的安排。这个约束不是一开始就有的：首轮实现没考虑营业时间，30 条用例的约束满足率只有 67%；给排程器补上营业时间感知之后，才到 100%。这前后差距，就是后文消融 A 要检验的模块。")

    heading2(doc, "3.5　偏好记忆、增量修改与流式交互")
    add_body(doc,
        "偏好记忆存在 SQLite 里，按 14 天半衰期做指数衰减，旧偏好会逐渐减权，免得一次随口提到的东西长期占着推荐位。评测时数据库指向一份独立的空库，防止开发和验收期间写进去的数据混进来，这一点是开发中真踩过的坑。增量修改支持 remove（删除）、replace（替换）、move（前移/后移）、reorder（重排）、budget_down（降档）五种操作，只动被点名的那部分，不重新生成整份行程，用户已经认可的其余安排原样保留。对话接口走 SSE 流式返回，首 token 一到就开始渲染，缩短等待感。")

    heading2(doc, "3.6　多轮追问、指代消解与费用口径")
    add_body(doc,
        "实际使用中，用户很少一次把所有条件说清，往往分几轮补充，还常用“这个餐厅”“再换一个”这样的指代。会话状态里给每个槽位记了追问次数（ask_attempts）和本轮待答项（pending_asks）：一次只问一组互相关联的问题，下一轮只看没答的那几项补问，不会因为用户只答了一半就按默认值往下走。对“明天”“后天”这类相对日期做确定性解析，抽取出发地时再加一道方向守卫，免得“从重庆坐高铁来”把目的地成都改成重庆。")
    add_body(doc,
        "“这个餐厅”“第一天上午换个博物馆”这类指令，系统用 last_focus 记住当前在聊的对象，指代优先指向它；上一轮搜索结果只剩一个候选时，直接把这个候选提为焦点；空会话里冒出“这个餐厅”，系统不猜，先追问在哪个城市，并用 pending_search 暂存查询条件。做增量替换时会记下已经换掉的 POI（retired_poi_ids），下一次把它排除掉，避免在仅有的两个候选之间来回打转；目标时段实在排不进，就先补排晚餐，或者退到最近的同类型餐厅。")
    add_body(doc,
        "费用一律按“已计入 / 待核实”分开列：门票、餐饮这类工具给了价格的项目算进预计花费；住宿按城市等级和档位给参考价，大交通让用户手填票价，没填就明确标“未含”，房价和票价都不编。前端的费用卡片和预算剩余出自同一个预算服务，不会再出现“预计花费远小于预算”或卡片前后口径打架的情况。上面这些问题都是真实测试里一个个冒出来的，修完都补了回归测试，仓库现有 306 个测试。")

    heading2(doc, "3.7　工程实现与可复现性")
    add_body(doc,
        "系统基于 Python 3.13、FastAPI、LangGraph、DeepSeek[6]（OpenAI 兼容协议）、SQLite 和 pytest 实现，仓库里有 306 个单元与集成测试、30 条端到端评测用例。为方便复现，设 LLM_PROVIDER=mock 时两处 LLM 调用换成固定桩，不需要任何 API Key 就能跑通整条链路和全部测试；高德接口的响应录成了 fixtures，既能离线回放，评测也不会被第三方服务的波动带偏。")

    # ---- 4 实验方法与设置 ----
    heading1(doc, "4　实验方法与设置")
    heading2(doc, "4.1　评测用例集")
    add_body(doc,
        "评测集在 tests/eval/cases.jsonl，共 30 条，按几个维度挑了典型与边界请求。按同行人分，亲子 14 条、非亲子 16 条；按天数分，1 天 15 条、2–3 天 15 条；按天气分，不可用 15 条、晴 8 条、雨 7 条；按预算分，有预算 9 条、无预算 21 条。标签里还包括无兴趣偏好、预算紧张、暴雨、带 2 个孩子、非热门城市、慢节奏等情形。出发日期统一固定为 2026-11-01，保证不同配置之间可比。")

    heading2(doc, "4.2　运行环境与对照设置")
    add_body(doc,
        "全文有三组实验，用途不同，运行环境和对照方式见表 2。需要说明的是，三组实验的模型环境并不一样：端到端主评测开真实 DeepSeek，参数扫描和消融则跑离线或固定桩，目的是把外部不确定性隔离开，单独看规则层与参数起没起作用。三组数字各答各的问题，不能当成同一条件下的联合对比。")
    add_table(doc, "表2　三组实验的环境与用途",
        ["实验", "LLM 环境", "事实与天气来源", "回答的问题"],
        [
            ["端到端主评测（eval）", "DeepSeek deepseek-chat", "真实高德 POI/路径 + 受控注入天气", "完整系统在真实模型下的端到端表现"],
            ["排序权重扫描（tuning）", "离线候选池（不调用 LLM）", "离线 POI 候选池", "排序权重 kid_boost 对约束满足率的影响"],
            ["消融实验（ablation）", "mock 固定桩", "真实高德 POI/路径 + 受控注入天气", "各规则模块对约束满足率的边际贡献"],
        ],
        widths=[3.6, 3.6, 4.6, 3.2], left_cols=(0, 3), size=9.5)

    heading2(doc, "4.3　评价指标")
    add_body(doc,
        "五项指标都能用仓库里的脚本自动算，定义见表 3。事实一致率看的是“数字对不对得上事实源”，约束满足率看的是“行程能不能执行”，一个管可信，一个管可用。")
    add_table(doc, "表3　评价指标定义",
        ["指标", "定义与计算方式"],
        [
            ["行程生成率", "成功产出结构合法行程的用例数 / 总用例数"],
            ["事实一致率", "审计器核对行程中每个数值字段（时间、价格、时长、距离等）与工具返回事实一致的比例"],
            ["约束满足率", "在预算、天数、闭馆、儿童适宜四个维度均不违规的用例占比"],
            ["落选解释覆盖率", "被过滤或落选的 POI 中附带可读原因的占比"],
            ["端到端延迟", "从请求发出到行程返回的总耗时，报告最小值、中位数、P95 与最大值"],
        ],
        widths=[3.8, 11.2], left_cols=(0, 1), size=9.8)

    heading2(doc, "4.4　消融与参数扫描设置")
    add_body(doc,
        "消融遵循“只关系统、不关评测器”的原则：每次只关一个规则模块，约束检查器 plan_checks.py 的四维判定逻辑原封不动，这样各组指标才是同一个口径。参数扫描时其余权重固定在基线，只动 kid_boost，取值 0.0、0.3、0.4、0.5、0.6、0.7、0.8，看约束满足率怎么变、在哪儿进入平台期。")

    # ---- 5 结果与分析 ----
    heading1(doc, "5　结果与分析")
    heading2(doc, "5.1　端到端主评测")
    add_body(doc,
        "在真实 DeepSeek 调用下，30 条用例的端到端结果见表 4：全部用例都生成了行程，事实一致率、约束满足率与落选解释覆盖率均为 100%，441 条落选解释逐条有原因，延迟中位 8.6 s，P95 为 36.8 s。")
    add_table(doc, "表4　端到端评测结果（30 条用例，LLM=DeepSeek）",
        ["指标", "结果"],
        [
            ["行程生成率", "30 / 30（100%）"],
            ["事实一致率", "30 / 30（100%）"],
            ["约束满足率（四维度）", "30 / 30（100%）"],
            ["落选解释覆盖率", "441 / 441（100%）"],
            ["端到端延迟", "中位 8.6 s；P95 36.8 s；最短 3.1 s；最长 51.2 s"],
        ],
        widths=[5.2, 9.8], left_cols=(0, 1), size=10)
    add_body(doc,
        "事实一致率 100% 不是调参调出来的，是 3.3 节那套架构约束的自然结果：模型不产数字，审计器想查违规也无从查起。约束满足率则对实现缺陷很敏感。首轮运行时这个指标是 67%，违规基本都出在游览块跨过闭馆时间；排程器补上营业时间感知后才到 100%。逐条用例的耗时见图 2，最短 3.1 s，最长 51.2 s。最短的 c16 是一天、无预算、候选池较小的用例；最长的 c28 用了 51.2 s，候选多、需要多轮工具调用，推荐理由也写得长。延迟的大头在高德网络请求和两次 LLM 调用，本地规则计算占不了多少。")
    add_figure(doc, "图2　30 条端到端用例的耗时分布（按耗时升序，数据来源：docs/eval.md）",
               "fig2_latency.png", width_cm=15.0)

    heading2(doc, "5.2　排序权重扫描与亲子加成")
    add_body(doc,
        "排序器参数扫描的结果见表 5 与图 3。三组候选里，基线（kid_boost=0）和兴趣强化组的约束满足率都是 73%，违规全在“儿童适宜”这一维，30 条里通过了 22 条；换成 kid_boost=0.7 的带娃加成组后到了 100%，提高 27 个百分点。固定其余权重，kid_boost 从 0 加到 0.7，约束满足率依次是 73%、83%、90%、93%、97%、100%，到 0.8 仍是 100%，0.7 就是平台期的起点。")
    add_table(doc, "表5　排序权重方案对比（30 条离线用例）",
        ["参数组", "w_pref", "w_quality", "w_proximity", "w_novelty", "w_budget", "kid_boost", "约束满足率"],
        [
            ["A-基线", "0.30", "0.25", "0.20", "0.15", "0.10", "0.0", "73%"],
            ["B-带娃加成", "0.30", "0.25", "0.20", "0.15", "0.10", "0.7", "100%"],
            ["C-兴趣强化", "0.45", "0.20", "0.15", "0.10", "0.10", "0.0", "73%"],
        ],
        widths=[2.4, 1.5, 1.7, 2.0, 1.8, 1.8, 1.7, 2.1], size=9.5)
    add_body(doc,
        "这个结果来自真实表达里挺常见的一种情况：用户说了“带孩子”，却没提任何兴趣关键词。需求抽取器漏掉兴趣是可以预料的情形，这时基线只能靠通用权重排序，评分高、离得近的酒吧就容易挤进头部。kid_boost 对“带娃 + 亲子类目”做乘法加成，取 0 时系统行为和基线完全一致，本质上是个可调的判断类规则参数。扫描时看到，0.6 时天数不少于 2 天的用例头部（top-8/11）还有酒吧混进来；0.7 起，亲子类目把所有亲子用例的头部占满；0.8 没有再涨。所以取 0.7，这个值已经写进系统默认配置，现在线上生效的就是它。")
    add_figure(doc, "图3　kid_boost 从 0 到 0.7 的约束满足率扫描（其余权重固定为基线）",
               "fig3_tuning.png", width_cm=14.6)

    heading2(doc, "5.3　消融实验")
    add_body(doc,
        "消融在 mock 固定桩下运行，把 LLM 输出的随机波动剥离掉，结果见表 6 与图 4。关掉营业时间对齐，约束满足率从 100% 降到 57%，少了 43 个百分点，违规里闭馆 13 次、预算 1 次，这是目前系统里最关键的一层规则。关掉亲子加成掉到 93%，少 7 个百分点，违规是儿童适宜 2 次。关掉预算硬过滤，指标保持 100%，一条违规都没有。")
    add_table(doc, "表6　消融实验结果（mock 固定桩，30 条用例）",
        ["配置", "约束满足率", "相对基线变化", "违规维度分布"],
        [
            ["基线（完整链路）", "100%", "—", "无"],
            ["A：关闭营业时间对齐", "57%", "−43 个百分点", "闭馆 ×13、预算 ×1"],
            ["B：关闭预算硬过滤", "100%", "0", "无"],
            ["C：关闭亲子加成", "93%", "−7 个百分点", "儿童适宜 ×2"],
        ],
        widths=[4.6, 2.6, 3.2, 4.6], left_cols=(0, 3), size=9.8)
    add_body(doc,
        "消融 B 的零变化要谨慎解读。它不代表预算硬过滤模块无效，而是说明这 30 条用例根本没走到那层的判定边界：多数用例要么没给预算，要么预算相对宽松，候选池经其他过滤后已天然满足预算。从评测方法上看，这是用例覆盖不足，不是模块贡献为零，它的价值在于说明了下一轮补用例该往哪儿补。A 和 C 的变化则实打实说明，这两个规则层在现有用例上确实在起作用。")
    add_figure(doc, "图4　消融实验：规则层的边际贡献与违规类型分布（30 条端到端用例）",
               "fig1_ablation.png", width_cm=15.0)

    heading2(doc, "5.4　分桶分析")
    add_body(doc,
        "把基线结果按用例属性切片，得到 9 个分桶，见表 7：每个分桶的生成率、事实一致率、约束满足率全是 100%。好的一面是，系统在所覆盖的维度上表现稳定，没有明显的薄弱子群；另一面是，桶和桶之间毫无区分度，说明这 30 条用例对当前系统已经饱和，再往同一个用例集里加同类样本也榨不出新信息。这也解释了 5.3 节中消融 B 为什么没变化。下一轮评测该补更难的边界用例：应当拒答的模糊请求、多轮改口、贴着预算上限的方案，以及节假日与临时闭馆。")
    add_table(doc, "表7　分桶分析（基线，30 条用例）",
        ["分桶维度·取值", "用例数", "生成率", "事实一致率", "约束满足率"],
        [
            ["亲子·无 / 亲子·有", "16 / 14", "100%", "100%", "100%"],
            ["天数·1 天 / 2–3 天", "15 / 15", "100%", "100%", "100%"],
            ["天气·不可用 / 晴 / 雨", "15 / 8 / 7", "100%", "100%", "100%"],
            ["预算·无 / 有", "21 / 9", "100%", "100%", "100%"],
        ],
        widths=[4.8, 2.4, 2.4, 2.6, 2.8], left_cols=(0,), size=9.8)

    # ---- 6 讨论 ----
    heading1(doc, "6　讨论")
    heading2(doc, "6.1　架构层面的启示")
    add_body(doc,
        "做下来最大的体会是，把“不编造”从提示词里的一句话变成一条结构约束，效果完全不同。模型没有产数字的权限，也就谈不上产错数字。这样做有三层实际的好处：事实一致率交给审计器自动判，每次评测重算，不靠人工抽查；规则引擎的每个决策都留了可读的原因，落选解释覆盖率 100%，用户和开发者都能追问“为什么没有选它”；各模块能单独开关做消融，某个设计到底值多少不再停留在“感觉更可靠”，而是能量出来的数。当然，LLM 的作用并没有被削弱，需求抽取和写推荐理由仍然是它擅长的开放语义任务，只是被放在了碰不到事实数字的位置上。")
    heading2(doc, "6.2　局限性")
    add_body(doc,
        "这篇工作也留了不少问题。评测集已经饱和：30 条用例在所有分桶上都是 100%，没法再区分模块差异，也没放应当拒答或超出系统能力的负例。预算层没有被真正测到：消融 B 没有变化，说明用例在预算这个维度太宽松，该模块的贡献还说不清。延迟也偏高：P95 达 36.8 s，交互体验有压力，耗时主要来自外部高德请求和 LLM 调用，缓存和并发优化都还没做。另外，三组实验条件并不统一：主评测用 DeepSeek，参数扫描离线跑，消融用 mock 固定桩，各自回答不同的问题，不能当成同一条件下的对比；而且都只跑了一次，没有报告重复测量的波动。最后，任务范围有限：系统只做单城市市内 1–3 天的行程，天气是受控注入而非实时获取，住宿与大交通价格靠参考价和用户填报，还没接实时房价与票价；评测口径也是我们自己定的，缺少独立的人工评分来检验外部效度。")
    heading2(doc, "6.3　改进方向")
    add_body(doc,
        "后续可以从四个方向接着做。先补一组困难用例，覆盖应当拒答的模糊或超范围请求、多轮改口、预算边界与节假日闭馆，把预算硬过滤也真正测一遍。然后是性能，给 POI 和路线结果加缓存、提高并发度，争取把 P95 压到 10 s 以内。再往上是评测方法本身，每个配置多跑几次，报告中位数与置信区间，条件允许的话引入人工评分，看看自动指标能不能代表人的判断。最后是任务范围，从单城扩到多城市与跨城交通，把实时天气和临时事件信息也接进来。")

    # ---- 7 结论 ----
    heading1(doc, "7　结论")
    add_body(doc,
        "本文围绕 LLM 行程规划中的事实幻觉问题，实现并评测了 Trip Agent v2：用 LangGraph 编排六节点工作流，把 LLM 限制在需求抽取与理由生成两个不产事实的位置，排序、排程与预算控制交给规则引擎，事实字段一律取自高德工具，并辅以衰减偏好记忆和结构化增量修改。30 条端到端用例上，30/30 生成成功，事实一致率与约束满足率均为 100%，441/441 落选解释全覆盖，延迟中位 8.6 s、P95 36.8 s。参数扫描把 kid_boost 定在 0.7，约束满足率从 73% 升到 100%；消融实验量出了营业时间对齐（−43 个百分点）与亲子加成（−7 个百分点）的贡献，也把用例饱和、预算层未触达两点摆在了明面上。把事实从模型手里拿走、交还给工具与规则，是让规划类智能体可信的一条可验证路径；而一个肯把零变化写进报告的评测体系，与一个能跑出 100% 的系统同样重要。")

    # ---- 团队分工 ----
    heading1(doc, "团队分工与 AI 使用声明")
    rows = [
        ["陶振兴\n（组长）", "系统实现与实验", "工具层与 LangGraph 编排；排序、排程与增量修改；评测、消融、调参脚本；生成全部图表；论文第 3–4 章；整体合稿", "60%"],
        ["黄俊伟", "评测设计与汇报", "评测用例与评分口径；文献调研；图表审核与修订；PPT 制作与上台汇报；论文第 1–2、5 章", "40%"],
    ]
    add_table(doc, "表8　小组成员分工及任务量", ["成员", "角色", "具体工作（对应可核查产出）", "任务量"], rows,
              widths=[2.4, 2.8, 8.0, 1.8], left_cols=(2,), size=9.8)

    p = doc.add_paragraph()
    p.paragraph_format.line_spacing = 1.5
    p.paragraph_format.space_before = Pt(6)
    p.paragraph_format.space_after = Pt(3)
    p.paragraph_format.first_line_indent = Pt(21)
    r = p.add_run("AI 使用声明：")
    set_run(r, east="黑体", size=10.5, bold=True)
    r = p.add_run(
        "本作品在系统运行时调用的大模型为 DeepSeek（deepseek-chat，用于需求抽取与推荐理由生成两个节点）；"
        "在代码开发与论文写作过程中使用的 AI 助手（Harness）为 Trae 与 WorkBuddy，"
        "用于代码辅助、绘图脚本生成、结构梳理与文字润色。"
        "文中全部实验数据均来自项目真实运行输出（docs/eval.md、docs/ablation.md、docs/tuning.md），"
        "图表由 tests/eval/plots.py 解析上述报告自动生成，结论由小组成员复核确认；"
        "未使用 AI 伪造数据、代写结论或篡改实验结果。")
    set_run(r, east="宋体", size=10.5)

    p = doc.add_paragraph()
    p.paragraph_format.line_spacing = 1.5
    p.paragraph_format.space_before = Pt(3)
    p.paragraph_format.space_after = Pt(3)
    p.paragraph_format.first_line_indent = Pt(21)
    r = p.add_run("代码与数据可用性：")
    set_run(r, east="黑体", size=10.5, bold=True)
    r = p.add_run(
        "代码仓库为 travel-agent（Trip Agent v2），评测与消融可通过 python -m tests.eval.run、"
        "tests.eval.ablation、tests.eval.tune 复现，图表由 python -m tests.eval.plots 生成；"
        "原始报告与图表分别位于 docs/ 与 docs/figs/。")
    set_run(r, east="宋体", size=10.5)

    # ---- 参考文献 ----
    heading1(doc, "参考文献")
    refs = [
        "[1] Yao S, Zhao J, Yu D, et al. ReAct: Synergizing Reasoning and Acting in Language Models[C]// Proceedings of the International Conference on Learning Representations (ICLR). 2023.",
        "[2] Schick T, Dwivedi-Yu J, Dessì R, et al. Toolformer: Language Models Can Teach Themselves to Use Tools[C]// Advances in Neural Information Processing Systems (NeurIPS). 2023.",
        "[3] Wei J, Wang X, Schuurmans D, et al. Chain-of-Thought Prompting Elicits Reasoning in Large Language Models[C]// Advances in Neural Information Processing Systems (NeurIPS). 2022.",
        "[4] LangChain. LangGraph Documentation[EB/OL]. https://langchain-ai.github.io/langgraph/, 2025.",
        "[5] Ji Z, Lee N, Frieske R, et al. Survey of Hallucination in Natural Language Generation[J]. ACM Computing Surveys, 2023, 55(12): 1-38.",
        "[6] DeepSeek-AI. DeepSeek-V3 Technical Report[R]. arXiv:2412.19437, 2024.",
        "[7] 高德开放平台. Web 服务 API 文档[EB/OL]. https://lbs.amap.com/api/webservice/summary, 2025.",
        "[8] Pydantic. Pydantic Documentation[EB/OL]. https://docs.pydantic.dev/, 2025.",
    ]
    for ref in refs:
        p = doc.add_paragraph()
        pf = p.paragraph_format
        pf.line_spacing = 1.3
        pf.space_after = Pt(1)
        pf.left_indent = Cm(0.74)
        pf.first_line_indent = Cm(-0.74)
        r = p.add_run(ref)
        set_run(r, east="宋体", size=10.5)

    doc.save(str(OUT))
    print("saved:", OUT)


if __name__ == "__main__":
    build_docx()
