# Container log retention

Calibre and Watchparty use Docker's `json-file` driver with three 50 MB files per application container:

```yaml
logging:
  driver: json-file
  options:
    max-size: "50m"
    max-file: "3"
```

This bounds retained Docker stdout/stderr logs, not application-owned logs or write frequency. Nginx sidecars and unrelated services are unchanged. Docker defaults do not retroactively apply to existing containers.

## Updating an existing deployment

- Confirm the host, container identity, Compose project/service, working directory, actual ordered Compose file list, existing log driver and image ID. Examples are not live configuration. A stale Compose label or differing config hash requires comparing effective settings, including mounts, environment, command, entrypoint, security, ports and networking; do not print secrets.
- Back up the active Compose files privately. Inspect writable-layer changes locally for state that would be lost, without exporting private file names or contents. Preserve persistent data and any required writable-layer customizations. A local rollback image may contain secrets and does not include bind-mounted or volume data; do not publish it.
- Add only the logging block to the existing service. Validate the resolved Compose configuration and confirm unrelated settings are unchanged. Recreate only the verified application service with the existing image (no dependency recreation, pull or rebuild). For example, from a verified project with the correct Compose files selected, `docker compose up -d --no-deps --no-build --pull never --force-recreate calibre`; use `watchparty` for the other project. Do not run `down` or restart the Docker daemon for this change.
- Verify container health, image, mounts, ports and application access; use `docker inspect --format '{{json .HostConfig.LogConfig}}' <container>` to verify both limits. Replace the placeholder with the confirmed container name. Check disk capacity and bounded log counts locally. Restore the saved configuration and verified prior image/state if recovery is necessary. Do not edit or truncate Docker-managed log files directly.

## Calibre D-Bus troubleshooting

A stale system-bus PID file/socket can cause a repeated daemon startup failure. A working session bus does not establish system-bus health. On the confirmed Calibre container, check system-bus connectivity:

```sh
docker exec calibre timeout 5s dbus-send --system --print-reply \
  --dest=org.freedesktop.DBus / org.freedesktop.DBus.ListNames
```

Check system-daemon presence and runtime file metadata locally before attempting repair. Never delete an active bus's PID/socket or assume that runtime paths are disposable. If the runtime files reside only in the container's writable layer and no required state will be lost, guarded recreation can clear stale runtime files. If the failure persists, investigate initialization rather than suppressing errors.

## Historical observation: December 13, 2026

On the existing OMV deployment, Calibre had a failed system bus and approximately 4.1 GiB of Docker logs. Watchparty had approximately 2.8 GiB of logs, primarily idle room-save reports. After operator-approved recreation with the above limits, Calibre was reported healthy, its system bus responded, both limits were verified, and a later 60-second sample showed zero Calibre log messages and 60 Watchparty messages. Application web-interface verification was not recorded. This observation does not establish present host state or a general fix for every D-Bus failure.

A server-wide logging default and journal retention are separate host-level maintenance decisions. This change does not modify daemon configuration or deploy anything.

Reference: [Docker JSON-file logging driver](https://docs.docker.com/engine/logging/drivers/json-file/).
