# Hermes Ecosystem Standard (v1.0)

Status: Canonical Specification
Scope: `hermes-agent`, `hermes-tmux-workspace`, `hermes-terminal-env`, `hermes-testbench`, `rea`, and future `hx:*` ecosystem applications.
Companion Contracts: `contracts/apps-registry.v1.json`, `contracts/tui-tokens.v1.json`, `docs/TUI-DESIGN-SYSTEM.md`.

Normative keywords (`MUST`, `MUST NOT`, `SHOULD`, `MAY`) follow RFC 2119. Each section separates **Mandatory Invariants** from **Recommendations**.

---

## 1. Naming Conventions

### Mandatory Invariants
- **Repository & Project Names**: Kebab-case under a clear domain prefix (`hermes-tmux-workspace`, `hermes-terminal-env`, `hermes-testbench`) or established canonical name (`hermes-agent`, `rea`).
- **Python Packages**: Snake-case matching the primary distribution (`hermes_tmux`, `testbench`, `hermes_agent`).
- **Executables**: Lowercase, no spaces, installed or symlinked into `~/.local/bin/`:
  - `hermes` (`~/.hermes/hermes-agent`)
  - `hermes-tmux` (`~/Code/hermes-tmux-workspace`, symlinked `~/.local/bin/hermes-tmux`)
  - `hxmail`, `hxmail-sync` (`~/Code/hermes-terminal-env`)
  - `testbench` (`~/.local/opt/testbench/releases/<sha>` -> `current` -> `~/.local/bin/testbench`)
  - `rea`, `rea-update` (`~/.hermes/tools/rea-releases/<sha>` -> `~/.hermes/tools/rea`)
- **CLI Subcommands**: Kebab-case verbs or nouns (`up`, `down`, `status`, `processes`, `debug-report`, `close-mark`).
- **Tmux Window Names**:
  - Core interactive agent window: `Hermes` (exact, title-case).
  - Core workspace overview window: `agents` (exact, lowercase).
  - Ecosystem auxiliary/application windows: `hx:<application>` where `<application>` is lowercase alphanumeric (`hx:mail`, `hx:processes`, `hx:testbench`, `hx:logs`, `hx:tests`, `hx:debug`, `hx:rea`).
- **Plugins & Skills**: Lowercase kebab-case (`[a-z0-9._-]+`, `<= 64` chars), scoped under the active profile (`$HERMES_HOME/skills/`, `$HERMES_HOME/plugins/`).

### Recommendations
- **Resources & Artifacts**: Use descriptive kebab-case filenames with explicit extensions (`tui-tokens.v1.json`, `apps-registry.v1.json`, `agent.log`, `tests.log`).
- **Environment Variables**: Upper snake-case prefixed by the owning subsystem (`HERMES_HOME`, `HERMES_TMUX`, `HERMES_TMUX_TESTBENCH`, `TESTBENCH_HOME`).

---

## 2. The `hx:<application>` Namespace

### Mandatory Invariants
- All auxiliary and integrated ecosystem tools inside a managed `hermes-tmux` session **MUST** reside in windows named `hx:<id>`, matching the `window` and `id` fields in `contracts/apps-registry.v1.json`.
- Workspace-created windows **MUST** carry explicit tmux ownership markers (`@hx`, `@hx_key`, `@hx_home`, `@hx_glyph`, `@hx_head`). `hermes-tmux down` and `watch` **MUST NOT** close or alter windows or panes they did not create.
- Window modes are strictly classified into three categories:
  1. **`permanent`**: Created on `hermes-tmux up` and restored by `watch` if closed while enabled (`agents`, `hx:mail`, `hx:processes`).
  2. **`on-demand`**: Created only when explicitly invoked by subcommand or keybinding (`hx:testbench`, `hx:logs`, `hx:tests`, `hx:debug`, `hx:rea`). Note: `hx:testbench` may also be auto-opened when `HERMES_TMUX_TESTBENCH != 0` per ADR-0002.
  3. **`standalone`**: Interactive primary agent session (`Hermes`, launched via `Ctrl-b C` or `hermes-tmux run`), never killed or managed as an auxiliary pane.

### Recommendations
- New ecosystem TUIs should register an `hx:<id>` entry in `contracts/apps-registry.v1.json` before adding launcher hooks in `hermes-tmux`.
- Permanent windows should stay minimal (currently `agents`, `hx:mail`, `hx:processes`) to avoid tab-bar crowding on narrow terminals.

---

## 3. Discovery & Launching

### Mandatory Invariants
- `contracts/apps-registry.v1.json` is the single declarative source of truth for ecosystem applications, their `window`, `cli_subcommand`, `executable`, `launch_command`, `mode`, `aux_role`, `capabilities`, `requirements`, and `owner_repo`.
- Binary resolution for launched panes **MUST** check `~/.local/bin/<executable>` first, then `command -v <executable>` on `PATH`.
- Missing executables **MUST NOT** crash the workspace or leave a dead pane; the launcher **MUST** print an actionable diagnostic naming the expected path and drop to `$SHELL`.
- Environment isolation **MUST** be preserved across `tmux run-shell -b` and pane creation: `HERMES_HOME` and `TESTBENCH_HOME` (when non-default) **MUST** be injected explicitly into the pane command environment so tmux server globals never leak into a different profile.

