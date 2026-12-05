// Radio Recorder frontend: plain ES module, no build step.

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const view = $("#view");

// ------------------------------------------------------------------ helpers

async function api(method, url, body) {
  const opt = { method, headers: {} };
  if (body !== undefined) {
    opt.headers["Content-Type"] = "application/json";
    opt.body = JSON.stringify(body);
  }
  const r = await fetch(url, opt);
  if (!r.ok) {
    let msg = r.statusText;
    try { const j = await r.json(); msg = j.detail || msg; } catch {}
    if (typeof msg !== "string") msg = JSON.stringify(msg);
    throw new Error(msg);
  }
  if (r.status === 204) return null;
  return r.json();
}
const GET = (u) => api("GET", u);

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}
function fmtBytes(n) {
  if (!n) return "0 B";
  const u = ["B", "KB", "MB", "GB", "TB"];
  const i = Math.min(u.length - 1, Math.floor(Math.log(n) / Math.log(1024)));
  return (n / 1024 ** i).toFixed(i ? 1 : 0) + " " + u[i];
}
function fmtDur(s) {
  s = Math.max(0, Math.round(s || 0));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(sec).padStart(2, "0");
}
function fmtDate(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleString([], { weekday: "short", day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
}
const encPath = (p) => p.split("/").map(encodeURIComponent).join("/");
const fileUrl = (p) => "/api/file/" + encPath(p);

let toastTimer;
function toast(msg, isError = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (isError ? " error" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.add("hidden"), isError ? 6000 : 3000);
}
async function guard(fn) {
  try { return await fn(); } catch (e) { toast(e.message, true); }
}

function modal(html) {
  const m = $("#modal"), box = $("#modal-box");
  box.innerHTML = html;
  m.classList.remove("hidden");
  const close = () => m.classList.add("hidden");
  $$("[data-close]", box).forEach((b) => (b.onclick = close));
  m.onclick = (e) => { if (e.target === m) close(); };
  const first = $("input, select", box);
  if (first) first.focus();
  return { box, close };
}
function confirmBox(text, okLabel = "Delete") {
  return new Promise((resolve) => {
    const { box, close } = modal(`<h2>Please confirm</h2><div>${esc(text)}</div>
      <div class="row end"><button data-close>Cancel</button><button class="rec" id="cf-ok">${esc(okLabel)}</button></div>`);
    $("#cf-ok", box).onclick = () => { close(); resolve(true); };
    $$("[data-close]", box).forEach((b) => b.addEventListener("click", () => resolve(false)));
  });
}
function logoImg(src, name, cls = "logo") {
  const letter = esc((name || "?").trim().charAt(0).toUpperCase());
  if (!src) return `<div class="${cls}">${letter}</div>`;
  return `<img class="${cls}" src="${esc(src)}" alt="" loading="lazy"
    onerror="this.outerHTML='<div class=&quot;${cls}&quot;>${letter}</div>'">`;
}

// ------------------------------------------------------------------ icons (inline SVG, no emoji font needed)

const ICONS = {
  play: '<path d="M7 4v16l13-8z" fill="currentColor" stroke="none"/>',
  pause: '<path d="M6 4h4v16H6zM14 4h4v16h-4z" fill="currentColor" stroke="none"/>',
  prev: '<path d="M18 5v14L8 12zM6 5v14" />',
  next: '<path d="M6 5v14l10-7zM18 5v14" />',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  folder: '<path d="M3 6a1 1 0 0 1 1-1h5l2 2h9a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z"/>',
  trash: '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/>',
  shuffle: '<path d="M16 4h4v4M4 20L20 4M20 16v4h-4M15 15l5 5M4 4l5 5"/>',
};
const ic = (n) => `<svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${ICONS[n]}</svg>`;

// ------------------------------------------------------------------ status polling

let status = { recorders: {}, disk: {}, directory: {} };
const statusListeners = new Set();
async function pollStatus() {
  try {
    status = await GET("/api/status");
    const n = Object.keys(status.recorders).length;
    $("#top-status").innerHTML =
      (n ? `<span class="rec-count">● ${n} recording</span> · ` : "") +
      `${fmtBytes(status.disk.free)} free`;
    statusListeners.forEach((f) => f());
  } catch {}
}
setInterval(pollStatus, 3000);

// ------------------------------------------------------------------ player

const audio = $("#audio");
const player = { queue: [], index: -1 };

function trackLabel(t) {
  if (t.live) return t.song ? `${t.stationName}: ${t.song.artist ? t.song.artist + " – " : ""}${t.song.title}` : t.stationName;
  return t.artist ? `${t.artist} – ${t.title}` : (t.title || t.name);
}
function playTracks(tracks, start = 0) {
  if (!tracks.length) return toast("Nothing to play");
  player.queue = tracks.slice();
  playIndex(start);
}
function enqueue(tracks) {
  player.queue.push(...tracks);
  toast(`${tracks.length} track${tracks.length === 1 ? "" : "s"} added to the queue`);
  if (player.index < 0) playIndex(0);
  renderQueue();
}
function playLive(name, url, logo) {
  const sid = Math.random().toString(36).slice(2);
  playTracks([{ live: true, sid, title: name, stationName: name, station: "Live stream",
    url: `/api/listen?sid=${sid}&url=${encodeURIComponent(url)}`, cover: logo }]);
}

// Live streams: show the station's current song (ICY title) in the player, refreshed every 5 s.
let liveTimer = null;
function showNowPlaying(t) {
  const song = t.song ? (t.song.artist ? `${t.song.artist} – ${t.song.title}` : t.song.title) : "";
  $("#p-title").textContent = song || t.stationName;
  $("#p-sub").textContent = song ? `${t.stationName} · Live` : "Live";
  document.title = (song || t.stationName) + " · Radio Recorder";
  if ("mediaSession" in navigator) {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: t.song?.title || t.stationName, artist: t.song?.artist || "", album: t.stationName,
      artwork: t.cover ? [{ src: t.cover }] : [] });
  }
}
function watchLive(t) {
  clearInterval(liveTimer);
  if (!t.live) return;
  let titles = [], tick = 0;
  const update = async () => {
    if (player.queue[player.index] !== t) return clearInterval(liveTimer);
    const n = tick++;
    if (n < 4 || n % 5 === 0) {  // quickly at first, then every 5 s
      try { titles = (await GET("/api/listen/now?sid=" + t.sid)).titles; } catch {}
    }
    // the title whose audio is playing now (titles arrive ahead of the browser's playback)
    let cur = null;
    for (const x of titles) if (x.at === null || x.at <= audio.currentTime + 0.5) cur = x;
    const song = cur && cur.stream_title ? { artist: cur.artist, title: cur.title } : null;
    if (JSON.stringify(song) !== JSON.stringify(t.song ?? null)) { t.song = song; showNowPlaying(t); renderQueue(); }
  };
  update();
  liveTimer = setInterval(update, 1000);
}
function playIndex(i) {
  if (i < 0 || i >= player.queue.length) return;
  player.index = i;
  const t = player.queue[i];
  audio.src = t.live ? t.url : fileUrl(t.path);
  audio.play().catch((e) => toast("Playback failed: " + e.message, true));
  $("#p-title").textContent = trackLabel(t);
  $("#p-sub").textContent = t.live ? "Live" : [t.station, t.name].filter(Boolean).join(" · ");
  const cover = $("#p-cover");
  cover.src = t.live ? (t.cover || "") : "/api/cover/" + encPath(t.path);
  cover.onerror = () => cover.removeAttribute("src");
  document.title = trackLabel(t) + " · Radio Recorder";
  if (t.live) showNowPlaying(t);
  else if ("mediaSession" in navigator) {
    navigator.mediaSession.metadata = new MediaMetadata({ title: t.title || t.name, artist: t.artist || "",
      album: t.station || "", artwork: [{ src: "/api/cover/" + encPath(t.path) }] });
  }
  watchLive(t);
  renderQueue();
  highlightPlaying();
}
function highlightPlaying() {
  const cur = player.queue[player.index];
  $$("tr[data-path]").forEach((tr) => tr.classList.toggle("playing", !!cur && tr.dataset.path === cur.path));
}
function renderQueue() {
  const q = $("#queue");
  q.innerHTML = `<div class="queue-head"><span>Queue (${player.queue.length})</span>
    <button class="sm" id="q-clear">Clear</button></div>` +
    (player.queue.map((t, i) => `<div class="queue-item ${i === player.index ? "current" : ""}" data-i="${i}">
      <span class="muted small">${i + 1}</span><span class="grow ellipsis">${esc(trackLabel(t))}</span>
      <span class="muted small">${t.duration ? fmtDur(t.duration) : ""}</span>
      <button class="icon sm" data-remove="${i}" title="Remove">✕</button></div>`).join("") ||
      `<div class="empty">Queue is empty</div>`);
  $$(".queue-item", q).forEach((el) => (el.onclick = (e) => {
    if (e.target.dataset.remove !== undefined) {
      const r = +e.target.dataset.remove;
      player.queue.splice(r, 1);
      if (r < player.index) player.index--;
      else if (r === player.index) { audio.pause(); player.index = Math.min(r, player.queue.length) - 1; playIndex(player.index + 1); }
      renderQueue();
      return;
    }
    playIndex(+el.dataset.i);
  }));
  $("#q-clear", q).onclick = () => {
    player.queue = []; player.index = -1; audio.pause(); audio.removeAttribute("src");
    $("#p-title").textContent = "Nothing playing"; $("#p-sub").textContent = "";
    $("#p-cover").removeAttribute("src"); document.title = "Radio Recorder";
    renderQueue();
  };
}
$("#p-play").onclick = () => {
  if (!audio.src) return player.queue.length && playIndex(0);
  audio.paused ? audio.play() : audio.pause();
};
$("#p-next").onclick = () => playIndex(player.index + 1);
$("#p-prev").onclick = () => (audio.currentTime > 3 ? (audio.currentTime = 0) : playIndex(player.index - 1));
$("#p-queue-btn").onclick = () => { renderQueue(); $("#queue").classList.toggle("hidden"); };
audio.onplay = () => ($("#p-play").innerHTML = ic("pause"));
audio.onpause = () => ($("#p-play").innerHTML = ic("play"));
audio.onended = () => playIndex(player.index + 1);
audio.onerror = () => { if (audio.getAttribute("src")) toast("Cannot play this file/stream", true); };
audio.ontimeupdate = () => {
  $("#p-time").textContent = fmtDur(audio.currentTime);
  const d = audio.duration;
  $("#p-dur").textContent = isFinite(d) ? fmtDur(d) : "live";
  if (isFinite(d) && d > 0 && !seeking) $("#p-seek").value = (audio.currentTime / d) * 1000;
};
let seeking = false;
$("#p-seek").oninput = () => (seeking = true);
$("#p-seek").onchange = (e) => {
  seeking = false;
  if (isFinite(audio.duration)) audio.currentTime = (e.target.value / 1000) * audio.duration;
};
$("#p-vol").value = localStorage.getItem("volume") ?? 1;
audio.volume = $("#p-vol").value;
$("#p-vol").oninput = (e) => { audio.volume = e.target.value; localStorage.setItem("volume", e.target.value); };
document.addEventListener("keydown", (e) => {
  if (e.code === "Space" && !["INPUT", "TEXTAREA", "SELECT", "BUTTON"].includes(e.target.tagName)) {
    e.preventDefault(); $("#p-play").click();
  }
  if (e.key === "Escape") { $("#modal").classList.add("hidden"); $("#queue").classList.add("hidden"); }
});

