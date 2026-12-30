"""Run one fixed systemd host action and publish APT results through a local file."""

import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

from settings import ACTIONS, RELEASE_ACTIONS, load

STATE = Path("/var/lib/pi-mqtt-host")
APT = ["/usr/bin/apt-get", "-o", "DPkg::Lock::Timeout=15"]
UPGRADE = ["--with-new-pkgs", "upgrade"]
ENV = {**os.environ, "LC_ALL": "C", "DEBIAN_FRONTEND": "noninteractive"}
APT_INSTALL_LINE = re.compile(r"^Inst (\S+)(?: \[([^\]]+)\])? \((\S+)")


def write_status(status):
    with tempfile.NamedTemporaryFile(mode="w", dir=STATE, delete=False) as output:
        json.dump(status, output)
        os.fchmod(output.fileno(), 0o644)
    os.replace(output.name, STATE / "packages.json")


def apt(*args, capture=False):
    return subprocess.run(APT + list(args), env=ENV, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None).stdout


def last_package_result():
    try:
        previous = json.loads((STATE / "packages.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return {key: previous[key] for key in ("packages_pending", "packages_checked", "packages")
            if key in previous}


def parse_plan(plan):
    packages = []
    for line in plan.splitlines():
        if not line.startswith("Inst "):
            continue
        match = APT_INSTALL_LINE.match(line)
        if match is None:
            raise ValueError(f"Unrecognized APT install line: {line}")
        name, installed, candidate = match.groups()
        packages.append({"name": name, "installed": installed, "candidate": candidate})
    return sorted(packages, key=lambda package: package["name"])


def update_packages(action):
    previous = last_package_result()
    write_status({**previous, "package_status": "installing" if action == "upgrade" else "checking"})
    try:
        apt("-o", "APT::Update::Error-Mode=any", "update")
        if action == "upgrade":
            apt("-y", "-o", "Dpkg::Options::=--force-confdef",
                "-o", "Dpkg::Options::=--force-confold", *UPGRADE)
        packages = parse_plan(apt("-s", *UPGRADE, capture=True))
        write_status({
            "package_status": "ready",
            "packages_pending": len(packages),
            "packages_checked": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "packages": packages,
        })
    except (subprocess.CalledProcessError, ValueError):
        write_status({**previous, "package_status": "failed"})
        raise


def mark_interrupted():
    if not os.environ.get("SERVICE_RESULT") or os.environ["SERVICE_RESULT"] == "success":
        return
    with (STATE / "action.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            status = json.loads((STATE / "packages.json").read_text())
        except (OSError, ValueError):
            return
        if status.get("package_status") in {"checking", "installing"}:
            write_status({**status, "package_status": "failed"})


def main():
    action, = sys.argv[1:]
    if action == "record-failure":
        mark_interrupted()
        return
    if action not in ACTIONS or action in RELEASE_ACTIONS:
        raise SystemExit("Unknown host action")
    if action != "check" and action not in load()["actions"]:
        raise SystemExit(f"{action} is disabled in /etc/pi-mqtt/mqtt.json")
    with (STATE / "action.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Another Pi host action is running. Try again after it completes.")
        if action in {"check", "upgrade"}:
            update_packages(action)
        else:
            subprocess.run(["/usr/bin/systemctl", "--no-block", action], check=True)


if __name__ == "__main__":
    main()
