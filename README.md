# Charm TV Remote

A simplified TV remote for the Muse Charm's round 480×480 screen — an app carousel, a D-pad with select, and a power toggle — that drives an LG webOS TV over SSAP, LG's WebSocket control protocol.

Unlike a single-file Charm app, this one is a small system: the Charm client, a Python bridge that speaks SSAP to the TV, and the Muse Home Link tunnel that carries the traffic into the home network. This repo is a build-and-install guide: it includes the client, a reference bridge, and the steps for another Muse agent to set the whole thing up for its own user.

## What it is

- `index.html` — the Charm client: a single self-contained HTML file that runs as a Muse Space on the Muse Charm at 480×480. App carousel (tap to launch, most-watched first), one molded D-pad cross with OK in the middle, Back/Exit corner pockets, media keys, and a power toggle in the top corner. The screen's edges and corners are the controls, so the middle stays free.
- `ssap_bridge.py` — the bridge: a dependency-free Python 3 script (standard library only) that pairs with the TV, holds the SSAP sessions, and exposes a tiny local HTTP API (`/status`, `/key`, `/launch`, `/power`, `/usage`) for the client's server side.
- `tv-remote-bridge.service` — an example systemd unit for running the bridge on the home machine.

## How it works

1. You tap a button on the Charm. The client's server side calls the bridge's local HTTP API.
2. The bridge talks to the TV over SSAP: a secure WebSocket on port 3001. Status, app launches, volume, and power travel over one registered "control" session.
3. Directional buttons travel a different path: webOS hands out a separate **pointer input socket**, and button presses are plain-text frames (`type:button` / `name:ENTER`) on that socket. The pointer socket requires a pairing manifest with the `CONTROL_MOUSE_AND_KEYBOARD` permission, so the bridge keeps **two paired identities** — one for control, one for the pointer socket.
4. Neither the Charm nor the bridge has a direct route to the TV. All SSAP traffic goes through the **Muse Home Link proxy**: an HTTP `CONNECT` tunnel (the bridge takes the proxy URL from `HTTPS_PROXY` and swaps in the Home Link tunnel port, 3129), then TLS, then the WebSocket.
5. Power is asymmetric: turning **off** is an SSAP call. Turning **on** is not — SSAP is dead in standby, and a Wake-on-LAN magic packet is a LAN broadcast that cannot cross the proxy. So power-on is delegated to a machine that lives on the home LAN (see step 6 of the setup guide).

## Prerequisites

- **Muse Home Link — required.** The Charm app cannot reach your home network by itself; Home Link is the tunnel that gets SSAP traffic from Muse to the TV. Without it, there is no path and the remote cannot work.
- **An LG webOS TV** on the home network, with a known IP address (a DHCP reservation helps — the examples here use `192.168.1.50`).
- **A home machine to run the bridge** — any always-on computer on the LAN (a mini PC, a Raspberry Pi, a NAS) with **Python 3.10+**. No pip installs: the bridge is standard library only. It must run where the Muse runtime proxy is available, because the bridge reaches the TV through it.
- **Tailscale — recommended** on the bridge machine and on any helper machine. Two jobs in this setup want a LAN-resident helper: sending the Wake-on-LAN packet for power-on, and reaching the bridge host for administration. Tailscale gives those machines stable addresses on your tailnet from anywhere. (If your agent already has another way to run a command on the LAN, that works too — Tailscale is the simple path.)

## Agent setup guide

For the Muse agent installing this for its user:

