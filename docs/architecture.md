# Architecture

Status: **frozen at the Phase 1 gate (P1-12d, 2026-11-20).** §4–§11 are real code (P1-07: §4–§6, §8; P1-08: §7, §9–§11; P1-12a–d: the gate fixes). Signatures below are summaries; the docstrings in the named modules are authoritative.
Changing a frozen interface is a spec change (SPEC §18 rule 5): record it in `PROGRESS.md` (and in SPEC §20 when it touches a [REC] decision or §12), update this file in the same change, and have `spec-reviewer` check it.
Still **drafts**, which later phases may change by recording it here: §11's knowledge interfaces (Phases 2–5), and `RunStore.add_eval`/`evals` and `EvalResult` (P9-01). Migration `0001` is frozen too: schema changes are new revisions.
The signatures assume the proposals in `docs/decisions.md`, referenced below as A1, B2 and so on.

## 1. Processes and trust boundaries

| Zone | Holds | Never |
|---|---|---|
| **Orchestrator (host process)** | DB, artifacts, GitHub token, Claude OAuth token, host mirror repo | Executes repo code; runs git inside the workspace (A2) |
| **Agent runtime subprocess** (Claude Code via the SDK) | OAuth token only; temp `cwd` and `HOME`; only `mcp__mpilot__*` tools (A5) | Built-in tools, user settings, plugins, the GitHub token |
| **Work container** (gVisor, `network_mode=none`) | `/workspace` bind mount (uid = host uid), caches | Credentials; any network (A7) |
| **Install container** (gVisor, short-lived, per-run internal network) | Same image, a folder of its own instead of the workspace; used only by `fetch` (§9.3) | Credentials; any host except through the proxy on port 443 (A7) |
| **Egress proxy container** | Registry allowlist (Host + SNI, port 443 only) | Anything off the allowlist (denied and logged) |

Data paths:
- **Model → tool:** the model asks for a tool → in-process MCP server → `ToolHost` → pre-policy → `Tool.run` → post-policy (redaction) → back to the model. Read and edit tools act on `Workspace` on the host (A1); everything that executes runs through `Sandbox.exec`.
- **Diff, gate and PR (SPEC §9.5):** the host records snapshots as mirror refs (phases, attempts) → builds one mirror commit per phase from consecutive snapshots → checks that the mirror tree equals the walked tree → runs the **whole pipeline in a fresh sandbox built from that commit**, which every success signal and gate check judges → `VcsAdapter.push_branch` of exactly that commit (H1 checked again inside the adapter).
- **Child processes:** every subprocess (Docker, git, the SDK, tree-sitter) starts through `core.spawn` with an explicit env. The GitHub token is removed from the orchestrator's own env at startup (A10).

## 2. Package layout (adds to SPEC §15)

```
src/mpilot/
  core/        types.py (enums, ids), clock.py, errors.py, tokens.py (B3 estimator), spawn.py (A10)
  models/      domain.py (Pydantic, §12), artifacts.py (trees, diffs, blobs, FinalVerification,
               ApiPattern, ExportManifest), state.py (Checkpoint, BudgetState, failure history),
               tables.py (SQLAlchemy, P1-09), migrate.py + migrations/ (Alembic, shipped in the
               package, no alembic.ini), store.py (RunStore impl, P1-10)
  config.py    settings + NFR-12 validation + config_hash
  orchestrator/ base.py (interfaces), states.py (pure transition table), machine.py (the driver),
               context.py (what a state's handler gets and returns), watch.py (lease heartbeat),
               events.py, budget.py, bench.py (a run's sandbox, workspace, mirror), handlers.py
               (the work of each state), wiring.py (`build_driver`), checkpoint.py, loop.py
  agents/      runtime.py, sdk_runtime.py, messages_runtime.py, fake_runtime.py, cassette.py,
               router.py, roles/<role>.py, prompts/<role>.md, schemas.py
  tools/       base.py (Tool, ToolHost), files.py, search.py, exec.py, knowledge.py, mcp_server.py
  policy/      hooks.py (tool policies), gate.py (GateInput, PolicyCheck, evaluate_gate),
               integrity.py, diff_limits.py, secrets.py, licenses.py,
               allowed_files.py, branch.py, test_files.py (D2 classifier)
  testing/     policy.py (E1 marker plugin), doubles.py (P1-07 doubles), infra_doubles.py (P1-08
               doubles: in-memory sandbox, workspace, mirror, store, bus, budget), all mypy-checked
  sandbox/     base.py (interfaces), driver.py (Docker), workspace.py (host-side safe FS, A1), ignore.py,
               network.py, proxy/, e2b.py
  vcs/         base.py (CredentialProvider, VcsAdapter, Mirror), git.py, intake.py, github.py, mirror.py, patch.py
  verify/      base.py (Verifier)        knowledge/  base.py (drafts)
  detect/  codemods/registry.yaml  telemetry/  api/  web/
```

## 3. Core enums and value types (`core/types.py`)

```python
class Tier(StrEnum): OPUS = "opus"; SONNET = "sonnet"            # no other members, ever
class Effort(StrEnum): HIGH = "high"; MEDIUM = "medium"          # no other members, ever
class Role(StrEnum): ANALYZER; PLANNER; EDITOR; DIAGNOSER; CRITIC; EXPLORER; PR_WRITER; B2_SINGLE_SHOT; B3_GENERIC
class StepType(StrEnum): BUMP; CODEMOD; EDIT_CLUSTER; CONFIG; TEST_TOUCH; VERIFY
class RunStatus(StrEnum):  # SPEC §7.4, one member per state plus terminal END_* members
    INIT; CLONED; ENV_DETECTED; BASELINE_OK; ANALYZED; PLANNED; AWAITING_APPROVAL; BUMPED;
    CODEMODS_APPLIED; REPAIR_LOOP; INTEGRITY_CHECK; REVIEW; PR_OPENED; ESCALATED; PAUSED_LIMIT;
    END_SUCCESS; END_BASELINE_RED; END_REJECTED; END_BUDGET_EXCEEDED; END_ERROR; END_ESCALATED;
    END_CANCELLED                                                  # C6 [SPEC]
class FailureCategory(StrEnum): ...  # exactly the entries of SPEC §14.5 (17 in v1.4, incl. CANCELLED)
class Outcome(StrEnum): IMPROVED; SAME; REGRESSED; GREEN          # C1
class StopReason(StrEnum): COMPLETED; SCHEMA_INVALID; MAX_TURNS; BUDGET_STOP; TOOL_CALL_CAP
    # §12 LLMCall.stop. Usage/rate limit raises UsageLimitError instead (row: limit_error, stop None);
    # cancellation is asyncio.CancelledError. Lives here so models/domain.py can use it
class ExitCode(IntEnum): SUCCESS=0; FAILED=1; INPUT_ERROR=2; BASELINE_RED=3; BUDGET_EXCEEDED=4; PAUSED=5
def exit_code_for(status: RunStatus, *, input_error: bool = False) -> ExitCode: ...
                                                                  # C6 matrix: every terminal state + PAUSED_LIMIT (5);
                                                                  # END_ERROR with Run.input_error is 2;
                                                                  # the CLI returns 130 when interrupted in AWAITING_APPROVAL

@dataclass(frozen=True)
class Usage: input_tokens: int; output_tokens: int; cache_read_tokens: int; cache_write_tokens: int
    def cap_tokens(self) -> int: ...  # input + output + cache_write + ceil(0.1 * cache_read)  (B2)

# D9 [SPEC]: TestResult (§12) gains passed_ids and failed_ids: frozenset[str]
# executed_count = passed + failed + errors (skipped excluded)
```

Domain models are the §12 classes, one Pydantic v2 model each, with IDs as `NewType` strings (`RunId`, `StepId` and so on).
`LLMCall.tier/effort` and `RoutingDecision.tier/effort` use the enums above, so an invalid value can't even be represented.

## 4. Agent runtime (`agents/runtime.py`)

```python
class ModelChoice(BaseModel, frozen=True):           # rejects Haiku, Opus+medium, tier/model mismatch
    tier: Tier; effort: Effort; model_id: str

class RoleCallRequest(BaseModel, frozen=True):       # serializable: cassettes key on request_hash() (B6)
    context: ToolContext                             # run, step, role, caller, role_call_id, max_tool_calls (§6)
    choice: ModelChoice; routing_decision_id: RoutingDecisionId
    system_prompt: str                               # stable prefix: rules, H6, tool docs, repo map (§10.3)
    user_prompt: str                                 # untrusted content already in <untrusted_repo_content>
    tool_allowlist: frozenset[str]                   # bare registry names; exposed as mcp__mpilot__<name>
    output_schema: dict[str, Any]                    # must require `confidence: number [0, 1]` (validated)
    max_turns: PositiveInt                           # already clamped by the BudgetManager (B2)
    call_id -> LLMCallId; role -> Role
    def request_hash(self) -> str: ...               # content only: random run/call/step/attempt/
                                                     # routing IDs excluded, so a replay matches (B6)

class RoleCallResult(BaseModel, frozen=True):
    call_id: LLMCallId; stop: StopReason
    output: dict[str, Any] | None                    # present exactly when stop == COMPLETED
    model_id: str; effort_applied: Effort            # what actually ran, never just what was asked
    models_seen: frozenset[str]                      # A4 guard; Haiku unrepresentable
    thinking_enabled: bool; usage: Usage; turns: int; latency_ms: int
    tool_call_ids: tuple[ToolCallId, ...]            # every invoke, allowed and denied; <= max_tool_calls + 1

def check_result(req: RoleCallRequest, res: RoleCallResult) -> None:
    """Orchestrator-side second line: ForbiddenModelError (other model), LockdownViolation
    (thinking off), RuntimeCallError (call id, effort, turns, or more than max_tool_calls + 1
    invocations: the cap refusal itself is normal, a call after it is a runtime bug)."""

class RuntimeCapabilities(BaseModel, frozen=True):
    per_call_effort: bool; default_effort_verified_high: bool       # B1 fallback needs both
    prompt_caching: bool; context_editing: bool                     # verified in P4-01
class SelftestCheck(BaseModel, frozen=True): name: str; passed: bool; detail: str
class SelftestReport(BaseModel, frozen=True): runtime: str; checks: tuple[SelftestCheck, ...]; passed -> bool

class BudgetGuard(Protocol):                         # from BudgetManager.guard() (P1-08, P4-16)
    def after_turn(self, usage: Usage | None) -> None: ...   # None = runtime can't report per turn
    def before_tool_call(self) -> None: ...                  # both raise BudgetExceededError

class AgentRuntime(Protocol):
    name: str; capabilities: RuntimeCapabilities     # read-only properties
    def check_lockdown_static(self) -> None: ...     # §8.1 items 1-10 at every start; LockdownViolation
    async def call(self, req: RoleCallRequest, tools: ToolHost, guard: BudgetGuard) -> RoleCallResult:
        """Thinking always on; exposes only req.tool_allowlist. Per turn, in this order:
        when the response arrives, guard.after_turn(usage_or_None) FIRST (a crossed cap ->
        BUDGET_STOP, none of the turn's tool calls run; overshoot <= one turn); then per tool
        call: guard.before_tool_call() -> tools.invoke(name_as_sent, args, req.context) ->
        for_model(); after a TOOL_CALL_CAP refusal the next tool call ends the call
        (TOOL_CALL_CAP). A turn without tool calls is the final answer (COMPLETED or
        SCHEMA_INVALID); none by req.max_turns -> MAX_TURNS. Raises UsageLimitError,
        ForbiddenModelError, LockdownViolation, RuntimeCallError."""
    async def selftest(self) -> SelftestReport: ...
```

Implementations: `AgentSDKRuntime` (default), `MessagesRuntime` (optional), `FakeRuntime` (scripted), `CassetteRuntime` (replay, B6).
Test double: `testing.doubles.EchoRuntime`.

Helpers in `agents/runtime.py` every runtime shares:

```python
def schema_errors(schema: dict, answer: dict) -> list[str]: ...    # JSON Schema 2020-12; non-empty => SCHEMA_INVALID
def llm_call_from(req: RoleCallRequest, res: RoleCallResult, *, runtime: str,
                  redact: Callable[[str], str], api_equiv_usd: float = 0.0) -> LLMCall: ...
    # step_id/attempt_id/parent_call_id from req.context; stop, turns, and the final answer as
    # output: redact() runs on its canonical JSON, and the result must still fit output_schema
    # (else ValueError, nothing recorded). The next role is always given this stored output.
RoleCallRequest.content() -> dict          # request_hash() hashes this; part_hashes() hashes each key, for cassette diffs
```

### Scripted runtime and cassettes (`agents/fake_runtime.py`, `agents/cassette.py`, P1-11)

`play()` is the one engine both use: it runs a `ScriptedCall` as the model's side of a role call, through the
real `ToolHost` and `BudgetGuard`. Per model turn: the turn's usage is charged (`after_turn`; a crossed cap ends
the call BUDGET_STOP before any of its tools run); each tool call is guard-checked then `invoke`d; once the host
refuses one with TOOL_CALL_CAP the next ends the call TOOL_CALL_CAP; a `final` answer is validated against the
request's schema (COMPLETED or SCHEMA_INVALID). After the last turn, `raises` fires (usage limit, runtime error).

```python
class ScriptedToolCall(BaseModel, frozen=True):   # name is exactly what the model sends: "Bash" is a valid script
    name: str; args: dict; expect_decision: PolicyDecision | None; expect_deny_code: str | None; expect_output: dict | None
class ScriptedTurn(BaseModel, frozen=True):       # tool calls XOR a final answer
    tool_calls: tuple[ScriptedToolCall, ...]
    final: dict | str | None                      # str = raw text: SCHEMA_INVALID unless it parses to a fitting object
    usage: Usage | None                           # None = no per-turn usage: guard.after_turn(None)
class ScriptedCall(BaseModel, frozen=True):
    turns: tuple[ScriptedTurn, ...]; raises: RaiseKind | None; raise_message: str; expect_role: Role | None
    model_id: str | None; models_seen_extra: tuple[str, ...]; thinking_enabled: bool   # overrides, to build results
    effort_applied: Effort | None; latency_ms: int                                    # check_result must reject
    total_usage: Usage | None                     # the call's usage as finally reported; None = sum of the turns
    @classmethod def answer(output, **kw); @classmethod def using(*tool_calls, then=output, **kw)
class RaiseKind(StrEnum): USAGE_LIMIT; RUNTIME_ERROR
def tool(name: str, **args) -> ScriptedToolCall: ...      # exposes it as mcp__mpilot__<name>
@dataclass(frozen=True)
class PlayedCall: request; result | None; invocations; error | None
async def play(script, req, tools, guard, invocations, *, strict_outputs: bool) -> RoleCallResult: ...

@dataclass
class FakeRuntime:       # script: Sequence[ScriptedCall | Callable[[RoleCallRequest], ScriptedCall]], used in order
    calls: list[PlayedCall]; remaining: int; def assert_exhausted(); lockdown_error: str | None; strict_outputs=True
    # no step left, a script that just stops, or a failed expectation => ScriptDivergedError (loud, never improvised)
```

