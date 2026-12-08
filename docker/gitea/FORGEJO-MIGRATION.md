# Migrating from Gitea to Forgejo

Awtserver now uses Forgejo for private development and CI. The legacy Gitea templates are retained in Git history for recovery reference. This guide describes migration requirements, not a live deployment report. Retain detailed validation evidence privately.

## Goal and boundaries

Replace the private Gitea forge with a fully self-hosted, community-governed Forgejo LTS deployment through the approved staged migration, without depending on a paid forge edition or enterprise features. Preserve the current private development, CI, release and public GitHub distribution workflows. Tailscale and ChatGPT remain separately operated integrations, not dependencies of the forge itself; their own service terms and limits are outside Forgejo's control. Do not claim every Gitea enterprise feature has a Forgejo equivalent. Keep the server's existing security and isolation boundaries.

## 1. Preflight and recoverable backup

- [ ] Recheck host, exact container IDs, Compose paths, network memberships, mounts, filesystem capacity and memory. Inventory repositories, owners, private visibility, refs and Git object integrity, LFS, wikis, issues/comments, PRs/reviews, labels, milestones, release assets, packages, attachments, protections, settings, users/organizations, deploy keys, webhooks, Actions state and mirrors as applicable. Capture counts and hashes without collecting private content or credentials into chat or Git.
- [ ] Inspect existing Docker backup method, OMV scheduled jobs, root cron, systemd timers, backup destinations/retention/exclusions, SnapRAID policy, Watchtower/Diun and certificate renewal. Discover actual live definitions; do not infer them from examples.
- [ ] Prepare a consistent recoverable Gitea backup: quiesce writes for a coordinated application data backup and PostgreSQL logical dump, protect private Compose/config and Tailscale/MCP/runner identity data separately. Verify archive/dump integrity, off-host recovery and isolated restore as appropriate; never clone a running PostgreSQL data directory as a backup. Preserve original state and restore instructions. Schedule around backups and updates; do not start a migration without enough space for both stacks and recovery copies.

## 2. Independent Forgejo deployment

- [ ] Create reviewed public-safe templates and operating instructions under `docker/forgejo/` alongside Gitea; use the reviewed Forgejo image and verify the currently supported upgrade path before deployment. PostgreSQL 17 in a new project/database and separate persistent directories, proposed `/docker/forgejo`. Verify supported image/config keys and exact paths before writing. No Gitea database or volume mounted into Forgejo: the supported in-place migration boundary is Gitea 1.22.x via Forgejo 10, not Gitea 28.4.
- [ ] New Tailscale sidecar/device named forgejo, independent state, no Funnel/public ports, tailnet ACLs/grants scoped to required access. Use interactive device enrollment or a short-lived one-use auth key with the approved tag, not a broad administrative API token. Check actual MagicDNS name, Serve HTTPS, hostname, certificate and network namespace. Never copy the existing Gitea node identity or put auth keys in logs, Git, chat or shell history.
- [ ] Private repositories enforced, anonymous browsing and public registration disabled, authenticated HTTPS Git, secure cookies, SSH disabled unless separately required. Generate independent database and application secrets locally with restricted files; establish admin login and a narrowly scoped migration credential. Disable Actions and outbound webhooks/mirrors until deliberately enabled. No automatic major upgrades or database auto-updates.

## 3. Home LAN access

- [ ] Follow existing [Pi-hole operational guide](../pihole/OPERATIONS.md) and [networking guide](../pihole/NETWORKING.md). Inspect current LAN records, Nginx includes, trusted networks, certificate mounts and actual Forgejo sidecar connectivity.
- [ ] Add Forgejo's verified FQDN to existing Pi-hole local DNS without replacing unrelated entries; adapt Nginx HTTPS virtual host and certificate mounts if required by the proven LAN architecture. Preserve existing Gitea hostname and LAN/Tailscale access during coexistence. Validate candidate Nginx config, certificate chain, LAN DNS, tailnet HTTPS, authenticated clone and large push; no public backend ports or TLS bypass. Update certificate renewal only after verifying live scripts, mount paths and cron schedule.

## 4. ChatGPT MCP and API access

- [ ] Preserve the current Gitea MCP tool contract and independently inspect its local source/build, tunnel transport and required REST endpoints without displaying secrets. Prefer a separately built Forgejo-compatible adaptation using the Forgejo REST API; compare community FOSS MCP implementations if useful. Reuse generic functionality only after verifying compatibility and licensing; no ongoing dependency on Gitea server or paid connector product. Do not assume compatibility from API ancestry.
- [ ] Provision a distinct Forgejo MCP service and tunnel/connector registration as required, with a new Forgejo API token restricted to needed repositories/scopes, separate credentials and secrets mounted privately. Preserve Gitea MCP and its registration until cutover. Do not duplicate live tunnel identity, expose API keys, grant unnecessary administrator permissions or make the forge public to reach ChatGPT.
- [ ] Verify authenticated repository/tree/file reads, branches/commits/status, issues, PRs/reviews, scoped file commits, CI status/logs, merge and release/tag/assets operations on disposable private repos, respecting existing explicit merge/release permissions. Test denied access, wrong-target handling, token revocation and failure paths. Confirm the actual ChatGPT connector can discover and invoke the full required tool surface. Verify the user can also manage the forge through independent CLI/API and web UI without ChatGPT.

