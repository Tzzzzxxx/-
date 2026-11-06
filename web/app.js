// 前端逻辑（无构建链，原生 JS）。
//
// 设计决策（2026-11-06 重构）：
// 1. SSE 用 fetch + ReadableStream，EventSource 不支持 POST。
// 2. 前端不持有 plan 副本，每次拿服务端权威 payload 重新渲染——单一事实源。
// 3. 图片来自高德 photos 字段（后端已做缩略图优化），前端只负责展示，不生成图片。

"use strict";

let sessionId = null;
const $ = (s) => document.querySelector(s);
const chatLog = $("#chat-log");
const boardPane = $("#board-pane");
const input = $("#chat-input");
const sendBtn = $("#send-btn");
const topMeta = $("#top-meta");

const CAT_ZH = {
  museum: "博物馆", park: "公园", street: "街区", temple: "寺庙",
  viewpoint: "观景点", restaurant: "餐厅", other: "其他",
};
const MODE_ZH = { walk: "步行", drive: "驾车", transit: "公交" };
const STAGE_ZH = {
  extract: "理解需求", memory: "回忆偏好", gather: "采集事实",
  plan: "排序排程", modify: "增量修改",
};

// 所有见过的 POI（含图片），用于在回答里插入地点图片
const poiIndex = new Map();

const PIN_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M20 10c0 6-8 12-8 12s-8-6-8-12a8 8 0 1 1 16 0Z"/><circle cx="12" cy="10" r="3"/></svg>';

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function scrollBottom() {
  chatLog.scrollTop = chatLog.scrollHeight;
}

// ---------- 欢迎态 ----------
const SAMPLES = [
  { t: "西安3天带6岁孩子，预算3000", s: "室内为主，别太累" },
  { t: "深圳周末两天，只看展和吃", s: "预算1200" },
  { t: "厦门4天，慢节奏，别爬山", s: "从广州出发" },
];

function renderWelcome() {
  if (chatLog.querySelector(".welcome")) return;
  const w = document.createElement("div");
  w.className = "welcome";
  w.innerHTML = `
    <h1>想去哪儿玩？<br>说一句，<em>行程我来排</em></h1>
    <p class="lead">城市、天数、同行人、预算——一句话就够。</p>
    <div class="samples">
      ${SAMPLES.map((s) => `
        <button class="sample" type="button">
          <span class="ico">${PIN_SVG}</span>
          <span>
            <span class="txt">${esc(s.t)}</span>
            <span class="sub">${esc(s.s)}</span>
          </span>
        </button>`).join("")}
    </div>`;
  chatLog.appendChild(w);
  w.querySelectorAll(".sample").forEach((btn, i) => {
    btn.addEventListener("click", () => sendMessage(SAMPLES[i].t));
  });
}

function removeWelcome() {
  const w = chatLog.querySelector(".welcome");
  if (w) w.remove();
}

// ---------- 消息 ----------
function addMsg(kind, text) {
  const msg = document.createElement("div");
  msg.className = `msg ${kind}`;
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  bubble.textContent = text || "";
  msg.appendChild(bubble);
  chatLog.appendChild(msg);
  scrollBottom();
  return msg;
}

// 打字机式流式追加：多段 delta 累积成一个目标串，定时器按帧吐字
function streamInto(el, chunk) {
  el._target = (el._target || "") + chunk;
  if (el._timer) return;
  el._timer = setInterval(() => {
    const cur = el.textContent.length;
    const target = el._target;
    if (cur >= target.length) {
      clearInterval(el._timer);
      el._timer = null;
      return;
    }
    el.textContent = target.slice(0, Math.min(cur + 3, target.length));
    scrollBottom();
  }, 16);
}

