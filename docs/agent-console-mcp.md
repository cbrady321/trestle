# Agent console MCP playbook

**Audience:** coding agents (Cursor, Claude Desktop, other MCP hosts) reaching Trestle through the service's MCP endpoint.  
**Quick start:** [`docs/agents.md`](agents.md) — scannable agent guide. **Agent skills:** [`skills/trestle/SKILL.md`](../skills/trestle/SKILL.md), [`skills/trestle-pack/SKILL.md`](../skills/trestle-pack/SKILL.md).  
**Install / lockdown:** [`install.md`](install.md) · [`security.md`](security.md).  
**SSOT for:** ten-tool workflow, console evidence retrieval, host wiring. Do not invent tools or views.

Agents reach run evidence only through MCP. Operators use the CLI and trestle ops serve ([`operator-sessions-telemetry.md`](operator-sessions-telemetry.md)); nothing in this playbook runs trestle. There is no HTTP BFF for agents.

---

## 0. Attach

The operator runs Trestle as a per-user service and wires each host once
([`install.md`](install.md)): the URL `http://127.0.0.1:18732/mcp` with `Authorization:
Bearer <agent token>`. Nothing in this playbook runs `trestle`.

### Verify attach

1. The host shows eleven tools (ten under the restricted profile: no `publish_plugin`).
2. `query(view="status")` answers with the service's `version`, `profile` and `draining: false`.
3. `list_plugins` lists at least `echo`. An empty catalog carries a `catalog_hint`: report it
   to the operator.

If the tools are missing or the endpoint does not answer, report it and stop.

---

## 1. Golden workflow (≤5 turns)

Typical successful path:

| Turn | Tool | Purpose |
|------|------|---------|
| 1 | `list_plugins` | Discover plugin `name` values |
| 2 | `describe_plugin` | Optional — `input_schema` / `return_schema` when args or result shape are unknown (`plugin_id` = plugin name) |
| 2b | `publish_plugin` | Optional — create or update a plugin from Python `source` at runtime |
| 3 | `run` | `plugin`, `args`, `wait_ms`, optional `completion` — see §3 for blocking behavior |
| 4a | `fetch` | Success — read return value from `{run_id}/result` |
| 4b | `query` | Failure — `view: last_error`, `params: {run_id}` |

**Example (success):**

```json
// run
{ "plugin": "echo", "args": { "message": "hello" }, "wait_ms": 5000 }

// fetch — use run_id from RunView
{
  "target": "r_abc123/result",
  "window": { "kind": "jsonpath", "expr": "$.message" }
}
```

**Param naming:** `run` uses `plugin`; `describe_plugin` uses `plugin_id` — same string value.

---

## 2. Eleven tools (frozen MCP surface)

| Tool | Use when |
|------|----------|
| `run` | Create work (or get admission refusal) |
| `await_runs` | Join handles already admitted elsewhere |
| `cancel` | Request stop of a run |
| `query` | Named view over run history (bounded rows) |
| `fetch` | Bytes of one handle (result, artifact, summary continuation) |
| `pin` / `unpin` | Retention policy |
| `drop_scratch` | Free a finished run's scratch (`work/`) now (optional) |
| `list_plugins` | Catalog names only — no schemas; includes `plugin_search_paths`; `catalog_hint` when empty |
| `describe_plugin` | One plugin's schema and metadata |
| `publish_plugin` | Create or update a plugin from Python source at runtime |

Do **not** call a plugin name as an MCP tool. Always `run(plugin="…")`.

### `publish_plugin` (runtime catalog updates)

Publish or update a plugin without restarting the server. Writes source to the primary plugin directory, validates, snapshots, and bumps `registry_version`.

```json
{
  "source": "from trestle.plugin.surface import Context, trestle\n\n@trestle\ndef my_tool(ctx: Context) -> dict[str, str]:\n    return {\"ok\": \"yes\"}\n",
  "name": null
}
```

| Field | Required | Notes |
|-------|----------|-------|
| `source` | yes | Full Python source; must contain one `@trestle` entry point |
| `name` | no | If set, must match the `@trestle` function name |

**Success** → `PublishView`: `name`, `snapshot_id`, `registry_version`, `source_sha256`, `created` (true if new file).

**Failure** → `RequestOutcome` with `origin: "publication"` (no `run_id`):

