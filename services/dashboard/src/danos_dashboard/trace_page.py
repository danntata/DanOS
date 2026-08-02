"""The forensic screen: one decision, top to bottom.

DESIGN.md §4: "Vertical timeline: snapshot -> forecast (sampled-path fan) ->
ranking -> budget grant -> debate transcript -> consensus -> intent ->
validator verdict -> fill or rejection. Mono for ids. This is the forensic
screen; density beats beauty."

THE MISSING STAGES ARE THE CONTENT. Almost every time this screen is opened it
is because something did NOT happen, so a stage with no event is drawn as an
explicit gap with what it would have been, rather than silently skipped. A
timeline that only shows what occurred reads as complete no matter how early
it stopped.

THE FAN IS A PERCENTILE BAND, NOT SAMPLED PATHS. DESIGN.md says "sampled-path
fan", and the individual paths are not in the event - the forecast carries
p05/p10/p50/p90/p95 after reduction. Drawing five made-up lines through those
percentiles would look like the sample and be a fabrication, so the band is
drawn as a band and labelled as one. The sample_count is shown beside it so
the reader knows how many paths produced it.

A REJECTION IS AN ENDING, NOT A TRUNCATION. A refused order is a complete
decision - the system decided not to trade and said why. Reporting it as a
chain that stopped short would send someone hunting a bug in the one place
the machine worked.
"""