## 5. Migrate repositories and isolated CI

- [ ] Trial import one representative private repository through Forgejo's supported Gitea migration API/UI or reviewed export/import procedure. Check source/target branch and tag SHA equality, object integrity, release assets by hash, wiki/LFS and applicable metadata. Inventory unsupported metadata (including historical CI logs, secrets, tokens, packages, protections and identities); explicitly restore/recreate or retain offline archive and record any unavoidable loss. Never silently substitute a Git-only mirror for a full migration.
- [ ] Preserve repository names, ownership, default branches and privacy. Migrate all inventoried repositories plus any added since preflight. Use local authenticated HTTPS or an approved private route; do not weaken SSRF protection globally or expose migration tokens. Keep the source authoritative until final write freeze and delta reconciliation.
- [ ] Reuse the isolated Debian CI VM if resource and network isolation tests pass. Install a compatible Forgejo Runner with fresh registration and separate config/state; preserve current Gitea runner until acceptance. Follow [existing CI isolation requirements](../../docs/forgejo-ci.md): capacity one, ci-light label, unprivileged jobs, no host mounts or production Docker socket, no production data, restricted private connectivity, approved public dependency access. Ensure simultaneous jobs cannot overcommit the VM; verify firewall rules and persistence, including denied destinations and job-container isolation.
- [ ] Inspect workflow discovery (.gitea/workflows versus .forgejo/workflows), token context, permissions, checkout, triggers, runner labels, action URLs and release tooling against actual selected versions. Make minimum changes, preserve exact SHA checks and no GitHub-hosted CI. Run smoke test plus existing relevant test suites, including awtserver, awtarchy and WGDot. Check other repositories' workflows before enabling. Recreate required CI secrets/variables locally; verify not copied into logs or Git.

## 6. Integrate with existing maintenance

- [ ] Extend current Docker backup and restore method to include Forgejo data, database, config, sidecar identity/certificates, MCP credentials/config and runner registration/provisioning inputs; exclude disposable caches only according to verified policy. Keep existing schedules, destinations and retention, and verify new backup completion and restore, not just job configuration. Do not delete Gitea backup archives at cutover.
- [ ] Inspect and update actual OMV cron/scheduled jobs, systemd units/timers, certificate renewals, Docker cleanup, monitoring/agent, Watchtower/Diun allowlists, verifier and Dockge/launcher links as applicable. Preserve unrelated jobs, maintenance times and exclusions. Use a reviewed LTS patch policy; keep database and MCP out of automatic updates by default. Update [Watchtower operations](../watchtower/OPERATIONS.md) and [certificate operations](../tailscale-certs/OPERATIONS.md) as relevant. Confirm next real scheduled job results.
- [ ] Inventory all Gitea-specific repository references and installed private-source configuration in awtserver, awtarchy, win-glaze-dots and other tools (CLI commands, release resolvers, credentials, docs, tests, CI paths, remote URLs, mirror/publish scripts). Keep legacy commands working during transition where required; provide explicit Forgejo source configuration and verified stable release resolution, no silent GitHub fallback and no secret exposure. Switch active private development to Forgejo, retain independent public GitHub publishing only under existing authorization. Update generic public-facing templates and instructions without publishing private server details. Review each affected repository's AGENTS.md and release rules.

## 7. Cutover and retirement

- [ ] Recheck backups and freeze Gitea writes for final reconciliation. Verify all repos, refs, release assets and metadata against the frozen source; verify protected settings, private access, MCP write parity, CI, local/remote HTTPS, private update commands, monitoring and scheduled backup/restore evidence.
- [ ] Switch all active clients, Git remotes, private source configurations, CI, MCP, Pi-hole/Nginx, renewals, maintenance and operational docs to Forgejo. Check remaining references are only intentional history/rollback instructions. Observe successful normal usage and scheduled maintenance. If validation fails, keep or return to Gitea; reconcile any Forgejo-only writes before reopening Gitea to avoid divergent history.
- [ ] After acceptance, stop Gitea app/runner/MCP/sidecar and database in controlled order, preserving their state and verified backup for rollback. Retire unused Gitea credentials, tunnel registration, device identity, DNS, proxy, firewall rules, cron and maintenance targets only after confirming no remaining consumers and obtaining required explicit approval. Permanent deletion of data, backups or infrastructure is a separate explicit decision. Retain a recovery record. No ongoing Gitea dependency after retirement.

## References

- [Forgejo migration compatibility](https://forgejo.org/docs/v15.0/admin/upgrade/from-gitea/)
- [Forgejo 15 administrator guide](https://forgejo.org/docs/v15.0/admin/)
- [Forgejo release support table](https://forgejo.org/2026-10-release-v17-0/)
- [Tailscale device auth keys](https://tailscale.com/docs/features/access-control/auth-keys)
- [Existing Gitea operations](OPERATIONS.md), [MCP maintenance](../forgejo/MCP.md), [CI](../../docs/forgejo-ci.md).

All unchecked items remain unverified or unimplemented. Do not treat a documented plan, repository commit or passing static check as a production migration.
