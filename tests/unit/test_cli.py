"""CLI skeleton tests (roadmap T1.1.2): version output and the L0-import guard."""

import json
import subprocess
import sys

from swarmy import __version__


def test_version_flag() -> None:
    """`swarmy --version` reports the package version (F0 criterion)."""
    proc = subprocess.run(
        [sys.executable, "-m", "swarmy", "--version"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == f"swarmy {__version__}"


def test_help_flag() -> None:
    """`swarmy --help` prints usage (F0 criterion)."""
    proc = subprocess.run(
        [sys.executable, "-m", "swarmy", "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "usage: swarmy" in proc.stdout


def test_cli_does_not_import_l0_stack() -> None:
    """Guard (T1.1.2 AC): starting the CLI must not pull deepagents/LangChain in."""
    probe = (
        "import json, sys\n"
        "from swarmy.cli import main\n"
        "main([])\n"
        "roots = ('deepagents', 'langchain', 'langgraph')\n"
        "print(json.dumps(sorted(k for k in sys.modules if k.split('.')[0] in roots)))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
    )
    imported_l0 = json.loads(proc.stdout.strip().splitlines()[-1])
    assert imported_l0 == [], f"CLI start imported L0 modules: {imported_l0}"


def test_cli_help_and_bare_start_pull_no_textual_or_l0() -> None:
    """`--help` and the no-argument guard keep Textual and the L0 stack out.

    specs/domains/cli.md invariant: the L0-touching imports are lazy inside
    the launch paths, so ``--help``/``--version`` never import the harness;
    specs/domains/tui/start-screen.md invariant: the menu can run before any
    config is resolved with neither the L0 stack nor Textual imported ("the
    CLI's lazy imports keep ``main`` with no arguments L0-free; a guard test
    pins it"). ``test_cli_does_not_import_l0_stack`` pins the L0 half of
    ``main([])``; this pins the Textual half and the ``--help`` path.
    """
    probe = (
        "import json, sys\n"
        "from swarmy.cli import main\n"
        "try:\n"
        "    main(['--help'])\n"
        "except SystemExit:\n"
        "    pass\n"
        "main([])\n"
        "roots = ('deepagents', 'langchain', 'langgraph', 'textual')\n"
        "print(json.dumps(sorted(k for k in sys.modules if k.split('.')[0] in roots)))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
    )
    imported = json.loads(proc.stdout.strip().splitlines()[-1])
    assert imported == [], f"CLI --help/bare start imported L0/Textual modules: {imported}"
