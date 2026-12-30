# Pi MQTT

Pi MQTT publishes Raspberry Pi health and maintenance data over MQTT 5. Home Assistant discovers one device per Pi. The agent runs under systemd on Raspberry Pi OS Bookworm or Trixie with Python 3.11 or later.

## What it reports

| Area | Data |
| --- | --- |
| Network | Hostname, primary IPv4 and IPv6 addresses, default interface and gateways. The IPv4 sensor's attributes list addresses and prefix lengths by interface. Wi-Fi signal is shown when the driver reports it. |
| System | Hardware model, OS, kernel, architecture, uptime, last boot, CPU utilization, temperature and one-minute load average. |
| Storage and memory | Root filesystem space and inode utilization, available RAM, memory utilization and swap usage. |
| Health | Undervoltage and fan speed when reported by the kernel, the Debian reboot-required flag, failed systemd units and the state of selected services. |
| APT | Pending updates, installed and candidate versions, time of the last successful check and current maintenance status. Home Assistant exposes an update entity for installing the pending set. |

Unavailable readings are reported as `null`. CPU utilization is calculated between samples. The undervoltage alarm uses the Raspberry Pi kernel's `rpi_volt` driver.

## Install on each Pi

1. Set up a dedicated MQTT account for the Pi and grant the [broker permissions](#broker-permissions) below.
2. Clone the repository or extract a release on the Pi. Create a private configuration file and edit the example values.

   ```sh
   git clone https://github.com/rogii/pi-mqtt.git
   cd pi-mqtt
   install -m 0600 mqtt.example.json mqtt.json
   nano mqtt.json
   sudo ./install.sh --config mqtt.json
   ```

3. Check the service and run the first package check when ready.

   ```sh
   systemctl status pi-mqtt pi-mqtt-package-check.timer
   journalctl -u pi-mqtt -b
   sudo systemctl start pi-mqtt-host@check.service
   ```

The installer saves settings in the root-owned `/etc/pi-mqtt/mqtt.json`. The unprivileged agent receives the file through systemd credentials. Edit it with `sudoedit /etc/pi-mqtt/mqtt.json` and apply changes with `sudo systemctl restart pi-mqtt`. Run `sudo ./install.sh` again from a newer checkout to update the agent and preserve its settings.

- `id` and `name` default to the hostname. Set an explicit, unique `id` if hostnames can change or are shared. IDs accept up to 48 lowercase ASCII letters, digits, hyphens and underscores.
- `tls` defaults to `true`. For a private CA, set `ca_file` to an absolute path that the service can read, for example `/etc/pi-mqtt/broker-ca.pem`.
- `interval` sets the sampling interval in seconds and defaults to 30.
- `services` lists systemd units to watch, for example `ssh.service` or your application service.
- `actions` defaults to `["check", "upgrade", "reboot", "poweroff", "release_check", "release_install"]`. Use a subset or an empty list to limit MQTT actions. The daily timer checks for APT updates between 03:00 and 03:45 in the Pi's local time. Package installation requires a separate action.
- `display_controls` defaults to `true`. Set it to `false` to remove HDMI power controls.
- `kiosk_orientation` defaults to `false`. Set it to `true` to enable the kiosk orientation selectors.
- `discovery_prefix` must match Home Assistant and defaults to `homeassistant`.

## Broker permissions

For Mosquitto with file-based authentication, add the account to the existing password file. Substitute the path from the broker's `password_file` setting.

```sh
sudo mosquitto_passwd /etc/mosquitto/passwd pi_example
```

Add the following to the existing `acl_file`. The example assumes Pi ID `pi-example` and a Home Assistant account named `homeassistant`. Add the Home Assistant rules under its existing `user` block.

```text
user pi_example
topic write homeassistant/device/pi_mqtt_pi-example/config
topic read homeassistant/status
topic write homeassistant/switch/pi_mqtt_pi-example/+/config
topic write pi-mqtt/pi-example/availability
topic write pi-mqtt/pi-example/host
topic write pi-mqtt/pi-example/display
topic read pi-mqtt/pi-example/command/+

user homeassistant
topic write homeassistant/status
topic read homeassistant/device/pi_mqtt_pi-example/config
topic read homeassistant/switch/pi_mqtt_pi-example/+/config
topic read pi-mqtt/pi-example/availability
topic read pi-mqtt/pi-example/host
topic read pi-mqtt/pi-example/display
topic write pi-mqtt/pi-example/command/+
```

Reload the running broker after editing these files. For a systemd installation, send SIGHUP with `sudo systemctl kill --signal=HUP --kill-whom=main mosquitto.service`. [Mosquitto configuration reference](https://mosquitto.org/man/mosquitto-conf-5.html)

Publish `PRESS` without retain to `pi-mqtt/<id>/command/<action>`. Restrict writes to the command topics to Home Assistant and authorized operators. The agent uses a fresh MQTT session on reconnect and discards retained commands. PolicyKit authorizes only the four fixed maintenance units for the agent. APT and power actions share a local lock.

Discovery, host status and availability are retained. For permanent removal, stop the agent and publish an empty retained payload to the discovery topic from an authorized account. Clear the retained host and availability topics as well if you are retiring the ID.

## HDMI display control

Install `wlopm` on Pis with a Wayland desktop that supports the output-power protocol, such as Raspberry Pi OS with labwc.

```sh
sudo apt install wlopm
```

Pi MQTT discovers connected HDMI ports and adds an **HDMI 1** or **HDMI 2** switch for each. When both ports have a screen, it also adds **All HDMI displays**. That switch reports on when either display is on, and controls both screens together. Display state comes from the compositor. If the socket cannot reach the active local Wayland session, the switches are unavailable.

Turning the switch off stops the HDMI signal through the compositor so the monitor can enter standby. The switch does not remove power from the monitor. The controls work with an active Wayland session on `seat0`. X11 and Linux text consoles cannot be controlled by this feature.

On brokers with ACLs, add the discovery and display topic permissions above when upgrading. The HDMI switches accept non-retained `ON` and `OFF` on `pi-mqtt/<id>/command/hdmi_1`, `pi-mqtt/<id>/command/hdmi_2` and `pi-mqtt/<id>/command/all_hdmi`. To remove HDMI discovery at uninstall, clear the retained configs under `homeassistant/switch/pi_mqtt_<id>/` and the retained display state.

## Kiosk orientation

Set `"kiosk_orientation": true` in the Pi MQTT configuration and restart the agent. Home Assistant adds a separate **HDMI 1 kiosk orientation** or **HDMI 2 kiosk orientation** configuration entity for each connected HDMI port. The choices are **Landscape** and **Portrait**. The Pi retains each port’s setting when the display is disconnected or the Pi restarts.

A kiosk can read its port’s setting from `/var/lib/pi-mqtt-orientation/hdmi_1` or `/var/lib/pi-mqtt-orientation/hdmi_2`. Each file contains a single line with `Landscape` or `Portrait` after the first selection. A missing file defaults to landscape. The kiosk applies the orientation to its own display and input. For MQTT automation, send either value without retain to `pi-mqtt/<id>/command/hdmi_1_orientation` or `pi-mqtt/<id>/command/hdmi_2_orientation`. The current settings are reported on the existing display topic.

## Signed releases

Production releases use semantic version tags such as `v1.0.1` and contain a signed installer archive. To publish, update `VERSION` in a pull request, merge to `main`, and run **Device releases** from `main`. The workflow uses the production signing environment and rejects an already published or older version.

To bootstrap a Pi manually from a release, download the archive and its signature from GitHub Releases. Verify the archive using the production public key from a trusted copy of this repository, then extract it and run `sudo ./install.sh`.

```sh
openssl dgst -sha256 -verify release-keys/production.pem \
  -signature pi-mqtt-v1.0.1.tar.gz.sig pi-mqtt-v1.0.1.tar.gz
```

The installer records the version locally and pins the production public key at `/etc/pi-mqtt/release-key.pem`. Pi MQTT checks GitHub after boot and every six hours. **Pi MQTT version** shows the installed version, **Pi MQTT software** shows the available version and can install it, and **Check for Pi MQTT updates** checks immediately. APT maintenance is separate.

On an existing Pi, run the new installer once to enable in-place updates. If `actions` is explicitly configured, add `release_check` and `release_install` to enable their Home Assistant controls. A Pi can check for releases without allowing installation from Home Assistant.

The updater accepts only a newer stable release whose signature and embedded version match. It restarts Pi MQTT with the existing MQTT configuration and rolls back an unhealthy installation. No reboot is required. Check the systemd journal if Home Assistant reports an update error.

```sh
cat /usr/local/lib/pi-mqtt/VERSION
sudo systemctl start pi-mqtt-release@check.service
sudo journalctl -u pi-mqtt-release@check.service -u pi-mqtt-release@install.service -b
```

## Troubleshooting

```sh
sudo /usr/local/lib/pi-mqtt/venv/bin/python -B /usr/local/lib/pi-mqtt/agent.py --validate-config /etc/pi-mqtt/mqtt.json
journalctl -u pi-mqtt -b
sudo journalctl -u 'pi-mqtt-host@*' -b
```

The APT status becomes `failed` when refreshing package lists, simulating upgrades or installing updates fails. The count and package list continue to show the last successful check. The maintenance service journal contains the full APT output.

Pi MQTT is licensed under the [GNU General Public License v3.0](LICENSE).
