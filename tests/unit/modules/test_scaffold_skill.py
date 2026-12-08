"""Drift guards of the ``create-swarmy-agent`` scaffold skill (issue 60).

The skill's copy-paste test template is the one artifact the repository's
own gates never execute: a seam change in ``ModuleLoader`` that updates
every in-repo double still leaves the *copy source* stale, and the first
``ModuleLoader(...).load()`` a scaffolded module ever performs dies with a
``TypeError`` (the exact drift the review caught: the platform-toolset
factory grew its third ``declared_platform_tools`` argument).

These tests extract the template's stub (and the dry-run script's copy),
exec it and drive it through the real loader, so the copy source cannot
drift from the seam again.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from swarmy.modules.loader import ModuleLoader

if TYPE_CHECKING:
    from swarmy.modules.registry import ModuleRegistry

pytestmark = pytest.mark.unit

SKILL_ROOT: Path = (
    Path(__file__).resolve().parents[3] / ".agents" / "skills" / ("create-swarmy-agent")
)
TEMPLATES: Path = SKILL_ROOT / "references" / "templates.md"
CHECK_SCRIPT: Path = SKILL_ROOT / "scripts" / "check_module.py"

#: The seam the copies must match (``swarmy.modules.loader``): the factory
#: is called with three positional arguments per module.
FACTORY_ARITY: int = 3


def _template_stub() -> Callable[..., object]:
    """Exec and return the test template's ``_stub_platform_toolset``.

    The copy source an author is told to paste (SKILL.md Phase 5 →
    ``templates.md``): the extracted code block carries markdown
    placeholders everywhere else, so only the ``PLATFORM_TOOLS`` constant
    and the stub function are sliced out and exec'd.
    """
    text = TEMPLATES.read_text(encoding="utf-8")
    blocks = re.findall(r"```python\n(.*?)```", text, flags=re.DOTALL)
    matching = [block for block in blocks if "_stub_platform_toolset" in block]
    assert matching, "templates.md lost its _stub_platform_toolset test template"
    lines = matching[0].splitlines()
    constant_start = next(i for i, line in enumerate(lines) if line.startswith("PLATFORM_TOOLS"))
    stub_start = next(
        i for i, line in enumerate(lines) if line.startswith("def _stub_platform_toolset")
    )
    end = len(lines)
    in_signature = True  # the ``def`` line itself opens a multi-line signature
    for index in range(stub_start + 1, len(lines)):
        line = lines[index]
        if in_signature:
            if line.startswith(")") and line.rstrip().endswith(":"):
                in_signature = False  # the signature's closing line
            continue
        if (
            not line
            or line[0].isspace()
            or line.startswith((")", "]", "}"))
            or line.lstrip().startswith("#")
        ):
            continue
        end = index  # the next top-level statement ends the function
        break
    namespace: dict[str, object] = {
        "__name__": "scaffold_template",
        "Callable": Callable,
    }
    exec("\n".join(lines[constant_start:end]), namespace)
    stub = namespace["_stub_platform_toolset"]
    assert callable(stub)
    return stub


def _check_module_stub() -> Callable[..., object]:
    """Exec and return the dry-run script's ``_stub_platform_toolset``."""
    namespace: dict[str, object] = {"__name__": "check_module"}
    exec(CHECK_SCRIPT.read_text(encoding="utf-8"), namespace)
    stub = namespace["_stub_platform_toolset"]
    assert callable(stub)
    return stub


def _racer_module(root: Path) -> Path:
    """Write the fixture module declaring the ``http_race`` opt-in + gate."""
    module_dir = root / "racer"
    module_dir.mkdir(parents=True)
    (module_dir / "AGENT.md").write_text(
        "---\n"
        "name: racer\n"
        "description: Fixture module opting into the synchronized burst.\n"
        "platform_tools:\n"
        "  - http_race\n"
        "interrupt_on:\n"
        "  http_race: true\n"
        "---\n"
        "You are the racer module.\n",
        encoding="utf-8",
    )
    return module_dir


class TestScaffoldStubDrift:
    """Issue 60: the skill's copy sources must match the loader seam."""

    @pytest.mark.parametrize(
        "stub_factory",
        [_template_stub, _check_module_stub],
        ids=["templates.md", "check_module.py"],
    )
    def test_stub_arity_matches_the_platform_toolset_factory(
        self, stub_factory: Callable[[], Callable[..., object]]
    ) -> None:
        """Both copies accept the three positional factory arguments.

        ``PlatformToolsetFactory`` is called with
        ``(module_name, declared_event_types, declared_platform_tools)``; a
        two-argument copy (the drift the review found) raises ``TypeError``
        on the author's first load.
        """
        signature = inspect.signature(stub_factory())
        positional = [
            parameter
            for parameter in signature.parameters.values()
            if parameter.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        assert len(positional) == FACTORY_ARITY

    @pytest.mark.parametrize(
        "stub_factory",
        [_template_stub, _check_module_stub],
        ids=["templates.md", "check_module.py"],
    )
    def test_stub_serves_the_declared_opt_in_and_event_tools(
        self, stub_factory: Callable[[], Callable[..., object]]
    ) -> None:
        """The stub expands ``declared_platform_tools`` and ``emit_event``.

        Without the opt-in loop a scaffolded ``platform_tools: [http_race]``
        module fails the loader's "not a tool of this module's toolset"
        check on its own gate declaration.
        """
        stub = stub_factory()
        opt_in = stub("racer", frozenset(), frozenset({"http_race"}))
        assert "http_race" in opt_in
        assert "http_get" in opt_in
        with_events = stub("racer", frozenset({"CustomEvent"}), frozenset())
        assert "emit_event" in with_events


def test_template_stub_loads_a_platform_tools_module_through_the_real_loader(
    tmp_path: Path,
) -> None:
    """The pasted stub runs against the real ``ModuleLoader`` end to end.

    The fixture module declares the ``http_race`` opt-in with its gate; the
    load succeeds only when the template's own stub serves the opt-in entry
    (the loader's gate check rejects a gate naming a tool the toolset does
    not carry) — the exact sequence SKILL.md tells an author to perform.
    """
    root = tmp_path / "agents"
    _racer_module(root)
    registry: ModuleRegistry = ModuleLoader(
        user_dirs=[root],
        strictness="normal",
        platform_toolset_factory=_template_stub(),
        include_builtins=False,
    ).load()
    module = registry.get("racer")
    assert module.manifest.platform_tools == ["http_race"]
    gates = module.subagent["interrupt_on"]
    assert isinstance(gates, dict)
    assert gates["http_race"] is True
