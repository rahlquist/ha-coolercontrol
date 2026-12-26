# CoolerControl for Home Assistant

Brings the readings, alerts, modes and fan control of one or more Linux computers running
[CoolerControl](https://docs.coolercontrol.org/) into Home Assistant. It uses the standard
CoolerControl API and changes nothing in either program.

Tested with CoolerControl 5.1.1 and 5.2.1, on Home Assistant 2026.2.3 and 2026.10.4.

## 1. Let Home Assistant reach the daemon

Do this on each computer. CoolerControl listens only on localhost until you change it.

```bash
sudo cp /etc/coolercontrol/config.toml /etc/coolercontrol/$(date +%Y%m%d%H%M%S)-config.toml
sudoedit /etc/coolercontrol/config.toml
```

Under `[settings]`, set:

```toml
ipv4_address = "0.0.0.0"
```

Then restart the daemon and check that it listens:

```bash
sudo systemctl restart coolercontrold
ss -ltn | grep 11987
```

Anyone on the network can now reach the login page. Change the default CoolerControl password
first. If the computer has a firewall, allow port 11987 from Home Assistant only.

## 2. Create a token

In CoolerControl, open **Access Tokens** and create one for Home Assistant.

- **Monitoring only:** leave Write Access off.
- **Control:** turn Write Access on. Such a token can also create an alert that shuts the
  computer down, so protect it like a password.

## 3. Install

### With HACS

[![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=rahlquist&repository=ha-coolercontrol&category=integration)

Click the button, choose **Download**, and restart Home Assistant. HACS also offers updates later.

Without the button: in HACS, open the three-dot menu, choose **Custom repositories**, enter
`https://github.com/rahlquist/ha-coolercontrol`, and pick the type **Integration**.

### By hand

Copy `custom_components/coolercontrol` into the `custom_components` folder of your Home Assistant
configuration and restart Home Assistant.

## 4. Connect

1. Go to **Settings > Devices & services > Add integration > CoolerControl**.
2. Enter the host, port 11987 and the token.
3. Compare the certificate fingerprint with the output of this command on the computer:

   ```bash
   sudo openssl x509 -in /etc/coolercontrol/coolercontrol.crt -noout -fingerprint -sha256
   ```

Repeat this for each computer. The devices of each are named after its host name.

## 5. Turn on control (optional)

Control is off until you open the integration's options and turn on **Allow control from Home
Assistant**. There you also pick your pumps. **A pump on a normal fan header is not recognized by
itself, so pick it.**

## What you get

| Entity | What it is |
| --- | --- |
| Sensors | Every temperature, fan speed, duty, load, frequency and power, including custom sensors |
| `... control` sensor | What each fan or pump is set to |
| Active mode, power profile, log errors and warnings | State of the daemon |
| Connection | Whether the daemon is reachable |
| Sensor problem | On when a device or sensor stops answering. Attributes name which |
| Alert sensors, Alert event | Each CoolerControl alert, and an event for every change |

With control turned on:

| Entity or action | What it does |
| --- | --- |
| Mode | Activates a saved mode |
| `... profile` | Assigns a profile to a fan or pump |
| `... manual duty` | Sets a fixed duty. Disabled until you enable the entity |
| `... reset to default` | Hands the channel back to the firmware or driver |
| `Alert ... enabled` | Turns an alert on or off. Turning it off cancels a shutdown it started |
| `coolercontrol.set_alert` | Changes the limits of an alert, and whether it shuts the computer down |
| `coolercontrol.set_lighting` | Sets a lighting mode |

## Good to know

- **Dead sensors.** CoolerControl reports 100 °C, 0 rpm and 0 W for a sensor that stopped answering.
  Here such a sensor is *unavailable*. Trigger on **Sensor problem** to be told.
- **Manual duty stays.** CoolerControl saves it, so it remains when Home Assistant is off, and the
  fan no longer follows the temperature. Prefer modes and profiles.
- **The minimum duty has limits.** It applies to manual duty set from Home Assistant, not to
  profiles or modes. A profile that lets a pump stop will do so.
- **Shutdown alerts.** An alert is saved. If its limit is still exceeded after a restart, it shuts
  the computer down again. `set_alert` and the alert switch refuse a shutdown alert that would
  trigger right away.
- **Delays.** Readings update every 10 seconds by default. Alerts and failures arrive at once.
  Changes to profiles and alerts made in CoolerControl take up to a minute to show. A computer
  that freezes or sleeps is noticed after about 20 seconds.
- **Not included.** LCD screens, creating profiles, modes or alerts, calibration and stress tests.
  Use CoolerControl for these.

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
