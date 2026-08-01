"""The admin page: four buttons, and the reasons three of them might not work.

WHAT THE PAGE IS NOT ALLOWED TO DO:

  It does not decide whether a promotion is warranted. The desk publishes its
  own assessment and this page renders it. If the web tier had a second copy of
  the gate logic, an operator could authorise a promotion against one reading
  of the evidence and have it applied against another.

  It does not report success on a filed command. Every button files a REQUEST;
  the runner applies it and writes back what happened. A form that flashed
  "killed!" on a successful INSERT would be reporting that the database
  accepted a row, which is not the same claim at all.

  It does not tick the acknowledgement box on the operator's behalf. The desk
  says which acknowledgements a step requires; the checkbox the human ticks is
  what travels with the command. Pre-filling it from the assessment would make
  the deliberate-confirmation step something the code performs for them.

The KILL button is styled as the loudest thing on the page and sits at the top,
because the moment you need it is not the moment to go looking.
"""

from __future__ import annotations

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DanOS · Admin</title>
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
    color: var(--navy); font-family: var(--sans);
    -webkit-font-smoothing: antialiased; font-size: 15px; line-height: 1.5;
  }
  .wrap { max-width: 980px; margin: 0 auto; padding: 0 1.5rem; }
  header {
    padding: 2.75rem 0 1.5rem; display: flex; align-items: baseline;
    justify-content: space-between; flex-wrap: wrap; gap: 1rem;
    border-bottom: 1px solid var(--rule);
  }
  .brand { display: flex; align-items: baseline; gap: .85rem; }
  .brand h1 { font-family: var(--serif); font-size: 2rem; font-weight: 500; margin: 0; }
  .brand .sub { font-family: var(--serif); font-style: italic; color: var(--navy-soft); }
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

  .panel {
    background: linear-gradient(145deg, var(--bone-hi), var(--surface));
    border-radius: 18px; box-shadow: var(--lift);
    padding: 1.35rem 1.4rem 1.5rem; margin-top: 1.15rem;
  }
  .panel > h3 {
    font-family: var(--mono); font-size: .7rem; font-weight: 600;
    letter-spacing: .14em; text-transform: uppercase; color: var(--navy-soft);
    margin: 0 0 1rem; padding-bottom: .7rem; border-bottom: 1px solid var(--rule);
    display: flex; align-items: center; justify-content: space-between; gap: .75rem;
  }
  .panel.danger { border-left: 5px solid var(--crimson); }

  .figure { font-family: var(--mono); font-size: 1.9rem; margin: .1rem 0; }
  .figure.unknown { color: var(--navy-soft); }
  .label { font-size: .78rem; color: var(--navy-soft);
           text-transform: uppercase; letter-spacing: .07em; }
  .note { font-size: .82rem; color: var(--navy-soft); font-family: var(--serif);
          font-style: italic; display: block; margin-top: .4rem; max-width: 66ch; }

  .pill {
    font-family: var(--mono); font-size: .62rem; letter-spacing: .1em;
    text-transform: uppercase; padding: .28em .7em; border-radius: 999px;
    border: 1px solid currentColor; white-space: nowrap;
  }
  .pill.ok      { color: var(--sea); }
  .pill.warn    { color: var(--brass);   background: rgba(168,131,78,.10); font-weight: 700; }
  .pill.bad     { color: var(--crimson); background: rgba(140,58,58,.10);  font-weight: 700; }

  label.field { display: block; margin: .8rem 0 .2rem; }
  label.field span { font-size: .78rem; color: var(--navy-soft);
                     text-transform: uppercase; letter-spacing: .07em; }
  input[type=text] {
    width: 100%; font-family: var(--sans); font-size: .95rem; color: var(--navy);
    background: var(--surface); border: 1px solid var(--rule); border-radius: 12px;
    padding: .7em .9em; box-shadow: var(--press);
  }
  .ack {
    display: flex; gap: .6rem; align-items: flex-start; margin: .9rem 0;
    padding: .8rem .9rem; border-radius: 12px;
    background: rgba(140,58,58,.07); border: 1px solid rgba(140,58,58,.25);
  }
  .ack label { font-size: .88rem; color: var(--navy-mid); }

  button {
    font-family: var(--sans); font-weight: 600; font-size: .95rem;
    border: 0; border-radius: 12px; padding: .75em 1.4em; cursor: pointer;
    color: var(--bone-hi); background: var(--navy); box-shadow: var(--lift);
    margin-top: .9rem;
  }
  button.kill  { background: var(--crimson); width: 100%; font-size: 1.05rem; }
  button.quiet { background: var(--navy-soft); }
  /* A dimmed navy button is indistinguishable from the quiet ENABLED one
     beside it, so disabled is a different SHAPE, not a different opacity:
     hollow, dashed, and struck through. On this page in particular, "I
     thought I had pressed promote" is not an acceptable failure. */
  button:disabled {
    background: transparent; color: var(--navy-soft);
    border: 1px dashed rgba(20,41,63,.35);
    text-decoration: line-through; cursor: not-allowed; box-shadow: none;
  }

  ul.unmet { margin: .6rem 0 0; padding-left: 1.1rem; }
  ul.unmet li { font-size: .88rem; color: var(--crimson); margin: .25rem 0; }

  .scroll { overflow-x: auto; margin: 0 -.4rem; padding: 0 .4rem; }
  table { width: 100%; border-collapse: collapse; font-size: .85rem; min-width: 640px; }
  th {
    text-align: left; font-family: var(--mono); font-weight: 600; font-size: .64rem;
    letter-spacing: .1em; text-transform: uppercase; color: var(--navy-soft);
    padding: .5rem .6rem; border-bottom: 1px solid var(--rule);
  }
  td { padding: .6rem; border-bottom: 1px solid rgba(20,41,63,.05); vertical-align: top; }
  .tag {
    font-family: var(--mono); font-size: .64rem; letter-spacing: .06em;
    text-transform: uppercase; padding: .22em .6em; border-radius: 6px;
    background: rgba(20,41,63,.07);
  }
  .tag.done    { background: rgba(46,107,84,.13);  color: var(--sea); }
  .tag.refused { background: rgba(140,58,58,.13);  color: var(--crimson); }
  .tag.pending { background: rgba(168,131,78,.14); color: var(--brass); }
  .empty { padding: 1.4rem .4rem; color: var(--navy-soft);
           font-family: var(--serif); font-style: italic; }
  footer {
    margin-top: 2rem; padding-top: 1.2rem; border-top: 1px solid var(--rule);
    font-size: .78rem; color: var(--navy-soft);
  }
  @media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand"><h1>DanOS</h1><span class="sub">Admin</span></div>
    <div style="display:flex;gap:1rem;align-items:center;flex-wrap:wrap">
      <nav><a href="/">Vault</a> &nbsp;·&nbsp; <a href="/admin" aria-current="page">Admin</a></nav>
      <span class="stamp" id="stamp">connecting…</span>
    </div>
  </header>

  <section class="panel danger">
    <h3>Kill switch <span class="pill" id="kill-pill">—</span></h3>
    <p class="note" id="kill-note">
      Flattens every position, drops to shadow, and stays down until a human
      re-arms it. There is no automatic recovery: a system that un-kills itself
      has a kill switch that does not mean anything.
    </p>
    <label class="field"><span>Reason</span>
      <input type="text" id="kill-reason" placeholder="what is wrong"></label>
    <button class="kill" id="kill-btn">Kill the desk</button>
    <button class="quiet" id="rearm-btn">Re-arm</button>
  </section>

  <section class="panel">
    <h3>Mode <span class="pill" id="mode-pill">—</span></h3>
    <div class="figure unknown" id="mode">—</div>
    <span class="label">current execution mode</span>
    <p class="note" id="summary">Waiting for the desk to publish an assessment.</p>
    <ul class="unmet" id="unmet"></ul>

    <div id="ack-holder"></div>

    <label class="field"><span>Reason</span>
      <input type="text" id="mode-reason" placeholder="why now"></label>
    <button id="promote-btn" disabled>Promote</button>
    <button class="quiet" id="demote-btn">Demote one step</button>
  </section>

  <section class="panel">
    <h3>Who</h3>
    <label class="field"><span>Your name</span>
      <input type="text" id="who" placeholder="recorded against every command"></label>
    <span class="note">
      Recorded, not verified - DanOS has one operator password, not accounts.
      It is written to the command log and, for a promotion, to the mode
      transition the database refuses to store without it.
    </span>
  </section>

  <section class="panel">
    <h3>Command log</h3>
    <div class="scroll" id="log"><div class="empty">Nothing has been requested.</div></div>
  </section>

  <footer>
    Every button files a REQUEST. The desk applies it, re-checks anything that
    moves toward risk, and writes back what happened — including "refused".
  </footer>
