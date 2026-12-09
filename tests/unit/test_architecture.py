"""Architecture import-rule tests (arch §2.5, roadmap G6).

Enforced continuously from the first packages onward: every `*.py` under
`src/swarmy` is parsed with `ast` and checked against the dependency table of
architecture §2.5 — allowed/forbidden swarmy imports per package, the
`memory.models` leaf rule, and the ban on direct L0 (deepagents/LangChain)
imports outside `core` and the module loader. The rules are keyed by module
path prefixes; a module with no row of its own (a package `__init__`, the root
modules, a brand-new package) falls to the default root row — no L0 stack, no
TUI — so no file is skipped (`test_every_source_has_a_rule` pins that) and a
new package starts failing the moment it violates a boundary.

The engine is itself under test: a copy of the tree with one injected
violation per rule family must make ``test_no_import_rule_violations`` fail
(the gate is not a silent no-op), while typing-only and intra-package imports
must keep it green.
"""

from __future__ import annotations

import ast
import importlib
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "swarmy"

# L0 harness roots (arch §2.1): only core/* and the module loader may touch them.
# Every distribution of the pinned L0 stack (deepagents + LangChain + LangGraph,
# the whole set ``uv.lock`` resolves): the first dotted component of an import
# is what the gate compares, so each distribution root must be listed or its
# imports bypass every forbid_l0 rule (``langchain_core`` was such a gap, and
# so were the provider packages ``langchain_openai`` and the like).
L0_ROOTS: frozenset[str] = frozenset(
    {
        "deepagents",
        "langchain",
        "langchain_anthropic",
        "langchain_core",
        "langchain_deepseek",
        "langchain_google_genai",
        "langchain_mcp_adapters",  # D50: the MCP tool adapter core/mcp.py binds into the engine
        "langchain_openai",
        "langchain_protocol",
        "langgraph",
        "langgraph_checkpoint",
        "langgraph_checkpoint_sqlite",
        "langgraph_prebuilt",
        "langgraph_sdk",
        "langsmith",
    }
)


def test_l0_roots_cover_every_locked_l0_distribution() -> None:
    """``L0_ROOTS`` names every L0 distribution ``uv.lock`` pins, by import root.

    The gate compares the first dotted component of an import against the
    set; a provider package missing from it (``langchain_openai``) would let
    a TUI or memory module import the L0 stack unreported. The lock is the
    source of truth: a new L0 distribution (an upgrade) must land here too.
    """
    lock = (SRC_ROOT.parents[1] / "uv.lock").read_text(encoding="utf-8")
    locked = {
        match.group(1).replace("-", "_")
        for match in re.finditer(
            r'^name = "((?:deepagents|langchain|langgraph|langsmith)[^"]*)"', lock, re.M
        )
    }
    assert locked, "uv.lock parsed to no L0 distribution — the pattern broke"
    assert locked <= L0_ROOTS, (
        f"L0 distributions missing from L0_ROOTS: {sorted(locked - L0_ROOTS)}"
    )


@dataclass(frozen=True)
class Rule:
    """Import rule for one package boundary (arch §2.5 table row)."""

    # module names this rule applies to (exact or "prefix.*")
    matches: tuple[str, ...]
    # swarmy import prefixes explicitly forbidden for these modules
    forbidden_swarmy: tuple[str, ...] = ()
    # when not None — swarmy imports must match one of these prefixes (or be non-swarmy)
    allowed_swarmy: tuple[str, ...] | None = None
    # when True — direct L0 imports are a violation
    forbid_l0: bool = False
    comment: str = ""


