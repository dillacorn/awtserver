# Private Forgejo CI

Optional maintainer infrastructure, not an Awtserver runtime dependency. GitHub workflow definitions were retired from the active source tree; historical definitions remain available in earlier commits. GitHub is the public distribution platform, not a second CI platform. Passing private CI does not publish commits or releases; public publication requires explicit approval.

| Legacy workflow | Native coverage |
| --- | --- |
| awtserver-cli | Full offline tests, CLI previews, Debian 13 package simulation, Debian 12 OMV guard and disposable installer lifecycle |
| debian-migration-inventory | Syntax, offline tests, help and import checks |
| docker-upgrade-recovery-tests | Bash and APT hook checks, full unit suite on Python 3.11 and 3.13, mock-only root DNS rescue tests |
| amutorrent-media | Tests, Python syntax and Compose v2 config |
| prowlarr-access | Tests, Python syntax and both Compose v2 overlays |
| transmission-music | Tests, Python syntax and Compose v2 config |
| watchtower-fork-tests | Tests, syntax, Compose v2 config and systemd calendar; live Docker and Gluetun tests deferred |
| antispam-pr-labeler | Unnecessary for trusted private contributors; no third-party labeling action |

Trusted branch pushes run full CI except for changes limited to `README.md`, `docs/forgejo-ci.md` and `docs/host-sandbox-validation.md`. Review those files with diff and link checks. Manual dispatch, mixed changes and runtime-loaded guides retain full CI. External PR events are excluded. Review the exact source SHA before merging. CI does not establish live OMV deployment or acceptance.

The two live Watchtower scripts, `tests/watchtower_fork_live.py` and `tests/watchtower_fork_gluetun_live.py`, remain intact. They need a separately approved disposable Docker-capable runner. Never expose the production Docker socket, enable privileged CI jobs on the lightweight runner, or expose production data to satisfy these tests.

## Existing maintainer environment (November 28, 2026)

OMV uses a dedicated Debian 13 QEMU/KVM guest, its own Docker engine, runner label `ci-light`, default job image `python:3.13-slim`, one concurrent job, 2 vCPUs (host CPU quota 150%), 4 GiB RAM, 30 GiB dynamic disk, and low CPU/I/O priority. Actions cache is disabled. VM storage uses the existing SnapRAID-excluded cache directory. Host unit `gitea-runner-vm.service` starts the guest; guest unit `forgejo-runner.service` starts with the guest. The host VM unit and firewall table retain their historical names. Automatic VM startup on OMV boot is not required.

If a job queues after a reboot, check host identity and unit status on the OMV host before starting the VM manually:

```sh
hostname
systemctl status gitea-runner-vm.service --no-pager
# Only on the confirmed OMV host, if the VM is needed:
systemctl start gitea-runner-vm.service
```

Dedicated `inet gitea_runner_vm` nftables rules permit public HTTP/HTTPS and private Forgejo HTTPS while blocking other tested private destinations. Host-wide firewall flushing remains a risk; additional persistence hardening is deferred. Do not execute untrusted workloads. The secondary systemd IP guard was removed during troubleshooting; its independent failure was not established.

Checkout uses the temporary job token via a short-lived askpass helper, verified HTTPS server and repository, no redirects, and exact commit SHA. The remote URL contains no token. No GitHub-hosted action or long-lived credential is required. Do not log credentials or copy runner registration files into jobs.

## Reproducing the isolation boundary

Provision a separate Debian guest with its own virtual disk and Docker engine. Do not share host directories, production disks, credentials, SSH agent sockets or the production Docker socket. Choose dedicated local VM storage outside parity-managed data. Configure the guest network and dedicated host firewall policy before registering the runner. Allow only required public HTTP/HTTPS, DNS and the intended Forgejo HTTPS endpoint; deny other private networks, host management ports and unintended IPv6 paths. Test both permitted and denied connections from the guest and an actual job container. Ensure policy is installed before guest start and verify after firewall reload or reboot; do not run jobs if isolation cannot be established. These are deployment requirements, not an automatically installed firewall.

Install a compatible runner following the [official runner documentation](https://forgejo.org/docs/v17.0/admin/actions/). Generate its configuration and register it against the verified HTTPS server with a narrowly scoped runner registration token. Keep the generated registration and configuration outside Git, readable only by the runner account. Configure label `ci-light` with `docker://python:3.13-slim`, capacity one, privileged jobs disabled, no allowed host volume mounts, and cache disabled. Guest service autostart is appropriate; host VM autostart is optional. Enable Actions only for trusted repositories. Use the manually dispatched `OMV runner smoke test` for checkout and container boundary validation, then private CI for project checks. The smoke test does not prove network isolation or firewall persistence.

Back up runner configuration and VM provisioning inputs separately from Git and the database; exclude disposable job caches and image layers. Never start two guests with the same registration. A fresh registration is preferable when rebuilding a disposable guest. No host provisioning or firewall changes are made by this repository.

## Reusable offline VM acceptance

The maintainer-only tests/vm_acceptance_launcher.py consolidates the previously operator-tested KVM/COW launch pattern for the registered notifications, agent (mail excluded) and recovery fixtures. Run a separately reviewed immutable copy on the existing confirmed OMV/KVM maintainer host; never run candidate repository code directly as host root merely because CI passed. Prepare a locally verified exact Git commit archive with prefix source/, record SHA256 and provenance, and supply its absolute path, digest, revision, independently reviewed existing backing image path, fixed fixture ID and --confirm-disposable. The launcher checks the archive bytes but does not independently authenticate the supplied revision label; the archive preparation procedure must establish that binding. It never fetches Git, accesses credentials or extracts candidate code on the host. Only the fresh unprivileged networkless QCOW2 guest runs candidate tests. Requires existing tools, 2 vCPUs/2 GiB RAM, 1 GiB host memory reserve, 3 GiB scratch reserve, bounded child/serial/time, read-only seed and backing metadata verification. All evidence retained; no automatic deletion. A success marker plus guest exit 0 and QEMU exit 0 is required. The reusable implementation is a new candidate; pure tests cover seed construction, exact markers, path/digest refusal and allowed fixture selection; no new real guest run claimed. Do not repeat already accepted fixtures solely for this tooling change.

For unattended execution, provision a separate reviewed acceptance runner rather than granting ci-light KVM, privileged containers, production host shell or shared host directories. Prefer a dedicated isolated runner with a verified offline base image, fixed launcher outside the candidate checkout, immutable input archive and bounded output. Whether nested KVM or software emulation is usable has not been established. Runner deployment, service installation, credentials, network policy, and automated result publication are separate approval gates; the current CI workflow remains unchanged. This first step eliminates hand-written launcher adaptations, not all manual intervention. No infrastructure is installed by this commit.

## Maintenance

Use Forgejo MCP to inspect exact branch and commit, run status, job conclusions and logs. Distinguish queued, failed, skipped and passed checks. Merge, release, branch deletion and host changes require separate approval.

Check disk utilization inside the guest before cleanup. Actions cache is disabled but Docker image layers may remain. Maintenance must verify guest identity, guest Docker engine and idle runner; do not remove volumes, prune the production Docker engine or perform host-wide cleanup. No automatic prune timer is installed by this repository.
