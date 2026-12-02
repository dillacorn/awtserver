# Offline observation prototype

Use from a source checkout as an ordinary user. Do not run production SnapRAID commands merely to construct a fixture. The following input is **synthetic**, not evidence of a live backup:

```sh
python3 awtserver/awtserver_agent_incidents.py inspect-run <<'JSON'
{
  "run_id": "example-01",
  "target": "example-array",
  "finished_at": 1000,
  "status_at": 1002,
  "sync_exit": 1,
  "status_exit": 0,
  "sync_output": "WARNING! Unexpected data modification of a file without parity!\n2 file errors\n",
  "status_output": "No sync is in progress.\nNo error detected.\n",
  "capture_complete": true,
  "mounts_verified": true
}
JSON
```

Expected result: review_required, with unexpected_file_change, sync_failed, reported_errors, missing_sync_success_marker and warning_or_error_requires_review. No operation authorized, no raw output emitted. Exit 0 means evaluation succeeded, not that the job succeeded.

Fields are strictly checked; timestamps are UTC epoch seconds, status must follow completion within five minutes for the initial conservative fixture policy. The final real collector must establish target identity, source provenance, native process exit codes, complete output boundaries, actual mount identity, and absence of interfering jobs. A caller-provided boolean is not evidence of those facts. The parser is deliberately narrow: exact success markers and known failure patterns, not comprehensive version-independent parsing. Status can be clean despite a prior file error. All explicit WARNING!/ERROR! lines require review for now; known harmless warnings need real fixtures before suppression. No actual AIO integration or automatic capture exists.

For an explicitly supplied reviewed capture file, use an already-created, caller-owned mode 0700 canonical directory and:

```sh
python3 awtserver/awtserver_agent_incidents.py record-run --state-dir /absolute/private/directory < reviewed-capture.json
```

No root. The module writes only its private SQLite ledger there, with restricted file permissions and bounded size (16 MiB database page budget, 256 KiB encoded capture maximum). Use a dedicated directory on local storage. Never feed secrets, credentials or unreviewed raw logs to this prototype. There is no automatic retention or export; full ledger, corruption or other write failure must be surfaced, not silently discarded. The first capture for a target/run ID is preserved, identical submissions deduplicate, conflicting submissions fail. A later success is a separate observation, not automatic incident closure. The database is not an authenticated audit trail or approval store. Production state ownership, recovery, retention, incident correlation and sanitized retrieval remain future work.

Schedule-window example, also synthetic:

```sh
python3 awtserver/awtserver_agent_incidents.py schedule --now 120 --due 100 --deadline 120 --active no
```

Expected state: overdue_no_verified_success. A verified success can be provided with --last-verified-success; a running job past the deadline is overdue_running, not permission to stop it. This compares supplied timestamps only; a future trusted collector must derive the actual schedule window and grace period, distinguish maintenance and intentional stops, and verify the last success. Missing logs alone do not establish a failure or a healthy system.

## AIO v3.4 reported events

A second read-only entry point accepts a bounded, reviewed AIO log excerpt on stdin:

```sh
python3 awtserver/awtserver_agent_incidents.py inspect-aio-log < reviewed-aio-excerpt.log
```

Sanitized fixtures reflect the observed sequence in a Debian 12/OMV AIO v3.4 installation: a reported DIFF + SYNC + SCRUB completion, a subsequent SYNC Job finished event followed by missing-success-marker and severe-warning messages, then a next-run previous-sync abort. SYNC Job finished and SCRUB Job started are not success markers. A clean later native status must not erase these historical scheduled failures.

The parser returns the latest recognized event, last reported completion, last reported failure, last unclassified warning and partial-line/invalid-date indicators. These are log claims in physical line order, not verified run outcomes, fresh status, or permission to act. Wall-clock timestamps have no zone offset and cannot establish a schedule deadline. Unrecognized WARN/ERROR messages remain reviewable, incomplete final lines are not interpreted, and raw messages are not exported. Native exit capture, rotated-log history, automatic warning suppression and scheduled monitoring are not implemented.

The initial live compatibility probe established Python 3.11, SQLite 3.40 and systemd 252 compatibility candidates, available CPU/RAM headroom at one sample, and a local sendmail executable. Full swap allocation was observed; active swap pressure, actual CPU inference performance, MTA delivery and storage identity enrollment remain unverified. Do not store host-specific mount IDs, IP addresses, private paths or logs in the repository.

## One-shot live log observation

On a host using the verified conventional AIO log location, run as an ordinary unprivileged account from a source checkout:

```sh
python3 awtserver/awtserver_agent_incidents.py observe-aio
```

This command reads only /var/log/snapraid.log. It rejects root execution, symlinked paths, nonregular files, unsafe ownership/permissions and a changed or replaced file during the bounded read. It reads at most 256 KiB of the current file and discards the first possibly partial line if the tail is limited. It reports coverage, source modification time and structured events only; it cannot verify current protection, schedule completeness, native exit status or recoverability. An unavailable/invalid observation returns nonzero; absence of a reported error is not a health verdict. No raw output is exported and no persistent state, service or permission is changed. A rotated file may omit earlier incidents; do not infer that they resolved. Continuous scheduling, log rotation reconciliation, run provenance and original output preservation remain future work.

