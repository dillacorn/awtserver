# Forgejo

Private Git hosting on Debian with PostgreSQL and per-app Tailscale HTTPS, optionally available on the LAN through Pi-hole/Nginx.

- HTTPS-only Git; registration, anonymous browsing and public repositories disabled.
- Persistent application data, database, configuration and Tailscale identity.
- Actions disabled by default; enable only for trusted repositories with isolated runners.
- Deliberate upgrades; Forgejo, PostgreSQL and its sidecar excluded from Watchtower in the example.

[Setup, maintenance and recovery](OPERATIONS.md) · [Optional MCP](MCP.md) · [Migration history](../gitea/FORGEJO-MIGRATION.md)
