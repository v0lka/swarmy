# Start Screen

## Role

The pre-console surface: the animated-logo start menu `swarmy` opens with
no arguments, its config picker and user-guide screens, and the
existing-session dialog the CLI runs before composing a session.

## Key Files

- `src/swarmy/tui/welcome.py` — everything: `SwarmyHome`, `LogoWidget`,
  `ConfigPickerScreen`, `UserGuideScreen`, `ExistingSessionApp` /
  `ExistingSessionScreen`, `ask_existing_session`, `WelcomeError`, the
  resource resolvers.
- `src/swarmy/cli.py` — the driver: `_welcome` / `_run_home` (the start
  screen), `_ask_existing_session` (the dialog), `_open_config` (the
  shared fail-fast open path); see [../cli.md](../cli.md).
- `resources/logo.ascii` — the logo glyphs (packaged resource).
- `docs/userguide.md` — the operator guide rendered by the Help item.

## Behavior

Surface behavior is pinned by `tests/unit/tui/test_welcome.py` and the
start-screen scenarios in `tests/unit/test_cli_full.py` (no-argument
start, D49 dialog continue/anew/cancel, no-terminal guard).

### SwarmyHome — the start menu

A Textual app of its own (`App[Path | None]`), run **before** the console;
`run_async` returns the chosen session-config path, or `None` when the
operator exits. `swarmy` without arguments opens it instead of printing
help — `--help` is the only way to print the argparse reference.

- Bindings: `1` → New scan, `2` → Help, `3` → Exit (all `priority`), plus
  `ctrl+q` → quit. `AUTO_FOCUS` is `#home-menu`, so ↑/↓ + `enter` work at
  once; the menu is an `OptionList` of `1  New scan`, `2  Help`,
  `3  Exit`.
- Footer hint: `↑/↓ select · enter open · 1 new scan · 2 help · 3 exit ·
  ctrl+q quit`.
- **New scan** pushes `ConfigPickerScreen`; a chosen path ends the app
  with it, `None` returns to the menu. The CLI then resolves that file
  through exactly the same fail-fast path (`_open_config`) as the
  positional `swarmy <config>`.
- **Help** pushes `UserGuideScreen`; a missing/unreadable guide is a
  `WelcomeError` toast, the menu stays.
- **Exit** (and `ctrl+q`) end the app with `None` — process exit 0.

`LogoWidget` renders `resources/logo.ascii` as a per-glyph Rich `Text` —
the "swarm of particles" effect: a ~5 fps timer re-rolls every glyph's
shade of red within ±10 % of the base red and moves a random twentieth of
the glyphs one cell in a random direction (the previous movers return
home at the start of the next frame; glyphs never overlap). The
`CenterMiddle` container centers the content-sized block. Exact constants
(frame seconds, shade count) live in `src/swarmy/tui/welcome.py`.

### ConfigPickerScreen — the "new scan" dialog

A `ModalScreen[Path | None]` with a framed box: title
`Select a session configuration`, a path `Input`, a `_YamlDirectoryTree`
(a `DirectoryTree` filtered to directories and `*.yaml`/`*.yml` only),
`Select` / `Cancel` buttons, an inline error line and a hint
(`↑/↓ navigate · enter choose a file · tab path input · esc cancel`).
The tree opens at the CLI's `start_dir` (the cwd by default; the home
directory if that is gone).

Confirming a path validates it in the dialog — a missing file, a
directory or a non-YAML suffix is an inline error, the dialog stays open;
a valid choice is `dismiss`ed as an absolute resolved path. `escape` /
`Cancel` dismiss with `None` (back to the menu). Selecting a file in the
tree mirrors it into the input and confirms at once; `enter` in the input
confirms the typed path (expanded `~`).

### UserGuideScreen

A full-screen `Screen[None]` rendering `docs/userguide.md` through
Textual's `MarkdownViewer` (no table of contents), styled in the console
palette (`$title` headings, `$surface` quotes/fences). `escape` / `q`
pop back to the menu; the viewer takes the focus so the arrow/paging keys
scroll it.