// ------------------------------------------------------------------ router

const views = {};
let currentView = null;
function route() {
  const hash = location.hash.slice(1) || "stations";
  const [name, ...rest] = hash.split("/");
  const arg = decodeURIComponent(rest.join("/"));
  statusListeners.clear();
  currentView = views[name] ? name : "stations";
  $$("#nav a").forEach((a) => a.classList.toggle("active", a.dataset.view === currentView));
  view.innerHTML = "";
  guard(() => views[currentView](arg));
}
window.addEventListener("hashchange", route);

// ------------------------------------------------------------------ stations

function stationForm(s = {}) {
  return `<div class="form-grid">
    <label class="wide">Name<input name="name" value="${esc(s.name)}" required></label>
    <label class="wide">Stream URL (MP3/AAC stream, PLS/M3U playlist or HLS)
      <div class="row"><input class="grow" name="url" value="${esc(s.url)}" placeholder="https://…">
      <button type="button" id="st-test">Test</button></div></label>
    <div class="wide small" id="st-test-result"></div>
    <label>Genre<input name="genre" value="${esc(s.genre)}"></label>
    <label>Homepage<input name="homepage" value="${esc(s.homepage)}" placeholder="https://…"></label>
    <label class="wide">Logo URL (used as cover art)<input name="favicon" value="${esc(s.favicon)}" placeholder="https://…/logo.png"></label>
  </div>`;
}
function readForm(box) {
  const o = {};
  $$("input[name], select[name], textarea[name]", box).forEach((el) => {
    o[el.name] = el.type === "checkbox" ? el.checked : el.value;
  });
  return o;
}
function editStation(s = null) {
  const { box, close } = modal(`<h2>${s ? "Edit station" : "Add station"}</h2>${stationForm(s || {})}
    <div class="row end"><button data-close>Cancel</button><button class="primary" id="st-save">Save</button></div>`);
  $("#st-test", box).onclick = async () => {
    const out = $("#st-test-result", box);
    out.innerHTML = `<span class="muted">Connecting…</span>`;
    const r = await guard(() => api("POST", "/api/stations/test", { url: $("[name=url]", box).value }));
    if (!r) return (out.textContent = "");
    out.innerHTML = r.ok
      ? `<span class="badge ok">OK</span> ${esc(r.format.toUpperCase())} · ${r.titles ? "sends track titles" : "no track titles (split by time)"}
         ${r.title ? `· now: <b>${esc(r.title)}</b>` : ""}`
      : `<span class="badge warn">Failed</span> ${esc(r.error)}`;
    const name = $("[name=name]", box), genre = $("[name=genre]", box);
    if (r.ok && !name.value && r.name) name.value = r.name;
    if (r.ok && !genre.value && r.genre) genre.value = r.genre;
  };
  $("#st-save", box).onclick = () => guard(async () => {
    const data = readForm(box);
    if (s) await api("PUT", `/api/stations/${s.id}`, data);
    else await api("POST", "/api/stations", data);
    close();
    toast("Station saved");
    route();
  });
}

