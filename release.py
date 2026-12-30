"""Check GitHub and install signed Pi MQTT releases."""

import fcntl
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.parse import urlsplit

from settings import load

REPO = "rogii/pi-mqtt"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
WEB = f"https://github.com/{REPO}/releases"
LIB = Path("/usr/local/lib/pi-mqtt")
STATE = Path("/var/lib/pi-mqtt-host")
REPORT = STATE / "release.json"
BACKUP = STATE / "release-rollback"
KEY = Path("/etc/pi-mqtt/release-key.pem")
UNIT_DIR = Path("/etc/systemd/system")
RULE = Path("/etc/polkit-1/rules.d/49-pi-mqtt.rules")
VERSION = r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})"
SYSTEMCTL = "/usr/bin/systemctl"


def version_tuple(version):
    if not isinstance(version, str) or not re.fullmatch(VERSION, version):
        raise ValueError("Invalid production version")
    return tuple(map(int, version.split(".")))


def installed_version(root=LIB):
    return (root / "VERSION").read_text().strip()


def status(version):
    try:
        info = json.loads(REPORT.read_text())
    except (OSError, ValueError):
        info = {}
    return {"installed_version": version, "latest_version": info.get("latest_version") or version,
            "in_progress": info.get("in_progress", False),
            "release_url": info.get("release_url", WEB),
            "release_summary": info.get("release_summary", "Waiting for the first GitHub release check.")}


def report(summary, latest=None, in_progress=False):
    data = {"latest_version": latest, "in_progress": in_progress,
            "release_summary": summary, "release_url": f"{WEB}/tag/v{latest}" if latest else WEB}
    with tempfile.NamedTemporaryFile(mode="w", dir=STATE, delete=False) as output:
        json.dump(data, output)
        os.fchmod(output.fileno(), 0o644)
    os.replace(output.name, REPORT)


class ReleaseRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        address = urlsplit(newurl)
        if (address.scheme != "https" or address.hostname not in
                {"github.com", "api.github.com", "release-assets.githubusercontent.com",
                 "objects.githubusercontent.com"}):
            raise ValueError("Unexpected GitHub release redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url, limit):
    request = Request(url, headers={"User-Agent": "pi-mqtt-release-updater",
                                    "Accept": "application/vnd.github+json" if url == API else "*/*"})
    with build_opener(ReleaseRedirect()).open(request, timeout=15) as response:
        payload = response.read(limit + 1)
    if len(payload) > limit:
        raise ValueError("GitHub release response exceeds its size limit")
    return payload


def latest_release():
    try:
        release = json.loads(download(API, 512 * 1024))
    except HTTPError as error:
        if error.code == 404:
            return None
        raise
    tag = release["tag_name"]
    if (release.get("draft") or release.get("prerelease") or not isinstance(tag, str)
            or not tag.startswith("v")):
        raise ValueError("Expected a published production release")
    version = tag[1:]
    version_tuple(version)
    name = f"pi-mqtt-{tag}.tar.gz"
    assets = {asset["name"] for asset in release["assets"]}
    if not {name, name + ".sig"}.issubset(assets):
        raise ValueError("GitHub release is missing the signed installer archive")
    return version


def extract(bundle, directory):
    members = 0
    size = 0
    with tarfile.open(bundle, "r:gz") as archive:
        for member in archive:
            members += 1
            size += member.size
            path = PurePosixPath(member.name)
            if (members > 300 or size > 16 * 1024 * 1024 or path.is_absolute()
                    or not path.parts or path.parts[0] != "pi-mqtt" or ".." in path.parts
                    or not (member.isdir() or member.isfile())):
                raise ValueError("Invalid release archive entry")
            target = directory.joinpath(*path.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
    return directory / "pi-mqtt"


def candidate(version, directory):
    name = f"pi-mqtt-v{version}.tar.gz"
    url = f"{WEB}/download/v{version}/{name}"
    bundle, signature = directory / name, directory / (name + ".sig")
    bundle.write_bytes(download(url, 8 * 1024 * 1024))
    signature.write_bytes(download(url + ".sig", 8192))
    subprocess.run(["/usr/bin/openssl", "dgst", "-sha256", "-verify", KEY, "-signature",
                    signature, bundle], check=True, timeout=10)
    source = extract(bundle, directory)
    if installed_version(source) != version:
        raise ValueError("The signed archive version does not match the GitHub tag")
    return source


def systemctl(*args, check=True):
    return subprocess.run([SYSTEMCTL, *args], check=check, timeout=30)


def snapshot(source):
    paths = [LIB, RULE]
    paths.extend(UNIT_DIR / unit.name for unit in sorted((source / "systemd").iterdir())
                 if unit.suffix in {".service", ".socket", ".timer"})
    pending = Path(tempfile.mkdtemp(prefix="release-backup-", dir=STATE))
    try:
        saved = {}
        for index, path in enumerate(paths):
            item = pending / str(index)
            if path.is_dir():
                shutil.copytree(path, item, symlinks=True)
            elif path.exists():
                shutil.copy2(path, item)
            saved[str(path)] = item.name if item.exists() else None
        (pending / "paths.json").write_text(json.dumps(saved))
        pending.rename(BACKUP)
    finally:
        if pending.exists():
            shutil.rmtree(pending)


def discard_snapshot():
    if BACKUP.exists():
        with tempfile.TemporaryDirectory(prefix="release-cleanup-", dir=STATE) as folder:
            BACKUP.rename(Path(folder) / "old")


def restore(restart):
    if not BACKUP.is_dir():
        return
    paths = json.loads((BACKUP / "paths.json").read_text())
    if restart:
        systemctl("stop", "pi-mqtt.service", check=False)
    for name, copy in paths.items():
        path = Path(name)
        if copy is None:
            if path.parent == UNIT_DIR and path.exists():
                systemctl("disable", "--now", path.name, check=False)
            path.unlink(missing_ok=True)
        elif (BACKUP / copy).is_dir():
            if path.exists():
                shutil.rmtree(path)
            shutil.copytree(BACKUP / copy, path, symlinks=True)
        else:
            shutil.copy2(BACKUP / copy, path)
    systemctl("daemon-reload")
    if restart:
        systemctl("start", "pi-mqtt.service")
    discard_snapshot()


def install(version):
    report("Downloading and verifying the signed Pi MQTT release.", version, in_progress=True)
    with tempfile.TemporaryDirectory(prefix="release-", dir=STATE) as folder:
        source = candidate(version, Path(folder))
        snapshot(source)
        try:
            subprocess.run(["/bin/bash", source / "install.sh"], check=True, timeout=300)
            time.sleep(3)
            systemctl("is-active", "--quiet", "pi-mqtt.service")
            if installed_version() != version:
                raise ValueError("The installer did not activate the requested version")
        except (OSError, ValueError, subprocess.SubprocessError):
            restore(restart=True)
            raise
        discard_snapshot()
    report(f"Pi MQTT {version} installed.", version)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    action, = sys.argv[1:]
    if action not in {"check", "install", "recover", "recover-online"}:
        raise SystemExit("Unknown Pi MQTT release action")
    if action == "install" and "release_install" not in load()["actions"]:
        raise SystemExit("Remote Pi MQTT release installation is disabled")
    STATE.mkdir(mode=0o755, exist_ok=True)
    with (STATE / "action.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Another Pi maintenance action is running")
        if action.startswith("recover"):
            if BACKUP.is_dir():
                restore(restart=action == "recover-online")
                report("The interrupted release installation was rolled back.")
            elif status(installed_version())["in_progress"]:
                report("The release operation was interrupted. See the systemd journal.")
            return
        selected = None
        try:
            selected = latest_release()
            if selected is None or version_tuple(selected) <= version_tuple(installed_version()):
                report("Pi MQTT is up to date." if selected else "No production release is published.")
            elif action == "check":
                report(f"Pi MQTT {selected} is available.", selected)
            else:
                install(selected)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, tarfile.TarError):
            logging.exception("Pi MQTT release operation failed")
            report("Pi MQTT release operation failed. See the systemd journal.", selected)
            raise SystemExit(1)


if __name__ == "__main__":
    main()
