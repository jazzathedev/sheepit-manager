# SheepIt Manager

Installs the [SheepIt](https://www.sheepit-renderfarm.com) render farm client on a Linux server and gives you a web page to control it.

- Start, pause, stop after the current frame, or stop immediately
- Live progress, time left, points, frames and server load
- Enter your SheepIt username and render key in the browser
- Limit cores, memory, time per frame, download size and working hours
- HTTPS with a trusted certificate, even without a domain name
- Keeps the SheepIt client up to date and carries on after a reboot

## Install

You need an x86_64 server running Ubuntu 22.04 or newer, or Debian 12 or newer, with ports 80 and 443 free and reachable.

```
curl -fsSL https://raw.githubusercontent.com/jazzathedev/sheepit-manager/main/install.sh | sudo bash
```

It prints the page's address and a generated password. Sign in, add your SheepIt username and render key, and press Start.

To use a domain that already points at the server:

```
curl -fsSL https://raw.githubusercontent.com/jazzathedev/sheepit-manager/main/install.sh | sudo bash -s -- --domain render.example.com
```

If port 443 is taken, use `--port 8443`. Certificates can only be issued through ports 80 and 443, so your browser will warn about a self-signed one.

## Manage

```
sheepit-manager password    # set a new password for the page
sheepit-manager url         # show the page's address
sheepit-manager status
sheepit-manager logs
sheepit-manager update      # keeps your settings, drops the current frame
sheepit-manager uninstall
```

## How it works

| Part                                          | Where                             |
| --------------------------------------------- | --------------------------------- |
| Manager, one Python file with no dependencies | `/opt/sheepit-manager/manager.py` |
| Settings, SheepIt client and render cache     | `/var/lib/sheepit-manager`        |
| Caddy, which handles HTTPS                    | `sheepit-manager-web.service`     |

The manager runs the official client as an unprivileged user and controls it through the client's own text commands. It only listens on localhost.

The render key is stored in a file only that user and root can read, and the page never sends it back to the browser. Ten wrong passwords block an address for 15 minutes.

Rendering is CPU only.
