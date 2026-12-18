# Repository instructions for awtserver

Applies to this repository, including `docker/` and OMV service documentation.

## Project and operational boundaries

- This repository focuses on a Debian Stable server managed through SSH/CLI, native services, and Docker Compose. It also retains notes and scripts for the existing OMV host. The repository is **not** a complete, authoritative image of any live server.
- Before any host-specific diagnosis or suggested change, establish the **current host**, actual container names, Compose project/service names, and relevant live paths from that host. Do not infer them from old output, another server, or the example repository.
- Treat source files, example Compose configuration, active Compose files, container state, and host files as distinct. A commit to `main` does **not** prove that the running server has changed, and applying a host change is a separate authorization.
- Preserve persistent Docker volumes, databases, configuration, secrets, filesystem ownership, networking, DNS, and backup data. Never replace, prune, reset, migrate, or delete live data based only on example paths; require appropriate host evidence, safety checks, and explicit permission for destructive operations.
- `docker/pihole/` documents Pi-hole, Quad9/DNS transport, Tailscale/DNS routing, profile management (`pihm`), and optional Arachnidium integrations. Preserve live DNS availability and profile separation; never assume container, network, or configuration names without checking.
- Public command installation and updates resolve the latest stable GitHub Release (vMAJOR.MINOR.PATCH) to an exact commit, without falling back to main. Explicitly prefixed Forgejo commands resolve a published stable release of the same private repository to an exact verified commit, never falling back to GitHub. Normal commands ignore saved private credentials. Legacy installed updaters may still use main until migrated; document that distinction. Do not move or reuse release tags or assume publication deploys code.
- The `install.sh` bootstrap and command install/update/uninstall manage **only** `/opt/awtserver` and `/usr/local/bin/awtserver`. Explicit private source configuration/removal separately owns the root-only `/etc/awtserver-update-source.json`; do not collect or expose its contents. Debian 12/OMV can install this **command only**; `awtserver.apply_guard` remains a separate hard stop for service/package/cron/storage writes outside disposable Debian 13 VMs. Never treat program installation as permission to modify the NAS.
- During update/uninstall, reject modified/foreign files and symlinks in the managed program directory; do not remove arbitrary data or change service configurations. Preserve full details in `docs/awtserver-cli.md`.
- Do not commit credentials, environment secrets, Tailscale auth data, private keys, passwords, database copies, or sensitive device-specific output.

## Docker container lifecycle safety

DNS, DHCP, routing, Tailscale, storage, and other shared infrastructure are critical services. Unrelated development work must not disrupt them.

- Before restarting, recreating, updating, or modifying any Docker container, inspect its Compose configuration, network-namespace dependencies (including containers sharing a namespace via `network_mode: service:<name>`), dependent services, and current runtime state.
- Never independently recreate a container whose network namespace is shared by another container without accounting for every dependent container. Recreate the full dependent set together, or verify and repair each dependent afterward.
- Never treat a container's running or healthy status as sufficient evidence of application functionality.
- After any authorized infrastructure change, validate actual service functionality and dependent services, including resolution paths that depend on upstream components, before reporting success. Compose "Started" output and single-component probes are not runtime evidence.
- Do not restart or recreate unrelated containers as a troubleshooting shortcut.
- Preserve existing configuration, security settings, encrypted DNS, and network access.
- If validation fails, stop unrelated work and prioritize restoring the affected service. Never claim a repair is successful without runtime evidence.

## Private server data boundary

- Server maintenance authorizes only necessary operational evidence, never private content inspection. Follow [Awtserver privacy policy](docs/agent/PRIVACY.md) across repository work, host diagnostics, helper scripts, logs, models, notifications and exports. Do not read, collect, summarize, retain or transmit personal files, media contents, account data, private records or credentials. Necessary operational locations and metadata are allowed only when minimized and non-sensitive. Filter on the host before any model receives evidence; if safe projection cannot be established, refuse rather than dump raw data. Existing backup and application data processing remains unchanged.

## User-facing documentation

