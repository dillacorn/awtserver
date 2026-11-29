# Gitea

Private Git hosting with PostgreSQL and per-app Tailscale HTTPS, optionally available on the LAN through Pi-hole/Nginx.

- Git operations over HTTPS; public registration, anonymous browsing and public repositories are disabled.
- Repositories, application configuration, database and Tailscale identity are persistent.
- Actions are disabled by default for new installations. Enable only after reviewing workflows and runner isolation.
- PostgreSQL is excluded from unattended Watchtower updates.

[Setup, networking, maintenance and recovery](OPERATIONS.md)

[Optional MCP maintenance](MCP.md) · [Isolated Actions runner](../../docs/gitea-ci.md)