</div>

<script>
"use strict";
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

let state = null;

function render(d) {
  state = d;
  $("stamp").textContent = "as of " + new Date().toLocaleTimeString();
  const a = d.assessment;

  if (!a) {
    // NOT "shadow, not ready". A desk that has never published and one that
    // published bad news are different situations and must not read alike.
    $("mode-pill").textContent = "no report";
    $("mode-pill").className = "pill bad";
    $("kill-pill").textContent = "unknown";
    $("kill-pill").className = "pill bad";
    $("summary").textContent =
      "The desk has never published an assessment. Kill and demote still work — " +
      "they are applied on arrival and need no evidence.";
    $("promote-btn").disabled = true;
    renderLog(d.commands);
    return;
  }

  $("mode").textContent = a.mode;
  $("mode").className = "figure";
  $("mode-pill").textContent = a.ready ? "ready for review" : "not ready";
  $("mode-pill").className = "pill " + (a.ready ? "ok" : "warn");
  $("kill-pill").textContent = a.killed ? "KILLED" : "armed";
  $("kill-pill").className = "pill " + (a.killed ? "bad" : "ok");
  $("summary").textContent = a.summary;

  $("unmet").innerHTML = (a.unmet || []).map((u) => `<li>${esc(u)}</li>`).join("");

  // The checkboxes come from the DESK's list. The page does not know which
  // acknowledgements exist and must not invent one.
  $("ack-holder").innerHTML = (a.acks || []).map((k) => `
    <div class="ack">
      <input type="checkbox" id="ack-${esc(k)}" data-ack="${esc(k)}">
      <label for="ack-${esc(k)}">${esc(ackText(k))}</label>
    </div>`).join("");
  for (const box of document.querySelectorAll("[data-ack]")) {
    box.addEventListener("change", refreshPromote);
  }
  refreshPromote();
  renderLog(d.commands);
}

