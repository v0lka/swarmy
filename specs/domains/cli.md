# CLI

## Purpose

The `swarmy` command-line entry point: argparse-only (no CLI framework),
it resolves the session configuration fail-fast, prepares the session
folder, and launches the operator console — or the start screen when
invoked with no arguments. It is the composition root that injects the
report tool factory and owns every typed start failure.

## Key Files

- `src/swarmy/cli.py` — the parser, the dispatch, the launch paths, the
  goal-file resolution, the secrets copy, the D49 existing-session flow.
- `src/swarmy/__main__.py` — `python -m swarmy` delegates to `main()`.
- `src/swarmy/__init__.py` — `__version__` (the `--version` string).
- `src/swarmy/core/config.py` — `SessionConfig.load`,
  `load_secrets`, `write_secrets`; see
  [configuration.md](configuration.md).
- `src/swarmy/core/session.py` — `Session.open` / `Session.resume` /
  `close`; `SessionExistsError` (the D49 trigger).
- `src/swarmy/tui/welcome.py` — the start screen and the existing-session
  dialog the CLI drives; see [tui/start-screen.md](tui/start-screen.md).

## Core Types

The argparse surface (exact flags — enforced by `tests/unit/test_cli.py`
and `tests/unit/test_cli_full.py`):

| Flag | Kind | Meaning |
| --- | --- | --- |
| `session-config.yaml` | positional, optional | the session config (YAML); starts a new session |
| `--agents-dir PATH` | repeatable (`append`) | user module directory; overrides the config `agents_dirs` |
| `--profile` | choice `paranoid` \| `normal` \| `yolo` | HITL strictness; overrides the config profile |
| `--mode` | choice `interactive` \| `mission` | orchestrator autonomy; overrides the config mode |
| `--model PROVIDER:MODEL` | string | orchestrator model id; overrides the config model (the only flag honored with `--resume`) |
| `--session-dir PATH` | string | session folder to create (default: `swarmy-session` next to the config) |
| `--goal-file PATH` | string | UTF-8 text file with the opening goal (default: `goal.md` next to the config when present; never with `--resume`) |
| `--resume SESSION_DIR` | string | resume the folder created by an earlier run — rebuilt from its own `session.yaml` |
| `--version` | `action="version"` | prints `swarmy <version>` and exits |

Constants and helpers (full signatures in `src/swarmy/cli.py`):
`DEFAULT_SESSION_DIR_NAME = "swarmy-session"` and
`GOAL_FILE_NAME = "goal.md"`; `default_session_dir(config_path)` resolves
`<config dir>/swarmy-session` absolute (D51 — never the cwd); `main(argv)`
returns the exit code; `_fail(problems)` prints one `error: <problem>`
stderr line per problem and returns 2; `_has_terminal()` = stdin and
stdout both `isatty()`. `_start_error_types()` — the closed set the
launch paths render instead of a traceback: `SessionError`,
`ModuleLoadError`, `SecretsConfigError`, `ToolRegistryError`,
`DatabaseSchemaError`.

## Flow

```text
main(argv)
  ├─ --resume given:
  │    conflict checks → usage errors, exit 2:
  │      · a positional config path
  │      · --goal-file (the goal is already in the journal)
  │      · any of --profile / --mode / --agents-dir / --session-dir
  │        (a resumed session is rebuilt from its own session.yaml;
  │         only --model applies — never a silent fallback)
  │    else _resume → _launch_resume(session_dir, args.model)
  │         Session.resume(session_dir, model=…, report_tool_factory=…)
  │         failures → _fail("session could not be resumed: …") · no goal auto-start
  ├─ no config argument → _welcome (the start screen; see tui/start-screen.md)
  │    no terminal → error line, exit 2
  │    a chosen path → _open_config(chosen)  (same fail-fast path as below)
  │    exit / cancelled → exit 0
  └─ config given → _open → _open_config(config_path, …)
       ├─ session_dir = --session-dir or default_session_dir(config_path)
       ├─ SessionConfig.load(cli_overrides={profile, mode, model, agents_dirs},
       │                     config_path=…)          # CLI → file → defaults
       │    ConfigError → _fail(problems)            # exit 2, no UI
       ├─ _resolve_opening_goal(goal_file, config_path)
       │    --goal-file: must be a file; else the convention goal.md next
       │    to the config when present; unreadable / non-UTF-8 / empty →
       │    ConfigError (fail-fast BEFORE the session folder is created)
       ├─ secrets: load_secrets(<config dir>/secrets.yaml) when present
       │    SecretsConfigError → _fail
       └─ _launch_fresh(config, session_dir, secrets, opening_goal, model)
            ├─ Session.open(config=…, session_dir=…, secrets=…,
            │               report_tool_factory=make_generate_report_tool)
            │    ├─ SessionExistsError (memory.sqlite already there):
            │    │    no terminal → _fail (exit 2)
            │    │    else ask_existing_session(session_dir, archive)
            │    │      None (cancel)      → exit 0, nothing changed
            │    │      RESUME (continue)  → _launch_resume(session_dir, model)
            │    │      ANEW (start anew)  → rename session_dir to the
            │    │                            timestamped sibling archive
            │    │                            (<name>-YYYYMMDD-HHMMSS, nothing
            │    │                            deleted) and retry the open
            │    └─ other _start_error_types() → _fail("session could not be opened: …")
            ├─ _persist_secrets(session_dir, secrets)   # write_secrets, mode 600
            │    (after the dialog — a continued/cancelled session keeps
            │     its own secrets.yaml)
            └─ _run_console(session, opening_goal)
                 SwarmyTui(session, opening_goal=…).run_async()
                 finally: session.close() · exit 0
```

