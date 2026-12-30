"""Collect Raspberry Pi and Linux diagnostics without elevated privileges."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess

PACKAGE_STATE = Path("/var/lib/pi-mqtt-host/packages.json")


def read(path):
    try:
        return Path(path).read_text().strip().rstrip("\0")
    except OSError:
        return ""


def number(path, scale=1):
    try:
        return round(int(read(path)) / scale, 2)
    except ValueError:
        return None


def command(*args):
    try:
        return subprocess.run(args, timeout=4, check=False, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def ip(*args):
    try:
        return json.loads(command("/usr/sbin/ip", "-j", *args))
    except ValueError:
        return None


def network():
    links = ip("address", "show", "up")
    routes4 = ip("-4", "route", "show", "default")
    routes6 = ip("-6", "route", "show", "default")
    interfaces = {}
    for link in links or []:
        interface = link.get("ifname")
        if not interface or interface == "lo":
            continue
        interfaces[interface] = [
            {"family": item["family"], "address": item["local"], "prefix": item["prefixlen"]}
            for item in link.get("addr_info", []) if item.get("scope") == "global"
        ]

    def primary(routes, family):
        route = min(routes or [], key=lambda entry: entry.get("metric", 0), default={})
        device = route.get("dev")
        addresses = [item["address"] for item in interfaces.get(device, []) if item["family"] == family]
        if not addresses:
            addresses = [item["address"] for items in interfaces.values() for item in items
                         if item["family"] == family]
        return route, route.get("prefsrc") or next(iter(addresses), None)

    route4, ipv4 = primary(routes4, "inet")
    route6, ipv6 = primary(routes6, "inet6")
    wifi = {}
    for line in read("/proc/net/wireless").splitlines()[2:]:
        device, _, values = line.partition(":")
        fields = values.split()
        if len(fields) >= 3:
            try:
                wifi[device.strip()] = int(float(fields[2]))
            except ValueError:
                continue
    device = route4.get("dev") or route6.get("dev")
    return {"ipv4": ipv4, "ipv6": ipv6, "default_interface": device,
            "gateway_ipv4": route4.get("gateway"), "gateway_ipv6": route6.get("gateway"),
            "wifi_signal": wifi.get(device, next(iter(wifi.values()), None)),
            "network_details": {"addresses": interfaces, "wifi_dbm": wifi}}


def hardware():
    temperature = None
    for zone in sorted(Path("/sys/class/thermal").glob("thermal_zone*")):
        if read(zone / "type") in {"cpu-thermal", "cpu_thermal", "bcm2835_thermal"}:
            temperature = number(zone / "temp", 1000)
            break
    if temperature is None:
        temperature = number("/sys/class/thermal/thermal_zone0/temp", 1000)

    alarm = fan = None
    for hwmon in sorted(Path("/sys/class/hwmon").glob("hwmon*")):
        if read(hwmon / "name") == "rpi_volt":
            alarm = number(hwmon / "in0_lcrit_alarm")
        if read(hwmon / "name") in {"pwmfan", "pwm_fan"}:
            fan = number(hwmon / "fan1_input")
    return {"cpu_temperature": temperature, "fan_rpm": fan,
            "undervoltage": bool(alarm) if alarm is not None else None}


def services_state(services):
    if not services:
        return {}
    output = command("/usr/bin/systemctl", "show", "--property=Id,ActiveState,LoadState",
                     "--", *services)
    result = {}
    for block in output.split("\n\n"):
        fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if "Id" in fields:
            result[fields["Id"]] = ("not-found" if fields.get("LoadState") == "not-found"
                                    else fields.get("ActiveState"))
    # Aliases can resolve to a different Id. Query only the unmatched names.
    for service in services:
        if service not in result:
            output = command("/usr/bin/systemctl", "show", "--property=ActiveState", "--value",
                             "--", service)
            result[service] = output or None
    return {service: result[service] for service in services}


def packages_state():
    status = {"package_status": "waiting", "packages_pending": None,
              "packages_checked": None, "package_details": {"packages": []}}
    try:
        result = json.loads(PACKAGE_STATE.read_text())
    except (OSError, ValueError):
        return status
    for key in ("package_status", "packages_pending", "packages_checked"):
        status[key] = result.get(key)
    status["package_details"]["packages"] = result.get("packages", [])
    return status


class Collector:
    def __init__(self):
        self.previous_cpu = None
        self.model = read("/proc/device-tree/model") or "Linux"

    def collect(self, services):
        stat = read("/proc/stat").splitlines()
        cpu = [int(field) for field in stat[0].split()[1:9]]
        total, idle = sum(cpu), cpu[3] + cpu[4]
        usage = None
        if self.previous_cpu:
            previous_total, previous_idle = self.previous_cpu
            if total > previous_total:
                usage = round(100 * min(1, max(0, 1 - (idle - previous_idle) / (total - previous_total))), 1)
        self.previous_cpu = total, idle
        boot = int(next(line.split()[1] for line in stat if line.startswith("btime ")))
        memory = {}
        for line in read("/proc/meminfo").splitlines():
            key, _, value = line.partition(":")
            if key in {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}:
                memory[key] = int(value.split()[0])
        disk = shutil.disk_usage("/")
        files = os.statvfs("/")
        os_name = next((line.partition("=")[2].strip('"') for line in
                        read("/etc/os-release").splitlines() if line.startswith("PRETTY_NAME=")), None)
        service_states = services_state(services)
        return {
            "hostname": socket.gethostname(),
            "model": self.model,
            "os": os_name,
            "kernel": platform.release(),
            "architecture": platform.machine(),
            "boot_time": datetime.fromtimestamp(boot, timezone.utc).isoformat(),
            "uptime": int(float(read("/proc/uptime").split()[0])),
            "cpu_usage": usage,
            "load_1m": os.getloadavg()[0],
            "memory_available": round(memory["MemAvailable"] / 1024),
            "memory_usage": round(100 * (1 - memory["MemAvailable"] / memory["MemTotal"]), 1),
            "swap_used": round((memory["SwapTotal"] - memory["SwapFree"]) / 1024),
            "disk_free": round(disk.free / 1024**3, 2),
            "disk_usage": round(100 * disk.used / (disk.used + disk.free), 1),
            "disk_inode_usage": round(100 * (1 - files.f_ffree / files.f_files), 1) if files.f_files else None,
            "reboot_required": Path("/run/reboot-required").exists(),
            "failed_units": len(command("/usr/bin/systemctl", "list-units", "--state=failed",
                                        "--no-legend", "--plain", "--no-pager").splitlines()),
            "service_health": sum(value != "active" for value in service_states.values()) if services else None,
            "service_details": {"services": service_states},
            **network(),
            **hardware(),
            **packages_state(),
        }
