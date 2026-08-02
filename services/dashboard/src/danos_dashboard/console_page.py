"""Engine consoles: ask each engine a question, one at a time.

DESIGN.md §4: "One tab per engine, generic MCP tool-caller. Request on the
left, response on the right, raw JSON toggle. Deliberately utilitarian."

GENERIC ON PURPOSE. The form is built from the tool's own JSON schema, fetched
at load. A tool added to an MCP surface appears here without anyone editing
this file, and one removed disappears rather than leaving a button that 404s.
The alternative - a hand-written form per tool - is four surfaces of drift
waiting to happen, on the screen you reach for when you do not trust the
others.

IT CALLS THE SAME SERVERS AN EXTERNAL MCP CLIENT REACHES. One implementation,
so this page and Claude Code cannot disagree about what the system says.

EVERY TOOL HERE IS READ-ONLY, and the page says so on each one rather than
leaving it implicit. This is the console on the pane that explicitly cannot
steer; an operator should be able to click anything here without pausing.
"""

from __future__ import annotations

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DanOS · Engine consoles</title>
<style>
  :root {
    --bone:#EEEBE4; --bone-hi:#F7F5F1; --surface:#F2EFE9;
    --navy:#14293F; --navy-mid:#24435F; --navy-soft:#5C7288;
    --brass:#A8834E; --sea:#2E6B54; --crimson:#8C3A3A;
    --rule:rgba(20,41,63,.10);
    --lift:-6px -6px 14px rgba(255,255,255,.92), 6px 6px 16px rgba(20,41,63,.10);
    --press:inset -3px -3px 8px rgba(255,255,255,.85), inset 3px 3px 8px rgba(20,41,63,.10);
    --serif:ui-serif, Georgia, "Iowan Old Style", "Times New Roman", serif;
    --sans:ui-sans-serif, -apple-system, "Segoe UI", Inter, Helvetica, sans-serif;
    --mono:ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace;
  }
  * { box-sizing:border-box; }
  body {
    margin:0; padding:0 0 4rem;
    background:radial-gradient(1200px 600px at 15% -10%, #FBFAF7 0%, transparent 60%), var(--bone);
    color:var(--navy); font-family:var(--sans); font-size:15px; line-height:1.5;
    -webkit-font-smoothing:antialiased;
  }
  .wrap { max-width:1400px; margin:0 auto; padding:0 1.5rem; }
  header {
    padding:2.75rem 0 1.5rem; display:flex; align-items:baseline;
    justify-content:space-between; flex-wrap:wrap; gap:1rem;
    border-bottom:1px solid var(--rule);
  }
  .brand { display:flex; align-items:baseline; gap:.85rem; }
  .brand h1 { font-family:var(--serif); font-size:2rem; font-weight:500; margin:0; }
  .brand .sub { font-family:var(--serif); font-style:italic; color:var(--navy-soft); }
  .tools { display:flex; align-items:center; gap:1rem; flex-wrap:wrap; }
  .stamp {
    font-family:var(--mono); font-size:.74rem; letter-spacing:.06em;
    text-transform:uppercase; color:var(--navy-soft);
  }
  nav a {
    font-family:var(--mono); font-size:.7rem; letter-spacing:.1em;
    text-transform:uppercase; color:var(--navy-soft); text-decoration:none;
    border-bottom:1px solid transparent; padding-bottom:2px;
  }
  nav a:hover, nav a[aria-current] { color:var(--navy); border-bottom-color:var(--brass); }

  /* ── engine tabs ─────────────────────────────────────────── */
  .tabs { display:flex; gap:.4rem; margin:1.5rem 0 0; flex-wrap:wrap; }
  .tabs button {
    font-family:var(--mono); font-size:.72rem; letter-spacing:.08em;
    text-transform:uppercase; border:1px solid var(--rule); border-radius:999px;
    background:var(--bone-hi); color:var(--navy-soft);
    padding:.5em 1.1em; cursor:pointer;
  }
  .tabs button[aria-selected="true"] {
    background:var(--navy); color:var(--bone-hi); border-color:var(--navy);
  }

  .split {
    display:grid; gap:1.15rem; margin-top:1.15rem;
    grid-template-columns:minmax(320px,4fr) 6fr;
  }
  @media (max-width:900px) { .split { grid-template-columns:1fr; } }

  .panel {
    background:linear-gradient(145deg, var(--bone-hi), var(--surface));
    border-radius:18px; box-shadow:var(--lift); padding:1.35rem 1.4rem 1.5rem;
    min-width:0;
  }
  .panel > h3 {
    font-family:var(--mono); font-size:.7rem; font-weight:600; letter-spacing:.14em;
    text-transform:uppercase; color:var(--navy-soft);
    margin:0 0 1rem; padding-bottom:.7rem; border-bottom:1px solid var(--rule);
    display:flex; align-items:center; justify-content:space-between; gap:.75rem;
  }

  .tool { border-bottom:1px solid var(--rule); padding:.85rem 0; }
  .tool:last-child { border-bottom:0; }
  .tool .name {
    font-family:var(--mono); font-size:.85rem; font-weight:600;
    display:flex; align-items:center; justify-content:space-between; gap:.6rem;
  }
  .tool .doc {
    font-size:.82rem; color:var(--navy-soft); margin:.3rem 0 .5rem;
    font-family:var(--serif); max-width:60ch;
  }
  .pill {
    font-family:var(--mono); font-size:.6rem; letter-spacing:.1em;
    text-transform:uppercase; padding:.24em .65em; border-radius:999px;
    border:1px solid currentColor; color:var(--sea); white-space:nowrap;
  }
  label.arg { display:block; margin:.45rem 0 0; }
  label.arg span {
    font-family:var(--mono); font-size:.66rem; letter-spacing:.06em;
    text-transform:uppercase; color:var(--navy-soft);
  }
  input[type=text] {
    width:100%; font-family:var(--mono); font-size:.85rem; color:var(--navy);
    background:var(--surface); border:1px solid var(--rule); border-radius:10px;
    padding:.5em .7em; box-shadow:var(--press);
  }
  button.run {
    font-family:var(--sans); font-weight:600; font-size:.85rem; border:0;
    border-radius:10px; padding:.5em 1.1em; cursor:pointer; margin-top:.6rem;
    color:var(--bone-hi); background:var(--navy); box-shadow:var(--lift);
  }
  button.run:disabled { opacity:.5; cursor:wait; }

  pre {
    font-family:var(--mono); font-size:.76rem; line-height:1.55;
    background:rgba(20,41,63,.04); border-radius:12px; padding:1rem;
    overflow:auto; margin:0; max-height:68vh; white-space:pre-wrap;
    word-break:break-word;
  }
  .empty {
    padding:1.6rem .4rem; color:var(--navy-soft);
    font-family:var(--serif); font-style:italic;
  }
  .err { color:var(--crimson); }
  .toggle {
    font-family:var(--mono); font-size:.66rem; letter-spacing:.08em;
    text-transform:uppercase; border:1px solid var(--rule); border-radius:999px;
    background:var(--bone-hi); color:var(--navy-soft); padding:.3em .8em; cursor:pointer;
  }
  .toggle[aria-pressed="true"] { background:var(--navy); color:var(--bone-hi); }
  footer {
    margin-top:2rem; padding-top:1.2rem; border-top:1px solid var(--rule);
    font-size:.78rem; color:var(--navy-soft);
  }
  @media (prefers-reduced-motion: reduce) { * { transition:none !important; } }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand"><h1>DanOS</h1><span class="sub">Engine consoles</span></div>
    <div class="tools">
      <nav>
        <a href="/">Mission Control</a> &nbsp;·&nbsp;
        <a href="/desk">Desk</a> &nbsp;·&nbsp;
        <a href="/console" aria-current="page">Consoles</a> &nbsp;·&nbsp;
        <a href="/trace">Trace</a>
      </nav>
      <span class="stamp" id="stamp">loading…</span>
    </div>
  </header>

  <div class="tabs" id="tabs"></div>

  <div class="split">
    <section class="panel">
      <h3>Request</h3>
      <div id="tools"><div class="empty">Loading tools…</div></div>
    </section>
    <section class="panel">
      <h3>
        Response
        <button class="toggle" id="raw" aria-pressed="false">raw json</button>
      </h3>
      <pre id="out">Pick a tool and press Run.</pre>
    </section>
  </div>

  <footer>
    Every tool here is read-only, and the same servers answer an external MCP
    client. Nothing on this page can place an order or change the execution mode.
  </footer>
</div>

<script>
"use strict";
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));

