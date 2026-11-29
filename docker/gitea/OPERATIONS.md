# Gitea operations

## Deployment model

The November 28, 2026 OMV installation was operator-validated with Gitea 28.4.0, PostgreSQL 17, a Tailscale sidecar, optional LAN HTTPS, and a private repository account. All 17 recovered repositories were independently checked against their downloaded Git branches and tags. This is historical deployment evidence, not proof of current host state. The examples here deliberately use placeholder hostnames, separate private settings, and an optional LAN overlay rather than copying the live server configuration. New installations default to Actions disabled; the recorded installation enabled Actions globally but disabled them on imported repositories.

| Service | Container | Persistent path under project directory |
| --- | --- | --- |
| Gitea | `gitea` | `data/` |
| PostgreSQL | `gitea-postgres` | `postgres/` |
| Tailscale | `tailscale-gitea` | `ts/state/`, `config/serve.json` |

Gitea shares the sidecar's network namespace, listening on HTTP port 3000. PostgreSQL is reached through the private project network (`postgres:5432`). No host ports are published by this stack. Tailscale Serve terminates HTTPS; Funnel is disabled. LAN routing is optional and does not replace tailnet ACLs. On a shared Docker network, backend HTTP is reachable from other attached containers; attach only trusted services. The LAN proxy also needs its own access controls appropriate to the LAN. SSH Git access is disabled in Gitea; use authenticated HTTPS, not the internal container SSH service.

## New installation only

Use a new root-private project directory (the recorded OMV deployment uses `/docker/gitea`). Check that the directory and three container names are unused before proceeding. Do not copy examples over an existing stack, use `down -v`, or recursively change existing ownership. Read the image versions in `compose.yml` and review compatibility before upgrading. The Gitea 28.4 and PostgreSQL 17 image selections reproduce the recorded deployment, not a latest-version recommendation.

Copy `compose.yml`, `config/serve.json`, `.env.example` and optionally `compose.local-webapps.yml` from this directory to the new project. Create a mode-0600 `.env` from the example; set the actual MagicDNS hostname, UID/GID and timezone. Generate a unique database password with `openssl rand -hex 32`. Use `gitea generate secret SECRET_KEY` and `gitea generate secret INTERNAL_TOKEN` in the selected Gitea image to generate the other required secrets. Do not put any generated values in shell history, Git, logs or support output. Create the writable `data` directory with ownership matching the configured UID/GID (default 1000:1000), plus private `postgres`, `ts/state` directories. Let the PostgreSQL entrypoint initialize its own ownership. Ensure inherited ACLs do not grant unwanted access. Keep `.env` and all state outside the source checkout.

From the new project directory, validate `docker compose config --quiet` and start only PostgreSQL and the sidecar with `docker compose up -d postgres tailscale`. Authenticate the sidecar using the standard interactive Tailscale login (`docker exec -it tailscale-gitea tailscale up --hostname=gitea --accept-dns=false`); do not store a reusable auth key in Compose. Verify its actual DNS name with `tailscale status --self --json` inside that container and check `tailscale serve status`. If the actual hostname differs, stop and reconcile the configured Gitea domain before use. Once the sidecar is authenticated and stable, start the application with `docker compose up -d gitea` using the same active file list. Verify the application health before creating an account. Create the first administrator locally with `docker exec --user git -it gitea gitea admin user create --admin --username YOUR_ADMIN --email YOUR_EMAIL --random-password --must-change-password`; treat the printed temporary password as private. Log in and change it. If a command differs in the selected Gitea version, consult that image's `gitea admin user create --help` rather than guessing.

## Optional LAN HTTPS

Use `compose.local-webapps.yml` with the base Compose file to attach the sidecar to the existing `local-webapps` network. Inspect the network before use; create it only if this is a new deployment and the network is absent. Export the certificate and key into the sidecar's mounted state directory using `tailscale cert --cert-file /var/lib/tailscale/certs/YOUR_FQDN.crt --key-file /var/lib/tailscale/certs/YOUR_FQDN.key YOUR_FQDN` inside the sidecar after creating that directory. Replace `YOUR_FQDN` with its verified MagicDNS name. Keep the key private.

Follow the existing [Pi-hole setup](../pihole/SETUP.md) and [networking reference](../pihole/NETWORKING.md). Add the actual LAN IPv4 address and Gitea FQDN to the live `FTLCONF_dns_hosts` multiline value, without removing existing records. Mount the project's `ts/state/certs` directory read-only at `/etc/nginx/gitea-certs` in the existing Nginx service. Adapt `nginx.conf.example` by replacing the example hostname and install it only in the configured Nginx include directory. It routes to `tailscale-gitea:3000` using the existing Docker resolver pattern. The example is not an active Pi-hole configuration or a mandatory certificate mount. Existing Nginx configuration must supply a working Docker DNS resolver.

