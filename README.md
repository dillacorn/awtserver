# `awtserver`

**Debian Stable server setup and management, focused on SSH and the command line.**

awtserver collects reusable scripts, Docker Compose configurations, and maintenance guides for a headless home server. It uses standard Debian tools rather than a custom distribution or required control panel.

## Components

| Area | Tools |
| --- | --- |
| **Storage** | ext4, [SnapRAID](https://www.snapraid.it/), [mergerfs](https://github.com/trapexit/mergerfs) |
| **Containers** | Docker Engine, Docker Compose, optional Dockge |
| **Networking** | Tailscale, Pi-hole, encrypted upstream DNS, Gluetun |
| **Security** | SSH, Fail2ban, firewall |
| **Maintenance** | SMART, UPS shutdown, backups, scheduled updates and alerts |

## Install and update

- [INSTALL.md](INSTALL.md) — supported systems, command installation and Agent availability.
- [UPDATE.md](UPDATE.md) — command updates, verification and preservation of existing services.
- [Releases](https://github.com/dillacorn/awtserver/releases) — published versions when available.

Run `awtserver` for the terminal UI. Installing the command does not install Docker, replace OMV, or enable monitoring. See [CLI safety boundaries](docs/awtserver-cli.md) for details.

Quick guides: [per-app Tailscale](docs/quick/remote-apps.md) · [Android Auto Rules](docs/quick/android-auto.md) · [implementation progress](docs/IMPLEMENTATION.md).

## Documentation

- [Docker services](docker/README.md) — container configurations and service guides
- [Pi-hole](docker/pihole/README.md) — DNS, blocking profiles and `pihm`
- [Forgejo](docker/forgejo/README.md) — private Git hosting and recovery
- [Watchtower](docker/watchtower/README.md) — selected container updates and verification
- [Seerr](docker/seerr/README.md) — media requests
- [Server inventory and recovery](migration/debian/README.md) — host rebuild safeguards and service checklist

- [Private Forgejo CI](docs/forgejo-ci.md) — optional maintainer runner and validation coverage
- [Awtserver Agent](docs/agent/README.md) — optional Docker/resource monitoring, ntfy alerts and read-only remote diagnostics

## Principles

- **CLI-first:** Debian, systemd and plain configuration files stay in control.
- **Modular:** Use the services and scripts you need; there is no all-in-one installer.
- **Data-safe:** Verify mounts, volumes, parity, backups and recovery before making changes.

## License

Code and configuration: [MIT License](LICENSE). Third-party projects keep their own licenses.

## Donate

Built and maintained out of passion. Always FOSS.

[Donate via PayPal](https://www.paypal.com/donate/?business=XSNV4QP8JFY9Y&no_recurring=0&item_name=Built+and+maintained+out+of+passion.+Always+FOSS.+Donations+appreciated.+%28smtty%2C+MicLockTray%2C+awtarchy%29&currency_code=USD)
