const $ = (q, from = document) => from.querySelector(q);
const page = $("#page");
const memory = {
  get(name, or) { try { return localStorage.getItem(name) ?? or; } catch { return or; } },
  set(name, value) { try { localStorage.setItem(name, value); } catch { /* private window: forgotten on reload */ } },
};
const state = { tab: "live", channel: null, hours: Number(memory.get("hours", 48)), live: null, log: null, open: new Set(), inside: {}, shown: {},
  alerts: memory.get("alerts") === "on",
  told: JSON.parse(memory.get("told", "{}")), videos: 60, dates: null };  // [first day, last day] as 2026-12-31, while custom dates are picked

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const full = (n) => Math.round(n).toLocaleString();
const short = (n) => n == null ? "" : n < 1000 ? String(n) : Intl.NumberFormat("en", { notation: "compact", maximumSignificantDigits: 3 }).format(n);
const clock = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
const dayName = (t) => {
  const day = new Date(t * 1000), away = Math.round((new Date().setHours(0, 0, 0, 0) - new Date(day).setHours(0, 0, 0, 0)) / 864e5);
  return away === 0 ? "Today" : away === 1 ? "Yesterday" : day.toLocaleDateString([], { weekday: "long", day: "numeric", month: "long" });
};
const midnight = (day, add = 0) => { const [y, m, d] = day.split("-").map(Number); return new Date(y, m - 1, d + add).getTime() / 1000; };
const dayOf = (t) => { const d = new Date(t * 1000); return [d.getFullYear(), d.getMonth() + 1, d.getDate()].map((n) => String(n).padStart(2, "0")).join("-"); };
const shortDay = (day) => new Date(midnight(day) * 1000).toLocaleDateString([], { day: "numeric", month: "short" });
const icon = (d) => `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${d}</svg>`;
const ICONS = {
  all: icon('<rect x="2" y="2" width="5" height="5" rx="1.5"/><rect x="9" y="2" width="5" height="5" rx="1.5"/><rect x="2" y="9" width="5" height="5" rx="1.5"/><rect x="9" y="9" width="5" height="5" rx="1.5"/>'),
  close: icon('<path d="m4.5 4.5 7 7m0-7-7 7"/>'),
  bell: icon('<path d="M8 2a4 4 0 0 0-4 4c0 3.5-1.5 5-1.5 5h11S12 9.5 12 6a4 4 0 0 0-4-4ZM6.7 13.5a1.5 1.5 0 0 0 2.6 0"/>'),
  down: '<svg class="arrow" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m4 6 4 4 4-4"/></svg>',
};

