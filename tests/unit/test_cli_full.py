"""T4.1.3 acceptance: CLI fail-fast behavior — config problems never open the UI."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from swarmy import cli
from swarmy.tui.app import SwarmyTui

pytestmark = pytest.mark.unit


@pytest.fixture
def guard_ui(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Fail the test if the console would launch (config errors must not)."""
    launched: list[bool] = []

    async def fake_run_async(self: SwarmyTui, *args: object, **kwargs: object) -> None:
        launched.append(True)
        raise AssertionError("the UI must not open on a config error")

    monkeypatch.setattr(SwarmyTui, "run_async", fake_run_async)
    return launched


def _write_config(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_missing_config_file_fails_fast(tmp_path: Path, guard_ui: list[bool]) -> None:
    """A missing config path exits 2 with a report; the UI never opens."""
    code = cli.main([str(tmp_path / "absent.yaml")])
    assert code == 2
    assert guard_ui == []


def test_invalid_config_field_fails_fast(tmp_path: Path, guard_ui: list[bool]) -> None:
    """Every validation problem is reported; exit 2 before any UI work."""
    config = _write_config(
        tmp_path / "bad.yaml",
        "target:\n  base_url: 'http://127.0.0.1:9/'\nprofile: reckless\n",
    )
    code = cli.main([str(config)])
    assert code == 2
    assert guard_ui == []


def test_resume_and_config_are_mutually_exclusive(tmp_path: Path) -> None:
    """`--resume` combined with a config path is a usage error (exit 2)."""
    code = cli.main(["--resume", str(tmp_path), str(tmp_path / "x.yaml")])
    assert code == 2


def test_unknown_session_dir_resume_fails_fast(tmp_path: Path, guard_ui: list[bool]) -> None:
    """Resuming an empty folder exits 2 (no memory.sqlite to open)."""
    code = cli.main(["--resume", str(tmp_path / "not-a-session")])
    assert code == 2
    assert guard_ui == []


def test_help_shows_the_full_session_syntax(capsys: pytest.CaptureFixture[str]) -> None:
    """`--help` documents every flag of arch §3.4."""
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for flag in (
        "--agents-dir",
        "--profile",
        "--mode",
        "--model",
        "--session-dir",
        "--goal-file",
        "--resume",
        "--version",
    ):
        assert flag in out, f"missing {flag} in --help"


# ---------------------------------------------------------------------------
# Opening goal (arch §3.4): --goal-file / goal.md next to the config.
# Fail-fast before the session folder exists; never on --resume.
# ---------------------------------------------------------------------------


def test_goal_file_with_resume_is_a_usage_error(tmp_path: Path) -> None:
    """``--goal-file`` + ``--resume`` is a usage error: the goal is already journaled."""
    code = cli.main(["--resume", str(tmp_path), "--goal-file", str(tmp_path / "goal.md")])
    assert code == 2


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--profile", "paranoid"),
        ("--mode", "mission"),
        ("--agents-dir", "modules"),
        ("--session-dir", "other-session"),
    ],
)
def test_fresh_start_overrides_with_resume_are_usage_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str, value: str
) -> None:
    """A fresh-start override next to ``--resume`` is rejected, never silently dropped.

    The resumed session is rebuilt from its own ``session.yaml`` (only ``--model``
    applies), so ``--profile paranoid`` on this path would quietly fall back to
    the snapshotted profile — the CLI reports the combination instead (exit 2).
    """
    code = cli.main(["--resume", str(tmp_path), flag, value])
    assert code == 2
    assert flag in capsys.readouterr().err


