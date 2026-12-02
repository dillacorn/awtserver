# Awtserver Agent

Optional server monitoring for Debian 12 OpenMediaVault.

- Docker application failures and unhealthy containers.
- Root filesystem capacity and inode pressure.
- Sustained CPU, RAM and swap usage.
- Deduplicated private ntfy alerts.
- Optional read-only MCP access for troubleshooting.

Existing OMV alerts, backups, SMART, SnapRAID and scheduled jobs stay independent. No automatic repairs, mandatory local model or unrestricted remote shell.

[Install and manage the Agent](INSTALL.md) · [Read-only remote access](TUNNEL.md) · [Privacy](PRIVACY.md)

## Development reference

The following records document earlier prototypes and validation. Experimental recovery, inference and history-publication workflows are not shipped as supported command features.

## Offline SnapRAID observations

The new source-checkout module accepts an explicitly supplied, operator-reviewed JSON capture of one native sync and a subsequent native status check. It does not invoke either command, discover mounts or parse an OMV schedule. A separate unprivileged one-shot observe-aio command reads the fixed AIO log path with bounded snapshot checks; it reports log events only, not current protection. It requires native exit codes, exact completion markers, contemporaneous status, a complete capture and verified mount identity before classifying a sync as verified **at capture time**, never as proof of current protection or full backup recoverability. Unknown warnings remain reviewable until real version-specific fixtures justify narrow suppression.

