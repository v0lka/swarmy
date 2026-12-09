# Configuration

## Purpose

The `session.yaml` document, its resolution chain (CLI flags → file →
code defaults) into the immutable `SessionConfig`, the audit snapshot
written into the session folder, and the operator-secrets half
(`secrets.yaml`, mode 600, addressed by masked references).

## Key Files

- `src/swarmy/core/config.py` — `SessionConfig` and its section models,
  `SecretsConfig` / `SecretCategory`, `load_secrets` / `write_secrets`,
  `snapshot_yaml`, `ConfigError` / `SecretsConfigError`.
- `src/swarmy/core/session.py` — the only `snapshot_yaml` call site
  (written once at `Session.open`); the operator seams that change state
  at runtime.
- `src/swarmy/tools/projector.py` — `mask_reference` (the
  `<masked:secret-name>` format), `DEFAULT_BUDGETS` for the `context`
  section.
- `src/swarmy/tools/limits.py` — `ResourceLimits` (the `limits` section).
- `src/swarmy/tools/scope.py` — `ScopeEntries` (the `scope` section).
- `src/swarmy/tools/platform.py` — `substitute_secret_references` /
  `substitute_secret_args` (the tool-boundary substitution).
- `src/swarmy/cli.py` — the CLI override half of the resolution chain;
  see [cli.md](cli.md).

## Core Types

`SessionConfig` — immutable, fully resolved, strict
(`model_config = ConfigDict(frozen=True, extra="forbid")`; unknown keys
are rejected, which is also the proof that layer-1 invariants are not
configurable). Build it only through `SessionConfig.load` or direct
construction in tests:

```python
class SessionConfig(BaseModel):
    target: TargetConfig                      # base_url: HttpUrl, notes: str = ""
    scope: ScopeEntries = Field(default_factory=ScopeEntries)
    profile: Literal["paranoid", "normal", "yolo"] = "normal"
    mode: Literal["interactive", "mission"] = "interactive"
    model: str | None = None                  # "provider:model" (D1)
    limits: ResourceLimits = Field(default_factory=lambda: _DEFAULT_LIMITS.model_copy())
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    guardrails: GuardrailsConfig = Field(default_factory=GuardrailsConfig)
    judge: JudgeConfig = Field(default_factory=JudgeConfig)
    policies: list[PolicySpec] = Field(default_factory=list)
    mcp_servers: list[str] = Field(default_factory=list)     # D50
    agents_dirs: list[Path] = Field(default_factory=list)    # user module roots

    @classmethod
    def load(cls, cli_overrides: Mapping[str, object] | None = None,
             config_path: Path | None = None) -> SessionConfig: ...

class ConfigError(Exception):
    problems: tuple[str, ...]      # every problem of the resolution, one report
```

The section models (all `extra="forbid"`):

```python
class TargetConfig(BaseModel):
    base_url: HttpUrl              # required
    notes: str = ""

class MemoryConfig(BaseModel):
    search_backend: Literal["fts5"] = "fts5"    # "vec" is rejected, not ignored

class ContextConfig(BaseModel):
    budgets: dict[str, int] = Field(default_factory=lambda: dict(DEFAULT_BUDGETS))
    # every budget must be >= 1

class GuardrailsConfig(BaseModel):
    engine_rules: bool = True      # layer 2 only; layer 1 is never configurable

class JudgeConfig(BaseModel):
    tools: list[str] = Field(default_factory=list)   # risk classes, pre-call band
    model: str | None = None                          # None = judge off
    confidence_threshold: float = Field(default=0.7, ge=0.0, le=1.0)
    timeout_s: float = Field(default=15.0, gt=0.0)

class PolicySpec(BaseModel):
    on: str | list[str]                              # event type(s)
    action: Literal["notify_orchestrator", "notify_tui", "ignore"]
    template: str | None = None
```

Secrets (arch §12.3, AD-5):

```python
SECRETS_FILENAME: Final[str] = "secrets.yaml"
SECRETS_FILE_MODE: Final[int] = 0o600
SESSION_CONFIG_FILENAME: Final[str] = "session.yaml"
PROFILE_VALUES: Final[tuple[str, ...]] = ("paranoid", "normal", "yolo")
MODE_VALUES: Final[tuple[str, ...]] = ("interactive", "mission")

class SecretCategory(StrEnum):
    AUTH_HEADERS = "auth_headers"
    COOKIES = "cookies"
    TOKENS = "tokens"

class SecretsConfig(BaseModel):          # frozen, extra="forbid"
    auth_headers: dict[str, str] = Field(default_factory=dict)
    cookies: dict[str, str] = Field(default_factory=dict)
    tokens: dict[str, str] = Field(default_factory=dict)
    # names unique across categories, names and values non-empty

    def secret_values(self) -> dict[str, str]        # name → raw (projector wiring)
    def masked_snapshot(self) -> dict[str, str]      # "<category>.<name>" → "<masked:name>"
    def secret_value(self, category: SecretCategory | str, name: str) -> str

def load_secrets(path: Path) -> SecretsConfig: ...   # enforces 0600 (POSIX)
def write_secrets(path: Path, config: SecretsConfig) -> None: ...
def snapshot_yaml(config: SessionConfig, secrets: SecretsConfig | None = None) -> str: ...
```

