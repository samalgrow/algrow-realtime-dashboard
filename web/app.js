const $ = (q, from = document) => from.querySelector(q);
const page = $("#page");
const memory = {
  get(name, or) { try { return localStorage.getItem(name) ?? or; } catch { return or; } },
  set(name, value) { try { localStorage.setItem(name, value); } catch { /* private window: forgotten on reload */ } },
};
const state = { tab: memory.get("tab", "live"), order: memory.get("order", "climbing"), kind: memory.get("kind", ""), channel: null, hours: Number(memory.get("hours", 24)), live: null, log: null, open: new Set(), days: new Set(), inside: {}, shown: {},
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
/* How long ago a video came out: 3 hours, 5 days, then its date. */
const age = (t, now) => {
  const h = Math.max(0, (now - t) / 3600), n = (x, unit) => `${x} ${unit}${x === 1 ? "" : "s"} ago`;
  return h < 1 ? "just out" : h < 48 ? n(Math.floor(h), "hour") : h < 720 ? n(Math.floor(h / 24), "day")
    : new Date(t * 1000).toLocaleDateString([], { day: h < 8000 ? "numeric" : undefined, month: "short", year: h < 8000 ? undefined : "numeric" });
};
const icon = (d) => `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${d}</svg>`;
const ICONS = {
  all: icon('<rect x="2" y="2" width="5" height="5" rx="1.5"/><rect x="9" y="2" width="5" height="5" rx="1.5"/><rect x="2" y="9" width="5" height="5" rx="1.5"/><rect x="9" y="9" width="5" height="5" rx="1.5"/>'),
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
const face = (c) => c.avatar ? `<img class="face" src="/picture/${esc(c.id)}.jpg" alt="">` : `<span class="face">${c.id ? esc([...c.title][0] || "") : ICONS.all}</span>`;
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
      <div class="number" id="hour"><span class="quiet">Last 60 minutes</span><b></b><span class="change"></span></div>
      <div class="number" id="period"><span class="quiet"></span><b></b><span class="change"></span></div>
      <div class="range"><div class="switch" id="range"><span class="slide"></span><button data-hours="24">24 hours</button><button data-hours="48">48 hours</button><button data-hours="168">7 days</button><button data-custom aria-expanded="false">Custom</button></div>
      <div class="dates" hidden><label>From<input type="date" id="from" required></label><label>To<input type="date" id="to" required></label></div></div>
    </div><div id="chart"></div></section>
    <section class="card list videos scroll"><div class="row titles"><div class="switch" id="order"><span class="slide"></span><button data-order="climbing">Climbing</button><button data-order="top">Most views</button><button data-order="newest">Newest</button></div>
      <span class="end wide">60 min</span><span class="end" id="column"></span><span class="end wide">All views</span></div></section></div>
    <section class="card log scroll" hidden></section>`;
    sizes.observe($("#range"));
    sizes.observe($("#order"));
  }
  if ($(".log", page).hidden === (state.tab === "log")) {
    $(".content", page).hidden = state.tab === "log";
    $(".log", page).hidden = state.tab !== "log";
    slides();
  }
}
function slides() {
  pick($("#tabs"), $(`[data-tab=${state.tab}]`));
  if (!$("#kinds").hidden) pick($("#kinds"), $(`[data-kind="${state.kind}"]`));
  if (!$("#range")) return;
  pick($("#range"), $(state.dates ? "[data-custom]" : `[data-hours="${state.hours}"]`));
  pick($("#order"), $(`[data-order="${order()}"]`));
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
      node.times = "";
    });
    set?.(node);
    if (node === at) { at = at.nextSibling; continue; }
    const focus = node.contains(document.activeElement) && document.activeElement;
    box.insertBefore(node, at);
    focus && focus.focus({ preventScroll: true });
  }
  for (const node of old.values()) node.remove();
}

/* The time everything on the page is about, in words. */
function period(live) {
  if (state.dates) { const [a, b] = state.dates.map(shortDay); return a === b ? a : `${a} to ${b}`; }
  if (live.since && live.now - live.since < state.hours * 3600) return `Since ${live.now - live.since < 72000 ? "" : `${new Date(live.since * 1000).toLocaleDateString([], { weekday: "short" })} `}${clock(live.since)}`;
  return state.hours === 168 ? "7 days" : `${state.hours} hours`;
}
/* Past dates have no "now": their videos come by views. And before the first views there are only the newest. */
const order = () => state.live && !state.live.last_views ? "newest" : state.dates && state.order === "climbing" ? "top" : state.order;

/* +12%, or in words with what it is held against. Nothing is said when there is nothing to compare. */
function change(node, percent, than) {
  const up = percent >= 3, down = percent <= -3;
  const text = percent == null ? "" : than
    ? percent >= 900 ? `${Math.round(percent / 100 + 1)} times ${than}` : up || down ? `${Math.abs(percent)}% ${up ? "more" : "less"} than ${than}` : `Same as ${than}`
    : percent >= 900 ? `${Math.round(percent / 100 + 1)}x` : up || down ? `${up ? "+" : "−"}${Math.abs(percent)}%` : "";
  if (node.textContent !== text) node.textContent = text;
  node.classList.toggle("up", up);
  node.classList.toggle("down", percent <= -30);  // a fall to notice, not a slow day
}

function channels() {
  const live = state.live, all = live.channels, box = $(".channels", page), name = live.tab === "log" ? "Today" : period(live);
  if (!box.firstChild) box.innerHTML = '<div class="head titles"><span>Channel</span><span></span></div><select class="picker" aria-label="Channel"></select>';
  $(".head span:last-child", box).textContent = name;
  const list = all.map((c) => ({ ...c, under: !c.first_check ? "Reading videos…" : c.subscribers == null ? "" : `${short(c.subscribers)} subscribers` }));
  if (all.length > 1) list.unshift({ id: null, title: "All channels", under: `${all.length} channels`, first_check: all.some((c) => c.first_check),
    views: all.reduce((n, c) => n + c.views, 0), change: state.channel ? null : live.change });
  rows($(".all", box) || box.appendChild(Object.assign(document.createElement("div"), { className: "all" })), list.map((c) => ({
    key: c.id || "all",
    html: `<button>${face(c)}<span class="who"><span class="name cut">${esc(c.title)}</span><span class="quiet cut" data-n></span></span>
      <span class="gain"><b data-n></b><span class="change"></span></span></button>`,
    live: [c.error && !stopped() ? c.error : c.under, c.first_check ? short(c.views) : ""],
    set: (node) => {
      const picked = state.channel === c.id;
      node.className = `channel${c.id ? " can" : ""}${picked ? " on" : ""}`;
      node.dataset.id = c.id || "";
      node.firstChild.setAttribute("aria-pressed", picked);
      node.places[0].className = c.error && !stopped() ? "wrong cut" : "quiet cut";
      node.places[0].title = c.error || "";
      change($(".change", node), c.change);
    },
  })), "div");
  if (innerWidth > 900) return;
  const picker = $(".picker", box), options = list.map((c) => `<option value="${esc(c.id || "")}">${esc(c.title)}${c.first_check ? `, ${short(c.views)}${c.id ? "" : ` · ${name}`}` : ""}</option>`).join("");
  if (picker.was !== options) { picker.was = options; picker.innerHTML = options; }
  picker.value = state.channel || "";
}

/* More than 3 days get one bar a day. */
function byDay(hours) {
  const days = new Map();
  for (const h of hours) {
    const day = dayOf(h.hour), d = days.get(day) || { day, hour: h.hour, views: 0, n: 0, estimated: false, before: true };
    d.n += 1; d.views += h.views; d.estimated ||= h.estimated; d.before &&= h.before;
    days.set(day, d);
  }
  return [...days.values()];
}

function chart(given) {
  // Hours before the log began say nothing: a new dashboard's graph starts where its log does.
  const began = given.hours.findIndex((h) => !h.before), logged = given.hours.slice(began < 0 ? -12 : Math.min(began, Math.max(given.hours.length - 12, 0)));
  const live = { hours: given.hours.length > 72 ? byDay(given.hours).filter((d, i, all) => i || all.length < 5 || !d.before && (d.n > 22 || state.dates)) : logged };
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
    b.className = h.before ? "none" : h.estimated ? "guess" : now || h.day && h.n < 23 ? "part" : "";
    const high = `${Math.max(h.views, 0) / most * 100}%`;
    if (b.high !== high) { b.high = high; b.firstChild.style.height = high; }
    b.disabled = h.before;
    b.dataset.hour = h.hour;
    if (h.day) b.dataset.day = h.day; else delete b.dataset.day;
    const when = h.day ? dayName(h.hour) : `${live.hours.length > 24 || dayName(h.hour) !== "Today" ? `${dayName(h.hour)}, ` : ""}${clock(h.hour)} to ${now ? "now" : clock(h.hour + 3600)}`;
    b.dataset.tip = JSON.stringify([h.before ? "Not logged yet" : `${full(h.views)} views`, when, h.estimated ? "Estimated: the dashboard was off" : ""]);
    b.setAttribute("aria-label", `${when}: ${h.before ? "not logged yet" : `${full(h.views)} views`}`);
  });
  const few = live.hours[0].day && live.hours.length <= 14, axis = $(".axis", box);  // a name under every bar
  axis.classList.toggle("each", !!few);
  if (few) {
    axis.innerHTML = live.hours.map((h, i) => `<span>${toNow && i === live.hours.length - 1 ? "Today" : `${new Date(h.hour * 1000).toLocaleDateString([], { weekday: "short" })} ${new Date(h.hour * 1000).getDate()}`}</span>`).join("");
    return;
  }
  const at = [...new Set([0, .25, .5, .75].map((p) => live.hours[Math.floor(p * live.hours.length)].hour))];
  axis.innerHTML = at.map((t) => `<span>${live.hours[0].day ? shortDay(dayOf(t)) : live.hours.length > 24 ? `${new Date(t * 1000).toLocaleDateString([], { weekday: "short" })} ${new Date(t * 1000).toLocaleTimeString([], { hour: "numeric" })}` : clock(t)}</span>`).join("") + `<span>${toNow ? stopped() ? clock(state.live.last_check) : "Now" : live.hours[0].day ? shortDay(dayOf(lastHour)) : clock(lastHour + 3600)}</span>`;
}

function videos(live) {
  const box = $(".videos", page), kind = order();
  $("#column").textContent = period(live);
  $("[data-order=climbing]").hidden = !!state.dates;
  box.classList.toggle("past", !!state.dates);
  box.dataset.list = kind;
  const list = live.videos.map((v, i) => ({
    key: v.id,
    html: `<a class="row" href="${link(v)}" target="_blank" rel="noopener">${videoCell(v, " ").replace('<span class="quiet cut">', '<span class="quiet cut" data-n>')}
      <span class="end wide" data-n></span><span class="end strong" data-n></span><span class="end quiet wide" data-n></span></a>`,
    live: [[state.channel ? "" : v.channel, v.published ? age(v.published, live.now) : ""].filter(Boolean).join(" · "),
      live.last_views ? short(v.h1) : "", live.last_views ? short(v.gained) : "", short(v.views)],
    set: (node) => {
      const times = kind === "climbing" && v.times >= 1.5 ? `${v.times >= 10 ? Math.round(v.times) : v.times}x its usual` : kind === "climbing" && i < live.climbing ? "New" : "";
      if ((node.times || "") === times) return;
      node.times = times;
      const place = $(".video > span:last-child", node);
      $(".times", place)?.remove();
      if (times) $(".quiet", place).insertAdjacentHTML("afterbegin", `<span class="times">${times}</span>`);
    },
  }));
  const say = (key, text) => ({ key, html: '<p class="group" data-n></p>', live: [text] });
  if (!live.last_views) {
    list.unshift(say("wait", !live.since ? "Reading your videos…" : `Counting since ${clock(live.since)}. The first views show up ${live.next_check ? `around ${clock(live.next_check + 30)}` : "after the next check"}.`));
  } else if (kind === "climbing" && list.length) {
    if (live.climbing < list.length) list.splice(live.climbing, 0, say("rest", stopped() ? "Most viewed in the 60 minutes before it stopped" : `${live.climbing ? "" : "Nothing is above its usual right now. "}${state.channel || live.channels.length < 2 ? "Most viewed in the last 60 minutes" : "Most viewed in the last 60 minutes, the best of each channel first"}`));
  } else if (!list.length) list.push({ key: "empty", html: '<p class="empty" data-n></p>', live: [state.dates ? "No views logged on these dates." : state.kind ? `No new views on ${state.kind === "short" ? "Shorts" : "videos"} yet.` : "No new views yet."] });
  // The age is a text of its own row part, so a new hour doesn't redraw the row.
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

/* A row for each day, opened into its hours, opened into their videos. */
function log() {
  const box = $(".log", page), data = state.log;
  if (!data?.hours) return;
  if (!box.firstChild) box.innerHTML = '<div class="titles"><h2>Hourly log</h2><a class="pill" download>Download</a></div>';
  $(".titles a", box).href = `/hourly-views.csv?${query({ channel: state.channel, kind: state.kind })}`;
  const days = new Map(), list = [];
  for (const h of data.hours) {
    const day = dayOf(h.hour);
    if (!days.has(day)) days.set(day, []);
    days.get(day).push(h);
  }
  const sums = new Map([...days].map(([day, hours]) => [day, hours.reduce((n, h) => n + h.views, 0)]));
  const mostDay = Math.max(1, ...sums.values()), most = data.hours.reduce((n, h) => Math.max(n, h.views), 1);
  if (!state.days.size && days.size && days.size < 3) state.days.add([...days.keys()][0]);  // with more days, first the days
  const track = (node, part) => { const wide = `${Math.max(part, 0) * 100}%`; if (node.wide !== wide) { node.wide = wide; $("i", node).style.width = wide; } };
  for (const [day, hours] of days) {
    const shown = state.days.has(day);
    list.push({
      key: `day ${day}`,
      html: `<button class="row day" data-day="${day}"><span data-n></span><span class="end" data-n></span><span class="track"><i></i></span><span></span>${ICONS.down}</button>`,
      live: [dayName(hours[0].hour), full(sums.get(day))],
      set: (node) => { node.firstChild.setAttribute("aria-expanded", shown); track(node, sums.get(day) / mostDay); },
    });
    if (!shown) continue;
    let above = null;  // the hour above has the same top video: don't say it twice
    for (const h of hours) {
      const open = state.open.has(h.hour), inside = open && state.inside[h.hour], same = h.id && h.id === above;
      above = h.id;
      const under = h.id ? `${full(h.gained)} views${h.videos > 1 ? `, ${full(h.videos - 1)} more ${h.videos === 2 ? "video" : "videos"}` : ""}` : "";
      list.push({
        key: `hour ${h.hour}`,
        html: `<button class="row hour" data-hour="${h.hour}"><span>${clock(h.hour)}${h.hour + 3600 > state.live.now ? " so far" : ""}</span><span class="strong end" data-n></span><span class="track"><i></i></span>
          ${!h.id ? '<span class="quiet">No new views</span>' : same ? '<span class="quiet cut same" data-n></span>'
            : videoCell({ id: h.id, title: h.title }, " ").replace('<span class="quiet cut">', '<span class="quiet cut" data-n>')}${h.videos ? ICONS.down : ""}</button>`,
        live: [`${h.estimated ? "~" : ""}${full(h.views)}`, ...(h.id ? [same ? `Same video, ${full(h.gained)} views` : under] : [])],
        set: (node) => {
          const b = node.firstChild;
          b.setAttribute("aria-expanded", open);
          b.disabled = !h.videos;
          b.classList.toggle("guess", h.estimated);
          b.title = h.estimated ? "Estimated: the dashboard was off" : "";
          track(node, h.views / most);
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
  }
  if (!data.hours.length) list.push({ key: "empty", html: '<p class="empty">The first hour shows up when your videos have been read.</p>' });
  if (data.older) list.push({ key: "more", html: '<div class="more"><button class="pill" data-older>Show older</button></div>' });
  rows(box, list, "div");
}

/* The log, a week at a time, each from a midnight here. */
async function readLog() {
  const { channel, kind } = state, pages = state.log?.pages || 1, hours = [];
  let before = null, older = null;
  for (let i = 0; i < pages; i++) {
    const from = midnight(dayOf((before || Date.now() / 1000) - 1), -7);
    const data = await ask(`/api/log?${query({ channel, kind, before, from })}`);
    hours.push(...data.hours);
    older = before = data.older && from;
    if (!older) break;
  }
  await Promise.all([...state.open].map(async (hour) => { state.inside[hour] = (await ask(`/api/hour?${query({ channel, kind, hour })}`)).videos; }));
  if (channel !== state.channel || kind !== state.kind || pages < (state.log?.pages || 1)) return;  // a later click asked for something else
  state.log = { hours, older, pages, version: state.live.version };
  if (state.tab === "log" && page.dataset.view === "main") log();
}

/* Every channel failing the same way is the key, the plan, the limit or the connection. */
function stopped() {
  const all = state.live.channels, error = all[0]?.error;
  if (!error || !all.every((c) => c.error === error)) return null;
  if (/subscription|\bplan\b/i.test(error)) return { text: "Your Algrow plan has ended.", link: "https://algrow.online/settings/subscription", button: "Restart plan" };
  if (/API key/i.test(error)) return { text: "Algrow doesn't know this key any more.", button: "Change key" };
  if (/limit/i.test(error)) return { text: "Today's Algrow limit is used up. It goes on by itself." };
  return { text: error };
}

function show() {
  const live = state.live;
  if (!live.has_key || state.rekey) return start("key");
  if (!live.channels.length) return editor.open ? undefined : start("channel");
  live.last_views = live.channels.some((c) => c.views > 0 || c.h1 > 0) || live.views > 0 || !!state.kind && live.logged;
  frame();
  const both = live.kinds.length > 1;
  if ($("#kinds").hidden === both) { $("#kinds").hidden = !both; slides(); }
  channels();
  const stop = stopped(), fix = $("#fix");
  const when = live.last_check && `${dayOf(live.last_check) === dayOf(live.now) ? "" : `${new Date(live.last_check * 1000).toLocaleDateString([], { weekday: "short", day: "numeric", month: "short" })}, `}${clock(live.last_check)}`;
  $("#checked").textContent = stop ? `${stop.text}${when ? ` Views stopped ${dayOf(live.last_check) === dayOf(live.now) ? "today at " : "on "}${when}.` : ""}` : live.checking ? "Checking…" : when ? `Checked ${when}` : "";
  $("#checked").classList.toggle("wrong", !!stop);
  page.classList.toggle("stopped", !!stop);
  fix.hidden = !stop?.button;
  fix.textContent = stop?.button || "";
  fix.onclick = () => { if (stop.link) window.open(stop.link, "_blank", "noopener"); else { state.rekey = true; show(); } };
  alerts(live);
  if (state.tab !== "live") return log();
  if (live.tab !== "live") return;  // its numbers are on their way
  const [hour, whole] = [$("#hour"), $("#period")], span = state.dates && Math.round((midnight(state.dates[1], 1) - midnight(state.dates[0])) / 86400);
  $("b", hour).textContent = live.last_views ? full(live.h1) : "–";
  change($(".change", hour), live.h1_change, "this time yesterday");
  const early = (node, percent) => { if (percent == null && live.last_views) node.textContent = "Nothing to compare yet"; };
  $(".quiet", whole).textContent = period(live);
  $("b", whole).textContent = live.last_views ? full(live.views) : "–";
  change($(".change", whole), live.change, state.dates ? span === 1 ? "the day before" : `the ${span} days before` : state.hours === 24 ? "the day before" : state.hours === 48 ? "the 2 days before" : "the week before");
  early($(".change", whole), live.change);
  chart(live);
  videos(live);
  if (show.order !== order()) { show.order = order(); slides(); }
}

const sizes = new ResizeObserver(() => { if (!$("#bar").hidden) slides(); });  // the font arrives after the first paint
let turn = 0;
async function refresh() {
  const mine = ++turn;
  const tab = state.tab, today = dayOf(Date.now() / 1000), span = tab === "log" ? [today, today] : state.dates;
  const picked = span && { from: midnight(span[0]), to: midnight(span[1], 1) };
  const live = await ask(`/api/live?${query({ channel: state.channel, kind: state.kind, hours: state.hours, videos: state.videos, order: order(), ...picked })}`);
  if (mine !== turn) return;  // a later click already asked for something else
  if (state.channel && !live.channels.some((c) => c.id === state.channel)) { state.channel = null; return refresh(); }
  if (tab !== state.tab) return;
  if (state.kind && live.kinds.length < 2) { state.kind = ""; return refresh(); }  // the switch is gone
  live.tab = tab;
  const before = state.live?.tab === tab && order();
  state.live = live;
  show();
  if (before && before !== order() && live.channels.length && live.has_key) return refresh();  // the first views are in, or gone: another order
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
  state.open.clear();
  state.days.clear();
  toTop();
  channels();  // the click shows at once, the numbers follow
  tick();
}
$("#kinds").onclick = (e) => {
  const kind = e.target.dataset.kind;
  if (kind == null || kind === state.kind) return;
  state.kind = kind;
  memory.set("kind", kind);
  state.log = null;
  state.open.clear();
  toTop();
  slides();
  tick();
};
/* Another channel, time or order is another list: it begins at its beginning. */
function toTop() {
  state.videos = 60;
  for (const box of page.querySelectorAll(".videos, .log")) box.scrollTop = 0;
}
async function openHour(hour) {
  delete state.shown[hour];
  if (state.open.has(hour)) state.open.delete(hour);
  else {
    state.inside[hour] = (await ask(`/api/hour?${query({ channel: state.channel, kind: state.kind, hour })}`)).videos;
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
  toTop();
  slides();
  await refresh();
}
page.addEventListener("change", (e) => { if (e.target.matches(".picker")) return choose(e.target.value || null); if (e.target.type === "date") pickDates(e.target).catch((err) => toast(err.message)); });
document.addEventListener("pointerdown", (e) => { document.body.classList.remove("keys"); if (!e.target.closest(".range")) dates(false); });
document.addEventListener("keydown", (e) => { if (e.key === "Tab") document.body.classList.add("keys"); if (e.key === "Escape") dates(false); });

$("#tabs").onclick = (e) => { const tab = e.target.dataset.tab; if (tab) { state.tab = tab; memory.set("tab", tab); show(); tick(); } };
page.onclick = async (e) => {
  const range = e.target.closest("[data-hours]"), bar = e.target.closest(".bars button"), row = e.target.closest(".log button[data-hour]");
  const channel = e.target.closest(".channel"), sort = e.target.closest("[data-order]"), day = e.target.closest("[data-day].day");
  try {
    if (channel) choose(channel.dataset.id || null);
    else if (sort) { state.order = sort.dataset.order; memory.set("order", state.order); toTop(); slides(); await refresh(); }
    else if (day) { const d = day.dataset.day; if (!state.days.delete(d)) state.days.add(d); else if (!state.days.size) state.days.add("none"); log(); }
    else if (e.target.closest("[data-custom]")) {
      dates($(".dates", page).hidden);
      if (!state.dates) await pickDates($("#from"));
    } else if (range) { dates(false); state.dates = null; state.hours = Number(range.dataset.hours); memory.set("hours", state.hours); toTop(); slides(); await refresh(); }
    else if (bar?.dataset.day) { state.dates = [bar.dataset.day, bar.dataset.day]; $("#tip").hidden = true; toTop(); slides(); await refresh(); }
    else if (bar) {
      const hour = Number(bar.dataset.hour);
      $("#tip").hidden = true;
      state.tab = "log"; state.log = { pages: Math.max(1, Math.ceil((Date.now() / 1000 - hour) / 604800)) }; state.open = new Set([hour]); state.days = new Set([dayOf(hour)]);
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
sizes.observe($("#tabs"));
matchMedia("(max-width: 900px)").onchange = () => { if (state.live) show(); };  // another shape of the channel list
document.addEventListener("load", (e) => { if (e.target.tagName === "IMG") e.target.hidden = false; }, true);
/* Add, remove and bring back channels, all in one place. */
const editor = $("#editor");
let kept = [];  // taken off while this is open: they stay where they are, so no other channel slides under the mouse
async function editChannels() {
  const place = new Map(state.live.channels.map((c, i) => [c.id, i]));
  editChannels.place = editChannels.place || place;  // as on the page, and they keep their place while this is open
  const at = (c) => editChannels.place.get(c.id) ?? 1e6, answer = await ask("/api/channels"), all = answer.channels.sort((a, b) => at(a) - at(b)), on = (c) => c.active || kept.includes(c.id), group = (title, list) => list.length ? [
    ...(title ? [{ key: title, html: `<p class="group">${title}</p>` }] : []),
    ...list.map((c) => ({ key: c.id, html: `<div class="one${c.active ? "" : " gone"}">${face(c)}<span class="who"><span class="strong cut">${esc(c.title)}</span>${c.active ? "" : '<span class="quiet">Removed, its log is kept</span>'}</span><button class="pill" data-id="${esc(c.id)}" data-active="${c.active}">${c.active ? "Remove" : "Put back"}</button></div>` })),
  ] : [];
  rows($(".those", editor), [...group("", all.filter(on)), ...group("Removed earlier", all.filter((c) => !on(c)))], "div");
  hosted(answer.hosted);
  const n = all.filter((c) => c.active).length;
  $("h2", editor).textContent = n === 1 ? "1 channel" : `${n} channels`;
}
/* The log Algrow keeps too. Not shown while there is none to use. */
function hosted(h) {
  const row = $(".hosted", editor), box = $("input", row), full = h && !h.on && !h.spots_left;
  row.hidden = !h;
  if (!h) return;
  box.checked = h.on;
  box.disabled = full;
  $(".quiet", row).textContent = full ? `All ${h.spots.toLocaleString()} spots are taken for now`
    : h.on && h.waiting ? `${h.waiting} ${h.waiting === 1 ? "channel is" : "channels are"} waiting for a spot`
      : h.on ? "Algrow logs these channels every hour" : `Algrow stores your list. ${h.spots_left.toLocaleString()} spots left.`;
}
$(".hosted input", editor).onchange = async (e) => {
  const box = e.target, on = box.checked;
  box.disabled = true;
  try { hosted((await ask("/api/hosted", { on })).hosted); } catch (err) { box.checked = !on; box.disabled = false; toast(err.message); }
};
$("#edit").onclick = async () => {
  kept = [];
  editChannels.place = null;
  try { await editChannels(); } catch (e) { return toast(e.message); }
  $(".wrong", editor).hidden = true;
  editor.showModal();
  $("form input", editor).focus();
};
editor.onclick = async (e) => {
  if (e.target === editor || e.target.closest("[data-close]")) return editor.close();
  const b = e.target.closest("[data-id]");
  if (!b) return;
  b.disabled = true;
  kept.push(b.dataset.id);
  try {
    await ask(b.dataset.active === "1" ? "/api/channels/remove" : "/api/channels/restore", { id: b.dataset.id });
    if (state.channel === b.dataset.id) state.channel = null;
    state.log = null;
    await editChannels();
    await tick();
  } catch (err) { b.disabled = false; toast(err.message); }
};
/* One or several, as they come: "@one, @two" or a line each. */
editor.onclose = () => { if (state.live && !state.live.channels.length) show(); };
$("form", editor).onsubmit = async (e) => {
  e.preventDefault();
  const input = $("form input", editor), button = $("form button", editor), wrong = $(".wrong", editor), missed = [];
  const given = input.value.split(/[\s,]+/).filter(Boolean);
  if (!given.length) return;
  button.disabled = true;
  wrong.hidden = true;
  for (const channel of given) {
    try { await ask("/api/channels", { channel }); } catch (err) { missed.push([channel, err.message]); }
  }
  input.value = missed.map(([c]) => c).join(" ");
  if (missed.length) { wrong.textContent = missed[0][1]; wrong.hidden = false; }
  button.disabled = false;
  await editChannels();
  tick();
};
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
