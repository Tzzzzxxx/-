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
    <div class="intro">
      <div class="avatar">TA</div>
      <div class="body">
        <div class="name"><b>Trip Agent</b><span>行程规划助手</span></div>
        <div class="bubble">
          你好，我是 Trip Agent 👋 把<strong>城市、天数、同行人和预算</strong>告诉我就行，
          我会用真实的景点、营业时间和天气帮你排好每一天；生成后也能随时让我改。
          <div class="caps">
            <span class="cap">按需求排行程</span>
            <span class="cap">改某一天/换景点</span>
            <span class="cap">讲解行程与景点</span>
          </div>
        </div>
      </div>
    </div>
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
    set(key, detail) {
      if (!done.includes(key)) done.push(key);
      txt.textContent = done.map((k) => STAGE_ZH[k] || k).join(" · ");
      const line = document.createElement("div");
      line.className = "step";
      // detail 是后端给的更具体说明（如「已用历史偏好：亲子」），没有就退回静态文案
      line.innerHTML = `<span class="tick"></span>${esc(detail || STAGE_ZH[key] || key)}`;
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
      thought.set(data.stage, data.detail);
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
  ].filter(Boolean).join(" · ");

  topMeta.innerHTML =
    `<span class="pill">${esc(bs.city || "")}</span>` +
    `<span class="pill brand">v${plan.version}</span>`;

  // 费用口径：estimated_cost 已乘人数、已含住宿（见 services/budget.py），
  // 标签要写清"几人"和缺哪些项，否则会被误读成整单全包
  const cost = plan.cost || {};
  const people = cost.party_size || 1;
  const nights = Math.max(0, plan.days.length - 1);
  const rooms = Math.max(1, Math.ceil(people / 2));
  // 住宿有价但还有几晚没价时说"含部分住宿"，避免和"不含住宿"自相矛盾
  const lodgingPartial = !!cost.lodging
    && (cost.excluded || []).some((x) => String(x).startsWith("住宿"));
  // 只按真正有数据的类目叫名字：门票无价时不能标题写"门票餐饮"、
  // 小字又写"不含门票"（2026-12-20 截图里的自相矛盾）
  const priced = [];
  if (cost.tickets != null) priced.push("门票");
  if (cost.meals != null) priced.push("餐饮");
  const baseLabel = priced.length ? priced.join("") : "可计价项目";
  // 大交通（用户填报/口述的整单票价）有了就要在口径里体现，否则总价含了却看不出来
  const hasIntercost = cost.intercity != null;
  let costLabel;
  const incLabel = [];
  if (cost.lodging) incLabel.push(lodgingPartial ? "含部分住宿" : "含住宿");
  if (hasIntercost) incLabel.push("含大交通");
  if (incLabel.length) {
    const personPrefix = people > 1 ? `${people} 人 · ` : "";
    costLabel = personPrefix
      + (cost.lodging ? incLabel.join("、") : [baseLabel, ...incLabel].join(" · "));
  } else {
    costLabel = `${people > 1 ? `${people} 人${baseLabel}` : baseLabel}`;
  }
  // 括号里是解释（"住宿（无房价数据）"），卡片上只留主项；住宿缺口已由 costLabel
  // 表达（含部分住宿），不再重复写进"不含…"，否则会出现"含部分住宿 · 不含住宿"
  const missing = (cost.excluded || [])
    .filter((x) => !(cost.lodging && String(x).startsWith("住宿")))
    .map((x) => String(x).split("（")[0]).join("、");
  // 预算剩余必须扣掉市内交通估算
  const spent = (cost.total || 0) + (transport_cost || 0);
  const remain = cost.budget != null ? cost.budget - spent : null;
  const overShown = cost.over || (remain != null && remain < 0 ? Math.abs(remain) : null);
  // 房价拿不到时，住宿预算 = "剩余预算全部可用于住宿"（每间夜上限 × 房间数 × 晚数）。
  // 别甩一个"¥2880/间夜"（总预算才 3000，像一晚上的房价），也别再并排显示
  // 一个同值的"预算剩余"——它们是同一笔钱（2026-12-20 截图）。
  const lodgingUnpriced = cost.lodging == null && nights > 0;
  const lodgingStat = (lodgingUnpriced && cost.lodging_cap != null)
    ? (cost.lodging_cap > 0
        ? `<div class="stat"><div class="k">住宿预算</div><div class="v">${fmtCost(cost.lodging_cap * rooms * nights)}<small>${nights}晚${rooms}间</small></div></div>`
        : `<div class="stat"><div class="k">住宿预算</div><div class="v">¥0<small>预算不足</small></div></div>`)
    : "";
  const showRemain = cost.budget && (!lodgingUnpriced || overShown != null);
  const budgetStat = showRemain
    ? (overShown
        ? `<div class="stat"><div class="k">超预算</div><div class="v">${fmtCost(overShown)}</div></div>`
        : `<div class="stat"><div class="k">预算剩余</div><div class="v">${fmtCost(remain)}</div></div>`)
    : "";

  const intercityStat = hasIntercost
    ? `<div class="stat"><div class="k">大交通</div><div class="v">${fmtCost(cost.intercity)}<small>你报的价</small></div></div>`
    : "";

  // 大交通票价行：和住宿一样"点高德看价 → 把查到的价填回来/告诉 AI"。
  // 高德/12306 不供开放票价接口，所以这里只做 URI 跳转 + 用户填报，绝不自己编。
  const originCity = bs.origin || "";
  const interFromTo = originCity && bs.city ? `${originCity} → ${bs.city}` : (originCity || bs.city || "—");
  const interMode = bs.intercity && IC_ZH[bs.intercity] ? `${IC_ZH[bs.intercity]}往返` : "";
  const interKeyword = bs.intercity === "flight"
    ? `${originCity}到${bs.city}机票`
    : bs.intercity === "drive"
      ? `${originCity}到${bs.city}自驾`
      : `${originCity}到${bs.city}火车票`;
  const interMapHref = `https://uri.amap.com/search?keyword=${encodeURIComponent(interKeyword.trim())}&callnative=1`;
  const interPrice = bs.intercity_cost != null ? Number(bs.intercity_cost) : null;
  const interRow = (originCity || bs.intercity) ? `
      <div class="day-lodge route-lodge">
        <span class="lodge-k">大交通</span>
        <span class="lodge-n">${esc(interFromTo)}</span>
        ${interMode ? `<span class="lodge-t">${esc(interMode)}</span>` : ""}
        ${interPrice != null
          ? `<span class="lodge-p">¥${Math.round(interPrice)}（你报的价）</span>`
          : `<span class="lodge-p na">票价需核实</span>`}
        <button class="lodge-edit route-edit" type="button"
                data-price="${interPrice != null ? Math.round(interPrice) : ""}">${interPrice != null ? "改票价" : "填票价"}</button>
        <a class="lodge-map" href="${interMapHref}" target="_blank" rel="noopener">高德看票价</a>
        <span class="lodge-a">整单往返总价，不乘人数</span>
      </div>` : "";

  const head = `
    <div class="board">
      <div class="cover">
        <div>
          <h2>${route}</h2>
          <p class="route-sub">${plan.days.length} 天${routeSub ? " · " + routeSub : ""}</p>
        </div>
        <div class="stats">
          <div class="stat"><div class="k">${costLabel}</div><div class="v">${fmtCost(plan.estimated_cost)}${missing ? `<small>不含${esc(missing)}</small>` : ""}</div></div>
          ${lodgingStat}
          ${intercityStat}
          <div class="stat"><div class="k">市内交通</div><div class="v">${fmtCost(transport_cost)}<small>估</small></div></div>
          ${budgetStat}
        </div>
      </div>${interRow}`;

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

    // 住宿单独一行：它不是行程里的一个时段（不占 start/end），
    // 但用户每天结束都要问"住哪"，所以放在当天最后
    const hotel = d.lodging_poi_id ? pois[d.lodging_poi_id] : null;
    const hotelTier = hotel && hotel.type_label
      ? (String(hotel.type_label).split(";").filter(Boolean).pop() || "") : "";
    const hasHotelPrice = hotel && hotel.price_avg != null;
    const priceSrc = !hasHotelPrice ? ""
      : hotel.price_source === "user" ? "手填"
      : hotel.price_source === "estimate" ? "估算" : "";
    // 「高德看价」只做 URI 跳转：高德开放平台不返回酒店房价，不在后端抓取
    const hotelName = hotel ? hotel.name : d.lodging_poi_id;
    const mapHref = `https://uri.amap.com/search?keyword=${
      encodeURIComponent(`${hotelName} ${bs.city || ""}`.trim())}&callnative=1`;
    const lodge = d.lodging_poi_id ? `
      <div class="day-lodge">
        <span class="lodge-k">住</span>
        <span class="lodge-n">${esc(hotelName)}</span>
        ${hotelTier ? `<span class="lodge-t">${esc(hotelTier)}</span>` : ""}
        ${hasHotelPrice
          ? `<span class="lodge-p">¥${Math.round(hotel.price_avg)}/晚·间</span>`
          : `<span class="lodge-p na">房价需核实</span>`}
        ${priceSrc ? `<span class="lodge-src">${esc(priceSrc)}</span>` : ""}
        ${hotel && hotel.address
          ? `<span class="lodge-a">${esc(String(hotel.address).slice(0, 24))}</span>` : ""}
        ${!hasHotelPrice
          ? `<button class="lodge-est" type="button" data-day="${i + 1}">用参考价</button>` : ""}
        <button class="lodge-edit" type="button" data-day="${i + 1}"
                data-name="${esc(hotelName)}"
                data-price="${hasHotelPrice ? Math.round(hotel.price_avg) : ""}">
          ${hasHotelPrice ? "改价" : "填房价"}</button>
        <a class="lodge-map" href="${mapHref}" target="_blank" rel="noopener">高德看价</a>
      </div>` : "";

    return `
      <div class="day">
        <div class="day-head">
          <span class="day-no">第 ${i + 1} 天</span>
          ${d.date ? `<span class="day-date">${esc(d.date)}</span>` : ""}
          <span class="weather ${d.weather && d.weather.is_rainy ? "rainy" : ""}">${w}</span>
        </div>
        ${warns}${slots}${lodge}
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
  boardPane.querySelectorAll(".lodge-edit").forEach((btn) => {
    btn.addEventListener("click", () =>
      editLodgingPrice(Number(btn.dataset.day), btn.dataset.name, btn.dataset.price));
  });
  boardPane.querySelectorAll(".lodge-est").forEach((btn) => {
    btn.addEventListener("click", () => estimateLodgingPrice(Number(btn.dataset.day)));
  });
  boardPane.querySelectorAll(".route-edit").forEach((btn) => {
    btn.addEventListener("click", () => editIntercityPrice(btn.dataset.price));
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

// ---------- 参考价估算：用户点击才触发（估算不是报价，后端标 price_source=estimate） ----------
async function estimateLodgingPrice(day) {
  const r = await fetch(`/api/trip/${sessionId}/lodging-price`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ day, source: "estimate" }),
  });
  const body = await r.json();
  if (!r.ok) {
    addMsg("warn", `估算失败：${body.detail || r.status}`);
    return;
  }
  renderPlan(body);
}

// ---------- 手填房价（最权威）：直接改当晚房价并重算住宿与预算 ----------
async function editLodgingPrice(day, hotelName, current) {
  const raw = window.prompt(
    `「${hotelName}」每间夜房价（元）。填你查到的实际价（留空 = 清除该晚房价，回到待核实）：`,
    current || "");
  if (raw === null) return;
  const t = raw.trim();
  let price = null;
  if (t) {
    price = Number(t);
    if (!Number.isFinite(price) || price <= 0) {
      addMsg("warn", "房价请填正数（元/晚/间）");
      return;
    }
  }
  const r = await fetch(`/api/trip/${sessionId}/lodging-price`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ day, price }),
  });
  const body = await r.json();
  if (!r.ok) {
    addMsg("warn", `改不了：${body.detail || r.status}`);
    return;
  }
  renderPlan(body);
}

// ---------- 大交通票价（整单总价）：用户在高德/12306查价后填回来，重算预算 ----------
async function editIntercityPrice(current) {
  const raw = window.prompt(
    `大交通票价（元，整单往返总价，几人都算在内）。填你查到的实际价（留空 = 清除）：`,
    current || "");
  if (raw === null) return;
  const t = raw.trim();
  let price = null;
  if (t) {
    price = Number(t);
    if (!Number.isFinite(price) || price <= 0) {
      addMsg("warn", "票价请填正数（元，整单总价）");
      return;
    }
  }
  const r = await fetch(`/api/trip/${sessionId}/intercity-price`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ price }),
  });
  const body = await r.json();
  if (!r.ok) {
    addMsg("warn", `改不了：${body.detail || r.status}`);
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