Dated validation (2026-11-30): previous revision bce7aff passed all three private CI jobs and 26/26 tests on an actual Debian 12/OMV host as nobody. Operator-piped live AIO excerpt correctly identified the last reported completion and subsequent prior-sync abort, with no authorization or native/live verification claimed. The existing AIO log was root-owned mode 0644. A subsequent short vmstat sample showed no active swap-in/out despite allocated swap; this does not establish inference resource usage. Later revision 4427ad1 passed all three private CI jobs and 39/39 unprivileged tests on the actual Debian 12/OMV host. Systemd unit syntax verified; two transient sandboxed executions against the live AIO log both succeeded. First stored the observation, second deduplicated; historical failure retained, execution and incident closure denied. Private SQLite file mode 0600, 12 KiB. Permanent account, timer, effective isolation and reboot lifecycle are not yet validated.

## Persist sanitized live AIO observations

```sh
python3 awtserver/awtserver_agent_incidents.py record-aio --state-dir /absolute/private/directory
```

The directory must already exist, be owned by the unprivileged caller and have mode 0700. This uses the existing bounded SQLite ledger with a reserved internal source identity, without changing its schema or native run-capture records. Distinct structured event summaries are retained; identical semantic observations deduplicate even if log size/mtime changes. No raw AIO text is stored in this path. Current reported state can be review_required, completion_reported_only, inconclusive or source_unavailable. Unavailable sources produce a recorded observation and nonzero exit status. Historical reported failures remain discoverable even after log replacement, missing source or later completion; historical_failure_recorded does not mean the current run failed. No automatic incident closure is supported. This is a one-shot command, not a scheduled monitor, authenticated audit trail, or notification delivery mechanism. Original native failure-output preservation, schedule identity and incident correlation remain outstanding.

## Scheduled monitor pilot (not installed)

The poll-aio subcommand records the same sanitized observation and emits one compact JSON heartbeat with observed_at_epoch and monitor_mode=observation_only. A reported SnapRAID failure is a successful observation, not a failed monitoring process. Unavailable evidence returns nonzero after recording the degraded observation; ledger errors also return nonzero. Repeated identical observations do not grow the database, but each poll produces a journal heartbeat. The journal is not a guaranteed durable heartbeat store; its retention depends on the host. No proof of current protection or automatic incident closure.

The reviewed unit templates in [systemd/](systemd/) are for a separate pilot, not part of the managed installer. Intended files: root-owned immutable-to-agent Python module in /opt/awtserver-agent, a dedicated nonlogin unprivileged awtserver-agent account with no supplemental privileged groups, a caller-owned mode 0700 /var/lib/awtserver-agent, and unique monitor service/timer names. Existing paths/accounts/units must be checked before any provisioning; do not reuse or overwrite them blindly. Templates deliberately do not create accounts, recursively change ownership, or install themselves. No existing AIO, OMV, Docker or backup schedule is changed.

The five-minute timer starts only the read-only observer. The service has no capabilities, private network, restricted address families, protected devices/home/system, inaccessible conventional Docker/containerd sockets, 20-second timeout, 128 MiB memory limit, 25% of one CPU core quota, eight-task limit, and explicit writable private ledger directory. These are proposed sandbox settings, not yet verified effective on the target. No model, notification or recovery operation is invoked.

Acceptance: validate unit syntax in private CI; then isolated transient one-shot execution under equivalent limits, repeated polls with the same ledger, expected historical failure and current log-only status, missing-source behavior, no permissions/configuration changed, service/timer lifecycle on a disposable VM. Production enablement is separate and explicit. Poll timing is not the actual backup schedule; verified overdue-job detection still needs an enrolled schedule and trustworthy run provenance.

See [VM-only pilot lifecycle](PILOT.md) for explicit guarded installation and activation; production installation remains blocked.

The offline examples are independent of Ollama, MCP, network and production host configuration.

## Optional advisory daily completion window

The development branch adds observe_aio_schedule through the no-argument read-only MCP and CLI interface. An operator may separately provision the canonical root-controlled /etc/awtserver-agent/aio-schedule-observation.json file (same strict regular-file reader as native status; no group/other writes). Example only:

```json
{"schema_version":1,"timezone":"America/New_York","daily_time":"01:30","grace_seconds":10800}
```

Verify the actual daily schedule and the AIO log timezone first; this does not discover or change cron/OMV. A single daily time and 60-second to 20-hour elapsed grace are supported; other schedules are not inferred. The latest due window is calculated from the declared IANA zone, including DST offsets; ambiguous or nonexistent scheduled/log wall times, future timestamps, inconsistent event ordering and changed selection are refused. Uses the existing bounded sanitized log summary, never starts a backup, reads raw archives or accesses the private ledger. Missing configuration disables the capability. A completion reported after due is only a reported completion, not proof it belongs to that scheduled run or completed before the deadline; late completion does not erase prior incidents. A terminal failure or subsequent warning in the window requires review, incomplete evidence stays inconclusive, and a deadline without a reported completion requires investigation, not a claim the job failed or is not running. Log truncation/rotation can hide events; absence of evidence is not proof of failure. Only the latest window is assessed, not missed-window history. Native exit evidence, job activity, schedule identity, mount identity and recoverability remain unverified. The tool is advisory and does not notify or authorize actions. No production config or schedule change; actual host enrollment and runtime acceptance remain outstanding.

See [private notification outbox](NOTIFICATIONS.md) for optional local polling and persistent deduplication of advisory schedule findings. No changes to the existing AIO monitor or job are required; delivery is not implemented.