A cassette (decision B6) is JSON lines: `{"mpilot_cassette": 1}`, then one `CassetteEntry` per recorded role call,
keyed by `request_hash` (content only; IDs excluded). Prompts are never stored, only their per-part hashes;
tool arguments, outputs and answers are, so `write_cassette` requires a `redact` function (the gitleaks scan, P4-22).

```python
class CassetteEntry(BaseModel, frozen=True): request_hash: str; parts: dict[str, str]; role: Role; call: ScriptedCall
def write_cassette(path, entries, *, redact: Callable[[str], str]) -> None: ...   # atomic, deterministic bytes
def read_cassette(path) -> list[CassetteEntry]: ...                              # ValueError names file:line
@dataclass
class CassetteRuntime:   # replay: name "cassette"; same-hash entries used oldest first, once each
    entries; strict_outputs=False; calls; def unused(); def assert_all_used(); @classmethod from_file(path)
    # no matching entry => CassetteMismatchError naming the changed parts ("differs in: user_prompt, tool_allowlist");
    # the recorded tool calls run against the LIVE host, whose allow/deny must equal the recording
    # (else ScriptDivergedError); outputs are compared only when strict_outputs
```

## 5. Model Router (`agents/router.py`)

```python
class StickyState(BaseModel, frozen=True):
    tier_escalated: bool = False; effort_escalated: bool = False
    trigger_fired: bool = False                      # any trigger 1-8 in scope => no medium afterwards
    def covers(self, other: StickyState) -> bool: ...   # no de-escalation; any -> bool

class RoutingCounters(BaseModel, frozen=True):      # per StickyScope in Checkpoint.routing (FR-21)
    policy_denials: int; schema_invalid: int         # trigger 3 inputs; only grow in scope
    last_confidence: Confidence | None; last_confidence_call: LLMCallId | None   # trigger 5; set together
    confidence_calls: frozenset[str]                 # every call folded in: a change of call must be new
    explorer_questions: frozenset[str]               # explorer_question_hash of every question asked
    explorer_flags: frozenset[ExplorerFlag]; pr_template_rejected: bool   # effort-escalation inputs
    def covers(self, other: RoutingCounters) -> bool: ...   # nothing lowered or dropped; one call's
                                                            # confidence never rewritten, never a switch back
    def after_tool_call(self, call: ToolCall) -> RoutingCounters: ...   # +1 denial if denied
    def after_call(self, call: LLMCall) -> RoutingCounters: ...         # schema_invalid or confidence
    def asked(self, question_hash: str) -> RoutingCounters: ...         # a repeat adds REPEATED_QUESTION
    def flagged(self, *flags: ExplorerFlag) -> RoutingCounters: ...
    def pr_rejected(self) -> RoutingCounters: ...
    def apply(self, ctx: RoutingContext) -> RoutingContext: ...         # fills the ctx fields above, only
                                                                        # towards opus/high (min confidence)
def explorer_question_hash(caller: Role, question: str, scope: str | None = None) -> str: ...
    # SHA-256 of caller + NFKC/casefold/whitespace-normalized question and scope

class ExplorerFlag(StrEnum): NO_CITATIONS; OVER_CAP; REPEATED_QUESTION

class RoutingContext(BaseModel, frozen=True):        # no IDs (B9); validated shape
    role: Role; caller: Role | None                  # set exactly for Explorer calls; one of
                                                     # EXPLORE_CALLER_ROLES (Analyzer, Planner, Editor, Diagnoser, Critic)
    step_type: StepType | None; touches_test_config: bool    # Editor/Diagnoser always in a step;
    migration_kind: MigrationKind; usage_sites: int | None   # Analyzer/Planner/PR Writer never
    attempt_in_step: int; attempts_on_signature: int         # 1-based; 0 = not in a step / none
    prev_outcome: Outcome | None; failure_category: FailureCategory | None
    expected_files: int | None; expected_lines: int | None   # None = unknown, never "small"
    has_changelog_mapping: bool; error_maps_to_changelog: bool; is_codemod_followup: bool
    last_confidence: Confidence | None; diagnosis_confidence: Confidence | None
    policy_denials_in_step: int; schema_invalid_in_step: bool
    critic_verdict: CriticDecision | None
    explorer_flags: frozenset[ExplorerFlag]; pr_template_rejected: bool
    sticky: StickyState
    def inputs_hash(self, policies: RoutingPolicies) -> str: ...   # sha256 of canonical JSON

class RoutingPolicies(BaseModel, frozen=True):       # all_opus => all_high; pins re-validated (P1-06)
    policy: RoutingPolicy; effort_policy: EffortPolicy; pins: Mapping[Role, RolePin]
    # SPEC §8.4 "Pins": a pin replaces the default tier/effort only (effort: high only, never
    # medium); triggers, effort
    # escalation, stickiness and medium conditions always apply on top

class RouteOutcome(BaseModel, frozen=True):          # B9: pure result, no IDs
    tier: Tier; effort: Effort; reason_codes: tuple[str, ...]   # at least one
    escalated_from: Literal[Tier.SONNET] | None; effort_escalated_from: Literal[Effort.MEDIUM] | None
    sticky: bool; new_sticky: StickyState; inputs_hash: str
    def to_decision(self, *, decision_id, run_id, step_id, ctx, policies) -> RoutingDecision: ...
        # refuses an outcome whose inputs_hash is not ctx.inputs_hash(policies)

class ModelRouter(Protocol):
    def route(self, ctx: RoutingContext, policies: RoutingPolicies) -> RouteOutcome: ...
        # pure, deterministic; never reads clock, budget or usage

class EscalationTrigger(StrEnum): ...                 # the eight §8.4 triggers, t1 ... t8
def fired_triggers(ctx: RoutingContext) -> frozenset[EscalationTrigger]: ...
def sonnet_allowed_by_default(ctx: RoutingContext) -> bool: ...   # §8.4 "Sonnet allowed only when"
def is_trivial_edit(ctx: RoutingContext) -> bool: ...             # the only Editor medium case
def minimal_sticky_after(ctx, policies) -> StickyState: ...       # least new_sticky any outcome must carry

def route_invariant_violations(ctx, policies, out) -> list[str]: ...
    # everything forbidden or forced, for every router version: fixed roles and policies (B8);
    # pins honoured upward only; Sonnet conditions for unpinned routed roles; any fired trigger
    # => high, recorded in new_sticky, and opus for routed roles under `routed`; never
    # de-escalates; medium only when every §8.4 condition holds (incl. nothing fired earlier in
    # scope, trivial edit for the Editor, no Explorer flags, no rejected PR draft); every
    # escalation (tier, effort, trigger) recorded in new_sticky so the next call can't undo it.
    # An Explorer call shares its step's StickyState, so its escalation also rules out Editor
    # medium for the rest of the step (stricter than required, on purpose).
```

The orchestrator stores `StickyState` per step and passes it back in each call. That's how stickiness works while `route` stays pure.
Test double: `testing.doubles.FixedRouter`.

## 6. Tools and tool policy (`tools/base.py`, `policy/hooks.py`)

```python
REGISTRY_TOOL_NAMES: frozenset[str]                  # exactly §9.1 + explore; a test parses SPEC §9.1
EXPLORE_CALLER_ROLES: frozenset[Role]                # roles with `explore` (§8.2, §8.5)
MCP_TOOL_PREFIX = "mcp__mpilot__"
def mcp_name(tool: str) -> str: ...; def bare_name(exposed: str) -> str | None: ...   # None => deny

class ToolEffect(StrEnum): READ; WRITE; EXEC; NETWORK; DELEGATE

@dataclass(frozen=True)
class ToolSpec:                                      # name must be in the registry
    name: str; description: str
    input_model: type[BaseModel]; output_model: type[BaseModel]; effect: ToolEffect

class ToolContext(BaseModel, frozen=True):           # built by the orchestrator, never from model output
    run_id: RunId; role_call_id: LLMCallId; role: Role; caller: Role | None
    parent_call_id: LLMCallId | None                 # set exactly with caller: the call that ran explore
    step_id: StepId | None; step_type: StepType | None; attempt_id: AttemptId | None
    step_target_files: frozenset[str]                # test_touch: the only test files writable (H3)
    flag_justifications: Mapping[str, str]           # H8 (A11): the running step's Step.flag_justifications
    max_tool_calls: int                              # remaining per-attempt allowance (§8.3); every
                                                     # invocation counts, denied ones too

class Tool(Protocol[InT_contra, OutT_co]):           # constructed per run with only its dependencies
    spec: ToolSpec                                   # (Workspace, Sandbox, ...): no ToolEnv
    async def run(self, args: InT_contra, ctx: ToolContext) -> OutT_co: ...

class HostDenyCode(StrEnum): UNKNOWN_TOOL; ROLE_NOT_ALLOWED; INVALID_ARGS; TOOL_CALL_CAP

class ToolInvocation(BaseModel, frozen=True):        # mirrors the §12 ToolCall row
    tool_call_id: ToolCallId; tool: str; decision: PolicyDecision
    output: dict | None; deny_code: str | None; deny_reason: str | None
    def for_model(self) -> dict[str, Any]: ...       # a denial is a normal result for the model

class ToolHost(Protocol):
    registry: Mapping[str, ToolSpec]                 # read-only property
    def specs_for(self, role: Role) -> Sequence[ToolSpec]: ...
    async def invoke(self, name: str, raw_args: Mapping[str, Any], ctx: ToolContext) -> ToolInvocation:
        """name = exactly what the model sent. Order: cap -> resolve name -> role allowlist ->
        validate args -> pre-policies (first deny wins) -> run -> post-policies (redaction last)
        -> ToolCall row + checkpoint. Refusals return a denied invocation, never raise; an
        unexpected tool exception is recorded, then re-raised (END_ERROR)."""

class PolicyVerdict(BaseModel, frozen=True):         # policy/hooks.py
    decision: PolicyDecision; policy: str | None; code: str | None; reason: str | None
    allowed -> bool; allow() / deny(policy, code, reason)

class ToolPolicy(Protocol):
    name: str
    def pre(self, spec: ToolSpec, args: BaseModel, ctx: ToolContext) -> PolicyVerdict: ...
    def post(self, spec: ToolSpec, output: BaseModel, ctx: ToolContext) -> BaseModel: ...  # redaction (A3)

def run_pre(policies, spec, args, ctx) -> PolicyVerdict: ...
def run_post(policies, spec, output, ctx) -> BaseModel: ...   # TypeError if a policy breaks the schema
```

No GitHub tools and no commit, push or PR tools (§11.3 control 2, §9.1); a test asserts it. `explore` is a `DELEGATE` tool whose `run()` asks the orchestrator for an Explorer role call (§8.5).
Test doubles: `InMemoryToolHost` (the invoke pipeline without the DB), `StaticTool`, `DenyToolsPolicy`.

## 7. Sandbox, workspace and mirror (`sandbox/base.py`, `vcs/base.py`)

```python
def sandbox_env_problems(env: Mapping[str, str]) -> list[str]: ...
    # the floor under the driver's allowlist: credential-like keys (TOKEN, SECRET, PASS, API_KEY,
    # *_KEY, AUTH, COOKIE, SESSION, ...), GITHUB_/GH_/ANTHROPIC_/CLAUDE_/MPILOT_/AWS_ variables and
    # values with URL credentials (https://user:tok@host) never enter a container

class ContainerRuntime(StrEnum): RUNSC; RUNC
class RuntimeInfo(BaseModel, frozen=True):           # runc always carries a warning
    runtime: ContainerRuntime; version: str; warnings: tuple[str, ...]
class ResourceLimits(BaseModel, frozen=True):        # values from config `sandbox.*` (D6, D7)
    cpus: float; memory_gb: int; disk_gb: int; pids: int
class CacheMode(StrEnum): RUN; FRESH; HASH_VERIFIED  # RUN: rw in install, ro in work container
class SandboxSpec(BaseModel, frozen=True):
    run_id: RunId; image: str                        # name@sha256:<digest>, validated
    limits: ResourceLimits; workspace_host_path: Path
    env: Mapping[str, str]                           # sandbox_env_problems() must be empty
    cache: CacheMode; cache_key: str                 # final verification (from_commit) never uses RUN
    from_commit: str | None; prefer_runtime: ContainerRuntime
class ExecResult(BaseModel, frozen=True):
    exit_code: int; stdout_tail: str; stderr_tail: str; duration_s: float
    truncated: bool; timed_out: bool; killed_disk_limit: bool   # at most one kill reason
class FetchResult(BaseModel, frozen=True):
    result: ExecResult; files: Mapping[str, bytes]; denied: tuple[str, ...]   # hosts asked for, not allowed
class FreezeMechanism(StrEnum): PAUSE; KILL_ALL      # P2-03 records which works under runsc

class Sandbox(Protocol):                             # work container (no network) + install containers
    id: str; runtime: ContainerRuntime; freeze_mechanism: FreezeMechanism; warnings: Sequence[str]
    is_frozen: bool                                  # Workspace refuses unless True; exec refuses while True
    async def exec(self, argv: Sequence[str], *, timeout_s: int, cwd: str = "/workspace",
                   env: Mapping[str, str] | None = None) -> ExecResult: ...
        # in the work container, which has no network. Disk polled (D6). Never raises for a
        # failing command
    async def fetch(self, argv: Sequence[str], *, files: Mapping[str, FileBlob], hosts: frozenset[str],
                    take: Sequence[str] = (), timeout_s: int) -> FetchResult: ...
        # §9.3 Fetch, the only command with a network: a fresh install container on the run's
        # internal network, destroyed and verified gone before returning (A7). Its /workspace is a
        # new folder with `files`, not the workspace; reaches only `hosts` that the allowlist has
        # too; brings back the files in `take`
    def frozen(self) -> AbstractAsyncContextManager[None]: ...
        # no install container exists; work container paused (or KILL_ALL); every Workspace call
        # happens inside this (§9.5)
    async def export_workspace(self, dest: Path) -> ExportManifest: ...   # never follows links, keeps .git
    async def destroy(self) -> None: ...                                  # idempotent, also after errors

class SandboxDriver(Protocol):
    def detect_runtime(self) -> RuntimeInfo: ...
    async def create(self, spec: SandboxSpec) -> Sandbox: ...             # §9.3 hardening
    async def restore(self, spec: SandboxSpec, manifest: ExportManifest, *,
                      expected_digest: str) -> Sandbox: ...   # digest from the DB checkpoint
    async def reap(self, run_id: RunId) -> int: ...  # remove a crashed run's containers and network
                                                     # before any Workspace access on resume (§10.1)

class Workspace(Protocol):                           # host side, A1: openat2 RESOLVE_BENEATH | NO_SYMLINKS
    root: Path                                       # | NO_MAGICLINKS + S_ISREG; PathEscapeError otherwise
    def read_text(self, rel: str, *, max_bytes: int) -> str: ...
    def read_blob(self, rel: str, *, max_bytes: int) -> FileBlob: ...     # links as links, for the mirror
    def write_text(self, rel: str, content: str, *, create: bool) -> FileDiff: ...  # create_file / str_replace
    def put_file(self, rel: str, data: bytes) -> None: ...               # a fetched lockfile
    def delete(self, rel: str) -> FileDiff: ...
    def list_dir(self, rel: str, depth: int) -> list[DirEntry]: ...
    def walk_tree(self, rules: ArtifactRules) -> TreeSnapshot: ...       # .git ignored, links never followed
    def replace_tree(self, files: Mapping[str, FileBlob]) -> TreeSnapshot: ...   # revert, crash recovery
    def iter_paths(self) -> Iterable[str]: ...

class Mirror(Protocol):                              # vcs/base.py; runs/<id>/mirror, never mounted
    path: Path; base_sha: str
    def artifact_rules(self, fixed_dirs: frozenset[str]) -> ArtifactRules: ...   # .gitignore@base_sha
    def snapshot(self, ref: str, ws: Workspace, rules: ArtifactRules) -> SnapshotInfo: ...
    def resolve(self, ref: str) -> str: ...
    def read_tree(self, ref: str) -> Mapping[str, FileBlob]: ...
    def tree_reader(self, commit: str) -> TreeReader: ...                # for the gate (§8)
    def diff(self, base: str, target: str) -> WorkspaceDiff: ...
    def build_phase_commits(self, refs: Sequence[str]) -> str: ...      # one commit per changed phase; repeatable
```