def test_resume_with_model_override_still_dispatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--model`` is the one override the resume path honors (arch §13.1)."""
    resumed: list[tuple[Path, str | None]] = []

    async def fake_resume(session_dir: Path, model: str | None) -> int:
        resumed.append((session_dir, model))
        return 0

    monkeypatch.setattr(cli, "_launch_resume", fake_resume)
    code = cli.main(["--resume", str(tmp_path), "--model", "openai:gpt-4o"])
    assert code == 0
    assert resumed == [(tmp_path, "openai:gpt-4o")]


def test_missing_explicit_goal_file_fails_fast(
    tmp_path: Path, guard_ui: list[bool], capsys: pytest.CaptureFixture[str]
) -> None:
    """An explicit ``--goal-file`` that does not exist exits 2 before any UI or folder."""
    config = _write_minimal_config(tmp_path / "session.yaml")
    session_dir = tmp_path / "s"
    code = cli.main(
        [str(config), "--session-dir", str(session_dir), "--goal-file", str(tmp_path / "absent.md")]
    )
    assert code == 2
    assert guard_ui == []
    assert "goal file not found" in capsys.readouterr().err
    assert not session_dir.exists()


def test_empty_goal_file_fails_fast(
    tmp_path: Path, guard_ui: list[bool], capsys: pytest.CaptureFixture[str]
) -> None:
    """An empty goal file (explicit or conventional) is a configuration error."""
    config = _write_minimal_config(tmp_path / "session.yaml")
    (tmp_path / "goal.md").write_text("   \n", encoding="utf-8")
    code = cli.main([str(config), "--session-dir", str(tmp_path / "s")])
    assert code == 2
    assert guard_ui == []
    err = capsys.readouterr().err
    assert "goal file" in err
    assert "is empty" in err


def test_unreadable_goal_file_fails_fast(
    tmp_path: Path, guard_ui: list[bool], capsys: pytest.CaptureFixture[str]
) -> None:
    """A non-UTF-8 goal file is reported as unreadable (exit 2, no UI)."""
    config = _write_minimal_config(tmp_path / "session.yaml")
    (tmp_path / "goal.md").write_bytes(b"\xff\xfe\x00bad")
    code = cli.main([str(config), "--session-dir", str(tmp_path / "s")])
    assert code == 2
    assert guard_ui == []
    assert "unreadable" in capsys.readouterr().err


def test_resolve_opening_goal_convention_and_override(tmp_path: Path) -> None:
    """``goal.md`` next to the config is the default; ``--goal-file`` wins; absent = None."""
    (tmp_path / "demo").mkdir()
    config = _write_minimal_config(tmp_path / "demo" / "session.yaml")
    assert cli._resolve_opening_goal(None, config) is None  # no goal.md yet
    (tmp_path / "demo" / "goal.md").write_text("  map the API, then test XSS  \n", encoding="utf-8")
    assert cli._resolve_opening_goal(None, config) == "map the API, then test XSS"
    override = tmp_path / "other.md"
    override.write_text("only the login form", encoding="utf-8")
    assert cli._resolve_opening_goal(str(override), config) == "only the login form"


# ---------------------------------------------------------------------------
# #30: the CLI renders the closed set of typed start failures (exit 2, no UI).
# ---------------------------------------------------------------------------


def _write_minimal_config(path: Path) -> Path:
    path.write_text(
        "target:\n  base_url: 'https://target.example.com'\n",
        encoding="utf-8",
    )
    return path


def test_broken_module_report_not_traceback(
    tmp_path: Path,
    guard_ui: list[bool],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken module gives the aggregated loader report, exit 2, no UI."""
    from swarmy.modules.registry import ModuleLoadError

    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    _write_minimal_config(tmp_path / "session.yaml")
    monkeypatch.setattr(
        "swarmy.core.session.Session.open",
        _raise_on_open(ModuleLoadError(["  - module loading failed, 1 problem(s):\n  - boom"])),
    )
    code = cli.main(
        [
            str(tmp_path / "session.yaml"),
            "--agents-dir",
            str(agents_dir),
            "--session-dir",
            str(tmp_path / "s"),
        ]
    )
    assert code == 2
    assert guard_ui == []
    err = capsys.readouterr().err
    assert "session could not be opened" in err
    assert "module loading failed" in err


