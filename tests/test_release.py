from pathlib import Path
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import release


class ReleaseTests(unittest.TestCase):
    def test_numeric_version_order_and_prerelease_rejection(self):
        self.assertGreater(release.version_tuple("1.10.0"), release.version_tuple("1.2.9"))
        for invalid in ("v1.0.1", "1.0.1-rc.1", "01.2.3", "../../bad"):
            with self.assertRaises(ValueError):
                release.version_tuple(invalid)

    def test_archive_rejects_symlinks_and_traversal(self):
        for name, kind in (("pi-mqtt/../../bad", tarfile.REGTYPE),
                           ("pi-mqtt/linked", tarfile.SYMTYPE)):
            with TemporaryDirectory() as folder:
                root = Path(folder)
                bundle = root / "release.tar.gz"
                member = tarfile.TarInfo(name)
                member.type = kind
                member.linkname = "/etc/passwd"
                with tarfile.open(bundle, "w:gz") as archive:
                    archive.addfile(member)
                with self.assertRaises(ValueError):
                    release.extract(bundle, root)

    def test_verified_bundle_must_match_requested_version(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            src = root / "src"
            src.mkdir()
            (src / "VERSION").write_text("1.0.1\n")
            bundle = root / "fixture.tar.gz"
            with tarfile.open(bundle, "w:gz") as archive:
                archive.add(src, arcname="pi-mqtt")
            key, public, signature = (root / name for name in ("key.pem", "public.pem", "release.sig"))
            subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt",
                            "rsa_keygen_bits:2048", "-out", key], check=True,
                           stderr=subprocess.DEVNULL)
            subprocess.run(["openssl", "pkey", "-in", key, "-pubout", "-out", public], check=True)
            subprocess.run(["openssl", "dgst", "-sha256", "-sign", key, "-out", signature, bundle],
                           check=True)
            for version, contents in (("1.0.1", bundle.read_bytes() + b"bad"),
                                       ("1.0.2", bundle.read_bytes()),
                                       ("1.0.1", bundle.read_bytes())):
                work = root / f"case-{len(list(root.iterdir()))}"
                work.mkdir()
                with patch.object(release, "KEY", public), patch.object(
                    release, "download", side_effect=[contents, signature.read_bytes()]
                ):
                    if contents.endswith(b"bad"):
                        with self.assertRaises(subprocess.CalledProcessError):
                            release.candidate(version, work)
                    elif version != "1.0.1":
                        with self.assertRaisesRegex(ValueError, "does not match"):
                            release.candidate(version, work)
                    else:
                        self.assertEqual(release.installed_version(release.candidate(version, work)), version)

    def test_failed_install_restores_runtime_and_units(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            lib, state, units, src = (root / name for name in ("lib", "state", "units", "src"))
            for path in (lib, state, units, src):
                path.mkdir()
            rule = root / "rule"
            rule.write_text("before")
            (lib / "VERSION").write_text("1.0.1")
            (lib / "existing.py").write_text("before")
            (units / "pi-mqtt.service").write_text("before")
            (src / "systemd").mkdir()
            (src / "systemd" / "pi-mqtt.service").write_text("candidate")
            installer = src / "install.sh"
            installer.write_text(f'printf candidate > "{lib}/existing.py"\n'
                                 f'printf candidate > "{units}/pi-mqtt.service"\nexit 1\n')
            backup = state / "backup"
            with patch.multiple(release, LIB=lib, STATE=state, BACKUP=backup, UNIT_DIR=units,
                                RULE=rule, REPORT=state / "report.json"), \
                 patch.object(release, "candidate", return_value=src), patch.object(release, "systemctl"):
                with self.assertRaises(subprocess.CalledProcessError):
                    release.install("1.0.2")
            self.assertEqual((lib / "existing.py").read_text(), "before")
            self.assertEqual((units / "pi-mqtt.service").read_text(), "before")
            self.assertFalse(backup.exists())


if __name__ == "__main__":
    unittest.main()