- Keep README files short and navigable: purpose, quick start or key facts, essential caveats, and links to deeper instructions. Do not turn a README into a debug transcript or accumulated incident log.
- **Shorten presentation, not retained context.** Never discard troubleshooting evidence, safety checks, compatibility boundaries, rollback instructions, service dependencies, or implementation decisions just to make a README smaller. Preserve substantive material in relevant reference documents and link it from the README and the context map below.
- Before modifying any service or writing advice about it, read the applicable `AGENTS.md` files and the relevant full operational references below. A short README is an index, **not** a complete source of technical context.
- When behavior, assumptions, or deployment facts change, update the detailed operational reference alongside the concise README. Mark old host observations as dated history; do not mistake them for current runtime evidence.
- Put deployment steps, safeguards, rollback procedures, and historical host evidence in purpose-specific reference files such as `OPERATIONS.md`, `SETUP.md`, and `NETWORKING.md`. Keep them complete and inspectable; do not discard critical constraints simply to reduce README length.
- Keep `AGENTS.md` for contributor/agent operational rules, not as a substitute for user-facing instructions.
- Present Debian Stable as the project's focused operating environment. Avoid claiming a validated production-ready installer where only examples or components exist.
- Historical OMV-specific scripts and docs remain constrained to their proven host. Do not retarget them to vanilla Debian by changing prose or assuming compatibility.

## Technical context map

The full operational guides remain available even when a service README is short. **Read the relevant sources before diagnosis, scripts, Compose edits, migrations, or GitHub issue work.** Existing deployment snapshots and legacy commands are not proof of present host state.

