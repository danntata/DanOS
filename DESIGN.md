# DanOS — Design System

Brief: **rich family money, neumorphic with a touch of glass, white/light mode,
navy blue sailor deck taste.**

Read as: old money, not startup money. Understated. Restraint signals wealth.
Weathered teak deck, navy hull, brass fittings. Nothing neon. Nothing gradient-as-
personality. If it looks like a crypto exchange, it is wrong.

---

## 1. Tokens

### Colour

```css
/* DECK — base surfaces. Warm, not clinical. Weathered teak. */
--deck-base:      #F2EEE7;   /* page background */
--deck-raised:    #F8F5F0;   /* cards, panels */
--deck-recessed:  #E8E2D8;   /* wells, inputs, progress track */

/* HULL — navy. The anchor. */
--hull-900:       #131F36;   /* headings */
--hull-700:       #16243F;   /* primary buttons, nav rail */
--hull-500:       #1E3358;   /* hover, active */
--hull-200:       #C3CBD8;   /* dividers, borders, disabled */

/* BRASS — accent. Sparingly. This is the "money" note. */
--brass-500:      #A8834E;   /* focus rings, key figures, active tab */
--brass-100:      #E8DCC8;   /* subtle fills */

/* INK */
--ink-primary:    #1A1F2B;   /* 13.2:1 on deck-base — AAA */
--ink-secondary:  #5A6376;   /*  5.9:1 on deck-base — AA  */

/* SEMANTIC — muted on purpose. Bright green/red is casino aesthetic. */
--profit:         #2F6B5A;   /* deep sea green */
--loss:           #8C3A3A;   /* muted oxblood */
--caution:        #A8834E;   /* brass */
--halt:           #6B2737;   /* deep claret — kill switch, HALTED */
```

### Elevation (neumorphic — light source fixed top-left, everywhere)

```css
--raise:  -6px -6px 12px rgba(255,255,255,0.85),
           6px  6px 14px rgba(19,31,54,0.11);
--press:  inset 4px 4px 8px rgba(19,31,54,0.10),
          inset -4px -4px 8px rgba(255,255,255,0.90);
```

### Glass (overlay layer ONLY)

```css
--glass: {
  background: rgba(248,245,240,0.62);
  backdrop-filter: blur(16px) saturate(140%);
  border: 1px solid rgba(255,255,255,0.55);
}
```

Permitted on: sticky header, modals, kill-switch confirm, trace drawer.
**Forbidden on: anything with a number in it.**

### Type

| Role | Face | Notes |
|---|---|---|
| Figures, headings | **Spectral** | transitional serif, tabular lining figures. Ledger, not dashboard. |
| UI chrome | **Inter** | `font-variant-numeric: tabular-nums` wherever a number can change |
| Trace ids, logs | **IBM Plex Mono** | |

Scale: 48 / 32 / 24 / 18 / 15 / 13. Equity figure is 48 Spectral. Body is 15 Inter.

### Spacing

4px base. Cards use 24px padding, 16px internal gaps, 32px between sections.
Nav rail 72px collapsed / 240px expanded.

---

## 2. The accessibility rule (non-negotiable)

Neumorphism signals affordance through soft shadow instead of contrast, and that
routinely fails WCAG 1.4.11 (3:1 on interactive boundaries). On a trading dashboard
read while tired, misreading `demo` vs `live` costs real money.

**Neumorphism is the surface language, never the affordance language.**

- Neumorphic extrusion for **containers only**: cards, panels, nav rail, wells.
- Every **interactive** control carries a real boundary — 1px `--hull-200` border,
  or a solid `--hull-700` fill for primaries. Soft shadow is decoration layered on
  top, never the sole signal.
- **Numbers always get maximum contrast.** Equity, P&L, drawdown, size, stop, target
  render at >= 7:1. No glass, no shadow, no low-contrast treatment on any figure that
  drives a decision.
- **State is never colour-only.** Mode, health and P&L direction each carry a text
  label and a shape in addition to hue.
- Focus visible at 3:1 minimum — `--brass-500` 2px ring, never removed.
- Touch/click targets >= 44px.

---

## 3. States

Standard three, plus the five that matter more here.

| State | Treatment |
|---|---|
| `LOADING` | skeleton in `--deck-recessed`, no spinner on figures |
| `EMPTY` | plain sentence + the one action that fills it |
| `ERROR` | claret hairline, plain-language cause, retry, `trace_id` |
| `OK` | normal deck, brass accents live |
| `DEGRADED` | brass hairline along the top edge; affected service tile recessed |
| `ORPHAN` | claret hairline; **positions panel promoted to top**; banner: "managing open positions, not accepting signals" |
| `HALTED` | full-width claret bar; everything else desaturates to greyscale |
| `RECONCILING` | positions panel brass shimmer; signal feed explicitly locked, with reason |

The orphan treatment is the one to get right. When the brain is dead and you hold
open positions, the screen reorganises around what you own, not what it was going
to suggest.

---

## 4. Screens

### Overview (default)

Answers, in order: what do I own, is it alive, what is it about to do, how close am
I to being allowed real money.

1. Equity figure (48 Spectral) + today's delta + drawdown against cap
2. System health strip — four services, last-event age
3. Open positions well
4. Ranked candidates by Kronos edge, with divergence flags weighted heavily
5. Gate progress to the next execution mode

### Trace (`/trace/<id>`)

Vertical timeline: snapshot → forecast (sampled-path fan) → ranking → budget grant
→ debate transcript → consensus → intent → validator verdict → fill or rejection.
Mono for ids. This is the forensic screen; density beats beauty.

### Settings ▸ Keys (the vault)

Design as a vault, not a form. See §5.

### Engine consoles

One tab per engine, generic MCP tool-caller. Request on the left, response on the
right, raw JSON toggle. Deliberately utilitarian.

---

## 5. Vault rules (security UX)

- **No reveal button. Ever.** Secrets can be replaced, never read back. A reveal
  button turns one compromised session into total credential loss.
- **Masked display shows last 4 only** — enough to tell two keys apart, useless to
  a shoulder-surfer.
- **Validate on save.** Test each key against its provider immediately; show
  VALID / INVALID / UNTESTED / OPTIONAL inline.
- **"required by" column** — names the services blocked by a missing key. A missing
  optional key shows a dormant capability, not an error.
- **Encrypted at rest** — libsodium sealed box; master key supplied at boot via
  passphrase or a keyfile mounted from outside the container. Never a plaintext
  `.env` at rest. Generated runtime env is `chmod 600` and gitignored.
- **Never logged, never in `events`, redacted in tracebacks.** Secret-typed fields
  are allowlist-blocked from reaching TimescaleDB. The audit records that a key
  changed and when — never the value.
- **This page is the only ingress for secrets.** Not compose, not repo env vars,
  not chat.

---

## 6. Anti-patterns (explicitly rejected)

- Bright green / red P&L. Casino. Use `--profit` / `--loss`.
- Dark mode. The brief is light. Do not build a dark theme "for later".
- Cards inside cards inside cards.
- Purple/violet gradients, glassmorphism everywhere, floating blobs.
- Spinners on numeric readouts — a spinning number reads as a changing number.
- Colour-only state encoding.
- Neumorphic buttons with no border.
- Any generic fintech template look. If it could be a crypto exchange, it is wrong.