// ---------- 思考链 ----------
function createThought() {
  const box = document.createElement("div");
  box.className = "thought live";
  box.innerHTML = '<span class="dot"></span><span class="txt">正在理解需求</span><span class="caret">▾</span>';
  const steps = document.createElement("div");
  steps.className = "steps";
  chatLog.appendChild(box);
  chatLog.appendChild(steps);
  scrollBottom();

  const done = [];
  const txt = box.querySelector(".txt");

  box.addEventListener("click", () => {
    box.classList.toggle("open");
    steps.classList.toggle("show");
  });

  return {
    set(key) {
      if (!done.includes(key)) done.push(key);
      txt.textContent = done.map((k) => STAGE_ZH[k] || k).join(" · ");
      const line = document.createElement("div");
      line.className = "step";
      line.innerHTML = `<span class="tick"></span>${esc(STAGE_ZH[key] || key)}`;
      steps.appendChild(line);
    },
    finish() {
      box.classList.remove("live");
      if (!done.length) {
        box.remove();
        steps.remove();
        return;
      }
      txt.textContent = done.map((k) => STAGE_ZH[k] || k).join(" · ");
    },
  };
}

// ---------- 会话 ----------
async function newSession() {
  const r = await fetch("/api/session", { method: "POST" });
  sessionId = (await r.json()).session_id;
  renderWelcome();
}

// ---------- 发消息 ----------
async function sendMessage(text) {
  removeWelcome();
  addMsg("user", text);
  input.value = "";
  autoGrow();
  sendBtn.disabled = true;

  const thought = createThought();
  let botEl = null;
  let sawPlan = false;

  let r;
  try {
    r = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: sessionId, message: text }),
    });
  } catch (e) {
    thought.finish();
    addMsg("warn", "连不上服务，确认 uvicorn 还在跑。");
    sendBtn.disabled = false;
    return;
  }

  if (!r.ok) {
    thought.finish();
    let detail = "";
    try { detail = (await r.json()).detail || ""; } catch (_) { /* 非 JSON 响应 */ }
    addMsg("warn", `请求失败：${r.status} ${detail}`);
    sendBtn.disabled = false;
    return;
  }

  const reader = r.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";

  const handle = (event, data) => {
    if (event === "stage") {
      thought.set(data.stage);
    } else if (event === "delta") {
      if (!data.text) return;
      if (!botEl) {
        thought.finish();
        botEl = addMsg("bot", "");
      }
      streamInto(botEl.querySelector(".bubble"), data.text);
    } else if (event === "warn") {
      addMsg("warn", data.message);
    } else if (event === "photos") {
      // 现查现答查到的地点图 → 进索引，供本轮回答末尾配图
      (data.items || []).forEach((it) => {
        if (it && it.id && it.url) {
          poiIndex.set(it.id, { poi_id: it.id, name: it.name || "", photo_url: it.url });
        }
      });
    } else if (event === "plan") {
      sawPlan = true;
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
      let ev = "message";
      let data = {};
      for (const line of frame.split("\n")) {
        if (line.startsWith("event:")) ev = line.slice(6).trim();
        else if (line.startsWith("data:")) {
          try { data = JSON.parse(line.slice(5)); } catch (_) { data = {}; }
        }
      }
      handle(ev, data);
    }
  }

  thought.finish();
  if (sawPlan) {
    showSkeleton();
    await loadAndRenderTrip();
  }
  // 回答里提到了已见过且有图的地点 → 气泡下挂图片条。等打字机吐完再匹配，
  // 否则只匹配到前半句提到的那一个。
  if (botEl) {
    const b = botEl.querySelector(".bubble");
    const waitTyped = setInterval(() => {
      if (!b._timer) {
        clearInterval(waitTyped);
        if (b.textContent.trim()) attachGallery(botEl, b.textContent);
      }
    }, 80);
  }

  sendBtn.disabled = false;
  input.focus();
}