function recorderBlock(r) {
  if (!r) return "";
  const n = r.now;
  const why = r.reasons.map((x) => (x === "manual" ? "continuous" : "scheduled")).filter((v, i, a) => a.indexOf(v) === i).join(" + ");
  let html = `<div class="station-now">`;
  if (r.state === "recording" && n) {
    html += `<div class="t ellipsis">${esc(n.stream_title || (r.has_meta ? "(no title)" : "Recording — this stream sends no track titles"))}</div>
      <div class="stat-line"><span>${ic("clock")} ${fmtDur(n.elapsed)}</span><span>${fmtBytes(n.size)}</span>
      <span>${r.tracks} track${r.tracks === 1 ? "" : "s"} · ${fmtBytes(r.bytes)} total</span>
      <span>${esc(r.format.toUpperCase())}${r.has_meta ? "" : " · split by time"}</span></div>`;
  } else if (r.state === "retrying") {
    html += `<span class="badge warn">Reconnecting</span> <span class="small">${esc(r.error)}</span>`;
  } else {
    html += `<span class="muted">Connecting…</span>`;
  }
  return html + `<div class="small muted" style="margin-top:4px">${esc(why)} since ${fmtDate(r.since)}</div></div>`;
}

views.stations = async () => {
  const stations = await GET("/api/stations");
  const render = () => {
    const rec = status.recorders;
    view.innerHTML = `
      <div class="toolbar"><h1 class="grow" style="margin:0">My stations</h1>
        ${Object.keys(rec).length ? `<button id="stop-all" class="danger">■ Stop all recordings</button>` : ""}
        <a class="btn" href="#directory">${ic("search")} Find stations</a>
        <button class="primary" id="add-st">+ Add station</button></div>
      ${stations.length ? "" : `<div class="card empty">No stations yet. <a href="#directory">Search the station directory</a> or add a stream URL manually.</div>`}
      <div class="cards">${stations.map((s) => {
        const r = rec[s.id];
        const manual = r && r.reasons.includes("manual");
        return `<div class="card station ${r ? "recording" : ""}" data-id="${s.id}">
          <div class="station-head">${logoImg(s.favicon ? `/api/stations/${s.id}/logo` : "", s.name)}
            <div class="grow" style="min-width:0">
              <div class="station-name ellipsis">${esc(s.name)}</div>
              <div class="small muted ellipsis">${esc([s.genre, s.codec, s.bitrate ? s.bitrate + " kbps" : "", s.country].filter(Boolean).join(" · "))}</div>
              <div class="small muted">${s.recordings} recordings · ${fmtBytes(s.recordings_size)}</div>
            </div>
            ${r ? `<span class="badge rec">REC</span>` : ""}
          </div>
          ${recorderBlock(r)}
          <div class="row">
            ${manual ? `<button class="act-stop rec">■ Stop</button>` : `<button class="act-rec">● Record${r ? " continuously" : ""}</button>`}
            <button class="act-listen" title="Listen live">▶ Listen</button>
            <button class="act-sched" title="Schedule a recording">${ic("clock")}</button>
            <button class="act-files" title="Recordings">${ic("folder")}</button>
            <span class="grow"></span>
            <button class="icon act-edit" title="Edit">✎</button>
            <button class="icon act-del danger" title="Delete">${ic("trash")}</button>
          </div></div>`;
      }).join("")}</div>`;
    $("#add-st").onclick = () => editStation();
    const sa = $("#stop-all");
    if (sa) sa.onclick = async () => { if (await confirmBox("Stop all running recordings (including scheduled ones until their next start)?", "Stop all")) guard(async () => { await api("POST", "/api/stations/stop-all"); await pollStatus(); }); };
    $$(".station").forEach((card) => {
      const s = stations.find((x) => x.id === +card.dataset.id);
      const on = (cls, fn) => { const b = $(cls, card); if (b) b.onclick = fn; };
      on(".act-rec", () => guard(async () => { await api("POST", `/api/stations/${s.id}/record`, { on: true }); toast(`Recording ${s.name}`); await pollStatus(); }));
      on(".act-stop", () => guard(async () => { await api("POST", `/api/stations/${s.id}/record`, { on: false }); toast("Recording stopped"); await pollStatus(); }));
      on(".act-listen", () => playLive(s.name, s.url, s.favicon ? `/api/stations/${s.id}/logo` : ""));
      on(".act-sched", () => editSchedule(null, s.id));
      on(".act-files", () => (location.hash = "library/" + encodeURIComponent(s.folder)));
      on(".act-edit", () => editStation(s));
      on(".act-del", async () => {
        if (await confirmBox(`Delete station "${s.name}" and its schedules? Recordings are kept.`))
          guard(async () => { await api("DELETE", `/api/stations/${s.id}`); route(); });
      });
    });
  };
  render();
  let lastKey = "";
  statusListeners.add(() => {
    // re-render only the parts that change; skip when a modal is open to keep focus
    const key = JSON.stringify(status.recorders);
    if (key === lastKey) return;
    lastKey = key;
    const ids = Object.keys(status.recorders).sort().join();
    const shown = $$(".station.recording").map((c) => c.dataset.id).sort().join();
    if (ids !== shown) return render();
    $$(".station.recording").forEach((card) => {
      const old = $(".station-now", card);
      if (old) old.outerHTML = recorderBlock(status.recorders[card.dataset.id]);
    });
  });
};

