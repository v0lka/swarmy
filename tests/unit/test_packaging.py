"""Packaging contract for the built-in module directory and the skills container
(arch §3.1/§8.6/§8.7).

The reference modules live in ``<repo>/agents`` and are mapped into the wheel
as ``swarmy/agents`` by hatch's ``force-include``; the orchestrator skills
container ``<repo>/skills`` ships the same way as ``swarmy/skills``; the
sdist carries both directories. These tests pin the build configuration so a
pyproject edit cannot silently drop either directory from the distribution,
and check that the runtime resolvers find them in either layout (editable
checkout or installed wheel).
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import pytest

from swarmy.core.skills import builtin_skills_root
from swarmy.modules.loader import builtin_agents_root

pytestmark = pytest.mark.unit

ROOT: Path = Path(__file__).resolve().parents[2]
PYPROJECT: Path = ROOT / "pyproject.toml"
#: Expected artifacts of every built-in reference module. Every module carries
#: ``AGENT.md`` and ``tools/``; module rules (``guardrails.yaml``) are optional
#: per the contract — ``race-detector`` intentionally ships none (finding 53:
#: the pin must represent a module without rules).
REFERENCE_MODULES: dict[str, tuple[str, ...]] = {
    "crawler": ("AGENT.md", "guardrails.yaml", "tools"),
    "xss-detector": ("AGENT.md", "guardrails.yaml", "tools"),
    "race-detector": ("AGENT.md", "tools"),
}


def _pyproject() -> dict[str, Any]:
    """Parse pyproject.toml (tests may use ``Any``; production code may not)."""
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))


def _build_target(name: str) -> dict[str, Any]:
    """Return one ``[tool.hatch.build.targets.<name>]`` table."""
    data = _pyproject()
    targets = data["tool"]["hatch"]["build"]["targets"]
    assert name in targets, f"missing [tool.hatch.build.targets.{name}]"
    return targets[name]


class TestBuildConfiguration:
    """AC: the wheel and sdist both ship ``agents/`` and ``skills/``."""

    def test_wheel_maps_data_directories_into_the_package(self) -> None:
        """``<repo>/agents`` → ``swarmy/agents``, ``skills`` → ``swarmy/skills`` and the start-screen resources."""
        wheel = _build_target("wheel")
        assert "src/swarmy" in wheel["packages"]
        assert wheel["force-include"] == {
            "agents": "swarmy/agents",
            "skills": "swarmy/skills",
            "resources": "swarmy/resources",
            "docs/userguide.md": "swarmy/docs/userguide.md",
        }

    def test_sdist_includes_data_directories(self) -> None:
        """The source distribution carries the same directories."""
        sdist = _build_target("sdist")
        assert {"agents", "skills", "resources", "docs/userguide.md"} <= set(sdist["include"])


class TestRuntimeResolution:
    """AC: the resolvers locate the data directories in either packaging layout."""

    def test_repository_agents_directory_holds_reference_modules(self) -> None:
        """The source of truth contains all three contract reference modules."""
        agents = ROOT / "agents"
        for module, artifacts in REFERENCE_MODULES.items():
            for artifact in artifacts:
                path = agents / module / artifact
                if artifact == "tools":
                    assert path.is_dir(), f"missing {module}/tools/"
                else:
                    assert path.is_file(), f"missing {module}/{artifact}"

    def test_reference_modules_pin_matches_the_agents_directory(self) -> None:
        """The pin cannot drift: every directory under ``agents/`` is pinned here."""
        agents = ROOT / "agents"
        shipped = {entry.name for entry in agents.iterdir() if entry.is_dir()}
        assert shipped == set(REFERENCE_MODULES), "update REFERENCE_MODULES in this test"

    def test_builtin_agents_root_finds_the_reference_modules(self) -> None:
        """The resolver locates the directory in editable and wheel layouts."""
        root = builtin_agents_root()
        assert root is not None, "built-in agents directory not found"
        for module in REFERENCE_MODULES:
            assert (root / module / "AGENT.md").is_file()

    def test_builtin_skills_root_finds_the_container(self) -> None:
        """The skills resolver locates ``skills/`` with its README in either layout."""
        root = builtin_skills_root()
        assert root is not None, "orchestrator skills container not found"
        assert (root / "README.md").is_file()
