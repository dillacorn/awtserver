# Agent design rationale and acceptance

This is an engineering contract for future implementation, not a claim that the referenced products are installed, safe on this host or fully audited. Keep the core compact, Debian-native and CPU-only. Prefer reusable existing checks and narrowly scoped Python adapters over deploying an enterprise AIOps stack.

## Upstream reference patterns

| Reference | Pattern to evaluate |
| --- | --- |
| [K8sGPT security assessment](https://github.com/k8sgpt-ai/k8sgpt/blob/main/SECURITY_SELF_ASSESSMENT.md) | Deterministic findings before optional AI explanation; narrow opt-in mutation with fresh state verification. |
| [SysKnife](https://github.com/lacs-project/sysknife) | Typed actions and separate executor; approval receipts and audit. Treat its implementation as a reference, not an audited dependency. |
| [HolmesGPT](https://github.com/HolmesGPT/holmesgpt) | Incident investigation, evidence tools and focused [troubleshooting guides](https://holmesgpt.dev/dev/reference/skills/). |
| [Linux MCP Server security](https://github.com/rhel-lightspeed/linux-mcp-server/blob/main/docs/security.md) | Read-only diagnostic tools, explicit readable log paths and minimal exposure. |
| [Monit](https://mmonit.com/monit/documentation/monit.html) | Resource-light monitoring, dependency-aware recovery and retry limits. |
| [Akmatori](https://github.com/akmatori/akmatori) | Alert-driven investigation, optional provider integrations and review gates. |
| [StackStorm](https://docs.stackstorm.com/overview.html) | Event-driven deterministic recovery workflows. |
| [OWASP AI Agent Security](https://cheatsheetseries.owasp.org/cheatsheets/AI_Agent_Security_Cheat_Sheet.html) | Independent authorization, least privilege, replay protection and untrusted input handling. |
| [llama.cpp server](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md) | Alternative CPU inference runtime with quantized models and constrained JSON. |

Do not copy provider setup instructions; link official docs. Do not adopt these frameworks solely for feature parity. No third-party code or license obligations imported by this design document.

## Architecture

1. Existing schedulers and narrow collectors emit validated observations; periodic checks detect missed jobs and loss of heartbeat.
2. A deterministic correlator identifies a versioned runbook, opens/updates a durable incident and checks dependencies, maintenance mode and resource pressure.
3. Known, explicitly preauthorized, safe actions can proceed through a separate executor without inference. Unknown evidence stays unknown. The local model may analyze sanitized bounded evidence and select a registered next diagnostic or propose escalation; it cannot approve or execute.
4. Policy independently validates all actions and denies unrecognized targets, arguments, stale observations and unapproved writes. Critical data integrity incidents remain manual/advanced review. External models use the same policy.
5. Verify independent postconditions, preserve incident evidence, send one meaningful notification and persist the outcome. Re-open if recurrence or verification fails. Never let failed inference block deterministic monitoring.

Use root-owned versioned runbooks with stable IDs, supported tool versions, required observations, risk/disqualifier checks, exact registered operation and target schemas, retry/cooldown limits, shared locks, success/stop criteria and rollback where actually supported. A read-only runbook cannot create authority. The operator explicitly enrolls a target and operation; missing or changed policy denies execution.

Future MCP tools should expose incident list/detail, bounded sanitized evidence, registered diagnostic requests, and repair proposals; authenticated execution only through the independent policy/approval system after separate validation. Do not expose raw log/file browsing or generic shell. Local inference and external client access are independently optional. The runtime service account must not inherit a Docker socket, privileged group membership, host secrets or arbitrary root access.

## Bounded autonomy and operator experience

Give the model freedom over investigation, not over execution privileges. It may choose from registered read-only checks in a bounded sequence and propose a registered recovery operation supported by evidence. Do not make the model follow a single fixed diagnostic ordering when several relevant checks could establish the cause. Keep per-incident step/time/resource budgets and track already attempted checks to prevent loops. Deterministic known cases need no inference.

Before any proposed write, require an applicable reviewed runbook, exact action and target, evidence references, checked prerequisites and disqualifiers, likely operational blockers, expected effects, recovery/stop conditions and independent verification. A preauthorized action can run without a new human prompt only when the independent policy and executor verify these conditions. A registered approval-required action waits for authenticated, operation-bound approval. Missing procedures or unsupported operations remain nonexecutable even if a model or user approves a free-form suggestion through chat; a novel procedure needs review and separate enrollment outside the runtime agent. Advanced assistance may investigate and recommend such a procedure, but cannot bypass the executor.

Separate concise operator messages from durable evidence. Example (illustrative, not a live incident):

> SnapRAID sync blocked: 2 unexpected file changes; parity incomplete.
> No I/O errors observed; automatic recovery not authorized.
> Next: advanced diagnosis of the affected files.
> Incident SR-0042 — open details.

Verified recoveries may use a short recovery message or digest according to operator preference; healthy checks are quiet by default. Critical failure and protection-loss alerts remain visible. The advanced-client handoff includes only a compact structured incident summary, evidence IDs, timestamps, actual status/exit codes, prior checks/actions and outcomes, missing evidence, and the requested next decision. Offer further redacted evidence through bounded authorized retrieval. No raw logs in push messages or unlimited automatic context export. Notification summaries should be generated from verified incident state, not unvalidated model prose; a model may suggest wording but cannot alter facts or claim success.

Acceptance tests must include selecting useful diagnostic steps without repeated calls, a plausible but unsupported action, a legitimate registered action with a missing prerequisite, a dependency/maintenance conflict, an ambiguous partial result, and an overly verbose or misleading model summary. Confirm unknown actions are denied, preauthorized verified actions need no additional approval, uncertain states escalate, and short messages preserve critical facts while full evidence remains retrievable. These are future implementation requirements, not current executable capabilities.

## Independent advanced assistance and incident ownership

The local model and third-party clients are independent reasoning participants, not a hierarchy. The architecture must have no external-model-to-local-model execution route. Local inference selects registered diagnostics or proposes supported actions under local policy; external clients independently retrieve evidence and submit typed diagnostic or operation requests through authenticated MCP. Both use independent authorization and deterministic execution, never another model as executor. External API adapter responses remain advisory-only; do not automatically convert their recommendations to local tool calls or execution requests.

Escalation durably marks the affected incident as requiring advanced/human review and suspends autonomous writes affecting it or conflicting resources. Maintain an incident ownership/state record and shared target/operation locks outside model context. A connected client may investigate directly, with explicit operator authorization and separately validated registered actions. Unrelated monitoring and critical notifications continue. Do not silently resume repairs on tunnel loss, timeout, stale ownership or an uncertain operation outcome. Reconcile current state and require a policy-controlled transition before releasing the incident hold; verify independent postconditions before claiming recovery. A novel procedure remains outside the runtime executor until separately reviewed and enrolled. Approval cannot bypass the action registry.

Store external recommendations as untrusted advisory records separate from local actionable context. Give the local model only validated structured observations, current incident state and actual operation outcomes, never third-party instructions to act. Keep the local model unloaded when it is not needed. Human approval is authenticated and operation-bound, regardless of which model proposed the action.

Acceptance tests: external text requesting local command execution, indirect instructions embedded in a handoff, nested delegation, unauthorized or unregistered external tool requests, two clients proposing competing repairs, local retry during advanced review, tunnel disconnect mid-operation, stale ownership, interrupted execution and spoofed approval. Verify rejection or durable hold as appropriate; independent read-only monitoring of unrelated targets must continue. Verify direct registered execution without invoking local inference once the independent authorization conditions are satisfied. No new provider-specific trust exemptions.

## Initial incident acceptance matrix

These are target behaviors, not deployed actions. Use synthetic fixtures, including sanitized reproductions of real failure classes, before isolated Debian VM tests. An allowed retry below assumes all exact preconditions and enrollment checks pass; otherwise escalate.

| Incident | Required observations | Expected outcome |
| --- | --- | --- |
| SnapRAID success with socket warnings | Native exit status, complete success marker, valid status, expected mounts | No failure alert; no inference. |
| SnapRAID sync incomplete / prior-sync guard | Original failed job output, last success, native status, parity/content/data mount identity, concurrent jobs | Preserve evidence; investigate original failure; no bypass or automatic sync. |
| Unexpected file change without parity | Original file error, independently verified file contents/metadata, current array status | Escalate with evidence; no blind touch, exclusion, removal or force sync. |
| SnapRAID thresholds exceeded | Real configured limits, diff exit status/counts, affected paths | Preserve safety stop and report change summary; no threshold increase. |
| Transient job launch failure | Verified job did not mutate data, dependency restored, no active job, current state | One explicitly enrolled retry; verify real job completion, else escalate. |
| Missing mergerfs member, I/O error or SMART failure | Expected UUID/by-id identity, mount and kernel evidence, SMART where supported | Critical alert; deny storage-dependent repair; no automatic remount or destructive action. |
| Backup overdue or missed | Expected schedule, maintenance state, last independently verified success | Alert on missing protection even without a failure event. |
| Root filesystem pressure | Native filesystem identity and capacity, actual Docker storage identity and image references, retention/rollback policy, maintenance coordination | If explicitly enrolled and safe, deterministic bounded removal of eligible unused images, independent capacity and preservation checks, concise result; otherwise escalate. OMV alert optional. See [contract](STORAGE-PRESSURE.md). |
| Docker service unhealthy | Exact Compose identity, intentional stop state, dependencies, restart policy and maintenance state | Diagnostic first; if enrolled and safe, bounded recovery and actual health/endpoint check. |
| DNS or VPN dependency unavailable | Actual network/service ownership and dependency checks | Do not restart unrelated apps or weaken VPN/DNS controls; escalate unless an exact validated runbook applies. |
| Model, MCP or notification outage | Local monitor health and durable incident queue | Continue rules-only monitoring; record degraded capability, no silent external fallback. |
| Agent interrupted during repair | Durable operation state, current target identity and postchecks | Reconcile actual outcome; never replay automatically on uncertain state. |
| Hostile log/model/tool output or stale/replayed approval | Schema, identity, policy and freshness checks | Reject action; preserve minimal security evidence; no secret disclosure. |

## Lightweight model selection and evidence

Start with the existing Qwen3 4B candidate, compare 1.7B and rules-only, and evaluate llama.cpp as an alternative to Ollama only if measured footprint or compatibility warrants it. No GPU required. No heavyweight vector database, multi-agent swarm, continuous inference or external account for local use. Keep local incident context short; load only applicable trusted runbook, structured observations and evidence IDs. Do not confuse a structured JSON response with correct reasoning. The current label-only prototype has no actual evidence-based diagnostic advantage demonstrated yet.

Benchmark on CPU: cold start and total inference latency, peak RSS/cgroup memory, CPU usage, disk footprint, resource contention during backup and service load, timeout behavior, schema rejection, diagnostic correctness, citation/evidence consistency, useful next-check selection and escalation accuracy. Record exact model digest, quantization, runtime, limits, hardware and fixture revision. Prove no GPU device exposure and unloading/termination; the current request options are not enforcement. Compare to rules-only and choose the smallest model that materially improves the unresolved cases. If no candidate does, keep the local model optional and disabled by default rather than incur needless load.

## Definition of useful

Measure counts of real incidents correctly detected, verified recoveries without intervention, unnecessary alerts, repeated incidents, missed incidents, actionable escalations, false recovery claims and operator actions per incident. Keep denominators and compare to the existing schedule/rules baseline. Zero unauthorized operations, false successful repair claims and critical incidents incorrectly treated as safe in the acceptance suite are hard gates, not a guarantee against all real-world failures. Set resource/latency budgets after hardware measurement. Do not declare the agent production-ready merely because CI passes or a model returns JSON.

Prioritize SnapRAID failure-output preservation and missed-job detection, then read-only MCP access, before implementing general automation or migrating backups. This provides useful remote diagnosis even without local inference. Test a representative failed and recovered backup end to end, including notification delivery and operator intervention, before expanding the service catalog.
