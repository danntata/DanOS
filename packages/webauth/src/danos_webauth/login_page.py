"""The login page. Same design language as the surfaces behind it."""

from __future__ import annotations

import html

_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DanOS · Sign in</title>
<style>
  :root {
    --bone: #EEEBE4; --bone-hi: #F7F5F1; --surface: #F2EFE9;
    --navy: #14293F; --navy-mid: #24435F; --navy-soft: #5C7288;
    --brass: #A8834E; --crimson: #8C3A3A; --rule: rgba(20,41,63,.10);
    --lift: -6px -6px 14px rgba(255,255,255,.92), 6px 6px 16px rgba(20,41,63,.10);
    --press: inset -3px -3px 8px rgba(255,255,255,.85), inset 3px 3px 8px rgba(20,41,63,.10);
    --serif: ui-serif, Georgia, "Iowan Old Style", "Times New Roman", serif;
    --sans: ui-sans-serif, -apple-system, "Segoe UI", Inter, Helvetica, sans-serif;
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; display: grid; place-items: center;
    background: radial-gradient(1200px 600px at 15% -10%, #FBFAF7 0%, transparent 60%), var(--bone);
    color: var(--navy); font-family: var(--sans); font-size: 15px;
    -webkit-font-smoothing: antialiased;
  }
  .card {
    width: min(26rem, 92vw); padding: 2.25rem 2rem 2rem;
    background: linear-gradient(145deg, var(--bone-hi), var(--surface));
    border-radius: 20px; box-shadow: var(--lift);
  }
  h1 { font-family: var(--serif); font-size: 1.9rem; font-weight: 500; margin: 0; }
  .sub { font-family: var(--serif); font-style: italic; color: var(--navy-soft); }
  .surface {
    font-family: var(--mono); font-size: .68rem; letter-spacing: .12em;
    text-transform: uppercase; color: var(--navy-soft); margin-top: .9rem;
  }
  form { margin-top: 1.5rem; display: grid; gap: .8rem; }
  input {
    font-family: var(--mono); font-size: .95rem; padding: .8rem .9rem;
    border: 1px solid var(--rule); border-radius: 10px;
    background: var(--surface); box-shadow: var(--press); color: var(--navy);
  }
  input:focus { outline: 2px solid var(--brass); outline-offset: 1px; }
  button {
    font-family: var(--sans); font-size: .9rem; font-weight: 600;
    padding: .8rem; border: 0; border-radius: 10px; cursor: pointer;
    background: var(--navy); color: var(--bone-hi); box-shadow: var(--lift);
  }
  button:hover { background: var(--navy-mid); }
  .error {
    margin-top: 1rem; padding: .7rem .9rem; border-radius: 10px;
    border-left: 4px solid var(--crimson); background: rgba(140,58,58,.08);
    color: var(--crimson); font-size: .88rem;
  }
  .note {
    margin-top: 1.4rem; padding-top: 1rem; border-top: 1px solid var(--rule);
    font-size: .78rem; color: var(--navy-soft); line-height: 1.5;
  }
</style>
</head>
<body>
  <div class="card">
    <h1>DanOS</h1>
    <span class="sub">Sign in</span>
    <div class="surface">__SURFACE__</div>
    __ERROR__
    <form method="post" action="/login">
      <input type="password" name="password" placeholder="Operator password"
             autocomplete="current-password" autofocus required>
      <button type="submit">Sign in</button>
    </form>
    <p class="note">
      One operator, one password. There is no reset link and no recovery
      email &mdash; if you lose it, set a new one with
      <code>scripts/set-ui-password.sh</code> on the host.
    </p>
  </div>
</body>
</html>
"""


def render_login(*, surface: str, error: str | None = None) -> str:
    """The page. `error` is escaped and is always the SAME message for every
    kind of failure - distinguishing them tells an attacker which half of the
    guess was right."""
    block = f'<div class="error">{html.escape(error)}</div>' if error else ""
    return _TEMPLATE.replace("__SURFACE__", html.escape(surface)).replace("__ERROR__", block)