Value types in `models/artifacts.py`: `FileBlob` (mode, data), `FileDiff` (path, kind, unified), `EntryType`, `DirEntry`, `ArtifactRules` (gitignore, fixed_dirs, tracked: tracked paths are never excluded), `ExportManifest` (export_dir, entries incl. `.git`; `digest()`).
Snapshot refs: `phase_ref(RunStatus.BUMPED | CODEMODS_APPLIED)` → `refs/mpilot/phase/<name>`, `attempt_ref(n)` → `refs/mpilot/attempt/<n>` with a run-wide `n`: §12 `Attempt.n` is that same number (unique per run, enforced in the DB); `Attempt.n_in_step` is the per-step ordinal.
`phase_rank(ref)` orders them, `check_phase_refs(refs)` allows at most one per phase, in order. `SnapshotError` (`core/errors.py`): the workspace holds what no commit can.
Test doubles: `FakeSandbox`, `FakeDriver`, `MemoryWorkspace`, `MemoryMirror`, `BlobTree` (`testing/infra_doubles.py`).
Implementation: `DockerDriver` / `DockerSandbox` (`sandbox/driver.py`, P2-02): runsc detection with a recorded runc fallback, the work container with the §9.3 hardening and limits, `exec` (output tails, timeout kill by exec tag, cancellation), `export_workspace`/`restore` (P2-04: export runs frozen and never thaws under a running copy; `restore` checks the checkpoint digest first, refuses a non-empty workspace, verifies what it copied against the digest, and empties the workspace again if the copy or the sandbox start fails; a destroyed sandbox exports without a freeze), `frozen()` (P2-03: `docker pause`, probed at create; else KILL_ALL, which kills every process but init and the recorded main pid and proves none is left; `exec` refuses while frozen, `frozen()` refuses while a command runs or an install container exists), `destroy`, `reap`. Disk limit (P2-05, D6): while a command runs, `exec` polls `HostWorkspace.disk_usage_bytes` (allocated blocks via `lstat` through the contained walker, no file opens, no freeze) every `DISK_POLL_S`, and kills the command past `limits.disk_gb` with `ExecResult.killed_disk_limit` and a note on stderr; a workspace that cannot be measured stops the command too. `/tmp` is a tmpfs capped at min(1 GiB, memory/2) (`sandbox/disk.py`), and `check_runs_filesystem` verifies `runs/` sits on a fixed-size filesystem. Package caches (P2-07b, `sandbox/cache.py`): with a `cache_root` the work container mounts `runs/cache/<lockfile-hash key>/` (or a fresh one for `CacheMode.FRESH`, removed on destroy and by `reap`) read-only at `/cache`, the package managers are pointed at it at container level (yarn's variable left out: it fails on a read-only folder), and workspace + cache share the disk limit; only an install container mounts it read-write. Images (P2-07a, `sandbox/images.py`): built from `images/<eco>/Dockerfile`, recorded in `images/digests.lock`, referenced as `name@sha256:`. The egress proxy (P2-08a, `sandbox/proxy/server.py`, stdlib only, runs in its own container): CONNECT to port 443 only, exact-host allowlist (`sandbox.egress_allowlist`), no IP literals, Host header and TLS SNI must name the same host, upstream resolved to public addresses only and connected by address, every denial logged as JSON. Container side (P2-08b, `sandbox/network.py`, `images/proxy/`): `EgressProxyManager.start` resolves the allowlist on the host (gVisor cannot use Docker's DNS), keeps hosts whose every address is public, and starts the proxy image under runsc as uid 65534 (read-only, no capabilities, capped json-file log) on the run's internal network plus the shared `mpilot-egress` bridge (inter-container traffic off), accepting clients only from the internal subnet; `events` parses its log; `stop` and `reap` remove it. Install containers (P2-09): `exec(..., network=REGISTRY)` needs `DockerDriver(egress=EgressSetup(...))`; it creates the run's internal network on first use (isolated gateway, removed by `destroy`/`reap`), starts a fresh proxy, checks the network's members, starts an install container (same image, runtime, user, limits and workspace as the work container; cache read-write; proxy variables at container level; role label `install`, so `frozen()` refuses while it exists), runs the command through the same exec machinery, then removes both containers (verified gone) and keeps the proxy's log in `DockerSandbox.last_egress`. Every creating step is a tracked, shielded task, so a cancelled caller leaves nothing behind. `fetch` (P2-22a) goes the same way, with the allowlist narrowed to its `hosts` and `runs/<id>/fetch-<random>` mounted instead of the workspace; the folder counts against the disk limit together with the workspace, is read only once the container is verified gone, and is then removed (`RunBench.reap` removes one a crash left). `CacheMode.HASH_VERIFIED` (P3-13) is not built yet and raises `NotImplementedError`. Under gVisor a command that passes the memory or pids limit kills the whole sandbox: `exec` restarts the container and returns exit code 137 with a note on stderr.