| Topic | Detailed sources |
| --- | --- |
| **awtserver quick navigation** | [Tailscale manual steps](docs/quick/remote-apps.md), [Android Auto Rules](docs/quick/android-auto.md), [Pi-hole DNS](docs/quick/dns.md), [CLI and TUI](docs/awtserver-cli.md); quick docs are human-readable summaries, not authoritative deployment configuration. Keep detailed host-specific safeguards in existing OPERATIONS/NETWORKING guides. |
| **Storage, SnapRAID and recovery prototypes** | [Storage/mergerfs guides](docs/quick/mergerfs.md), [SnapRAID AIO](docs/quick/snapraid.md), [USB restore](docs/quick/recovery-usb.md), [disk/SMTP alerts](docs/quick/alerts.md), [implementation gates](docs/IMPLEMENTATION.md). Backend modules: `awtserver/awtserver_storage.py`, `awtserver/awtserver_snapraid.py`, `awtserver/awtserver_backup.py`, `awtserver/awtserver_monitor.py`. Do not assert that previews install snapshots or activate schedules. OMV runtime data is not available without a fresh read-only probe. |
| **Awtserver Agent** | [Agent-specific directions](awtserver/AGENTS.md), [development plan](docs/agent/README.md), [design and incident acceptance](docs/agent/DESIGN.md). Read these before agent changes; no production execution authority or GPU/external account requirement. |
| **awtserver CLI prototype** | [VM-only CLI commands and restrictions](docs/awtserver-cli.md), [OMV feature map](docs/feature-map.md), [implementation and validation gates](docs/IMPLEMENTATION.md); `awtserver/awtserver.py` contains experimental package profiles and declarative job state. `awtserver/awtserver_cron.py` can synchronize only an owned `/etc/cron.d/awtserver` file on a VM under explicit guards; job enable alone does not activate cron. Production adoption, storage, network or OMV removal are not implemented. |
| **Debian build / server recovery** | [Inventory and historical transition plan](migration/debian/OPERATIONS.md), [restore requirements](migration/debian/restore-manifest.md), [Oct 20 host findings](migration/debian/host-findings-2026-10-20.md), [Oct 22 sanitized capability report](migration/debian/host-findings-2026-10-22.md), [OMV scheduled jobs and rsync audit](migration/debian/omv-schedules-2026-10-22.md), [Oct 22 read-only CLI live validation](migration/debian/omv-readonly-validation-2026-10-22.md), [unprivileged TUI + temp-write sandbox test limits](docs/host-sandbox-validation.md), [non-deployable schedule inventory](docs/examples/omv-schedules-2026-10-22.json) |
| **Docker services** | [Service index](docker/README.md), [historical Docker commands](docker/LEGACY-NOTES.md); inspect each service's Compose files and host runtime |
| **Jellyfin / mergerfs downloads** | [Downloads library and Transmission bind-mount operations](docker/jellyfin/OPERATIONS.md), [optional overlay](docker/jellyfin/compose.downloads.yml). Live 2026-10-29 host added the read-only mount to the **existing** Jellyfin override, not the overlay. Preserve the 3-file Compose order; only recreate Jellyfin and never interrupt Transmission/Gluetun for this mount. |
| **Default Transmission and Watchtower enrollment** | The existing single `transmission` remains the default. [Watchtower host-confirmed 28-target enrollment, monitoring, and rollback](docker/watchtower/OPERATIONS.md): operator ran guarded deployment 2026-10-29, installed verifier reported 28 healthy targets, other application IDs/states remained unchanged, 05:00 timer active. Next overnight 28-target cycle is unverified. The [second Transmission design](docs/optional/transmission-brother/OPERATIONS.md) is archived, **not** active or a required dependency. |
| **aMuTorrent / Prowlarr / TRAWL trial** | [Manual application setup and Cloudflare proxy tests](docker/privacy/AMUTORRENT-SETUP.md); [OMV trial observations, Gluetun/Tailscale/Pi-hole overlays, VPN evidence, security and rollback](docker/privacy/AMUTORRENT-OPERATIONS.md). As of 2026-10-29, TRAWL was migrated successfully into Compose project `privacy` and the standalone backup was verified and removed; keep its live `compose.trawl.yml` overlay in the host Compose file list. Preserve secrets, active overlay order and tested host state. |
| **Pi-hole, DNS and pihm** | [Local instructions](docker/pihole/AGENTS.md), [full operational notes](docker/pihole/OPERATIONS.md), [setup](docker/pihole/SETUP.md), [networking](docker/pihole/NETWORKING.md), [DNS recovery](docker/pihole/DNS-RECOVERY.md) |
| **Seerr / Jellyseerr** | [Migration guards, historical paths and rollback](docker/seerr/OPERATIONS.md) |
| **Forgejo** | [Deployment, network, backup and recovery boundaries](docker/forgejo/OPERATIONS.md); preserve private credentials, PostgreSQL data, Git history and Actions isolation. Verify actual service identities and host paths before any host change. |
| **Watchtower** | [Updater scope, verifier, tests and recovery limitations](docker/watchtower/OPERATIONS.md) |
| **Docker Engine APT recovery** | [APT hook, install and failure-mode details](docker/engine-upgrade-recovery/OPERATIONS.md) |
| **Tailscale certificates** | [Renewal and certificate-mount procedures](docker/tailscale-certs/OPERATIONS.md) |
| **Navidrome** | [Storage paths, access and network overlays](docker/navidrome/OPERATIONS.md) |
| **Arachnidium** | [Proxy network, profiles and CA security](docker/arachnidium/OPERATIONS.md) |

- Files under `migration/debian/` and some service references describe the **existing OMV host** for evidence/recovery. Preserve them as history and do not treat OMV-specific scripts, old repository URLs, or `/docker/...` paths as portable Debian instructions.
- Prefer the relevant service's `OPERATIONS.md` for detailed procedures and `AGENTS.md` for constraints. Do not duplicate long procedures into top-level READMEs or delete the only copy of a safeguard.
## Merge and release authorization

Operate autonomously within the user's approved scope; do not add needless approval checkpoints.