// ---------- 回答配图 ----------
function attachGallery(msgEl, text) {
  const hits = [];
  for (const p of poiIndex.values()) {
    if (!p.photo_url || hits.length >= 4) continue;
    const n = p.name || "";
    const short = n.length >= 4 ? n.slice(0, 4) : n;
    if (text.includes(n) || (short.length >= 3 && text.includes(short))) hits.push(p);
  }
  if (!hits.length) return;

  const g = document.createElement("div");
  g.className = "gallery";
  g.innerHTML = hits.map((p) => `
    <div class="shot" data-url="${esc(p.photo_url)}">
      <img src="${esc(p.photo_url)}" loading="lazy" alt="${esc(p.name)}">
      <span>${esc(p.name)}</span>
    </div>`).join("");
  msgEl.appendChild(g);
  g.querySelectorAll(".shot").forEach((s) => {
    s.addEventListener("click", () => openLightbox(s.dataset.url));
  });
  scrollBottom();
}

function openLightbox(url) {
  const lb = $("#lightbox");
  $("#lightbox-img").src = url;
  lb.hidden = false;
}

$("#lightbox").addEventListener("click", () => {
  $("#lightbox").hidden = true;
  $("#lightbox-img").src = "";
});

// ---------- 行程渲染 ----------
function showSkeleton() {
  boardPane.innerHTML = `
    <div class="skeleton">
      <div class="sk-line w40"></div>
      <div class="sk-line w60"></div>
      <div class="sk-line sk-card"></div>
      <div class="sk-line sk-card"></div>
      <div class="sk-line sk-card"></div>
    </div>`;
}

async function loadAndRenderTrip() {
  const r = await fetch(`/api/trip/${sessionId}`);
  if (r.status === 404) {
    boardPane.innerHTML = `
      <div class="board-empty">
        <p class="empty-title">还没有行程</p>
        <p class="empty-sub">接着聊，把需求说完整就生成。</p>
      </div>`;
    return;
  }
  renderPlan(await r.json());
}

function fmtCost(v) {
  return v == null ? "—" : `¥${Number(v).toFixed(0)}`;
}

function poiImage(poi) {
  if (poi && poi.photo_url) {
    return `<img class="poi-img" src="${esc(poi.photo_url)}" loading="lazy"
              alt="${esc(poi.name)}" data-url="${esc(poi.photo_url)}">`;
  }
  const cat = poi ? (poi.category || "other") : "other";
  return `<div class="poi-img ph ${esc(cat)}">${PIN_SVG}</div>`;
}