// ------------------------------------------------------------------ directory

const dirState = { q: "", country: "", codec: "", order: "votes", tag: "", offset: 0 };
let facets = null;

views.directory = async () => {
  if (!facets || !facets.countries.length) facets = await GET("/api/directory/facets");
  const myStations = await GET("/api/stations");
  const mine = new Set(myStations.map((s) => s.rb_uuid).filter(Boolean));
  view.innerHTML = `
    <div class="toolbar"><h1 class="grow" style="margin:0">Find stations</h1><span id="dir-info" class="small muted"></span>
      <button id="dir-refresh" title="Download the current list from radio-browser.info">⟳ Update list</button></div>
    <div class="toolbar">
      <input id="d-q" class="grow" placeholder="Search name or genre…" value="${esc(dirState.q)}">
      <select id="d-country"><option value="">All countries</option>${facets.countries.map((c) =>
        `<option value="${esc(c.code)}" ${c.code === dirState.country ? "selected" : ""}>${esc(c.name)} (${c.n})</option>`).join("")}</select>
      <select id="d-codec"><option value="">Any codec</option>${facets.codecs.map((c) =>
        `<option ${c === dirState.codec ? "selected" : ""}>${esc(c)}</option>`).join("")}</select>
      <select id="d-order">${[["votes", "Most popular"], ["clicks", "Most clicked"], ["bitrate", "Bitrate"], ["name", "Name"]].map(([v, l]) =>
        `<option value="${v}" ${v === dirState.order ? "selected" : ""}>${l}</option>`).join("")}</select>
    </div>
    <div id="d-tag"></div>
    <div id="d-results"></div>`;

  const info = () => {
    const d = status.directory || {};
    $("#dir-info").innerHTML = d.running
      ? `Downloading station list… ${d.progress} stations`
      : `${(d.count || 0).toLocaleString()} stations${d.updated ? " · updated " + fmtDate(new Date(d.updated * 1000).toISOString()) : ""}${d.error ? ` · <span style="color:var(--rec)">${esc(d.error)}</span>` : ""}`;
    $("#dir-refresh").disabled = !!d.running;
  };
  let wasRunning = !!status.directory?.running;
  statusListeners.add(async () => {
    info();
    if (wasRunning && !status.directory.running) { facets = await GET("/api/directory/facets"); route(); }
    wasRunning = status.directory.running;
  });
  info();
  $("#dir-refresh").onclick = () => guard(async () => { await api("POST", "/api/directory/refresh"); await pollStatus(); });

  const search = async () => {
    const p = new URLSearchParams({ q: dirState.q, country: dirState.country, codec: dirState.codec,
      tag: dirState.tag, order: dirState.order, limit: 50, offset: dirState.offset });
    const res = await GET("/api/directory?" + p);
    $("#d-tag").innerHTML = dirState.tag ? `<div class="toolbar">Genre: <span class="badge info">${esc(dirState.tag)}</span><button class="sm" id="tag-x">✕ remove</button></div>` : "";
    if (dirState.tag) $("#tag-x").onclick = () => { dirState.tag = ""; dirState.offset = 0; search(); };
    const out = $("#d-results");
    if (!res.total) {
      out.innerHTML = `<div class="card empty">${status.directory?.count ? "No stations found." : "The station list is still empty. It is downloaded automatically, or click “Update list”."}</div>`;
      return;
    }
    out.innerHTML = `<div class="table-wrap"><table><thead><tr><th></th><th>Station</th><th class="hide-sm">Country</th>
      <th>Format</th><th class="hide-sm">Votes</th><th></th></tr></thead><tbody>
      ${res.items.map((s) => `<tr class="dir-row" data-uuid="${esc(s.uuid)}">
        <td style="width:46px">${logoImg(s.favicon, s.name)}</td>
        <td><div><b>${esc(s.name)}</b> ${s.homepage ? `<a href="${esc(s.homepage)}" target="_blank" rel="noopener" class="small">↗</a>` : ""}</div>
          <div class="tags">${(s.tags || "").split(",").filter(Boolean).slice(0, 6).map((t) => `<a href="#" class="tag" data-tag="${esc(t)}">${esc(t)}</a>`).join(", ")}</div></td>
        <td class="hide-sm">${esc(s.country)}</td>
        <td class="nowrap">${esc(s.codec || "?")}${s.bitrate ? " " + s.bitrate + "k" : ""}${s.hls ? ' <span class="badge">HLS</span>' : ""}</td>
        <td class="hide-sm">${s.votes.toLocaleString()}</td>
        <td class="actions"><button class="sm d-listen">▶</button>
          ${mine.has(s.uuid) ? `<span class="badge ok">added</span>` : `<button class="sm d-add">+ Add</button><button class="sm rec d-addrec">● Record</button>`}</td>
      </tr>`).join("")}</tbody></table></div>
      <div class="pager"><button id="pg-prev" ${dirState.offset ? "" : "disabled"}>‹ Prev</button>
        <span class="muted">${dirState.offset + 1}–${dirState.offset + res.items.length} of ${res.total.toLocaleString()}</span>
        <button id="pg-next" ${dirState.offset + 50 < res.total ? "" : "disabled"}>Next ›</button></div>`;
    $("#pg-prev").onclick = () => { dirState.offset = Math.max(0, dirState.offset - 50); search(); window.scrollTo(0, 0); };
    $("#pg-next").onclick = () => { dirState.offset += 50; search(); window.scrollTo(0, 0); };
    $$(".tag", out).forEach((a) => (a.onclick = (e) => { e.preventDefault(); dirState.tag = a.dataset.tag; dirState.offset = 0; search(); }));
    $$(".dir-row", out).forEach((tr) => {
      const s = res.items.find((x) => x.uuid === tr.dataset.uuid);
      $(".d-listen", tr).onclick = () => playLive(s.name, s.url, s.favicon);
      const add = async (record) => guard(async () => {
        const st = await api("POST", `/api/directory/${encodeURIComponent(s.uuid)}/add`);
        mine.add(s.uuid);
        if (record) await api("POST", `/api/stations/${st.id}/record`, { on: true });
        $(".actions", tr).innerHTML = `<button class="sm d-listen">▶</button> <span class="badge ok">${record ? "recording" : "added"}</span>`;
        $(".d-listen", tr).onclick = () => playLive(s.name, s.url, s.favicon);
        toast(record ? `Recording ${s.name}` : `${s.name} added to your stations`);
      });
      if ($(".d-add", tr)) $(".d-add", tr).onclick = () => add(false);
      if ($(".d-addrec", tr)) $(".d-addrec", tr).onclick = () => add(true);
    });
  };
  let timer;
  $("#d-q").oninput = (e) => { clearTimeout(timer); timer = setTimeout(() => { dirState.q = e.target.value; dirState.offset = 0; guard(search); }, 300); };
  for (const k of ["country", "codec", "order"])
    $("#d-" + k).onchange = (e) => { dirState[k] = e.target.value; dirState.offset = 0; guard(search); };
  await search();
  $("#d-q").focus();
};