from __future__ import annotations

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DanOS · Trace</title>
<style>
  :root {
    --bone:#EEEBE4; --bone-hi:#F7F5F1; --surface:#F2EFE9;
    --navy:#14293F; --navy-mid:#24435F; --navy-soft:#5C7288;
    --brass:#A8834E; --sea:#2E6B54; --crimson:#8C3A3A;
    --rule:rgba(20,41,63,.10);
    --lift:-6px -6px 14px rgba(255,255,255,.92), 6px 6px 16px rgba(20,41,63,.10);
    --serif:ui-serif, Georgia, "Iowan Old Style", "Times New Roman", serif;
    --sans:ui-sans-serif, -apple-system, "Segoe UI", Inter, Helvetica, sans-serif;
    --mono:ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace;
  }
  * { box-sizing:border-box; }
  body {
    margin:0; padding:0 0 5rem;
    background:radial-gradient(1200px 600px at 15% -10%, #FBFAF7 0%, transparent 60%), var(--bone);
    color:var(--navy); font-family:var(--sans); font-size:15px; line-height:1.45;
    -webkit-font-smoothing:antialiased;
  }
  .wrap { max-width:1080px; margin:0 auto; padding:0 1.5rem; }
  header {
    padding:2.5rem 0 1.2rem; display:flex; align-items:baseline;
    justify-content:space-between; flex-wrap:wrap; gap:1rem;
    border-bottom:1px solid var(--rule);
  }
  .brand { display:flex; align-items:baseline; gap:.85rem; }
  .brand h1 { font-family:var(--serif); font-size:2rem; font-weight:500; margin:0; }
  .brand .sub { font-family:var(--serif); font-style:italic; color:var(--navy-soft); }
  nav a {
    font-family:var(--mono); font-size:.7rem; letter-spacing:.1em;
    text-transform:uppercase; color:var(--navy-soft); text-decoration:none;
    border-bottom:1px solid transparent; padding-bottom:2px;
  }
  nav a:hover { color:var(--navy); border-bottom-color:var(--brass); }
  .idbar {
    display:flex; gap:.6rem; align-items:center; margin-top:1.1rem; flex-wrap:wrap;
  }
  .idbar input {
    flex:1; min-width:280px; font-family:var(--mono); font-size:.85rem;
    background:var(--surface); border:1px solid var(--rule); border-radius:10px;
    padding:.55em .8em; color:var(--navy);
  }
  .idbar button {
    font-family:var(--sans); font-weight:600; font-size:.85rem; border:0;
    border-radius:10px; padding:.55em 1.2em; cursor:pointer;
    color:var(--bone-hi); background:var(--navy); box-shadow:var(--lift);
  }

  .summary {
    margin-top:1.2rem; padding:1rem 1.2rem; border-radius:14px;
    background:var(--bone-hi); box-shadow:var(--lift);
    display:flex; gap:2rem; flex-wrap:wrap; align-items:baseline;
  }
  .summary .big { font-family:var(--serif); font-size:1.5rem; }
  .summary .k {
    font-family:var(--mono); font-size:.64rem; letter-spacing:.1em;
    text-transform:uppercase; color:var(--navy-soft); display:block;
  }
  .summary .v { font-family:var(--mono); font-size:.95rem; }

  /* ── the timeline ────────────────────────────────────────── */
  ol.timeline { list-style:none; margin:1.6rem 0 0; padding:0 0 0 1.6rem;
                border-left:2px solid var(--rule); }
  li.stage { position:relative; padding:0 0 1.5rem 1.1rem; }
  li.stage::before {
    content:""; position:absolute; left:-2.05rem; top:.35rem;
    width:11px; height:11px; border-radius:50%;
    background:var(--navy); border:2px solid var(--bone);
  }
  li.stage.absent::before { background:var(--bone); border-color:var(--navy-soft); }
  li.stage.bad::before { background:var(--crimson); }
  li.stage.good::before { background:var(--sea); }

  .stage .when {
    font-family:var(--mono); font-size:.68rem; color:var(--navy-soft);
    letter-spacing:.04em;
  }
  .stage .title {
    font-family:var(--mono); font-size:.86rem; font-weight:600; margin:.1rem 0 .35rem;
  }
  .stage.absent .title { color:var(--navy-soft); font-weight:500; }
  .stage .body { font-size:.87rem; }
  .stage .note {
    font-family:var(--serif); font-style:italic; color:var(--navy-soft);
    font-size:.85rem; max-width:70ch;
  }
  dl.kv { display:grid; grid-template-columns:auto 1fr; gap:.15rem .9rem; margin:.4rem 0 0; }
  dl.kv dt {
    font-family:var(--mono); font-size:.66rem; letter-spacing:.06em;
    text-transform:uppercase; color:var(--navy-soft); white-space:nowrap;
  }
  dl.kv dd { font-family:var(--mono); font-size:.82rem; margin:0; word-break:break-word; }
  .tag {
    font-family:var(--mono); font-size:.62rem; letter-spacing:.06em;
    text-transform:uppercase; padding:.2em .6em; border-radius:6px;
    background:rgba(20,41,63,.07);
  }
  .tag.divergence { background:rgba(140,58,58,.13); color:var(--crimson); font-weight:700; }
  .tag.agreement { background:rgba(46,107,84,.13); color:var(--sea); }
  .tag.partial { background:rgba(168,131,78,.14); color:var(--brass); }
  .tag.kronos_only { background:rgba(20,41,63,.09); color:var(--navy-mid); }
  .veto { color:var(--crimson); font-style:italic; margin-top:.3rem; max-width:70ch; }

  /* the percentile band */
  .fan { width:100%; height:150px; display:block; margin:.5rem 0 .2rem; }
  .fan .outer { fill:rgba(36,67,95,.10); }
  .fan .inner { fill:rgba(36,67,95,.20); }
  .fan .mid { stroke:var(--navy); stroke-width:2; fill:none; }
  .fan .base { stroke:var(--brass); stroke-width:1; stroke-dasharray:3 3; }
  .fanlabel { font-family:var(--mono); font-size:.66rem; color:var(--navy-soft); }

  .votes { display:flex; gap:.4rem; flex-wrap:wrap; margin:.35rem 0 0; }
  .vote {
    font-family:var(--mono); font-size:.7rem; padding:.25em .6em;
    border-radius:6px; background:rgba(20,41,63,.06);
  }
  .vote b { font-weight:600; }
  .reasoning {
    font-size:.84rem; color:var(--navy-mid); margin-top:.4rem; max-width:74ch;
    white-space:pre-wrap;
  }
  .empty {
    padding:2rem .4rem; color:var(--navy-soft);
    font-family:var(--serif); font-style:italic;
  }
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
    <div class="brand"><h1>DanOS</h1><span class="sub">Trace</span></div>
    <nav>
      <a href="/">Mission Control</a> &nbsp;·&nbsp;
      <a href="/desk">Desk</a> &nbsp;·&nbsp;
      <a href="/console">Consoles</a>
    </nav>
  </header>

  <div class="idbar">
    <input id="tid" placeholder="trace id — from the decisions table, or `danos trace`">
    <button id="go">Open</button>
  </div>

  <div id="out"><div class="empty">Paste a trace id above.</div></div>

  <footer>
    Every stage the system recorded, in the order it happened. A stage with no
    event is drawn as a gap, not skipped — the missing ones are usually why
    you are here.
  </footer>
</div>

<script>
"use strict";
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));

// The chain analysis - which stages are missing, and whether the trace ENDED
// or merely stopped - comes from the server. It is a judgement about the
// system rather than a presentation detail, and in the browser it could only
// be tested by driving a browser. See danos_dashboard.timeline.