The dispatch, exit codes, the D49 dialog branches, the goal-file rules and
the typed start errors are enforced end-to-end by
`tests/unit/test_cli_full.py`. The `--goal-file` / `goal.md` text becomes
the console's `opening_goal`: `SwarmyTui` journals it as the first
`OperatorMessage` on mount, so the mission starts without typing.
`--resume` never auto-starts (the goal of the earlier run is already in
the journal). Without a goal file the console waits for the chat.

## Invariants

- The CLI is a thin wrapper: every domain decision belongs to the fail-fast
  core; a config problem never opens the UI (one aggregated report, exit 2,
  the `_fail` style) — enforced by `tests/unit/test_cli_full.py` and
  `tests/unit/core/test_config.py`.
- `_fail` reports each problem as one `error: <problem>` stderr line and
  returns 2 — the same shape the CLI's own usage errors and the typed start
  errors use.
- Exit codes: `0` normal exit (including a cancelled start screen or
  existing-session dialog), `2` usage errors, fail-fast problems and the
  no-terminal guard.
- `--resume` honors only `--model`; combining it with a config path,
  `--goal-file` or any fresh-start override is a usage error — never a
  silent fallback to the snapshotted values.
- Without `--session-dir` the session folder is `swarmy-session` **beside
  the session config** (D51), resolved absolute — never relative to the
  working directory.
- Operator secrets are copied from the config directory into the session
  folder as `secrets.yaml` (mode 600) only after the fresh session is
  known to be fresh (post-dialog); a continued or cancelled session keeps
  its own file untouched.
- The L0-touching imports (`core.session` → engine → deepagents/LangChain)
  are lazy, inside the launch paths: `main` with no arguments opens the
  start screen without pulling the L0 stack into the process, and
  `--help`/`--version` never import it — enforced by
  `test_cli_help_and_bare_start_pull_no_textual_or_l0` and
  `test_cli_does_not_import_l0_stack` (`tests/unit/test_cli.py`).
- The existing-session dialog never deletes anything: "start anew" is a
  rename to a timestamped sibling; a failed rename is reported and nothing
  is opened (the fresh open never runs against the old database).
- The console launch always releases the session: `session.close()` in a
  `finally` around `run_async()`.
- The environment contributes nothing: no `swarmy` environment variables,
  terminal presence probed via the TTY — enforced by
  `test_no_source_reads_environment_variables`
  (`tests/unit/test_architecture.py`).

## Configuration

The CLI has no configuration of its own — it is flags plus the
[session config document](configuration.md). The resolution order it
applies is CLI flags → file → code defaults (an unpassed flag, value
`None`, never shadows the file).

## Extension Points

- A new CLI flag that overrides a config field: add it to `build_parser`,
  pass it into `cli_overrides` in `_open_config` — `SessionConfig.load`
  already merges by top-level section name. `--resume` compatibility must
  be decided (honored or rejected, never silently dropped).
- A new typed start failure: add the exception to `_start_error_types()`
  — the launch paths then render it instead of a traceback.

## Related Specs

- [configuration.md](configuration.md) — the `SessionConfig` resolution
  chain, `secrets.yaml`, the audit snapshot.
- [tui/README.md](tui/README.md) — the console the CLI launches.
- [tui/start-screen.md](tui/start-screen.md) — the no-argument start
  screen and the D49 dialog the fresh path drives.
- [session/README.md](session/README.md) — `Session.open` /
  `resume` / `close` and the composition the CLI triggers.
- [report.md](report.md) — `make_generate_report_tool`, the
  composition-root injection the CLI performs (RD-7).