### Recommendations
- Keep `AUX_ROLES` in `hermes_tmux/cli.py` synchronized with `applications` where `aux_role: true`.
- Prefer `exec <binary>` in leaf panes so process inspection (`hx:processes`) observes the actual application PID rather than an extra wrapper shell.

---

## 4. CLI Contract, JSON Schemas & Mutation Safety

### Mandatory Invariants
- **Standard Verbs & Flags**:
  - Inspection commands **MUST** work outside tmux without error.
  - `--json`: Emit a single valid JSON object to `stdout` with no ANSI escapes or prose prefix.
  - `--once`: Render one deterministic snapshot to `stdout` and exit `0` (required for non-interactive/CI inspection of TUI views like `processes`).
  - `--help` / `-h`: Print concise usage, subcommands, and exit `0`.
- **Exit Codes**:
  - `0`: Success (including graceful degradation when a workspace is unbuilt or gate is off).
  - `1`: Operational/runtime failure (command failed, write error, failed check).
  - `2`: Usage/argument error (invalid flag, missing required option, unknown target).
  - `130`: Interrupted by `SIGINT` (`KeyboardInterrupt`).
- **JSON Schema Versioning**: Every machine-readable contract and `--json` payload intended for cross-tool consumption **MUST** include `"schema_version": "<semver>"` (e.g., `"1.0.0"`).
- **Error Reporting**: Every user-facing error **MUST** state (1) what happened and (2) what to do next (e.g., `hxmail binary not installed yet (expected ~/.local/bin/hxmail)`).
- **Mutation Safety**:
  - Side-car tools (`hermes-tmux`) **MUST NOT** send signals (`SIGTERM`/`SIGKILL`) directly to PIDs they do not own. Lifecycle mutations (`stop`, `restart`, `reap`) **MUST** route through the owning runtime (`hermes stop <id>`, `hermes restart <id>`, `hermes reap [--apply]`).
  - Destructive actions in interactive TUIs **MUST** sit behind an explicit `y/N` confirmation prompt; destructive CLI actions **MUST** default to dry-run or require an explicit opt-in flag (`--apply`, `--run`).
  - File writes to shared state (`reviews.json`, `tests.log`, receipts) **MUST** use atomic write-and-rename (`tempfile` + `os.replace`) and `flock` where concurrent writers exist.

### Recommendations
- Support `--tree` and `--orphans` on process/hierarchy views to aid scripting and triage.
- Send human warnings and progress diagnostics to `stderr` whenever `stdout` may be piped or `--json` is active.

---

## 5. Config, State, Cache, Logs & Install Paths

### Mandatory Invariants
- **Profile Root**: `$HERMES_HOME` defaults to `~/.hermes`. All profile-scoped runtime state **MUST** resolve relative to `$HERMES_HOME`, never hardcoded `~/.hermes` when `$HERMES_HOME` is set.
- **State & Cache Layout**:
  - Logs: `$HERMES_HOME/logs/` (e.g., `agent.log`).
  - Workspace cache/state: `$HERMES_HOME/cache/hermes-tmux/` (session locks, receipts, `tests.log`, `reviews.json`).
  - TestBench store: `$TESTBENCH_HOME` (isolated per profile when `HERMES_HOME` is non-default).
- **Install Paths**:
  - User-facing symlinks: `~/.local/bin/<executable>`.
  - Immutable release stores: `~/.local/opt/<package>/releases/<sha>` with `current` symlink (e.g., `testbench`), or `$HERMES_HOME/tools/<tool>-releases/<sha>` (e.g., `rea`).

### Recommendations
- On Linux and FreeBSD, honor `XDG_CONFIG_HOME` (`~/.config`), `XDG_STATE_HOME` (`~/.local/state`), and `XDG_CACHE_HOME` (`~/.cache`) for standalone tools that do not live inside `$HERMES_HOME` (such as `hxmail` configuration and maildir caches).
- Keep macOS paths consistent with `~/.local/bin`, `~/.local/opt`, and `$HERMES_HOME` to avoid split-brain tooling between macOS and FreeBSD.

---

## 6. Process Ownership, Lifecycle, Health Vocabulary & Releases

### Mandatory Invariants
- **Canonical Health Vocabulary**: All ecosystem tools reporting process or worker health **MUST** map internal states onto the 8 canonical states defined in `contracts/tui-tokens.v1.json`:
  `healthy` (`RUN `), `starting` (`STRT`), `draining` (`DRN `), `stale` (`STAL`), `orphan` (`ORPH`), `unhealthy` (`UNHL`), `exited` (`EXIT`), `unknown` (`UNKN`).
