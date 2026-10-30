// 前端逻辑（无构建链，原生 JS）。
//
// 两个设计决策：
// 1. SSE 用 fetch + ReadableStream 而不是 EventSource——EventSource 只支持 GET，
//    而 /api/chat 是 POST 带请求体；浏览器原生的流式读取完全够用。
// 2. 前端不持有 plan 的本地副本，每次都拿服务端的权威 payload 重新渲染——
//    和后端"Block 只存 poi_id"同源的原则：单一事实源，前端不做增量拼装。

"use strict";

let sessionId = null;
const $ = (s) => document.querySelector(s);
const chatLog = $("#chat-log");
const planCol = $("#plan-col");
const input = $("#chat-input");
const sendBtn = $("#send-btn");

const CAT_ZH = {
  museum: "博物馆", park: "公园", street: "街区", temple: "寺庙",
  viewpoint: "观景点", restaurant: "餐厅", other: "其他",
};
const MODE_ZH = { walk: "步行", drive: "驾车", transit: "公交" };
const STAGE_ZH = {
  extract: "理解需求", memory: "回忆偏好", gather: "采集事实",
  plan: "排序排程", modify: "增量修改",
};

function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function addMsg(kind, text) {
  const div = document.createElement("div");
  div.className = `msg ${kind}`;
  div.textContent = text;
  chatLog.appendChild(div);
  chatLog.scrollTop = chatLog.scrollHeight;
  return div;
}

// ---- 会话初始化 ----
async function newSession() {
  const r = await fetch("/api/session", { method: "POST" });
  sessionId = (await r.json()).session_id;
  addMsg("bot", "会话已就绪。说说你的旅行需求吧——城市、天数、和谁去、预算，一句话就够。");
}

// ---- SSE 流式聊天 ----
async function sendMessage(text) {
  addMsg("user", text);
  input.value = "";
  sendBtn.disabled = true;

  // 进度条：本轮 stage 事件的容器
  const prog = document.createElement("div");
  prog.className = "progress";
  chatLog.appendChild(prog);
  const chips = {};
  const setChip = (key, spinning) => {
    if (!chips[key]) {
      chips[key] = document.createElement("span");
      chips[key].className = "chip";
      chips[key].textContent = STAGE_ZH[key] || key;
      prog.appendChild(chips[key]);
    }
    chips[key].classList.toggle("spin", spinning);
    chips[key].classList.add("on");
  };

  const r = await fetch("/api/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId, message: text }),
  });
  if (!r.ok) {
    addMsg("warn", `请求失败：${r.status} ${(await r.json()).detail || ""}`);
    sendBtn.disabled = false;
    return;
  }

  // 逐帧解析 SSE：帧以空行分隔，帧内 event:/data: 两行
  const reader = r.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  let sawPlan = false;

  const handle = (event, data) => {
    if (event === "stage") {
      setChip(data.stage, false);
    } else if (event === "delta") {
      if (data.text) addMsg("bot", data.text);
    } else if (event === "warn") {
      addMsg("warn", `降级提示：${data.message}`);
    } else if (event === "plan") {
      sawPlan = true;
      // plan 事件只带 plan 不带 POI 展开；done 后统一拉权威 payload 渲染
    }
  };

  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let idx;
    while ((idx = buf.indexOf("\n\n")) >= 0) {
      const frame = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      let ev = "message", data = {};
      for (const line of frame.split("\n")) {
        if (line.startsWith("event:")) ev = line.slice(6).trim();
        else if (line.startsWith("data:")) data = JSON.parse(line.slice(5));
      }
      handle(ev, data);
    }
  }

  if (sawPlan) {
    await loadAndRenderTrip();
  }
  sendBtn.disabled = false;
  input.focus();
}

// ---- 行程渲染 ----
async function loadAndRenderTrip() {
  const r = await fetch(`/api/trip/${sessionId}`);
  if (r.status === 404) {
    planCol.innerHTML = '<div class="placeholder">还没有行程。</div>';
    return;
  }
  renderPlan(await r.json());
}

function fmtCost(v) {
  return v == null ? "—" : `¥${Number(v).toFixed(0)}`;
}

