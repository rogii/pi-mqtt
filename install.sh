#!/usr/bin/env bash
set -euo pipefail
umask 022

if (( EUID != 0 )); then
    echo "Run with sudo: sudo ./install.sh [--config /path/to/mqtt.json]" >&2
    exit 1
fi

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
config_dir=/etc/pi-mqtt
lib_dir=/usr/local/lib/pi-mqtt
config=$config_dir/mqtt.json
seed=
if [[ $# == 2 && $1 == --config ]]; then
    seed=$2
elif [[ $# != 0 ]]; then
    echo "Usage: sudo ./install.sh [--config /path/to/mqtt.json]" >&2
    exit 1
fi
if [[ ! -f $config && ( -z $seed || ! -f $seed ) ]]; then
    echo "Supply an MQTT configuration with --config. See mqtt.example.json." >&2
    exit 1
fi

# Debian Bookworm provides an older Paho API. Use the same pinned version on all supported Pis.
if ! /usr/bin/python3 -c 'import venv, ensurepip' 2>/dev/null || ! command -v ip >/dev/null || ! command -v openssl >/dev/null ||
        [[ ! -d /etc/polkit-1/rules.d || ! -r /etc/ssl/certs/ca-certificates.crt ]]; then
    apt-get update
    apt-get install -y --no-install-recommends python3-venv iproute2 polkitd ca-certificates openssl
fi
install -d -m 0755 "$lib_dir" "$config_dir"
if [[ ! -x $lib_dir/venv/bin/python ]]; then
    /usr/bin/python3 -m venv "$lib_dir/venv"
fi
"$lib_dir/venv/bin/python" -m pip install --disable-pip-version-check --require-hashes -r "$source_dir/requirements.txt"
config_to_validate=$config
if [[ ! -f $config ]]; then
    config_to_validate=$seed
fi
"$lib_dir/venv/bin/python" -B "$source_dir/agent.py" --validate-config "$config_to_validate"
if [[ ! -f $config ]]; then
    install -o root -g root -m 0600 "$seed" "$config"
fi
chown root:root "$config"
chmod 0600 "$config"
if ! id pi-mqtt >/dev/null 2>&1; then
    useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin pi-mqtt
fi
install -m 0644 "$source_dir/"{agent,settings,telemetry,host_action,display,release}.py "$lib_dir/"
install -m 0644 "$source_dir/VERSION" "$lib_dir/VERSION"
if [[ ! -e $config_dir/release-key.pem ]]; then
    install -o root -g root -m 0644 "$source_dir/release-keys/production.pem" "$config_dir/release-key.pem"
fi
install -m 0644 "$source_dir/systemd/"*.service "$source_dir/systemd/"*.timer "$source_dir/systemd/"*.socket /etc/systemd/system/
install -m 0644 "$source_dir/systemd/49-pi-mqtt.rules" /etc/polkit-1/rules.d/
systemctl daemon-reload
systemctl enable --now pi-mqtt-display.socket
systemctl enable pi-mqtt.service pi-mqtt-package-check.timer pi-mqtt-release-recover.service
systemctl enable --now pi-mqtt-release-check.timer
systemctl restart pi-mqtt.service pi-mqtt-package-check.timer