Node detection (P2-10, `detect/node.py`, `detect/semver.py`): `detect_node(tree: TreeReader) -> NodeDetection` is the heuristics layer of `EnvDetector` (§9.4): package manager from the root lockfile (pnpm > yarn > npm when several; `packageManager` field breaks ties; yarn classic vs berry), frozen and unfrozen install commands, `scripts.test` (npm's default stub ignored), typecheck (`typecheck`/`type-check`, else `tsc --noEmit` with a tsconfig and `typescript`), build, test runner and JUnit reporter (`junit_invocation` appends reporter flags only when the test script itself runs the runner), the runtime major (`.nvmrc`, `.node-version`, `engines.node`, else the newest image) and simple workspaces. Each value carries its source; every command is built from fixed words, never from repo text. P2-12 layers CI config, `mpilot.toml` and overrides on top and builds the `EnvProfile`.

Python detection (P2-11, `detect/python.py`): `detect_python(tree) -> PythonDetection`, the same shape. Tool from the lockfile (uv > poetry > pdm), else a `[tool.*]` table, else pip (requirements files, `pyproject.toml`, `setup.py`/`setup.cfg`); test extras and groups chosen from a fixed set of names (`test`, `dev`, ...) and emitted as those fixed words; commands are shell strings run with `sh -c` from the workspace root, the install command creates `.venv` and every other command runs `.venv/bin/python` (Poetry is told to keep its venv in the project on every command, `poetry lock` included); pytest when configured or installed, else unittest only when a test file imports unittest and subclasses `TestCase` (the first 200 test files, in path order, are read; `unittest.mock` users and Django's `TestCase` are not evidence), else no test command; mypy only when configured; pyright (the images' own copy, installed with the wrapper's `nodejs` extra so nothing is downloaded at run time) when configured and mypy is not, as `pyright --pythonpath .venv/bin/python`; runtime from `.python-version`, `requires-python` (PEP 440, via `packaging`) or Poetry's `python`, the lowest supported image minor that satisfies it. `common.py` holds the shared `Detected`, `JunitInvocation` and output-path check.

CI signals (P2-12a, `detect/ci.py`): `read_ci_node(tree, NodeDetection)` and `read_ci_python(tree, PythonDetection)` return `CiSignals` (test, typecheck and build commands, runtime version, each a `Detected` whose source is `<workflow>#jobs.<job>.steps[<n>]`, plus warnings) from `.github/workflows/*.yml|yaml` (files directly in that folder, at most 20, by name; at most 200 steps per job). A workflow is untrusted repo text, so a `run:` line is never copied into a command: it is recognised as one of a closed set of forms and the emitted command is built from validated parts. Node: `<pm> test` / `<pm> run <script>` (npm needs `run`; yarn and pnpm also take the bare script name), where the script exists in package.json and is a test (`test`, `test:*` without e2e/watch/browser/integration/lint...), typecheck (`typecheck`, `type-check`, `check-types`, `tsc`) or `build` script, and the package manager is the one the lockfile says. Python: `pytest` / `python -m pytest` (also behind `uv|poetry|pdm run`) become `.venv/bin/python -m pytest -q` plus kept paths that exist in the tree, a short flag list and a `-m` expression of plain words (coverage flags are dropped with a note); `python -m unittest discover`; `mypy` and `pyright` with paths and a short flag list; tox/nox/make are ignored. Lines with shell syntax (`&&`, pipes, `$`, redirects, `cd`) and steps in another `working-directory` are skipped; a recognised step whose arguments are not adopted is reported in `warnings`. Runtime: `actions/setup-node` / `setup-python` versions, a matrix resolved from the same job, the lowest supported image (a version with no image maps to the closest, with a warning; floating names mean the newest); YAML numbers stay text. The install command is never taken from CI. The first matching step wins, and a different command later is reported. P2-12b merges these with the override, `mpilot.toml` and the heuristics.

Environment merge (P2-12b, `detect/env.py`, `detect/local.py`): `detect_env(tree, *, image_ref, ecosystem=None, user=DetectOverrides(), config=DetectOverrides()) -> EnvDetection` picks the ecosystem (the one the repo has; both needs `--ecosystem`; Java is Phase 10), runs the detector and the CI reader, and merges per field in the order user override (`--test-cmd`) > `mpilot.toml` `[detect]` > CI > heuristics into an `EnvProfile`; `detection_sources` names the winner of every field present (`override`, `mpilot.toml#detect.<field>`, a CI step, or the heuristic's file). The install command is never taken from CI; an install override also replaces the post-bump install and says so. A runtime override must name an existing image (node 18/20/22, python 3.9-3.13) and is refused otherwise; a runtime read from files is mapped to the closest image with a warning. No test command from any layer is an `EnvDetectionError` (`InputError`, exit 2) naming `[detect].test_cmd` and `--test-cmd`. `image_digest` is `image_ref(tag)` (`resolve_image_ref`'s `mpilot/<eco>@sha256:<digest>` form, the digest of that exact image; the version is in `detection_sources`), injected so tests need no Docker. `EnvDetection` also carries what `EnvProfile` (a frozen schema) has no field for: `install_unfrozen_cmd`, the detections, and `junit(path)`, which gives JUnit flags only while the profile's test command is the heuristic one. The CLONED handler stores it as `Run.env` (P3-05c). `LocalTree` / `open_local_tree(path)` is a `TreeReader` over a directory for `mpilot detect --repo`: it reads through `HostWorkspace` (no symlink followed, no FIFO/device/setuid file, 1 MiB per file, 200,000 files), leaves out `.git`, `node_modules`, `.venv` and cache folders, and its `commit` is a content fingerprint, not a git object. `mpilot detect --repo <path> [--test-cmd C] [--ecosystem node|python]` prints the `EnvProfile` as JSON on stdout (warnings and errors are JSON log lines on stderr); an input problem exits 2, a missing sandbox image or Docker problem exits 1.
Implementation: `HostWorkspace(root, *, sandbox=None)` (`sandbox/workspace.py`, P2-01). Every name resolves through `openat2` with RESOLVE_BENEATH | NO_SYMLINKS | NO_MAGICLINKS | NO_XDEV, each file is type-checked through `O_PATH` before any I/O open, writes are temp file + rename, a `.git` component is refused in caller paths and skipped at every depth in walks, and `walk_tree` applies `ArtifactRules` with git's gitignore rules (`IgnoreFile` in `sandbox/ignore.py`, P3-06; a line it does not understand leaves more in the diff). With a `sandbox`, every call refuses unless it is frozen. `export_to(dest)` / `restore_from(manifest, expected_digest)` / `clear()` (P2-04) copy the whole workspace, `.git` included, through the same containment: links are copied as links, FIFOs, sockets, devices, setuid files and unrepresentable names are refused, contents are hashed as they are written, and a failed export or restore removes what it copied.

Selftest (P2-19, `sandbox/selftest.py`): `run_selftest(*, client, python_image, proxy_image, settings, runs_dir, runsc_name, resolve, platform) -> list[CheckResult]` (`name`, `Status` pass/fail/warn/skip, `detail`); `passed(results)` is true when there are results and none failed. It judges behaviour: a probe runs inside a real work container and a real install container (gVisor by its kernel, loopback only, no DNS, a routing table with no default route or gateway, non-root, all five capability sets empty, a write to the root refused with `EROFS`, nothing answering at any host address, 403 and a logged denial for unlisted hosts), the host's own interface on the run network is read for an address (a timeout alone proves nothing: a firewall looks the same), then the sandbox is destroyed with a second install queued behind one seen running; the queued one must be refused with `SandboxDestroyedError`. `judge_work` / `judge_install` are pure and fail closed: a missing observation is a failure (not yet for the install container's IPv6 routes and addresses, P2-21). Without gVisor it fails on Linux and warns elsewhere (NFR-10). `mpilot selftest` prints one line per check and exits 1 on any failure; the runtime lockdown is reported as skipped until P4-10.

## 8. Gate checks (`policy/gate.py`, `policy/test_files.py`, `models/artifacts.py`)

```python
# models/artifacts.py: host-computed data, never from sandbox git (SPEC §9.5)
class TreeEntry(BaseModel, frozen=True): mode: Literal["100644", "100755", "120000"]; sha256: str
class TreeSnapshot(BaseModel, frozen=True):          # Workspace.walk_tree output or a commit's tree
    entries: dict[str, TreeEntry]                    # relative POSIX paths, never under .git
    def digest(self) -> str: ...
class ChangeKind(StrEnum): ADDED; MODIFIED; DELETED  # no renames: a renamed test is a deleted test
class Hunk(BaseModel, frozen=True): old_start; old_lines; new_start; new_lines; text
class FileChange(BaseModel, frozen=True): path; kind; old: TreeEntry | None; new: TreeEntry | None; hunks; binary
class WorkspaceDiff(BaseModel, frozen=True):         # between two host mirror commits
    base: str; target: str; target_digest: str       # target tree's TreeSnapshot.digest()
    files: list[FileChange]                          # sorted, unique
class TestCounts(BaseModel, frozen=True): passed; failed; skipped; errors          # runner log summary
class FinalVerification(BaseModel, frozen=True):     # fresh sandbox from mirror_commit (§9.5)
    mirror_commit: str; verify: VerifyResult       # whole pipeline from install; verify.tests.stage == final
    tests -> TestResult | None                     # = verify.tests; None if red before the tests (final_red)
    runner_exit_code: int | None; runner_summary: TestCounts | None   # (a) cross-check
    resolved_versions: dict[str, str]; coverage_pct: float | None     # (g), (f) extra run
    cache: Literal["fresh", "hash_verified"]
class ApiPattern(BaseModel, frozen=True): api; ecosystem; pattern (compiles); globs   # D3 curated only

# policy/gate.py
class TreeReader(Protocol):                          # read-only view of one mirror commit
    commit: str
    def snapshot(self) -> TreeSnapshot: ...          # (i) compares commit_tree.snapshot() with walked_tree
    def paths(self) -> frozenset[str]: ...
    def read_text(self, rel_path: str) -> str | None: ...   # None for a needed file => violation
    def read_bytes(self, rel_path: str, max_bytes: int) -> bytes | None: ...   # a regular file as it is

@dataclass(frozen=True)
class GateInput:
    spec: MigrationSpec; baseline: Baseline; env: EnvProfile; plan: Plan
    base_sha: str; mirror_commit: str                # the run's base; the commit to push
    final: FinalVerification                         # the only results any check may use
    walked_tree: TreeSnapshot                        # (i) vs commit_tree.snapshot()
    diff: WorkspaceDiff                              # base_sha -> mirror_commit
    base_tree: TreeReader; commit_tree: TreeReader   # contents for (e), (h)
    classifier: TestFileClassifier
    allowed_files: frozenset[str]                    # §11.3 control 5
    diff_limits: DiffSettings                        # NFR-8
    step_diffs: Sequence[tuple[StepId, WorkspaceDiff]]   # chained segments, each tagged with its step; a step
                                                         # may recur (repair, revise); test_touch hunk mapping (d)
    flag_justifications: Mapping[str, str]           # H8 (A11): Plan.flag_justifications, the union over steps
    removed_api_patterns: Sequence[ApiPattern]       # D3

class PolicyCheck(Protocol):
    id: str                                          # "integrity.a" ... "integrity.i", "diff_limits", ...
    def evaluate(self, inp: GateInput) -> list[Violation]: ...   # pure; empty list = pass

def binding_violations(inp: GateInput) -> list[Violation]: ...
    # "gate" violations: final run, commit_tree, diff target/digest not the pushed commit
    # (commit_mismatch); diff base or base_tree not base_sha (base_mismatch); plan of another
    # run, or a final test run of another run (run_mismatch); a final run with no test run, red
    # before the tests (final_red); step_diffs not one unbroken chain from base_sha to the pushed tree, a
    # segment for a non-plan step, steps beginning out of plan order, or changes with no step
    # diffs (step_chain)
def evaluate_gate(checks, inp, *, required) -> IntegrityReport: ...
    # binding_violations first, then every check; ValueError on no checks, empty `required`
    # (no default: the gate can't pass by running nothing), duplicate, reserved ("gate") or
    # missing check ids, or a violation under a foreign id. The report carries
    # mirror_commit = inp.mirror_commit and checks = the sorted ids that ran (P1-12 gate)

# policy/test_files.py (D2; implementation P2-15). Predicates are independent, not exclusive.
class TestFileClassifier(Protocol):
    def is_test_file(self, rel_path: str) -> bool: ...          # (c), (d), baseline hashes
    def is_test_config(self, rel_path: str) -> bool: ...        # (e) whole file
    def may_embed_test_config(self, rel_path: str) -> bool: ... # (e) sections: package.json, pyproject, ...
```

`Violation` is the §12 model in `models/domain.py`.
Test doubles: `SetClassifier`, `DictTree`, `ConstantCheck`.

Classifier (P2-15, `policy/test_files.py`, `policy/test_scan.py`): `D2Classifier(setup_files, named_files, config_files)` implements `TestFileClassifier` with the D2 patterns at any depth, ignoring case (§11.2): a `tests/`, `test/`, `testdata/`, `__tests__/`, `__snapshots__/`, `__mocks__/` or `spec/` directory anywhere above the file, or a name matching `test_*.py`, `*_test.py`, `*.test.*`, `*.spec.*`, `*.snap` or the conventional setup names `setupTests.*`, `jest.setup.*`, `vitest.setup.*`; whole-file configs by name (`CONFIG_NAMES`) or because a jest/vitest config loads them (`config_files`), and embedding files by name (`EMBEDDING_NAMES`: `package.json`, `pyproject.toml`, `setup.cfg`, `tox.ini`, vite configs, `pom.xml`, any `*.gradle(.kts)`). It is pure and refuses a path that is not workspace-relative. `hash_test_files(snapshot, classifier) -> dict[str, str]` is §11.2's "every test file with its SHA-256 hash", sorted by path, from the host walk's own hashes (configs are judged from the diff by (e), not hashed). `build_classifier(tree, results=(), *, named=()) -> ClassifierBuild(classifier, warnings)` reads the base tree only. `setup_files(tree) -> SetupScan(files, warnings, configs)` reads jest/vitest/vite configs by name (any depth, never under `node_modules`, ignoring case), parsing JSON as data and JS/TS with tree-sitter without running anything: string and template literals, arrays, `<rootDir>` and `rootDir`/`root` values, `path.resolve`/`join(__dirname, ...)`, `new URL(..., import.meta.url)`, `require.resolve`, `.push(...)` onto a setup option, `__dirname` / `import.meta.dirname`, and same-file constants (memoized, cycle-checked; read only when declared once, with `const`, and never assigned to or changed in place). It follows a jest/vitest config's `preset` and relative `require`/`import` up to two hops (`MAX_HOPS`; anything further is a blocking `too_far`) and classifies what it reaches as test configs, except embedding files and never `tsconfig*.json`. Every problem is a `ScanWarning(kind, path, message, key, blocking)`; `ClassifierBuild.blocking` holds the ones the baseline must stop on: an unreadable config, a value or a use of a setup option that needs the config to run, more than `MAX_CONFIG_FILES` (2000) configs, more than `MAX_DEPTH` (32) nesting or `MAX_VALUES` (1000) values, roots and followed modules in a config, or a config module past `MAX_HOPS`. Problems in a config under a fixture-data directory (`FIXTURE_DIRS`: `fixtures/`, `__fixtures__/`, `testdata/`) never block. A target missing from the tree is a blocking `missing`; one outside the tree only informs; one in installed packages (`node_modules/`, `.yarn/`, `_is_package_path`) or named as a package is silent. `files_named_in_results(results, paths)` maps the baseline `ParsedTests` to tree files: `ParsedCase.file`, else the module a pytest/unittest ID names (longest dotted prefix that is a `.py` file), else the file part of a jest/vitest ID; a name not at the root is matched as a suffix at a path boundary and every match counts. On resume, pass the keys of `Baseline.test_file_hashes` as `named` to rebuild the same classifier.

Runner-resolved config (P2-15b, `policy/runner_config.py`, `detect/node.py`): `show_config_invocation(NodeDetection) -> str | None` (and `EnvDetection.show_config()`, heuristic test command only) appends `--showConfig` to the test command when the script runs jest directly (`NodeDetection.args_runner`, the JUnit-flag rule without the reporter requirement). P2-17 runs it in the work container at baseline, before any edit, and passes stdout and the exit code to `parse_jest_show_config(output, paths, *, command, exit_code, workdir="/workspace") -> ResolvedConfig(runner, command, version, files, comparable, warnings)`, which reads `JEST_PROJECT_KEYS` from every project and `JEST_GLOBAL_KEYS` from the global config, ignores untracked package paths (`node_modules`, `.yarn/`) and paths outside the workspace, and gives a blocking `untracked` warning for any other workspace file not in the base tree. It raises `ShowConfigError` on a non-zero exit, more than `MAX_ATTEMPTS` JSON-looking lines, anything but exactly one jest document, no project, a project rooted outside the workspace, or a shape jest does not print; P2-17 then builds the classifier without it. `build_classifier(..., resolved=..., test_cmd=...)` unions its files with the static scan's and, when it has no blocking warning and `resolved.command == test_cmd`, waives (`ScanWarning.waived_by`) the static scan's blocking `unread_value`/`unread_mention` findings on a setup key whose `runner` is jest (`ScanWarning.runner`: the config's runner by name, a followed module inheriting it, None when both runners load it); nothing else is waived. No waiver while any config imports a package of this repository by name (`SetupScan.workspace_imports`, a non-blocking `workspace_import` warning). `ResolvedConfig.comparable` is canonical JSON of the (option, repo file) pairs loaded and each project's `DISCOVERY_KEYS`, never the version, defaults or package paths; P3-13/P4-19 take the resolved config again in the final run with the same command and compare it (SPEC §11.2 (e)). Both branches of a conditional (`a ? b : c`) are read. A computed import name without a leading dot is a package only when it has no file extension and its first part is no file or directory next to the config or at the root; otherwise it blocks. Runners are spread along follow edges to a fixed point.

Config files named elsewhere (P2-15c, `policy/test_scan.py`): `_Found.projects` holds `projects`/`extends` entries and a vitest workspace file's exported array (`_workspace_array`, through `defineWorkspace`/`defineProject`/`defineConfig`/`mergeConfig`; any other call blocks), read by `_json_projects` / `_code_projects` (inline objects are read in place, booleans name nothing, a constant is followed); `_Found.config_args` holds `(runner, flag, value)` from package.json scripts (`_script_config_args`): a script holding a flag is split into commands by `_commands` (since P2-15g the scan's own lexer over the whole script, `_shell_commands`: `&&`, `||`, `;`, `|`, `&`, parentheses and new lines split outside quotes and substitutions; a backslash before a new line joins the lines, outside single quotes and comments; a comment ends at its line; syntax that does not close blocks); `_runner_name` tells a runner word (`jest`, `jest@29`, `node_modules/.bin/jest`) and `_flag_values` takes that runner's flags (`_RUNNER_FLAGS`: jest `-c`/`--config`/`--projects`, several values for `--projects`; vitest `-c`/`--config`/`--workspace`; mocha `--config` only); since P2-15g a `_Scripts` reader does the placing (`_shell_commands` keeps `$(...)` and backticks as one `$SUBST` word (`_closing_paren`, `_closing_quote`), drops a redirection with its target and a descriptor number before it, and ends a line at a word starting with `#`; `command` reads a quoted head's words as scripts, `_JEST_WRAPPERS` as jest, a shell's `-c` anywhere in its options, the command string being the first word past every option, with each `o`/`O` in a cluster and `--rcfile`/`--init-file` taking a value (`_shell_command`), and `program` reads `npm:x` (`_SCRIPT_SHORTHAND`), quoted arguments and what follows `--`; `package_manager` reads `yarn <binary>` and `exec`/`dlx`/`x` as commands; `runners_of` → `reach_script` → `reach`/`reach_package_manager` answer what a command reaches, read the way `command` reads it, marking `_MOVES` (a runner or package manager after `cd`, monorepo tools, another package) and `_OTHER` (`_OTHER_RUNNERS`); `read` counts what `direct` and `block` placed (`placed`) and blocks a command whose runner option nothing placed (`_unplaced_option`, the last net); blocks are keyed by `_first_flag`, canonical through `_CANONICAL`): `_effective` skips `NAME=value` words and wrapper options (`_WRAPPER_COMMANDS`; a wrapper with no command after it stays the command), and `_unwrap` also tells when a wrapper option moves the command (`_WRAPPER_MOVES`: `npx -w`/`--workspace`/`--prefix`/`-C`, `env -C`/`--chdir`), which `command` blocks and `reach` marks `_MOVES` when a runner or package manager runs there; jest and vitest options are also matched in kebab case (`_with_kebab_case`); `command` sends a runner to `direct` (`_flag_values` over `_RUNNER_FLAGS`, `_SETUP_FLAGS` into `_Found.script_values`, `_ROOT_FLAGS` into `_Found.script_blocks`; jest array options in `_MULTI_FLAGS` take every following word), `sh -c` and any argument holding whitespace back to `read` (depth cap `MAX_SCRIPT_DEPTH` = 4), a package manager to `package_manager` (`bun --bun` dropped; `_PM_ELSEWHERE` blocks when a runner option is passed on, `_passes_flag`, and what runs there reaches a runner; a colon-named script this package lacks blocks; `exec`/`dlx`/`x` and a runner as the script name run the runner; otherwise `runners_of` follows the chain of scripts, cycle-safe, and one runner gets the options, several or a test-named script with none block), turbo/lerna/nx with options after `--` to a block; `read` blocks runner commands after `cd`/`pushd`. `script_values` resolve from the package directory with the flag as key (never in `SETUP_KEYS`, so never waived), and each `script_blocks` entry is a blocking `unread_value`. Vitest `test.workspace` is read like `test.projects`. `_resolve_project` resolves both: `!` entries name nothing, an `extends` without `.`, `/` or `<rootDir>` is a path from the config's directory when that file exists and names nothing otherwise (vitest resolves a string as a path), a glob is matched against the tree (`_glob_regex`: `**` crosses directories, `*`/`?` do not, `{a,b}`, `[...]`; `_UNSUPPORTED_GLOB`, extglobs and braces holding `/`, a glob or `..`, is a blocking `unread_value`), a directory names nothing more, a package path is silent, a missing plain path is a blocking `missing`. Named files are queued at hop 0 (read in full, their relative imports followed like a config found by name) and classified as configs unless they are embedding files; a project inherits its config's runners along a follow edge, a script's target gets the script's runner; a mocha target is classified but not read (P2-15e). A vite config's export is checked by `_built_elsewhere` (through `defineConfig`, same-file constants, functions' own `_returns`; anything else is a blocking `unread_mention` on `test`). `_default_export` also reads `export { x as default }` and `module.exports.default`, and gives a re-export's statement (built elsewhere); a vite config with no default export found blocks; names passed to a call other than `defineConfig` (`_escaped_names`) count as built elsewhere; `_test_built_elsewhere` checks a `test` pair or shorthand; the evaluator treats `Object.assign(x, ...)` (`_OBJECT_MUTATORS`) as changing `x`. In a vite/vitest config (by name or importing `_VITE_MODULES`), a project key is ignored only outside `test` and inside `plugins` (`_in_plugins`), so a plugin's `projects` is ignored and one reached through a constant or a helper call is read; `.push`/`unshift` onto `projects` is read and an unread `projects`/`workspace` (`_UNREAD_PROJECT_KEYS`) is a mention; a named `tsconfig*.json` is skipped. A vite config's `test` value built elsewhere (`_BUILT_ELSEWHERE`: an identifier, call, member, subscript, `await`, ternary, binary or `new`), or an object holding a spread, is a blocking `unread_mention` on `test`; a literal (a plugin's regex) is not. `missing` is blocking (waivable for setup keys like `unread_value`). Setup values are resolved after the walk, so `preset_like` holds for any module some config loads (`module_targets`) or a preset by name, however it was first reached; there a `<rootDir>/x` or `./x` option value (not the module's own `import`) is looked up next to the module and under every directory (`_anywhere`), and every match counts. `_existing` also tries the TypeScript source of an emitted name (`_TS_SOURCES`: `./x.js` finds `x.ts`). A vite `test` value is checked after `_unwrapped` drops parentheses and `as`/`satisfies`/`!`. A root value `<rootDir>/x` resolves from the config's directory. The static scan follows a computed `require`/`import` in a jest/vitest config when it can read the argument, and blocks (`unread_value`, key `import`) when it cannot. Since P2-15e, after the main walk: `_scan_mocha` reads mocha's configs (`MOCHA_NAMES` found by name, `--config`/`--package` targets recorded by the walk in `mocha_named` with the script's directory, package.json `mocha` keys kept in `_Found.mocha_section`, JSON `extends` per `_EXTENDS_PATH`, and the relative imports of a `.mocharc.js` read by `_from_code(mocha=True)` up to `MAX_HOPS`) through `_read_mocha` (YAML by `load_yaml`, JSON after `_strip_json_comments`, values by `_mocha_values` under `_MOCHA_KEYS`' canonical names), resolving each value with `_mocha_resolve` from every run directory (the config's own and the package directories below it, or the naming script's), after `_mocha_items` splits `_MOCHA_LISTS` values on commas, `spec` by `_spec_files` (globs, files, a file plus an extension, directories; no match is silent; a `_Here` spec from the config's directory); each file is read once per set of run directories, its warnings carry runner `mocha`. A script's mocha command (`_runner_name` maps `_mocha` to mocha) gives `_SETUP_FLAGS['mocha']` options and positional specs (`_mocha_specs`, skipping `_MOCHA_VALUE_FLAGS` values); `_Scripts.passes_specs` lets such a command, and a package-manager call passing arguments (`_passed`, `_passed_specs`) in a package whose scripts mention mocha (`mocha_here`), through the gates, and `package_manager` hands the passed words to `direct("mocha")` only when the called script reaches mocha alone and in place. `_docblock_environments` reads every D2 test file with a code extension, up to `MAX_TEST_FILES`: `_jest_pragmas` ports jest-docblock (`_DOCBLOCK*` regexes over JavaScript's whitespace, `_JS_SPACE`; checked against the real parser on 20,000 generated docblocks) and resolves `jest-environment` from each directory above the file (`_ancestors`); `_VITEST_ENVIRONMENT`'s first match, unless in `VITEST_ENVIRONMENTS`, is looked up the same way and is silent when nothing matches. A vitest config's `test.environment` (`VITEST_ENVIRONMENT_KEY`, inside `test` per `_in_test`) is a setup value, skipped when built in. `coverageReporters` (`REPORTER_KEYS`; `_reporter_names` for JSON, `_reporter_values` for code, taking a tuple's first element) is read like a setup option, outside `SETUP_KEYS` so it is never waived; `_reporter_files` adds what a name reaches from `node_modules/istanbul-reports/lib` above the config, and missing targets are dropped. Since P2-15f, `_Packages.read` indexes the repository's own packages (every `package.json` with a `name`, outside `_skipped` and fixture paths, up to `MAX_CONFIG_FILES`) before the walk; `_repo_package` turns a bare name into `_Entries` (files, and missing entries) through `_package_specs` (a preset's `<name>/jest-preset`; jest's `jest-environment-`/`jest-runner-`/`jest-sequencer-` and vitest's `vitest-environment-` prefixes), `_Packages.named` and `_package_entries` (the taken entries: `_map_targets` over every condition via `_conditions` when `exports` matches, else `main`/index, else the subpath, checked by `_entries_at` without the TypeScript mapping; `module`/`browser`/index/subpath only add files), or `#name` through `_Packages.internal` (the nearest manifest in `by_dir`, its `imports`); any missing taken entry, or `exports` past `MAX_DEPTH`, blocks with `workspace_import`. `_NODE_BUILTINS` and `node:` names are skipped. `_resolve` also maps a target through `node_modules/<name>` (`_linked`) to the repo package as a path (`as_path`: the file, or a directory's `main`). `_resolve(packages=...)` adds them for any bare value (setup values, script options, mocha options, docblocks, `preset` follows), so every match counts; the walk and `_scan_mocha` follow repo packages a config or `.mocharc.js` imports (`repo_imports`, within `MAX_HOPS`) and a mocha `extends` package (read by extension; `_read_mocha` reads any `_CODE_EXTENSIONS` module as code). `SetupScan.workspace_imports` now lists only configs with an unread repo package whose finding blocks (fixtures excluded), and `workspace_import` is blocking. `_existing` returns every extension that exists, and `_imported` reads `export … from` too.

Names resolved elsewhere (P2-15i, `policy/test_scan.py`, `policy/runner_config.py`): `setup_files(tree, *, test_cmd=None)` also reads the settings the judged command makes (`build_classifier` passes its `test_cmd`; whoever calls it at baseline must pass the command, or that reading never runs). `_Packages.read(tree, paths, *, test_cmd) -> (_Packages, list[ScanWarning])` indexes dependency aliases under their key (`file:`/`link:`/`portal:`, plain `./` paths, `workspace:` paths and `workspace:<name>@<range>`, also from `resolutions`/`overrides`/`pnpm.overrides`; `packed` holds tarball aliases, which block when named), and holds `roots` and `maps`: `_resolution_settings` reads every `NODE_PATH`, `TS_NODE_BASEURL` and `TS_NODE_PROJECT` (and `--project`/`--tsconfig`/`-p` flags) from scripts and the directories they `cd` to, shell scripts, Makefiles, justfiles, `.env*` files and the test command; `_tsconfig_maps` reads tsconfig `baseUrl` and `paths` (`_PathMap`) as TypeScript and tsconfig-paths resolve them through relative `extends`. `_Packages.elsewhere(spec, paths) -> frozenset[str]` looks a bare name up in both; `_repo_package` adds those files to every bare-name lookup (a match counts, a miss is silent). `runner_config.DISCOVERY_KEYS` adds `moduleDirectories` to the final-run comparison.

## 9. VCS (`vcs/base.py`)

```python
BRANCH_PREFIX = "mpilot/"; WIP_BRANCH_PREFIX = "mpilot/wip-"; NEEDS_HUMAN_LABEL = "needs-human"
def is_mpilot_branch(name: str) -> bool: ...         # H1 local part: mpilot/<slug>, no nesting, no ..
class RepoRef(BaseModel, frozen=True): owner: str; name: str; slug -> str
class RepoInfo(BaseModel, frozen=True): default_branch: str; size_kb: int; license_spdx: str | None; private: bool
    full_name: str | None                            # the current name, if the repo was renamed
class BranchStatus(BaseModel, frozen=True):          # A9; pushable -> not default/protected/ruleset
    exists: bool; is_default: bool; protected: bool; ruleset_protected: bool
class PrInfo(BaseModel, frozen=True): number; url; head_branch; base_branch; draft; created_at
class BotPrInfo(BaseModel, frozen=True): number; url; head_branch; head_sha; base_branch; author_login; title
class SnapshotInfo(BaseModel, frozen=True): ref: str; commit: str; tree_digest: str

class CredentialProvider(Protocol):                  # A10; PAT now, App in Phase 8
    allowed_repos: frozenset[str]
    async def token_for(self, repo: RepoRef) -> SecretStr: ...   # CredentialRefusedError off the list

class VcsAdapter(Protocol):                          # no merge and no auto-merge method (H2, asserted)
    async def repo_info(self, repo: RepoRef) -> RepoInfo: ...
    async def branch_status(self, repo: RepoRef, branch: str) -> BranchStatus: ...
    async def push_branch(self, repo: RepoRef, mirror: Mirror, *, branch: str, commit: str,
                          verified: FinalVerification, report: IntegrityReport,
                          verdict: CriticVerdict) -> None: ...
        # the success push. PushRefusedError unless is_mpilot_branch(branch) (and not wip),
        # branch_status(...).pushable, commit == verified.mirror_commit == report.mirror_commit
        # == verdict.mirror_commit (a stale pass's report/verdict names an older commit),
        # report.passed, the Critic approved and all three from the same run, checked right
        # before the push
    async def push_wip_branch(self, repo: RepoRef, mirror: Mirror, *, branch: str, commit: str) -> None: ...
        # FR-17 escalation branch: mpilot/wip-* only, H1 checks, a mirror commit; a PR on it only
        # with --pr-on-failure, always labelled needs-human
    async def upsert_draft_pr(self, repo: RepoRef, *, branch: str, base: str, title: str,
                              body: str, labels: Sequence[str]) -> PrInfo: ...   # idempotent, always draft;
        # head must be mpilot/*, and a mpilot/wip-* head needs the needs-human label (FR-17)
    async def bot_pr(self, repo: RepoRef, number: int) -> BotPrInfo: ...       # FR-19 metadata only
```

Test doubles: `AllowListCredentials`, `RecordingVcs`.

## 10. Orchestrator, state, store, budgets, events (`orchestrator/base.py`, `models/state.py`)

```python
class RunRequest(DomainModel, frozen=True):          # models/domain.py; mpilot run / POST /runs, after config
                                                     # merge. Kept as Run.request, fixed at creation
    repo: str; goal: str | None; package: str | None; from_version: str | None; to_version: str | None
    replace: tuple[str, str] | None; ref: str | None    # branch, tag or pinned SHA (FR-2); validated so
                                                     # it can never read as a git option
    test_cmd: str | None; bot_pr_url: str | None
    approve_plan: bool; open_pr: bool; pr_on_failure: bool; system: str; budgets: Budgets

class RunEvent(StrEnum): ...                         # CLONED ... CANCELLED: the §7.4 event vocabulary

class TransitionTable(Protocol):                     # pure §7.4 table (P3-04)
    def next_state(self, state: RunStatus, event: RunEvent, *, paused_at: RunStatus | None = None) -> RunStatus: ...
    def events_from(self, state: RunStatus) -> frozenset[RunEvent]: ...   # IllegalTransition otherwise
    # pure over (state, event); `paused_at` only with RESUMED. Counted rules are the driver's, which
    # picks the event: second gate failure or second Critic revise -> ESCALATE; --no-pr -> FINISHED
    # `RunTransitions` (orchestrator/states.py, P3-04). PLAN_APPROVED returns to PLANNED (the bump runs
    # there); an approving Critic has no event; ESCALATE from ENV_DETECTED to REVIEW, not while awaiting

class Orchestrator(Protocol):
    async def start(self, req: RunRequest) -> RunId: ...
    async def drive(self, run_id: RunId) -> RunStatus: ...     # takes the lease; until terminal, PAUSED_LIMIT
                                                               # or AWAITING_APPROVAL; CancelRequestedError at a
                                                               # checkpoint -> teardown -> END_CANCELLED
    async def resume(self, run_id: RunId) -> RunStatus: ...    # B5 semantics; lease first, then control:
                                                               # a recorded cancel ends it END_CANCELLED
    async def decide_plan(self, run_id: RunId, *, approve: bool, reason: str | None) -> None: ...
        # records the CP-1 decision; a live waiting driver applies it, else this process takes the
        # lease and applies it (approve -> drive, reject -> END_REJECTED)
    async def cancel(self, run_id: RunId) -> None: ...
        # records the request (durable); no-op if ended; no live driver -> take the lease, reap,
        # END_CANCELLED; a live one -> wait until the run ends or its lease expires, then take over

# orchestrator/machine.py (P3-05b): the implementation. Every method that drives does the same thing:
# lease -> heartbeat -> bench.reap() -> resume_point -> handler per state until it stops.
class RunDriver[B: Workbench]:
    def __init__(self, store, handlers: Mapping[RunStatus, Handler[B]], *, open_bench: Callable[[Run], B],
                 budget_for: Callable[[Run, BudgetState], BudgetManager], config_hash, preflight, table, clock,
                 lease_ttl_s=60.0 ([driver] lease_ttl_s), poll_s, grace_s, teardown_s, wait_for_approval=True,
                 holder): ...
    # The driver, not a handler: approvals (from PLANNED, so the bump cannot start unapproved), pauses,
    # endings, cancel, the "once" rules, the time cap (not in PR_OPENED, ESCALATED, AWAITING_APPROVAL).
    # Teardown, then the ending or pausing checkpoint, under the lease. Errors: UsageLimitError -> pause;
    # BudgetExceededError -> END_BUDGET_EXCEEDED; AttemptCapError -> ESCALATED; InputError -> END_ERROR +
    # input_error; anything else END_ERROR. An error in reap/restore/export, or Ctrl-C, leaves the run
    # resumable; LeaseLostError writes nothing and reaps nothing. A recorded cancel is looked for before
    # `resume_point`, so it works even where rows and checkpoint disagree. APPROVAL_REQUESTED can be lost
    # (it follows the checkpoint): clients go by the state.
    # `preflight` raises for a host that cannot run anything; `start` asks it before the run is created
def check_request(req: RunRequest) -> RunRequest: ...   # InputError; a local folder becomes absolute

# orchestrator/context.py
class StepResult: event: RunEvent; reason; category (exactly with ESCALATE); changes (HANDLER_FIELDS); rows
class Workbench(Protocol):                           # a run's sandbox, workspace and mirror in one process
    async def reap(self) -> None: ...                # whatever any process left running, verified gone
    async def restore(self, cp: Checkpoint) -> None: ...   # export after a pause, else snapshot, else base
    async def export(self) -> tuple[str, str]: ...   # (directory, digest) before a pause
    async def close(self) -> None: ...               # what this process created; idempotent
class RunContext[B: Workbench]: store; lease; clock; budget; bench; last: Checkpoint; resumed: ResumePoint | None
    # save_run, put, append, publish (all fenced); checkpoint(rows=, **changes): progress within the state
type Handler[B: Workbench] = Callable[[RunContext[B]], Awaitable[StepResult]]   # must not block the event loop

# orchestrator/bench.py (P3-05c): the real Workbench. runs/<run id>/{mirror,workspace}; the workspace is only
# ever filled from the mirror. Work in a thread is waited for when its caller is cancelled (`in_thread`), up to the driver's grace period.
class Host: config; runs_dir (absolute); sandboxes: SandboxDriver; image_ref; registry; preflight; fetcher
class RunBench: run_dir; workspace; mirror; base_tree
    async def clone(self, req: RunRequest) -> IntakeResult: ...        # starts over after an interrupted one
    async def detect(self, req, env: EnvProfile | None = None) -> EnvDetection: ...   # env: the recorded one stays
    async def sandbox(self, env: EnvProfile) -> tuple[Sandbox, HostWorkspace]: ...    # one per process, on first use
    async def snapshot(self, ref: str) -> SnapshotInfo: ...            # frozen until the copy has ended
# orchestrator/handlers.py: HANDLERS, one function per state (INIT, CLONED, ENV_DETECTED, ESCALATED so far)
# orchestrator/budget.py: RunBudget, the real BudgetManager: time and attempt caps; anything about a model call
#   raises NotImplementedError until P4-16, so no call can go uncounted
# orchestrator/wiring.py: build_driver(config, store, client, ...) -> RunDriver[RunBench]

# orchestrator/watch.py: LeaseWatch, the heartbeat; `run(work, check=)` stops the work on a cancel, a lost
# lease or what `check` raises, and gives it `grace_s` to clean up

class AttemptNumbers(BaseModel, frozen=True): n: int; n_in_step: int   # one counter update, n_in_step <= n

class CallEstimate(BaseModel, frozen=True):          # B2: turn k costs prompt + (k-1)*tool + output
    prompt_tokens: int; tool_output_per_turn: int; output_ceiling: int; requested_turns: int
    def tokens_for(self, turns: int) -> int: ...
    def max_turns_within(self, token_room: int, turn_room: int) -> int: ...   # 0 = refuse

class BudgetManager(Protocol):                       # never downgrades: refuses, stops or ends
    def state(self) -> BudgetState: ...
    def precheck(self, call_id: LLMCallId, est: CallEstimate) -> int: ...   # clamped, bound to the call;
                                                               # nested calls (explore) kept apart
    def guard(self, call_id: LLMCallId) -> BudgetGuard: ...    # §4; KeyError if never prechecked
    def record_call(self, call_id: LLMCallId, usage: Usage, turns: int, api_equiv_usd: float) -> None: ...
    def start_attempt(self, step_id: StepId) -> AttemptNumbers: ...   # (n, n_in_step); AttemptCapError at 6/40
    def record_sandbox_seconds(self, seconds: float) -> None: ...
    def pause(self) -> None: ...; def resume(self) -> None: ...; def check_time(self) -> None: ...

AppendRow = ToolCall | LLMCall | RoutingDecision | TestResult | Attempt | IntegrityReport | CriticVerdict | MigrationNote
SingleRow = Baseline | Plan | PullRequest | EscalationReport

# models/artifacts.py (frozen, like the other artifacts)
class MigrationNote(ArtifactModel): run_id: RunId; key: str; text: str          # one `write_note` call, all kept
class EscalationReport(ArtifactModel):                                           # FR-17, one per run
    run_id: RunId; category: FailureCategory; report_md: str; data: dict[str, Any]; created_at: datetime

class RunStore(Protocol):                            # SQLite WAL (P1-10); every write of run state is fenced
    def create_run(self, run: Run) -> None: ...
    def save_run(self, run: Run, *, lease: Lease) -> None: ...      # may not change CHECKPOINT_OWNED fields
                                                                    # or approval_required, nor PLAN_BASIS once a
                                                                    # plan decision is asked for (P3-05a)
    def get_run(self, run_id: RunId) -> Run: ...; def list_runs(self) -> Sequence[Run]: ...
    # coordination (P1-12c): LeaseLostError for a write whose lease is not the current one
    def acquire_lease(self, run_id: RunId, holder: str, *, ttl_s: float) -> Lease: ...   # LeaseHeldError for
                                                                    # any live lease (names are labels), RunEndedError; atomic
    def renew_lease(self, lease: Lease, *, ttl_s: float) -> Renewal: ...   # + the run's RunControl: the heartbeat
                                                                    # is how a cancel reaches a non-checkpointing driver
    def release_lease(self, lease: Lease) -> None: ...              # no-op if no longer current
    def current_lease(self, run_id: RunId) -> Lease | None: ...
    def control(self, run_id: RunId) -> RunControl: ...
    def request_cancel(self, run_id: RunId, *, reason: str | None = None) -> RunControl: ...   # no lease;
                                                                    # first request kept; no-op once ended
    def request_plan_decision(self, run_id: RunId, *, approve: bool, reason: str | None = None) -> RunControl: ...
                                                                    # only in AWAITING_APPROVAL, only once; about
                                                                    # the stored plan (records its digest)
    def append(self, row: AppendRow, *, lease: Lease) -> None: ...
    def put(self, row: SingleRow, *, lease: Lease) -> None: ...     # a Plan must pass plan_problem;
                                                                    # a Baseline once per run, never replaced
    def rows(self, run_id: RunId, kind: type[RowT]) -> Sequence[RowT]: ...
    def append_final_verification(self, run_id: RunId, result: FinalVerification, *, lease: Lease) -> None: ...
    def final_verifications(self, run_id: RunId) -> Sequence[FinalVerification]: ...             # oldest first
    def checkpoint(self, cp: Checkpoint, *, lease: Lease, rows: Sequence[AppendRow] = ()) -> None: ...
        # one atomic step: fence -> a recorded cancel refuses all but END_CANCELLED (CancelRequestedError,
        # nothing written) -> covers + transition_problems (StoreError) -> rows + checkpoint + the run's
        # status/paused/spent/terminal_reason -> a STATE_CHANGED event if the status changed ->
        # a terminal checkpoint releases the lease
    def latest_checkpoint(self, run_id: RunId) -> Checkpoint | None: ...
    def append_event(self, run_id: RunId, kind: EventKind, data: dict[str, Any], *, lease: Lease) -> RunEventRecord: ...
        # seq = 1, 2, 3, ... per run; data as JSON; STATE_CHANGED refused (only checkpoint writes it)
    def events(self, run_id: RunId, *, after_seq: int = 0, limit: int = 500) -> Sequence[RunEventRecord]: ...
    def add_eval(self, result: EvalResult) -> None: ...; def evals(self, suite: str) -> Sequence[EvalResult]: ...
        # DRAFT until P9-01: EvalResult gains run_id and bench_id (new migration); these may change

# models/coordination.py (P1-12c): pure rules both stores apply
class PlanDecision(StrEnum): APPROVE; REJECT
class Lease(BaseModel, frozen=True):                 # one per run, updated in place, never deleted
    run_id: RunId; holder: str; token: int           # fencing token: +1 with every new holder
    acquired_at: datetime; expires_at: datetime; released_at: datetime | None
    def live(self, now: datetime) -> bool: ...       # not released and not expired
class RunControl(BaseModel, frozen=True):            # requests from other processes, each made once
    run_id: RunId; cancel_requested_at: datetime | None; cancel_reason: str | None
    plan_decision: PlanDecision | None; plan_reason: str | None; plan_decided_at: datetime | None
    plan_digest: str | None                          # Plan.digest of the plan decided on; set with the decision
    cancel_requested -> bool
def take_lease(current: Lease | None, run_id: RunId, holder: str, *, now: datetime, ttl_s: float) -> Lease: ...
def check_fence(current: Lease | None, lease: Lease, run_id: RunId) -> Lease: ...   # expiry alone never refuses
def renew(current: Lease | None, lease: Lease, *, now: datetime, ttl_s: float) -> Lease: ...
CARRIES_OUT_THE_PLAN = {BUMPED, CODEMODS_APPLIED, REPAIR_LOOP, INTEGRITY_CHECK, REVIEW, PR_OPENED, END_SUCCESS}
def transition_problems(new_state: RunStatus, previous: RunStatus, control: RunControl, *,
                        approval_required: bool, plan_digest: str | None) -> list[str]: ...
    # effective states (a paused run's paused_at_state): END_CANCELLED needs a cancel request,
    # END_REJECTED a reject; from AWAITING_APPROVAL only waiting, END_ERROR, END_BUDGET_EXCEEDED and
    # those two go without an approve; AWAITING_APPROVAL needs a stored plan; with approval_required,
    # CARRIES_OUT_THE_PLAN needs an approve from any state, and an approve must be of the stored plan
def plan_problem(plan: Plan, stored: Plan | None, state: RunStatus, control: RunControl) -> str | None: ...
    # Plan.approved = the recorded decision; Plan.digest fixed from AWAITING_APPROVAL on
def plan_decision_problem(run: Run, control: RunControl, stored: Plan | None) -> str | None: ...
PLAN_BASIS = ("spec", "repo_url", "base_sha")        # what a plan is for; frozen with it
def run_change_problem(stored: Run, new: Run, control: RunControl) -> str | None: ...   # what save_run may not change
class Renewal(BaseModel, frozen=True): lease: Lease; control: RunControl
def run_following(run: Run, cp: Checkpoint) -> Run: ...   # CHECKPOINT_OWNED = status, paused_at_state,
                                                          # spent, terminal_reason, taken from cp

class EventKind(StrEnum): STATE_CHANGED; ROUTING_DECISION; LLM_CALL; TOOL_CALL; VERIFY; CHECKPOINT; APPROVAL_REQUESTED; LOG
class RunEventRecord(BaseModel, frozen=True): run_id: RunId; seq: int; at: datetime; kind: EventKind; data: dict
class EventBus(Protocol):                          # orchestrator/events.py StoreEventBus(store, poll_s=0.25):
                                                   # a subscriber reads run_events, then polls it; events are
                                                   # a view, never state
    def publish(self, run_id: RunId, kind: EventKind, data: dict[str, Any], *, lease: Lease) -> RunEventRecord: ...
        # assigns seq; fenced like every write of run state
    def subscribe(self, run_id: RunId, *, after_seq: int = 0) -> AsyncIterator[RunEventRecord]: ...  # replay, then live until the run ends; its ending is the last

# models/state.py
def sticky_scope(step_id: StepId | None, state: RunStatus) -> str: ...   # "step/<id>" or "phase/<STATE>"
class FailureHistoryEntry(BaseModel, frozen=True): signature: str; attempts: int; hypotheses_tried; outcome
class InFlightCall(BaseModel, frozen=True): role_call_id; role; step_id; tool_calls_done; summary   # B5 restart
class BudgetState(BaseModel, frozen=True):
    spent: Spent; active_seconds: float; attempts_by_step: dict[StepId, int]; attempts_total: int
    in_flight_turns: int; in_flight_tokens: int      # the running call's guard charges (crash-safe)
class EscalationCause(BaseModel, frozen=True): category: FailureCategory; reason: str
class Checkpoint(BaseModel, frozen=True):            # after every tool call (NFR-4)
    run_id: RunId; seq: int; at: datetime; status: RunStatus; paused_at_state: RunStatus | None
    step_id: StepId | None; attempt_n: int | None      # run-wide Attempt.n (= attempt ref n)
    attempt_id: AttemptId | None                     # minted at attempt start; set exactly with attempt_n
    sticky: dict[str, StickyState]                   # sticky_scope -> state
    routing: dict[str, RoutingCounters]              # sticky_scope -> routing inputs from history
    budget: BudgetState; failure_history: tuple[FailureHistoryEntry, ...]
    last_tool_call_id: ToolCallId | None; last_llm_call_id: LLMCallId | None   # rows folded in; never cleared
    completed_calls: tuple[LLMCallId, ...]           # top-level calls finished in this unit, in order
    restore_epoch: int                               # +1 per crash restore (§10.1)
    in_flight: InFlightCall | None
    latest_snapshot_ref: str | None
    export_dir: str | None; export_digest: str | None   # both required when paused
    terminal_reason: str | None                      # only in a terminal state; copied to Run
    input_error: bool                                # only in END_ERROR; copied to Run (exit 2)
    escalation: EscalationCause | None               # required from ESCALATED on: why, for the report (FR-17)
    integrity_failures: int; critic_revisions: int   # §7.4 "once"; FR-15 at most one revise
    unit_key -> (RunStatus, StepId | None, int | None, int)   # (paused_at_state or status, step, attempt_n, epoch)
    scope -> str                                     # sticky_scope of the unit, never phase/PAUSED_LIMIT
    # attempt_n == budget.attempts_total while set; may not name its own attempt snapshot ref
    def covers(self, previous: Checkpoint) -> list[str]: ...     # nothing may go backwards (B5): sticky
        # flags, routing counters, attempt counters, spent, active time, failure-history attempts and
        # tried hypotheses, row marks, restore_epoch; a set attempt_n is the previous one (same id) or
        # a new attempt (above previous attempts_total, new id), even across a gap with no attempt;
        # within one unit_key completed_calls only grows at the end; a crash restore only cuts it back

TREE_WRITER_ROLES = {EDITOR, B2_SINGLE_SHOT, B3_GENERIC}   # calls a crash restore undoes (§10.1)
class ResumePoint(BaseModel, frozen=True):
    checkpoints: tuple[Checkpoint, ...]              # 1-2, written first: reconciliation, then (crash) the restore
    completed: tuple[LLMCall, ...]                   # never re-run; their outputs feed what comes next
    restart: InFlightCall | None                     # after a pause only: restart with its summary (FR-21)
    undone: tuple[LLMCall, ...]                      # after a crash only: from the unit's first tree
                                                     # writer on, re-run (the snapshot restore undid them)
def leaving_unit(cp: Checkpoint, calls: Sequence[LLMCall], tool_calls: Sequence[ToolCall]) -> dict[str, Any]: ...
    # what a checkpoint that ends cp's unit folds in, so no row stays behind for the next unit's resume
    # (`RunContext` does this for every state, step and attempt change)
def resume_point(cp: Checkpoint, calls: Sequence[LLMCall], tool_calls: Sequence[ToolCall], *, at: datetime) -> ResumePoint: ...
    # Reconcile: rows after the checkpoint's marks (a crash between a row and its checkpoint) are
    # folded into routing[cp.scope] and finished top-level ones promoted to completed; the in-flight
    # call gains its newer tool calls. Pause: the export is the state after the last tool call, so
    # all finished calls are kept. Crash: the workspace goes back to latest_snapshot_ref, which
    # predates the unit, so the restore checkpoint bumps restore_epoch, keeps only the calls before
    # the first tree writer and clears in_flight (re-issued without a summary).
    # ValueError if the rows contradict cp (missing, limit, nested, other step/attempt, mark without row)
def latest_output(calls: Sequence[LLMCall], role: Role) -> dict[str, Any] | None: ...
    # last COMPLETED top-level call's output: the AnalysisReport's home for the Planner (§8.2)
```

**Coordination (P1-12c).** One driver per run: whatever drives a run (`mpilot run`, `resume`,
`approve`, `cancel` with no live driver, the API) first takes the run's lease, keeps that one
lease, and renews it at least once every ttl/3 from a heartbeat that also runs during long tool
calls and while waiting for approval (SPEC §10.1: 60 s, every 20 s; P3-05b makes it a setting). A
live lease is never handed out again, not even to the same holder name. Every write of the
run's state carries the lease, and the store checks it in the write's own transaction, so a driver
that stalled past its lease and was taken over can write nothing, ever. `mpilot cancel` and
`mpilot approve` record a request (`RunControl`) without a lease: a live driver meets a cancel at
its next checkpoint (`CancelRequestedError`, nothing written) or heartbeat (`Renewal.control`),
stops any running tool call and ends END_CANCELLED; it sees a plan decision the same way while it
waits. With no live driver the requester takes the lease and applies the request itself; the CLI
waits for a live driver to finish, the REST API answers 202. A cancel recorded before the final
checkpoint wins even after the PR was opened (the PR stays a draft). The
store refuses END_CANCELLED without a request, END_REJECTED without a reject, leaving
AWAITING_APPROVAL (a pause counts as the state it pauses in) for anything but END_ERROR or
END_BUDGET_EXCEEDED without an approval, a `Plan.approved` that disagrees with the recorded
decision (CP-1 is a human decision), a plan whose content (`Plan.digest`) changed since the run
began to wait, a change to what it was made for (`PLAN_BASIS`) since then, BUMPED or anything after it without an approval when `Run.approval_required`, and anything after a terminal checkpoint. The checkpoint is authoritative: it sets the run's status, paused state, spent and
terminal reason in the same transaction, and `save_run` may not change them. A role call's row
should go in the same `checkpoint(..., rows=[row])` call as the checkpoint that folds it in;
`resume_point`'s reconciliation stays as the backstop for rows written on their own (the ToolHost's
tool rows).

**Resume protocol (FR-21, P1-12b).** For each role call: a checkpoint naming it `in_flight`
before the runtime is invoked; when it ends, its `LLMCall` row (finished: `stop` set; or
limit-interrupted: `limit_error` set), then a checkpoint that folds the row in
(`completed_calls`, routing counters, `last_llm_call_id`), or after a limit the paused checkpoint
that keeps it in flight. Tool calls likewise (row, then a checkpoint with `last_tool_call_id`).
A resume writes `resume_point(...).checkpoints` before routing anything. Phase snapshots are
taken only as their phase ends, like attempt snapshots, so a crash restore never keeps a unit's
own edits. Reconciling the BudgetManager with a promoted call's usage (`record_call`) is the
driver's (P4-16/P4-18); until then its guard charges stay in `in_flight_*` and still count. The next
role is always given the stored `LLMCall.output`, never the in-memory result, so a resumed run
and an uninterrupted one see the same input. After every tool call and role call the checkpoint
folds the row into `routing[sticky_scope(...)]` (`after_tool_call`, `after_call`), and routing
builds its context with `RoutingCounters.apply`, so one denial before a crash and one after still
fire trigger 3. `ToolCall.role_call_id` joins tool calls to their role call (FR-18 replay and
span nesting, §8.5 "the Critic cites files it read itself"); `LLMCall.parent_call_id` nests an
Explorer call under the call that ran `explore`.

### Tables (`models/tables.py`, P1-09)

Each table keeps the **whole Pydantic model as JSON in `doc`** (reads return it, so a round trip is
exact) plus plain columns copied from the model for what is queried, joined, ordered or
constrained. The columns are derived: the store writes both from one model object. A test checks
that every column is a field of its model (or listed as derived). Nested §12 classes live inside
their parent's `doc`.

| Table | Stores | Kind |
|---|---|---|
| `runs` | `Run` (+ nested `MigrationSpec`, `EnvProfile`, budgets, spent) | upserted |
| `baselines`, `plans`, `pull_requests`, `escalation_reports` | `Baseline`, `Plan` (+ nested `Step`), `PullRequest`, `EscalationReport` (FR-17; every field is a column; P5-14 fixes the shape of `data`) | one per run, upserted |
| `checkpoints` | `Checkpoint`, PK `(run_id, seq)` | append-only |
| `attempts` | `Attempt` (+ nested `Diagnosis`; `signature`, `category` copied out); `UNIQUE(run_id, n)` (`n` names the attempt ref) and `UNIQUE(run_id, step_id, n_in_step)` | append-only |
| `tool_calls`, `routing_decisions`, `llm_calls` | `ToolCall` (`role_call_id` indexed, no FK: the call's row comes later), `RoutingDecision`, `LLMCall` (FK to its decision; `step_id`, `attempt_id`, `parent_call_id`, `stop`, `turns` as columns, `output` only in `doc`) | append-only |
| `test_results`, `final_verifications`, `integrity_reports`, `critic_verdicts` | `TestResult`, `FinalVerification`, `IntegrityReport`, `CriticVerdict` (the last three with a `mirror_commit` column: the commit judged) | append-only |
| `migration_notes` | `MigrationNote`, one row per `write_note` call; the current note for a key is its highest `seq` | append-only |
| `eval_results` | `EvalResult` (bench rows, no run FK) | append-only |
| `run_leases`, `run_controls` | `Lease`, `RunControl` (P1-12c; every field a column, no `doc`) | one per run, updated in place; a lease row is never deleted, so its token only rises |
| `run_events` | `RunEventRecord`, PK `(run_id, seq)` (P3-05a; every field a column, no `doc`) | append-only |

Append-only tables have `seq` (insertion order) and `recorded_at` (the store's `Clock`, UTC). Child
tables cascade from `runs`. NFR-12 is repeated as CHECK constraints (tier opus/sonnet, effort
medium/high, never Opus at medium, no "haiku" in a model name), and so are the model invariants
that fit in SQL (deny reason iff denied, paused state iff `PAUSED_LIMIT`, non-negative counts,
`stop` iff no `limit_error`, `parent_call_id` iff Explorer, an attempt only inside a step).
Types are portable: `JSON` (JSONB on Postgres), timezone-aware UTC datetimes through `UtcDateTime`,
named constraints. SQLite needs `enable_sqlite_fks(engine)` for foreign keys; P1-10 calls it.

`models/migrate.py` runs the packaged Alembic migrations from code (`upgrade`, `downgrade`, the
same on an open connection, and `upgrade_sql`/`downgrade_sql` that print the SQL for any dialect
without a server). `0001_initial_schema` is generated, then frozen (it imports no app code). It was
amended at the Phase 1 gate (P1-12a, P1-12b), before any database existed outside tests; from the gate on,
every schema change is a new revision (`0002`: `run_events`, `run_controls.plan_digest`). A test compares the migrated schema to `tables.py`, so
changing a table without a new revision fails the build.

### The SQLite store (`models/store.py`, P1-10)

`SqliteRunStore.open(path, clock)` creates the file, migrates it to the latest Alembic revision
and returns the `RunStore`. It takes any engine in its constructor; only `sqlite_engine` is
SQLite-specific.

- **WAL**, `synchronous=NORMAL`, foreign keys on, a 30 s busy timeout (a second writer waits).
- **Transactions are explicit.** Writes begin `BEGIN IMMEDIATE`, reads a plain `BEGIN` (never
  blocked by a writer in WAL). A checkpoint reads its predecessor and writes inside one write
  transaction, so two writers cannot both pass `covers()` against the same predecessor.
- **Errors:** `StoreError` (a `ValueError`) for any refused write: duplicate id, a row for an
  unknown run, a CHECK or FK violation, a checkpoint that undoes something. `KeyError` for an
  unknown run on `get_run`/`save_run`. `TypeError` for a record type the store doesn't hold.
- A database whose revision is newer than the code is refused at open (Alembic error), never
  silently used.
- `MemoryStore` (the double) runs the same contract tests as the real store.

`Clock` is `core/clock.py` (P1-02).
Test doubles: `DictTable`, `ScriptedOrchestrator`, `SimpleBudget`, `MemoryStore` (with `StoreEventBus` over it for events).

## 11. Verification and knowledge (`verify/base.py`, `knowledge/base.py`)

```python
class Verifier(Protocol):
    async def baseline(self, sb: Sandbox, ws: Workspace, detection: EnvDetection, tree: TreeReader, *,
                       run_id: RunId, runs: int = 3, max_flaky_pct: float = 5.0,
                       allow_downloads: frozenset[str] = frozenset()) -> Baseline: ...
        # FR-4, D4, D9; never raises for a red or unjudgeable repo: Baseline.problems, end_status().
        # Raises for fewer than 2 runs, a checkout that cannot be walked, or a broken sandbox.
    async def verify(self, sb: Sandbox, ws: Workspace, env: EnvProfile, *, run_id: RunId, attempt_id: AttemptId | None,
                     manifests_changed: bool, selector: Sequence[str] | None, full: bool) -> VerifyResult: ...
    async def final_verify(self, driver: SandboxDriver, mirror: Mirror, env: EnvProfile, *,
                           run_id: RunId, commit: str, cache: CacheMode) -> FinalVerification: ...
        # §9.5: fresh workspace from `commit`, fresh sandbox, FRESH or HASH_VERIFIED cache (RUN refused),
        # whole pipeline uninstrumented, then one instrumented coverage run. Success, L0-L2 and every
        # gate check judge only this.

# knowledge/base.py: DRAFTS (Phases 2-5 may extend; record changes here)
class DetectOverrides(BaseModel, frozen=True): install_cmd; build_cmd; typecheck_cmd; test_cmd; runtime_version
class EnvDetector(Protocol):
    def detect(self, tree: TreeReader, overrides: DetectOverrides) -> EnvProfile: ...   # reads the mirror
class RegistryInfo(BaseModel, frozen=True): package; ecosystem; versions; latest_stable; yanked; deprecated
                                            license_spdx; published_at; peer_deps
class RegistryClient(Protocol):
    async def lookup(self, package: str, ecosystem: Ecosystem) -> RegistryInfo: ...
class ChangelogChunk(BaseModel, frozen=True): text; source_url; version
class CorpusStats(BaseModel, frozen=True): documents; chunks
class ChangelogIndex(Protocol):
    async def build(self, package: str, ecosystem: Ecosystem, from_v: str, to_v: str) -> CorpusStats: ...
    def search(self, query: str, package: str | None, top_k: int) -> list[ChangelogChunk]: ...   # top_k <= 8
class RepoMapper(Protocol):
    def render(self, ws: Workspace, personalize: Sequence[str], budget_tokens: int) -> str: ...
class UsageSite(BaseModel, frozen=True): path; line; symbol; snippet
class UsageIndex(BaseModel, frozen=True): package; sites
class UsageIndexer(Protocol):
    def index(self, ws: Workspace, package: str, ecosystem: Ecosystem) -> UsageIndex: ...
class CodemodEntry(BaseModel, frozen=True): id; package; ecosystem; from_major; to_major; command; removed_apis
class CodemodRegistry(Protocol):
    def lookup(self, package: str, from_major: int, to_major: int) -> list[CodemodEntry]: ...
```

Test results (P2-14a, `verify/junit.py`, `verify/results.py`, `verify/test_ids.py`): `parse_junit(data: bytes, runner: Runner, *, max_cases=200_000) -> ParsedTests` reads one JUnit report (jest-junit, vitest, mocha-junit-reporter, pytest; unittest has none) into `ParsedCase`s (`test_id`, `outcome` passed/failed/error/skipped, `file` when the report says, `message`, `trace_excerpt`, `duration_s`). The XML is untrusted: it is parsed with expat directly, any DOCTYPE is refused (so no entity is ever declared), and size (32 MiB), depth (32), case count and kept text are capped; anything that is not a well-formed report is a `JunitParseError` and the caller falls back to the log (P2-14b), never to a partial result. The worst result element decides a case (failure > error > skipped). IDs have one canonical form per runner, the same from the XML and from the runner's log: pytest `classname::name` (`pytest_id_from_nodeid` maps a printed node ID onto it, as pytest's own `mangle_test_address` does), vitest `file > describe > test`, jest `file › describe › test`, mocha the space-joined full title. jest-junit takes no CLI options, so `detect/node.py`'s `junit_invocation` passes `JEST_JUNIT_*` variables in `JunitInvocation.env` (on the driver's exec allowlist; they beat a repo's own `jest-junit` config) for the output file, file-qualified names and a case for each test file that fails to load. `to_test_result(parsed, *, run_id, stage, duration_s, attempt_id=None, junit_path=None) -> TestResult` counts every case (never a report's own totals), and folds duplicated IDs fail-closed: failed if any copy failed or errored, passed only if every copy passed (`ParsedTests.duplicate_ids` lists them). `failures` keeps the first failing copy per ID, at most 200; the ID sets are complete. Recorded samples: `tests/fixtures/test_results/`, made by `scripts/record-test-results.sh`.

Log fallback (P2-14b, `verify/testlog.py`): `parse_log(output, *, runner=None, command=None, truncated=False, max_cases=200_000) -> ParsedTests` (`source=LOG`) reads a runner's own output (stdout then stderr, joined by the caller) when there is no JUnit XML or it cannot be read. `detect_runner(output, command)` finds the runner from its summary line (pytest, unittest, jest, vitest, mocha); output of several runners is refused (`LogParseError`) unless the command names exactly one of them. ANSI sequences, control characters and carriage-return progress lines are cleaned first. **Counts** come from the runner's summary lines, summed over every summary in the output (a chained command), and mapped to the JUnit meanings: expected failure and todo are skipped, expected pass is passed, an unexpected success is failed, a test file that fails to load is one error. **Failed IDs** come from each runner's failure listing and are usually complete even from the default reporter. **Passed IDs** exist only when the reporter lists passing tests (pytest `-v`/`-rA`, unittest `-v`, jest `--verbose` or one test file, vitest `--reporter=verbose`, mocha spec); `ParsedTests.passed_ids_known` is true only when the number of passed tests named equals the summary's count, and never when `truncated` (`ExecResult.truncated`: the part cut off is unknown). When it is false `to_test_result` returns an empty `passed_ids`, and the baseline (P2-17) must not build P0 from it. IDs are the same forms as from the XML (`verify/test_ids.py`), plus unittest's `module.Class.method` (` (params)` for a subtest), identical on Python 3.10 and 3.12. Log counts differ from JUnit counts in known ways (pytest counts a passing test whose teardown errors as passed and errored, jest-junit counts `todo` as passed, mocha's XML omits pending tests): the P4-19 cross-check compares per-runner meanings, not raw totals. The output is repo-controlled text, so it is matched line by line with bounded patterns and caps (16 MiB, 4000 characters a line, 200,000 cases), a failure message never comes from the next block, and a log never overrides a JUnit report.

Baseline (P2-17, `verify/baseline.py`): `run_baseline` implements `Verifier.baseline` on a fresh checkout. The test files are hashed from a host walk taken before anything runs; then the install (`verify/install.py`, the only part with the registry), jest's `--showConfig` (right after the install, before other repo code), build, typecheck and `runs` test runs, each `sh -c` from the root with `CI=true` and NFR-2's 20-minute limit. A run is read from its JUnit report, or else from its whole output redirected to a file (so no tail is cut); files the baseline asks for are read under `frozen()` in a thread, size-capped and link-refused, and removed inside the sandbox, so the host writes nothing (except the lockfile of a repository that has none); whatever repository code left there that cannot be read (a directory, no permission) is an `UnreadableError` the baseline records. `judge(runs, *, max_flaky_pct=5.0)` is pure: a timeout, an exit code that contradicts the results or a test failing in every run is `tests_red`; an unreadable run is `no_results`; unnamed passed tests are `passed_ids_unknown` (no P0); nothing executed is `no_tests`; an empty P0 with no other problem (every ID shared with a skipped test) is `passed_ids_unknown` too; mixed results are flaky, and more than the limit is `too_flaky`. `build_classifier` runs on the base tree with the results and the resolved config; its blocking warnings add `classifier_blocking`. `Baseline.problems` (`BaselineProblem(kind: BaselineStop, message)`), `warnings` and `runner_config` hold this, `Baseline.end_status()` maps it (red → END_BASELINE_RED; could not be judged → END_ESCALATED, §7.4). The ENV_DETECTED handler stores it, and its `TestResult` rows with the state change (P3-05c).

Install (P2-22a, P2-22b, P2-22c, P2-22h, P2-22d, P2-22i, P2-22g, P2-22j; `verify/install.py`, `fetch.py`, `fetch_node.py`, `fetch_yarn.py`, `fetch_python.py`, `fetch_uv.py`, `fetch_poetry.py`, `fetch_pdm.py`; SPEC §9.3): `await install(sb, ws, detection, tree, *, update_lock=False) -> ExecResult` is the only way packages get installed. `plan_node_fetch(detection, tree, cmd, update_lock) -> FetchPlan | None` says how for npm, pnpm and yarn classic: `FetchPlan(argv, files, hosts, take, before, from_git, notes, always)` is the package manager's own command (never the repository's; started so that it can start no other program and load no file from outside the image; with the known options of the install command), a clean copy from `tree` with settings files reduced to an allowlist, the hosts, the lockfiles to bring back, and the shell code that goes before the detected install command when that runs offline in the work container (offline settings and what the manager needs to use the read-only cache). `update_lock` is for after a bump: `tree` is a mirror commit that has the new manifests, and the new lockfile is put into the workspace. A failing result is the fetch's or the install's, with notes marked `[mpilot]` (packages from git, refused hosts, an install command that is not a plain one, yarn's Plug'n'Play); when the install fails, the `[mpilot]` lines of the fetch are added too. pnpm's plugins are kept in the cache under a hash of `configDependencies`, since runs share the cache. A repository's YAML is always read through `core/yaml_text.py`, whose one error is `UnusableYamlError`: `read_yaml(text, loader=BoundedLoader)` bounds what aliases and merge keys add up to and returns only what JSON has; `load_yaml` only bounds merge keys and keeps every type, for the test scan, which has limits of its own and reports values that are not text. `plan_python_fetch(detection, tree, cmd)` does the same for pip: its command is the text of `verify/pip_fetch.py` (standard library and the image's pip, Python 3.9 on; never imported by mpilot) with a JSON of what to download, and its clean copy has a PKG-INFO for each project of the repository that is installed, written from `read_project(tree, folder, pyproject=None) -> Project` (`verify/python_metadata.py`; it never raises for what a repository contains, has limits for everything it reads, and says in `Project.unread` what it could not read), and none of its code. It unpacks only the metadata files of a source package, itself, and uses no HTTP cache. The files are kept in `/cache/pip-files/<sha256>/` and used again only if the index gives that hash and the file still has it; each fetch leaves a list with a name of its own, with the hashes, that the install uses as `PIP_FIND_LINKS`. `plan_uv_fetch(detection, tree, cmd, update_lock)` does it for uv: its command is the text of `verify/uv_fetch.py` and of `pip_fetch.py`, from which it takes the kernel rule (`refuse_programs(by_handle=True)`: it leaves `execveat`, with which our script starts uv from its open file; uv itself starts programs with `execve`, which is refused) and the reading of published metadata, which it repairs as uv does and tries out before uv is told, because uv drops all settings if one of them cannot be read. The clean copy has the lockfile and a pyproject.toml of ours for the root, each workspace member and each `path` source, with an allowlist of uv's settings. In the work container the install runs offline on a throwaway copy of uv's cache, in which the unpacked packages are links to the files. `plan_poetry_fetch(detection, tree, cmd, update_lock)` does it for Poetry 2.2.1: its command is the text of `verify/poetry_fetch.py`, run by Poetry's own Python, with `pip_fetch.py` (kernel rule, published metadata), `index_answers.py` and `poetry_offline.py`. It starts the Poetry of the image in its own process, with an empty environment of the image's Python and with replacements for `PackageInfo.from_directory`, `Chef.prepare`, the unpacking of source packages, the names of downloads, the installation of wheels, the making of environments and the loading of plugins; a Poetry that lacks one of these names ends the fetch. The index's answers are kept in `/cache/poetry-index/mpilot-answers/` (`index_answers.py`, which PDM uses too, under `MPILOT_CACHE`): the content in files named after their SHA-256, checked when read, and for each fetch a list of its own (`MPILOT_ANSWERS`) of what was asked and answered, since runs share the cache. When the fetch makes a lockfile, `poetry lock` also runs in the work container, before the install command if that does not do it. There the shell function `poetry` runs `poetry_offline.py`, which gives those answers instead of using a network, on a throwaway folder of links to the cache, with the environment always in `.venv`; an install command that starts Poetry another way than as `poetry` does not get them. The clean copy has the lockfile and a pyproject.toml of ours for the root and each `path` project, with a PKG-INFO for those that are not Poetry's own. `verify/toml_text.py` writes these files (`toml_blob`), with everything in the order it was read in, because Poetry's choice of versions can depend on it, and `fetch.scripts` and `fetch.LOADER` send several files of `verify/` as one command (`fetch.program` does it for the offline install). `plan_pdm_fetch(detection, tree, cmd, update_lock)` does it for PDM 2.26.9 in the same way: `verify/pdm_fetch.py` runs each `pdm lock`, `pdm install` and `pdm sync` of the install command (`sync` as an `install --frozen-lockfile`), with its known options and those `[tool.pdm.options]` has under the command's own name, in one process, with replacements for `PreparedCandidate.build` and `_get_metadata_from_build`, `InstallManager.install`, `Core.load_plugins`, `HookManager.try_emit`, unearth's `unpack_archive` and what PDM learns by running a Python. All PDM asks goes through one httpx client class, so `pdm_offline.ask_through` puts one around each transport of PDM's client that keeps every plain GET, packages included, outside PDM's own HTTP cache; of that cache only the `http` folder is shared between fetches. In the work container the shell function `pdm` runs `pdm_offline.py` with those answers and an empty, throwaway `PDM_CACHE_DIR`. When the fetch makes a lockfile and the install command has no `pdm lock` that we can read, the same `pdm lock` runs there first, with `MPILOT_PYTHON`, so that it makes neither a `.venv` nor a `__pypackages__`. The clean copy has the lockfile (`pdm.lock`, or `pylock.toml` if `lock.format` says so), a reduced `pdm.toml`, and a pyproject.toml and PKG-INFO of ours for the root and each project it depends on by path; a path that such a project names is resolved from its own folder (`expand_paths`). `[[tool.pdm.source]]` is copied whole, with a password if the repository has one there, because PDM compares its hash with the lockfile's; only the fetch's hosts can be reached with it. `plan_yarn_fetch(detection, tree, cmd, update_lock)` does it for yarn 2 to 4: its command is `/opt/yarn-berry/<major>.js` of the image, of the major version the repository uses (from `yarnPath`, `packageManager` or the lockfile), behind the same guard as npm and behind `verify/yarn_answers.js`, which replaces Node's `https.request` for the two npm registry hosts and keeps every GET answer in `/cache/yarn-berry/mpilot-answers/` (files named after their SHA-256, a list per fetch, as for Poetry; a package fetched before is not loaded again). Its clean copy has the `package.json` files, the lockfile, patches and a `.yarnrc.yml` reduced to an allowlist, with every value kept as text. In the work container the same file, loaded through `NODE_OPTIONS`, gives those answers to the repository's own yarn, which writes its lockfile itself, so the fetch takes none back; yarn's global folder is `.mpilot-yarn/node_modules` in the workspace, because `.pnp.cjs` runs packages from there afterwards. An install command that changes `NODE_OPTIONS` does not work with it. For a repository without a `yarnPath` (P2-22j) the same fetch first gets the release `packageManager` names: `node_get.js` downloads `@yarnpkg/cli-dist`, `yarn_release.js` checks it against `yarn_releases.json` and writes `/cache/yarn-berry/mpilot-releases/<name>.js`, and `images/node/yarn.js`, which is `yarn` in the Node images, starts that file (else yarn 1); `_asked` and that script must come to the same name. `FetchPlan.always` says when it is another version than asked for, and goes into `InstallResult.notes`. If none of them has a plan, `install` raises `ValueError`; it never opens the network for a command. Downloads of install scripts (P2-22e, `downloads.py`, Node only): `node_downloads.js`, loaded through `NODE_OPTIONS`, notes in `/tmp/mpilot-downloads/asked` which package asked for which address; for those in `allow_downloads` that `may_be_downloaded`, `node_get.js` fetches the files into the cache under their SHA-256, and the install starts over (`clean`) with them, at most `MAX_ROUNDS` times; `notes_on` names the rest. The notes are untrusted input.