// ------------------------------------------------------------------ schedules

const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

function describeSchedule(s) {
  if (s.kind === "once") return `Once: ${fmtDate(s.start_at)} → ${fmtDate(s.end_at)}`;
  const days = s.days.split(",").filter(Boolean).map(Number);
  const dayText = days.length === 7 ? "Daily" : days.join() === "0,1,2,3,4" ? "Mon–Fri" : days.join() === "5,6" ? "Weekends" : days.map((d) => DAYS[d]).join(", ");
  return `${dayText}, ${s.start_time}–${s.end_time}${s.end_time <= s.start_time ? " (+1 day)" : ""}`;
}

async function editSchedule(s = null, stationId = null) {
  const stations = await GET("/api/stations");
  if (!stations.length) return toast("Add a station first", true);
  const now = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  const local = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
  const inOneHour = new Date(now.getTime() + 3600e3);
  s = s || { kind: "once", station_id: stationId || stations[0].id, start_at: local(now), end_at: local(inOneHour),
    days: "0,1,2,3,4", start_time: "08:00", end_time: "10:00", enabled: 1, note: "" };
  const days = new Set(s.days.split(",").filter(Boolean));
  const { box, close } = modal(`<h2>${s.id ? "Edit schedule" : "Schedule a recording"}</h2>
    <div class="form-grid">
      <label class="wide">Station<select name="station_id">${stations.map((st) =>
        `<option value="${st.id}" ${st.id === s.station_id ? "selected" : ""}>${esc(st.name)}</option>`).join("")}</select></label>
      <label class="wide">Repeat<select name="kind">
        <option value="once" ${s.kind === "once" ? "selected" : ""}>Once</option>
        <option value="weekly" ${s.kind === "weekly" ? "selected" : ""}>Every week on selected days</option></select></label>
      <label class="k-once">Start<input type="datetime-local" name="start_at" value="${esc(s.start_at || local(now))}"></label>
      <label class="k-once">End<input type="datetime-local" name="end_at" value="${esc(s.end_at || local(inOneHour))}"></label>
      <div class="k-weekly wide"><div class="small muted" style="margin-bottom:4px">Days</div><div class="days">${DAYS.map((d, i) =>
        `<label><input type="checkbox" value="${i}" ${days.has(String(i)) ? "checked" : ""}><span>${d}</span></label>`).join("")}</div></div>
      <label class="k-weekly">From<input type="time" name="start_time" value="${esc(s.start_time || "08:00")}"></label>
      <label class="k-weekly">Until<input type="time" name="end_time" value="${esc(s.end_time || "10:00")}"></label>
      <label class="wide">Note<input name="note" value="${esc(s.note)}" placeholder="e.g. Saturday night show"></label>
      <label class="inline wide"><input type="checkbox" name="enabled" ${s.enabled ? "checked" : ""}> Enabled</label>
    </div>
    <div class="small muted">Times are in the server's time zone. An end time earlier than the start time runs past midnight.</div>
    <div class="row end"><button data-close>Cancel</button><button class="primary" id="sc-save">Save</button></div>`);
  const sync = () => {
    const kind = $("[name=kind]", box).value;
    $$(".k-once", box).forEach((e) => e.classList.toggle("hidden", kind !== "once"));
    $$(".k-weekly", box).forEach((e) => e.classList.toggle("hidden", kind !== "weekly"));
  };
  $("[name=kind]", box).onchange = sync;
  sync();
  $("#sc-save", box).onclick = () => guard(async () => {
    const d = readForm(box);
    d.station_id = +d.station_id;
    d.days = $$(".days input:checked", box).map((i) => i.value).join(",");
    if (s.id) await api("PUT", `/api/schedules/${s.id}`, d);
    else await api("POST", "/api/schedules", d);
    close();
    toast("Schedule saved");
    if (currentView === "schedules") route(); else location.hash = "schedules";
  });
}

