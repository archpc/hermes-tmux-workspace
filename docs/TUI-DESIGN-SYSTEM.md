# Hermes Ecosystem TUI Design System (v1.0)

Status: Canonical Cross-Language Design Contract
Primary References: `hxmail` (`crates/hxmail/src/render.rs`, `app.rs`) and `hx:agents` (`hermes_tmux/render.py`, `watch.py`). Consumers (e.g. `hx:processes`, `testbench`) migrate toward these standards, not the reverse.
Implementations: Python (`hermes_tmux.tui`), Rust (`ratatui` / `hxmail`), and `testbench`.
Machine-Readable Tokens: `contracts/tui-tokens.v1.json`.
Governing Standard: `~/.hermes/DESIGN.md` (operational tools read as instruments).

---

## 1. Design Posture

Every terminal interface in the Hermes ecosystem is an operational instrument:
1. **True before impressive**: Show only measured or observed state; mark missing or unknown data explicitly.
2. **Legible before compact**: Never shrink labels into ambiguity to fit an arbitrary box.
3. **Clear before dense, dense before empty**: Align columns, keep rhythm steady, and use whitespace structurally.
4. **Meaning before decoration**: No outer box borders, no decorative gradients, no icons beside every label.
5. **Direct before abstracted**: Human names first; IDs, hashes, and timestamps secondary and quiet.

Nothing essential may ever be conveyed by color alone. Every state **MUST** remain distinguishable in grayscale, under `NO_COLOR=1`, and in ASCII-only terminals.

---

## 2. Semantic Tokens (`contracts/tui-tokens.v1.json`)

All implementations **MUST** source palette indices, glyphs, state mappings, layout thresholds, and polling intervals from `contracts/tui-tokens.v1.json` (or generate language-native constants directly from it).

### 2.1 256-Color Palette
| Token | 256-Color Index | Role |
| --- | --- | --- |
| `primary` | `null` (terminal default fg) | Primary text, headings, active labels |
| `dim` | `244` | Secondary metadata, timestamps, `exited`/`unknown` states |
| `grey` | `240` | Hairlines (`hrule`/`rule`), subtle separators |
| `blue` | `39` | `starting` state, active info/filter indicator |
| `green` | `114` | `healthy`/`running` state, success confirmation |
| `amber` | `214` | Warnings: `draining`, `stale`, `orphan`, release drift, confirmation prompt |
| `red` | `203` | `unhealthy`/error state, failed checks |
| `selected_bg` | `238` | Active row selection highlight (background) |

### 2.2 Semantic States
Every state has a **unique combination** of Unicode glyph, ASCII fallback, 4-character fixed-width label, and color:

| State Key | Unicode | ASCII | Label (4-char) | Color Token |
| --- | --- | --- | --- | --- |
| `healthy` | `●` | `*` | `RUN ` | `green` (114) |
| `starting` | `◌` | `+` | `STRT` | `blue` (39) |
| `draining` | `◔` | `~` | `DRN ` | `amber` (214) |
| `stale` | `◐` | `~` | `STAL` | `amber` (214) |
| `orphan` | `▲` | `!` | `ORPH` | `amber` (214) |
| `unhealthy` | `✗` | `x` | `UNHL` | `red` (203) |
| `exited` | `○` | `o` | `EXIT` | `dim` (244) |
| `unknown` | `·` | `.` | `UNKN` | `dim` (244) |

Note: `draining` and `stale` share ASCII `~` and color `amber`, so the 4-char label (`DRN ` vs `STAL`) is mandatory whenever ASCII mode is active or states appear together.

