# Optional Forgejo MCP maintenance

The MCP server and its tunnel are independently installed and configured by the operator. Awtserver does not install them, require an OpenAI account, register a tunnel, rotate credentials, change access mode, publish ports, restart services or enable Watchtower enrollment. Keep the tunnel configuration, registration identity and credential files private, with restrictive permissions; preserve existing image pins and intentionally stopped state. Use the provider's installation instructions for a new tunnel.

## Read-only maintenance

Run from the source checkout on the verified Docker host:

```sh
python3 docker/forgejo/mcp_status.py
```

The helper identifies services by Compose project/service labels, including stopped containers. If Forgejo is absent or stopped, it skips MCP. If MCP is absent or stopped, it also skips without changes. For a customized deployment specify the verified labels explicitly:

```sh
python3 docker/forgejo/mcp_status.py --forgejo-project example-git --forgejo-service app --mcp-project example-mcp --mcp-service connector
```

It rejects ambiguous or mismatched identities, reports Docker health and warns on published ports or host networking for running MCP. It does not inspect environment variables, read tokens or print raw Docker output. A healthy Docker container is not proof of tunnel reachability or correct tool permissions; verify those separately through the authorized connector. This is an explicit status/maintenance check, not an updater. Do not add MCP to automatic updates by default.

Back up private tunnel configuration and credential material separately with restricted access and encryption; never commit them. Restoring an existing tunnel identity requires coordination so that duplicate instances do not run concurrently.
