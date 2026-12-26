# Visual design system

Rules and reusable SVG primitives for diagrams in `README.md` and `docs/*.md`.
Every visual is a standalone, hand-authored SVG committed under `docs/images/`
and embedded with standard Markdown image syntax (`![alt](...)`).

![Reference sheet of Stringline diagram primitives: containers, declaration nodes, open-standard tags, connectors, check outcomes, and palette tokens.](reference.svg)

## Principles

- **Match real behaviour.** Every file path, command, flag, ID and `SL-*` code
  in a diagram comes from the codebase or docs. Never invent a syntax or flow.
- **Prose stays authoritative.** A diagram orients the reader; the surrounding
  text carries the full specification. Every image gets descriptive alt text.
- **Vendor-neutral.** Do not use any single analytics vendor as a generic
  label, icon or example.
- **Boring, flat geometry.** `1px` borders (`1.25px` on emphasised/outcome
  nodes), `6px` node corners, `4px` standard pills, `8px` spacing grid. No
  shadows, gradients, glow filters, raster assets, scripts or external fonts.

## Light and dark rendering

Diagrams must read cleanly in four contexts: `github.com` light and dark, and
`stringline.org` light and dark.

Each SVG defines the palette from [`site/src/styles/tokens.css`](../site/src/styles/tokens.css)
as CSS custom properties on `:root` with a `@media (prefers-color-scheme: dark)`
override, leaving `color-scheme` unset on `<svg>`:

- On **GitHub**, Markdown `![alt](...)` serves the SVG with inline `<style>`
  allowed (`style-src 'unsafe-inline'`), and GitHub sets `color-scheme: light`
  or `color-scheme: dark` on `[data-color-mode]` across system-synced and
  single-theme settings. Browsers propagate the `<img>` element's used
  `color-scheme` into the SVG's `prefers-color-scheme` query.
- On **stringline.org**, Astro's Markdown pipeline resolves relative Markdown
  `![alt](images/<name>.svg)` paths from `docs/*.md` into hashed static assets,
  while `SystemTheme.astro` and `tokens.css` follow `prefers-color-scheme`.

Every diagram sits on an explicit `.canvas` frame (`--bg` fill, `1px`
`--border` stroke, `rx="6"`) so it holds contrast on GitHub (`#ffffff` /
`#0d1117`), on stringline.org (`#fafaf8` / `#111214`), and when opened directly
in a browser tab.

## Palette tokens

Values mirror `site/src/styles/tokens.css`:

| Token | Light | Dark | Role |
| --- | --- | --- | --- |
| `--bg` | `#fafaf8` | `#111214` | Diagram canvas background |
| `--surface` | `#ffffff` | `#17191c` | Declaration, file and step nodes |
| `--surface-muted` | `#f2f2ed` | `#1f2227` | Estate/repo containers and standard tags |
| `--border` | `#dcdbd4` | `#2b2f37` | `1px` frames, node borders and dividers |
| `--ink` | `#141517` | `#eceef2` | Primary titles, file paths and IDs |
| `--ink-muted` | `#52555c` | `#9ca3af` | Kickers, captions and neutral flow arrows |
| `--accent` | `#1d4ed8` | `#60a5fa` | Typed ID references and focal/review emphasis |
| `--accent-soft` | `rgba(29, 78, 216, 0.08)` | `rgba(96, 165, 250, 0.12)` | Focal or review-gated node fill |
| `--pass` | `#15803d` | `#4ade80` | Passing check or compatible change |
| `--pass-soft` | `rgba(21, 128, 61, 0.08)` | `rgba(74, 222, 128, 0.12)` | Passing check fill |
| `--fail` | `#b91c1c` | `#f87171` | Failing check or breaking change |
| `--fail-soft` | `rgba(185, 28, 28, 0.08)` | `rgba(248, 113, 113, 0.12)` | Failing check fill |

Always pair colour with text and shape (`✓`, `✕`, or an explicit label/code).

## Elements

- **Canvas & grid:** `width="760"`, `viewBox="0 0 760 <H>"` (matching the docs
  `47.5rem` content width at 1:1 desktop scale). `24px` outer padding, `16px`
  minimum gap between nodes, `12px`–`16px` internal node padding.
- **Containers:** `.group` (`rx="6"`, `--surface-muted`) for an estate or code
  repository; `.group-dashed` (`stroke-dasharray: 4 3`, no fill) for runtime or
  adapter boundaries outside Stringline.
- **Nodes:** `.node` (`rx="6"`, `--surface`) for files and declarations;
  `.node-dashed` for `draft` or optional items; `.node-accent` for at most one
  focal group or a `schema-change-reviewed` gate; `.node-pass` and `.node-fail`
  for check steps and outcomes.
- **Standard tags:** `.tag` or `.tag-surface` (`rx="4"`, `11px` mono) naming
  the pinned open standard (`JSON Schema 2020-12`, `ODCS v3.2.0`, `Apache Ossie`,
  `Backstage`, `OpenAPI 3.1`, `Cedar`, `OKF v0.3`).
- **Connectors:**
  - `.edge-ref` (`1.5px` solid `--accent`, origin `.pin-accent` `r="2.5"` and
    `#arrow-accent`): typed ID references (`<kind>:<namespace>/<name>`).
  - `.edge` (`1.25px` solid `--ink-muted` and `#arrow`): CLI flow, step order
    and file generation.
  - `.edge-dashed` (`1.25px` dashed `--ink-muted`): `git merge-base`
    comparisons and unchecked boundaries.
- **Typography:** system `--sans` and `--mono` stacks only.
  - `.kicker`: `11px` mono, weight `600`, uppercase, `0.06em` tracking
  - `.title`: `13px` sans, weight `600`
  - `.body` / `.body-ink`: `12px` sans
  - `.code` / `.code-accent` / `.code-pass` / `.code-fail`: `11.5px` mono (`11px` `.code-sm` for tags)
  - Budget at least `7.4px` per character at `11.5px`–`12px` mono plus `24px`
    horizontal padding so labels never clip across macOS, Linux and Windows.

## SVG template

Copy the `<style>` and `<defs>` block from [`reference.svg`](reference.svg)
into each new diagram, keep `<svg role="img" aria-labelledby="title desc">`,
and supply unique `<title id="title">` and `<desc id="desc">` text.
