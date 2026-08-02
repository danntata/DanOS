"""The Mission Control page: one self-contained document, no build step.

DESIGN BRIEF, as given: rich family money, neumorphic with a touch of glass,
white/light mode, navy sailor-deck. So: bone parchment ground, deep navy ink,
a single brass accent used sparingly enough that it still means something, and
a display serif against monospace figures - the typographic pairing of a ledger
rather than a SaaS console.

THE ONE RULE THE VISUAL DESIGN SERVES: absent and stale must be LOUDER than
healthy. Every dashboard convention pushes the other way - green ticks are
prominent, "no data" is grey and small. Here the empty state takes the whole
banner, a stale reading gets a brass rule and a visible age, and nothing renders
as calm without a fresh timestamp behind it. A pane that looks serene because
the system is dead is worse than no pane.

No CDN, no npm, no fonts fetched at runtime: the page cannot break because a
third party changed a URL, and the image stays small.
"""

from __future__ import annotations

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DanOS · Mission Control</title>
<style>
  :root {
    --bone:      #EEEBE4;
    --bone-hi:   #F7F5F1;
    --surface:   #F2EFE9;
    --navy:      #14293F;
    --navy-mid:  #24435F;
    --navy-soft: #5C7288;
    --brass:     #A8834E;
    --sea:       #2E6B54;
    --crimson:   #8C3A3A;
    --rule:      rgba(20,41,63,.10);

    --lift: -6px -6px 14px rgba(255,255,255,.92), 6px 6px 16px rgba(20,41,63,.10);
    --press: inset -3px -3px 8px rgba(255,255,255,.85), inset 3px 3px 8px rgba(20,41,63,.10);

    --serif: ui-serif, Georgia, "Iowan Old Style", "Times New Roman", serif;
    --sans:  ui-sans-serif, -apple-system, "Segoe UI", Inter, Helvetica, sans-serif;
    --mono:  ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace;
  }

  * { box-sizing: border-box; }

  body {
    margin: 0;
    padding: 0 0 4rem;
    background:
      radial-gradient(1200px 600px at 15% -10%, #FBFAF7 0%, transparent 60%),
      var(--bone);
    color: var(--navy);
    font-family: var(--sans);
    -webkit-font-smoothing: antialiased;
    font-size: 15px;
    line-height: 1.5;
  }

  .wrap { max-width: 1220px; margin: 0 auto; padding: 0 1.5rem; }

  /* ── masthead ─────────────────────────────────────────────── */
  header {
    padding: 2.75rem 0 1.5rem;
    display: flex; align-items: baseline; justify-content: space-between;
    flex-wrap: wrap; gap: 1rem;
    border-bottom: 1px solid var(--rule);
  }
  .brand { display: flex; align-items: baseline; gap: .85rem; }
  .brand h1 {
    font-family: var(--serif);
    font-size: 2rem; font-weight: 500; letter-spacing: -.015em;
    margin: 0;
  }
  .brand .sub {
    font-family: var(--serif); font-style: italic;
    color: var(--navy-soft); font-size: 1rem;
  }
  .stamp {
    font-family: var(--mono); font-size: .74rem; letter-spacing: .06em;
    text-transform: uppercase; color: var(--navy-soft);
  }
  .tools { display: flex; align-items: center; gap: 1rem; flex-wrap: wrap; }
  nav a {
    font-family: var(--mono); font-size: .7rem; letter-spacing: .1em;
    text-transform: uppercase; color: var(--navy-soft); text-decoration: none;
    border-bottom: 1px solid transparent; padding-bottom: 2px;
  }
  nav a:hover, nav a[aria-current] { color: var(--navy); border-bottom-color: var(--brass); }

  /* ── the banner that refuses to be quiet ──────────────────── */
  .banner {
    margin: 1.5rem 0 0;
    padding: 1.35rem 1.5rem;
    border-radius: 16px;
    border-left: 5px solid var(--brass);
    background: rgba(247,245,241,.72);
    backdrop-filter: blur(14px) saturate(115%);
    -webkit-backdrop-filter: blur(14px) saturate(115%);
    box-shadow: var(--lift);
  }
  .banner.absent { border-left-color: var(--crimson); }
  .banner.live   { display: none; }
  .banner h2 {
    font-family: var(--serif); font-size: 1.15rem; font-weight: 600; margin: 0 0 .3rem;
  }
  .banner p { margin: 0; color: var(--navy-mid); max-width: 68ch; }

  /* ── panel grid ───────────────────────────────────────────── */
  .grid {
    display: grid; gap: 1.15rem; margin-top: 1.5rem;
    grid-template-columns: repeat(auto-fit, minmax(310px, 1fr));
  }
  .panel {
    background: linear-gradient(145deg, var(--bone-hi), var(--surface));
    border-radius: 18px;
    box-shadow: var(--lift);
    padding: 1.35rem 1.4rem 1.5rem;
    min-width: 0;
  }
  .panel.wide { grid-column: 1 / -1; }
  .panel > h3 {
    font-family: var(--mono); font-size: .7rem; font-weight: 600;
    letter-spacing: .14em; text-transform: uppercase;
    color: var(--navy-soft);
    margin: 0 0 1rem; padding-bottom: .7rem;
    border-bottom: 1px solid var(--rule);
    display: flex; align-items: center; justify-content: space-between; gap: .75rem;
  }

  /* ── status pills. absent/stale outrank live visually ─────── */
  .pill {
    font-family: var(--mono); font-size: .62rem; letter-spacing: .1em;
    text-transform: uppercase; padding: .28em .7em; border-radius: 999px;
    border: 1px solid currentColor; white-space: nowrap;
  }
  .pill.live   { color: var(--sea);     opacity: .75; border-style: solid; }
  .pill.stale  { color: var(--brass);   background: rgba(168,131,78,.10); font-weight: 700; }
  .pill.absent { color: var(--crimson); background: rgba(140,58,58,.10);  font-weight: 700; }

  .figure {
    font-family: var(--mono); font-size: 2.1rem; font-weight: 500;
    letter-spacing: -.02em; margin: .1rem 0 .1rem;
  }
  .figure.muted { color: var(--navy-soft); font-size: 1.4rem; }
  .label {
    font-size: .78rem; color: var(--navy-soft);
    text-transform: uppercase; letter-spacing: .07em;
  }
  .rows { display: grid; gap: .55rem; margin-top: 1rem; }
  .row {
    display: flex; justify-content: space-between; gap: 1rem;
    font-size: .86rem; align-items: baseline;
  }
  .row span:last-child { font-family: var(--mono); }
  .muted { color: var(--navy-soft); }

  /* ── meter ────────────────────────────────────────────────── */
  .meter {
    height: 12px; border-radius: 999px; margin: .9rem 0 .5rem;
    background: var(--surface); box-shadow: var(--press);
    overflow: hidden;
  }
  .meter > i {
    display: block; height: 100%; border-radius: 999px;
    background: linear-gradient(90deg, var(--navy-mid), var(--navy));
    transition: width .5s cubic-bezier(.22,.61,.36,1);
  }
  .meter.hot > i { background: linear-gradient(90deg, var(--brass), #8A6A3C); }

  /* ── tables ───────────────────────────────────────────────── */
  .scroll { overflow-x: auto; margin: 0 -.4rem; padding: 0 .4rem; }
  table { width: 100%; border-collapse: collapse; font-size: .85rem; min-width: 540px; }
  th {
    text-align: left; font-family: var(--mono); font-weight: 600;
    font-size: .64rem; letter-spacing: .1em; text-transform: uppercase;
    color: var(--navy-soft); padding: .5rem .6rem; border-bottom: 1px solid var(--rule);
  }
  td { padding: .6rem; border-bottom: 1px solid rgba(20,41,63,.05); vertical-align: top; }
  tbody tr:last-child td { border-bottom: none; }
  td.num { font-family: var(--mono); text-align: right; white-space: nowrap; }
  .tag {
    font-family: var(--mono); font-size: .64rem; letter-spacing: .06em;
    text-transform: uppercase; padding: .22em .6em; border-radius: 6px;
    background: rgba(20,41,63,.07);
  }
  .tag.divergence { background: rgba(140,58,58,.13); color: var(--crimson); font-weight: 700; }
  .tag.agreement  { background: rgba(46,107,84,.13);  color: var(--sea); }
  .tag.partial    { background: rgba(168,131,78,.14); color: var(--brass); }
  .tag.kronos_only{ background: rgba(20,41,63,.09);   color: var(--navy-mid); }
  ul.unmet { margin:.6rem 0 .4rem; padding-left:1.1rem; }
  ul.unmet li { font-size:.85rem; color:var(--crimson); margin:.22rem 0; max-width:72ch; }
  .veto {
    display: block; margin-top: .3rem; font-size: .78rem;
    color: var(--crimson); font-style: italic; max-width: 60ch;
  }
  .trace {
    font-family: var(--mono); font-size: .72rem; color: var(--navy-soft);
    cursor: pointer; text-decoration: underline dotted; background: none;
    border: 0; padding: 0;
  }
  .trace:hover { color: var(--navy); }

  .empty {
    padding: 1.6rem .4rem; color: var(--navy-soft);
    font-family: var(--serif); font-style: italic; font-size: .95rem;
  }

  /* ── trace drawer ─────────────────────────────────────────── */
  dialog {
    border: 0; border-radius: 18px; padding: 0; max-width: 860px; width: 92vw;
    background: rgba(247,245,241,.9);
    backdrop-filter: blur(20px) saturate(120%);
    -webkit-backdrop-filter: blur(20px) saturate(120%);
    box-shadow: 0 30px 70px rgba(20,41,63,.28);
    color: var(--navy);
  }
  dialog::backdrop { background: rgba(20,41,63,.35); backdrop-filter: blur(3px); }
  dialog .head {
    display: flex; justify-content: space-between; align-items: center; gap: 1rem;
    padding: 1.2rem 1.5rem; border-bottom: 1px solid var(--rule);
  }
  dialog h3 { font-family: var(--serif); margin: 0; font-size: 1.15rem; font-weight: 600; }
  dialog .body { padding: 1.2rem 1.5rem 1.6rem; max-height: 62vh; overflow: auto; }
  dialog button.close {
    font-family: var(--mono); font-size: .72rem; letter-spacing: .08em;
    text-transform: uppercase; border: 1px solid var(--rule); border-radius: 999px;
    background: var(--bone-hi); color: var(--navy); padding: .4em 1em; cursor: pointer;
  }
  pre {
    font-family: var(--mono); font-size: .74rem; line-height: 1.5;
    background: rgba(20,41,63,.04); border-radius: 10px; padding: .8rem;
    overflow-x: auto; margin: .4rem 0 0;
  }
  .step { padding: .7rem 0; border-bottom: 1px solid var(--rule); }
  .step:last-child { border-bottom: 0; }
  .step .when { font-family: var(--mono); font-size: .72rem; color: var(--navy-soft); }

  footer {
    margin-top: 2rem; padding-top: 1.2rem; border-top: 1px solid var(--rule);
    font-size: .78rem; color: var(--navy-soft);
    display: flex; justify-content: space-between; gap: 1rem; flex-wrap: wrap;
  }

  @media (prefers-reduced-motion: reduce) {
    * { transition: none !important; animation: none !important; }
  }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand">
      <h1>DanOS</h1>
      <span class="sub">Mission Control</span>
    </div>
    <div class="tools">
      <nav>
        <a href="/" aria-current="page">Mission Control</a>
        &nbsp;·&nbsp;
        <a href="/desk">Desk</a>
        &nbsp;·&nbsp;
        <a href="/console">Consoles</a>
        &nbsp;·&nbsp;
        <a href="/trace">Trace</a>
      </nav>
      <div class="stamp" id="stamp">connecting…</div>
    </div>
  </header>

  <div class="banner absent" id="banner">
    <h2 id="banner-title">Waiting for the first signal</h2>
    <p id="banner-body">Nothing has reported yet.</p>
  </div>

  <div class="grid">
    <section class="panel wide" id="equity-panel">
      <h3>Equity <span class="pill absent" id="equity-pill">absent</span></h3>
      <div class="figure unknown" id="equity">—</div>
      <div class="rows" id="equity-rows"></div>
      <div class="meter" id="dd-meter"><i style="width:0%"></i></div>
      <span class="label" id="dd-label">drawdown against the mandate cap</span>
    </section>

    <section class="panel wide">
      <h3>Candidates <span class="stamp" id="cand-count"></span></h3>
      <div class="scroll" id="candidates">
        <div class="empty">No forecasts yet.</div>
      </div>
    </section>

    <section class="panel wide">
      <h3>Gate to the next mode <span class="pill absent" id="gate-pill">absent</span></h3>
      <div id="gate"><div class="empty">The desk has not published an assessment.</div></div>
    </section>

    <section class="panel">
      <h3>Execution mode <span class="pill absent" id="desk-pill">absent</span></h3>
      <div id="desk"></div>
    </section>

    <section class="panel">
      <h3>Token governor <span class="pill absent" id="budget-pill">absent</span></h3>
      <div id="budget"></div>
    </section>

    <section class="panel">
      <h3>Forecast freshness</h3>
      <div id="freshness"></div>
    </section>

    <section class="panel wide">
      <h3>Recent decisions</h3>
      <div class="scroll" id="decisions"></div>
    </section>

    <section class="panel wide">
      <h3>Refusals</h3>
      <div class="scroll" id="rejections"></div>
    </section>

    <section class="panel wide">
      <h3>Event volume · 24h</h3>
      <div class="scroll" id="events"></div>
    </section>
  </div>

  <footer>
    <span>Read-only. This pane cannot place, modify, or cancel an order.</span>
    <span id="foot-age"></span>
  </footer>
</div>

<dialog id="drawer">
  <div class="head">
    <h3>Trace <span id="drawer-id" style="font-family:var(--mono);font-size:.85rem"></span></h3>
    <button class="close" onclick="document.getElementById('drawer').close()">Close</button>
  </div>
  <div class="body" id="drawer-body"></div>
</dialog>

<script>
const $ = (id) => document.getElementById(id);

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g,
    c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}

function age(sec) {
  if (sec == null) return "never";
  if (sec < 60) return Math.round(sec) + "s ago";
  if (sec < 3600) return Math.round(sec / 60) + "m ago";
  if (sec < 86400) return Math.round(sec / 3600) + "h ago";
  return Math.round(sec / 86400) + "d ago";
}

function pill(el, status) {
  el.className = "pill " + status;
  el.textContent = status;
}

// The banner is the loudest element on the page ON PURPOSE. A dashboard whose
// "no data" state is a small grey label teaches the operator that quiet means
// fine, which is exactly backwards when the system has stopped.
function renderBanner(d) {
  const b = $("banner");
  b.className = "banner " + d.worst_status;
  if (!d.any_data) {
    $("banner-title").textContent = "No data yet";
    $("banner-body").textContent =
      "Nothing has ever reported to the audit log. This is an empty system, " +
      "not a calm one \\u2014 every panel below is blank because there is nothing to show.";
  } else if (d.worst_status === "stale") {
    $("banner-title").textContent = "Readings are stale";
    $("banner-body").textContent =
      "The newest reading is older than one scan window. What follows is the " +
      "last thing we heard, not the current state of the desk.";
  } else if (d.worst_status === "absent") {
    $("banner-title").textContent = "A core reading is missing";
    $("banner-body").textContent =
      "At least one of the desk or governor has never reported. Numbers below " +
      "are partial.";
  }
}

function renderDesk(r) {
  pill($("desk-pill"), r.status);
  const el = $("desk");
  if (!r.value) {
    el.innerHTML = '<div class="empty">The desk has not reported a mode. ' +
      'Nothing is known about whether it would trade.</div>';
    return;
  }
  const v = r.value;
  el.innerHTML =
    '<div class="figure">' + esc(v.mode) + '</div>' +
    '<div class="label">' + esc(age(r.age_seconds)) + '</div>' +
    '<div class="rows">' +
      '<div class="row"><span class="muted">Equity</span><span>' +
        esc(v.equity ?? "\\u2014") + '</span></div>' +
      '<div class="row"><span class="muted">Peak</span><span>' +
        esc(v.peak_equity ?? "\\u2014") + '</span></div>' +
      '<div class="row"><span class="muted">Open positions</span><span>' +
        esc(v.open_positions) + '</span></div>' +
      (v.demotion_reason
        ? '<div class="row"><span class="muted">Demoted</span><span>' +
          esc(v.demotion_reason) + '</span></div>'
        : '') +
    '</div>';
}

function renderBudget(r) {
  pill($("budget-pill"), r.status);
  const el = $("budget");
  if (!r.value) {
    el.innerHTML = '<div class="empty">The governor has not reported. ' +
      'Spend is unknown \\u2014 not zero.</div>';
    return;
  }
  const v = r.value;
  const spent = Number(v.spent_usd), cap = Number(v.hard_cap_usd);
  const pct = cap > 0 ? Math.min(100, (spent / cap) * 100) : 0;
  el.innerHTML =
    '<div class="figure">$' + spent.toFixed(3) + '</div>' +
    '<div class="label">of $' + cap.toFixed(2) + ' today \\u00b7 ' +
      esc(age(r.age_seconds)) + '</div>' +
    '<div class="meter ' + (pct >= 80 ? "hot" : "") + '">' +
      '<i style="width:' + pct.toFixed(1) + '%"></i></div>' +
    '<div class="rows">' +
      '<div class="row"><span class="muted">Debates</span><span>' +
        esc(v.debates) + '</span></div>' +
      '<div class="row"><span class="muted">Denied</span><span>' +
        esc(v.denials) + '</span></div>' +
      (v.exhausted
        ? '<div class="row"><span class="muted">State</span><span>' +
          'exhausted \\u2192 kronos-only</span></div>'
        : '') +
      (v.drift_pct != null
        ? '<div class="row"><span class="muted">Estimator drift</span><span>' +
          Number(v.drift_pct).toFixed(1) + '%</span></div>'
        : '') +
    '</div>';
}

function renderFreshness(rows) {
  const el = $("freshness");
  if (!rows.length) {
    el.innerHTML = '<div class="empty">No symbol has ever been forecast.</div>';
    return;
  }
  el.innerHTML = '<div class="rows">' + rows.map(r => {
    const failing = r.consecutive_failures > 0;
    return '<div class="row"><span>' + esc(r.symbol) +
      (failing
        ? ' <span class="tag divergence">' + esc(r.consecutive_failures) +
          '\\u00d7 failed</span>'
        : '') +
      '</span><span class="muted">' +
      (r.last_forecast_at ? esc(new Date(r.last_forecast_at).toLocaleTimeString()) : "never") +
      '</span></div>';
  }).join("") + '</div>';
}

function renderDecisions(rows) {
  const el = $("decisions");
  if (!rows.length) {
    el.innerHTML = '<div class="empty">No decision has been reached yet.</div>';
    return;
  }
  el.innerHTML = '<table><thead><tr>' +
    '<th>Time</th><th>Symbol</th><th>Outcome</th><th>Action</th>' +
    '<th class="num">Conf.</th><th class="num">Size</th><th>Trace</th>' +
    '</tr></thead><tbody>' + rows.map(d =>
      '<tr><td class="num">' + esc(new Date(d.ts).toLocaleTimeString()) + '</td>' +
      '<td>' + esc(d.symbol) + '</td>' +
      '<td><span class="tag ' + esc(d.outcome) + '">' + esc(d.outcome) + '</span>' +
        (d.veto_reason ? '<span class="veto">' + esc(d.veto_reason) + '</span>' : '') + '</td>' +
      '<td>' + esc(d.action ?? "\\u2014") + '</td>' +
      '<td class="num">' + Number(d.confidence).toFixed(2) + '</td>' +
      '<td class="num">' + Number(d.size_multiplier).toFixed(2) + '</td>' +
      '<td><button class="trace" onclick="showTrace(\\'' + esc(d.trace_id) + '\\')">' +
        esc(d.trace_id.slice(0, 10)) + '</button></td></tr>'
    ).join("") + '</tbody></table>';
}

function renderRejections(rows) {
  const el = $("rejections");
  if (!rows.length) {
    el.innerHTML = '<div class="empty">Nothing has been refused. On a system ' +
      'that has not traded, this is expected rather than reassuring.</div>';
    return;
  }
  el.innerHTML = '<table><thead><tr>' +
    '<th>Time</th><th>Symbol</th><th>Reason</th><th>Detail</th><th>Trace</th>' +
    '</tr></thead><tbody>' + rows.map(r =>
      '<tr><td class="num">' + esc(new Date(r.ts).toLocaleTimeString()) + '</td>' +
      '<td>' + esc(r.symbol ?? "\\u2014") + '</td>' +
      '<td><span class="tag divergence">' + esc(r.reason) + '</span></td>' +
      '<td class="muted">' + esc(r.detail ?? "") + '</td>' +
      '<td><button class="trace" onclick="showTrace(\\'' + esc(r.trace_id) + '\\')">' +
        esc(String(r.trace_id).slice(0, 10)) + '</button></td></tr>'
    ).join("") + '</tbody></table>';
}

function renderEvents(counts) {
  const el = $("events");
  const keys = Object.keys(counts);
  if (!keys.length) {
    el.innerHTML = '<div class="empty">No events in the last 24 hours.</div>';
    return;
  }
  const max = Math.max(...keys.map(k => counts[k]));
  el.innerHTML = '<div class="rows">' + keys.map(k =>
    '<div><div class="row"><span>' + esc(k) + '</span><span>' + esc(counts[k]) + '</span></div>' +
    '<div class="meter" style="height:7px;margin:.25rem 0 .1rem"><i style="width:' +
      ((counts[k] / max) * 100).toFixed(1) + '%"></i></div></div>'
  ).join("") + '</div>';
}

async function showTrace(traceId) {
  $("drawer-id").textContent = traceId;
  $("drawer-body").innerHTML = '<div class="empty">Loading\\u2026</div>';
  $("drawer").showModal();
  try {
    const res = await fetch("/api/trace/" + encodeURIComponent(traceId));
    if (!res.ok) {
      $("drawer-body").innerHTML = '<div class="empty">No events for this trace.</div>';
      return;
    }
    const steps = await res.json();
    $("drawer-body").innerHTML = steps.map(s =>
      '<div class="step"><div class="when">' + esc(s.ts) + ' \\u00b7 ' +
        esc(s.producer) + '</div>' +
      '<strong>' + esc(s.event) + '</strong>' +
      '<pre>' + esc(JSON.stringify(s.payload, null, 2)) + '</pre></div>'
    ).join("");
  } catch (e) {
    $("drawer-body").innerHTML = '<div class="empty">Could not load the trace.</div>';
  }
}

function money(v) {
  if (v === null || v === undefined) return null;
  const n = Number(v);
  return (n < 0 ? "-" : "") + "$" + Math.abs(n).toLocaleString(undefined,
    { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function renderEquity(r) {
  pill($("equity-pill"), r.status);
  const v = r.value;
  if (!v) {
    $("equity").textContent = "—";
    $("equity").className = "figure unknown";
    $("equity-rows").innerHTML =
      '<div class="row"><span>The desk has never reported equity.</span></div>';
    $("dd-meter").firstElementChild.style.width = "0%";
    $("dd-label").textContent = "no reading — not the same as no drawdown";
    return;
  }
  $("equity").textContent = money(v.equity);
  $("equity").className = "figure";

  // delta is NULL, not zero, when today has one sample. A confident +$0.00 is
  // a claim the desk is flat.
  const delta = v.delta === null || v.delta === undefined
    ? '<span class="muted">no change measurable yet — one sample today</span>'
    : `<span>${Number(v.delta) > 0 ? "+" : ""}${esc(money(v.delta))}</span>`;

  $("equity-rows").innerHTML = `
    <div class="row"><span>today</span>${delta}</div>
    <div class="row"><span>balance</span><span>${esc(money(v.balance))}</span></div>
    <div class="row"><span>drawdown</span>
      <span>${Number(v.drawdown_pct).toFixed(2)}%</span></div>`;

  // Distance to the CAP, because the cap is what demotes the desk.
  const used = Number(v.drawdown_used_pct) || 0;
  const meter = $("dd-meter");
  meter.classList.toggle("hot", used > 60);
  meter.firstElementChild.style.width = Math.min(100, used).toFixed(1) + "%";
  $("dd-label").textContent = v.drawdown_cap_pct > 0
    ? `${used.toFixed(0)}% of the ${Number(v.drawdown_cap_pct).toFixed(1)}% mandate cap`
    : "no mandate recorded — the cap is unknown, not unlimited";
}

function renderCandidates(rows) {
  $("cand-count").textContent = rows.length ? rows.length + " symbols" : "";
  if (!rows.length) {
    $("candidates").innerHTML = '<div class="empty">No forecasts yet.</div>';
    return;
  }
  // Already ordered by edge from the server. DESIGN.md weights divergence
  // heavily, so a veto is a loud row rather than a low score - it is the
  // machine stopping itself, not a weak setup.
  $("candidates").innerHTML = `<table><thead><tr>
      <th>Symbol</th><th>Edge</th><th>Up</th><th>Dispersion</th>
      <th>Decision</th><th>Age</th>
    </tr></thead><tbody>` + rows.map((c) => {
    const outcome = c.undecided
      ? '<span class="muted">no decision yet</span>'
      : `<span class="tag ${esc(String(c.outcome))}">${esc(c.outcome)}</span>` +
        (c.action ? ` ${esc(c.action)}` : "");
    const veto = c.diverged && c.veto_reason
      ? `<span class="veto">${esc(c.veto_reason)}</span>` : "";
    const secs = (Date.now() - Date.parse(c.forecast_at)) / 1000;
    return `<tr>
      <td>${esc(c.symbol)}</td>
      <td class="num">${Number(c.edge_score).toFixed(3)}</td>
      <td class="num">${(Number(c.direction_prob_up) * 100).toFixed(0)}%</td>
      <td class="num">${Number(c.dispersion).toFixed(4)}</td>
      <td>${outcome}${veto}</td>
      <td class="num">${esc(age(secs))}</td>
    </tr>`;
  }).join("") + "</tbody></table>";
}

function renderGate(r) {
  pill($("gate-pill"), r.status);
  const v = r.value;
  if (!v) {
    $("gate").innerHTML =
      '<div class="empty">The desk has never published an assessment. ' +
      'That is "we have not heard from it", not "not ready".</div>';
    return;
  }
  const unmet = (v.unmet || []).map((u) => `<li>${esc(u)}</li>`).join("");
  const acks = (v.acknowledgements || []).map((a) =>
    `<li>${esc(a)} — must be acknowledged by a human, not earned by waiting</li>`).join("");
  $("gate").innerHTML = `
    <div class="row"><span>${esc(v.mode)} → ${esc(v.to_mode || "ceiling")}</span>
      <span>${v.ready ? "ready for REVIEW" : "not ready"}</span></div>
    ${v.killed ? `<div class="veto">KILLED: ${esc(v.kill_reason || "")}</div>` : ""}
    ${unmet ? `<ul class="unmet">${unmet}</ul>` : ""}
    ${acks ? `<ul class="unmet">${acks}</ul>` : ""}
    <span class="label">promotion needs a named human; this pane cannot grant it</span>`;
}

async function refresh() {
  try {
    const res = await fetch("/api/snapshot", { cache: "no-store" });
    const d = await res.json();
    renderBanner(d);
    renderEquity(d.equity_today);
    renderCandidates(d.candidates || []);
    renderGate(d.gate);
    renderDesk(d.desk);
    renderBudget(d.budget);
    renderFreshness(d.freshness);
    renderDecisions(d.decisions);
    renderRejections(d.rejections);
    renderEvents(d.event_counts);
    $("stamp").textContent = "updated " + new Date().toLocaleTimeString();
    $("foot-age").textContent = "snapshot " + d.generated_at;
  } catch (e) {
    // A failed poll must not leave the last good render sitting there looking
    // current. Say the pane itself is blind.
    $("stamp").textContent = "connection lost";
    const b = $("banner");
    b.className = "banner absent";
    $("banner-title").textContent = "Mission Control cannot reach the audit log";
    $("banner-body").textContent =
      "The figures below are frozen at the last successful poll and are no " +
      "longer current.";
  }
}

refresh();
setInterval(refresh, 10000);
</script>
</body>
</html>
"""


def render_page() -> str:
    """The whole document. No templating engine: there is nothing to interpolate
    server-side, and every value on the page arrives through /api/snapshot."""
    return _PAGE