function renderPlan(payload) {
  const { plan, pois, labels, transport_cost } = payload;
  Object.values(pois).forEach((p) => poiIndex.set(p.poi_id, p));

  const prevV = boardPane.dataset.version ? Number(boardPane.dataset.version) : null;
  boardPane.dataset.version = plan.version;

  const bs = plan.brief_snapshot || {};
  const IC_ZH = { rail: "高铁", flight: "飞机", drive: "自驾" };
  const route = bs.origin
    ? `${esc(bs.origin)}<span class="arrow">→</span>${esc(bs.city)}`
    : esc(bs.city || "—");
  const routeSub = [
    bs.intercity && IC_ZH[bs.intercity] ? `${IC_ZH[bs.intercity]}往返` : "",
    bs.intercity_cost != null ? `大交通 ¥${Number(bs.intercity_cost).toFixed(0)}（你报的价）` : "",
  ].filter(Boolean).join(" · ");

  topMeta.innerHTML =
    `<span class="pill">${esc(bs.city || "")}</span>` +
    `<span class="pill brand">v${plan.version}</span>`;

  const head = `
    <div class="board">
      <div class="cover">
        <div>
          <h2>${route}</h2>
          <p class="route-sub">${plan.days.length} 天${routeSub ? " · " + routeSub : ""}</p>
        </div>
        <div class="stats">
          <div class="stat"><div class="k">门票餐饮</div><div class="v">${fmtCost(plan.estimated_cost)}</div></div>
          <div class="stat"><div class="k">市内交通</div><div class="v">${fmtCost(transport_cost)}<small>估</small></div></div>
        </div>
      </div>`;

  const daysHtml = plan.days.map((d, i) => {
    const w = d.weather
      ? `${esc(d.weather.day_weather || "")} ${d.weather.day_temp ?? "—"}°${d.weather.is_rainy ? " · 有雨" : ""}`
      : "天气未知（超出预报）";
    const slots = d.blocks.map((b, j) => {
      const poi = pois[b.poi_id];
      const name = poi ? poi.name : b.poi_id;
      const cat = poi ? (CAT_ZH[poi.category] || poi.category) : "";
      const lbs = (labels[b.poi_id] || []).map((l) => {
        const cls = { "需预约": "l-res", "雨天备选": "l-rain", "夜间": "l-night" }[l] || "";
        return `<span class="label ${cls}">${esc(l)}</span>`;
      }).join("");

      const facts = poi ? [
        poi.rating == null ? '<span class="na">评分暂无</span>' : `评分 ${poi.rating}`,
        poi.price_avg == null ? "" : `人均 ¥${poi.price_avg}`,
        poi.open_hours ? `营业 ${esc(String(poi.open_hours).slice(0, 18))}` : "",
      ].filter(Boolean).join(" · ") : "";

      const leg = j === 0
        ? ""
        : b.travel_from_prev
          ? `${MODE_ZH[b.travel_from_prev.mode] || b.travel_from_prev.mode}
             ${b.travel_from_prev.minutes ?? "待核实"} 分钟
             ${b.travel_from_prev.distance_m != null ? `· ${(b.travel_from_prev.distance_m / 1000).toFixed(1)}km` : ""}`
          : "路径待核实";

      return `
        <div class="slot">
          <span class="dot"></span>
          <div class="poi">
            ${poiImage(poi)}
            <div class="poi-body">
              <div class="poi-top">
                <span class="poi-time">${b.start.slice(0, 5)}–${b.end.slice(0, 5)}</span>
                <span class="poi-name">${esc(name)}</span>
                ${cat ? `<span class="poi-cat">${esc(cat)}</span>` : ""}
              </div>
              ${b.reason ? `<p class="poi-reason">${esc(b.reason)}</p>` : ""}
              ${facts ? `<div class="poi-facts">${facts}</div>` : ""}
              ${lbs ? `<div class="poi-labels">${lbs}</div>` : ""}
              <div class="poi-foot">
                <span class="leg">${leg ? "↓ " + leg : ""}</span>
                <button class="rm" data-day="${i + 1}" data-name="${esc(name)}">去掉</button>
              </div>
            </div>
          </div>
        </div>`;
    }).join("");

    const warns = d.warnings.map((x) => `<div class="day-warn">${esc(x)}</div>`).join("");

    return `
      <div class="day">
        <div class="day-head">
          <span class="day-no">第 ${i + 1} 天</span>
          ${d.date ? `<span class="day-date">${esc(d.date)}</span>` : ""}
          <span class="weather ${d.weather && d.weather.is_rainy ? "rainy" : ""}">${w}</span>
        </div>
        ${warns}${slots}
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
      · 共 ${plan.sources.length} 次调用 · 页面数字全部来自高德，无模型生成</div>` : "";

  boardPane.innerHTML = head + daysHtml + alts + src + "</div>";
  boardPane.scrollTop = 0;

  if (prevV && plan.version > prevV) {
    addMsg("bot", `行程已更新到 v${plan.version}（只改了动过的那天，其余没重新生成）。`);
  }

  boardPane.querySelectorAll(".rm").forEach((btn) => {
    btn.addEventListener("click", () => removeBlock(Number(btn.dataset.day), btn.dataset.name));
  });
  boardPane.querySelectorAll(".poi-img[data-url]").forEach((img) => {
    img.addEventListener("click", () => openLightbox(img.dataset.url));
  });
}

// ---------- 按钮式增量修改：结构化 op 直达端点，不过 LLM 分类 ----------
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

// ---------- 输入框 ----------
function autoGrow() {
  input.style.height = "auto";
  input.style.height = Math.min(input.scrollHeight, 132) + "px";
}

input.addEventListener("input", autoGrow);
input.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    $("#chat-form").requestSubmit();
  }
});

$("#chat-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const text = input.value.trim();
  if (text && !sendBtn.disabled) sendMessage(text);
});

newSession();