Before changing a running host, inspect the actual Compose labels and complete active file lists (including overlays), back up the affected private files and validate the candidate configuration. Preserve the DNS guard and all existing Pi-hole bindings; validate Nginx configuration with `nginx -t` in the intended container. Apply only the necessary services and independently test LAN DNS, certificate verification and HTTPS; see [DNS recovery](../pihole/DNS-RECOVERY.md). Do not run a blanket stack recreation.

## Read-only verification and recovery boundaries

From the actual project directory, inspect `docker compose ps`, `docker inspect` (select only nonsecret fields), and `docker exec gitea-postgres pg_isready -U gitea -d gitea`. Use the actual domain in `curl --fail --silent --show-error https://YOUR_FQDN/api/healthz`. Test authenticated Git clone and a small push on a disposable private test repository, not on production branches. A running container and a healthy database do not prove HTTPS Git push works for large packs.

After a sidecar replacement, compare Gitea's `HostConfig.NetworkMode` with the current `tailscale-gitea` container ID. Compose's `depends_on.restart: true` applies to Compose-managed dependency operations, not every third-party update. If the application retains a stale namespace, inspect the original Compose files and recreate only Gitea with those same files and `--no-deps --force-recreate` after separate approval; never recreate PostgreSQL to fix this. Verify HTTPS and Git again. The generic [Docker Engine recovery](../engine-upgrade-recovery/OPERATIONS.md) does not repair stale namespaces.

In the recorded installation, large HTTPS pushes failed through the Tailscale/LAN proxy paths, while host Git in the Gitea network namespace via loopback succeeded. The later small HTTPS clone succeeded. Large end-to-end HTTPS pushes remain unverified. Keep authentication and private network access in place while diagnosing transport; do not weaken TLS or publish the backend port as a workaround.

## Scheduled maintenance

For the documented 28-target OMV Watchtower fleet only, adding both `gitea` and `tailscale-gitea` produces the approved 30-target policy. Never enroll `gitea-postgres` in unattended updates. Keep the private Compose positional allowlist and `targets.json` identical in order and update the independent verifier together, after backing up those files. Preserve the current schedule and other targets. See [Watchtower operations](../watchtower/OPERATIONS.md). The repository verifier checks the app/sidecar namespace and database health for this policy; it does not prove application HTTPS or repair an outage. Overnight update behavior is not yet validated.

For exported LAN certificates, review the Gitea entry in [renew.sh](../tailscale-certs/renew.sh) against the active sidecar/state mount before deploying it. Tailscale Serve manages its own HTTPS certificate separately. The existing renewal script can restart matching Nginx containers after renewal; review that behavior before enabling or applying. Check expiry and the actually served certificate after renewal; do not assume the scheduled job has run successfully.

## Backup and restore requirements (not yet automated)

Git bundles preserve Git objects and refs but are not a complete Gitea backup. Protect the application `data/` tree (including repositories, LFS/attachments, app.ini and secrets), the PostgreSQL database, private `.env` and Compose/config files, and the Tailscale state/certificates. Preserve permissions and ACLs. Store encrypted copies off the server and restrict backup access to authorized operators. Never commit these files or database dumps. If keeping an independent Tailscale identity backup, never run a restored copy concurrently with the original identity.

A consistent backup requires quiescing application writes, then a PostgreSQL logical dump using the running database's matching tools plus the app data/config backup, or a coordinated cold backup with both application and database stopped. Do not copy the active PostgreSQL data directory and treat it as a verified backup. Schedule outside Watchtower updates and confirm the backup captures repository metadata as well as Git history. A physical PostgreSQL backup requires compatible versions and a consistent snapshot. Before enabling automated retention, test restoring to an isolated disposable instance with a different hostname/identity and no runners or outbound webhooks. Verify login, issues, releases, LFS if used, repository counts, `git fsck` and authenticated clone. Keep the original system intact until the restore is proven. Existing OMV backup coverage, restore success and an off-server schedule have not yet been confirmed.

## Development boundary

This service guide and example are separate from the `awtserver` command installer. Existing GitHub-based program update URLs are not migrated by adding Gitea support. A private Git source/update mechanism, MCP access and runner setup are separate changes. Repository edits do not deploy or restart host services.

## Optional independently installed MCP tunnel

MCP is not an Awtserver dependency and is not installed by this stack. Maintain any existing tunnel separately using the [read-only MCP inspection guide](MCP.md). Never copy private tunnel identifiers, tokens, configuration or registration files into Git or job containers.