// Which engine owns which tool, by prefix. The tabs are a VIEW over one
// registry - the servers are separate objects, but the page fetches the
// composed list so a tool cannot be missing from every tab.
const ENGINES = [
  { id:"desk",     label:"Desk",     match:(n) => n.startsWith("desk_") },
  { id:"governor", label:"Governor",
    match:(n) => n.startsWith("budget_") || n.startsWith("spend_") },
  { id:"forecast", label:"Forecast",
    match:(n) => n.startsWith("forecast_") || ["explain_dispersion","model_info"].includes(n) },
  { id:"council",  label:"Council",
    match:(n) => ["get_transcript","recent_debates","divergences","agent_roster"].includes(n) },
];

let TOOLS = [];
let active = "desk";
let lastResult = null;
let raw = false;

function engineOf(name) {
  const hit = ENGINES.find((e) => e.match(name));
  // An unclaimed tool goes somewhere visible rather than nowhere. A new tool
  // on a new surface must not vanish because this list was not updated.
  return hit ? hit.id : "other";
}

function renderTabs() {
  const ids = [...new Set(TOOLS.map((t) => engineOf(t.name)))];
  const known = ENGINES.filter((e) => ids.includes(e.id));
  const extra = ids.includes("other") ? [{ id:"other", label:"Other" }] : [];
  $("tabs").innerHTML = [...known, ...extra].map((e) =>
    `<button role="tab" data-engine="${e.id}"
             aria-selected="${e.id === active}">${esc(e.label)}</button>`
  ).join("");
  for (const b of $("tabs").querySelectorAll("button")) {
    b.addEventListener("click", () => { active = b.dataset.engine; renderTabs(); renderTools(); });
  }
}

