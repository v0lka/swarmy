# Skills

## Purpose

The two agentskills.io skills containers of the platform: the orchestrator-level repository-root `skills/` directory (shipped inside the wheel as `swarmy/skills`, loaded automatically — no config key) and the per-module `skills/` directories next to each `AGENT.md`. Both are validated fail-fast before the first LLM call and mounted read-only into the L0 `SkillsMiddleware` through one composite backend.

## Key Files

- `src/swarmy/core/skills.py` — container validation, `ReadOnlySkillsBackend`, the composite build, `OrchestratorSkills`.
- `src/swarmy/modules/loader.py` — `module_skills_route` / `MODULE_SKILLS_ROUTE_PREFIX` (the module route naming), `scan_skill_scripts` (the shared `skills/**/*.py` static scan), `_check_skills_route` (fork/route rules).
- `src/swarmy/core/engine.py` — mounts the composite (`build_skills_backend`) and hands `skills=` / the backend to `create_deep_agent`.
- `skills/README.md` — the shipped container's own description (v0.1 ships the container with a README only — an empty container is valid).
- `.agents/skills/create-swarmy-agent/` — the repository-local scaffold skill (module scaffolding; not part of the shipped container).

## Core Types

`SkillFrontmatter` (`extra="ignore"`, frozen): `name` (1..64 chars, must
equal the directory name), `description` (1..1024), `license?`,
`compatibility?` (≤ 500 chars), `metadata?`. `SkillsError` — the
aggregated fail-fast report (`problems: tuple[str, ...]`, "orchestrator
skills loading failed, N problem(s): …"). `ReadOnlySkillsBackend` —
`FilesystemBackend(root_dir=…, virtual_mode=True)` with every mutation
refused (write/edit/delete/`upload_files` return error results: "read-only
skills route: …"). `OrchestratorSkills` — the validated container bundle:
`root`, `names` (sorted skill dir names), `sources` (`["/skills/"]`, the
L0 skills list). Constants: `SKILLS_ROUTE = "/skills/"`,
`MODULE_SKILLS_ROUTE_PREFIX = "/module-skills/"` (module route:
`/module-skills/<name>/`), `MAX_SKILL_NAME_LENGTH = 64`,
`MAX_SKILL_DESCRIPTION_LENGTH = 1024`,
`MAX_SKILL_COMPATIBILITY_LENGTH = 500`. Both readers (swarmy and L0) share
the pinned frontmatter pattern — a `---` block at the first line. Enforced
by `TestLoadOrchestratorSkills`, `TestSkillsError`,
`TestReadOnlyBackend` and `TestBuiltinSkillsRoot`
(`tests/unit/core/test_skills.py`).

## Flow

```
session start
  ├─ loader: module skills   per module with skills/: name checked as a route
  │                           segment, skills/**/*.py statically scanned
  │                           (the module-tools deny list), the SubAgent dict
  │                           gets skills=["/module-skills/<name>/"]
  ├─ load_orchestrator_skills(builtin_skills_root())
  │     ├─ root: <pkg>/skills (wheel) or <repo>/skills (checkout);
  │     │      None/missing = no skills (an optional container — the
  │     │      engine compiles without SkillsMiddleware); an empty
  │     │      container is valid and yields None as well
  │     ├─ every immediate subdirectory: must be a well-formed skill —
  │     │      SKILL.md present and not a symlink, parseable frontmatter,
  │     │      name rules (lowercase alphanumerics + single hyphens, no
  │     │      leading/trailing hyphen, == directory name)
  │     ├─ every skills/**/*.py: the forbidden-import / raw-egress static
  │     │      scan (the same rules as tools/*.py — skill scripts execute
  │     │      with operator privileges)
  │     └─ any problem → SkillsError (all problems of the whole container
  │                        at once); L0 would only warn-and-skip — here the
  │                        session start aborts
  ├─ build_skills_backend(orchestrator, module_skills_routes(registry))
  │     CompositeBackend(default=StateBackend(), routes={
  │        "/skills/": ReadOnlySkillsBackend(<container>),
  │        "/module-skills/<name>/": ReadOnlySkillsBackend(<module>/skills),
  │        … })
  │     — None when no route exists: L0 keeps its default StateBackend,
  │       the pre-skills assembly byte for byte
  └─ Engine.build → create_deep_agent(skills=skills.sources,
       backend=composite) — L0 builds every subagent's SkillsMiddleware on
       the same composite, which is what makes the module routes resolvable
```

Enforced by `TestLoadOrchestratorSkills`, `TestModuleSkillsRoutes`
(`tests/unit/core/test_skills.py`), the module loader route/fork tests
(`tests/unit/modules/test_loader.py`) and the skills mounting tests in
`tests/unit/core/test_session.py`.

At runtime the orchestrator's first step re-lists the container (`reload_skills` when skills are wired): a resumed thread keeps the skill index checkpointed by the previous run, so skills added in between would otherwise stay invisible. L0 progressive disclosure (metadata → instructions → resources) is used as documented: `mode: fork` subagents inherit the orchestrator's skills, `isolated` ones keep only their module skills (upstream L0 behavior — kept as intent).

## Invariants

- Fail-fast before the first LLM call: every problem of the whole orchestrator container is collected into one `SkillsError`; L0's own warn-and-skip behaviour never runs (swarmy aborts first) — enforced by `TestSkillsError`.
- Skill `name` must be a lowercase-alphanumeric/hyphen string that equals the directory name; `description` ≤ 1024 chars — L0 would truncate or skip silently, here both are problems — enforced by `TestLoadOrchestratorSkills`.
- Both skills surfaces are **read-only routes**: `ReadOnlySkillsBackend` refuses write/edit/delete/upload — a prompt-injected orchestrator cannot rewrite the vetted instructions it loads at every session start — enforced by `TestReadOnlyBackend`.
- The default L0 `StateBackend` cannot read disk paths, so skills directories never reach L0 as disk paths — only the virtual `/skills/` and `/module-skills/<name>/` routes through the composite.
- `/module-skills/<name>/` is a separate namespace from `/skills/`: a skill named like a module can never shadow the module route — enforced by `TestModuleSkillsRoutes`.
- Every `skills/**/*.py` script (both containers) passes the same forbidden-import / raw-egress static scan as module tools; non-Python scripts are outside the AST scan's reach — operator vetting covers them — enforced by the loader's script-scan tests (`tests/unit/modules/test_loader.py`).
- A `mode: fork` module cannot carry `skills/` (loader fail-fast); the orchestrator container has no config key — every skill found is loaded automatically.
- Skill directories (and the `SKILL.md` itself) must not be symlinks — enforced by `TestLoadOrchestratorSkills`.

## Configuration

There is no configuration surface: the orchestrator container is discovered by the two-layout resolution (`<pkg>/skills` or `<repo>/skills`) and loaded automatically; module skills arrive with their modules. The only tunables are the validation limits pinned to the L0 constants (name 64, description 1024, compatibility 500).

## Extension Points

- An orchestrator skill: a new `skills/<skill-name>/` directory (SKILL.md + optional `scripts/`, `references/`, `assets/`) — validated and mounted at the next session start, no wiring change.
- A module skill: a `skills/` directory inside the module — the loader names the route and the composite mounts it; the module `name` must be a valid route segment.
- The scaffold skill `.agents/skills/create-swarmy-agent/` (repository-local, not shipped) scaffolds whole modules — its `.agents/skills/create-swarmy-agent/scripts/check_module.py` loads a directory through the real `ModuleLoader` as a dry run.

## Related Specs

- [modules/README.md](modules/README.md) — the module side of the contract (route-name rules, fork restriction, script scan).
- [session/engine.md](session/engine.md) — where the composite backend is mounted into the L0 assembly.
- [../architecture/layers.md](../architecture/layers.md) — the L0/L1 seam the backends sit on.
- [guardrails/README.md](guardrails/README.md) — the scan vocabulary shared with module tools.
