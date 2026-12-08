"""Doc-mirror drift guards: the design documents must match the shipped contract.

Every assertion here pins a mirror that drifted during the D52 review
(findings 29/47/48/49/52/56/58/61/62/63/64/65 of ``code-review.md``): module
rosters, manifest fields, the event taxonomy, the invariant-1 wording, the
``verify``-class matrix cells and the spec version. When a contract key, a
built-in module or a built-in event type is added, these tests fail until
every mirrored document names it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

import pytest

from swarmy.events.models import _BUILTINS
from swarmy.modules.manifest import AgentModuleManifest

pytestmark = pytest.mark.unit

ROOT: Path = Path(__file__).resolve().parents[2]

SPEC: Final = ROOT / "docs" / "development" / "spec.md"
ARCHITECTURE: Final = ROOT / "docs" / "development" / "architecture.md"
ROADMAP: Final = ROOT / "docs" / "development" / "roadmap.md"
GUIDE_EN: Final = ROOT / "docs" / "userguide.md"
GUIDE_RU: Final = ROOT / "docs" / "userguide-ru.md"
README: Final = ROOT / "README.md"
AGENTS: Final = ROOT / "AGENTS.md"
SECURITY: Final = ROOT / "SECURITY.md"
AGENTS_README: Final = ROOT / "agents" / "README.md"
SCAFFOLD_CONTRACT: Final = (
    ROOT / ".agents" / "skills" / "create-swarmy-agent" / "references" / "module-contract.md"
)
HTTP_CLIENT: Final = ROOT / "src" / "swarmy" / "tools" / "http" / "client.py"

#: Documents that enumerate the built-in module roster (findings 29/48/56).
ROSTER_DOCS: Final = (SPEC, GUIDE_EN, GUIDE_RU, README, AGENTS_README, SCAFFOLD_CONTRACT)
#: Documents that enumerate the ``AGENT.md`` frontmatter contract (29/49/52).
MANIFEST_FIELD_DOCS: Final = (SPEC, GUIDE_EN, GUIDE_RU, SCAFFOLD_CONTRACT)
#: Documents that enumerate the event taxonomy (58/62).
TAXONOMY_DOCS: Final = (SPEC, ARCHITECTURE, SCAFFOLD_CONTRACT)


def _read(path: Path) -> str:
    """Read one mirrored document (tests run from the repository checkout)."""
    return path.read_text(encoding="utf-8")


def _built_in_modules() -> list[str]:
    """Every shipped module directory under ``agents/``."""
    agents = ROOT / "agents"
    return sorted(
        entry.name for entry in agents.iterdir() if (entry / "AGENT.md").is_file()
    )


class TestModuleRosterMirrors:
    """Every shipped built-in module is named in every roster document."""

    def test_every_built_in_module_is_named_in_every_roster_doc(self) -> None:
        modules = _built_in_modules()
        assert modules, "no built-in modules found under agents/"
        for doc in ROSTER_DOCS:
            text = _read(doc)
            for module in modules:
                assert module in text, f"{doc} does not name the built-in module {module}"


class TestManifestFieldMirrors:
    """Every ``AgentModuleManifest`` field is documented in every contract doc."""

    def test_every_manifest_field_is_documented(self) -> None:
        fields = set(AgentModuleManifest.model_fields)
        for doc in MANIFEST_FIELD_DOCS:
            text = _read(doc)
            for field in sorted(fields):
                assert f"`{field}`" in text, (
                    f"{doc} does not document the manifest field `{field}`"
                )


class TestEventTaxonomyMirrors:
    """Every registered built-in event type is listed in every taxonomy doc."""

    def test_every_builtin_event_type_is_listed(self) -> None:
        names = [name for name, _payload_cls in _BUILTINS]
        assert len(names) == len(set(names)), "duplicate built-in event type"
        for doc in TAXONOMY_DOCS:
            text = _read(doc)
            for name in names:
                assert name in text, f"{doc} does not list the built-in event type {name}"


class TestInvariantOneMirrors:
    """The second network contour is sanctioned in every invariant-1 mirror."""

    def test_the_burst_sender_is_named_in_the_invariant_mirrors(self) -> None:
        for doc in (AGENTS, SECURITY, ARCHITECTURE):
            assert "RaceBurstSender" in _read(doc), (
                f"{doc} omits the second sanctioned network contour"
            )

    def test_no_absolute_single_client_sentence_remains(self) -> None:
        stale = (
            "MUST go through `SwarmyHttpClient`",
            "only `SwarmyHttpClient` performs network access",
            "the single network path",
        )
        for doc in (AGENTS, SECURITY, ARCHITECTURE, HTTP_CLIENT):
            text = _read(doc)
            for phrase in stale:
                assert phrase not in text, f"{doc} still contains the stale phrase: {phrase}"


class TestVerifyClassMatrixMirrors:
    """The guides' risk-class matrices acknowledge the shipped ``verify`` tool."""

    def test_guides_do_not_deny_the_shipped_verify_tool(self) -> None:
        stale = (
            "no shipped tool declares",
            "ни один поставляемый инструмент",
        )
        for doc in (GUIDE_EN, GUIDE_RU):
            text = _read(doc)
            for phrase in stale:
                assert phrase not in text, f"{doc} still denies the shipped verify tool"
            assert "http_race" in text, f"{doc} does not name the verify-class burst tool"


class TestSpecVersionMirrors:
    """The spec version matches its latest wave and the cross-references."""

    def test_spec_version_matches_the_latest_status_wave(self) -> None:
        lines = _read(SPEC).splitlines()
        version_line = next(line for line in lines if line.startswith("- **Version:**"))
        value = version_line.split("**Version:**", 1)[1].strip()
        wave = value.split("-", 1)[0]
        status_line = next(line for line in lines if line.startswith("- **Status:**"))
        assert f"{wave} —" in status_line, (
            f"spec.md Version {value} has no matching wave in its Status line"
        )

    def test_architecture_and_roadmap_cite_the_spec_version(self) -> None:
        lines = _read(SPEC).splitlines()
        version_line = next(line for line in lines if line.startswith("- **Version:**"))
        value = version_line.split("**Version:**", 1)[1].strip()
        for doc in (ARCHITECTURE, ROADMAP):
            text = _read(doc)
            assert f"v{value}" in text, f"{doc} does not cite spec.md v{value}"
            assert "v0.6-draft" not in text, f"{doc} still cites the pre-D52 spec version"