Bump (P3-07, P3-08: npm, pnpm, yarn; `verify/bump.py`, `catalogs.py`, `installed.js`, FR-8): `await bump(sb, ws, detection, tree, spec, record=..., allow_downloads=...) -> BumpResult(changes, warnings)` edits the ranges in the root's and the workspaces' `package.json` (nothing else of the file changes), installs with `update_lock=True` from the mirror commit `record()` returns, and looks at what was installed: with `npm ls --json`, or for pnpm and yarn with `installed.js`, which runs in the work container (through `yarn node` for berry) and looks up, from the folder of each manifest, what code there would load, in `node_modules` or through the Plug'n'Play API. It also follows the dependencies from there and lists each installed package whose peer range does not accept a bumped one, by npm's own semver; these become warnings. Its answer is untrusted input. A range that is `catalog:` or `catalog:<name>` is changed in `pnpm-workspace.yaml` or `.yarnrc.yml` (`catalogs.read`, `catalogs.set_ranges`: only its text, so comments stay; one with an anchor is refused) and checked in every manifest that uses it. A peer range need not be installed in its own place if the package is installed in another. `meets(version, target)`: that very version for a full target, else a final release starting with its numbers. A range keeps its `^` or `~`; if the package manager then picks a version that does not meet the target, the range becomes the target and the install runs once more. Listed family members move with a named one (react, next, vitest, jest); nothing is added. `BumpError(category, reason)` escalates (`TRANSITIVE_INCOMPAT` for ERESOLVE, EOVERRIDE, ERR_PNPM_PEER_DEP_ISSUES or a version that stays wrong, else `ENV_INSTALL`; `resolutions` or `overrides` that name the package are mentioned); `InputError` for a package the repository does not list as a version range, and for a replacement; a deprecation goal changes no version. The PLANNED handler records the result as `phase_ref(BUMPED)` in the checkpoint's `latest_snapshot_ref`.