## Flow

Resolution (highest priority first — a `None` CLI value is an absent flag
and never shadows the file):

```text
CLI flags (--profile/--mode/--model/--agents-dir/--session-dir is folder,
            not config) ──► session.yaml document ──► field defaults of
            SessionConfig (the conservative code defaults)
     │                          │
     └── SessionConfig.load(cli_overrides, config_path)
              all problems (missing/unreadable file, invalid YAML,
              non-mapping document, every validation error) collected
              into ONE ConfigError → fail-fast report, exit 2, no UI
```

Special normalizations on the way in: YAML 1.1 resolves the plain scalar
key `on` to boolean `True` (PyYAML), so the `policies[].on` key is renamed
back to `"on"` before validation; `mcp_servers` entries must be remote
`http(s)` URLs with a host (stdio is deliberately inexpressible, ASI04).

The snapshot — the session's own audit copy:

```text
Session.open ──► _write_snapshot(session_dir, snapshot_yaml(config, secrets))
     session.yaml = YAML dump of the RESOLVED config (mode="json")
                    + "secrets": the masked reference map (or {} when none)
                    + the audit header comment
```

Written **once**, at session start. Runtime operator changes are not
rewritten into it: `extend_scope` journals `ScopeChanged` (operator
additions are journaled for audit, not persisted to the snapshot — D28),
and `set_mode` journals an `OperatorDecision` (`mode-switch:<mode>`). A
resumed session starts from this snapshot (`--resume` rebuilds the config
from the folder's own `session.yaml`, dropping the secrets reference map
before validation).

Secrets lifecycle:

```text
<config dir>/secrets.yaml ──load_secrets──► SecretsConfig (raw, memory only)
        │                                       │
        │ CLI copies it into the session folder │
        │ as secrets.yaml (mode 600, after the │
        │ D49 dialog decides the folder is fresh)│
        ▼                                       ▼
write_secrets (O_CREAT|O_TRUNC at 0600,  re-chmod)   secret_values() →
                                                       ContextProjector
                                                       (masked before any
                                                       model/journal surface)
agents address secrets by NAME:  "<masked:secret-name>"
        │
        ▼  substitute_secret_args — at the platform tool boundary,
           AFTER the guardrail pipeline has evaluated the reference form:
           rules and journal digests never see the raw value; the HTTP
           client (and the RaceBurstSender) receive the substituted args
```

## Invariants

- `SessionConfig` is frozen: runtime changes go through operator seams
  (`Session.set_mode`, `Session.extend_scope`) that journal an
  `OperatorDecision`/`ScopeChanged` — never a field assignment.
- Resolution is fail-fast with one aggregated report (`ConfigError`,
  `SecretsConfigError` — every problem, never the first only); config
  problems never open the UI.
- Unknown config keys are rejected (`extra="forbid"` everywhere): the
  invariant-protecting layers (scope checking, budget enforcement, layer-1
  guardrails) have no config slot — they cannot be switched off.
- The snapshot is written once, at session start, and mirrors the applied
  (post-resolution) configuration; it is the source of truth for `--resume`.
- Raw secret values live only in `secrets.yaml` (mode 600, POSIX-enforced
  on load and on write; a documented Windows limitation — `chmod` cannot
  express POSIX modes, the operator must protect the folder otherwise) and
  in process memory: never in `session.yaml`, the journal, chat or LLM
  context — those see only `<masked:secret-name>` references
  (`mask_reference`, `masked_snapshot`).
- Secret names are unique across the three categories so a reference stays
  unambiguous; names and values are non-empty.
- Substitution of `<masked:secret-name>` → raw value happens exactly once,
  at the platform tool boundary (after guardrails, before the HTTP client);
  a dangling reference raises `ValueError` naming the known secrets — it
  never leaks a placeholder string to the target.
- The secrets map fed to the projector/client is never journaled; evidence
  files are the only raw-value sink by design.