function kv(pairs) {
  const rows = pairs.filter(([, v]) => v !== undefined && v !== null && v !== "")
    .map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
  return rows ? `<dl class="kv">${rows}</dl>` : "";
}

function num(v, digits = 4) {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? String(Number(n.toPrecision(digits))) : String(v);
}

// A percentile BAND, not sampled paths. The individual paths are not in the
// event; drawing five invented lines through the percentiles would look like
// the sample and be a fabrication.
function fan(p) {
  const lo = Number(p.low_p05), p10 = Number(p.p10), p50 = Number(p.p50);
  const p90 = Number(p.p90), hi = Number(p.high_p95);
  if (![lo, p10, p50, p90, hi].every(Number.isFinite)) return "";

  const W = 640, H = 150, PAD = 18;
  const top = Math.max(hi, p90, p50), bot = Math.min(lo, p10, p50);
  const span = (top - bot) || Math.max(1e-9, Math.abs(top) * 1e-6);
  const y = (v) => PAD + (1 - (v - bot) / span) * (H - PAD * 2);
  const x0 = PAD, x1 = W - PAD;
  const band = (a, b, cls) =>
    `<path class="${cls}" d="M${x0} ${y(a)} L${x1} ${y(a)} L${x1} ${y(b)} L${x0} ${y(b)} Z"/>`;

  return `<svg class="fan" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none"
       role="img" aria-label="forecast percentile band">
    ${band(hi, lo, "outer")}
    ${band(p90, p10, "inner")}
    <line class="mid" x1="${x0}" y1="${y(p50)}" x2="${x1}" y2="${y(p50)}"/>
  </svg>
  <div class="fanlabel">
    p05 ${esc(num(lo, 8))} · p10 ${esc(num(p10, 8))} · <b>p50 ${esc(num(p50, 8))}</b>
    · p90 ${esc(num(p90, 8))} · p95 ${esc(num(hi, 8))}
    — a percentile band from ${esc(p.sample_count)} sampled paths, not the paths themselves
  </div>`;
}

function renderStage(ev) {
  const p = ev.payload || {};
  switch (ev.event) {
    case "market.snapshot.v1":
      return kv([
        ["bars", p.bar_count], ["timeframe", p.timeframe], ["venue", p.venue],
        ["last close", p.last_close], ["spread bps", num(p.spread_bps, 3)],
        ["realised vol %", num(p.realised_vol_pct, 3)],
        ["snapshot", p.snapshot_id],
      ]);
    case "forecast.kronos.v1":
      return fan(p) + kv([
        ["model", p.model], ["horizon bars", p.horizon_bars],
        ["direction up", p.direction_prob_up === undefined ? null
          : (Number(p.direction_prob_up) * 100).toFixed(0) + "%"],
        ["expected move %", num(p.expected_move_pct, 3)],
        ["dispersion", num(p.dispersion, 4)],
        ["edge score", num(p.edge_score, 4)],
        ["regime", p.regime], ["latency ms", p.latency_ms],
      ]);
    case "debate.verdict.v1": {
      const votes = p.agent_votes || {};
      const chips = Object.entries(votes)
        .map(([k, v]) => `<span class="vote"><b>${esc(k)}</b> ${esc(v)}</span>`).join("");
      return `${chips ? `<div class="votes">${chips}</div>` : ""}
        ${p.transcript_ref ? `<div class="reasoning">${esc(p.transcript_ref)}</div>` : ""}
        ${kv([
          ["stance", p.stance || "abstained"],
          ["confidence", num(p.confidence, 3)],
          ["model", p.model],
          ["tokens", p.tokens_in === undefined ? null : `${p.tokens_in} in / ${p.tokens_out} out`],
        ])}`;
    }
    case "consensus.score.v1": {
      const outcome = String(p.outcome || "").toLowerCase();
      return `<span class="tag ${esc(outcome)}">${esc(outcome || "?")}</span>
        ${p.veto_reason ? `<div class="veto">${esc(p.veto_reason)}</div>` : ""}
        ${kv([
          ["action", p.action || "—"],
          ["confidence", num(p.confidence, 3)],
          ["size ×", num(p.size_multiplier, 3)],
          ["kronos up", p.kronos_direction_prob_up === undefined ? null
            : (Number(p.kronos_direction_prob_up) * 100).toFixed(0) + "%"],
          ["narrative conf", num(p.narrative_confidence, 3)],
          ["stop", p.suggested_stop], ["target", p.suggested_target],
        ])}`;
    }
    case "order.intent.v1":
    case "order.validated.v1": {
      const i = p.intent || p;
      return kv([
        ["side", i.side], ["volume", i.volume], ["type", i.order_type],
        ["stop", i.stop_loss], ["target", i.take_profit], ["mode", i.mode],
        ["mandate v", p.mandate_version],
        ["checks", (p.checks_passed || []).join(", ")],
      ]);
    }
    case "order.rejected.v1":
      return `<span class="tag divergence">${esc(p.reason)}</span>
        <div class="veto">${esc(p.detail || "")}</div>
        ${kv([["mandate v", p.mandate_version]])}`;
    case "fill.v1":
      return kv([
        ["side", p.side], ["volume", p.volume],
        ["fill", p.fill_price], ["expected", p.expected_price],
        ["slippage bps", num(p.slippage_bps, 3)], ["fee", p.fee],
        ["broker order", p.broker_order_id], ["mode", p.mode],
      ]);
    case "market.stale.v1":
      return `<div class="veto">${esc(p.reason || "no forecast produced")}</div>
        ${kv([["consecutive failures", p.consecutive_failures]])}`;
    default:
      return `<pre style="font-size:.72rem">${esc(JSON.stringify(p, null, 2))}</pre>`;
  }
}