- **Lock-Based Coordinator Identity**: Coordinator uniqueness **MUST** be enforced via `flock` on a session lock file (`watch.lock`), not PID files alone. Lock holder inspection **MUST** be portable (e.g., `lsof` on macOS, `freebsd_lock_holder` via `procstat`/`fstat` on FreeBSD).
- **Immutable Release Management**:
  - Packaged binaries (`testbench`, `rea`) **MUST** install into `<releases_dir>/<sha>/` and atomically swap a `current` symlink.
  - Rollback **MUST** be an atomic symlink repoint to a prior `<sha>` directory, never an in-place overwrite.
  - Process monitors (`hx:processes`) **MUST** surface release drift (`DRIFT run=<sha> inst=<sha>`) when a running process's resolved release differs from the active `current` symlink.

### Recommendations
- Record spawn provenance (`spawn-ledger.json`, `processes.json`) so orphan detection can distinguish managed background workers from unrelated user processes.

---

## 7. Platform Compatibility Matrix

| Platform | Host / Reference | Status | Verified Mechanics & Notes |
| --- | --- | --- | --- |
| **macOS** | `Honk` (arm64, macOS) | **Verified (Primary)** | `lsof -t` lock inspection, `tmux` run-shell env injection, `open -R` / `pbcopy` transcript actions, `~/.local/bin` & `~/.local/opt` release symlinks. |
| **FreeBSD** | `L590` (FreeBSD) | **Verified / In-Scope** | POSIX `/bin/sh` safe command quoting (`printf` not `print`), `freebsd_lock_holder` fallback (no `lsof` assumption), standard `flock(2)` semantics, `~/.local/bin` PATH resolution. |
| **Linux** | Portable (x86_64/arm64) | **Portable / Unverified** | Should work with standard `tmux >= 3.2`, Python `>= 3.10`, `lsof` or `/proc` lock inspection, and XDG directories; requires live suite verification before claiming Verified status. |

### Mandatory Invariants
- Shell snippets generated for tmux panes **MUST** be POSIX `/bin/sh`-compatible (`printf` instead of zsh `print`, `command -v` instead of `which` in shell scripts).
- Platform-specific integrations (Finder `open -R`, `pbcopy`) **MUST** degrade cleanly with an explicit message on non-macOS hosts.

---

## 8. Dependency Direction & Ownership Boundaries

```
  hermes-agent (core runtime, SessionDB, processes.json, hermes stop|restart|reap)
       ▲  (read-only artifact inspection + delegated lifecycle CLI)
       │
  hermes-tmux-workspace (tmux orchestration, agents overview, hx:processes, hx:* launchers)
       │  (launches via contracts/apps-registry.v1.json)
       ├──► hermes-terminal-env (hxmail, hxmail-sync -> hx:mail)
       ├──► hermes-testbench    (testbench tui, visual/layout regression -> hx:testbench)
       └──► rea                 (rea CLI -> hx:rea)
```

### Mandatory Invariants
- `hermes-tmux-workspace` **MUST** remain a read-only side-car over `hermes-agent` artifacts (ADR-0001). `hermes-agent` **MUST NOT** depend on `hermes-tmux-workspace`.
- Leaf applications (`hxmail`, `testbench`, `rea`) **MUST NOT** depend on `hermes-tmux` at runtime; they run standalone and integrate via CLI/TUI contracts (`tui-tokens.v1.json`, `apps-registry.v1.json`).

---

## 9. Incremental Adoption Plan

`hxmail` and `hx:agents` are the primary visual and interaction references for the ecosystem. `hx:processes`, `testbench`, and future `hx:*` applications migrate toward their reconciled standard (`docs/TUI-DESIGN-SYSTEM.md`, `contracts/tui-tokens.v1.json`) without regressing mature `hxmail` or `hx:agents` workflows.

1. **Phase 1 — Contracts & Naming (Current)**: Land `ECOSYSTEM-STANDARD.md`, `TUI-DESIGN-SYSTEM.md`, `contracts/tui-tokens.v1.json`, and `contracts/apps-registry.v1.json`. Audit all `hx:*` window names and `AUX_ROLES`.
2. **Phase 2 — Token & CLI Conformance**:
   - `hermes_tmux`: Preserve `hx:agents` (`render.py`, `watch.py`) as a primary reference while migrating `hx:processes` (`processes.py`) and shared `tui` helpers onto `tui-tokens.v1.json`; drive `_aux_command` metadata from `apps-registry.v1.json`.
   - `hxmail` (Rust/ratatui): Preserve mature `hxmail` (`render.rs`, `app.rs`) ergonomics while keeping palette constants and state glyphs aligned with `tui-tokens.v1.json`.
   - `testbench`: Adopt 4-band layout, state vocabulary, and `--json` schema versioning.
3. **Phase 3 — Cross-Repo Regression & Verification**: Add TestBench visual/layout regression assertions against `tui-tokens.v1.json` (Unicode + ASCII + `NO_COLOR` + narrow/wide widths) and run cross-platform smoke checks on macOS (`Honk`) and FreeBSD (`L590`).
