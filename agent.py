"""Publish Raspberry Pi diagnostics and maintenance controls over MQTT."""

import argparse
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
from queue import Empty, Full, Queue
import signal
import socket
import ssl
import subprocess
from threading import Event
import time

import paho.mqtt.client as mqtt

from display import (ALL, ORIENTATION_COMMANDS, ORIENTATIONS, PORTS, POWER, connected_hdmi,
                     local_state, read_orientation, write_orientation)
from release import REPORT, installed_version, status as release_status
from settings import ACTIONS, RELEASE_ACTIONS, load
from telemetry import Collector, PACKAGE_STATE

BUTTON_ACTIONS = ("check", "reboot", "poweroff", "release_check")

SENSORS = {
    "hostname": ("Hostname", {}),
    "ipv4": ("IPv4 address", {"json_attributes_template": "{{ value_json.network_details | to_json }}"}),
    "ipv6": ("IPv6 address", {}),
    "default_interface": ("Default network interface", {}),
    "gateway_ipv4": ("IPv4 gateway", {}),
    "gateway_ipv6": ("IPv6 gateway", {}),
    "wifi_signal": ("Wi-Fi signal", {"device_class": "signal_strength", "unit_of_measurement": "dBm"}),
    "os": ("Operating system", {}),
    "kernel": ("Kernel", {}),
    "architecture": ("Architecture", {}),
    "boot_time": ("Last boot", {"device_class": "timestamp"}),
    "uptime": ("Uptime", {"device_class": "duration", "unit_of_measurement": "s"}),
    "cpu_usage": ("CPU usage", {"unit_of_measurement": "%"}),
    "load_1m": ("Load average (1 min)", {"state_class": "measurement"}),
    "cpu_temperature": ("CPU temperature", {"device_class": "temperature", "unit_of_measurement": "°C"}),
    "fan_rpm": ("Fan speed", {"unit_of_measurement": "rpm"}),
    "memory_available": ("Available RAM", {"device_class": "data_size", "unit_of_measurement": "MiB"}),
    "memory_usage": ("RAM used", {"unit_of_measurement": "%"}),
    "swap_used": ("Swap used", {"device_class": "data_size", "unit_of_measurement": "MiB"}),
    "disk_free": ("Root filesystem free", {"device_class": "data_size", "unit_of_measurement": "GiB"}),
    "disk_usage": ("Root filesystem used", {"unit_of_measurement": "%"}),
    "disk_inode_usage": ("Root filesystem inodes used", {"unit_of_measurement": "%"}),
    "failed_units": ("Failed systemd units", {}),
    "service_health": ("Watched services not active",
                       {"json_attributes_template": "{{ value_json.service_details | to_json }}"}),
    "packages_pending": ("APT updates pending",
                         {"json_attributes_template": "{{ value_json.package_details | to_json }}"}),
    "packages_checked": ("Last successful APT check", {"device_class": "timestamp"}),
    "package_status": ("APT maintenance status", {}),
    "pi_mqtt_version": ("Pi MQTT version", {}),
}


def report_stamp(path):
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        return None


def update_state(status):
    phase = status["package_status"]
    count = status["packages_pending"]
    value = {"in_progress": phase == "installing"}
    if count is not None:
        value.update(installed_version="Up to date", latest_version="Up to date",
                     release_summary="No packages are pending.")
        if count:
            packages = status["package_details"]["packages"]
            fingerprint = sha256(json.dumps(packages, sort_keys=True).encode()).hexdigest()[:10]
            value.update(installed_version="Installed package set",
                         latest_version=f"{count} pending ({fingerprint})",
                         release_summary="See APT updates pending for the list of packages.")
        if phase == "failed":
            value["release_summary"] = "The last APT operation failed. See the systemd journal."
    return value


