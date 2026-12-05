# Adapters

Adapters wrap an agent loop or framework so that checkpointing, side-effect
interception, and resume happen through CONTINUUM without you reimplementing
them. All adapters share the public surface of `GenericAgentAdapter`.

```python
from continuum.adapters import GenericAgentAdapter
from continuum.storage import SQLiteStorage

adapter = GenericAgentAdapter(SQLiteStorage("continuum.db"))
```

## Optional installation extras

The core package does not install environment-specific tooling. Install the
extra for the adapter you use:

- `browser`: `pip install "continuum-agent[browser]"` installs Playwright for
  `BrowserAdapter`. Run `playwright install chromium` separately to install a
  browser binary.
- `kubernetes`: `pip install "continuum-agent[kubernetes]"` installs the
  Kubernetes Python client for `KubernetesAdapter`. The `kubectl` CLI and a
  configured cluster remain external prerequisites.

## GenericAgentAdapter

`continuum.adapters.GenericAgentAdapter(storage, *, engine=None)`

The concrete adapter for standard Python agent loops. Construct it with a
`Storage` implementation; it owns a `CheckpointManager` and a `RecoveryEngine`.

### `start_run(goal, *, run_id=None, metadata=None) -> Run`

Create and initialize a new task run. Pass a stable `run_id` to make the run
resumable across processes.

### `capture_state(run_id, state, *, environment=None, reason="") -> StateCheckpoint`

Create and store a semantic state checkpoint for a run. When `environment` is
given, the pinned resources are declared as run dependencies so that a later
environment drift is detected on resume (this is what makes
`resume()` report unsafe after the world moved).

### `restore_state(run_id, *, replay=True) -> SemanticState`

Restore the latest semantic state for a run, optionally replaying events
recorded after the checkpoint.

### `intercept_action(run_id, action_type, action_fn, arguments=None, *, volatile=(), scoped_to_run=True, on_unknown=None, key=None) -> Any`

Intercept and safely execute an external side effect. The effect is claimed in
the ledger first; if it is already known to have happened, the recorded outcome
is returned instead of running `action_fn` again. `volatile` names arguments
that must not participate in identity. `key` supplies a stable idempotency key
directly. `on_unknown` is called when the ledger cannot decide the outcome.

### `resume(run_id, *, current_environment=None, expected_model=None, replay=True) -> RecoveryDecision`

Assess recovery safety and return a `RecoveryDecision` for the run, without
changing anything. The decision's `mode` is one of the seven `RecoveryMode` values (`RESUME`, `REPAIR_AND_RESUME`, `ROLLBACK`, `WAIT`, `REQUEST_HUMAN`, `REPLAN`, `ABORT`).

## LangGraphAgentAdapter

`continuum.adapters.LangGraphAgentAdapter(storage, *, graph=None, state_to_semantic=None, auto_file=None, auto_total=None)`

Subclass of `GenericAgentAdapter` for LangGraph `StateGraph` workflows. `graph`
is the `StateGraph` the adapter checkpoints against, and `state_to_semantic`
overrides the default extractor that reads `continuum_run_id` and `goal` from a
graph state dict; the two are the primary customization points on this adapter.
Unlike `GenericAgentAdapter`, this constructor accepts no `engine`: it builds its
own `RecoveryEngine` internally, so an engine cannot be injected. Adds:

### `revalidate_environment(run_id, *, current_environment=None, expected_model=None) -> RecoveryDecision`