views.schedules = async () => {
  const list = await GET("/api/schedules");
  view.innerHTML = `<div class="toolbar"><h1 class="grow" style="margin:0">Scheduled recordings</h1>
      <button class="primary" id="sc-add">+ New schedule</button></div>
    ${list.length ? `<div class="table-wrap"><table><thead><tr><th>Station</th><th>When</th><th>Next</th><th>Status</th><th></th></tr></thead><tbody>
    ${list.map((s) => `<tr data-id="${s.id}">
      <td><b>${esc(s.station_name)}</b>${s.note ? `<div class="small muted">${esc(s.note)}</div>` : ""}</td>
      <td>${esc(describeSchedule(s))}</td>
      <td class="small">${s.next_start ? (s.active ? "until " + fmtDate(s.next_end) : fmtDate(s.next_start)) : '<span class="muted">—</span>'}</td>
      <td>${s.active ? `<span class="badge rec">recording</span>` : s.enabled ? (s.next_start ? `<span class="badge info">waiting</span>` : `<span class="badge">finished</span>`) : `<span class="badge">disabled</span>`}</td>
      <td class="actions"><label class="inline" style="display:inline-flex" title="Enabled"><input type="checkbox" class="sc-en" ${s.enabled ? "checked" : ""}></label>
        <button class="sm sc-edit">Edit</button><button class="sm danger sc-del">Delete</button></td></tr>`).join("")}
    </tbody></table></div>` : `<div class="card empty">No schedules yet. Recordings can run once or repeat weekly (e.g. a show every Saturday 20:00–22:00).</div>`}`;
  $("#sc-add").onclick = () => editSchedule();
  $$("tr[data-id]").forEach((tr) => {
    const s = list.find((x) => x.id === +tr.dataset.id);
    $(".sc-edit", tr).onclick = () => editSchedule(s);
    $(".sc-del", tr).onclick = async () => { if (await confirmBox("Delete this schedule?")) guard(async () => { await api("DELETE", `/api/schedules/${s.id}`); route(); }); };
    $(".sc-en", tr).onchange = (e) => guard(async () => { await api("PUT", `/api/schedules/${s.id}`, { ...s, enabled: e.target.checked }); route(); });
  });
  let last = JSON.stringify(Object.values(status.recorders).map((r) => r.reasons));
  statusListeners.add(() => {
    const now = JSON.stringify(Object.values(status.recorders).map((r) => r.reasons));
    if (now !== last && $("#modal").classList.contains("hidden")) route();
    last = now;
  });
};

// ------------------------------------------------------------------ library

async function addToPlaylist(paths) {
  const lists = await GET("/api/playlists");
  const { box, close } = modal(`<h2>Add to playlist</h2>
    <label>Playlist<select id="pl-sel">${lists.map((p) => `<option value="${p.id}">${esc(p.name)} (${p.items})</option>`).join("")}
      <option value="new">+ New playlist…</option></select></label>
    <label id="pl-new-wrap" class="${lists.length ? "hidden" : ""}">Name of the new playlist<input id="pl-new" placeholder="My playlist"></label>
    <div class="row end"><button data-close>Cancel</button><button class="primary" id="pl-ok">Add</button></div>`);
  const sel = $("#pl-sel", box);
  if (!lists.length) sel.value = "new";
  sel.onchange = () => $("#pl-new-wrap", box).classList.toggle("hidden", sel.value !== "new");
  $("#pl-ok", box).onclick = () => guard(async () => {
    let id = sel.value;
    if (id === "new") id = (await api("POST", "/api/playlists", { name: $("#pl-new", box).value || "Playlist" })).id;
    const r = await api("POST", `/api/playlists/${id}/items`, { paths });
    close();
    toast(`${r.added} track${r.added === 1 ? "" : "s"} added to the playlist`);
  });
}

function fileRows(files, opts = {}) {
  return files.map((f) => `<tr data-path="${esc(f.path)}" class="file-row">
    <td><div class="ellipsis" style="max-width:520px"><b>${esc(f.title || f.name)}</b>${f.partial ? ' <span class="badge warn" title="Started or stopped in the middle of the song">incomplete</span>' : ""}</div>
      <div class="small muted ellipsis" style="max-width:520px">${esc(f.artist || "")}${f.artist && f.title ? "" : ""}${opts.showPath ? " · " + esc(f.path) : ""}</div></td>
    <td class="hide-sm small muted">${esc(f.station)}${f.started_at ? "<br>" + fmtDate(f.started_at) : ""}</td>
    <td class="nowrap">${f.duration ? fmtDur(f.duration) : ""}</td>
    <td class="nowrap hide-sm small muted">${fmtBytes(f.size)}</td>
    <td class="actions">
      <button class="sm f-play" title="Play">▶</button>
      <button class="sm f-queue" title="Add to queue">+ Queue</button>
      ${opts.playlistItem ? `<button class="sm f-up" title="Move up">↑</button><button class="sm f-down" title="Move down">↓</button>
        <button class="sm danger f-remove" title="Remove from playlist">✕</button>`
      : `<button class="sm f-pl" title="Add to playlist">☰+</button>
      <a class="btn sm" href="${fileUrl(f.path)}?download=1" title="Download">⬇</a>
      <button class="sm danger f-del" title="Delete">${ic("trash")}</button>`}
    </td></tr>`).join("");
}
function bindFileRows(root, files, onChange) {
  $$("tr.file-row", root).forEach((tr, i) => {
    const f = files[i];
    const on = (c, fn) => { const b = $(c, tr); if (b) b.onclick = fn; };
    on(".f-play", () => playTracks(files, i));
    on(".f-queue", () => enqueue([f]));
    on(".f-pl", () => addToPlaylist([f.path]));
    on(".f-del", async () => {
      if (await confirmBox(`Delete "${f.name}"?`)) guard(async () => { await api("DELETE", "/api/library?path=" + encodeURIComponent(f.path)); onChange(); });
    });
  });
  highlightPlaying();
}