function ackText(key) {
  if (key === "crossing_into_real_money") {
    return "I understand this moves the desk from simulated to REAL CAPITAL. " +
           "Losses from here are actual money.";
  }
  return key;
}

function ticked() {
  return [...document.querySelectorAll("[data-ack]")].filter((b) => b.checked)
    .map((b) => b.dataset.ack);
}

function refreshPromote() {
  const a = state && state.assessment;
  const need = (a && a.acks) || [];
  const have = ticked();
  const allTicked = need.every((k) => have.includes(k));
  $("promote-btn").disabled = !a || !a.ready || a.killed || !allTicked;
  $("promote-btn").textContent = a && a.to_mode ? "Promote to " + a.to_mode : "Promote";
}

function renderLog(rows) {
  if (!rows || !rows.length) {
    $("log").innerHTML = '<div class="empty">Nothing has been requested.</div>';
    return;
  }
  $("log").innerHTML = `<table><thead><tr>
    <th>When</th><th>Action</th><th>Who</th><th>Status</th><th>Outcome</th>
  </tr></thead><tbody>` + rows.map((r) => {
    const cls = r.status === "done" ? "done"
              : r.status === "refused" ? "refused" : "pending";
    return `<tr>
      <td>${esc(new Date(r.requested_at).toLocaleString())}</td>
      <td><span class="tag">${esc(r.action)}${
            r.target_mode ? " → " + esc(r.target_mode) : ""}</span></td>
      <td>${esc(r.requested_by)}</td>
      <td><span class="tag ${cls}">${esc(r.status)}</span></td>
      <td>${esc(r.detail || "—")}</td>
    </tr>`;
  }).join("") + "</tbody></table>";
}

async function send(action, reasonId, extra) {
  const who = $("who").value.trim();
  const reason = $(reasonId).value.trim();
  if (!who) { alert("Put your name in. It is recorded against the command."); return; }
  if (!reason) { alert("Give a reason. It is the only thing the log can explain."); return; }

  const body = Object.assign({ action, requested_by: who, reason }, extra || {});
  const resp = await fetch("/api/control", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (resp.status === 401 || resp.status === 403) { location.href = "/login"; return; }
  const out = await resp.json().catch(() => ({}));
  if (!resp.ok) { alert("Refused: " + (out.detail || resp.status)); return; }
  // "Filed", not "done". The runner has not seen it yet.
  $(reasonId).value = "";
  $("stamp").textContent = "command #" + out.id + " filed — watch the log";
  poll();
}

$("kill-btn").addEventListener("click", () => {
  if (!confirm("Flatten every position and drop to shadow?")) return;
  send("kill", "kill-reason");
});
$("rearm-btn").addEventListener("click", () => send("rearm", "kill-reason"));
$("demote-btn").addEventListener("click", () => send("demote", "mode-reason"));
$("promote-btn").addEventListener("click", () => {
  const a = state && state.assessment;
  if (!a || !a.to_mode) return;
  send("promote", "mode-reason", { target_mode: a.to_mode, acknowledged: ticked() });
});

async function poll() {
  try {
    const resp = await fetch("/api/control", { headers: { Accept: "application/json" } });
    if (resp.status === 401 || resp.status === 403) { location.href = "/login"; return; }
    render(await resp.json());
  } catch (err) {
    $("stamp").textContent = "feed unreachable · " + esc(err.message);
  }
}
poll();
setInterval(poll, 10000);
</script>
</body>
</html>
"""


def render_admin_page() -> str:
    return _PAGE