Coverage (P2-18, `verify/coverage.py`, D4): `measure_coverage(sb, ws, detection, paths) -> Coverage(percent, note)` runs the tests once more with line coverage and is what the baseline and the final run (P3-13) both use. It needs the detected test command (an override or CI step gets no flags) and a tool the repository installs, probed in the sandbox: `pytest --cov=.`, else `coverage run --source=.` (also for unittest); jest `--coverage`; vitest with `@vitest/coverage-v8` or `-istanbul`; mocha under `c8` or `nyc` with `--all`. The report (coverage.py JSON or `json-summary`) is read like the other files (`verify/sandbox_io.py`: `sh`, `take`, `remove`, `free_name`) and removed with the tool's own data files, never a tracked one. A threshold that fails the run still leaves its number; a timeout, no report, or a report that measured nothing gives `percent=None` with a reason. The baseline measures only when it has no problem, after the judged runs, and records `Baseline.coverage_pct` (else a `coverage not measured: ...` warning).

Registry client (P3-01, `knowledge/registry.py`, `knowledge/fetch.py`): `Fetcher(allowed_hosts, *, max_bytes=100 MiB, timeout_s=120)` is the §9.3 host-side fetch (`get`, `get_json`; `NotFoundError`, else `FetchError`). `HttpRegistryClient(fetcher=None)` implements `RegistryClient` for npm and PyPI. A name that cannot be a package is refused without a request; a missing package or one with nothing installable is `UnknownPackageError` (an `InputError`, exit 2); an answer of the wrong shape or for another package is `RegistryError`. `versions` are sorted by SemVer 2.0 / PEP 440; `latest_stable` is npm's `latest` tag or else the highest stable version, passing over prereleases, and over deprecated or yanked versions while another stable one exists. `yanked` (PyPI: every file yanked), `deprecated` (npm), `published_at` (PyPI: the first upload), `license_spdx` and `peer_deps` are of the registry's own data; the last two of `latest_stable`. A license is reported only as a clear SPDX identifier, else None (§11.4: unknown).