Re-assess recovery against the current environment without forcing a new
checkpoint. Returns the same `RecoveryDecision` shape as `resume()`; use it to
confirm that an existing checkpointer's run is still safe to continue after the
environment changed (issue #25).

## OpenAIAgentAdapter

`continuum.adapters.OpenAIAgentAdapter(storage, *, state_to_semantic=None, auto_file=None, auto_total=None)`

Subclass of `GenericAgentAdapter` for the OpenAI Agents SDK. Wraps
`function_tool` so tool arguments are bound and idempotency is preserved, and
exposes `ContinuumContext` to tools. `state_to_semantic` overrides the default
extractor that delegates to `ContinuumContext.to_semantic_state()`. Like the
other framework adapters, this constructor accepts no `engine`: it builds its own
`RecoveryEngine` internally, so an engine cannot be injected.

### `ContinuumContext`

Passed to OpenAI tools; carries `run_id`, `storage`, and the adapter so a tool
can capture state or intercept its own side effects.

## LangChainAgentAdapter

`continuum.adapters.LangChainAgentAdapter(storage, *, state_to_semantic=None, auto_file=None, auto_total=None)`

Subclass of `GenericAgentAdapter` wrapping LCEL runnable pipelines and the
`langchain.agents.create_agent` tool-calling loop. `state_to_semantic` overrides
the default extractor that reads `continuum_run_id` and `goal` from the chain's
state dict. Like the other framework adapters, this constructor accepts no
`engine`: it builds its own `RecoveryEngine` internally, so an engine cannot be
injected.

## BrowserAdapter

`continuum.adapters.BrowserAdapter(storage, *, engine=None)`

A `GenericAgentAdapter` subclass for browser automation driven via Playwright.

### `navigate(run_id, url, *, dep_scope=None) -> AdapterResult`

Navigates to `url` using Playwright Chromium in a headless context, extracts page
content, and records the step through the `ActionLedger` under action name
`"browser.navigate"`.

```python
from continuum.adapters import BrowserAdapter
from continuum.models import Run
from continuum.storage import SQLiteStorage

storage = SQLiteStorage(":memory:")
storage.create_run(Run(run_id="run_1", goal="browse"))
adapter = BrowserAdapter(storage)
if adapter.available():
    result = adapter.navigate("run_1", "https://example.com")
```

**The easy-to-get-wrong part:** Requires the optional `playwright` package and its
browser binaries. The adapter imports Playwright lazily at navigation time so
importing `BrowserAdapter` is always safe, but `navigate()` raises `RuntimeError`
when Playwright is absent. Use `BrowserAdapter.available()` to check readiness.
Covered in `tests/test_environment_adapters.py`.

## ContainerAdapter

`continuum.adapters.ContainerAdapter(storage, image, *, engine=None)`

A `GenericAgentAdapter` subclass that runs isolated shell commands inside a
Docker container.

### `run_in_container(run_id, command, *, dep_scope=None) -> AdapterResult`

Executes `command` inside the configured container image via `docker run --rm`,
returning an `AdapterResult` with captured stdout and recording the execution in
the `ActionLedger` under action name `"container"`.

```python
from continuum.adapters import ContainerAdapter
from continuum.models import Run
from continuum.storage import SQLiteStorage

storage = SQLiteStorage(":memory:")
storage.create_run(Run(run_id="run_1", goal="container-task"))
adapter = ContainerAdapter(storage, image="alpine:latest")
if adapter.available():
    result = adapter.run_in_container("run_1", "echo hi")
```

**The easy-to-get-wrong part:** `image` is bound at adapter construction time rather
than per call. Requires the `docker` CLI on `PATH` and an active Docker daemon.
When `docker` is missing, `run_in_container()` raises `RuntimeError`. Check
availability with `ContainerAdapter.available()`. Covered in
`tests/test_environment_adapters.py`.

## KubernetesAdapter

`continuum.adapters.KubernetesAdapter(storage, *, namespace="default", engine=None)`

A `GenericAgentAdapter` subclass for executing one-shot batch jobs on a Kubernetes
cluster.

### `run_job(run_id, image, command, *, dep_scope=None) -> AdapterResult`

Launches a one-shot pod job in the specified `namespace` using `kubectl run`,
captures output, and records the step in the `ActionLedger` under action name
`"k8s.job"`. The pod is created with `--rm`, so kubernetes deletes it once the
job completes, and its name is derived from the run id plus the action's image
and command: each job in a namespace gets its own name, while a replay of the
same job reuses the one it already had. The name is a hex digest, not the run
id verbatim, so a run id that kubernetes would reject as a pod name is never
passed through.

```python
from continuum.adapters import KubernetesAdapter
from continuum.models import Run
from continuum.storage import SQLiteStorage

storage = SQLiteStorage(":memory:")
storage.create_run(Run(run_id="run_1", goal="k8s-task"))
adapter = KubernetesAdapter(storage, namespace="default")
if adapter.available():
    result = adapter.run_job("run_1", "alpine:latest", "echo hi")
```

**The easy-to-get-wrong part:** Unlike `ContainerAdapter`, `KubernetesAdapter` takes
the container `image` as a parameter to `run_job()` rather than at initialization.
It requires both `kubectl` on `PATH` and the `kubernetes` Python package. If either
is unavailable, `run_job()` raises `RuntimeError`. Check with
`KubernetesAdapter.available()`. Covered in `tests/test_environment_adapters.py`.

## FilesystemSandboxAdapter

`continuum.adapters.FilesystemSandboxAdapter(storage, sandbox_dir, *, engine=None)`

A `GenericAgentAdapter` subclass providing a local filesystem sandbox for shell
actions without external container or browser dependencies.

### `run_shell(run_id, command, *, dep_scope=None) -> AdapterResult`

Executes `command` with `shell=True` and `cwd=sandbox_dir`, recording the command
as an idempotent `ActionLedger` action (`action_type="shell"`).

```python
import tempfile
from continuum.adapters import FilesystemSandboxAdapter
from continuum.models import Run
from continuum.storage import SQLiteStorage

with tempfile.TemporaryDirectory() as sandbox:
    storage = SQLiteStorage(":memory:")
    storage.create_run(Run(run_id="run_1", goal="sandbox-task"))
    adapter = FilesystemSandboxAdapter(storage, sandbox)
    result = adapter.run_shell("run_1", "echo 'hello from sandbox'")
    assert result.status == "completed"
```

**The easy-to-get-wrong part:** The sandbox directory is created automatically on
adapter initialization (`mkdir(parents=True, exist_ok=True)`). Because executions
record through the `ActionLedger`, identical shell commands with matching
arguments within the same run are deduplicated on replay. Covered in
`tests/test_filesystem_adapter.py`.

## PythonInProcAdapter

`continuum.adapters.python_inproc.PythonInProcAdapter(storage, workdir, *, engine=None)`

A `GenericAgentAdapter` subclass (in `continuum.adapters.python_inproc`) that
executes Python snippets in a dedicated working directory using the host
interpreter. Also exported from `continuum.adapters`.

### `run_python(run_id, code, *, dep_scope=None) -> AdapterResult`

Executes `code` in a subprocess using `sys.executable` with `cwd=workdir`,
recording the execution in the `ActionLedger` under action name `"python"`.

```python
import tempfile
from continuum.adapters import PythonInProcAdapter
from continuum.models import Run
from continuum.storage import SQLiteStorage

with tempfile.TemporaryDirectory() as workdir:
    storage = SQLiteStorage(":memory:")
    storage.create_run(Run(run_id="run_1", goal="python-task"))
    adapter = PythonInProcAdapter(storage, workdir)
    result = adapter.run_python("run_1", "print(1 + 1)")
    assert result.status == "completed"
```

**The easy-to-get-wrong part:** Code executes in an isolated subprocess using
`sys.executable`, not in the calling process's global scope. Like
`FilesystemSandboxAdapter`, the working directory is created automatically at
initialization. Covered in `tests/test_environment_adapters.py`.

## AdapterRegistry

`continuum.adapters.AdapterRegistry()`

Registry and discovery mechanism mapping adapter names to lazy factories.
Enables framework discovery while preventing premature imports of optional
dependencies.

### Functions

- `register_adapter(name, factory)`: Register a callable factory `() -> type`
  returning an adapter class.
- `get_adapter(name) -> type`: Look up and invoke the registered factory for
  `name`, raising `ValueError` for unknown names.
- `list_adapters() -> list[str]`: List sorted names of all registered adapters.
- `recover(name, run_id, storage, ...) -> RecoveryDecision`: Look up the adapter
  by name, instantiate it with `storage`, and invoke its `resume()` method.

```python
from continuum.adapters import AdapterRegistry, get_adapter, list_adapters
from continuum.adapters.generic import GenericAgentAdapter

# Built-in registered adapters: "generic", "langchain", "langgraph", "openai"
names = list_adapters()
assert "generic" in names

adapter_cls = get_adapter("generic")
assert adapter_cls is GenericAgentAdapter

# Custom registration uses a lazy factory
registry = AdapterRegistry()
registry.register("custom", lambda: GenericAgentAdapter)
assert registry.get("custom") is GenericAgentAdapter
```

**The easy-to-get-wrong part:** `register_adapter` expects a zero-argument callable
factory (`Callable[[], type]`) that returns the adapter class, not an instance or
the bare class directly. The four built-in factories (`generic`, `langchain`,
`langgraph`, `openai`) resolve their modules lazily only when requested. Covered in
`tests/test_adapters_registry.py`.

## Crash recovery in under ten minutes

Each adapter recovers the same way. The generic path needs no extra
install; the three framework adapters need their optional extra. Total time
from a fresh checkout with a warm pip cache is under two minutes; a cold
install stays inside ten.

```python
from continuum.adapters.generic import GenericAgentAdapter
from continuum.storage import SQLiteStorage

store = SQLiteStorage(":memory:")
adapter = GenericAgentAdapter(store)
run_id = "demo"
adapter.start_run(goal="trial", run_id=run_id)
res = adapter.intercept_action(run_id, "slack.notify", lambda: "sent", arguments={"channel": "#x"})
from continuum.state.semantic import project

state = project(run_id, store.read_events(run_id))
adapter.capture_state(run_id, state, reason="pre-kill")
# kill -9 here, then in a fresh process:
decision = adapter.resume(run_id)
assert decision.safe and decision.mode.value == "resume"
```

If the kill lands between claim and complete, `decision.mode` is
`request_human` with `next_allowed_action: reconcile_action:...` and
`safe` is false. LangChain and LangGraph use the same `wrap_tool`
with `key` or `key_fn` so LLM argument drift does not defeat dedup;
OpenAI uses `wrap_function_tool` and `ContinuumContext`. Live hard-kill proofs
exist per adapter: `examples/crash_recovery_agent.py` (generic), `examples/langchain_real_llm_crash.py`, `examples/langgraph_real_llm_crash.py`, and `examples/openai_real_llm_crash.py` each drive a real kill with `os._exit(137)` and assert the contract blocks resume.

## Availability flags

`langgraph_available`, `openai_agents_available`, and `langchain_available` are
booleans reflecting whether the optional dependency is importable. Importing an
adapter whose dependency is missing raises at construction, not at import.

## Thin hook adapters

Three further production frameworks are covered with no class adapter at all. Each one already exposes a tool-call interception surface, so `src/continuum/adapters/thin.py` registers on that surface instead of wrapping the framework:

| Framework | Interception surface | Entry point |
|:--|:--|:--|
| CrewAI | global before/after tool-call hooks (`crewai.hooks`) | `install_crewai_hooks(storage, run_id)` |
| AutoGen core | `FunctionTool.run_json` wrapped in place | `wrap_autogen_tool(tool, storage, run_id)` |
| Pydantic AI | async Hooks capability | `Agent(capabilities=[wrap_pydantic_ai_hooks(storage, run_id)])` |

All three route through one shared `ContinuumToolGuard`: claim in the action ledger before the tool executes, settle after it returns or raises. They write ledger events only and never semantic state, so nothing here is checkpointed or restored; pair them with the MCP tools or one of the adapters above when the run also needs recoverable state.

Framework imports stay lazy, so importing `thin.py` costs nothing when none of the three is installed. `install_crewai_hooks` raises `ImportError` with an install hint when `crewai` is absent, since it has a global registry to bind to; the AutoGen and Pydantic AI entry points take an object you already built, so they need no import and perform no availability check. `crewai_available()`, `autogen_available()` and `pydantic_ai_available()` answer the question with `importlib.util.find_spec`, so a probe does not construct anything.

Provenance is honest about who acted: `thin.py` stamps its `ActionLedger` with `source=EXTERNAL_AGENT` by default, so the side effects it records land as `source=external_agent`. Reading the log back after one claim and completion shows it:

```text
2  ACTION_RECORDED  source=external_agent
3  ACTION_RECORDED  source=external_agent
```

So a thin-adapter run is held for review the same way an OpenAI-adapter or MCP-reported run is (see Provenance below): its work is treated as agent-reported, not trusted-deterministic. Pass `source=Origin.DETERMINISTIC` to the guard only when an integration genuinely is deterministic.

### CrewAI

`install_crewai_hooks` registers one before hook and one after hook and returns an uninstaller:

```python
from continuum.adapters.thin import install_crewai_hooks

uninstall = install_crewai_hooks(store, "crew1", action_types={"send_invoice"})
try:
    crew.kickoff()
finally:
    uninstall()
```

The CrewAI registry is process-global, so the returned callable is how you scope tracking to one crew run (tests and long-lived processes need it; a one-shot script can drop it). `action_types` filters by tool name and lets untracked tools pass through untouched: pass `None` to track every tool call. The before hook never blocks a call, and the after hook leaves the tool's result unmodified, so installing the hooks cannot change what the crew produces. A tool that reports an error settles the claim as failed instead of completed.

### AutoGen core

`wrap_autogen_tool` replaces the tool's execution entry point in place and hands back the same instance, so agent construction code does not change:

```python
from continuum.adapters.thin import wrap_autogen_tool

tool = FunctionTool(send_invoice, description="Send an invoice")
wrap_autogen_tool(tool, store, "ag1")  # same object, now intercepted
```

Wrapping `run_json` covers every execution of that tool, including calls the model makes through an agent you did not build. The replacement keeps the framework's own signature, which is a coroutine function in AutoGen core, so calling code awaits it exactly as before and the claim brackets the real execution rather than the call that returns the coroutine. An exception from the tool is recorded as a certain failure and then re-raised, so the framework's own error handling still sees it.

### Pydantic AI

`wrap_pydantic_ai_hooks` returns a Hooks-capability-shaped object with async `before_tool_call` / `after_tool_call`:

```python
from continuum.adapters.thin import wrap_pydantic_ai_hooks

agent = Agent(model, capabilities=[wrap_pydantic_ai_hooks(store, "pa1")])
```

Register it through `capabilities=` or the hooks constructor argument of your installed version. `before_tool_call` returns the arguments unchanged and `after_tool_call` returns the result unchanged, so the capability observes and settles without altering the call.

### Stable keys across the thin surfaces

All three entry points accept `key_fn`, and the argument-drift problem is the same one the framework adapters have: the default derivation keys on the action type plus an argument hash, run-scoped, so a model that renders the same operation with different argument text produces a different key and the dedup silently stops working. Pass resource identity instead:

```python
install_crewai_hooks(store, "crew1", key_fn=lambda tool, args: f"invoice:{args['id']}")
```

The signature differs from `wrap_tool`'s on purpose: here it is `key_fn(tool_name, args_dict) -> str`, because a hook surface hands CONTINUUM a tool name and one argument mapping rather than the wrapped function's `(*args, **kwargs)`. Arguments are normalised before they reach `key_fn`: a dict passes through, an object with `model_dump()` (a pydantic model, as Pydantic AI supplies) is dumped, a bare string becomes `{"input": ...}`, and anything else becomes `{"value": ...}`.

`ContinuumToolGuard` is public for the case none of the three shapes fits. It takes the same `key_fn` plus an `external_id_fn(result)` for recording the upstream's own identifier on completion, and exposes `claim` / `complete` / `fail` directly:

```python
from continuum.adapters.thin import ContinuumToolGuard

guard = ContinuumToolGuard(store, "run1", external_id_fn=lambda r: r.get("id"))
token = guard.claim("send_invoice", {"id": "I-9"})
guard.complete(token, {"id": "in_123"})
```

Tests: `tests/test_adapters_thin.py`. Unlike the framework adapters' integration tests, these need no SDK: each seam is exercised against a duck-typed stand-in (a fake `crewai.hooks` module, a fake AutoGen tool, a fake Pydantic AI context), because what CONTINUUM depends on is the shape of the seam rather than the package. They run in full on a bare checkout instead of skipping.