RULES: tuple[Rule, ...] = (
    Rule(
        matches=("swarmy.memory.models",),
        allowed_swarmy=(),  # leaf: no swarmy imports at all
        comment="arch §2.5/§4.1: memory.models is the leaf — pydantic + stdlib only",
    ),
    Rule(
        matches=("swarmy.events.models",),
        allowed_swarmy=("swarmy.memory.",),
        forbid_l0=True,
        comment="arch §2.5: events.models may import memory.models only",
    ),
    Rule(
        matches=("swarmy.events",),  # the package __init__ (re-exports) and every other module
        allowed_swarmy=("swarmy.events.", "swarmy.core.database"),
        forbid_l0=True,
        comment=(
            "arch §2.5: the events package — its __init__ re-exports and {bus,journal,emit} — "
            "→ events.* + core.database; models is the leaf-like rule above"
        ),
    ),
    Rule(
        matches=("swarmy.memory.store", "swarmy.memory.schema", "swarmy.memory.search"),
        allowed_swarmy=("swarmy.memory.", "swarmy.core.database"),
        forbid_l0=True,
        comment="arch §2.5: memory.{store,schema,search} → memory.models + core.database",
    ),
    Rule(
        matches=("swarmy.memory",),  # memory/__init__ re-exports; same boundary as the trio
        allowed_swarmy=("swarmy.memory.", "swarmy.core.database"),
        forbid_l0=True,
        comment="arch §2.5: the memory package never imports events/tools/tui",
    ),
    Rule(
        matches=("swarmy.tools.projector",),
        forbidden_swarmy=("swarmy.core.", "swarmy.modules.", "swarmy.tui."),
        forbid_l0=False,
        comment=(
            "arch §1 extension table + §6.8 (roadmap T2.3.2): tools/projector.py is a "
            "documented L0 wrapper (ProjectorMiddleware on the post-tool-call hook), "
            "the same status as guardrails/pipeline.py"
        ),
    ),
    Rule(
        matches=("swarmy.tools.errors",),
        forbidden_swarmy=("swarmy.core.", "swarmy.modules.", "swarmy.tui."),
        forbid_l0=False,
        comment=(
            "arch §8.3 (subagent middleware stack): tools/errors.py is the "
            "ToolErrorFeedbackMiddleware wrapper (recoverable tool failures reach the "
            "model as feedback) — a documented L0 middleware, like tools/projector.py"
        ),
    ),
    Rule(
        matches=("swarmy.tools",),
        forbidden_swarmy=("swarmy.core.", "swarmy.modules.", "swarmy.tui."),
        forbid_l0=True,
        comment="arch §2.5: tools.* → memory.models, events.*, guardrails.models",
    ),
    Rule(
        matches=("swarmy.guardrails.pipeline",),
        forbidden_swarmy=(
            "swarmy.memory.store",
            "swarmy.memory.schema",
            "swarmy.memory.search",
            "swarmy.tui.",
        ),
        forbid_l0=False,
        comment=(
            "arch §2.1 table + §6.5: pipeline.py is the package's single documented "
            "L0 wrapper (GuardrailMiddleware on the middleware extension point)"
        ),
    ),
    Rule(
        matches=("swarmy.guardrails",),
        forbidden_swarmy=(
            "swarmy.memory.store",
            "swarmy.memory.schema",
            "swarmy.memory.search",
            "swarmy.tui.",
        ),
        forbid_l0=True,
        comment="arch §2.5: guardrails may use memory models only (never the store)",
    ),
    Rule(
        matches=("swarmy.modules",),
        forbidden_swarmy=("swarmy.core.engine", "swarmy.tui."),
        comment="arch §2.5: modules.* must not import core.engine or the TUI",
    ),
    Rule(
        matches=("swarmy.core",),
        forbidden_swarmy=("swarmy.tui.", "swarmy.report.", "swarmy.cli."),
        comment="arch §2.5: core never imports the interface layer (tui, report, cli)",
    ),
    Rule(
        matches=("swarmy.report",),
        forbidden_swarmy=("swarmy.core.", "swarmy.tools.", "swarmy.tui."),
        forbid_l0=True,
        comment="arch §2.5: report reads memory read-only, no core/tools/tui",
    ),
    Rule(
        matches=("swarmy.tui",),
        allowed_swarmy=(
            "swarmy.core.session",  # the SessionView facade subject (§10.2)
            "swarmy.events.models",  # envelopes + payload models (§10.2)
            "swarmy.memory.models",  # the leaf: domain records for rendering
        ),
        forbid_l0=True,
        comment=(
            "arch §2.5/§10.2 + roadmap T4.1.1: tui reads only through the "
            "SessionView facade and events.models (+ the memory.models leaf); "
            "store/bus/runtime/engine internals and the L0 stack stay out"
        ),
    ),
    Rule(
        matches=("swarmy.cli",),
        forbid_l0=True,
        comment="arch §3.4/T1.1.2: CLI start must not pull the L0 stack",
    ),
    # The default row, last on purpose: ``_rule_for`` returns the first match, so
    # this one catches the root package modules (``__init__`` = ``__version__``,
    # ``__main__`` → ``swarmy.cli``) and any module without a row of its own.
    # A new package therefore fails the gate on its first L0/TUI import instead
    # of slipping past it (``test_every_source_has_a_rule`` pins the coverage).
    Rule(
        matches=("swarmy",),
        forbidden_swarmy=("swarmy.tui.",),
        forbid_l0=True,
        comment=(
            "arch §2.5 consequences (the default row): the L0 stack stays inside "
            "core/loader wrappers and nothing imports the TUI"
        ),
    ),
)