views.library = async (path = "") => {
  const data = await GET("/api/library?path=" + encodeURIComponent(path));
  const parts = data.path ? data.path.split("/") : [];
  const crumbs = [`<a href="#library">Recordings</a>`].concat(parts.map((p, i) =>
    `<span>/</span><a href="#library/${encodeURIComponent(parts.slice(0, i + 1).join("/"))}">${esc(p)}</a>`)).join("");
  const total = data.dirs.reduce((a, d) => a + d.files, 0) + data.files.length;
  view.innerHTML = `
    <div class="toolbar"><div class="crumbs grow">${crumbs}</div>
      <input id="lib-q" placeholder="Search artist, title, station…" style="width:260px"></div>
    <div id="lib-main">
      <div class="toolbar">
        <button class="primary" id="lib-play" ${total ? "" : "disabled"}>▶ Play all</button>
        <button id="lib-queue" ${total ? "" : "disabled"}>+ Queue all</button>
        <button id="lib-pl" ${total ? "" : "disabled"}>☰+ Add all to playlist</button>
        <a class="btn" href="/api/zip?path=${encodeURIComponent(data.path)}" ${total ? "" : 'style="pointer-events:none;opacity:.5"'}>⬇ Download folder (ZIP)</a>
        ${data.path ? `<button class="danger" id="lib-del">${ic("trash")} Delete folder</button>` : ""}
        <span class="grow"></span><span class="muted small">${total} file${total === 1 ? "" : "s"}</span>
      </div>
      ${data.dirs.length || data.files.length ? `<div class="table-wrap"><table><tbody>
        ${data.dirs.map((d) => `<tr class="dir-link" data-path="${esc(d.path)}" style="cursor:pointer">
          <td><span class="folder-icon">${ic("folder")}</span><b>${esc(d.name)}</b></td>
          <td class="hide-sm small muted">${d.files} file${d.files === 1 ? "" : "s"}</td><td></td>
          <td class="nowrap hide-sm small muted">${fmtBytes(d.size)}</td>
          <td class="actions"><button class="sm d-play" title="Play folder">▶</button>
            <a class="btn sm" href="/api/zip?path=${encodeURIComponent(d.path)}" title="Download ZIP">⬇</a></td></tr>`).join("")}
        ${fileRows(data.files)}
      </tbody></table></div>` : `<div class="card empty">${data.path ? "This folder is empty." : "No recordings yet. Start recording a station on the “My stations” page."}</div>`}
      <div id="recent"></div>
    </div>
    <div id="lib-search" class="hidden"></div>`;

  const reload = () => route();
  const allTracks = () => GET("/api/library/tracks?path=" + encodeURIComponent(data.path));
  $("#lib-play").onclick = () => guard(async () => playTracks(await allTracks()));
  $("#lib-queue").onclick = () => guard(async () => enqueue(await allTracks()));
  $("#lib-pl").onclick = () => addToPlaylist([data.path]);
  if ($("#lib-del")) $("#lib-del").onclick = async () => {
    if (await confirmBox(`Delete the folder "${data.path}" with all ${total} recordings?`))
      guard(async () => { await api("DELETE", "/api/library?path=" + encodeURIComponent(data.path)); location.hash = "library/" + encodeURIComponent(parts.slice(0, -1).join("/")); });
  };
  $$("tr.dir-link").forEach((tr) => {
    tr.onclick = (e) => { if (!e.target.closest("button, a")) location.hash = "library/" + encodeURIComponent(tr.dataset.path); };
    $(".d-play", tr).onclick = () => guard(async () => playTracks(await GET("/api/library/tracks?path=" + encodeURIComponent(tr.dataset.path))));
  });
  bindFileRows($("#lib-main"), data.files, reload);

  if (!data.path) {
    const recent = await GET("/api/library/recent?limit=15");
    if (recent.length) {
      $("#recent").innerHTML = `<h2>Recently recorded</h2><div class="table-wrap"><table><tbody>${fileRows(recent, { showPath: false })}</tbody></table></div>`;
      bindFileRows($("#recent"), recent, reload);
    }
  }

  let timer;
  $("#lib-q").oninput = (e) => {
    clearTimeout(timer);
    timer = setTimeout(() => guard(async () => {
      const q = e.target.value.trim();
      $("#lib-main").classList.toggle("hidden", !!q);
      $("#lib-search").classList.toggle("hidden", !q);
      if (!q) return;
      const res = await GET("/api/library/search?q=" + encodeURIComponent(q));
      const box = $("#lib-search");
      box.innerHTML = res.length ? `<div class="toolbar"><button class="primary" id="s-play">▶ Play results</button>
          <button id="s-pl">☰+ Add results to playlist</button><span class="muted small">${res.length} result${res.length === 1 ? "" : "s"}</span></div>
          <div class="table-wrap"><table><tbody>${fileRows(res, { showPath: true })}</tbody></table></div>`
        : `<div class="card empty">Nothing found.</div>`;
      if (res.length) {
        $("#s-play").onclick = () => playTracks(res);
        $("#s-pl").onclick = () => addToPlaylist(res.map((r) => r.path));
        bindFileRows(box, res, reload);
      }
    }), 300);
  };
};

// ------------------------------------------------------------------ playlists