def test_resume_with_corrupt_secrets_is_rendered(
    tmp_path: Path,
    guard_ui: list[bool],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resume surfaces SecretsConfigError through the same fail-fast report (#30)."""
    from swarmy.core.config import SecretsConfigError

    _write_minimal_config(tmp_path / "session.yaml")
    monkeypatch.setattr(
        "swarmy.core.session.Session.resume",
        _raise_on_resume(SecretsConfigError(["secrets file x: not valid UTF-8: evil"])),
    )
    code = cli.main(["--resume", str(tmp_path)])
    assert code == 2
    assert guard_ui == []
    assert "session could not be resumed" in capsys.readouterr().err


def test_tool_registry_failure_is_rendered(
    tmp_path: Path,
    guard_ui: list[bool],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ToolRegistryError from session composition never escapes as a traceback."""
    from swarmy.tools.registry import ToolRegistryError

    _write_minimal_config(tmp_path / "session.yaml")
    monkeypatch.setattr(
        "swarmy.core.session.Session.open",
        _raise_on_open(ToolRegistryError(["duplicate tool name 'probe'"])),
    )
    code = cli.main([str(tmp_path / "session.yaml"), "--session-dir", str(tmp_path / "s")])
    assert code == 2
    assert guard_ui == []
    assert "duplicate tool name" in capsys.readouterr().err


def _raise_on_open(exc: Exception) -> object:
    """Build a ``Session.open`` stand-in raising the given start failure."""

    async def fake_open(**kwargs: object) -> object:
        raise exc

    return staticmethod(fake_open)


def _raise_on_resume(exc: Exception) -> object:
    """Build a ``Session.resume`` stand-in raising the given start failure."""

    async def fake_resume(**kwargs: object) -> object:
        raise exc

    return staticmethod(fake_resume)


# ---------------------------------------------------------------------------
# The start screen (no arguments): --help stays the only CLI reference.
# ---------------------------------------------------------------------------


def test_no_arguments_without_a_terminal_reports_and_exits_two(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No args + no TTY: no usage on stdout, a clear error on stderr, exit 2."""
    code = cli.main([])
    assert code == 2
    captured = capsys.readouterr()
    assert "usage: swarmy" not in captured.out
    assert "requires a terminal" in captured.err


def test_no_arguments_with_a_terminal_runs_the_start_screen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No args + TTY: the chosen config reaches the ordinary open path."""
    chosen = Path("/tmp/chosen-session.yaml")
    opened: list[Path] = []

    async def fake_home() -> Path | None:
        return chosen

    def fake_open(path: Path, **kwargs: object) -> int:
        opened.append(path)
        return 0

    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(cli, "_run_home", fake_home)
    monkeypatch.setattr(cli, "_open_config", fake_open)
    assert cli.main([]) == 0
    assert opened == [chosen]


def test_start_screen_exit_returns_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """The start screen exiting without a config returns 0 and opens nothing."""

    async def fake_home() -> None:
        return None

    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(cli, "_run_home", fake_home)
    monkeypatch.setattr(
        cli,
        "_open_config",
        lambda *args: pytest.fail("exit must not open a config"),
    )
    assert cli.main([]) == 0


# ---------------------------------------------------------------------------
# D49: a fresh start on a folder that already holds a session → the dialog,
# not an error. Continue = the --resume path; Start anew = archive + retry.
# ---------------------------------------------------------------------------

#: What ``Session.open`` raises for an existing folder (``_prepare_session_dir``).
_EXISTS_MESSAGE = (
    "session directory s already contains memory.sqlite; "
    "resume it with --resume or start in a fresh directory"
)


def _existing_session_dir(tmp_path: Path) -> Path:
    """A session folder that already holds a database — the D49 trigger."""
    session_dir = tmp_path / "s"
    session_dir.mkdir()
    (session_dir / "memory.sqlite").write_bytes(b"SQLite format 3\x00old session")
    return session_dir


def _open_fails_once(exc: Exception, session: object, opened: list[dict[str, object]]) -> object:
    """``Session.open`` stand-in: the first call raises ``exc``, later ones record and return."""
    calls = 0

    async def fake_open(**kwargs: object) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise exc
        opened.append(kwargs)
        return session

    return staticmethod(fake_open)


def test_existing_session_without_a_terminal_fails_fast(
    tmp_path: Path,
    guard_ui: list[bool],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No terminal for the dialog: the typed error is reported (exit 2), the folder untouched."""
    from swarmy.core.session import SessionExistsError

    config = _write_minimal_config(tmp_path / "session.yaml")
    session_dir = _existing_session_dir(tmp_path)
    monkeypatch.setattr(cli, "_has_terminal", lambda: False)
    monkeypatch.setattr(
        "swarmy.core.session.Session.open", _raise_on_open(SessionExistsError(_EXISTS_MESSAGE))
    )
    code = cli.main([str(config), "--session-dir", str(session_dir)])
    assert code == 2
    assert guard_ui == []
    err = capsys.readouterr().err
    assert "session could not be opened" in err
    assert "already contains memory.sqlite" in err
    assert (session_dir / "memory.sqlite").read_bytes().endswith(b"old session")
    assert {path.name for path in tmp_path.iterdir()} == {"session.yaml", "s"}


def test_existing_session_dialog_continue_resumes_with_the_model_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """“Continue” is the --resume path (the --model override carried); no second fresh open."""
    from swarmy.core.session import SessionExistsError
    from swarmy.tui.welcome import ExistingSessionChoice

    config = _write_minimal_config(tmp_path / "session.yaml")
    session_dir = _existing_session_dir(tmp_path)
    monkeypatch.setattr(
        "swarmy.core.session.Session.open", _raise_on_open(SessionExistsError(_EXISTS_MESSAGE))
    )
    asked: list[tuple[Path, Path]] = []
    resumed: list[tuple[Path, str | None]] = []

    async def fake_ask(session_dir: Path, archive: Path) -> ExistingSessionChoice:
        asked.append((session_dir, archive))
        return ExistingSessionChoice.RESUME

    async def fake_resume(session_dir: Path, model: str | None) -> int:
        resumed.append((session_dir, model))
        return 7

    async def no_console(*args: object, **kwargs: object) -> int:
        pytest.fail("continue must not run the fresh console")

    monkeypatch.setattr(cli, "_has_terminal", lambda: True)
    monkeypatch.setattr(cli, "_ask_existing_session", fake_ask)
    monkeypatch.setattr(cli, "_launch_resume", fake_resume)
    monkeypatch.setattr(cli, "_run_console", no_console)
    code = cli.main([str(config), "--session-dir", str(session_dir), "--model", "openai:gpt-4o"])
    assert code == 7
    assert resumed == [(session_dir, "openai:gpt-4o")]
    assert asked[0][0] == session_dir
    assert asked[0][1].parent == session_dir.parent  # the archive is a sibling
    assert asked[0][1].name.startswith("s-")
    assert (session_dir / "memory.sqlite").exists()  # the old session untouched


def test_existing_session_dialog_start_anew_archives_and_opens_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """“Start anew” moves the old folder to a timestamped sibling and opens the fresh one."""
    from swarmy.core.session import SessionExistsError
    from swarmy.tui.welcome import ExistingSessionChoice

    config = _write_minimal_config(tmp_path / "session.yaml")
    (tmp_path / "goal.md").write_text("map the API", encoding="utf-8")
    session_dir = _existing_session_dir(tmp_path)
    session = object()
    opened: list[dict[str, object]] = []
    consoles: list[tuple[object, str | None]] = []
    monkeypatch.setattr(
        "swarmy.core.session.Session.open",
        _open_fails_once(SessionExistsError(_EXISTS_MESSAGE), session, opened),
    )

    async def fake_ask(session_dir: Path, archive: Path) -> ExistingSessionChoice:
        return ExistingSessionChoice.ANEW

    async def fake_console(composed: object, *, opening_goal: str | None = None) -> int:
        consoles.append((composed, opening_goal))
        return 0

    monkeypatch.setattr(cli, "_has_terminal", lambda: True)
    monkeypatch.setattr(cli, "_ask_existing_session", fake_ask)
    monkeypatch.setattr(cli, "_run_console", fake_console)
    assert cli.main([str(config), "--session-dir", str(session_dir)]) == 0
    archives = [path for path in tmp_path.iterdir() if path.is_dir() and path.name.startswith("s-")]
    assert len(archives) == 1
    assert re.fullmatch(r"s-\d{8}-\d{6}", archives[0].name)
    # moved, not deleted: the old database rides along
    assert (archives[0] / "memory.sqlite").read_bytes().endswith(b"old session")
    assert not (session_dir / "memory.sqlite").exists()
    assert len(opened) == 1  # one retry against the freed folder
    assert opened[0]["session_dir"] == session_dir
    assert consoles == [(session, "map the API")]  # the goal auto-starts the new session


def test_existing_session_dialog_cancel_opens_nothing(
    tmp_path: Path, guard_ui: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``escape`` in the dialog opens nothing and leaves the folder untouched (exit 0)."""
    from swarmy.core.session import SessionExistsError

    config = _write_minimal_config(tmp_path / "session.yaml")
    session_dir = _existing_session_dir(tmp_path)
    monkeypatch.setattr(
        "swarmy.core.session.Session.open", _raise_on_open(SessionExistsError(_EXISTS_MESSAGE))
    )

    async def fake_ask(session_dir: Path, archive: Path) -> None:
        return None

    async def no_resume(*args: object, **kwargs: object) -> int:
        pytest.fail("cancel must not resume")

    monkeypatch.setattr(cli, "_has_terminal", lambda: True)
    # the real CLI seam runs; only the Textual app behind it is replaced
    monkeypatch.setattr("swarmy.tui.welcome.ask_existing_session", fake_ask)
    monkeypatch.setattr(cli, "_launch_resume", no_resume)
    assert cli.main([str(config), "--session-dir", str(session_dir)]) == 0
    assert guard_ui == []
    assert (session_dir / "memory.sqlite").exists()
    assert {path.name for path in tmp_path.iterdir()} == {"session.yaml", "s"}


def test_existing_session_archive_failure_never_opens_the_old_database(
    tmp_path: Path,
    guard_ui: list[bool],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A folder that cannot be moved aside is a start failure, never a fresh open."""
    from swarmy.core.session import SessionExistsError
    from swarmy.tui.welcome import ExistingSessionChoice

    config = _write_minimal_config(tmp_path / "session.yaml")
    session_dir = _existing_session_dir(tmp_path)
    clash = tmp_path / "s-clash"
    (clash / "evidence").mkdir(parents=True)  # non-empty: a rename onto it fails everywhere
    monkeypatch.setattr(
        "swarmy.core.session.Session.open", _raise_on_open(SessionExistsError(_EXISTS_MESSAGE))
    )
    monkeypatch.setattr(cli, "_archive_target", lambda folder: clash)

    async def fake_ask(session_dir: Path, archive: Path) -> ExistingSessionChoice:
        return ExistingSessionChoice.ANEW

    monkeypatch.setattr(cli, "_has_terminal", lambda: True)
    monkeypatch.setattr(cli, "_ask_existing_session", fake_ask)
    assert cli.main([str(config), "--session-dir", str(session_dir)]) == 2
    assert guard_ui == []
    assert "cannot move the existing session folder" in capsys.readouterr().err
    assert (session_dir / "memory.sqlite").exists()


def test_archive_target_is_a_timestamped_sibling(tmp_path: Path) -> None:
    """The archive is ``<folder>-<YYYYMMDD-HHMMSS>`` next to the folder (D49)."""
    target = cli._archive_target(tmp_path / "swarmy-session")
    assert target.parent == tmp_path
    assert re.fullmatch(r"swarmy-session-\d{8}-\d{6}", target.name)


def test_existing_session_retry_failure_is_rendered(
    tmp_path: Path,
    guard_ui: list[bool],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A start failure of the retried open (after the archive) is the ordinary report."""
    from swarmy.core.session import SessionExistsError
    from swarmy.modules.registry import ModuleLoadError
    from swarmy.tui.welcome import ExistingSessionChoice

    config = _write_minimal_config(tmp_path / "session.yaml")
    session_dir = _existing_session_dir(tmp_path)
    problems: list[Exception] = [SessionExistsError(_EXISTS_MESSAGE), ModuleLoadError(["boom"])]

    async def fake_open(**kwargs: object) -> object:
        raise problems.pop(0)

    async def fake_ask(session_dir: Path, archive: Path) -> ExistingSessionChoice:
        return ExistingSessionChoice.ANEW

    monkeypatch.setattr("swarmy.core.session.Session.open", staticmethod(fake_open))
    monkeypatch.setattr(cli, "_has_terminal", lambda: True)
    monkeypatch.setattr(cli, "_ask_existing_session", fake_ask)
    assert cli.main([str(config), "--session-dir", str(session_dir)]) == 2
    assert guard_ui == []
    err = capsys.readouterr().err
    assert "session could not be opened" in err
    assert "boom" in err


def test_archive_session_dir_moves_the_folder_and_reports_a_clash(tmp_path: Path) -> None:
    """A rename, not a delete; a clash is a problem string and the folder stays in place."""
    session_dir = tmp_path / "s"
    (session_dir / "evidence").mkdir(parents=True)
    (session_dir / "memory.sqlite").write_bytes(b"db")
    archive = tmp_path / "s-20260102-030405"
    assert cli._archive_session_dir(session_dir, archive) is None
    assert not session_dir.exists()
    assert (archive / "evidence").is_dir()
    assert (archive / "memory.sqlite").read_bytes() == b"db"
    # again, onto the non-empty archive: nothing moves
    session_dir.mkdir()
    (session_dir / "memory.sqlite").write_bytes(b"db2")
    problem = cli._archive_session_dir(session_dir, archive)
    assert problem is not None
    assert "cannot move the existing session folder" in problem
    assert (session_dir / "memory.sqlite").read_bytes() == b"db2"
    assert (archive / "memory.sqlite").read_bytes() == b"db"


def test_persist_secrets_copies_a_present_config_only(tmp_path: Path) -> None:
    """No secrets → nothing written; secrets → ``secrets.yaml`` in the folder, loadable."""
    from swarmy.core.config import SecretsConfig, load_secrets

    session_dir = tmp_path / "s"
    cli._persist_secrets(session_dir, None)
    assert not session_dir.exists()
    secrets = SecretsConfig(tokens={"api_key": "sk-test-value"})
    cli._persist_secrets(session_dir, secrets)
    assert load_secrets(session_dir / "secrets.yaml") == secrets


# ---------------------------------------------------------------------------
# D51: without --session-dir the session folder is created next to the session
# config — never relative to the working directory.
# ---------------------------------------------------------------------------


def test_default_session_dir_is_the_config_directory_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``default_session_dir`` = ``<config dir>/swarmy-session``, absolute whatever the CWD."""
    config = tmp_path / "demo" / "session.yaml"
    assert cli.default_session_dir(config) == (tmp_path / "demo" / "swarmy-session").resolve()
    # a relative config path is anchored to the CWD once, here — not when the folder
    # is created later
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    relative = Path("..") / "demo" / "session.yaml"
    assert cli.default_session_dir(relative) == (tmp_path / "demo" / "swarmy-session").resolve()


def test_fresh_start_without_session_dir_opens_beside_the_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No ``--session-dir``: the folder handed to ``Session.open`` is beside the config.

    The CWD is deliberately a different directory: the previous default (a
    relative ``swarmy-session``) created the folder there — in the repository
    root when the config sat in a subdirectory.
    """
    (tmp_path / "demo").mkdir()
    config = _write_minimal_config(tmp_path / "demo" / "session.yaml")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    opened: list[dict[str, object]] = []

    async def fake_open(**kwargs: object) -> object:
        opened.append(kwargs)
        return object()

    async def fake_console(composed: object, *, opening_goal: str | None = None) -> int:
        return 0

    monkeypatch.setattr("swarmy.core.session.Session.open", staticmethod(fake_open))
    monkeypatch.setattr(cli, "_run_console", fake_console)
    assert cli.main([str(config)]) == 0
    assert len(opened) == 1
    assert opened[0]["session_dir"] == (tmp_path / "demo" / "swarmy-session").resolve()
    assert not (cwd / "swarmy-session").exists()


def test_explicit_session_dir_overrides_the_config_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--session-dir`` wins over the default beside the config and is passed verbatim."""
    config = _write_minimal_config(tmp_path / "session.yaml")
    requested = tmp_path / "sessions" / "scan-1"
    opened: list[dict[str, object]] = []

    async def fake_open(**kwargs: object) -> object:
        opened.append(kwargs)
        return object()

    async def fake_console(composed: object, *, opening_goal: str | None = None) -> int:
        return 0

    monkeypatch.setattr("swarmy.core.session.Session.open", staticmethod(fake_open))
    monkeypatch.setattr(cli, "_run_console", fake_console)
    assert cli.main([str(config), "--session-dir", str(requested)]) == 0
    assert opened[0]["session_dir"] == requested


def test_start_screen_config_gets_the_default_session_dir_beside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The start screen's "new scan" shares the positional path's default (D51)."""
    (tmp_path / "demo").mkdir()
    chosen = _write_minimal_config(tmp_path / "demo" / "session.yaml")
    opened: list[dict[str, object]] = []

    async def fake_home() -> Path | None:
        return chosen

    async def fake_open(**kwargs: object) -> object:
        opened.append(kwargs)
        return object()

    async def fake_console(composed: object, *, opening_goal: str | None = None) -> int:
        return 0

    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(cli, "_run_home", fake_home)
    monkeypatch.setattr("swarmy.core.session.Session.open", staticmethod(fake_open))
    monkeypatch.setattr(cli, "_run_console", fake_console)
    assert cli.main([]) == 0
    assert len(opened) == 1
    assert opened[0]["session_dir"] == (tmp_path / "demo" / "swarmy-session").resolve()


def test_help_documents_the_session_dir_default(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--help`` states where the default folder lands (whitespace-normalized: argparse wraps)."""
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "default: swarmy-session next to the session config" in out