See [offline capture contract](OBSERVATIONS.md) for examples, explicit private ledger storage, schedule-window assessment and limitations. The ledger is append-only by run ID, deduplicates identical captures and rejects conflicting replacements. Original bounded evidence is retained locally; summaries never include raw output. No model, remote service or notification is involved. A pilot poll-aio command and systemd service/timer templates support scheduled read-only observation. A dated operator-approved deployment on the existing OMV host has verified initial observation and timer activation; the first autonomous production tick has also succeeded, deduplicating the initial observation. See the observation contract and pilot guide for limitations and validation evidence. The [VM-only pilot lifecycle](PILOT.md) passed actual legacy installation, stopped migration to the expanded read-only agent, unchanged unit/ledger checks, optional scheduled backup and systemd observations through the existing timer, deduplication and state-preserving uninstall on 2026-12-01 (e6c6903, CI #176). It is not an OMV production installer; standalone no-AIO startup, reinstall, interrupted-update recovery, email and production enrollment remain outstanding.

See [read-only MCP interface](REMOTE.md) for the optional local stdio adapter and its separate validation and deployment boundaries. See [private tunnel deployment design](TUNNEL.md) for separate identity, resource bounds and operator approval. Dated 2026-11-30: operator-approved OMV deployment of a2139ad and signed tunnel-client runtime v0.0.21 passed local SDK acceptance and actual ChatGPT synthetic and real AIO observation comparisons. The dedicated tunnel is enabled and active, production reboot not tested. Local stop/restart cutoff verified; workspace removal plus refresh did not revoke the existing connection. No per-caller authentication or repairs. See [native status snapshot development](NATIVE-STATUS.md) for the next independent diagnostic; it is not deployed.

The development branch also includes advisory [root storage](STORAGE-PRESSURE.md#advisory-mcp-capacity-check) and [Docker status](DOCKER-STATUS.md) MCP diagnostics; the Docker producer is VM-only and does not change the existing daemon or require cleanup enrollment. The optional [selected systemd service status](SERVICE-OBSERVATION.md#optional-direct-mcp-status) tool requires only a root-controlled local selection and the existing unprivileged read-only systemctl query. The [advisory AIO completion window](OBSERVATIONS.md#optional-advisory-daily-completion-window) can flag missing reported completions against an explicitly declared daily schedule without altering the backup job. None of these new remote capabilities is deployed.

The [private notification outbox](NOTIFICATIONS.md) persists deduplicated AIO schedule, root capacity, Docker and selected systemd findings locally. Actual guest AIO/root/systemd producer validation passed on 2026-12-01; mail delivery remains untested. The separate OMV ntfy sender's actual one-shot notification was received on Android at 16:18 on 2026-12-01. The optional scheduled notification candidate reuses that sender, the existing Docker observer and the same durable outbox; no scheduler deployment or automatic incident delivery is yet verified.

The [one-time recovery approval prototype](RECOVERY-VM.md) passed real disposable Debian 13 guest recovery, nonroot denial, replay and final quiescence checks on 2026-12-01 (26eacb8, CI #170). It remains limited to a dedicated test unit; no production service recovery, standing authorization or remote approval authority. Consolidated runtime acceptance passed except mail.

## Design and acceptance

See [design rationale and incident acceptance matrix](DESIGN.md) for upstream reference patterns, runbook contracts, failure scenarios, CPU benchmarks and measurable operator benefit. Prefer deterministic recovery over inference whenever the evidence is sufficient. Prioritize persistent SnapRAID failure evidence and read-only remote diagnosis before general automation. The model must demonstrate added diagnostic value over rules-only operation before being recommended as a default. Give it freedom to select relevant registered diagnostics, but no write without a reviewed procedure and independently validated authorization. Keep administrator notifications short and actionable; retain detailed evidence locally and expose a compact structured handoff for advanced assistance.

## Implementation milestones

1. Advisory core and policy contract, adversarial response tests (this branch).
2. Read-only collectors: configured SnapRAID AIO job result and original error, array status, verified mergerfs mount identities, SMART, Docker health and systemd failure. Add Restic/Gitea adapters after backup contracts are defined. Persist incident IDs, first/last seen, bounded private evidence and diagnostic outcomes. Handle benign socket warnings separately from actual failures. Validate parser against failed and successful sync fixtures including the November 30 incident class.
3. CPU-only isolated inference service and resource preflight: check architecture, RAM headroom, CPU and model digest/license. Dedicated unprivileged service, loopback only, no GPU devices, no remote egress, hard cgroup memory/CPU limits, one inference at a time, timeout/cancellation, unloading, circuit breaker. Benchmark on CPU in isolated VM; keep deterministic fallback. Add sanitized structured evidence only after injection/redaction tests.
4. Optional notification providers: existing local MTA (OMV integration without SMTP secret duplication), authenticated ntfy, durable queue, deduplication, cooldown, recovery notification and delivery test. No approval by unauthenticated link or email reply. No secrets in notification bodies.
5. Policy and execution: read-only by default; operator-selected exact actions, targets and retry budgets. Separate privileged executor; no arbitrary shell. First prove safe failure classes, operation-appropriate non-overlap, preconditions, postchecks, audit and fail-closed recovery without redesigning existing services. Defer unsafe or uncertain operations. Require explicit approval for configuration mutations; storage integrity anomalies escalate rather than self-repair. No self-modifying policy or AI approval.
6. Optional Third-party LLM integration and setup wizard: local-only default, provider-neutral MCP tools, preview choices, opt-in client/tunnel setup, read-only diagnostic capability and revocation tests first. Link official client documentation. Add a separately reviewed approval interface; future outbound provider adapters require explicit enablement, budget where applicable, data consent and no silent fallback. Test ChatGPT (including mobile on an eligible account) as the initial reference client; test other compatible clients independently before claiming support. No assumption about subscription entitlements.
7. Relatively automatic awtserver setup: CLI and TUI, hardware compatibility, managed-file manifest upgrade compatibility, idempotent setup and rollback, explicit enable/start, uninstall that preserves operator data. Existing VM guards remain intact. Test Debian 12/13 isolated VMs, simulated disks, unprivileged execution, reboot, power loss, stale approvals, replay, hostile logs and model responses, outage, notifier failure and disk pressure before any production use.

## Storage pressure and automatic maintenance

[Storage-pressure monitoring and cleanup contract](STORAGE-PRESSURE.md) defines the next native collector and a future explicitly enrolled deterministic Docker image maintenance action. The observed November 30 root-filesystem incident recovered approximately 42 GiB with container and volume counts unchanged. This is a representative acceptance case, not authorization to deploy an automatic cleanup job. Optional OMV alerts are additional signals, never required input or execution authority. The same native monitoring and verified maintenance policy must work on vanilla Debian without OMV. Finish the interrupted-runtime deadline acceptance and runtime integration gates independently.

## Incident behavior

Known healthy: no inference. Known low-risk failure: deterministic review, later eligible for a preauthorized bounded repair only after proof. Unknown, missing mount, I/O error, unexpected file mutation, incomplete parity: preserve evidence and escalate; a connected third-party LLM client may inspect the report with operator authorization. The recent SnapRAID timestamp incident must never trigger blind touch or force sync. No model confidence can waive a policy rule.

See [agent directives](../../awtserver/AGENTS.md), [implementation gates](../IMPLEMENTATION.md), and [SnapRAID guide](../quick/snapraid.md).

## Privacy

[Privacy and data minimization](PRIVACY.md) is a mandatory design and acceptance requirement: operational diagnostics only, private contents and credentials excluded before model input or retention, local and remote models subject to the same boundary. Existing backup and application processing stays independent.
