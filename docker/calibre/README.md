Log rotation is enabled in the Compose example. See [log retention and D-Bus recovery](../LOGGING.md) before updating an existing container.

## How to access
Your tailscale magicDNS address

example:
https://MACHINE.MagicDNS-example.ts.net:8123

## ⚙️ Configure `compose.yml` for Tailscale certs

This service expects TLS certs to be mounted into the container. Use an **absolute path** on your host. Details and folder layout:  
[deb-omv-dots/docker/tailscale-certs](https://github.com/dillacorn/deb-omv-dots/tree/main/docker/tailscale-certs)