"""Discover HDMI outputs and control their Wayland power modes."""

import json
import logging
from pathlib import Path
import pwd
import re
import socket
import stat
import subprocess
import sys
import tempfile

DRM = Path("/sys/class/drm")
SOCKET = "/run/pi-mqtt-display.sock"
PORTS = {"hdmi_1": "HDMI-A-1", "hdmi_2": "HDMI-A-2"}
ALL = "all_hdmi"
POWER = {"ON", "OFF"}
ORIENTATIONS = ("Landscape", "Portrait")
ORIENTATION_DIR = Path("/var/lib/pi-mqtt-orientation")
ORIENTATION_COMMANDS = {f"{port}_orientation": port for port in PORTS}


def read_orientation(port):
    try:
        value = (ORIENTATION_DIR / port).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return "Landscape"
    return value if value in ORIENTATIONS else "Landscape"


def write_orientation(port, value):
    if port not in PORTS or value not in ORIENTATIONS:
        raise ValueError("Invalid kiosk orientation")
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=ORIENTATION_DIR,
                                     delete=False) as output:
        staged = Path(output.name)
        try:
            output.write(value + "\n")
            output.flush()
            staged.chmod(0o644)
            staged.replace(ORIENTATION_DIR / port)
        finally:
            staged.unlink(missing_ok=True)


def connected_hdmi(drm=DRM):
    outputs = set()
    for path in drm.glob("card*-HDMI-A-*/status"):
        name = path.parent.name.partition("-")[2]
        try:
            if name in PORTS.values() and path.read_text().strip() == "connected":
                outputs.add(name)
        except OSError:
            continue
    return outputs


def local_state(outputs, operation=None, target=None):
    if not outputs:
        return {}
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(7)
        client.connect(SOCKET)
        request = f"{target} {operation}" if operation else "status"
        client.sendall(request.encode("ascii") + b"\n")
        with client.makefile("rb") as response:
            state = json.loads(response.readline(256))
    modes = {key: state[name] for key, name in PORTS.items()
             if name in outputs and state.get(name) in POWER}
    if len(modes) > 1:
        modes[ALL] = "ON" if "ON" in modes.values() else "OFF"
    return modes


def logind(*args):
    return subprocess.check_output(["/usr/bin/loginctl", *args], text=True, timeout=1).strip()


def wayland_sockets():
    session = logind("show-seat", "seat0", "--property=ActiveSession", "--value")
    if not session:
        return
    details = dict(line.split("=", 1) for line in logind(
        "show-session", "--property=User", "--property=Type", "--property=Remote",
        "--", session).splitlines() if "=" in line)
    if details.get("Type") != "wayland" or details.get("Remote") != "no":
        return
    user = pwd.getpwuid(int(details["User"]))
    if not user.pw_uid:
        return
    runtime = Path("/run/user") / str(user.pw_uid)
    for endpoint in sorted(runtime.glob("wayland-*")):
        if not re.fullmatch(r"wayland-[0-9]+", endpoint.name):
            continue
        try:
            entry = endpoint.lstat()
        except OSError:
            continue
        if entry.st_uid == user.pw_uid and stat.S_ISSOCK(entry.st_mode):
            yield user, endpoint


def wlopm(user, endpoint, *args):
    return subprocess.check_output(["/usr/bin/wlopm", *args], text=True, timeout=1.5,
                                   stderr=subprocess.DEVNULL,
                                   user=user.pw_uid, group=user.pw_gid, extra_groups=[],
                                   env={"XDG_RUNTIME_DIR": str(endpoint.parent),
                                        "WAYLAND_DISPLAY": endpoint.name})


def read_modes(user, endpoint, outputs):
    modes = {}
    for line in wlopm(user, endpoint).splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0] in outputs and fields[1].upper() in POWER:
            modes[fields[0]] = fields[1].upper()
    return modes


def control(request, outputs):
    if not outputs or not Path("/usr/bin/wlopm").is_file():
        return {}
    command = request.split()
    if command != ["status"] and (len(command) != 2 or command[0] not in {*PORTS, ALL}
                                  or command[1] not in POWER):
        return {}
    for user, endpoint in wayland_sockets():
        try:
            modes = read_modes(user, endpoint, outputs)
        except subprocess.SubprocessError:
            continue
        if not modes:
            continue
        if command == ["status"]:
            return modes
        target, power = command
        if target == ALL and len(modes) != len(PORTS):
            continue
        names = sorted(modes) if target == ALL else [PORTS[target]]
        if any(name not in modes for name in names):
            continue
        args = [argument for name in names if modes[name] != power
                for argument in ("--" + power.lower(), name)]
        if args:
            try:
                wlopm(user, endpoint, *args)
            except subprocess.SubprocessError:
                logging.warning("Could not set HDMI output power")
            return read_modes(user, endpoint, outputs)
        return modes
    return {}


def main():
    request = sys.stdin.buffer.readline(64).decode("ascii", errors="replace")
    try:
        modes = control(request.strip(), connected_hdmi())
    except (OSError, KeyError, ValueError, subprocess.SubprocessError):
        modes = {}
    print(json.dumps(modes), flush=True)


if __name__ == "__main__":
    main()
