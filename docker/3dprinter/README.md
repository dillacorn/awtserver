## printer_data/config directory
This directory requires modification. The checked-in Moonraker configuration uses example-tailnet hostnames and the documentation-only LAN address 192.0.2.2. Replace them with your verified host addresses before deployment; never overwrite a live printer configuration.

## How to access
Your tailscale magicDNS address

example:
machine.magicdns-example.ts.net:13378

## ⚙️ Configure `compose.yml` for Tailscale certs

This service expects TLS certs to be mounted into the container. Use an **absolute path** on your host. Details and folder layout:  
[deb-omv-dots/docker/tailscale-certs](https://github.com/dillacorn/deb-omv-dots/tree/main/docker/tailscale-certs)