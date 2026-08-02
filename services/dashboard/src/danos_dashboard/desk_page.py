"""The desk view: what the account did, and what it cost to do it.

Mission Control answers "is the system running?". This page answers "is it
working?", which is a different question and mostly a different set of numbers.

THREE THINGS THIS PAGE REFUSES TO DRAW:

  A P&L IT CANNOT SUPPORT. Fewer than two equity samples means no claim about
  the account, so the figure renders as an em dash with the reason beside it.
  A confident 0.00 on a desk that has never reported is the single most
  misleading thing this page could show.

  A CURVE THROUGH ONE POINT. One sample is a dot, not a trend. Drawing a flat
  line between a point and itself invents a period of calm that was never
  observed.

  MEAN-ABSOLUTE SLIPPAGE. Averaging |slippage| turns a venue that consistently
  fills you 2bps worse into the same number as one that is symmetric noise.
  The signed mean is the one that says which is happening.

Self-contained: no build step, no CDN, and the equity curve is an inline SVG
path computed in the page. A chart library would be the only third-party code
in DanOS and would break the day its URL changed.
"""

from __future__ import annotations

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DanOS · Desk</title>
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
    margin: 0; padding: 0 0 4rem;
    background:
      radial-gradient(1200px 600px at 15% -10%, #FBFAF7 0%, transparent 60%),
      var(--bone);
    color: var(--navy);
    font-family: var(--sans);
    -webkit-font-smoothing: antialiased;
    font-size: 15px; line-height: 1.5;
  }

  .wrap { max-width: 1220px; margin: 0 auto; padding: 0 1.5rem; }

  header {
    padding: 2.75rem 0 1.5rem;
    display: flex; align-items: baseline; justify-content: space-between;
    flex-wrap: wrap; gap: 1rem;
    border-bottom: 1px solid var(--rule);
  }
  .brand { display: flex; align-items: baseline; gap: .85rem; }
  .brand h1 {
    font-family: var(--serif); font-size: 2rem; font-weight: 500;
    letter-spacing: -.015em; margin: 0;
  }
  .brand .sub { font-family: var(--serif); font-style: italic; color: var(--navy-soft); }
  .tools { display: flex; align-items: center; gap: 1rem; flex-wrap: wrap; }
  .stamp {
    font-family: var(--mono); font-size: .74rem; letter-spacing: .06em;
    text-transform: uppercase; color: var(--navy-soft);
  }
  nav a {
    font-family: var(--mono); font-size: .7rem; letter-spacing: .1em;
    text-transform: uppercase; color: var(--navy-soft); text-decoration: none;
    border-bottom: 1px solid transparent; padding-bottom: 2px;
  }
  nav a:hover, nav a[aria-current] { color: var(--navy); border-bottom-color: var(--brass); }

  select {
    font-family: var(--mono); font-size: .7rem; letter-spacing: .06em;
    text-transform: uppercase; color: var(--navy);
    background: var(--bone-hi); border: 1px solid var(--rule);
    border-radius: 999px; padding: .35em .9em; cursor: pointer;
  }

  .banner {
    margin: 1.5rem 0 0; padding: 1.35rem 1.5rem;
    border-radius: 16px; border-left: 5px solid var(--crimson);
    background: rgba(247,245,241,.72);
    backdrop-filter: blur(14px) saturate(115%);
    -webkit-backdrop-filter: blur(14px) saturate(115%);
    box-shadow: var(--lift);
  }
  .banner.hide { display: none; }
  .banner h2 { font-family: var(--serif); font-size: 1.15rem; margin: 0 0 .3rem; }
  .banner p { margin: 0; color: var(--navy-mid); max-width: 68ch; }

  .grid {
    display: grid; gap: 1.15rem; margin-top: 1.5rem;
    grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
  }
  .panel {
    background: linear-gradient(145deg, var(--bone-hi), var(--surface));
    border-radius: 18px; box-shadow: var(--lift);
    padding: 1.35rem 1.4rem 1.5rem; min-width: 0;
  }
  .panel.wide { grid-column: 1 / -1; }
  .panel > h3 {
    font-family: var(--mono); font-size: .7rem; font-weight: 600;
    letter-spacing: .14em; text-transform: uppercase; color: var(--navy-soft);
    margin: 0 0 1rem; padding-bottom: .7rem; border-bottom: 1px solid var(--rule);
    display: flex; align-items: center; justify-content: space-between; gap: .75rem;
  }

  .pill {
    font-family: var(--mono); font-size: .62rem; letter-spacing: .1em;
    text-transform: uppercase; padding: .28em .7em; border-radius: 999px;
    border: 1px solid currentColor; white-space: nowrap;
  }
  .pill.live   { color: var(--sea);     opacity: .75; }
  .pill.stale  { color: var(--brass);   background: rgba(168,131,78,.10); font-weight: 700; }
  .pill.absent { color: var(--crimson); background: rgba(140,58,58,.10);  font-weight: 700; }

  .figure {
    font-family: var(--mono); font-size: 2.1rem; font-weight: 500;
    letter-spacing: -.02em; margin: .1rem 0;
  }
  .figure.up   { color: var(--sea); }
  .figure.down { color: var(--crimson); }
  /* An unknown figure must not look like a small one. */
  .figure.unknown { color: var(--navy-soft); }
  .note {
    font-size: .78rem; color: var(--navy-soft); font-family: var(--serif);
    font-style: italic; margin-top: .35rem; display: block;
  }
  .label { font-size: .78rem; color: var(--navy-soft);
           text-transform: uppercase; letter-spacing: .07em; }

  .chart { width: 100%; height: 240px; display: block; }
  .chart .line { fill: none; stroke: var(--navy-mid); stroke-width: 2;
                 stroke-linejoin: round; stroke-linecap: round; }
  .chart .area { fill: rgba(36,67,95,.10); stroke: none; }
  .chart .axis { stroke: var(--rule); stroke-width: 1; }
  .chart .dot  { fill: var(--brass); }
  .axis-label {
    font-family: var(--mono); font-size: .68rem; color: var(--navy-soft);
    letter-spacing: .04em;
  }

  .scroll { overflow-x: auto; margin: 0 -.4rem; padding: 0 .4rem; }
  table { width: 100%; border-collapse: collapse; font-size: .85rem; min-width: 700px; }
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
  .tag.buy  { background: rgba(46,107,84,.13); color: var(--sea); }
  .tag.sell { background: rgba(140,58,58,.13); color: var(--crimson); }
  .adverse { color: var(--crimson); font-weight: 600; }

  .empty {
    padding: 1.6rem .4rem; color: var(--navy-soft);
    font-family: var(--serif); font-style: italic; font-size: .95rem;
  }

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
      <span class="sub">Desk</span>
    </div>
    <div class="tools">
      <nav>
        <a href="/">Mission Control</a>
        &nbsp;·&nbsp;
        <a href="/desk" aria-current="page">Desk</a>
        &nbsp;·&nbsp;
        <a href="/console">Consoles</a>
        &nbsp;·&nbsp;
        <a href="/trace">Trace</a>
      </nav>
      <select id="window" aria-label="Time window">
        <option value="24">24 hours</option>
        <option value="72">3 days</option>
        <option value="168">7 days</option>
        <option value="720">30 days</option>
      </select>
      <span class="stamp" id="stamp">connecting…</span>
    </div>
  </header>

  <div class="banner" id="banner">
    <h2 id="banner-title">Nothing to show yet</h2>
    <p id="banner-body">No equity samples and no fills in this window.</p>
  </div>

  <div class="grid">
    <section class="panel">
      <h3>Profit &amp; loss</h3>
      <div class="figure unknown" id="pnl">—</div>
      <span class="label">balance change over window</span>
      <span class="note" id="pnl-note"></span>
    </section>

    <section class="panel">
      <h3>Max drawdown</h3>
      <div class="figure unknown" id="dd">—</div>
      <span class="label">peak to trough, in window</span>
    </section>

    <section class="panel">
      <h3>Costs</h3>
      <div class="figure unknown" id="fees">—</div>
      <span class="label">commission &amp; swap</span>
      <span class="note" id="slip-note"></span>
    </section>

    <section class="panel">
      <h3>Open positions <span class="pill absent" id="pos-pill">absent</span></h3>
      <div class="figure unknown" id="pos">—</div>
      <span class="label" id="pos-label">desk has not reported</span>
    </section>

    <section class="panel wide">
      <h3>Equity <span class="stamp" id="eq-range"></span></h3>
      <div id="chart-holder"><div class="empty">No equity samples in this window.</div></div>
    </section>

    <section class="panel wide">
      <h3>Fills <span class="stamp" id="fill-count"></span></h3>
      <div class="scroll" id="fills-holder">
        <div class="empty">No fills in this window.</div>
      </div>
    </section>
  </div>

  <footer>
    <span>Read-only. This pane cannot place, modify, or cancel an order.</span>
    <span id="foot-note"></span>
  </footer>
