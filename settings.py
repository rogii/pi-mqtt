"""Configuration shared by the agent, installer and privileged actions."""

import json
from pathlib import Path
import re
import socket

CONFIG = Path("/etc/pi-mqtt/mqtt.json")
RELEASE_ACTIONS = {"release_check": "check", "release_install": "install"}
ACTIONS = {
    "check": "Check for package updates",
    "upgrade": "Install package updates",
    "reboot": "Restart Pi",
    "poweroff": "Shut down Pi",
    "release_check": "Check for Pi MQTT updates",
    "release_install": "Install Pi MQTT update",
}


def load(path=CONFIG):
    config = json.loads(path.read_text())
    if not isinstance(config, dict):
        raise ValueError("MQTT configuration must be a JSON object")
    hostname = socket.gethostname()
    config.setdefault("id", re.sub(r"[^a-z0-9_-]", "-", hostname.lower())[:48])
    config.setdefault("name", hostname)
    config.setdefault("tls", True)
    config.setdefault("display_controls", True)
    config.setdefault("kiosk_orientation", False)
    config.setdefault("port", 8883 if config["tls"] else 1883)
    config.setdefault("discovery_prefix", "homeassistant")
    config.setdefault("interval", 30)
    config.setdefault("actions", list(ACTIONS))
    config.setdefault("services", [])
    for key in ("host", "username", "password", "name"):
        if not isinstance(config.get(key), str) or not config[key].strip():
            raise ValueError(f"{key} must be a non-empty string")
    for key in ("tls", "display_controls", "kiosk_orientation"):
        if type(config[key]) is not bool:
            raise ValueError(f"{key} must be true or false")
    for key, lower, upper in (("port", 1, 65535), ("interval", 5, 3600)):
        if type(config[key]) is not int or not lower <= config[key] <= upper:
            raise ValueError(f"{key} must be an integer from {lower} to {upper}")
    for key, pattern in (("id", r"[a-z0-9_-]{1,48}"),
                         ("discovery_prefix", r"[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*")):
        if not isinstance(config[key], str) or not re.fullmatch(pattern, config[key]):
            raise ValueError(f"Invalid {key}")
    actions = config["actions"]
    if not isinstance(actions, list) or any(not isinstance(a, str) or a not in ACTIONS for a in actions):
        raise ValueError("actions must contain supported action names: " + ", ".join(ACTIONS))
    services = config["services"]
    if (not isinstance(services, list) or len(services) > 24 or
            any(not isinstance(s, str) or not re.fullmatch(r"[a-zA-Z0-9_.@:-]+\.service", s)
                or s.startswith("-") for s in services)):
        raise ValueError("services must contain up to 24 literal systemd service names")
    if config.get("ca_file") is not None and not isinstance(config["ca_file"], str):
        raise ValueError("ca_file must be a path string")
    return config