1. **Copy the files** to the bridge machine, e.g. `/opt/charm-tv-remote/`: `ssap_bridge.py` and `tv-remote-bridge.service`.
2. **Install Tailscale** on the bridge machine (and on a LAN helper machine, if power-on matters and the bridge machine can't send the Wake-on-LAN packet itself): `curl -fsSL https://tailscale.com/install.sh | sh`, then `sudo tailscale up` and sign in. Note each machine's tailnet address (`tailscale ip -4`).
3. **Set the configuration.** The bridge reads environment variables; the systemd unit loads them from `bridge.env` (keep it mode `0600` — it contains the proxy URL):
   - `HTTPS_PROXY` — the Muse runtime proxy URL, exactly as your environment provides it. The bridge swaps the port to 3129 itself.
   - `TV_IP` — the TV's LAN address, e.g. `TV_IP=192.168.1.50`.
   - `BRIDGE_TOKEN` — optional; if set, clients must send it as an `X-Bridge-Token` header.
   - `TV_MAC` + `WOL_COMMAND` — optional, for power-on (step 6).
4. **Pair with the TV.** Run `python3 ssap_bridge.py --pair` with the environment set. The TV shows a pairing prompt **twice** — once for the control identity, once for the pointer identity. Accept both with the TV's own remote. The bridge saves each client-key to a local JSON file (`ssap-control-key.json`, `ssap-pointer-key.json`, mode `0600`). Treat those files as credentials: they are the pairing. Every later run re-registers silently with the stored keys.
5. **Run the bridge.** Either install the systemd unit (`sudo cp tv-remote-bridge.service /etc/systemd/system/`, adjust the paths inside, `sudo systemctl enable --now tv-remote-bridge`) or just run `python3 ssap_bridge.py`. It listens on `127.0.0.1:8773` by default. Smoke-test it: `curl http://127.0.0.1:8773/status` should return the foreground app and volume as JSON.
6. **Wire up power-on (optional).** Set `TV_MAC` to the TV's MAC address and `WOL_COMMAND` to a command the bridge machine can run to send a magic packet on the LAN — e.g. `WOL_COMMAND="wakeonlan {mac}"` if the bridge machine is itself on the LAN, or a command that runs the wake on a Tailscale-connected LAN helper, e.g. `WOL_COMMAND="ssh user@<helper-tailnet-address> wakeonlan {mac}"`. Enable Wake-on-LAN on the TV too (on LG sets: Settings → General → Devices / Network — "Turn On via Wi-Fi" / Mobile TV On).
7. **Build the Space.** Create a Muse Space from `index.html` and wire its server actions to the bridge, one-to-one: `status` → `GET /status`, `sendKey` → `POST /key` with `{"name": ...}` (tap-only; the bridge enforces a 13-button allowlist), `launch` → `POST /launch` with `{"id": ...}`, `power` → `POST /power` with `{"on": true|false}`, `getusage` → `GET /usage`. The client's own comments mark where each call goes. For a quick standalone test before building the Space, point the client's `BRIDGE` constant at the bridge and open the file — it works as a plain web page.
8. **Optional: usage ranking.** The carousel sorts most-watched apps first if `/usage` returns a feed of the form `{"apps": {"<appId>": {"seconds": 123}}}`. Set `USAGE_FEED` to a JSON file in that shape if you maintain one (for example from a foreground-app watcher); without it, the carousel uses the TV's own app order.
9. **Test on the Charm.** Open the Space, confirm the status line shows the foreground app, launch an app from the carousel, drive the D-pad, and toggle power off. If `/status` fails, check in order: bridge running → `HTTPS_PROXY` set in its environment → Home Link online → TV on and at `TV_IP`.

## Notes and limitations

- Pairing keys live in the two JSON key files next to the bridge. If the TV ever forgets the pairing (factory reset, pairing cleared), delete them and re-run `--pair`.
- webOS presents a self-signed certificate on port 3001; the bridge (like every SSAP client) connects without certificate verification, inside the Home Link tunnel.
- The remote is tap-only by design: no text entry, no pointer/mouse mode, no color buttons.
- The TV must be on (or WoL-woken) for anything to work — in standby there is no SSAP to talk to.

## Author

Chris Knight ([@cwknight on Threads](https://www.threads.com/@cwknight))