</div>

<script>
"use strict";

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const money = (v) => {
  const n = Number(v);
  return (n < 0 ? "-" : "") + "$" + Math.abs(n).toLocaleString(undefined,
    { minimumFractionDigits: 2, maximumFractionDigits: 2 });
};
const signed = (v) => (Number(v) > 0 ? "+" : "") + money(v);

function since(iso) {
  if (!iso) return "never";
  const s = Math.max(0, (Date.now() - Date.parse(iso)) / 1000);
  if (s < 90) return Math.round(s) + "s ago";
  if (s < 5400) return Math.round(s / 60) + "m ago";
  if (s < 172800) return Math.round(s / 3600) + "h ago";
  return Math.round(s / 86400) + "d ago";
}

// An empty series returns null so the caller renders the empty state. It must
// never return a zero-height chart, which looks like a flat, quiet account.
function curve(points) {
  if (points.length < 2) return null;

  const W = 1000, H = 240, PAD = 34;
  const xs = points.map((p) => Date.parse(p.ts));
  const ys = points.map((p) => Number(p.equity));
  const x0 = Math.min(...xs), x1 = Math.max(...xs);
  const y0 = Math.min(...ys), y1 = Math.max(...ys);
  // A perfectly flat series has zero range; padding it keeps the line in the
  // middle of the box instead of dividing by zero.
  const span = (y1 - y0) || Math.max(1, Math.abs(y1) * 0.001);
  const sx = (x) => PAD + ((x - x0) / ((x1 - x0) || 1)) * (W - PAD * 2);
  const sy = (y) => H - PAD - ((y - y0) / span) * (H - PAD * 2);

  const d = points.map((p, i) =>
    (i ? "L" : "M") + sx(Date.parse(p.ts)).toFixed(1) + " " + sy(Number(p.equity)).toFixed(1)
  ).join(" ");
  const area = d + " L" + sx(x1).toFixed(1) + " " + (H - PAD) +
               " L" + sx(x0).toFixed(1) + " " + (H - PAD) + " Z";
  const last = points[points.length - 1];

  // The axis labels are HTML, not <text> inside the SVG. preserveAspectRatio
  // is "none" so the curve fills whatever width it gets, and that same
  // non-uniform scale squashes SVG text to an illegible ~3px wide on a phone.
  return `<div class="axis-label">${esc(money(y1))}</div>
  <svg class="chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none"
       role="img" aria-label="Equity over the selected window">
    <line class="axis" x1="${PAD}" y1="${H - PAD}" x2="${W - PAD}" y2="${H - PAD}"/>
    <path class="area" d="${area}"/>
    <path class="line" d="${d}"/>
    <circle class="dot" r="4"
            cx="${sx(Date.parse(last.ts)).toFixed(1)}"
            cy="${sy(Number(last.equity)).toFixed(1)}"/>
  </svg>
  <div class="axis-label">${esc(money(y0))}</div>`;
}