### 2.3 Chrome Glyphs
| Token | Unicode | ASCII | Usage |
| --- | --- | --- | --- |
| `cursor` | `▸` | `>` | Active row indicator |
| `rule` | `│` | `\|` | Vertical split separator |
| `hrule` | `─` | `-` | Horizontal band divider |
| `tree_mid` | `├─ ` | `|- ` | Non-final tree branch |
| `tree_last` | `└─ ` | `\- ` | Final tree branch |
| `tree_pipe` | `│  ` | `\|  ` | Tree continuation indent |
| `ok` | `✓` | `+` | Verified / passed check |
| `input_cursor` | `▏` | `\|` | Minibuffer / text input cursor |
| `mid_dot` | `·` | `\|` | Quiet metadata & header separator |

---

## 3. 4-Band Borderless Layout

All ecosystem TUIs use a **borderless 4-band vertical stack** (no outer box-drawing frame, saving 2 columns and 2 rows):

1. **`title` band** (`title_lines: 1`, strictly 1 line): Single `lr_line` with bold uppercase view name + optional ` · subtitle` in `dim` (`244`) on the left, and ` · `-separated live summary counters/status on the right (e.g., `3 running · 1 stale · 0 unhealthy`). **MUST NOT** use a multi-line header or a horizontal rule below the header.
2. **`body` band** (flexible height): Primary operational content (table, list, tree, or master-detail split). Scrollable; preserves scroll offset across background refreshes.
   - **Section headers**: Preceded by 1 blank line, indented uppercase label in `dim` (`244`, non-bold), with **NO** trailing `(N)` count and **NO** `────` horizontal rule.
3. **`hints` band** (`h - 2`, `hints_lines: 1`, 1 line): Discoverable keybindings for the current mode, ordered by frequency:
   - **Keyboard-only views** (`hxmail` grammar): 1-space lead, `key` in `primary` + `" "` + `label` in `dim` (`244`), pairs separated by `"  "`, **NO** `[key]` brackets, with optional right-aligned legend/`1/N` in `dim` (`244`).
   - **Mouse-clickable action bars** (`hx:agents` grammar): `[key] Label` in `blue` (`39`) to signal clickable hitboxes.
4. **`minibuffer` band** (`h - 1`, `minibuffer_lines: 1`, always reserved 1 line): Transient status feedback, search/filter input (`/`), command palette (`:`), or destructive `y/N` confirmation prompt (`amber` 214, bold). Always reserved so it **never shifts `body` height** when idle. Input cursor is `▏` (ASCII `|`) in `blue` (`39`), never `█`. Flash messages use `✓` (`ok`) / `◐` (`stale`) marks.

---

## 4. Components, States & Overlays

- **Selection**: `▸` (`blue` 39; ASCII `>`) + `selected_bg` (`238`, or `REVERSED` under `NO_COLOR`) padded across the full row width while preserving inner foreground colors.
- **Quiet Metadata**: Human name first; secondary metadata separated by ` · ` (`mid_dot`) in `dim` (`244`), avoiding `key:value` prefix clutter; IDs quiet/right-aligned and dropped first on narrow screens.
- **Tree View**: Uses `tree_mid`, `tree_last`, `tree_pipe` for parent-child process/task hierarchies (`hermes-tmux processes --tree`).
- **Master-Detail Split**: Enabled only when terminal width `>= split_min_width` (`115` cols), separated by a single `rule` (`│` / `|`, `grey` 240). Below `115` cols, detail opens on `Enter` as a focused sub-view or inline expansion.
- **Overlays** (`:` command palette, pickers, help): Dim background lines to `grey` (`240`) so the active overlay reads clearly without losing spatial context.
- **Prose / Untrusted / Inspect Detail Sheets**: Left-rule `" │ "` (`grey` 240) with prose wrapped to `max_measure_prose` (`90` cols).
- **Required View States**: Every view **MUST** design and render:
  - **Loading**: Explicit `STRT` / `loading...` indicator (never a blank screen).
  - **Empty**: Plain statement of why it is empty and the exact command/action to populate it.
  - **Partial / Stale**: Show available data alongside a `STAL` indicator and age.
  - **Failed**: Show `UNHL` / error reason and next corrective action.
  - **Confirmation**: Explicit `CONFIRM: <action> [y/N]` in the `minibuffer` before any destructive mutation (`stop`, `restart`, `reap`, `delete`).