- Layer-1 limits are always on: `ResourceLimits` fields are required and
  strictly positive — the defaults (below) protect the target when the
  document says nothing.

## Configuration

The full `session.yaml` field table (defaults = the conservative code
defaults, the last resolution layer):

| Key | Type / values | Default | Role |
| --- | --- | --- | --- |
| `target.base_url` | `HttpUrl` | **required** | the authorized target |
| `target.notes` | `str` | `""` | engagement note (e.g. contract id) |
| `scope` | `ScopeEntries` | empty | allowlist: `domains`, `ip_subnets`, `ports`, `schemes` |
| `profile` | `paranoid` \| `normal` \| `yolo` | `normal` | HITL strictness (§7.2) |
| `mode` | `interactive` \| `mission` | `interactive` | orchestrator autonomy (§9.5) |
| `model` | `provider:model` | `None` (engine default) | the orchestrator model (D1) |
| `limits.rate_limit` | `float > 0` | `5` | requests per second, per host |
| `limits.max_concurrent_requests` | `int > 0` | `8` | global, all hosts summed |
| `limits.max_body_bytes` | `int > 0` | `5_242_880` (5 MiB) | request bodies both directions |
| `limits.max_redirect_depth` | `int >= 1` | `5` | redirect hop counter |
| `limits.total_request_budget` | `int > 0` | `5000` | requests per session, atomic |
| `limits.connect_timeout_s` | `float > 0` | `10` | connect timeout |
| `limits.read_timeout_s` | `float > 0` | `30` | read timeout |
| `memory.search_backend` | `fts5` | `fts5` | v0.1 accepts `fts5` alone (`vec` rejected) |
| `context.budgets` | `dict[str, int]`, each `>= 1` | `DEFAULT_BUDGETS` | §6.8 byte budgets: `http_preview_bytes 20_000`, `memory_result_bytes 8_000`, `race_preview_bytes 2_000`, `race_result_bytes 72_000`; unknown classes fall back to `default_budget_bytes = 4_000` |
| `guardrails.engine_rules` | `bool` | `True` | layer-2 engine rules toggle |
| `judge.tools` | `list[str]` | `[]` | risk classes served pre-call (empty = post-call only) |
| `judge.model` | `str` \| `null` | `null` (off) | the judge model |
| `judge.confidence_threshold` | `float 0..1` | `0.7` | judge escalation threshold |
| `judge.timeout_s` | `float > 0` | `15.0` | judge call timeout |
| `policies` | `list[PolicySpec]` | `[]` (defaults live in §9.3 wiring) | `on` (type or list) → `action` (`notify_orchestrator` / `notify_tui` / `ignore`), optional `template` |
| `mcp_servers` | `list[str]`, remote `http(s)` URLs | `[]` | D50 remote MCP servers |
| `agents_dirs` | `list[Path]` | `[]` | user subagent-module roots |

`secrets.yaml` (in the config directory for a fresh start, copied into the
session folder): a mapping of the three category names, each a
`name → raw value` mapping — e.g.
`auth_headers: {x-api-key: "…"}`, `cookies: {session: "…"}`,
`tokens: {bearer: "…"}`.

There are **no environment variables**: nothing in `swarmy` reads
`os.environ` — all inputs are the flags ([cli.md](cli.md)), the YAML
documents and the TTY probe.

## Extension Points

- A new config section: a `BaseModel` with `extra="forbid"` plus a field
  with a conservative default on `SessionConfig` — the resolution chain,
  the fail-fast report and the snapshot pick it up unchanged (only
  `--resume`-relevant flags need a CLI decision).
- A new secret category: add the `SecretCategory` member and its field on
  `SecretsConfig` — the name-uniqueness validator, `masked_snapshot` and
  `secret_values` iterate the enum, so everything downstream (projector
  masking, tool-boundary substitution) follows.
- Runtime-changeable settings go through operator seams with journaling
  (`set_mode` is the reference shape: recompile on the same checkpointer,
  journal the `OperatorDecision`) — never through a mutable config.

## Related Specs

- [cli.md](cli.md) — the flag half of the resolution chain and the
  folder/secrets preparation.
- [session/README.md](session/README.md) — where the snapshot is
  written and the operator seams live.
- [context-projection.md](context-projection.md) — the projector the
  `context.budgets` configure and the masking of secret values.
- [guardrails/README.md](guardrails/README.md) — the `profile`
  strictness semantics and the judge band.
- [mcp.md](mcp.md) — the `mcp_servers` contract (D50).
- [../architecture/security-model.md](../architecture/security-model.md) —
  the secrets trust boundary (AD-5) and the raw-vs-projected split.