function fillsTable(fills) {
  if (!fills.length) return '<div class="empty">No fills in this window.</div>';
  const rows = fills.map((f) => {
    // Positive slippage is money lost to the venue. Only that direction is
    // called out - marking favourable fills red too would train the eye to
    // ignore the colour.
    const adverse = Number(f.slippage_bps) > 0 ? " adverse" : "";
    const side = String(f.side || "").toLowerCase();
    return `<tr>
      <td class="num">${esc(new Date(f.ts).toLocaleString())}</td>
      <td>${esc(f.symbol)}</td>
      <td><span class="tag ${side === "buy" ? "buy" : "sell"}">${esc(f.side)}</span></td>
      <td class="num">${esc(f.volume)}</td>
      <td class="num">${esc(f.fill_price)}</td>
      <td class="num">${esc(f.expected_price)}</td>
      <td class="num${adverse}">${Number(f.slippage_bps).toFixed(1)}</td>
      <td class="num">${esc(money(f.fee))}</td>
      <td><span class="tag">${esc(f.mode)}</span></td>
    </tr>`;
  }).join("");
  return `<table>
    <thead><tr>
      <th>When</th><th>Symbol</th><th>Side</th><th>Volume</th>
      <th>Fill</th><th>Expected</th><th>Slip bps</th><th>Fee</th><th>Mode</th>
    </tr></thead>
    <tbody>${rows}</tbody>
  </table>`;
}