views.playlists = async (id) => {
  const lists = await GET("/api/playlists");
  const sel = id ? +id : lists[0]?.id;
  view.innerHTML = `<div class="toolbar"><h1 class="grow" style="margin:0">Playlists</h1>
      <button class="primary" id="pl-create">+ New playlist</button></div>
    ${lists.length ? `<div class="row" style="align-items:flex-start;gap:16px">
      <div class="card" style="width:240px;padding:8px">${lists.map((p) => `<a href="#playlists/${p.id}" class="queue-item ${p.id === sel ? "current" : ""}" style="text-decoration:none;color:inherit;border:none;border-radius:6px">
        <span class="grow ellipsis">${esc(p.name)}</span><span class="muted small">${p.items}</span></a>`).join("")}</div>
      <div class="grow" id="pl-detail" style="min-width:0"></div></div>`
    : `<div class="card empty">No playlists yet. Add recordings to a playlist from the Recordings page, or create one here.</div>`}`;
  $("#pl-create").onclick = () => {
    const { box, close } = modal(`<h2>New playlist</h2><label>Name<input id="pl-name"></label>
      <div class="row end"><button data-close>Cancel</button><button class="primary" id="ok">Create</button></div>`);
    $("#ok", box).onclick = () => guard(async () => {
      const p = await api("POST", "/api/playlists", { name: $("#pl-name", box).value });
      close(); location.hash = "playlists/" + p.id;
    });
  };
  if (!sel) return;
  const p = await GET(`/api/playlists/${sel}`);
  const d = $("#pl-detail");
  const dur = p.tracks.reduce((a, t) => a + (t.duration || 0), 0);
  d.innerHTML = `<div class="toolbar"><h2 class="grow" style="margin:0">${esc(p.name)}
      <span class="muted small" style="font-weight:400"> · ${p.tracks.length} tracks · ${fmtDur(dur)}</span></h2>
    <button class="primary" id="p-playall" ${p.tracks.length ? "" : "disabled"}>▶ Play</button>
    <button id="p-shuffle" ${p.tracks.length ? "" : "disabled"}>${ic("shuffle")} Shuffle</button>
    <a class="btn" href="/api/playlists/${p.id}/m3u" title="Playlist file with links to this server (VLC etc.)">⬇ M3U</a>
    <a class="btn" href="/api/playlists/${p.id}/zip">⬇ ZIP</a>
    <button id="p-rename">✎ Rename</button><button class="danger" id="p-delete">${ic("trash")}</button></div>
    ${p.tracks.length ? `<div class="table-wrap"><table><tbody>${fileRows(p.tracks, { playlistItem: true })}</tbody></table></div>`
      : `<div class="card empty">This playlist is empty. Add recordings from the <a href="#library">Recordings</a> page.</div>`}`;
  $("#p-playall").onclick = () => playTracks(p.tracks);
  $("#p-shuffle").onclick = () => playTracks([...p.tracks].sort(() => Math.random() - 0.5));
  $("#p-rename").onclick = () => {
    const { box, close } = modal(`<h2>Rename playlist</h2><label>Name<input id="pl-name" value="${esc(p.name)}"></label>
      <div class="row end"><button data-close>Cancel</button><button class="primary" id="ok">Save</button></div>`);
    $("#ok", box).onclick = () => guard(async () => { await api("PUT", `/api/playlists/${p.id}`, { name: $("#pl-name", box).value }); close(); route(); });
  };
  $("#p-delete").onclick = async () => {
    if (await confirmBox(`Delete playlist "${p.name}"? The recordings themselves are kept.`))
      guard(async () => { await api("DELETE", `/api/playlists/${p.id}`); location.hash = "playlists"; });
  };
  const ids = p.tracks.map((t) => t.item_id);
  const move = (i, delta) => guard(async () => {
    const j = i + delta;
    if (j < 0 || j >= ids.length) return;
    [ids[i], ids[j]] = [ids[j], ids[i]];
    await api("PUT", `/api/playlists/${p.id}/order`, { item_ids: ids });
    route();
  });
  bindFileRows(d, p.tracks, route);
  $$("tr.file-row", d).forEach((tr, i) => {
    $(".f-up", tr).onclick = () => move(i, -1);
    $(".f-down", tr).onclick = () => move(i, 1);
    $(".f-remove", tr).onclick = () => guard(async () => { await api("DELETE", `/api/playlists/${p.id}/items/${p.tracks[i].item_id}`); route(); });
  });
};

// ------------------------------------------------------------------ settings

views.settings = async () => {
  const s = await GET("/api/settings");
  view.innerHTML = `<h1>Settings</h1>
    <div class="card" style="max-width:720px;display:flex;flex-direction:column;gap:16px">
      <h2 style="margin:0">Recording</h2>
      <label>Split recordings every … minutes (streams without track titles, and very long tracks)
        <input type="number" name="split_minutes" min="1" value="${s.split_minutes}" style="width:120px"></label>
      <label>AAC streams are saved as
        <select name="aac_output" style="width:420px">
          <option value="m4a" ${s.aac_output === "m4a" ? "selected" : ""}>M4A — original quality, MP4 tags (iTunes style)</option>
          <option value="mp3" ${s.aac_output === "mp3" ? "selected" : ""}>MP3 — re-encoded, ID3 tags</option></select></label>
      <label>MP3 bitrate when re-encoding (kbps)
        <select name="mp3_bitrate" style="width:120px">${[128, 160, 192, 256, 320].map((b) => `<option ${b === s.mp3_bitrate ? "selected" : ""}>${b}</option>`).join("")}</select></label>
      <label>Delete tracks shorter than … seconds (jingles, ads; 0 = keep all)
        <input type="number" name="min_track_seconds" min="0" value="${s.min_track_seconds}" style="width:120px"></label>
      <label class="inline"><input type="checkbox" name="discard_partial" ${s.discard_partial ? "checked" : ""}>
        Delete incomplete tracks (the song playing when a recording starts or stops)</label>
      <div>
        <label class="inline"><input type="checkbox" name="dedupe" ${s.dedupe ? "checked" : ""}>
          Keep only the best copy of each song</label>
        <div class="small muted" style="margin:4px 0 0 24px">Songs are matched by artist and title across all stations.
          A complete copy replaces an incomplete one, a noticeably longer copy replaces a shorter one; playlists follow
          the replacement. Not applied to streams without track titles or to recordings split by time.</div>
        <div style="margin:8px 0 0 24px"><button id="dedupe-now" type="button">Remove existing duplicates now</button></div>
      </div>
      <h2 style="margin:8px 0 0">Station directory</h2>
      <label>Update the list from radio-browser.info every … hours (0 = only manually)
        <input type="number" name="directory_refresh_hours" min="0" value="${s.directory_refresh_hours}" style="width:120px"></label>
      <div class="row end"><button class="primary" id="set-save">Save</button></div>
    </div>
    <div class="card small muted" style="max-width:720px;margin-top:16px">
      Disk: ${fmtBytes(status.disk.free)} free of ${fmtBytes(status.disk.total)}.
      Station list: ${(status.directory.count || 0).toLocaleString()} stations from <a href="https://www.radio-browser.info" target="_blank" rel="noopener">radio-browser.info</a>.
    </div>`;
  $("#dedupe-now").onclick = async () => {
    if (!(await confirmBox("Delete all but the best copy of every song in your recordings?", "Remove duplicates"))) return;
    guard(async () => {
      const r = await api("POST", "/api/library/dedupe");
      toast(r.removed ? `Removed ${r.removed} duplicate${r.removed === 1 ? "" : "s"}, ${fmtBytes(r.freed)} freed` : "No duplicates found");
    });
  };
  $("#set-save").onclick = () => guard(async () => {
    const d = readForm(view);
    for (const k of ["split_minutes", "min_track_seconds", "directory_refresh_hours", "mp3_bitrate"]) d[k] = +d[k];
    await api("PUT", "/api/settings", d);
    toast("Settings saved");
  });
};

// ------------------------------------------------------------------ start

await pollStatus();
route();
