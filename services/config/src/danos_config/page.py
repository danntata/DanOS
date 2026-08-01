"""The vault page: one pane for every key the system needs.

WRITE-ONLY BY CONSTRUCTION. There is no reveal endpoint on the service, so
`/keys` returns a fingerprint and a status and never a value. This page cannot
display a secret because nothing can hand it one - not a permission check that
could be misconfigured, an API that does not have the data.

The consequence is deliberate and worth stating on the page itself: a key can
be REPLACED but never read back. If you lose an API key, you rotate it at the
provider. DanOS is not your password manager.

WHAT MAKES THIS MORE THAN A FORM: every key carries `dormant_capability` - the
sentence describing what the system CANNOT DO while it is unset. A vault page
that lists empty fields tells you nothing about whether the system works. One
that says "without this the divergence rule has only one epistemology and the
mandate refuses the trade" tells you exactly what you are choosing.

Same design language as Mission Control: bone ground, navy ink, one brass
accent, neumorphic with a touch of glass. Self-contained, no CDN, no build.
"""

from __future__ import annotations

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DanOS · Vault</title>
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
    margin: 0; padding: 0 0 5rem;
    background: radial-gradient(1200px 600px at 15% -10%, #FBFAF7 0%, transparent 60%), var(--bone);
    color: var(--navy); font-family: var(--sans); font-size: 15px; line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }
  .wrap { max-width: 1000px; margin: 0 auto; padding: 0 1.5rem; }

  header {
    padding: 2.75rem 0 1.5rem; border-bottom: 1px solid var(--rule);
    display: flex; align-items: baseline; justify-content: space-between;
    flex-wrap: wrap; gap: 1rem;
  }
  .brand { display: flex; align-items: baseline; gap: .85rem; }
  .brand h1 { font-family: var(--serif); font-size: 2rem; font-weight: 500; margin: 0; }
  .brand .sub { font-family: var(--serif); font-style: italic; color: var(--navy-soft); }
  .tools { display: flex; align-items: center; gap: 1rem; flex-wrap: wrap; }
  nav a {
    font-family: var(--mono); font-size: .7rem; letter-spacing: .1em;
    text-transform: uppercase; color: var(--navy-soft); text-decoration: none;
    border-bottom: 1px solid transparent; padding-bottom: 2px;
  }
  nav a:hover, nav a[aria-current] { color: var(--navy); border-bottom-color: var(--brass); }
  .stamp {
    font-family: var(--mono); font-size: .74rem; letter-spacing: .06em;
    text-transform: uppercase; color: var(--navy-soft);
  }

  .banner {
    margin: 1.5rem 0 0; padding: 1.35rem 1.5rem; border-radius: 16px;
    border-left: 5px solid var(--brass);
    background: rgba(247,245,241,.72);
    backdrop-filter: blur(14px) saturate(115%);
    -webkit-backdrop-filter: blur(14px) saturate(115%);
    box-shadow: var(--lift);
  }
  .banner h2 { font-family: var(--serif); font-size: 1.1rem; margin: 0 0 .3rem; }
  .banner p { margin: 0; color: var(--navy-mid); max-width: 70ch; }

  .group { margin-top: 1.75rem; }
  .group > h3 {
    font-family: var(--mono); font-size: .7rem; letter-spacing: .14em;
    text-transform: uppercase; color: var(--navy-soft);
    margin: 0 0 .9rem; padding-bottom: .6rem; border-bottom: 1px solid var(--rule);
  }

  .key {
    background: linear-gradient(145deg, var(--bone-hi), var(--surface));
    border-radius: 16px; box-shadow: var(--lift);
    padding: 1.15rem 1.25rem; margin-bottom: .9rem;
  }
  .key-head {
    display: flex; align-items: baseline; justify-content: space-between;
    gap: 1rem; flex-wrap: wrap;
  }
  .key-name { font-family: var(--mono); font-size: .8rem; color: var(--navy-soft); }
  .key-label { font-weight: 600; }
  .dormant {
    margin: .6rem 0 0; font-size: .86rem; color: var(--navy-mid);
    font-style: italic; max-width: 72ch;
  }
  .row { display: flex; gap: .6rem; margin-top: .9rem; flex-wrap: wrap; }
  input[type=password], input[type=text] {
    flex: 1 1 18rem; min-width: 0;
    font-family: var(--mono); font-size: .9rem;
    padding: .7rem .9rem; border: 1px solid var(--rule); border-radius: 10px;
    background: var(--surface); box-shadow: var(--press); color: var(--navy);
  }
  input:focus { outline: 2px solid var(--brass); outline-offset: 1px; }
  button {
    font-family: var(--sans); font-size: .86rem; font-weight: 600;
    padding: .7rem 1.3rem; border: 0; border-radius: 10px; cursor: pointer;
    background: var(--navy); color: var(--bone-hi); box-shadow: var(--lift);
  }
  button:hover { background: var(--navy-mid); }
  button[disabled] { opacity: .5; cursor: not-allowed; }

  .pill {
    font-family: var(--mono); font-size: .62rem; letter-spacing: .1em;
    text-transform: uppercase; padding: .28em .7em; border-radius: 999px;
    border: 1px solid currentColor; white-space: nowrap;
  }
  .pill.valid    { color: var(--sea); opacity: .8; }
  .pill.invalid  { color: var(--crimson); background: rgba(140,58,58,.10); font-weight: 700; }
  .pill.untested { color: var(--brass);   background: rgba(168,131,78,.12); font-weight: 700; }
  .pill.not_set  { color: var(--navy-soft); }
  .pill.optional { color: var(--navy-soft); }

  .fingerprint { font-family: var(--mono); font-size: .78rem; color: var(--navy-soft); }
  .result { margin-top: .6rem; font-size: .86rem; }
  .result.ok  { color: var(--sea); }
  .result.bad { color: var(--crimson); }
  a { color: var(--navy-mid); }

  footer {
    margin-top: 2.5rem; padding-top: 1.2rem; border-top: 1px solid var(--rule);
    font-size: .8rem; color: var(--navy-soft); max-width: 72ch;
  }
  @media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand"><h1>DanOS</h1><span class="sub">Vault</span></div>
    <div class="tools">
      <nav>
        <a href="/" aria-current="page">Vault</a>
        &nbsp;·&nbsp;
        <a href="/admin">Admin</a>
      </nav>
      <div class="stamp" id="stamp">loading…</div>
    </div>
  </header>

  <div class="banner">
    <h2>Keys go in. Nothing comes out.</h2>
    <p>
      This service has no endpoint that returns a secret, so this page cannot
      show you one — not by policy, but because the data is never sent. A key
      can be <strong>replaced</strong> and never read back. If you lose one,
      rotate it at the provider.
    </p>
  </div>

  <div id="groups"></div>

  <footer>
    Values are sent once, over the local network, and sealed with libsodium
    before they touch disk. Every save is written to an append-only audit log
    with a timestamp — the log records <em>that</em> a key changed, never what
    it changed to.
  </footer>