---

## 5. Keybindings & Mouse

| Key / Input | Action | Scope |
| --- | --- | --- |
| `j` / `Down` | Move cursor down | List / Tree / Body |
| `k` / `Up` | Move cursor up | List / Tree / Body |
| `gg` / `Home` | Jump to top | List / Tree / Body |
| `G` / `End` | Jump to bottom | List / Tree / Body |
| `Ctrl-d` / `PgDn` | Page down | Body |
| `Ctrl-u` / `PgUp` | Page up | Body |
| `Enter` | Open / inspect / drill down | Selected item |
| `Esc` | Close detail / cancel filter / dismiss prompt | Modal / Minibuffer |
| `/` | Filter / search | List / Tree |
| `r` | Manual refresh | View |
| `?` | Toggle full keybinding help | View |
| `q` | Quit view (never kills managed background workers) | Global |
| `wheel_up` / `wheel_down` | Scroll viewport / move selection (SGR 1006) | Body / Detail |
| Left click | Select row or activate `[key] Label` hitbox | Body / Hints |

In Python (`hermes_tmux.tui`) and Rust (`ratatui`), arrow keys and `Enter`/`Esc` **MUST** work identically alongside vim-style `j/k/gg/G`. Interactive views supporting mouse input **MUST** enable SGR 1006 extended mouse mode (`wheel_up`/`wheel_down` scrolling and row/hitbox click selection) and clean up mouse tracking on exit.

---

## 6. Responsive Breakpoints & Typography

- **Wide / Split (`>= 115` cols, `split_min_width`)**: Master-detail split allowed; prose columns capped at `max_measure_prose` (`90` cols) for readability.
- **Standard (`80–114` cols)**: Single-column list/table with primary name, state, and key right-aligned metric.
- **Narrow (`< 80` cols)**: Drop secondary metadata columns (PIDs, hashes, secondary timestamps) before shrinking the primary human name or state indicator.
- **Tabular Alignment**: Numeric columns (PIDs, durations, counts) use fixed-width right-aligned formatting.

---

## 7. Unicode Width, Truncation & Sanitization

### 7.1 Display Width & Truncation
- Column widths and clipping **MUST** be computed in terminal display cells (`wcwidth` in Python, `unicode-width` in Rust), never `len(str)` or byte length.
- ANSI SGR sequences (`\x1b[...m`) **MUST** be preserved without counting toward display width, and every clipped styled string **MUST** terminate with a reset (`\x1b[0m`) if opened.
- Every truncated string **MUST** be marked with `…` (Unicode) or `...` (ASCII) so truncated data is never mistaken for complete data.

### 7.2 Untrusted Content Sanitization
All external strings (log lines, worker goals, mail subjects, process command lines, filenames) **MUST** be sanitized before rendering:
- Strip C0/C1 control characters (`\x00-\x1f`, `\x7f-\x9f`) except intended formatting handled by the renderer.
- Strip bidirectional override/isolate characters (`\u061c`, `\u200e`, `\u200f`, `\u202a-\u202e`, `\u2066-\u2069`) to prevent Trojan Source / visual spoofing.
- Strip non-SGR escape sequences (CSI cursor moves, OSC hyperlinks/title injections, DCS).

---

## 8. Viewport Rendering & Adaptive Polling

- **No Scroll Theft**: Background refreshes **MUST NOT** reset the user's scroll offset, jump selection to row 0, or shift layout under the cursor.
- **Diff / Double-Buffered Output**: Render to an off-screen buffer and flush atomically per frame (or via `ratatui` diffing) to avoid flicker.
- **Adaptive Polling Cadence** (from `contracts/tui-tokens.v1.json`):
  - `pending_s` (`0.5s`): Active transition, starting worker, or pending action.
  - `visible_active_s` (`2.0s`): Pane is visible and user interacted or data changed within `idle_after_s` (`15.0s`).
  - `visible_idle_s` (`5.0s`): Pane is visible, no activity for `>= 15.0s`.
  - `hidden_s` (`10.0s`): Pane/window is not currently focused or attached.