Goal parsing (P3-02, `knowledge/goal.py`, C3): `parse_goal(goal, flags=GoalFlags()) -> ParsedGoal` is a small deterministic grammar (`upgrade|update|bump|migrate <pkgs> [from v] [to v|latest]`; `replace X with Y [v]`, `migrate|switch|move from X to Y`, `migrate X to Y`; `remove deprecated <pkg> APIs`, `remove deprecated APIs of <pkg>`, `fix <pkg> deprecations`, each optionally `for v`; `→`, `->`, `=>` mean "to"). Flags win over the goal's versions (recorded), a different package in the two is refused, and `--package`/`--replace` carry a goal the grammar cannot read. `build_spec(goal, flags, *, ecosystem, registry) -> MigrationSpec` requires every package to exist (`UnknownPackageError`), a target to match a stable unyanked release (or to be an exact version) and not to be a downgrade, resolves a missing target to the latest stable with an assumption, and keeps a given target as asked (`18` stays `18`, checked by gate (g)). The ecosystem is the repository's. All failures are `InputError` (exit 2).

Intake (P3-03, `vcs/intake.py`, `vcs/git.py`, `vcs/mirror.py`, `vcs/github.py`; FR-2, SPEC §9.5): `await intake(repo, run_dir, *, ref=None, settings=IntakeSettings(), fetcher=None) -> IntakeResult` (`mirror`, `repo`, `default_branch`, `base_sha`, `warnings`) makes `run_dir/mirror` from a GitHub URL (size asked first, `fetch_repo_info`; https without credentials) or a local folder (refs copied into a staging repository, objects borrowed; git never opens the folder). The base commit is at `refs/mpilot/base`; `ref` is a branch, tag or full commit id. It is built in a private folder and renamed at the end, so a failed or cancelled intake leaves nothing. `InputError` for a repository or ref that is missing or refused (`RepoTooLargeError`, `UnreadableTreeError`), else `IntakeError` / `GitHubError`. `git(...)` and `git_stream(...)` are the only ways to start git: no user, system or repository configuration, one named transport or none, an explicit `--git-dir`, a timeout, git >= 2.39. `HostMirror` has the read side of `Mirror` (`open` for resume, `resolve`, `tree_reader`, `read_tree`); P3-06 adds the rest. `GitTreeReader` also has `submodules` (not in `snapshot()`) and `total_bytes`. `spawn.run` takes `should_stop`, and `spawn.stream` reads output too large to hold.