function classFor(event) {
  if (event === "fill.v1" || event === "order.validated.v1") return "good";
  if (event === "order.rejected.v1" || event === "market.stale.v1") return "bad";
  return "";
}

function render(traceId, payload) {
  const events = payload.events || [];
  if (!events.length) {
    $("out").innerHTML = `<div class="empty">
      No events for <span style="font-family:var(--mono)">${esc(traceId)}</span>.
      Trace ids are per SYMBOL per tick — copy one from the decisions table on
      Mission Control.</div>`;
    return;
  }

  const first = new Date(events[0].ts);
  const last = new Date(events[events.length - 1].ts);
  const symbol = (events.find((e) => e.payload && e.payload.symbol) || {}).payload?.symbol || "?";
  let html = `<div class="summary">
    <div><span class="big">${esc(symbol)}</span></div>
    <div><span class="k">events</span><span class="v">${events.length}</span></div>
    <div><span class="k">elapsed</span><span class="v">${
      ((last - first) / 1000).toFixed(1)}s</span></div>
    <div><span class="k">started</span><span class="v">${esc(first.toLocaleString())}</span></div>
    <div><span class="k">trace</span><span class="v">${esc(traceId)}</span></div>
  </div><ol class="timeline">`;

  let previous = null;

  for (const ev of events) {
    const when = previous === null
      ? new Date(ev.ts).toLocaleTimeString()
      : "+" + ((new Date(ev.ts) - previous) / 1000).toFixed(1) + "s";
    previous = new Date(ev.ts);
    html += `<li class="stage ${classFor(ev.event)}">
      <div class="when">${esc(when)} · ${esc(ev.producer)}</div>
      <div class="title">${esc(ev.event)}</div>
      <div class="body">${renderStage(ev)}</div>
    </li>`;
  }

  // THE GAPS, as the server computed them. Empty after a terminal event: a
  // chain that ended at a rejection is complete, and listing what "would"
  // have followed would invent a failure.
  for (const gap of (payload.missing || [])) {
    html += `<li class="stage absent">
      <div class="when">—</div>
      <div class="title">${esc(gap.label)} · not recorded</div>
      <div class="note">${esc(gap.event)} — ${esc(gap.why)}</div>
    </li>`;
  }

  html += "</ol>";
  $("out").innerHTML = html;
}

async function open_(traceId) {
  if (!traceId) return;
  history.replaceState(null, "", "/trace/" + encodeURIComponent(traceId));
  $("out").innerHTML = '<div class="empty">Loading…</div>';
  try {
    const resp = await fetch("/api/trace/" + encodeURIComponent(traceId),
                             { headers: { Accept: "application/json" } });
    if (resp.status === 401 || resp.status === 403) { location.href = "/login"; return; }
    if (resp.status === 404) { render(traceId, { events: [] }); return; }
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    render(traceId, await resp.json());
  } catch (err) {
    $("out").innerHTML = `<div class="empty">Could not load: ${esc(err.message)}</div>`;
  }
}

$("go").addEventListener("click", () => open_($("tid").value.trim()));
$("tid").addEventListener("keydown", (e) => {
  if (e.key === "Enter") open_($("tid").value.trim());
});

// /trace/<id> deep-links straight in, which is what a runbook or an incident
// note pastes.
const fromPath = decodeURIComponent(location.pathname.replace(/^\\/trace\\/?/, ""));
if (fromPath) { $("tid").value = fromPath; open_(fromPath); }
</script>
</body>
</html>
"""


def render_trace_page() -> str:
    return _PAGE
