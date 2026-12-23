# Trip Agent — 市内一日游行程规划助手

AI 旅游规划 Agent：**LLM 只负责理解需求和写推荐理由，选景、排程、预算控制全部由规则引擎完成**——从架构上保证行程里每一个数字（时间、价格、距离、营业时间）都来自真实工具返回的事实，LLM 无法编造。

## 与"一句话丢给大模型生成行程"的区别

| 常见做法 | 本项目 |
|---|---|
| LLM 直接生成行程，时间/价格靠模型猜 | LLM 只做两件事：抽取需求（extract_brief）、写推荐理由（compose）；所有事实数字由高德 API 提供 |
| 幻觉无法检测 | 共享事实审计器（`tests/eval/audit.py`）逐项核对，事实一致率 100% |
| 修改行程 = 重新生成，可能面目全非 | 结构化增量修改（remove / replace / move / reorder / budget_down），只动被指名的那一块 |
| 没有量化评测 | 30 条端到端用例，四指标量化（见下），约束满足率从首跑 67% 修到 100% |
| 排程不考虑营业时间 | 排程器保证每个块整体落在确证营业区间内 |

## 架构

```mermaid
flowchart LR
    subgraph 前端["web/ (原生 HTML+JS)"]
        UI["对话 + 行程双栏"]
    end

    subgraph API层["FastAPI (app/api/)"]
        SSE["POST /api/chat (SSE 流式)"]
        TRIP["GET /api/trip/:id<br/>POST /api/trip/:id/patch"]
    end

    subgraph LangGraph["LangGraph 工作流 (app/graph/)"]
        N1["extract_brief<br/>(LLM: 自然语言→结构化需求)"]
        N2["recall_memory<br/>(SQLite 偏好, 14天半衰期衰减)"]
        N3["ranker<br/>(硬过滤 + 加权排序 + 天气乘法)"]
        N4["scheduler<br/>(时间轴排程 + 午晚餐 + 营业时间感知)"]
        N5["compose<br/>(LLM: 只写理由, 不产任何事实)"]
        N6["patch_plan<br/>(结构化增量修改)"]
    end

    subgraph 工具层["高德 API (app/tools/)"]
        T1["POI 搜索"]
        T2["路线规划"]
        T3["天气预报(降级返回 None)"]
    end

    UI --> SSE --> N1 --> N2 --> N3 --> N4 --> N5
    SSE -.修改指令.-> N6
    N3 & N4 --> T1 & T2 & T3
    TRIP --> N6
```

**关键设计约束**：

- **LLM 不产事实**：`PlanningBrief`（Pydantic 模型）约束 LLM 输出；行程中所有数字字段由工具事实层填充，Block 只存 `poi_id` 保证引用完整性。
- **规则引擎可解释**：ranker 每个落选 POI 都有落选原因，落选解释覆盖率 100%。
- **偏好记忆有衰减**：SQLite 存储，14 天半衰期，旧偏好自动减权，防止一次性输入永久污染推荐。
- **评测隔离记忆库**：eval 运行指向独立空库，避免开发时的验收运行污染评测结果（M3-3 实际踩过的坑）。

## 评测指标（30 条端到端用例，详见 [docs/eval.md](docs/eval.md)）

| 指标 | 结果 |
|---|---|
| 行程生成率 | 30 / 30 |
| 事实一致率 | **100%**（架构保证） |
| 约束满足率 | **100%**（首跑 67%，修排程器营业时间感知后达成） |
| 落选解释覆盖 | 467 / 467 |
| 延迟 | 中位 6.1s，P95 38.6s |

排序权重调优过程见 [docs/tuning.md](docs/tuning.md)（约束满足率 73% → 100%）。

## 快速开始

```bash
# 1. 建虚拟环境（Python 3.13）
python -m venv venv
venv\Scripts\activate        # Windows

# 2. 装依赖
pip install -r requirements.txt

# 3. 配置：复制 .env.example 为 .env，至少填 AMAP_KEY（高德 Web 服务 Key）
copy .env.example .env

# 4. 跑测试（96 个，全绿即为环境就绪）
pytest

# 5. 启动
uvicorn app.main:app --port 8000
# 打开 http://localhost:8000 即是前端
```

`.env` 配置说明：

| 变量 | 必填 | 说明 |
|---|---|---|
| `AMAP_KEY` | ✅ | 高德 Web 服务 Key（POI / 路线 / 天气，唯一事实源） |
| `LLM_PROVIDER` | — | `mock`（默认，离线自测）/ `deepseek` / `claude` |
| `DEEPSEEK_API_KEY` | — | `LLM_PROVIDER=deepseek` 时必填 |
| `SQLITE_PATH` | — | 偏好记忆库路径，默认 `./data/app.db` |
| `RANK_W_*` | — | 排序权重，可热调参，见 docs/tuning.md |
| 房价 | — | 高德开放平台不返回酒店房价；住宿价由前端手填，或点击「用参考价」按 城市等级×酒店档位 估算（`services/hotel_estimate.py`，标「估算」，非实时报价） |

> `LLM_PROVIDER=mock` 模式下不需要任何 LLM Key，可完整跑通链路和测试——LLM 的两处调用（抽需求、写理由）由固定桩替代。

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/session` | 创建会话 |
| POST | `/api/chat` | 对话（SSE 流式返回，首 token 即开始推） |
| GET | `/api/trip/{session_id}` | 获取当前行程（含落选原因展开） |
| POST | `/api/trip/{session_id}/patch` | 结构化增量修改 |
| POST | `/api/trip/{session_id}/lodging-price` | 手填/参考价估算/清除某晚酒店房价（每间夜）并重算住宿与预算；估算传 `source: "estimate"` |
| GET | `/api/poi/{poi_id}` | POI 详情 |
| GET | `/health` | 健康检查 |

命令行入口：`python cli.py`（不走前端直接对话）。

## 项目结构

```
app/
  api/        FastAPI 路由（chat SSE / trip 查询与修改）
  graph/      LangGraph 工作流（节点 / 状态 / 提示词 / 构建）
  models/     三层模型：facts(事实) / brief(需求) / plan(行程)
  services/   ranker(排序) / scheduler(排程) / patcher(增量修改) / labels(天气标签)
  store/      memory(偏好, SQLite) / sessions(会话, 内存)
  tools/      高德 API 封装（Semaphore 并发限流 + 重试 + fixtures）
  config.py   pydantic-settings 统一配置，缺必填项给人话报错
web/          原生 HTML+JS 前端（左对话右行程，fetch 流式 SSE）
tests/        96 个测试；tests/eval/ 为端到端评测（30 用例 + 四指标）
docs/         eval.md(评测报告) / tuning.md(调参报告)
学习日志.md    全过程设计决策 + 踩坑档案 + 术语表
```

## v1 → v2 演进

v1（`trip-agent` 仓库）验证了"高德工具链 + human-in-the-loop 确认"的方向，但行程由 LLM 直接生成——数字靠模型猜，幻觉无法检测。v2 推翻重来，把 LLM 限制在"抽需求 + 写理由"两个安全位置，选景排程交给规则引擎，并用端到端评测把"不编造"从口号变成可验证的 100% 指标。v1 仓库保留作对照。

## 技术栈

Python 3.13 · FastAPI · LangGraph · DeepSeek（OpenAI 兼容协议）· 高德开放平台 · SQLite · pytest · 原生 HTML/JS（无前端框架）
