# CoolerControl for Home Assistant

Brings the readings, alerts and modes of one or more Linux computers running
[CoolerControl](https://docs.coolercontrol.org/) into Home Assistant. It changes nothing in either
program.

There are two parts:

- **The integration** runs in Home Assistant.
- **The proxy** runs on each CoolerControl computer. CoolerControl stays closed to the network, and
  Home Assistant talks only to the proxy.

```
Home Assistant  <-- TLS 1.3, shared key -->  proxy  <-- localhost only -->  CoolerControl
```

Tested with CoolerControl 5.1.1 and 5.2.1, on Home Assistant 2026.2.3, 2026.10.4 and 2026.12.3. The
proxy needs Linux with systemd and Python 3.13 or newer, and no other packages. It has been installed
and run on Debian-type systems and on CachyOS (Arch-based), on Python 3.13 and 3.14.

## Which way should Home Assistant reach CoolerControl?

| | Through the proxy — **recommended** | Direct connection — **troubleshooting only** |
| --- | --- | --- |
| CoolerControl listens on | `127.0.0.1` only | the whole LAN |
| Anything else on your network can reach the API | no | **yes** |
| Encryption | TLS 1.3, with a key only your Home Assistant has | TLS, with a pinned certificate |
| What Home Assistant may do | read; change modes, profiles and alerts after a login | read only |
| Logins, one-time codes, audit log | yes | no |
| Use it when | always, for normal operation | finding out whether a fault is in the proxy or in Home Assistant |

**The direct connection is not a recommended way to run this integration.** It is documented further
down only so that you can use it briefly while troubleshooting, and it leaves CoolerControl's API
open to every machine on your network. Install the proxy.

## 1. Install the proxy

Do this on each CoolerControl computer. Home Assistant needs a fixed address, such as a DHCP
reservation, because its key works from that address only.

```bash
git clone https://github.com/rahlquist/ha-coolercontrol.git
cd ha-coolercontrol/proxy
sudo ./install.sh --ha-ip HOME_ASSISTANT_IP
```

It asks for a CoolerControl access token **without** Write Access, and prints a pairing code. The
code works once, within 10 minutes. If the computer has a firewall, allow port 11990 from Home
Assistant.

The installer writes `/etc/cc-proxy/config.toml`, installs two systemd services, and keeps the
secrets in `/etc/cc-proxy/` and `/var/lib/cc-proxy/`, readable by root only. Re-running it is how you
update the proxy after `git pull`.

On boot the proxy waits for its address before it starts, so a slow DHCP lease cannot leave it
stopped.

## 2. Install the integration

### Home Assistant 2026.11 and newer — Marketplace

These versions install integrations from Home Assistant's own Marketplace. HACS is not used there.

1. **Settings → Marketplace → Repositories** (top right) → add `rahlquist/ha-coolercontrol`, category
   **Integration**.
2. Open it and choose **Download**. Restart Home Assistant when it asks.

The Marketplace follows this repository's releases, so 2.0.0 and later updates appear there on their
own.

### Home Assistant 2026.10 and older — HACS

<img src="https://brands.home-assistant.io/hacs/icon.png" alt="HACS" height="24"> **HACS → Integrations
→ Custom repositories** → add `rahlquist/ha-coolercontrol`, category **Integration**, then download
it and restart Home Assistant.

Or click through:

[![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=rahlquist&repository=ha-coolercontrol&category=integration)

### With neither

Copy `custom_components/coolercontrol` into the `custom_components` folder of your configuration and
restart Home Assistant. **Replace** the folder rather than copying into it: version 2 no longer has
`button.py`, `number.py` or `services.py`, and leftovers from 1.x stop the integration from loading.

## 3. Pair

Go to **Settings > Devices & services > Add integration > CoolerControl**, choose **Through the
proxy (recommended)**, and paste the code. Get a new one at any time with:

```bash
sudo ccproxyctl pair --ip HOME_ASSISTANT_IP
```

## 4. Allow changes (optional)

Until you do this, Home Assistant can only read.

```bash
sudo ccproxyctl enable-changes
```

It asks for a second token, **with** Write Access, and shows a key for your authenticator app. Within
a minute, Home Assistant shows the controls. To change something:

1. Pick the **Login time**: 1, 2, 5 or 10 hours.
2. Unlock **Changes** with the 6-digit code.
3. Make your changes. Lock **Changes** to log out early.

The login belongs to the person who entered the code. **Automations can never make changes**, not even
while someone is logged in, though they can log everyone out.

## 5. Check

```bash
sudo ccproxyctl check
```

This finds common mistakes, such as CoolerControl still being open to the network. Every line should
read `[ok]`.

It also asks the kernel whether the address filter is in force. If only that line reports a problem,
your firewall is not applying it — allow TCP 11990 from the Home Assistant address alone. The proxy
refuses every address it does not know anyway, so the kernel filter is a second line of defence
rather than the only one.

## Moving from version 1

1. Install the proxy (step 1) and update the integration.
2. Open the integration, choose **Reconfigure**, then **Switch to the proxy (recommended)**, and
   paste the code. Entities and history stay.
3. Wait until readings arrive through the proxy, then close CoolerControl to the network. Remove or
   comment out `ipv4_address` and `ipv6_address`:

   ```bash
   sudo cp /etc/coolercontrol/config.toml /etc/coolercontrol/$(date +%Y%m%d%H%M%S)-config.toml
   sudoedit /etc/coolercontrol/config.toml
   sudo systemctl restart coolercontrold
   ```

   `sudo ccproxyctl check` stops mentioning CoolerControl being reachable once this is done.
4. Delete the old token in CoolerControl. Home Assistant no longer uses it once it talks to the
   proxy, and version 1 tokens usually had Write Access.

**Version 2 removes** manual duty, reset to default and lighting. A direct connection still works,
but only reads.

## Using a direct connection while troubleshooting

Read the table at the top first. **This is not a supported way to run the integration.** It opens
CoolerControl's API to every machine on your network, gives Home Assistant no way to change
anything, and leaves no audit trail. Use it for minutes, to answer one question, then go back to the
proxy.

It answers exactly one question: *is the fault in the proxy, or in CoolerControl and Home Assistant?*

- If a direct connection shows the same wrong or missing readings, the proxy is not the problem —
  look at CoolerControl, the sensor, or the token.
- If a direct connection works while the proxy does not, the problem is the proxy, its pairing, or
  the network between the two machines.

To use it:

1. Let CoolerControl listen on the LAN again. Back up `/etc/coolercontrol/config.toml`, restore
   `ipv4_address`, and restart the daemon:

   ```toml
   ipv4_address = "0.0.0.0"
   ```

2. Create a CoolerControl access token **without** Write Access.
3. In Home Assistant: **Settings > Devices & services > CoolerControl > Reconfigure**, then choose
   **Directly to CoolerControl**. Enter the computer's address, port `11987` and the token, and leave
   TLS on. Confirm the certificate fingerprint it shows.
4. Expect less while you are here: one-time codes, `cc-proxy-writer` and the audit log have nothing
   to do, because Home Assistant is not talking to them, and nothing can be changed from Home
   Assistant in this mode.
5. When you are finished, **Reconfigure** again and switch back to the proxy, then close CoolerControl
   to the network as in **Moving from version 1**.

While a computer is connected this way, Home Assistant shows a repair notice saying it is connected
without the proxy. That notice disappears when you switch back.

The integration never falls back from the proxy to a direct connection on its own, and does not offer
one while it is configured for the proxy.

## What you get

| Entity | What it is |
| --- | --- |
| Sensors | Every temperature, fan speed, duty, load, frequency and power, including custom sensors |
| `... control` sensor | What each fan or pump is set to |
| Active mode, power profile, log errors and warnings | State of CoolerControl |
| Connection | Whether readings arrive |
| Sensor problem | On when a device or sensor stops answering. Attributes name which |
| Alert sensors, Alert event | Each CoolerControl alert, and an event for every change |

With a login:

| Entity or action | What it does |
| --- | --- |
| Mode | Activates a saved mode |
| `... profile` | Assigns a profile to a fan or pump |
| `Alert ... enabled` | Turns an alert on or off |
| `coolercontrol.set_alert` | Changes the limits of an alert |

## Security

- **Two services.** The one on the network holds a read-only token. A second one, without a network
  port, holds the write token, checks every code and knows only three kinds of change.
- **One key for each Home Assistant**, tied to its address. It encrypts the connection and proves who is at
  each end. Without it, nothing answers. Recorded traffic stays unreadable even if the key leaks later.
- **Codes work once.** Five wrong codes stop logins for 15 minutes, even after a restart.
- **Only the latest reading exists**, in memory. It is deleted once sent, or after 10 seconds.
- **Changes are never queued.** One that arrives late is refused.
- **Alerts that shut the computer down** can only be changed on it, unless you set
  `allow_shutdown_alerts` in `/etc/cc-proxy/config.toml`. Even then, one that would trigger right
  away is refused.
- **Everything is logged:** `journalctl -u cc-proxy -u cc-proxy-writer`. Logins and changes start with
  `AUDIT`.
- **A direct connection gives up all of the above.** CoolerControl is open to the LAN, and any
  machine that reaches it can talk to its API. That is why it is for troubleshooting only.

What it cannot prevent: someone who takes over Home Assistant can read your data, and can make changes
while a login is open. The key is also in Home Assistant's backups, so encrypt them. Root on the
CoolerControl computer can do anything.

**Never rely on Home Assistant to protect hardware from heat.** Leave that to CoolerControl and the
BIOS.

## Commands

| Command | What it does |
| --- | --- |
| `ccproxyctl check` | Finds common mistakes |
| `ccproxyctl clients` | Lists paired Home Assistants |
| `ccproxyctl pair --ip ADDRESS` | Prints a new pairing code for that address |
| `ccproxyctl revoke ID` | Disconnects one for good |
| `ccproxyctl enable-changes` | Adds the write half: a second token and an authenticator key |
| `ccproxyctl disable-changes` | Goes back to read-only |
| `./install.sh --ha-ip ADDRESS` | Updates the proxy, after `git pull` |
| `./install.sh --uninstall` | Removes it, with all keys |

If you lose your phone, make changes in CoolerControl itself, or run `enable-changes` again.

## Settings in /etc/cc-proxy/config.toml

The installer writes this file and `ccproxyctl` partly rewrites it. Restart both services after a
change: `sudo systemctl restart cc-proxy cc-proxy-writer`.

| Setting | Meaning |
| --- | --- |
| `listen` | The LAN address this proxy listens on. It must be this computer's own address |
| `port` | 11990 by default |
| `daemon` | The address of CoolerControl. Only an address on this computer is accepted |
| `max_session_hours` | The longest login allowed: 1, 2, 5 or 10 |
| `allow_shutdown_alerts` | Whether alerts that shut this computer down may be changed from Home Assistant. Off by default |

## Good to know

- **Dead sensors.** CoolerControl reports 100 °C, 0 rpm and 0 W for a sensor that stopped answering.
  Here such a sensor is *unavailable*. Trigger on **Sensor problem** to be told.
- **Unchanging readings.** A value that does not change keeps its previous timestamp in Home
  Assistant. That is how Home Assistant stores state, not a stalled feed.
- **Delays.** Readings update every 10 seconds by default. Alerts and failures arrive at once. Profiles
  and alerts changed in CoolerControl take up to 90 seconds to show. A frozen computer is noticed
  after about 20 seconds.
- **Missed alerts.** Alerts from while Home Assistant was away arrive when it returns, marked `missed`.
- **Not included.** Fan speeds, lighting, LCD screens, and creating profiles, modes or alerts. Use
  CoolerControl for these.
- **Diagnostics.** **Download diagnostics** on the integration leaves out keys, tokens and addresses.
  It still contains hardware names.

## Example: warn about a pump problem

Replace the entity IDs with yours.

```yaml
alias: Pump problem
triggers:
  - trigger: numeric_state
    entity_id: sensor.wimpy_YOUR_DEVICE_pump_speed
    below: 800
    for: "00:00:20"
  - trigger: state
    entity_id: binary_sensor.wimpy_sensor_problem
    to: "on"
actions:
  - action: persistent_notification.create
    data:
      title: Check the cooling on wimpy
      message: The pump is slow, or a sensor stopped answering.
```