</div>

<script>
const $ = (id) => document.getElementById(id);

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g,
    c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}

const GROUP_TITLES = {
  broker: "Broker",
  llm: "LLM / council",
  data: "Market data",
  notifications: "Notifications",
};

function keyCard(k) {
  const status = k.status || "not_set";
  return '<div class="key" id="key-' + esc(k.name) + '">' +
    '<div class="key-head">' +
      '<div><span class="key-label">' + esc(k.label) + '</span>' +
        ' <span class="key-name">' + esc(k.name) + '</span></div>' +
      '<span class="pill ' + esc(status) + '">' + esc(status.replace("_", " ")) + '</span>' +
    '</div>' +
    (k.dormant_capability
      ? '<p class="dormant">' + esc(k.dormant_capability) + '</p>' : '') +
    '<div class="row">' +
      // type=password so the value is not shoulder-readable and browsers do not
      // stash it in form history. autocomplete=off so no manager offers to fill
      // an unrelated credential into a field that writes to a trading vault.
      '<input type="password" autocomplete="off" spellcheck="false" ' +
        'id="in-' + esc(k.name) + '" placeholder="' +
        (k.is_set ? 'set \\u00b7 enter a new value to replace' : 'not set') + '">' +
      '<button onclick="save(\\'' + esc(k.name) + '\\')">Save</button>' +
    '</div>' +
    (k.fingerprint
      ? '<div class="fingerprint">id ' + esc(k.fingerprint) +
        (k.last_changed
          ? ' \\u00b7 changed ' + esc(new Date(k.last_changed).toLocaleString())
          : '') +
        '</div>' : '') +
    '<div class="result" id="res-' + esc(k.name) + '"></div>' +
  '</div>';
}

async function load() {
  try {
    const keys = await (await fetch("/keys", { cache: "no-store" })).json();
    const groups = {};
    for (const k of keys) (groups[k.group] ||= []).push(k);

    $("groups").innerHTML = Object.keys(groups).map(g =>
      '<section class="group"><h3>' + esc(GROUP_TITLES[g] || g) + '</h3>' +
      groups[g].map(keyCard).join("") + '</section>'
    ).join("");

    const missing = keys.filter(k => !k.is_set && !k.optional).length;
    $("stamp").textContent = missing
      ? missing + " required key(s) unset"
      : "all required keys set";
  } catch (e) {
    $("stamp").textContent = "cannot reach the vault";
  }
}

async function save(name) {
  const input = $("in-" + name);
  const res = $("res-" + name);
  const value = input.value;
  if (!value) { res.className = "result bad"; res.textContent = "nothing entered"; return; }

  res.className = "result";
  res.textContent = "saving and validating\\u2026";
  try {
    const resp = await fetch("/keys/" + encodeURIComponent(name), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ value }),
    });
    const body = await resp.json();
    // Clear the field the moment it leaves the page, whatever happened. A
    // secret sitting in a DOM node is a secret in a screenshot.
    input.value = "";
    if (!resp.ok) {
      res.className = "result bad";
      res.textContent = body.detail || ("HTTP " + resp.status);
      return;
    }
    // "valid" is a stronger claim than "saved". A key that was stored but not
    // provable renders as untested, not as working.
    res.className = body.status === "valid" ? "result ok" : "result bad";
    res.textContent = body.status === "valid"
      ? "saved and verified against the provider"
      : "saved, but NOT verified (" + esc(body.status) + ")";
    load();
  } catch (e) {
    input.value = "";
    res.className = "result bad";
    res.textContent = "could not reach the vault";
  }
}

load();
</script>
</body>
</html>
"""


def render_vault_page() -> str:
    return _PAGE