function render(d) {
  $("stamp").textContent = "as of " + new Date().toLocaleTimeString();

  const empty = !d.any_data;
  $("banner").classList.toggle("hide", !empty);

  // P&L. null is not zero and must not render as one.
  const pnl = $("pnl");
  if (d.pnl === null || d.pnl === undefined) {
    pnl.textContent = "—";
    pnl.className = "figure unknown";
    $("pnl-note").textContent =
      d.equity_points === 1
        ? "one equity sample: a starting point, not yet a change"
        : "no equity samples in this window";
  } else {
    const n = Number(d.pnl);
    pnl.textContent = signed(n);
    pnl.className = "figure " + (n > 0 ? "up" : n < 0 ? "down" : "unknown");
    $("pnl-note").textContent = d.equity_points + " equity samples";
  }

  const dd = $("dd");
  if (d.max_drawdown_pct === null || d.max_drawdown_pct === undefined) {
    dd.textContent = "—"; dd.className = "figure unknown";
  } else {
    dd.textContent = Number(d.max_drawdown_pct).toFixed(2) + "%";
    dd.className = "figure " + (Number(d.max_drawdown_pct) > 0 ? "down" : "unknown");
  }

  $("fees").textContent = d.fills.length ? money(d.fees) : "—";
  $("fees").className = "figure " + (d.fills.length ? "" : "unknown");
  $("slip-note").textContent = d.fills.length
    ? `slippage bias ${Number(d.slippage_bias_bps).toFixed(1)} bps · ` +
      `worst ${Number(d.worst_slippage_bps).toFixed(1)} bps`
    : "no fills to measure";

  // Open positions: the count and its provenance travel together.
  const pos = $("pos"), pill = $("pos-pill");
  pill.textContent = d.open_positions.status;
  pill.className = "pill " + d.open_positions.status;
  if (d.open_positions.value === null || d.open_positions.value === undefined) {
    pos.textContent = "—"; pos.className = "figure unknown";
    $("pos-label").textContent = "desk has not reported";
  } else {
    pos.textContent = d.open_positions.value;
    pos.className = "figure" + (d.open_positions.status === "live" ? "" : " unknown");
    $("pos-label").textContent = "as of " + since(d.open_positions.observed_at);
  }

  const chart = curve(d.equity_curve);
  $("chart-holder").innerHTML =
    chart || '<div class="empty">Not enough equity samples to draw a curve.</div>';
  $("eq-range").textContent = d.equity_curve.length
    ? d.equity_curve.length + " samples · last " + since(d.equity_curve.at(-1).ts)
    : "";

  $("fills-holder").innerHTML = fillsTable(d.fills);
  $("fill-count").textContent = d.fills.length ? d.fills.length + " in window" : "";
  $("foot-note").textContent = "window: last " + d.window_hours + "h";
}

async function poll() {
  try {
    const resp = await fetch("/api/desk?hours=" + encodeURIComponent($("window").value),
                             { headers: { Accept: "application/json" } });
    if (resp.status === 401 || resp.status === 403) { location.href = "/login"; return; }
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    render(await resp.json());
  } catch (err) {
    // The stamp goes stale rather than the page going blank: an operator must
    // be able to tell "the feed stopped" from "the desk is flat".
    $("stamp").textContent = "feed unreachable · " + esc(err.message);
  }
}

$("window").addEventListener("change", poll);
poll();
setInterval(poll, 20000);
</script>
</body>
</html>
"""


def render_desk_page() -> str:
    return _PAGE
