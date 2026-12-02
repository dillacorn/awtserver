# Updating awtserver

## Command updates

The updater resolves the latest stable GitHub Release tag to an exact commit, downloads the allowlisted source files and checks the installed manifest before replacing its own code. It does not update Debian packages, Docker images, OMV configuration, service units, Agent runtime code, credentials or stored history.

```bash
awtserver version
sudo awtserver update
awtserver version
awtserver agent status
```

There are no unattended command updates. The installer accepts verified older command-package formats and refuses modified or foreign files.

### Optional private Gitea releases

Normal `sudo awtserver update` always uses GitHub, even with saved Gitea credentials. For private releases of the same project, configure the HTTPS origin and a narrowly scoped read-only Gitea repository token once:

```bash
sudo awtserver source gitea https://gitea.example.net YOUR_GITEA_USERNAME
sudo awtserver source status
sudo awtserver gitea update
```

The token is prompted for without echo and stored locally in the root-owned 0600 file `/etc/awtserver-update-source.json`, outside the managed command directory. Never pass tokens on the command line, commit that file, or share it with diagnostic tools. Git must already be installed for private updates. Credentials are sent only to the configured HTTPS origin, redirects are refused, and GitHub is never used as a fallback. The latest published stable Gitea release is resolved to a verified Git commit, including annotated tags. Private updates refuse releases that predate explicit Gitea support.

To remove the saved credentials, run `sudo awtserver source github`. This does not change the installed revision. Command uninstall leaves the separately configured credentials alone.

For an older installed command without the Gitea prefix, obtain a trusted local checkout of a release that supports it. From that checkout, run:

```bash
sudo ./awtserver/awtserver source gitea https://gitea.example.net YOUR_GITEA_USERNAME
sudo ./awtserver/awtserver gitea update
```

The private repository must already have a published stable release with this support. No moving-branch fallback or manual manifest bypass is used.

### Older command installations

For installations using the former main-based updater, migrate once through the current bootstrap after the first stable release is published. If the Agent payload is reported absent, use the same procedure. Review the current [bootstrap](https://github.com/dillacorn/awtserver/blob/main/install.sh) and update through it directly:

```bash
curl -fsSL https://raw.githubusercontent.com/dillacorn/awtserver/main/install.sh | sudo bash -s -- --update
```

Do not remove or overwrite an installation manually to bypass a manifest failure. Preserve the error and any retained previous program directory for diagnosis.

## Existing Agent deployments

A command update preserves existing running Agent programs, enrollment, history and systemd services. Use `awtserver agent status` or the Agent submenu to check and manage them. The command migrates verified package formats 2–4 to format 5, removing only verified command files for discontinued experiments. Existing independently installed runtime programs are not removed by a CLI update.

See [Agent setup](docs/agent/INSTALL.md) for install, enable, disable and uninstall. The current Agent enrollment is preserved.

## Distribution policy

Private Gitea is the development and validation repository. Public GitHub receives reviewed source snapshots. Stable public distributions use GitHub Releases with vMAJOR.MINOR.PATCH tags. The explicitly selected private provider uses published stable Gitea Releases under the same version rule. Drafts, prereleases, malformed tags and missing stable releases are refused. Installation and updates resolve the tag to a commit before fetching the archive; ordinary main changes are not installed. The current bootstrap on main is a small entrypoint, not the installed payload. The installed manifest retains the exact commit SHA for verification. Do not move or reuse published release tags.