async function ask(path, body) {
  let reply;
  try {
    reply = await fetch(path, body && { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  } catch { throw new Error("The dashboard isn't running. Start it again on your computer."); }
  const answer = await reply.json();
  if (!reply.ok) throw new Error(answer.error);
  return answer;
}
const query = (o) => new URLSearchParams(Object.entries(o).filter(([, v]) => v != null)).toString();

function toast(text, action, act) {
  const box = $("#toast");
  box.innerHTML = `<span>${esc(text)}</span>${action ? `<button class="pill">${esc(action)}</button>` : ""}`;
  box.className = action ? "" : "plain";
  box.hidden = false;
  if (action) $("button", box).onclick = () => { box.hidden = true; act(); };
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { box.hidden = true; }, 6000);
}

/* A switch's picked fill is one element that slides to the option clicked. */
function pick(group, chosen) {
  for (const b of group.querySelectorAll("button")) b.setAttribute("aria-pressed", b === chosen);
  const slide = $(".slide", group);
  slide.style.width = `${chosen.offsetWidth}px`;
  slide.style.transform = `translateX(${chosen.offsetLeft}px)`;
}

const thumb = (id) => `<span class="pic"><img src="/picture/${esc(id)}.jpg" alt="" loading="lazy"></span>`;
const videoCell = (v, under) => `<span class="video">${thumb(v.id)}<span><span class="strong cut">${esc(v.title)}</span>${under ? `<span class="quiet cut">${esc(under)}</span>` : ""}</span></span>`;
const link = (v) => `https://www.youtube.com/${v.kind === "short" ? "shorts/" : "watch?v="}${encodeURIComponent(v.id)}`;

/* First run: the key, then a channel if none is connected on Algrow. */
function start(kind) {
  if (page.dataset.view === kind) return;
  page.dataset.view = kind;
  page.className = "alone";
  $("#bar").hidden = true;
  const key = kind === "key";
  const back = key && state.live.has_key;
  page.innerHTML = `<div class="start"><img src="/algrow.png" alt="Algrow" width="40" height="40">
    <h1>${key ? "Paste your Algrow API key" : "Add your channel"}</h1>
    <form><div class="field"><input ${key ? 'type="password" placeholder="API key" aria-label="API key"' : 'placeholder="@handle or link" aria-label="Channel"'} autocomplete="off" spellcheck="false">
    <button class="pill main">${key ? "Continue" : "Add"}</button></div><p class="wrong" hidden></p></form>
    ${key ? '<a class="quiet" href="https://algrow.online/settings?tab=api-keys" target="_blank" rel="noopener">Get your key</a>' : ""}${back ? '<button class="pill" data-back>Back</button>' : ""}</div>`;
  if (back) $("[data-back]", page).onclick = () => { state.rekey = false; show(); };
  $("input", page).focus();
  $("form", page).onsubmit = (e) => { e.preventDefault(); send(e.target, key ? "/api/key" : "/api/channels", key ? "key" : "channel"); };
}

async function send(form, path, name) {
  const input = $("input", form), button = $("button", form), wrong = $(".wrong", form);
  if (!input.value.trim()) return false;
  button.disabled = true;
  wrong.hidden = true;
  try {
    await ask(path, { [name]: input.value });
    input.value = "";
    state.rekey = false;
    await tick();
    return true;
  } catch (e) {
    wrong.textContent = e.message;
    wrong.hidden = false;
    return false;
  } finally { button.disabled = false; }
}

/* Both pages are built once and shown in turn, so going back and forth is instant. */
function frame() {
  if (page.dataset.view !== "main") {
    page.dataset.view = "main";
    page.className = "";
    $("#bar").hidden = false;
    page.innerHTML = `<nav class="card channels scroll" aria-label="Channels"></nav><div class="content">
    <section class="card now"><div class="top">
      <div class="number" id="picked" hidden><span class="quiet"></span><b></b></div>
      <div class="number"><span class="quiet">Last 60 minutes</span><b id="h1"></b></div>
      <div class="number"><span class="quiet" id="day"></span><b id="h24"></b></div>
      <div class="number" id="two"><span class="quiet">48 hours</span><b id="h48"></b></div>
      <div class="range"><div class="switch" id="range"><span class="slide"></span><button data-hours="24">24 hours</button><button data-hours="48">48 hours</button><button data-hours="168">7 days</button><button data-custom aria-expanded="false">Custom</button></div>
      <div class="dates" hidden><label>From<input type="date" id="from" required></label><label>To<input type="date" id="to" required></label></div></div>
    </div><div id="chart"></div></section>
    <section class="card list videos scroll"></section></div>
    <section class="card log scroll" hidden></section>`;
    sizes.observe($("#range"));
  }
  if ($(".log", page).hidden === (state.tab === "log")) {
    $(".content", page).hidden = state.tab === "log";
    $(".log", page).hidden = state.tab !== "log";
    slides();
  }
}
function slides() {
  pick($("#tabs"), $(`[data-tab=${state.tab}]`));
  if ($("#range")) pick($("#range"), $(state.dates ? "[data-custom]" : `[data-hours="${state.hours}"]`));
}

/* Make `box` hold these rows: [{key, html, live: [text, ...]}]. Rows that are already there stay, pictures and all;
   only the texts that changed are written (into the row's [data-n] places). */
function rows(box, list, make = "a") {
  const old = new Map();
  for (const node of box.children) if (node.key) old.set(node.key, node);
  const head = box.querySelector(":scope > .titles");
  let at = head ? head.nextSibling : box.firstChild;
  for (const { key, html, live = [], set } of list) {
    let node = old.get(key);
    old.delete(key);
    if (!node || node.was !== html) {
      const fresh = document.createElement(make);
      fresh.innerHTML = html;
      fresh.key = key;
      fresh.was = html;
      fresh.places = fresh.querySelectorAll("[data-n]");
      fresh.texts = [];
      if (node) { if (at === node) at = node.nextSibling; node.remove(); }
      node = fresh;
    }
    live.forEach((text, n) => {
      if (node.texts[n] === text) return;
      node.texts[n] = text;
      node.places[n].textContent = text;
      node.places[n].hidden = text === "";
    });
    set?.(node);
    if (node === at) { at = at.nextSibling; continue; }
    const focus = node.contains(document.activeElement) && document.activeElement;
    box.insertBefore(node, at);
    focus && focus.focus({ preventScroll: true });
  }
  for (const node of old.values()) node.remove();
}

function channels() {
  const all = state.live.channels, box = $(".channels", page);
  if (!box.firstChild) box.innerHTML = '<div class="head titles"><span>Channel</span><span>60 min</span></div>';
  const list = all.map((c) => ({ ...c, under: c.first_check ? (c.subscribers == null ? "" : `${short(c.subscribers)} subscribers`) : "Reading videos…" }));
  if (all.length > 1) list.unshift({ id: null, title: "All channels", under: `${all.length} channels`, h1: all.reduce((n, c) => n + c.h1, 0) });
  rows(box, list.map((c) => ({
    key: c.id || "all",
    html: `<button>${c.avatar ? `<img class="face" src="/picture/${esc(c.id)}.jpg" alt="">` : `<span class="face">${c.id ? esc([...c.title][0] || "") : ICONS.all}</span>`}
    <span class="who"><span class="name cut">${esc(c.title)}</span><span class="${c.error ? "wrong" : "quiet"} cut" title="${esc(c.error || "")}" data-n></span></span>
    <span class="gain" data-n></span></button>
    ${c.id ? `<button class="round" data-remove aria-label="Remove ${esc(c.title)}">${ICONS.close}</button>` : ""}`,
    live: [c.error || c.under || "", c.first_check || !c.id ? short(c.h1) : ""],
    set: (node) => {
      const picked = state.channel === c.id;
      node.className = `channel${c.id ? " can" : ""}${picked ? " on" : ""}`;
      node.dataset.id = c.id || "";
      node.firstChild.setAttribute("aria-pressed", picked);
    },
  })), "div");
}

/* Until a full day is logged, say since when the number counts. */
const sinceDay = (live) => live.since && live.now - live.since < 86400 ? `Since ${clock(live.since)}` : "24 hours";

/* Dates more than a week apart get one bar a day. */
function byDay(hours) {
  const days = new Map();
  for (const h of hours) {
    const day = dayOf(h.hour), d = days.get(day) || { day, hour: h.hour, views: 0, estimated: false, before: true };
    d.views += h.views; d.estimated ||= h.estimated; d.before &&= h.before;
    days.set(day, d);
  }
  return [...days.values()];
}

function chart(given) {
  const live = { hours: given.hours.length > 170 ? byDay(given.hours) : given.hours };
  const lastHour = given.hours.at(-1).hour, toNow = lastHour + 3600 > given.now;
  const box = $("#chart"), most = live.hours.reduce((n, h) => Math.max(n, h.views), 1);
  let bars = $(".bars", box);
  if (!bars || bars.children.length !== live.hours.length) {
    box.innerHTML = `<div class="bars">${live.hours.map(() => '<button><i></i></button>').join("")}</div><div class="axis"></div>`;
    bars = $(".bars", box);
    bars.classList.toggle("many", live.hours.length > 100 && innerWidth < 900);
  }
  live.hours.forEach((h, i) => {
    const b = bars.children[i], now = toNow && i === live.hours.length - 1;
    b.className = h.before ? "none" : h.estimated ? "guess" : now ? "part" : "";
    const high = `${Math.max(h.views, 0) / most * 100}%`;
    if (b.high !== high) { b.high = high; b.firstChild.style.height = high; }
    b.disabled = h.before;
    b.dataset.hour = h.hour;
    if (h.day) b.dataset.day = h.day; else delete b.dataset.day;
    const when = h.day ? dayName(h.hour) : `${live.hours.length > 24 || dayName(h.hour) !== "Today" ? `${dayName(h.hour)}, ` : ""}${clock(h.hour)} to ${now ? "now" : clock(h.hour + 3600)}`;
    b.dataset.tip = JSON.stringify([h.before ? "Not logged yet" : `${full(h.views)} views`, when, h.estimated ? "Estimated: the dashboard was off" : ""]);
    b.setAttribute("aria-label", `${when}: ${h.before ? "not logged yet" : `${full(h.views)} views`}`);
  });
  const at = [...new Set([0, .25, .5, .75].map((p) => live.hours[Math.floor(p * live.hours.length)].hour))];
  $(".axis", box).innerHTML = at.map((t) => `<span>${live.hours[0].day ? shortDay(dayOf(t)) : live.hours.length > 24 ? `${new Date(t * 1000).toLocaleDateString([], { weekday: "short" })} ${new Date(t * 1000).toLocaleTimeString([], { hour: "numeric" })}` : clock(t)}</span>`).join("") + `<span>${toNow ? "Now" : live.hours[0].day ? shortDay(dayOf(lastHour)) : clock(lastHour + 3600)}</span>`;
}

function videos(live) {
  const box = $(".videos", page), kind = state.dates ? "dates" : "now";
  if (box.kind !== kind) {
    box.kind = kind;
    box.classList.toggle("picked", !!state.dates);
    box.innerHTML = `<div class="row titles"><h2>${state.dates ? "Top videos" : "Climbing now"}</h2>${state.dates ? '<span class="end">Views</span>'
      : '<span class="end">60 min</span><span class="end wide" id="dayhead"></span>'}<span class="end wide">All views</span></div>`;
  }
  if (!state.dates) $("#dayhead").textContent = sinceDay(live);
  const waiting = state.dates ? "No views logged on these dates." : !live.since ? "Reading your videos…"
    : live.now - live.since < 1500 ? `Logging since ${clock(live.since)}. The first views show up after the next check${live.next_check ? `, around ${clock(live.next_check + 30)}` : ""}.`
    : live.now - live.since < 86400 ? "No new views yet." : "No new views in the last 24 hours.";
  const list = live.videos.map((v) => ({
    key: v.id,
    html: `<a class="row" href="${link(v)}" target="_blank" rel="noopener">${videoCell(v, state.channel ? "" : v.channel)}
      <span class="end strong">${state.dates ? "" : '<span class="times" data-n></span>'}<span data-n></span></span>
      ${state.dates ? "" : '<span class="end wide" data-n></span>'}<span class="end quiet wide" data-n></span></a>`,
    live: state.dates ? [short(v.gained), short(v.views)]
      : [v.times >= 2 ? `${v.times >= 10 ? Math.round(v.times) : v.times}x` : "", short(v.h1), short(v.h24), short(v.views)],
  }));
  if (!list.length) list.push({ key: "empty", html: '<p class="empty" data-n></p>', live: [waiting] });
  rows(box, list, "div");
}

/* A notification when a video of any channel runs at 3 times its usual hour, once a day for each video. */
function alerts(live) {
  if (!state.alerts || !("Notification" in window)) return;
  for (const [id, at] of Object.entries(state.told)) if (live.now - at > 86400) delete state.told[id];
  for (const v of live.rising) {
    if (state.told[v.id]) continue;
    state.told[v.id] = live.now;
    memory.set("told", JSON.stringify(state.told));
    const note = new Notification(`${v.title} is taking off`, { body: `${full(v.h1)} views in the last 60 minutes, ${v.times} times its usual hour. ${v.channel}`, icon: "/algrow.png", tag: v.id });
    note.onclick = () => window.open(link(v), "_blank", "noopener");
  }
}

function bell() {
  const b = $("#bell");
  b.hidden = !("Notification" in window);
  b.innerHTML = ICONS.bell;
  b.classList.toggle("on", state.alerts);
  b.setAttribute("aria-pressed", state.alerts);
  b.title = state.alerts ? "Turn off alerts" : "Alert me when a video takes off";
  b.setAttribute("aria-label", b.title);
}

function log() {
  const box = $(".log", page), data = state.log;
  if (!data?.hours) return;
  if (!box.firstChild) box.innerHTML = '<div class="titles"><h2>Hourly log</h2><a class="pill" download>Download</a></div>';
  $(".titles a", box).href = `/hourly-views.csv?${query({ channel: state.channel })}`;
  const most = data.hours.reduce((n, h) => Math.max(n, h.views), 1);
  const totals = {}, list = [];
  for (const h of data.hours) { h.day = dayOf(h.hour); totals[h.day] = (totals[h.day] || 0) + h.views; }
  let day = null;
  for (const h of data.hours) {
    if (h.day !== day) {
      day = h.day;
      list.push({ key: `day ${day}`, html: '<div class="day"><span data-n></span><span data-n></span></div>', live: [dayName(h.hour), `${full(totals[day])} views`] });
    }
    const open = state.open.has(h.hour), inside = open && state.inside[h.hour];
    list.push({
      key: `hour ${h.hour}`,
      html: `<button class="row" data-hour="${h.hour}"><span>${clock(h.hour)}</span><span class="strong end" data-n></span><span class="track"><i></i></span>
        ${h.id ? videoCell({ id: h.id, title: h.title }, " ").replace('<span class="quiet cut">', '<span class="quiet cut" data-n>') : '<span class="quiet">No new views</span>'}${h.videos ? ICONS.down : ""}</button>`,
      live: [`${h.estimated ? "~" : ""}${full(h.views)}`, ...(h.id ? [`${full(h.gained)} views${h.videos > 1 ? `, ${full(h.videos - 1)} more ${h.videos === 2 ? "video" : "videos"}` : ""}`] : [])],
      set: (node) => {
        const b = node.firstChild, wide = `${Math.max(h.views, 0) / most * 100}%`;
        b.setAttribute("aria-expanded", open);
        b.disabled = !h.videos;
        b.classList.toggle("guess", h.estimated);
        b.title = h.estimated ? "Estimated: the dashboard was off" : "";
        if (node.wide !== wide) { node.wide = wide; $("i", b).style.width = wide; }
      },
    });
    if (inside) list.push({
      key: `inside ${h.hour}`,
      html: `<div class="inside" data-inside="${h.hour}"></div>`,
      set: (node) => rows(node.firstChild, inside.slice(0, state.shown[h.hour] || 40).map((v) => ({
        key: v.id,
        html: `<a class="row" href="${link(v)}" target="_blank" rel="noopener">${videoCell(v, state.channel ? "" : v.channel)}<span class="end strong" data-n></span></a>`,
        live: [full(v.gained)],
      })), "div"),
    });
  }
  if (!data.hours.length) list.push({ key: "empty", html: '<p class="empty">The first hour shows up when your videos have been read.</p>' });
  if (data.older) list.push({ key: "more", html: '<div class="more"><button class="pill" data-older>Show older</button></div>' });
  rows(box, list, "div");
}

/* The log, a week at a time, each from a midnight here. */
async function readLog() {
  const channel = state.channel, pages = state.log?.pages || 1, hours = [];
  let before = null, older = null;
  for (let i = 0; i < pages; i++) {
    const from = midnight(dayOf((before || Date.now() / 1000) - 1), -7);
    const data = await ask(`/api/log?${query({ channel, before, from })}`);
    hours.push(...data.hours);
    older = before = data.older && from;
    if (!older) break;
  }
  await Promise.all([...state.open].map(async (hour) => { state.inside[hour] = (await ask(`/api/hour?${query({ channel, hour })}`)).videos; }));
  if (channel !== state.channel || pages < (state.log?.pages || 1)) return;  // a later click asked for something else
  state.log = { hours, older, pages, version: state.live.version };
  if (state.tab === "log" && page.dataset.view === "main") log();
}

function show() {
  const live = state.live;
  if (!live.has_key || state.rekey) return start("key");
  if (!live.channels.length) return start("channel");
  frame();
  channels();
  // Every channel failing the same way is the key, the plan or the connection: say it once, in full, with the way out.
  const error = live.channels.every((c) => c.error && c.error === live.channels[0].error) && live.channels[0].error;
  $("#checked").textContent = error || (live.checking ? "Checking…" : live.last_check ? `Checked ${clock(live.last_check)}` : "");
  $("#checked").classList.toggle("wrong", !!error);
  $("#rekey").hidden = !error || !/key|plan|subscription/i.test(error);
  alerts(live);
  if (state.tab !== "live") return log();
  $("#day").textContent = sinceDay(live);
  $("#picked").hidden = !state.dates;
  if (state.dates) {
    const [from, to] = state.dates.map(shortDay);
    $("#picked span").textContent = from === to ? from : `${from} to ${to}`;
    $("#picked b").textContent = full(live.range);
  }
  $("#two").hidden = !!state.dates || !live.since || live.now - live.since < 172800;
  for (const id of ["h1", "h24", "h48"]) $(`#${id}`).textContent = live.since ? full(live[id]) : "…";
  chart(live);
  videos(live);
}

const sizes = new ResizeObserver(() => { if (!$("#bar").hidden) slides(); });  // the font arrives after the first paint
let turn = 0;
async function refresh() {
  const mine = ++turn;
  const picked = state.dates && { from: midnight(state.dates[0]), to: midnight(state.dates[1], 1) };
  const live = await ask(`/api/live?${query({ channel: state.channel, hours: state.hours, videos: state.videos, ...picked })}`);
  if (mine !== turn) return;  // a later click already asked for something else
  if (state.channel && !live.channels.some((c) => c.id === state.channel)) { state.channel = null; return refresh(); }
  state.live = live;
  show();
  if (state.tab === "log" && live.channels.length && (state.log?.version !== live.version || !state.log.hours)) await readLog();
}
async function tick() {
  clearTimeout(tick.timer);
  try { await refresh(); } catch (e) { toast(e.message); }
  clearTimeout(tick.timer);  // another one may have ended meanwhile
  const loading = state.live?.checking || state.live?.channels.some((c) => !c.first_check);
  tick.timer = setTimeout(tick, loading ? 3000 : 15000);
}

function choose(channel) {
  state.channel = channel;
  state.log = null;
  state.videos = 60;
  state.open.clear();
  channels();  // the click shows at once, the numbers follow
  tick();
}
async function openHour(hour) {
  delete state.shown[hour];
  if (state.open.has(hour)) state.open.delete(hour);
  else {
    state.inside[hour] = (await ask(`/api/hour?${query({ channel: state.channel, hour })}`)).videos;
    state.open.add(hour);
  }
  log();
}

function dates(open) {
  const box = $(".dates", page);
  if (!box || box.hidden === !open) return;
  box.hidden = !open;
  $("[data-custom]").setAttribute("aria-expanded", open);
  if (!open) return;
  const today = dayOf(Date.now() / 1000), first = dayOf(state.live.since || Date.now() / 1000);
  for (const input of box.querySelectorAll("input")) { input.min = first; input.max = today; }
  [$("#from").value, $("#to").value] = state.dates || [first, today];
}
/* The page follows each date as it is picked. A half-typed date or one outside the log changes nothing yet. */
async function pickDates(changed) {
  const from = $("#from"), to = $("#to");
  if (!from.validity.valid || !to.validity.valid) return;
  if (from.value > to.value) (changed === from ? to : from).value = changed.value;
  state.dates = [from.value, to.value];
  slides();
  await refresh();
}
page.addEventListener("change", (e) => { if (e.target.type === "date") pickDates(e.target).catch((err) => toast(err.message)); });
document.addEventListener("pointerdown", (e) => { document.body.classList.remove("keys"); if (!e.target.closest(".range")) dates(false); });
document.addEventListener("keydown", (e) => { if (e.key === "Tab") document.body.classList.add("keys"); if (e.key === "Escape") dates(false); });

$("#tabs").onclick = (e) => { const tab = e.target.dataset.tab; if (tab) { state.tab = tab; show(); tick(); } };
page.onclick = async (e) => {
  const range = e.target.closest("[data-hours]"), bar = e.target.closest(".bars button"), row = e.target.closest(".log button[data-hour]");
  const remove = e.target.closest("[data-remove]"), channel = e.target.closest(".channel");
  try {
    if (remove) {
      const id = channel.dataset.id, name = state.live.channels.find((c) => c.id === id).title;
      await ask("/api/channels/remove", { id });
      await refresh();
      toast(`${name} removed. Its log is kept.`, "Undo", async () => { await ask("/api/channels/restore", { id }); tick(); });
    } else if (channel) choose(channel.dataset.id || null);
    else if (e.target.closest("[data-custom]")) {
      dates($(".dates", page).hidden);
      if (!state.dates) await pickDates($("#from"));
    } else if (range) { dates(false); state.dates = null; state.hours = Number(range.dataset.hours); memory.set("hours", state.hours); pick($("#range"), range); await refresh(); }
    else if (bar?.dataset.day) { state.dates = [bar.dataset.day, bar.dataset.day]; $("#tip").hidden = true; slides(); await refresh(); }
    else if (bar) {
      const hour = Number(bar.dataset.hour);
      $("#tip").hidden = true;
      state.tab = "log"; state.log = { pages: Math.max(1, Math.ceil((Date.now() / 1000 - hour) / 604800)) }; state.open = new Set([hour]);
      await refresh();
      $(`.log [data-hour="${hour}"]`)?.scrollIntoView({ block: "center" });
    } else if (row) await openHour(Number(row.dataset.hour));
    else if (e.target.closest("[data-older]")) { state.log = { ...state.log, pages: state.log.pages + 1 }; await readLog(); }
  } catch (err) { toast(err.message); }
};
page.addEventListener("mousemove", (e) => {
  const bar = e.target.closest?.(".bars button"), tip = $("#tip");
  tip.hidden = !bar;
  if (!bar) return;
  const [views, when, note] = JSON.parse(bar.dataset.tip);
  tip.innerHTML = `<b>${esc(views)}</b><span class="quiet">${esc(when)}</span>${note ? `<br><span class="quiet">${esc(note)}</span>` : ""}`;
  const at = bar.getBoundingClientRect(), wide = tip.offsetWidth;
  tip.style.left = `${Math.min(Math.max(at.left + at.width / 2 - wide / 2, 8), innerWidth - wide - 8)}px`;
  tip.style.top = `${at.top - tip.offsetHeight - 8}px`;
});
/* More videos as the list is scrolled, and what is in sight only is drawn (style.css, content-visibility). */
document.addEventListener("scroll", () => {
  const near = (el) => { const at = el?.getBoundingClientRect(); return at && at.bottom > 0 && at.top < innerHeight + 1500; };
  if (state.tab === "log") {
    let more = false;
    for (const box of page.querySelectorAll(".inside")) {
      const hour = box.dataset.inside, n = box.children.length;
      if (n < (state.inside[hour]?.length || 0) && near(box.lastElementChild)) { state.shown[hour] = n + 60; more = true; }
    }
    if (more) log();
    return;
  }
  const last = $(".videos", page)?.lastElementChild;
  if (!last || last.parentNode.children.length <= Math.min(state.videos, state.live.videos_total) || state.live.videos_total <= state.videos || last.getBoundingClientRect().top > innerHeight + 1500) return;
  state.videos += 120;
  refresh().catch(() => {});
}, { capture: true, passive: true });
page.addEventListener("mouseleave", () => { $("#tip").hidden = true; });
$("#bell").onclick = async () => {
  if (!state.alerts && await Notification.requestPermission() !== "granted") return toast("Your browser is blocking notifications for this page.");
  state.alerts = !state.alerts;
  memory.set("alerts", state.alerts ? "on" : "off");
  bell();
};
$("#rekey").onclick = () => { state.rekey = true; show(); };
sizes.observe($("#tabs"));
document.addEventListener("load", (e) => { if (e.target.tagName === "IMG") e.target.hidden = false; }, true);
const adder = $("#adder");
$("#add").onclick = () => { $(".wrong", adder).hidden = true; adder.showModal(); $("input", adder).focus(); };
adder.onclick = (e) => { if (e.target === adder) adder.close(); };
$("form", adder).onsubmit = async (e) => { e.preventDefault(); if (await send(e.target, "/api/channels", "channel")) adder.close(); };
/* A video's picture arrives a moment after its first views: look again a few times before leaving it grey. */
document.addEventListener("error", (e) => {
  const img = e.target, n = Number(img.dataset?.again || 0);
  if (img.tagName !== "IMG") return;
  img.hidden = true;
  img.loading = "eager";  // a hidden picture is never "in sight"
  setTimeout(() => { if (!img.isConnected) return; img.dataset.again = n + 1; img.src = `${img.src.split("?")[0]}?${n + 1}`; }, n < 6 ? 5000 : 300000);
}, true);
bell();
tick();