Snapshots, diff and commits (P3-06, `vcs/mirror.py`, `vcs/patch.py`; FR-16, US-4, SPEC §9.5): `HostMirror` implements all of `Mirror`. `snapshot` walks the workspace, reads only contents the mirror lacks (checked against the walk's hash, at most 100 MB a file), writes them with `hash-object --no-filters`, builds the tree in a temporary index, reads the commit back and compares it with the walk, syncs the filesystem, sets the ref and syncs again. git is never given a workspace path. `artifact_rules(fixed_dirs)` = a fixed pattern list, then every `.gitignore` of the base commit (1 MB and 10,000 lines together at most, else `UnreadableTreeError`); the caller passes `artifact_dirs(tracked)`: cache folders, and output folders and `venv` if the repository does not track files in a folder of that name. `diff` decides what changed from the two trees and takes only the hunks from `git diff-tree` (`read_hunks`: found by object ids, counted from their headers, 64 MB at most; the repository's attributes are overruled, and a changed text file without hunks is a `GitError`); a file that is not UTF-8 text on either side is `binary` and has none, so a check must treat a binary change to a file it cares about as a violation. `ignored_test_files(ws, rules, classifier)` lists test files the base commit's `.gitignore` or an output folder's name keeps out of the diff (for P4-19). `build_phase_commits` dates each commit as its snapshot and is by `MigrationPilot <noreply@migrationpilot.invalid>`.

Still to come as plain functions: `trim_log` and `failure_signature` (P3-12, FR-12, §10.3).
Test doubles: `StaticVerifier`, `StaticDetector`, `StaticRegistry`, `ListChangelog`, `FixedMapper`, `StaticUsageIndexer`, `ListCodemods`.

## 12. Facts to record here at build time (SPEC Appendix A)

These are filled in by P4-01 and later tasks, with the date and the source:
- the SDK's option names
- the per-call effort mechanism
- usage reporting
- the error types
- the subscription policy
- the model IDs
- the price table
- GitHub permission names
- codemod flags