- Implementation, investigation, fixes, tests, branches, and ordinary review PRs are not implicit authorization to merge, tag, or publish.
- A clear request to merge, commit/apply directly to `main`, tag, or publish authorizes the named operation for the specified work. An approved release includes its necessary scoped merge unless the user specifies a different target or restriction; do not ask for the same approval twice.
- An authorized but **unfinished** merge/release remains authorized through related small fixes, adjustments, tests, and interruptions. If the user pauses the release to correct a defect, an unambiguous "good to go", "working, continue", "looks good", or equivalent can resume the **same previously approved** operation. A pause ("wait"/"hold off") must be respected until the user signals continuation.
- The approval is **consumed when that operation finishes**. After a release has been published, fixing another issue or hearing "perfect"/"that works" does not authorize a follow-up merge or release. A new release requires a new authorization, even for a fix to the previous one.
- Stop and clarify when authorization is genuinely unclear, explicitly withdrawn, or when the scope, release target, or version materially changes. Do not invent an approval merely because CI passed, a prior release happened, or publishing would be convenient.
- A user can expressly approve releasing without manual runtime testing. Run reasonable available static/CI checks and report what was actually validated; do not misrepresent missing runtime testing or ignore significant failing checks.
- Preparing release notes, identifying a proposed version, writing code, and opening a feature PR are not themselves publication. Creating or triggering release-publishing workflows, one-use GitHub Actions release bridges, Git tags, Releases, uploads, or other publication requires an active approval for that specific release.
- Preserve any stricter project-specific permissions for deployments, package publication, destructive changes, and external infrastructure. A GitHub Release authorization does not inherently approve deployment, package publication, or replacing production data.

Development and validation run locally or on private Forgejo. Do not create GitHub Actions workflows, automated issue bots, or GitHub-hosted release bridges. Historical workflow definitions remain available in Git history; retain validation requirements and private runner safety constraints. GitHub publication is a separate explicitly approved operation.

The cross-repository publication standard (approval model, evidence reuse, snapshot and release tracks, guarded `release-guard.sh` publication, failure handling) is `PUBLISHING.md` in the private `dillacorn/github-publisher` repository. This repository's stricter shared-infrastructure and deployment constraints remain binding.

## Validation and release readiness

- Match validation to risk: prose-only, non-runtime documentation changes get diff/link checks; code and configuration changes get relevant tests. Private development may use focused checks; mixed, uncertain or shared-infrastructure changes require broader validation before testing when concrete operational risk warrants it. Stable releases require full CI and full readiness. No private prerelease authorizes execution against a real host or bypasses VM-only/apply guards. Keep runtime-loaded guides (including `docs/quick/`) and service definitions in validation scope. Never skip required checks.
- Keep human-facing documentation, menus, help, notifications, commit messages and release notes concise. Preserve essential safeguards and detailed operational context in reference files.

- Inspect the actual modified files and validate shell/Python/Compose syntax with appropriate available tools. Do not claim a real host integration test on the basis of static repository checks.
- Routine private development changes do not require a release. Public stable command distribution uses explicit GitHub Releases. Before publication verify existing tags/versions, precisely identify what is included, validate the exact source and link installation/update documentation; only publish within the explicit approved scope.
- Keep changes to remote installation/deployment, container restarts, database writes, network/DNS reconfiguration, and host updates separate from ordinary repository edits unless expressly authorized.

## Private testing versus stable delivery

- During iterative development, run the narrowest relevant executable regressions, syntax checks, and affected artifact or checksum checks first. Avoid repeatedly dispatching full CI for each refinement or prose-only `AGENTS.md` change. Verify the exact diff and applicable documentation links.
- With explicit authorization, a testing-only fast-forward to private Forgejo main or a distinct, clearly marked immutable private prerelease may precede full release CI. Use a new candidate identifier for subsequent iterations; preserve existing tags and stable update selection. Use the supported private testing path when an updater excludes prereleases. Verify the exact commit, appropriate test-artifact checks and readback; disclose failed/unrun checks and runtime gaps. Never equate a prerelease with a stable release or deployment.
- Once the maintainer accepts the test update (or explicitly waives personal testing), run the project's required complete validation on the exact final stable candidate before release approval. Reuse exact successful evidence across fast-forwards; rerun affected checks if the candidate changes. Keep full validation mandatory for stable publication and retain all project-specific packaging, security, hardware, issue/PR and public-delivery gates. Run broader checks earlier when concrete risk requires them. Do not weaken tests, ignore known unsafe behavior, or skip an existing required artifact/safety check to speed up testing.