function renderPlan(payload) {
  const { plan, pois, labels, transport_cost } = payload;
  const prevV = planCol.dataset.version ? Number(planCol.dataset.version) : null;
  planCol.dataset.version = plan.version;
  const bs = plan.brief_snapshot;
  const IC_ZH = { rail: "高铁", flight: "飞机", drive: "自驾" };
  const route = bs.origin ? `${esc(bs.origin)} → ${esc(bs.city)}` : esc(bs.city || "—");
  const ic = bs.intercity && IC_ZH[bs.intercity] ? ` · ${IC_ZH[bs.intercity]}前往` : "";
  const icCost = bs.intercity_cost != null ? ` · 大交通 ¥${Number(bs.intercity_cost).toFixed(0)}<span class="na">（你报的价）</span>` : "";

  const head = `
    <div class="plan-head">
      <span class="ver ${plan.version > 1 ? "changed" : ""}">v${plan.version}</span>
      <span class="meta">${route}${ic}${icCost} ·
        ${plan.days.length} 天 · 预计 ${fmtCost(plan.estimated_cost)}<span class="na">（门票+餐饮）</span>
        · 交通约 ${fmtCost(transport_cost)}<span class="na">（估算）</span></span>
      ${plan.version > 1 ? '<span class="meta">（增量修改生成）</span>' : ""}
    </div>`;

  const daysHtml = plan.days.map((d, i) => {
    const w = d.weather
      ? `${esc(d.weather.day_weather || "")} ${d.weather.day_temp ?? "—"}°`
        + (d.weather.is_rainy ? " · 有雨" : "")
      : "天气未知（超出预报范围）";
    const blocks = d.blocks.map((b, j) => {
      const poi = pois[b.poi_id];
      const name = poi ? poi.name : b.poi_id;
      const cat = poi ? (CAT_ZH[poi.category] || poi.category) : "";
      const lbs = (labels[b.poi_id] || [])
        .map((l) => `<span class="label l-${{ "需预约": "res", "雨天备选": "rain", "夜间": "night" }[l]}">${l}</span>`)
        .join("");
      // 事实行：None 一律显示"暂无"，绝不显示 0——和事实层铁律一致
      const facts = poi ? [
        poi.rating == null ? '<span class="na">评分暂无</span>' : `评分 ${poi.rating}`,
        poi.price_avg == null ? '<span class="na">人均暂无</span>' : `人均 ¥${poi.price_avg}`,
        poi.open_hours ? `营业 ${esc(poi.open_hours)}` : '<span class="na">营业时间暂无</span>',
      ].join(" · ") : "";
      const leg = j === 0 ? ""
        : b.travel_from_prev
          ? `<div class="leg">↓ ${MODE_ZH[b.travel_from_prev.mode] || b.travel_from_prev.mode}
               ${b.travel_from_prev.minutes ?? '<span class="na">待核实</span>'} 分钟
               ${b.travel_from_prev.distance_m != null ? `· ${(b.travel_from_prev.distance_m / 1000).toFixed(1)}km` : ""}</div>`
          : '<div class="leg"><span class="na">↓ 路径待核实</span></div>';
      return `${leg}
        <div class="card ${cat === "餐厅" ? "meal" : ""}">
          <div class="row1">
            <span class="time">${b.start.slice(0, 5)}–${b.end.slice(0, 5)}</span>
            <span class="name">${esc(name)}</span>
            <span class="cat">${esc(cat)}</span>
            ${lbs}
          </div>
          ${b.reason ? `<div class="reason">${esc(b.reason)}</div>` : ""}
          <div class="facts">${facts}</div>
          <div class="ops">
            <button data-day="${i + 1}" data-name="${esc(name)}">去掉这个</button>
          </div>
        </div>`;
    }).join("");
    const warns = d.warnings.map((w) => `<div class="day-warn">⚠ ${esc(w)}</div>`).join("");
    return `
      <div class="day">
        <div class="day-head">第 ${i + 1} 天
          ${d.date ? `<span class="weather">${d.date}</span>` : ""}
          <span class="weather ${d.weather?.is_rainy ? "rainy" : ""}">${w}</span>
        </div>
        ${warns}${blocks}
      </div>`;
  }).join("");

  const alts = plan.alternates.length ? `
    <div class="alt-block">
      <h3>落选与原因（${plan.alternates.length}）</h3>
      ${plan.alternates.map((a) => {
        const poi = pois[a.poi_id];
        return `<div class="alt"><b>${esc(poi ? poi.name : a.poi_id)}</b> — ${esc(a.reason)}</div>`;
      }).join("")}
    </div>` : "";

  const src = plan.sources.length ? `
    <div class="src">数据源：${plan.sources.map((s) => esc(s.tool)).join(" / ")}
      · 共 ${plan.sources.length} 次调用 · 页面数字全部来自高德返回，无模型生成</div>` : "";

  planCol.innerHTML = head + daysHtml + alts + src;

  // 修改后版本号变了，在对话里说一声（验收要求"出现 v2"可感知）
  if (prevV && plan.version > prevV) {
    addMsg("bot", `行程已更新到 v${plan.version}（只动了改的那天，其余天没重新生成）。`);
  }

  planCol.querySelectorAll(".ops button").forEach((btn) => {
    btn.addEventListener("click", () => removeBlock(Number(btn.dataset.day), btn.dataset.name));
  });
}

// ---- 按钮式增量修改：结构化 op 直达端点，不过 LLM 分类 ----
async function removeBlock(day, poiName) {
  const r = await fetch(`/api/trip/${sessionId}/patch`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ op: "remove", day, poi_name: poiName }),
  });
  const body = await r.json();
  if (r.status === 422) {
    addMsg("warn", `改不了：${body.detail}`);
    return;
  }
  if (!r.ok) {
    addMsg("warn", `请求失败：${r.status}`);
    return;
  }
  renderPlan(body);
}

// ---- 启动 ----
$("#chat-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const text = input.value.trim();
  if (text && !sendBtn.disabled) sendMessage(text);
});
newSession();
