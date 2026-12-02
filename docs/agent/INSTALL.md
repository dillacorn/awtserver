# Install Awtserver Agent

The Agent is optional. It monitors resources, root disk capacity and selected Docker applications, and sends alerts through your existing private ntfy server. It does not repair applications, change backups or replace OMV's email notifications.

Requirements: Debian 12 x86_64 OpenMediaVault, Docker with at least one running application, an existing privately accessible HTTPS ntfy server, and the installed awtserver command.

## Setup

Run:

```bash
sudo awtserver
```

Select **Awtserver Agent > Install**. Follow the prompts to review the running containers and enter the ntfy hostname, topic and publish token. A token is not required for an independently verified private Tailscale Serve endpoint. Never enter credentials into Git or chat.

Install leaves monitoring disabled. Select **Enable** to start it.

The equivalent commands are:

```bash
sudo awtserver agent install
sudo awtserver agent enable
```

Existing installations are verified and adopted without replacing their enrollment or history. The optional read-only MCP tunnel must be enrolled separately; monitoring works without ChatGPT or a local model. See [remote access](TUNNEL.md).

## Manage

```bash
awtserver agent status
sudo awtserver agent disable
sudo awtserver agent uninstall
```

The same actions are available in the TUI. Disable stops Agent monitoring and existing Agent remote access. Uninstall removes the verified monitoring programs and timers; private history, settings, dedicated accounts and optional connector enrollment/program files are retained. Install can restore the retained core; enable starts it again.

For automation, `awtserver agent status --json` reports detailed observations. The MCP service's local status does not prove a remote client is connected.

The existing monitoring core and phone delivery have production evidence. The simplified fresh setup and combined lifecycle are release-candidate changes awaiting runtime acceptance.
