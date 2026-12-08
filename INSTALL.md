# Installing awtserver

awtserver is a set of Debian server administration tools and documentation, not a distribution, unattended server installer, or replacement for OpenMediaVault (OMV).

## Requirements

- An existing Debian 12 or 13 installation, including Debian-based OMV.
- Python 3, curl, and root privileges for the system-wide command installation.
- HTTPS access to the public GitHub repository, or Git and HTTPS access to an explicitly configured private Forgejo repository.

The command installer manages only `/opt/awtserver` and `/usr/local/bin/awtserver`. It does not install packages, configure disks, change jobs or networking, modify Docker applications, or start monitoring services. Existing OMV email alerts remain independent.

## Install the command

The bootstrap resolves the latest stable [GitHub Release](https://github.com/dillacorn/awtserver/releases), validates its version tag and pins all downloaded program files to the exact commit. Review the [bootstrap](https://github.com/dillacorn/awtserver/blob/main/install.sh) before running it. The first stable release must exist; the installer refuses if no suitable release is available:

```bash
curl -fsSL https://raw.githubusercontent.com/dillacorn/awtserver/main/install.sh | sudo bash
```

If awtserver is already installed, follow [UPDATE.md](UPDATE.md) instead. The installer refuses unknown existing paths or modifications rather than overwriting them.

### Optional private installation

From a trusted local checkout of a release supporting Forgejo updates, configure private source credentials and install the latest compatible published Forgejo release:

```bash
sudo ./awtserver/awtserver source forgejo https://forgejo.example.net YOUR_FORGEJO_USERNAME
sudo ./awtserver/awtserver forgejo install
```

Git is required. The token is entered interactively and stored root-only outside the command installation. Use `forgejo update` instead when the command already exists. See [UPDATE.md](UPDATE.md) for source selection and credential removal. Ordinary installation and update commands remain GitHub-based.

## Verify and start

```bash
awtserver version
awtserver doctor
awtserver agent status
awtserver
```

The terminal UI provides read-only diagnostics, documentation and guarded lifecycle previews. General host mutations remain restricted to designated disposable Debian 13 VM experiments. No automatic repairs or unrestricted remote shell are available.

## Optional Awtserver Agent

On Debian 12 x86_64 OpenMediaVault, run `sudo awtserver` and select **Awtserver Agent > Install**. Setup guides you through Docker selection and private ntfy enrollment. Select **Enable** afterward to start monitoring.

See the [Agent setup guide](docs/agent/INSTALL.md). The optional read-only MCP connection is separately enrolled. No local LLM is required. The existing deployed monitoring core is production verified; the simplified setup is a release candidate.

## Remove the command

```bash
sudo awtserver uninstall
```

This removes only the verified CLI program files. Separately installed Agent services and retained state are not removed by command uninstall. Consult the Agent lifecycle documentation before disabling or removing any existing Agent components.