def _under(name: str, prefix: str) -> bool:
    """Whether ``name`` is ``prefix`` itself or a module below it (``prefix.*``).

    The dotted boundary is the rule: ``swarmy.tui`` must match ``swarmy.tui``
    and ``swarmy.tui.app`` but never ``swarmy.tui_x``. Patterns written with
    a trailing dot (``"swarmy.tui."`` — "everything under the package") are
    normalized, so both spellings mean the same thing.
    """
    base = prefix.rstrip(".")
    return name == base or name.startswith(base + ".")


def _module_name(path: Path, root: Path = SRC_ROOT) -> str:
    """Map a file under ``root`` (the ``swarmy`` package dir) to its dotted module name.

    ``root`` is the package directory itself, so every relative part sits
    under ``swarmy``: ``tui/app.py`` → ``swarmy.tui.app``, the package
    ``__init__`` → ``swarmy``. (Without the prefix no rule ever matched and
    the whole import-rule test was a silent no-op.)
    """
    rel = path.relative_to(root)
    parts = list(rel.with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(["swarmy", *parts])


def _rule_for(module: str) -> Rule | None:
    """Find the first rule whose `matches` hit the module (exact or prefix)."""
    for rule in RULES:
        for pattern in rule.matches:
            if module == pattern or module.startswith(f"{pattern}."):
                return rule
    return None


def _iter_swarmy_sources(root: Path = SRC_ROOT) -> list[Path]:
    """All Python sources of the package under ``root`` (skips caches)."""
    return sorted(root.rglob("*.py"))


def _type_checking_only(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """Whether an import sits inside an ``if TYPE_CHECKING:`` block.

    Annotation-only imports create no runtime coupling (the same reading as
    ruff's TC rules), so they are not boundary violations.
    """
    current: ast.AST | None = node
    while current in parents:
        current = parents[current]
        if isinstance(current, ast.If):
            test = current.test
            if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
                return True
    return False


def _imported_roots(tree: ast.Module, current_package: str) -> list[tuple[str, bool]]:
    """``(dotted name, type-checking-only)`` of every import (absolute + relative).

    ``from swarmy.core import engine`` is recorded as ``swarmy.core.engine`` — the
    imported name, not just its package — so a forbidden submodule cannot be
    reached by importing it through its parent (``from swarmy.memory import
    store`` must trip a rule that forbids ``swarmy.memory.store``). Relative
    imports are resolved against the importing module's package first.
    """
    parents: dict[ast.AST, ast.AST] = {
        child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)
    }
    found: list[tuple[str, bool]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((alias.name, _type_checking_only(node, parents)) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level > 0:
                # Relative import: level 1 is the current package itself, each
                # further dot goes one package up — ``from ..memory import x``
                # in ``swarmy.tui.app`` (package ``swarmy.tui``) → ``swarmy.memory.x``.
                # Resolving one level too high would misfile it under another
                # package's rule (or outside ``swarmy`` altogether).
                prefix = current_package.split(".")
                package = prefix[: len(prefix) - (node.level - 1)]
                base = ".".join([*package, node.module] if node.module else package)
            typing_only = _type_checking_only(node, parents)
            for alias in node.names:
                if alias.name == "*":
                    found.append((base, typing_only))
                else:
                    found.append((".".join([base, alias.name]), typing_only))
    return found


@dataclass
class Violation:
    """One broken boundary, reported with file and rule comment."""

    file: Path
    module: str
    detail: str
    rule_comment: str = ""


def collect_violations(root: Path | None = None) -> list[Violation]:
    """Parse every source file under ``root`` (default: the real tree) and return violations.

    ``root`` is read from the module global at call time, so the smoke checks
    can point the whole engine — the gate test included — at a tree copy.
    """
    root = SRC_ROOT if root is None else root
    violations: list[Violation] = []
    for path in _iter_swarmy_sources(root):
        module = _module_name(path, root)
        rule = _rule_for(module)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if rule is None:
            continue
        current_package = "swarmy" if module == "swarmy" else module.rpartition(".")[0]
        # A module's own package is never "outside the allowlist": the rules
        # bound a package against the REST of swarmy (swarmy.tui.state →
        # swarmy.tui.render is the tui boundary talking to itself).
        own_package = ".".join(module.split(".")[:2]) if module.count(".") >= 1 else ""
        for name, typing_only in _imported_roots(tree, current_package):
            if typing_only:
                continue
            top = name.split(".")[0]
            if top in L0_ROOTS and rule.forbid_l0:
                violations.append(
                    Violation(path, module, f"direct L0 import: {name}", rule.comment)
                )
                continue
            if not name.startswith("swarmy"):
                continue
            if any(_under(name, f) for f in rule.forbidden_swarmy):
                violations.append(
                    Violation(path, module, f"forbidden swarmy import: {name}", rule.comment)
                )
                continue
            # The leaf is the exception to the own-package exemption:
            # ``allowed_swarmy == ()`` means *no* swarmy import at all, own
            # package included (memory.models → memory.schema is upwards).
            in_own_package = rule.allowed_swarmy != () and _under(name, own_package)
            if (
                rule.allowed_swarmy is not None
                and not in_own_package
                and not any(_under(name, a) for a in rule.allowed_swarmy)
            ):
                violations.append(
                    Violation(
                        path, module, f"swarmy import outside allowlist: {name}", rule.comment
                    )
                )
    return violations


def test_no_import_rule_violations() -> None:
    """Every swarmy module respects its arch §2.5 boundary."""
    violations = collect_violations()
    assert not violations, "\n".join(
        f"{v.file.name} [{v.module}]: {v.detail} ({v.rule_comment})" for v in violations
    )


def test_every_source_has_a_rule() -> None:
    """No ``*.py`` under ``src/swarmy`` escapes the gate: each one maps to a rule.

    The root-package default row (last in ``RULES``) catches whatever has no
    row of its own — the package ``__init__``s and the root modules included
    (``swarmy.events`` and ``swarmy.__main__`` had none, so the engine skipped
    them). The pin has two halves: every real source resolves to a rule, and
    the fallback itself is the default row — last in the table, forbidding
    both the L0 stack and the TUI — so a module added tomorrow (one no row
    names yet) is checked, not skipped.
    """
    uncovered = [
        str(path.relative_to(SRC_ROOT))
        for path in _iter_swarmy_sources()
        if _rule_for(_module_name(path)) is None
    ]
    assert not uncovered, f"modules without an import rule: {uncovered}"
    default = RULES[-1]
    assert default.matches == ("swarmy",), "the default row must match the root package"
    assert default.forbid_l0, "the default row must forbid the L0 stack"
    assert any(_under("swarmy.tui.app", pattern) for pattern in default.forbidden_swarmy), (
        "the default row must forbid the TUI"
    )
    assert _rule_for("swarmy") is default
    assert _rule_for("swarmy.brandnew") is default
    assert _rule_for("swarmy.brandnew.thing") is default
    # A row of its own still wins over the default for the modules it names.
    assert _rule_for("swarmy.tui.state") is not default
    assert _rule_for("swarmy.tui") is not default


# ---------------------------------------------------------------------------
# The rule engine under test: an injected violation must fail the gate
# ---------------------------------------------------------------------------


def _copy_tree(tmp_path: Path) -> Path:
    """A pristine copy of ``src/swarmy`` for the engine smoke checks (caches skipped)."""
    root = tmp_path / "swarmy"
    shutil.copytree(SRC_ROOT, root, ignore=shutil.ignore_patterns("__pycache__"))
    return root


@pytest.mark.parametrize(
    ("rel_path", "source", "expected"),
    [
        pytest.param(
            "modules/_injected.py",
            "import swarmy.core.engine\n",
            ["forbidden swarmy import: swarmy.core.engine"],
            id="forbidden-swarmy-import",
        ),
        pytest.param(
            "modules/_injected.py",
            "from swarmy.core import engine\n",
            ["forbidden swarmy import: swarmy.core.engine"],
            id="forbidden-name-imported-through-its-package",
        ),
        pytest.param(
            "core/_injected.py",  # the interface layer never reaches back down into core
            "import swarmy.cli\n",
            ["forbidden swarmy import: swarmy.cli"],
            id="core-importing-the-cli",
        ),
        pytest.param(
            "tools/_injected.py",
            "import deepagents\n",
            ["direct L0 import: deepagents"],
            id="direct-l0-import",
        ),
        pytest.param(
            "tui/_injected.py",
            "import swarmy.memory.store\n",
            ["swarmy import outside allowlist: swarmy.memory.store"],
            id="allowlist-miss",
        ),
        pytest.param(
            "memory/models.py",  # the leaf itself (a module, not a package)
            "import swarmy.events.models\n",
            ["swarmy import outside allowlist: swarmy.events.models"],
            id="leaf-imports-upwards",
        ),
        pytest.param(
            "tui/_injected.py",
            "from ..memory import store\n",
            ["swarmy import outside allowlist: swarmy.memory.store"],
            id="relative-import-leaves-the-package",
        ),
        pytest.param(
            "memory/_injected.py",
            "from ..events import bus\n",
            ["swarmy import outside allowlist: swarmy.events.bus"],
            id="relative-import-across-a-boundary",
        ),
        pytest.param(
            "memory/models.py",  # the leaf importing its OWN package is still upwards
            "from . import schema\n",
            ["swarmy import outside allowlist: swarmy.memory.schema"],
            id="leaf-own-package-is-not-exempt",
        ),
        pytest.param(
            "modules/_injected.py",  # the trailing-dot forbidden pattern ("swarmy.tui.")
            "import swarmy.tui\n",
            ["forbidden swarmy import: swarmy.tui"],
            id="forbidden-package-pattern-matches-the-bare-package",
        ),
        pytest.param(
            "tools/_injected.py",  # langchain_core is an L0 root like langchain
            "import langchain_core\n",
            ["direct L0 import: langchain_core"],
            id="direct-l0-import-langchain-core",
        ),
        pytest.param(
            "tui/_injected.py",  # a provider package is L0 too (its root, not "langchain")
            "from langchain_openai import ChatOpenAI\n",
            ["direct L0 import: langchain_openai.ChatOpenAI"],
            id="direct-l0-import-provider-package",
        ),
        pytest.param(
            "memory/_injected.py",  # the tracing SDK ships with the L0 stack
            "import langsmith\n",
            ["direct L0 import: langsmith"],
            id="direct-l0-import-langsmith",
        ),
        pytest.param(
            "events/__init__.py",  # the package __init__ itself (re-exports) is under the row
            "import deepagents\n",
            ["direct L0 import: deepagents"],
            id="events-package-init-direct-l0-import",
        ),
        pytest.param(
            "events/_injected.py",  # the events row holds for every module of the package
            "import swarmy.tools\n",
            ["swarmy import outside allowlist: swarmy.tools"],
            id="events-package-module-outside-allowlist",
        ),
        pytest.param(
            "_injected.py",  # a root-package module: the default row (no TUI, no L0)
            "import swarmy.tui\n",
            ["forbidden swarmy import: swarmy.tui"],
            id="root-module-falls-to-the-default-row",
        ),
        pytest.param(
            "__main__.py",  # the real entry module under the default row
            "import langgraph\n",
            ["direct L0 import: langgraph"],
            id="root-main-direct-l0-import",
        ),
    ],
)
def test_no_import_rule_violations_fails_on_an_injected_violation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rel_path: str,
    source: str,
    expected: list[str],
) -> None:
    """Smoke check: a boundary broken in a copy of the tree really fails the gate.

    ``test_no_import_rule_violations`` guards something only if a violating
    file is reported. A pristine copy of ``src/swarmy`` is clean through the
    same engine; one injected file per rule family (a forbidden swarmy import,
    a forbidden name imported through its package, a direct L0 import, an
    allowlist miss, the leaf importing upwards, and relative imports resolved
    against their real package) must then be reported by that exact detail —
    and the gate test itself must fail on it.
    """
    root = _copy_tree(tmp_path)
    assert collect_violations(root) == []
    (root / rel_path).write_text(source, encoding="utf-8")
    assert [violation.detail for violation in collect_violations(root)] == expected
    monkeypatch.setattr(sys.modules[__name__], "SRC_ROOT", root)
    with pytest.raises(AssertionError) as excinfo:
        test_no_import_rule_violations()
    assert expected[0] in str(excinfo.value)


def test_typing_only_imports_create_no_runtime_coupling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``if TYPE_CHECKING:`` imports are excluded — and only those.

    The same import is reported as a plain statement and ignored once it sits
    under ``if TYPE_CHECKING:`` (annotation-only, no runtime dependency —
    ruff's TC reading), so the gate stays green on a copy carrying it.
    """
    root = _copy_tree(tmp_path)
    injected = root / "memory" / "_injected.py"
    injected.write_text("import swarmy.events\n", encoding="utf-8")
    assert [violation.detail for violation in collect_violations(root)] == [
        "swarmy import outside allowlist: swarmy.events"
    ]
    injected.write_text(
        "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    import swarmy.events\n",
        encoding="utf-8",
    )
    assert collect_violations(root) == []
    monkeypatch.setattr(sys.modules[__name__], "SRC_ROOT", root)
    test_no_import_rule_violations()


def test_intra_package_imports_are_not_boundary_crossings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A module importing its own package is the boundary talking to itself.

    ``swarmy.tui.state`` → ``swarmy.tui.render`` is inside the tui allowlist;
    the same file importing the memory store (outside the package) is still
    reported — the exclusion is per package, not a blanket pass.
    """
    root = _copy_tree(tmp_path)
    injected = root / "tui" / "_injected.py"
    injected.write_text("import swarmy.tui.render\n", encoding="utf-8")
    assert collect_violations(root) == []
    injected.write_text("from . import render\n", encoding="utf-8")
    assert collect_violations(root) == []
    monkeypatch.setattr(sys.modules[__name__], "SRC_ROOT", root)
    test_no_import_rule_violations()
    injected.write_text("import swarmy.memory.store\n", encoding="utf-8")
    assert [violation.detail for violation in collect_violations(root)] == [
        "swarmy import outside allowlist: swarmy.memory.store"
    ]


def test_package_layout_matches_arch_3_1() -> None:
    """The canonical packages of arch §3.1 exist in the tree."""
    expected = [
        "core",
        "events",
        "memory",
        "tools",
        "guardrails",
        "modules",
        "report",
        "tui",
        "cli.py",
        "__main__.py",
        "__init__.py",
    ]
    for rel in expected:
        assert (SRC_ROOT / rel).exists(), f"missing canonical path: src/swarmy/{rel}"
    # Built-in modules live in the repository-root agents/ directory and ship
    # inside the wheel as swarmy/agents (arch §3.1/§8.7, D40).
    agents_root = SRC_ROOT.parent.parent / "agents"
    for module in ("crawler", "xss-detector"):
        assert (agents_root / module / "AGENT.md").is_file(), (
            f"missing built-in module: agents/{module}/AGENT.md"
        )


def test_tools_may_import_riskclass_without_cycle() -> None:
    """``tools.*`` can import ``RiskClass`` from guardrails.models, no cycle (AC T1.4.1).

    The proof is by fresh import under a ``sys.modules`` snapshot: importing
    ``swarmy.guardrails.models`` must load no other swarmy module (besides
    the two parent packages) and no L0 module at all — therefore an import
    from ``swarmy.tools.*`` cannot close a dependency cycle.
    """
    snapshot = {
        name: sys.modules[name]
        for name in sys.modules
        if name == "swarmy" or name.startswith("swarmy.") or name.split(".")[0] in L0_ROOTS
    }
    for name in [n for n in sys.modules if n == "swarmy" or n.startswith("swarmy.")]:
        del sys.modules[name]
    try:
        models = importlib.import_module("swarmy.guardrails.models")
        loaded_swarmy = sorted(
            name
            for name in sys.modules
            if (name == "swarmy" or name.startswith("swarmy."))
            and sys.modules.get(name) is not snapshot.get(name)
        )
        loaded_l0 = sorted(
            name
            for name in sys.modules
            if name.split(".")[0] in L0_ROOTS and sys.modules.get(name) is not snapshot.get(name)
        )
        assert models.RiskClass("verify") is models.RiskClass.VERIFY
        assert set(loaded_swarmy) == {"swarmy", "swarmy.guardrails", "swarmy.guardrails.models"}, (
            f"guardrails.models must be importable without the rest of swarmy, got {loaded_swarmy}"
        )
        assert not loaded_l0, (
            f"guardrails.models must stay free of the L0 stack, got {sorted(loaded_l0)}"
        )
    finally:
        # Restore the *original* module objects (not fresh re-imports): other
        # modules and already-collected test files hold references to the
        # classes defined in the snapshot modules, so re-importing by name
        # would create duplicate class objects (``isinstance`` false negatives,
        # monkeypatches landing on a module nobody uses).
        for name in [
            n
            for n in sys.modules
            if (n == "swarmy" or n.startswith("swarmy.")) and n not in snapshot
        ]:
            del sys.modules[name]
        for name, module in snapshot.items():
            sys.modules[name] = module


# ---------------------------------------------------------------------------
# Structural pins from the spec tree (specs/architecture, specs/contracts):
# claims the RULES table alone cannot police. Each test cites the spec
# statement it enforces; the pins fail loudly when the code drifts from the
# documented boundary instead of failing silently.
# ---------------------------------------------------------------------------

#: The closed set of files that may import an L0 root at all — the wrapper
#: table of specs/architecture/layers.md / the specs/contracts/l0-deepagents.md
#: boundary rule: nine module-level wrappers plus the lazy function-local
#: ``init_chat_model`` import of ``core/session.py::_chat_model`` (the judge
#: model seam). Every other file under ``src/swarmy`` — the module loader
#: included — imports no L0 root.
L0_WRAPPER_FILES: frozenset[str] = frozenset(
    {
        "core/engine.py",
        "core/runtime.py",
        "core/hitl.py",
        "core/nudges.py",
        "core/skills.py",
        "core/mcp.py",
        "core/session.py",
        "guardrails/pipeline.py",
        "tools/projector.py",
        "tools/errors.py",
    }
)


def _files_importing_l0(root: Path | None = None) -> set[str]:
    """Relative paths of the files under ``root`` importing an L0 root at runtime.

    Module-level and function-local imports alike (the lazy ``_chat_model``
    import of ``core/session.py`` counts); ``TYPE_CHECKING``-only imports do
    not — they create no runtime coupling (the same reading as the gate).
    """
    root = SRC_ROOT if root is None else root
    offenders: set[str] = set()
    for path in _iter_swarmy_sources(root):
        module = _module_name(path, root)
        current_package = "swarmy" if module == "swarmy" else module.rpartition(".")[0]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if any(
            name.split(".")[0] in L0_ROOTS and not typing_only
            for name, typing_only in _imported_roots(tree, current_package)
        ):
            offenders.add(path.relative_to(root).as_posix())
    return offenders


def test_l0_imports_are_confined_to_the_wrapper_set() -> None:
    """Direct L0 imports exist only in the nine wrappers plus the lazy judge seam.

    The ``forbid_l0`` rows cannot police ``swarmy.core`` and ``swarmy.modules``
    (the wrapper files live in those packages, so their rules set no
    ``forbid_l0``) — this pin is what catches a *new* ``core/`` or ``modules/``
    file importing deepagents or langchain directly, and what keeps the
    documented wrapper table honest when a wrapper is renamed or removed.
    specs/architecture/layers.md invariant ("direct L0 imports exist only in
    the nine wrapper files … plus the lazy ``_chat_model`` import") and
    specs/contracts/l0-deepagents.md boundary rule ("every other swarmy
    package imports no L0 root at all"; the loader "composes the SubAgent
    dicts without importing an L0 root itself").
    """
    assert _files_importing_l0() == L0_WRAPPER_FILES, (
        "files importing L0 roots must match the documented wrapper set — update "
        "the wrapper table in specs/architecture/layers.md together with this pin"
    )


def test_create_deep_agent_has_exactly_one_call_site() -> None:
    """``create_deep_agent`` is called from exactly one place: ``Engine._compile``.

    specs/domains/session/engine.md invariant 1 / the
    specs/contracts/l0-deepagents.md interface table (G3): ``core/engine.py``
    is the single place swarmy touches the untyped L0 assembly API. A second
    call site anywhere in the tree would mean orchestration logic outside the
    audited seam — and an unreviewed widening of the only ``ANN401``-relaxed
    file.
    """
    call_sites: list[str] = []
    for path in _iter_swarmy_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Name) and node.func.id == "create_deep_agent":
                call_sites.append(path.relative_to(SRC_ROOT).as_posix())
            elif isinstance(node.func, ast.Attribute) and node.func.attr == "create_deep_agent":
                call_sites.append(path.relative_to(SRC_ROOT).as_posix())
    assert call_sites == ["core/engine.py"], (
        f"create_deep_agent must be called only from core/engine.py, found: {call_sites}"
    )


def test_no_source_reads_environment_variables() -> None:
    """Nothing under ``src/swarmy`` reads the process environment.

    specs/domains/configuration.md ("There are no environment variables:
    nothing in ``swarmy`` reads ``os.environ`` — all inputs are the flags,
    the YAML documents and the TTY probe") and specs/domains/cli.md ("The
    environment contributes nothing"). A stray ``os.environ``/``os.getenv``
    access would open an undeclared configuration surface that bypasses the
    fail-fast resolution chain and the audit snapshot.
    """
    offenders: list[str] = []
    for path in _iter_swarmy_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in {"environ", "getenv"}:
                offenders.append(f"{path.relative_to(SRC_ROOT).as_posix()}: {node.id}")
            elif isinstance(node, ast.Attribute) and node.attr in {"environ", "getenv"}:
                offenders.append(f"{path.relative_to(SRC_ROOT).as_posix()}: {node.attr}")
    assert not offenders, f"src/swarmy must not read the environment: {offenders}"


def test_projector_module_imports_nothing_from_swarmy() -> None:
    """``tools/projector.py`` imports nothing from swarmy (context-projection.md).

    The RULES row for ``swarmy.tools.projector`` only forbids
    ``core``/``modules``/``tui``; specs/domains/context-projection.md is
    stricter: the projector is a pure ``str -> str`` sanitizer whose secret
    rules are injected at construction ("the projector module imports nothing
    from ``swarmy``", arch §2.5). A swarmy import here would let the
    sanitization boundary reach back into the domain core.
    """
    path = SRC_ROOT / "tools" / "projector.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    swarmy_imports = [
        name
        for name, _typing_only in _imported_roots(tree, "swarmy.tools")
        if name == "swarmy" or name.startswith("swarmy.")
    ]
    assert not swarmy_imports, (
        f"the projector must stay a swarmy-free leaf, found: {swarmy_imports}"
    )