### 8.1 Non-Blocking Interaction (Mandatory)
Every interactive TUI **MUST** keep the UI event loop responsive under slow or hung backends:
- **Ack Budget (`ack_budget_ms`: `50`)**: Keystrokes, selection moves, filter edits, and action triggers **MUST** produce visual feedback in `<50ms`. Zero synchronous blocking I/O (tmux, subprocesses, disk, network) on the UI loop.
- **Acknowledgement vs Completion Latency**: Acknowledgement latency is the time from keypress to immediate visual feedback (`◐` / status flash, strictly `<50ms` p99); completion latency is the bounded duration of the asynchronous backend operation (BlastDoor parse, JMAP sync, Ask Hermes, `VACUUM INTO` backup, TestBench run, process reap). UI responsiveness is gated on acknowledgement latency, never completion latency.
- **Bounded Background Slots (`max_concurrent_tasks`: `2`)**: Offload reads and mutations to bounded background worker slots with per-slot deduplication (`dedupe=True`) so held keys never queue unbounded work.
- **Single In-Flight Mutation (`allow_concurrent_mutations`: `false`)**: Allow at most one active mutation at a time; reject concurrent mutations until the active one settles.
- **Generation Cancellation & Timeouts**: Every background operation **MUST** have a bounded timeout and generation token; stale or cancelled results **MUST** be discarded on drain.
- **Progress Feedback (`◐`)**: Show `◐` (`stale` / pending) in the title or minibuffer while background work is in flight, and wake the UI loop immediately on completion via `TerminalSession.notify()`.
- **Clean Quit & Resize**: `q` and `SIGWINCH` **MUST** remain instantaneous; `shutdown()` **MUST** never block exit on hung daemon workers.

---

## 9. Accessibility, `NO_COLOR` & ASCII Floor

- **`NO_COLOR` Compliance**: When `NO_COLOR` is set (any non-empty value) or `TERM=dumb`, emit zero SGR color codes. Selection remains legible via `cursor` (`▸` / `>`) and reverse-video or bracketed marker if needed.
- **ASCII Mode**: Activated when `LC_ALL`/`LANG` lacks UTF-8 or `--ascii` / `HERMES_TMUX_ASCII=1` is set. Uses `glyphs.ascii` and `states[*].ascii` exclusively.
- **Grayscale Floor**: Every operational state **MUST** pass the grayscale check: glyph + 4-char label uniquely identify the state without color.

---

## 10. TestBench Visual & Layout Regression Methodology

Every TUI surface (`hermes_tmux`, `hxmail`, `testbench tui`) **MUST** be testable without a human eyes-on-screen loop:

1. **Deterministic Snapshot Mode**: Support `--once` (or library render-to-buffer entrypoints) fed by real fixture payloads (not mocked happy-path strings).
2. **Test Matrix**:
   - **Widths**: `60` (narrow), `80` (standard), `115` (split threshold), `140` (wide).
   - **Modes**: Unicode + 256-color, Unicode + `NO_COLOR=1`, ASCII + `NO_COLOR=1`.
   - **Worst-Case Content**: Longest real session/subject names, CJK/emoji wide characters, ANSI/bidi injection payloads, empty lists, failed runs, and stale/orphan processes.
3. **PTY Integration**: Use TestBench PTY runner to verify keybindings (`j/k/Enter/?/q`), resize reflow (`SIGWINCH`), and `y/N` confirmation gates end-to-end.
4. **Design Review Checklist** (per `~/.hermes/DESIGN.md`):
   - **Squint**: Is the primary content/problem obvious at a glance?
   - **Removal**: Does removing any separator or label improve clarity without losing meaning?
   - **Grayscale**: Does every state survive with color stripped?
   - **Real day**: Does it hold on yesterday's actual logs, mail, and process list?