class Agent:
    def __init__(self, config):
        self.config = config
        self.version = installed_version(Path(__file__).resolve().parent)
        self.id = config["id"]
        self.root = f"pi-mqtt/{self.id}"
        self.birth = f'{config["discovery_prefix"]}/status'
        self.discovery_topic = f'{config["discovery_prefix"]}/device/pi_mqtt_{self.id}/config'
        self.actions = set(config["actions"])
        self.display_enabled = config["display_controls"]
        self.displays = {}
        self.display_targets = set()
        self.commands = Queue(maxsize=16)
        self.refresh = Event()
        self.stop = Event()
        self.collector = Collector()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"pi-mqtt-{self.id}",
                                  protocol=mqtt.MQTTv5)
        self.client.username_pw_set(config["username"], config["password"])
        if config["tls"]:
            self.client.tls_set_context(ssl.create_default_context(cafile=config.get("ca_file") or None))
        self.client.will_set(f"{self.root}/availability", "offline", qos=1, retain=True)
        self.client.on_connect = self.on_connect
        self.client.on_subscribe = self.on_subscribe
        self.client.on_message = self.on_message
        self.client.on_publish = self.on_publish
        self.client.max_queued_messages_set(16)

    def on_connect(self, client, userdata, flags, reason, properties):
        if reason.is_failure:
            logging.error("MQTT connection refused: %s", reason)
            return
        logging.info("Connected to MQTT")
        subscriptions = [(self.birth, mqtt.SubscribeOptions(qos=0))]
        if self.actions or self.display_enabled or self.config.get("kiosk_orientation"):
            subscriptions.append((f"{self.root}/command/+",
                                  mqtt.SubscribeOptions(qos=0, retainAsPublished=True, retainHandling=2)))
        client.subscribe(subscriptions)
        self.refresh.set()

    @staticmethod
    def on_subscribe(client, userdata, mid, reasons, properties):
        for reason in reasons:
            if reason.is_failure:
                logging.error("MQTT subscription rejected: %s", reason)

    @staticmethod
    def on_publish(client, userdata, mid, reason, properties):
        if reason.is_failure:
            logging.error("MQTT publish rejected: %s", reason)

    def on_message(self, client, userdata, message):
        if message.topic == self.birth:
            if message.payload == b"online":
                self.refresh.set()
            return
        prefix = f"{self.root}/command/"
        if not message.topic.startswith(prefix) or message.retain:
            return
        action = message.topic.removeprefix(prefix)
        display_command = (self.display_enabled and action in {*PORTS, ALL}
                           and message.payload in {b"ON", b"OFF"})
        orientation_command = (self.config.get("kiosk_orientation") and action in ORIENTATION_COMMANDS
                               and message.payload in {b"Landscape", b"Portrait"})
        if display_command or orientation_command or (action in self.actions and message.payload == b"PRESS"):
            try:
                self.commands.put_nowait((time.monotonic(), action, message.payload))
            except Full:
                logging.warning("MQTT command queue is full")

    def device(self):
        return {"identifiers": [f"pi_mqtt_{self.id}"], "name": self.config["name"],
                "manufacturer": "Raspberry Pi", "model": self.collector.model,
                "sw_version": self.version}

    def discovery(self, orientation_ports=()):
        components = {}
        state_topic = f"{self.root}/host"
        availability = [{"topic": f"{self.root}/availability"}]
        entity_id = self.id.replace("-", "_")

        def add(key, component, name, **options):
            components[key] = {"platform": component, "name": name,
                               "unique_id": f"pi_mqtt_{self.id}_{key}",
                               "default_entity_id": f"{component}.{entity_id}_{key}",
                               "availability": options.pop("availability", availability), **options}

        for key, (name, options) in SENSORS.items():
            attributes = {"json_attributes_topic": state_topic} if "json_attributes_template" in options else {}
            add(key, "sensor", name, entity_category="diagnostic", state_topic=state_topic,
                value_template="{{ value_json." + key + " }}", **attributes, **options)
        for key, name in (("reboot_required", "Reboot required"), ("undervoltage", "Undervoltage")):
            add(key, "binary_sensor", name, entity_category="diagnostic", device_class="problem",
                state_topic=state_topic,
                availability=[{"topic": f"{self.root}/availability"},
                              {"topic": state_topic, "value_template":
                               "{{ 'offline' if value_json." + key + " is none else 'online' }}"}],
                availability_mode="all",
                value_template="{{ 'ON' if value_json." + key + " else 'OFF' }}")
        for action in BUTTON_ACTIONS:
            if action in self.actions:
                add(action, "button", ACTIONS[action], entity_category="config",
                    command_topic=f"{self.root}/command/{action}", payload_press="PRESS", retain=False)
            else:
                components[action] = {"platform": "button"}
        for key, port in ORIENTATION_COMMANDS.items():
            if port in orientation_ports:
                display_topic = f"{self.root}/display"
                add(key, "select", f"HDMI {port[-1]} kiosk orientation", entity_category="config",
                    options=list(ORIENTATIONS), command_topic=f"{self.root}/command/{key}",
                    state_topic=display_topic, value_template="{{ value_json.get('" + key + "') }}",
                    retain=False, availability_mode="all",
                    availability=availability + [{"topic": display_topic, "value_template":
                        "{{ 'online' if '" + key + "' in value_json else 'offline' }}"}])
            else:
                components[key] = {"platform": "select"}
        install = ({"command_topic": f"{self.root}/command/upgrade", "payload_install": "PRESS"}
                   if "upgrade" in self.actions else {})
        add("apt_packages", "update", "APT packages", entity_category="config", state_topic=state_topic,
            value_template="{{ value_json.apt_update | to_json }}", **install)
        release_install = ({"command_topic": f"{self.root}/command/release_install", "payload_install": "PRESS"}
                           if "release_install" in self.actions else {})
        add("pi_mqtt_release", "update", "Pi MQTT software", entity_category="config",
            state_topic=state_topic, value_template="{{ value_json.pi_mqtt_release | to_json }}",
            **release_install)
        return {
            "device": self.device(),
            "origin": {"name": "pi-mqtt"},
            "components": components,
        }

    def orientation_ports(self, outputs):
        return {port for port, output in PORTS.items()
                if self.config.get("kiosk_orientation") and output in outputs}

    def publish_discovery(self, orientation_ports):
        discovery = self.discovery(orientation_ports)
        self.publish(self.discovery_topic, json.dumps(discovery))
        # Empty component configs remove earlier entities before publishing the active config.
        components = discovery["components"]
        if any("unique_id" not in component for component in components.values()):
            discovery["components"] = {key: value for key, value in components.items() if "unique_id" in value}
            self.publish(self.discovery_topic, json.dumps(discovery))

    def publish_displays(self, outputs, current, refresh=False):
        orientation_ports = self.orientation_ports(outputs)
        current = {**current, **{key: read_orientation(port) for key, port in ORIENTATION_COMMANDS.items()
                                if port in orientation_ports}}
        targets = {key for key, name in PORTS.items() if self.display_enabled and name in outputs}
        if len(targets) > 1:
            targets.add(ALL)
        for key in (*PORTS, ALL):
            if refresh or (key in targets) != (key in self.display_targets):
                topic = f'{self.config["discovery_prefix"]}/switch/pi_mqtt_{self.id}/{key}/config'
                payload = ""
                if key in targets:
                    entity_id = self.id.replace("-", "_")
                    payload = json.dumps({
                        "device": self.device(), "origin": {"name": "pi-mqtt"},
                        "name": "All HDMI displays" if key == ALL else "HDMI " + key[-1],
                        "unique_id": f"pi_mqtt_{self.id}_{key}",
                        "default_entity_id": f"switch.{entity_id}_{key}",
                        "state_topic": f"{self.root}/display",
                        "value_template": "{{ value_json.get('" + key + "') }}",
                        "command_topic": f"{self.root}/command/{key}",
                        "retain": False,
                        "availability_mode": "all",
                        "availability": [
                            {"topic": f"{self.root}/availability"},
                            {"topic": f"{self.root}/display", "value_template":
                             "{{ 'online' if '" + key + "' in value_json else 'offline' }}"},
                        ],
                    })
                self.publish(topic, payload)
        if refresh or current != self.displays:
            self.publish(f"{self.root}/display", json.dumps(current))
        self.displays = current
        self.display_targets = targets

    def display_state(self, outputs, operation=None, target=None):
        try:
            return local_state(outputs, operation, target)
        except (OSError, ValueError):
            if self.displays or operation:
                logging.warning("Could not read or set HDMI output power")
            return {}

    def run_commands(self):
        for _ in range(4):
            try:
                received, action, payload = self.commands.get_nowait()
            except Empty:
                return
            if time.monotonic() - received > 5 or not self.client.is_connected():
                continue
            if action in ORIENTATION_COMMANDS:
                outputs = connected_hdmi()
                port = ORIENTATION_COMMANDS[action]
                if port in self.orientation_ports(outputs):
                    try:
                        write_orientation(port, payload.decode("ascii"))
                        power_outputs = outputs if self.display_enabled else set()
                        self.publish_displays(outputs, self.display_state(power_outputs))
                    except (OSError, ValueError):
                        logging.warning("Could not save kiosk orientation for %s", port)
                continue
            if action in {*PORTS, ALL}:
                power = payload.decode("ascii")
                if action in self.displays and power in POWER:
                    outputs = connected_hdmi()
                    self.publish_displays(outputs, self.display_state(outputs, power, action))
                continue
            unit = (f"pi-mqtt-release@{RELEASE_ACTIONS[action]}.service" if action in RELEASE_ACTIONS
                    else f"pi-mqtt-host@{action}.service")
            try:
                subprocess.run(["/usr/bin/systemctl", "--no-ask-password", "--no-block", "start",
                                unit], check=True, timeout=4)
                logging.info("Requested host action %s", action)
            except (OSError, subprocess.SubprocessError) as error:
                logging.warning("Host action %s could not start: %s", action, error)

    def publish(self, topic, payload):
        return self.client.publish(topic, payload, qos=1, retain=True)

    def run(self):
        self.client.connect_async(self.config["host"], self.config["port"], keepalive=30, clean_start=True)
        self.client.loop_start()
        notify = os.environ.get("NOTIFY_SOCKET")
        if notify:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notifier:
                notifier.sendto(b"READY=1", "\0" + notify[1:] if notify.startswith("@") else notify)
        next_sample = 0
        next_display = 0
        last_reports = None
        last_orientation_ports = set()
        try:
            while not self.stop.is_set():
                if self.client.is_connected():
                    refresh = self.refresh.is_set()
                    if refresh:
                        self.refresh.clear()
                    if refresh or time.monotonic() >= next_display:
                        outputs = connected_hdmi() if self.display_enabled or self.config.get("kiosk_orientation") else set()
                        orientation_ports = self.orientation_ports(outputs)
                        if refresh or orientation_ports != last_orientation_ports:
                            self.publish_discovery(orientation_ports)
                            last_orientation_ports = orientation_ports
                        power_outputs = outputs if self.display_enabled else set()
                        self.publish_displays(outputs, self.display_state(power_outputs), refresh=refresh)
                        next_display = time.monotonic() + 5
                    self.run_commands()
                    reports = tuple(map(report_stamp, (PACKAGE_STATE, REPORT)))
                    if refresh or time.monotonic() >= next_sample or reports != last_reports:
                        try:
                            state = self.collector.collect(self.config["services"])
                            state["apt_update"] = update_state(state)
                            state["pi_mqtt_version"] = self.version
                            state["pi_mqtt_release"] = release_status(self.version)
                            self.publish(f"{self.root}/host", json.dumps(state))
                            if refresh:
                                self.publish(f"{self.root}/availability", "online")
                        except (OSError, ValueError, IndexError, KeyError) as error:
                            logging.warning("Could not collect host diagnostics: %s", error)
                            if refresh:
                                self.refresh.set()
                        next_sample = time.monotonic() + self.config["interval"]
                        last_reports = reports
                self.stop.wait(1)
        finally:
            if self.client.is_connected():
                result = self.publish(f"{self.root}/availability", "offline")
                try:
                    result.wait_for_publish(timeout=2)
                except (RuntimeError, ValueError):
                    pass
                self.client.disconnect()
            self.client.loop_stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--validate-config", type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    path = args.validate_config or Path(os.environ["CREDENTIALS_DIRECTORY"]) / "mqtt.json"
    try:
        agent = Agent(load(path))
    except (OSError, ValueError) as error:
        raise SystemExit(f"Invalid pi-mqtt configuration: {error}") from None
    if not args.validate_config:
        for signum in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, lambda *_: agent.stop.set())
        agent.run()


if __name__ == "__main__":
    main()