### The existing-session dialog (D49)

When a fresh start finds a session database already in the session
folder, the CLI runs `ask_existing_session(session_dir, archive=…)` —
`ExistingSessionApp`, a one-screen app whose default screen is the
`ExistingSessionScreen` modal. The choice is
`ExistingSessionChoice.RESUME` ("continue the existing session" — the
`--resume` path) or `ExistingSessionChoice.ANEW` ("start a new session
in the same folder"):

- Buttons: `Continue existing session` (primary) / `Start session anew`
  (warning); keys `1` → continue, `2` → anew, `escape` / `ctrl+q` →
  cancel (open nothing, change nothing on disk).
- The dialog states the folder in question and that **start anew moves the
  existing folder to `<archive-name>` — nothing is deleted** (the CLI's
  timestamped sibling, `swarmy-session-YYYYMMDD-HHMMSS`).
- `Continue` resumes from the folder's own `session.yaml` — no goal
  auto-start; the CLI re-enters its resume path with the `--model`
  override preserved.

### Resource resolution and errors

Resources are resolved in both packaging layouts: the installed package
(`<site-packages>/swarmy/resources`, `swarmy/docs`) first, then the
editable/src checkout (`<repo>/resources`, `<repo>/docs` — the package
root being `<repo>/src/swarmy`). A missing or unreadable resource is a
typed `WelcomeError(RuntimeError)` (logo or guide named in the message);
the CLI reports it through the fail-fast path without a traceback.

## Error Handling

- `WelcomeError` — the only typed error of the surface; the CLI renders
  it as an `error:` line, exit 2. Inside the start screen a guide load
  failure is a toast and the menu stays usable.
- The picker validates before dismissing: an invalid path is an inline
  error line, never a returned value.
- The dialog's cancel path (`None`) is a first-class outcome: nothing is
  opened, nothing on disk changes (the CLI exits 0).
- Without a terminal on stdin/stdout the CLI never starts these apps —
  it reports the terminal requirement and exits 2 (a Textual driver would
  otherwise wait forever).

## Invariants

- The start-screen apps import nothing from `swarmy.core` — only Textual,
  Rich and `tui.theme` — so the menu can run **before any config is
  resolved** and before the L0 stack is even imported (the CLI's lazy
  imports keep `main` with no arguments L0-free) — enforced by
  `test_cli_help_and_bare_start_pull_no_textual_or_l0`
  (`tests/unit/test_cli.py`) and `test_tui_imports_pull_no_core_or_l0`
  (`tests/unit/tui/test_state.py`).
- Config resolution stays in the CLI: the start screen returns a path and
  resolves nothing, so `swarmy.tui` stays inside its import boundary
  (the TUI never imports `core.config`).
- The start screen and the existing-session dialog are separate small
  apps driven by the CLI, not screens of `SwarmyTui` — the console is
  composed only for an already-open session.
- The theme is `swarmy-dark` on every surface (`register_swarmy_theme` in
  each app's constructor — registration precedes the assignment) —
  enforced by `tests/unit/tui/test_theme.py`.
- The existing-session dialog never deletes: "start anew" is a rename to
  a timestamped sibling, decided by the CLI only after the operator
  confirmed — enforced by the D49 scenarios (`tests/unit/test_cli_full.py`).
- Every menu surface answers both the mouse and the keyboard (digits
  1–3, ↑/↓ + enter, escape/cancel).

## Related Specs

- [README.md](README.md) — the console the chosen config eventually
  opens.
- [../cli.md](../cli.md) — the launch paths that drive these apps and
  consume their results.
- [../configuration.md](../configuration.md) — the fail-fast resolution
  the chosen config goes through.
- [../session/README.md](../session/README.md) — `SessionExistsError`
  (the D49 trigger) and the resume path "continue" enters.