| Code | Meaning |
|------|---------|
| `publication.invalid_source` | Python syntax error |
| `publication.no_entrypoint` | No `@trestle` function |
| `publication.name_mismatch` | `name` param ≠ entry point |
| `publication.source_too_large` | Source &gt; 512 KB |
| `publication.validation_failed` | Snapshot failed; previous version kept if any |
| `publication.name_taken` | A pack plugin or the operator's file serves the name (P-10): adapt it under the suggested name |

After publish: `list_plugins` → optional `describe_plugin` → `run(plugin=…)`.

Filesystem drop-in (copy to `plugins/`) still works and uses the same hot-reload pipeline.

---

## 3. Wait, blocking, and honesty

### `run` honors `wait_ms` (R-WAIT-1, R-WAIT-14)

`ControlSurface.run` admits, starts `Conductor.drive` on a **background thread**, then waits up to `wait_ms` via `Project.await_one`.

- `wait_ms=0` → immediate status frame (may be `queued` or `running`).
- `wait_ms>0` on a slow plugin → returns a **`running` frame** when the deadline elapses; join with `await_runs`. The frame carries the run's latest `progress` when it has reported any.
- Terminal within `wait_ms` → terminal `RunView` in one call (same as before).
- While it waits, the call sends MCP progress notifications when the request carried a progress token (see [Evidence finalization and live runs](#evidence-finalization-r-qb-28-and-live-runs)).

Long jobs: call `run(..., wait_ms=<above zero>, completion="terminal")`; one call returns the finished run, bounded by the run's deadline plus a margin (see `completion` below). Polling is for bounded mode only: with the default `completion="bounded"`, a `running` frame is joined with `await_runs`.

### `await_runs` modes

`await_runs(run_ids=[…], mode=…, timeout_ms=…)` (default `mode="all"`, `timeout_ms=2000`) joins run ids it is given and returns their views in the same order:

- `all`: when every run is terminal;
- `any`: when at least one run is terminal;
- `first_failure`: when any run has ended with a verdict (`answer.outcome`) other than `passed`, or when all are terminal. A plugin that raised `Failed` or `Blocked`, and a workflow that answered `failed` or `blocked`, wake it.

When `timeout_ms` passes first, the views come back as they are, some still `queued`, `held` or `running`; call again. Any other `mode` is refused `projection.invalid_args`.

### Run states

A run is `queued`, `held` (sent with the after argument, waiting for another run), `running`, or one terminal state: `succeeded`, `failed`,
`cancelled`, `timed_out`, `worker_exit` or `interrupted`. `crashed` is a
**reserved** ledger kind that no code path writes. The producer of each state
is listed in [`agents.md`](agents.md) (Run states).

### `run` honors `completion` (MC-16)

`completion` is the one optional `run` parameter that changes what the call waits for: `"bounded"` (default) is the behavior above; `"terminal"` answers only from the finalized terminal row, never a `running` frame.

- The bound is the run's admitted deadline plus `clock.finalization_margin` (which covers the stop's grace and kill), not `wait_ms`; `wait_ms` above zero is accepted and ignored, `wait_ms<=0` is refused `admission.invalid_args`, and so is an unknown `completion` value. Nothing is admitted on a refusal.
- Past that bound the call answers `projection.terminal_wait_exceeded` (`origin: projection`, not retryable); the run continues and `await_runs` joins it.
- The wait runs off the server's event loop, so `cancel`, `query` and `fetch` on other runs (or the same one) are answered while a `terminal` call is held.
- A finished run's `RunView` carries `outcome` (`class`, `code`, `identity`, `recovered`): its `class` is the run's verdict, equal to `answer.outcome` (`passed | failed | blocked | cancelled | timed_out | execution_error`). For a run whose `state` is `succeeded` it is taken from the answer, with the answer's code; for any other state it is classified from how the plugin process ended. `state` reads `succeeded` whenever the plugin returned normally, even when the verdict is `failed` (the plugin raised `Failed`, or its tree answered so) or `blocked`. See [`agents.md` § Large tasks: the tree](agents.md#large-tasks-the-tree).
- A finished run's `RunView` (and so the `run` and `await_runs` terminal responses) also carries `answer`, the one terminal answer, beside `state` and `outcome`; a run that has not ended has none. Its decisive keys are always present (`null`, never omitted): `outcome`, `root_stop`, `recovered`, `primary` (the node that decided, with its `code`, `human_action` and `resend`), `incomplete`, `error`, `cleanup` (`clean`, counts per disposition, `group_confirmed_gone`, `helpers_disclosed`, `lease_ended_unconfirmed`), `test_counts` and `detail`, then `listed_count` and `unconfirmed_count` (the full lengths) and the `listed` and `unconfirmed` entries that fit the run's summary budget. What does not fit is behind `detail`, a handle (`<run_id>/answer`) that `fetch` resolves to the full answer. The answer is recomputed from the run's durable record, never stored as a second authority.

### `run` honors `callback`

`callback` (optional, a URL) asks for one HTTP `POST` when the run ends, however it ends, sent after its evidence is finalized and its terminal row is written. It does not change what the call waits for. The listener is not Trestle's; see [`agents.md` § Get a callback when a run ends](agents.md#get-a-callback-when-a-run-ends) for the version 1 body (`type: "trestle.run.ended"`, `version: 1`, `delivery_id`, `attempt`, `sent_at`, `run`).

- Checked at admission, before any run id: an absolute `http(s)` URL of at most 2,048 bytes, no user/password, no `#fragment` (`admission.invalid_args`); a loopback host (`127.0.0.1`, `[::1]`, `localhost`, never looked up in DNS) or a match in the operator's `[callbacks] allow`, and not Trestle's own MCP or ops port (`admission.callback_not_allowed`, not retryable).
- Not part of a key's identity: a join keeps the run's original callback.
- Delivery is at-least-once: attempts at 0 s, 2 s, 10 s, 30 s and 2 min (5 s timeout each) on a refused connection, a timeout, `408`, `429` or `5xx`; any other non-`2xx` stops at once; redirects are never followed. A restart continues a pending callback; one still pending 24 h after the run ended is `abandoned`.
- `RunView.callback` and the `run` view's `callback` column: `{origin, status, attempts, last_http_status, last_error, delivered_at}`, `status` one of `pending | delivered | failed | abandoned`; the origin only, never the path or query. Absent from `RunView` (`null` in the row) without a callback.

### Evidence finalization (R-QB-28) and live runs

While a run is in flight it can be watched (T1–T3):

- **Latest progress.** `RunView.progress` is `{message, fraction, at}`, the run's newest `ctx.progress` (`fraction` is `null` when the plugin gave none). It is on every frame of a run that has not ended and has reported progress, so `run(wait_ms>0)` and `await_runs` return it when they time out; it is absent from a finished run's frame. `query(view="run")` has the same value in its `progress` column (`null` once the run has ended).
- **Events.** `run_events` pages a running run's events. A page of a run whose evidence is not yet finalized carries `"live": true`: later pages may hold rows this one does not, so follow `next_cursor`, or query again later.
- **Artifacts.** `run_artifacts` lists a running run's artifacts, also marked `"live": true`: one row per name, its current artifact (a plugin that attaches `status.md` every round has one `status.md` row, its newest). `fetch` of that `art_…` handle returns the newest file before the run ends. See `docs/plugins.md` (Artifacts and their limits) for re-attaching under a name.
- **Progress notifications.** While `run(wait_ms>0)`, `run(completion="terminal")` or `await_runs` waits, a request that carried an MCP progress token gets `notifications/progress` for each new progress line (the newest at each poll, as `"<run_id>: <message> (<fraction>)"`) and a heartbeat (`"waiting: <run_id> <state>, …"`) after 15 s with nothing sent, so a long wait over streamable HTTP keeps its stream alive. `progress` in the notification is a counter, since MCP requires it to increase; read the `message`. A request without a token gets none, and nothing else about the wait changes.

The views that need the run's final state still wait for it. `last_error`, `run_provenance`, `recent_failures` and `run_tail` on a running run return:

```json
{
  "code": "projection.not_finalized",
  "message": "...",
  "retryable": true,
  "origin": "projection"
}
```

`run_tail` stays among them because the wrapper writes a run's console only when the plugin process exits: there is no live tail of stdout. Use `RunView.progress` and `run_events` for a running run.

**Safe next:** `await_runs` with the `run_id`, or wait until `run` returns terminal, then query again.

After MCP `run` returns terminal, evidence is finalized for that run — `not_finalized` is uncommon in single-session flows.

### Admission refusals

`admission.*` outcomes (`plugin_not_found`, `invalid_args`, `queue_full`, …) **never** include `run_id`. Do not treat them as runs. `invalid_args` means the plugin schema (from `describe_plugin`) did not match `run.args` — pull that schema and retry.

Every outcome says whether resending can help (`retryable`). A `retryable: true` outcome always
carries `retry_after_s`: whole seconds to wait before sending the same request again (sooner is
likely refused the same way; at or after it can still be refused, with its own value). The values
are `admission.queue_full` 5, `admission.home_busy` 2, `admission.service_draining` 10,
`projection.not_finalized` 1, `projection.cursor_expired` 0, `publication.registry_conflict` 0,
and for `admission.environment_busy` the moment the same request would be queued instead.
`admission.environment_busy` also names `held_by`, the run whose recorded deadline frees the
environment last, and `free_at`, that deadline (ISO 8601 UTC). Send yours with
`after={"run": held_by, "when": "ended"}`: it is held (no slot, none of its deadline spent) and
starts when that run ends.

```json
{
  "code": "admission.environment_busy",
  "message": "the environment is held by r_… until at most 2026-10-22T10:05:00Z, too late for this request's deadline; wait for it (await_runs, or after=) or resend in 42s",
  "retryable": true,
  "origin": "admission",
  "retry_after_s": 42,
  "held_by": "r_…",
  "free_at": "2026-10-22T10:05:00Z"
}
```

A `retryable: false` outcome needs a changed request, or the operator: the credential refusals
say what the operator runs; report them and stop.

### `limits_exceeded`

When wrapper or child output exceeds caps, the terminal `RunView` includes `limits_exceeded` markers (stream, limit, bytes suppressed). Evidence is **honestly incomplete** — check this before assuming full logs.

### Fetch scan budget

When `fetch` hits scan limits, the response is **success** with `truncated: true` and `scan_bytes` set — not `isError`. Narrow the window and continue.

---

## 4. Retrieval decision tree

Ask one question; pick one path. Prefer the **smallest** answer.

| Question | Tool | View / target / window |
|----------|------|------------------------|
| What did the plugin return? | `fetch` | `{run_id}/result` + `jsonpath` or `range` |
| Why did it fail? | `query` | `last_error` + `{run_id}` (or `RunView.error`; K-10) |
| What printed to wrapper stdout? | `query` | `run_tail` + `{run_id}` (post-finalize only) |
| How far is a running run? | `RunView.progress` | from `run` / `await_runs`, or `query(run)` |
| Structured run metadata? | `query` | `run` + `{run_id}` |
| Event timeline? | `query` | `run_events` + `{run_id}` (live while running) |
| Large array in summary? | `fetch` | `RunView.summary.handle` + `jsonpath` / `range` |
| Artifact file bytes? | `query` → `fetch` | `run_artifacts` → `art_…` + `head` / `tail` / `grep` |
| Pattern in artifact or result text? | `fetch` | `art_…` or `{run_id}/result` + `grep` |
| TTY-class captured output? | `fetch` | `art_…` — **not** `run_tail` |
| Recent failures? | `query` | `recent_failures` |
| Browse runs? | `query` | `recent_runs` (+ `cursor` if `next_cursor`) |
| Data suppressed? | inspect `RunView` | `limits_exceeded` |

### `run_tail` vs `fetch`

| Evidence | Access |
|----------|--------|
| Wrapper **stdout/stderr lines** (console pipes) | `query(run_tail)` — bounded rows |
| Plugin **return value** | `fetch({run_id}/result, …)` |
| **Artifact** files | `fetch(art_…, …)` |
| Path like `/tmp/foo` or `{run_id}/console/stdout` | **Forbidden** — `projection.invalid_handle` |

Plugins that only use `ctx.log()` may produce **empty** `run_tail` — use `run_events` or the return value instead.

---

## 5. Named views (`query`)

When to pick each view vs `fetch`: MCP resource **`trestle://views`**. That catalog is not a plugin-schema dump.

| View | Params | Rows |
|------|--------|------|
| `run` | `run_id` | Status, plugin, state, timing, latest `progress` while running, `session_ended` |
| `last_error` | `run_id` | The run's recorded explanation (`execution.*` code, phase, message), else the last error event; empty for a run that succeeded (K-10) |
| `run_tail` | `run_id` | Wrapper stdout lines, oldest first |
| `run_events` | `run_id` | Structured events; answers while running (`live: true`) |
| `recent_runs` | — | Recent runs (paginated), each with `session_ended` |
| `recent_failures` | — | Recent runs whose verdict is not `passed` (rows carry `outcome`) |
| `run_provenance` | `run_id` | Snapshot, hashes |
| `run_artifacts` | `run_id` | The run's current artifact per name (attached and promoted); answers while running (`live: true`) |
| `artifact_refs` | `artifact_id` | Producer / referrers |
| `run_by_key` | `idempotency_key` | Runs that used one key, newest first, with outcome and summary |
| `status` | — | One row: what this service allows (version, profile, limits) and how busy it is (slots, live runs, environments in use with `held_by` and `free_at`) |

`session_ended` is true for a live run whose MCP session has ended (the host deleted it, or 30
minutes passed with no request in flight), false while that session is open, and null for a run
that has ended or was sent outside MCP. A dropped connection is not an end.

Every `BoundedView` includes `backend`, `as_of`, `items`, `truncated`, `next_cursor`.

---

## 6. Fetch windows

Handles are opaque — never filesystem paths.

| Handle source | Permitted `window.kind` |
|---------------|-------------------------|
| `{run_id}/result` | `jsonpath`, `range`, `head`, `tail`, `grep` |
| `{run_id}/answer` (the full terminal answer, `answer.detail`) | `range`, `head`, `tail`, `grep` |
| `summary.handle` (array continuation) | `jsonpath`, `range` |
| `art_…` (text artifact) | `range`, `head`, `tail`, `grep` |

The full answer is one JSON line: `{ "kind": "head", "count": 1 }` returns it whole, and `grep` returns at most its first 512 characters. `trestle://views` does not list `{run_id}/answer` in this release.

Wrong kind → `projection.invalid_args`. Path-shaped target → `projection.invalid_handle`.

**Examples:**

```json
{ "target": "r_abc/result", "window": { "kind": "jsonpath", "expr": "$.message" } }
{ "target": "art_xyz", "window": { "kind": "tail", "count": 20 } }
{ "target": "art_xyz", "window": { "kind": "grep", "pattern": "ERROR" } }
```

---

## 7. Mis-invocation recovery

| Mistake | Result | Safe next |
|---------|--------|-----------|
| `fetch("/tmp/…")` | `projection.invalid_handle` | Use handle from `RunView` / `query` |
| `fetch(summary.handle, {kind: "tail"})` | `projection.invalid_args` | Use `jsonpath` or `range` on array handle |
| `query` with unknown view | `projection.invalid_view` | Read `trestle://views`; do not invent names or send SQL |
| `query(run_tail)` before finalize | `projection.not_finalized` (`retryable`) | Wait for terminal; `await_runs` |
| `await_runs` with one bad id | Entire call fails — no partial batch | Fix ids and retry |
| `run` while draining | `admission.service_draining` (no `run_id`) | Stop or wait |
| Plugin name as MCP tool | Protocol unknown-tool | `run(plugin=…)` |
| Reused idempotency key, different args | `admission.idempotency_key_conflict` | New key or same args |
| `callback` to a host neither loopback nor in `[callbacks] allow`, or to Trestle's own port | `admission.callback_not_allowed` (no `run_id`) | Loopback listener, or the operator allows it |

---

## 8. Smoke verification

Manual MCP check: `list_plugins` → `run(echo)` → `fetch({run_id}/result, jsonpath $.message)`.

---

## 9. Operator vs agent

| Role | Surface | Notes |
|------|---------|-------|
| **Agent** | MCP eleven tools (the service's endpoint) | Retrieval-first; bounded slices |
| **Operator (CLI)** | `trestle doctor`, `pin`, `unpin`, `recover`, `cancel` | Retention, diagnostics and the unscoped cancel |
| **Operator (HTTP)** | `trestle ops serve` + `console/web/` | Read-only sessions/telemetry — see [`operator-sessions-telemetry.md`](operator-sessions-telemetry.md) |

Agents reach evidence **only** through MCP. Operator HTTP mirrors the same `query` / `fetch` admission rules — it does not replace MCP or expose `run` from the browser.

---

## 10. Out of scope

- Eleventh MCP tool or agent HTTP BFF
- Live tail / websocket log stream
- Per-plugin MCP tools
- Path-based file access
- Sandbox / remote execution
- Binding HTTP off `127.0.0.1`
