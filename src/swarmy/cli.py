"""Command-line entry point `swarmy` (arch §3.4, roadmap T4.1.3).

    swarmy <session-config.yaml> [--agents-dir PATH]... [--profile paranoid|normal|yolo]
           [--mode interactive|mission] [--model provider:model] [--session-dir PATH]
           [--goal-file PATH]
    swarmy --resume <session-dir> [--model provider:model]
    swarmy --version

Without arguments the start screen opens: the animated logo over the three-item
menu (new scan → the config picker, help → the user guide, exit). A config
chosen there is resolved through the same fail-fast path as the positional
argument and then opens the console. ``--help`` is the only way to print the
command-line reference.

The CLI is a thin wrapper (argparse, no CLI framework — P4): it resolves the
``SessionConfig`` (CLI flags → file → defaults, fail-fast with one report),
prepares the session folder (``--session-dir``, or by default ``swarmy-session``
**next to the session config** — D51, never relative to the working directory;
operator secrets next to the config file are copied into it as ``secrets.yaml``
mode 600) and launches :class:`SwarmyTui` — headless mode is out of scope for
v0.1. Config problems never open the UI.

``--resume`` rebuilds the session from the folder's own ``session.yaml``
snapshot (arch §13.1): only ``--model`` is honored there; combining it with a
config path, ``--goal-file`` or any fresh-start override (``--profile``,
``--mode``, ``--agents-dir``, ``--session-dir``) is a usage error (exit 2),
never a silent fallback to the snapshotted values.

The opening goal (arch §3.4): ``--goal-file PATH``, or the convention file
``goal.md`` next to the session config, is handed to the console as its
``opening_goal`` — the console journals it as the first operator message when
it mounts, so the mission starts without typing. Without a goal file the
console waits for the chat as before; ``--resume`` never auto-starts (the
goal is already in the journal). An unreadable or empty goal file is a
fail-fast problem reported before the session folder is created.

An existing session folder (D49): when a fresh start finds ``memory.sqlite``
already in the session directory, the CLI does not fail — it opens the
existing-session dialog (:mod:`swarmy.tui.welcome`, a one-screen Textual app
like the start screen): **continue the existing session** (the ``--resume``
path — the folder's own ``session.yaml``, no goal auto-start) or **start
session anew** (the old folder is moved aside to a timestamped sibling,
nothing deleted, and the fresh open is retried). ``escape`` opens nothing.
Without a terminal the typed ``SessionExistsError`` stays a fail-fast report
(exit 2), exactly as before.

The L0-touching imports (``core.session`` → engine → deepagents/LangChain)
are made lazily inside the launch paths: ``main`` with no arguments opens the
start screen without pulling the L0 stack into the process (guard test in
tests/unit/test_cli.py), and without a terminal (stdin/stdout not a TTY) it
reports the requirement and returns 2 instead of hanging on a Textual driver
that has no terminal to drive.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from argparse import Namespace
from pathlib import Path
from typing import TYPE_CHECKING

from swarmy import __version__

if TYPE_CHECKING:
    from swarmy.core.config import SecretsConfig, SessionConfig
    from swarmy.core.session import Session
    from swarmy.tui.welcome import ExistingSessionChoice

    #: The resolved-config carrier handed to the launch paths.
    LoadedConfig = tuple[SessionConfig, SecretsConfig | None]

#: Name of the session folder a fresh start creates by default **next to the
#: session config** (arch §3.4: ``--session-dir``; D51) — the same convention
#: as ``goal.md`` and ``secrets.yaml``, so the session lives where the operator
#: keeps its config, never in whatever directory the shell happened to be in.
DEFAULT_SESSION_DIR_NAME: str = "swarmy-session"

#: The convention goal file looked up next to the session config when
#: ``--goal-file`` is not given (arch §3.4): the demo launchers and the
#: headless driver use the same name, so one ``goal.md`` serves every mode.
GOAL_FILE_NAME: str = "goal.md"


def default_session_dir(config_path: Path) -> Path:
    """The session folder a fresh start creates when ``--session-dir`` is absent.

    ``<config dir>/swarmy-session`` (D51), resolved to an absolute path: the
    folder is a sibling of the session config it was started from, like the
    convention ``goal.md`` and ``secrets.yaml``, so the operator finds it where
    the config is — independent of the working directory.
    """
    return config_path.resolve().parent / DEFAULT_SESSION_DIR_NAME


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser (arch §3.4)."""
    parser = argparse.ArgumentParser(
        prog="swarmy",
        description=("Extensible agent system for authorized web-application penetration testing."),
    )
    parser.add_argument("--version", action="version", version=f"swarmy {__version__}")
    parser.add_argument(
        "config",
        nargs="?",
        metavar="session-config.yaml",
        help="path to the session config (YAML, arch §12.1); starts a new session",
    )
    parser.add_argument(
        "--agents-dir",
        action="append",
        default=[],
        metavar="PATH",
        help="user module directory (repeatable); overrides the config agents_dirs",
    )
    parser.add_argument(
        "--profile",
        choices=("paranoid", "normal", "yolo"),
        help="HITL strictness profile (arch §7.2); overrides the config profile",
    )
    parser.add_argument(
        "--mode",
        choices=("interactive", "mission"),
        help="orchestrator autonomy mode (arch §9.5); overrides the config mode",
    )
    parser.add_argument(
        "--model",
        metavar="PROVIDER:MODEL",
        help="orchestrator model id (D1); overrides the config model",
    )
    parser.add_argument(
        "--session-dir",
        metavar="PATH",
        help=(
            "session folder to create "
            f"(default: {DEFAULT_SESSION_DIR_NAME} next to the session config)"
        ),
    )
    parser.add_argument(
        "--goal-file",
        metavar="PATH",
        help=(
            "UTF-8 text file with the opening goal: the console sends it as the "
            f"first chat message when it opens (default: {GOAL_FILE_NAME} next to "
            "the session config when present; not with --resume)"
        ),
    )
    parser.add_argument(
        "--resume",
        metavar="SESSION_DIR",
        help=(
            "resume the session folder created by an earlier run (arch §13.1); "
            "the session is rebuilt from its own session.yaml — only --model applies, "
            "the fresh-start overrides are rejected"
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and dispatch; return the process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.resume is not None:
        if args.config is not None:
            print(
                "error: --resume cannot be combined with a session-config path",
                file=sys.stderr,
            )
            return 2
        if args.goal_file is not None:
            # The goal of a resumed session is already in the journal: sending
            # it again would restart the mission (arch §3.4: no auto-start on resume).
            print(
                "error: --goal-file cannot be combined with --resume "
                "(the goal is already in the session journal)",
                file=sys.stderr,
            )
            return 2
        # The fresh-start overrides have no meaning on the resume path: the
        # session is rebuilt from its own session.yaml snapshot and only
        # --model is honored (arch §13.1), so a request like `--profile
        # paranoid` would be silently dropped — a usage error instead of a
        # quiet fallback to the snapshotted values.
        dropped = [
            flag
            for flag, value in (
                ("--profile", args.profile),
                ("--mode", args.mode),
                ("--agents-dir", args.agents_dir),
                ("--session-dir", args.session_dir),
            )
            if value
        ]
        if dropped:
            print(
                "error: --resume cannot be combined with "
                + ", ".join(dropped)
                + " (a resumed session is rebuilt from its own session.yaml; "
                "only --model applies)",
                file=sys.stderr,
            )
            return 2
        return _resume(args)
    if args.config is None:
        return _welcome()
    return _open(args)


def _fail(problems: list[str]) -> int:
    """Report one fail-fast problem list (arch §4.5 style) without the UI."""
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    return 2


def _has_terminal() -> bool:
    """Whether a Textual driver has a terminal on both stdin and stdout.

    The start screen and the existing-session dialog need one: without it (a
    pipe, CI, a test capture) the driver would wait forever for input that
    never arrives, so the CLI reports and exits instead of starting it.
    """
    return sys.stdin.isatty() and sys.stdout.isatty()


def _welcome() -> int:
    """Open the start screen for a no-argument launch.

    The Textual driver needs a terminal on both stdin and stdout: without one
    (a pipe, CI, a test capture) it would wait forever for input that never
    arrives, so the requirement is reported instead (exit 2). ``--help`` stays
    the only way to print the command-line reference.
    """
    if not _has_terminal():
        print(
            "error: the operator console requires a terminal; "
            "run swarmy --help for the command-line reference",
            file=sys.stderr,
        )
        return 2
    from swarmy.tui.welcome import WelcomeError

    try:
        chosen = asyncio.run(_run_home())
    except WelcomeError as exc:
        return _fail([str(exc)])
    if chosen is None:
        return 0
    return _open_config(chosen)


async def _run_home() -> Path | None:
    """Run the start screen; ``None`` means the operator exited without a scan."""
    from swarmy.tui.welcome import SwarmyHome  # lazy: textual only, no L0

    return await SwarmyHome().run_async()


def _resolve_opening_goal(goal_file: str | None, config_path: Path) -> str | None:
    """Resolve the opening goal of a fresh session (arch §3.4).

    ``--goal-file`` is explicit and must point at a file; without it the
    convention file ``goal.md`` next to the session config is used when
    present. ``None`` means "no auto-start": the operator types the goal in
    the chat. A present-but-unreadable, non-UTF-8 or empty file is a
    fail-fast ``ConfigError`` — resolved before the session folder exists.
    """
    from swarmy.core.config import ConfigError  # lazy: see _open

    if goal_file is not None:
        path = Path(goal_file)
        if not path.is_file():
            raise ConfigError([f"goal file not found: {path}"])
    else:
        path = config_path.resolve().parent / GOAL_FILE_NAME
        if not path.is_file():
            return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError([f"goal file {path} is unreadable: {exc}"]) from exc
    goal = text.strip()
    if not goal:
        raise ConfigError([f"goal file {path} is empty"])
    return goal


def _open(args: Namespace) -> int:
    """Resolve the config (fail-fast) and launch the console on a fresh session.

    Without ``--session-dir`` the folder is the default **next to the config**
    (:func:`default_session_dir`, D51) — resolved inside :func:`_open_config`,
    which the start screen's "new scan" shares.
    """
    return _open_config(
        Path(args.config),
        session_dir=Path(args.session_dir) if args.session_dir else None,
        profile=args.profile,
        mode=args.mode,
        model=args.model,
        agents_dirs=[Path(item) for item in args.agents_dir],
        goal_file=args.goal_file,
    )


def _open_config(
    config_path: Path,
    *,
    session_dir: Path | None = None,
    profile: str | None = None,
    mode: str | None = None,
    model: str | None = None,
    agents_dirs: list[Path] | None = None,
    goal_file: str | None = None,
) -> int:
    """Resolve one session config (fail-fast) and launch the console.

    Shared by the positional-config path (``swarmy <config>``) and the start
    screen's "new scan" item: the chosen file goes through exactly the same
    config validation, secrets copy and goal-file resolution. ``session_dir``
    ``None`` (no ``--session-dir``) is the default beside the config
    (:func:`default_session_dir`, D51).
    """
    from swarmy.core.config import (
        ConfigError,
        SecretsConfigError,
        SessionConfig,
        load_secrets,
    )

    if session_dir is None:
        session_dir = default_session_dir(config_path)

    overrides: dict[str, object] = {
        "profile": profile,
        "mode": mode,
        "model": model,
        "agents_dirs": agents_dirs or None,
    }
    try:
        config = SessionConfig.load(cli_overrides=overrides, config_path=config_path)
        # The goal file is part of the session's declared inputs: its problems
        # surface in the same fail-fast report, before any folder is created.
        opening_goal = _resolve_opening_goal(goal_file, config_path)
    except ConfigError as exc:
        return _fail(list(exc.problems))
    secrets: SecretsConfig | None = None
    candidate = config_path.resolve().parent / "secrets.yaml"
    if candidate.is_file():
        try:
            secrets = load_secrets(candidate)
        except SecretsConfigError as exc:
            return _fail(list(exc.problems))
    # The secrets are persisted into the folder by the fresh open itself —
    # after the existing-session dialog (D49), so a session that is continued
    # or cancelled keeps its own secrets.yaml untouched.
    return asyncio.run(_launch_fresh(config, session_dir, secrets, opening_goal, model=model))


def _resume(args: Namespace) -> int:
    """Resume an existing session folder (arch §13.1) and launch the console."""
    return asyncio.run(_launch_resume(Path(args.resume), args.model))


def _start_error_types() -> tuple[type[Exception], ...]:
    """Build the start-failure catch set (#30, arch §4.5: one report, exit 2, no UI).

    The closed set of aggregated start failures the CLI renders instead of a
    raw traceback: ``SessionError`` (typed session-open/resume failures),
    ``ModuleLoadError`` (the loader's aggregate report), ``SecretsConfigError``
    (unreadable/invalid ``secrets.yaml`` — also on the resume path, which
    loads it after ``Session.resume``), ``ToolRegistryError`` (toolset
    registration inside session composition) and ``DatabaseSchemaError``
    (a session folder written by a newer schema, #30 — the typed successor
    of the bare ``RuntimeError``). Imported lazily beside
    ``Session`` so ``main`` with no arguments still keeps the L0 stack out of
    the process.
    """
    from swarmy.core.config import SecretsConfigError
    from swarmy.core.database import DatabaseSchemaError
    from swarmy.core.session import SessionError
    from swarmy.modules.registry import ModuleLoadError
    from swarmy.tools.registry import ToolRegistryError

    return (
        SessionError,
        ModuleLoadError,
        SecretsConfigError,
        ToolRegistryError,
        DatabaseSchemaError,
    )


def _persist_secrets(session_dir: Path, secrets: SecretsConfig | None) -> None:
    """Copy the operator secrets into the fresh session folder (mode 600).

    Persisted there so `--resume` finds them on another machine (arch
    §3.3/§12.3). Called once the folder is known to be a fresh session — after
    the existing-session dialog (D49) — so a session that is continued or
    cancelled keeps its own ``secrets.yaml``.
    """
    if secrets is None:
        return
    from swarmy.core.config import write_secrets

    session_dir.mkdir(parents=True, exist_ok=True)
    write_secrets(session_dir / "secrets.yaml", secrets)


def _archive_target(session_dir: Path) -> Path:
    """Where "start anew" moves an existing session folder (D49).

    A timestamped sibling (``swarmy-session-20260102-030405``): the old
    journal, evidence and report stay on disk, in the operator's sight.
    """
    return session_dir.with_name(f"{session_dir.name}-{time.strftime('%Y%m%d-%H%M%S')}")


def _archive_session_dir(session_dir: Path, archive: Path) -> str | None:
    """Move an existing session folder to ``archive``; ``None`` = done, else the problem.

    A rename, not a delete (D49). A failure (a name clash, permissions) is
    reported and nothing is opened: the fresh open must never run against the
    old database.
    """
    try:
        session_dir.rename(archive)
    except OSError as exc:
        return f"cannot move the existing session folder {session_dir} to {archive}: {exc}"
    return None


async def _ask_existing_session(session_dir: Path, archive: Path) -> ExistingSessionChoice | None:
    """Run the existing-session dialog (lazy: textual only, no L0); ``None`` = cancelled."""
    from swarmy.tui.welcome import ask_existing_session

    return await ask_existing_session(session_dir, archive=archive)


async def _open_fresh(
    config: SessionConfig, session_dir: Path, secrets: SecretsConfig | None
) -> Session:
    """``Session.open`` with the production report tool — the one fresh-open call."""
    from swarmy.core.session import Session
    from swarmy.report.generator import make_generate_report_tool

    return await Session.open(
        config=config,
        session_dir=session_dir,
        secrets=secrets,
        report_tool_factory=make_generate_report_tool,
    )


async def _launch_fresh(
    config: SessionConfig,
    session_dir: Path,
    secrets: SecretsConfig | None,
    opening_goal: str | None = None,
    model: str | None = None,
) -> int:
    """Compose the session on the app's event loop and run the console.

    ``opening_goal`` (arch §3.4) is handed to the console, which journals it
    as the first operator message on mount — the mission starts by itself.
    ``model`` (the ``--model`` override) is already folded into ``config`` for
    the fresh path; it is carried for the one branch that leaves the config
    behind — "continue the existing session" (D49) resumes from the folder's
    own ``session.yaml`` and would otherwise lose the override.

    A folder that already holds a session database (``SessionExistsError``)
    is not a fail-fast exit when a terminal is available (D49): the
    existing-session dialog asks whether to **continue** it (the ``--resume``
    path, no goal auto-start) or to **start anew** — the old folder is moved
    aside to a timestamped sibling, nothing deleted, and the fresh open is
    retried. Without a terminal the typed error is reported as before (exit
    2); cancelling opens nothing (exit 0, like the start screen's exit).
    """
    from swarmy.core.session import SessionExistsError
    from swarmy.tui.welcome import ExistingSessionChoice

    try:
        session = await _open_fresh(config, session_dir, secrets)
    except SessionExistsError as exc:
        if not _has_terminal():
            return _fail([f"session could not be opened: {exc}"])
        archive = _archive_target(session_dir)
        choice = await _ask_existing_session(session_dir, archive)
        if choice is None:
            return 0  # cancelled: nothing is opened, nothing on disk changed
        if choice is ExistingSessionChoice.RESUME:
            return await _launch_resume(session_dir, model)
        problem = _archive_session_dir(session_dir, archive)
        if problem is not None:
            return _fail([f"session could not be opened: {problem}"])
        try:
            session = await _open_fresh(config, session_dir, secrets)
        except _start_error_types() as retry_exc:
            return _fail([f"session could not be opened: {retry_exc}"])
    except _start_error_types() as exc:
        return _fail([f"session could not be opened: {exc}"])
    _persist_secrets(session_dir, secrets)
    return await _run_console(session, opening_goal=opening_goal)


async def _launch_resume(session_dir: Path, model: str | None) -> int:
    """Resume the session on the app's event loop and run the console.

    No opening goal on this path: the goal of the earlier run is already in
    the journal, and re-sending it would restart the mission (arch §3.4).
    """
    from swarmy.core.session import Session  # lazy: L0 out of help
    from swarmy.report.generator import make_generate_report_tool

    try:
        session = await Session.resume(
            session_dir=session_dir,
            model=model,
            report_tool_factory=make_generate_report_tool,
        )
    except _start_error_types() as exc:
        return _fail([f"session could not be resumed: {exc}"])
    return await _run_console(session)


async def _run_console(session: Session, *, opening_goal: str | None = None) -> int:
    """Run SwarmyTui on the current loop; guarantee the session release."""
    from swarmy.tui.app import SwarmyTui

    app = SwarmyTui(session, opening_goal=opening_goal)
    try:
        await app.run_async()
    finally:
        await session.close()
    return 0


__all__ = ["build_parser", "main"]