function renderTools() {
  const mine = TOOLS.filter((t) => engineOf(t.name) === active);
  if (!mine.length) {
    $("tools").innerHTML = '<div class="empty">No tools on this engine.</div>';
    return;
  }

  $("tools").innerHTML = mine.map((t) => {
    const props = (t.schema && t.schema.properties) || {};
    const required = (t.schema && t.schema.required) || [];
    const args = Object.entries(props).map(([key, spec]) => {
      const need = required.includes(key) ? " *" : "";
      const hint = spec.default !== undefined ? ` (default ${JSON.stringify(spec.default)})` : "";
      return `<label class="arg"><span>${esc(key)}${need}${esc(hint)}</span>
        <input type="text" data-tool="${esc(t.name)}" data-arg="${esc(key)}"
               placeholder="${esc(spec.type || "")}"></label>`;
    }).join("");
    return `<div class="tool">
      <div class="name">${esc(t.name)}
        ${t.read_only ? '<span class="pill">read only</span>' : ""}</div>
      <div class="doc">${esc((t.description || "").split("\\n")[0])}</div>
      ${args}
      <button class="run" data-run="${esc(t.name)}">Run</button>
    </div>`;
  }).join("");

  for (const b of $("tools").querySelectorAll("[data-run]")) {
    b.addEventListener("click", () => run(b.dataset.run, b));
  }
}

async function run(tool, button) {
  const params = new URLSearchParams();
  for (const input of $("tools").querySelectorAll(`[data-tool="${CSS.escape(tool)}"]`)) {
    if (input.value.trim()) params.set(input.dataset.arg, input.value.trim());
  }
  button.disabled = true;
  $("out").textContent = "…";
  try {
    const resp = await fetch(`/api/console/call/${encodeURIComponent(tool)}?${params}`,
                             { headers: { Accept: "application/json" } });
    if (resp.status === 401 || resp.status === 403) { location.href = "/login"; return; }
    lastResult = await resp.json();
    show();
  } catch (err) {
    lastResult = { ok:false, error:String(err) };
    show();
  } finally {
    button.disabled = false;
    $("stamp").textContent = "last call " + new Date().toLocaleTimeString();
  }
}

function show() {
  if (!lastResult) return;
  if (raw) { $("out").textContent = JSON.stringify(lastResult, null, 2); return; }
  if (lastResult.ok === false) {
    $("out").innerHTML = `<span class="err">${esc(lastResult.error || "failed")}</span>`;
    return;
  }
  $("out").textContent = JSON.stringify(lastResult.result, null, 2);
}

$("raw").addEventListener("click", () => {
  raw = !raw;
  $("raw").setAttribute("aria-pressed", String(raw));
  show();
});

async function load() {
  try {
    const resp = await fetch("/api/console/tools", { headers: { Accept: "application/json" } });
    if (resp.status === 401 || resp.status === 403) { location.href = "/login"; return; }
    if (!resp.ok) {
      const body = await resp.json().catch(() => ({}));
      $("tools").innerHTML =
        `<div class="empty err">${esc(body.detail || ("HTTP " + resp.status))}</div>`;
      $("stamp").textContent = "no engines";
      return;
    }
    TOOLS = await resp.json();
    $("stamp").textContent = TOOLS.length + " tools";
    renderTabs();
    renderTools();
  } catch (err) {
    $("tools").innerHTML = `<div class="empty err">${esc(String(err))}</div>`;
  }
}
load();
</script>
</body>
</html>
"""


def render_console_page() -> str:
    return _PAGE
