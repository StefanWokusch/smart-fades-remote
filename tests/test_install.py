"""Exercise the actual startup script without Docker or writes to the NAS."""
import hashlib
import io
import os
from pathlib import Path
import re
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch
import zipfile


ROOT = Path(__file__).resolve().parents[1]
STACK = (ROOT / "docker-stack.yml").read_text(encoding="utf-8")
PIN = re.search(r"SF_PLUGIN_VERSION: .*?([0-9a-f]{40}:[0-9a-f]{64})", STACK)[1]
REV = PIN.split(":")[0]
SCRIPT = textwrap.dedent(STACK.split("      - |\n", 1)[1].split("      - /usr/local", 1)[0])
ARGS = ["/usr/local/bin/entrypoint.sh", "--data-dir", "/data", "--cache-dir", "/data/.cache"]
FILES = ["__init__.py", "dispatch.py", "manifest.json", "remote.py", "transport.py"]


def archive(rev=REV, corrupt=None):
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as z:
        for name in ["install.py", *["smart_fades/" + f for f in FILES]]:
            data = (ROOT / name).read_bytes()
            if name == corrupt:
                data += b"\nraise Exception('tamper')\n"
            z.writestr(f"smart-fades-remote-{rev}/{name}", data)
    return raw.getvalue()


class Installation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.storage = Path(temp.name)
        self.target = self.storage / "music_assistant/providers/smart_fades"
        self.original()

    def original(self):
        self.target.mkdir(parents=True, exist_ok=True)
        (self.target / "manifest.json").write_bytes(b"stock")
        (self.target / "provider.py").write_bytes(b"stock")

    def start(self, response=None, pin=PIN):
        # Redirect only the persistent directory, leaving pathlib intact.
        script = SCRIPT.replace('"/data/.smart-fades-"', repr(str(self.storage / ".smart-fades-")))
        self.assertNotIn("/data/", script)
        with patch.dict(os.environ, SF_PLUGIN_VERSION=pin), \
                patch.object(sys, "argv", ["-c", *ARGS]), \
                patch("sysconfig.get_path", return_value=str(self.storage)), \
                patch("urllib.request.urlopen") as get, patch("os.execv") as start:
            if response is None:
                get.side_effect = OSError("offline")
            else:
                get.return_value = io.BytesIO(response)
            exec(script, {"__name__": "__main__"})
            start.assert_called_once_with(ARGS[0], ARGS)
            return get.call_count

    def verify(self):
        self.assertEqual(sorted(f.name for f in self.target.iterdir()), sorted(FILES))
        for name in FILES:
            self.assertEqual((self.target / name).read_bytes(), (ROOT / "smart_fades" / name).read_bytes())

    def test_initial_and_offline(self):
        self.assertEqual(self.start(archive()), 1)
        self.verify()
        self.original()
        self.assertEqual(self.start(), 0)
        self.verify()

    def test_version_change_and_rollback(self):
        self.start(archive())
        other = "a" * 40
        pin = other + ":" + PIN.split(":")[1]
        self.assertEqual(self.start(archive(other), pin), 1)
        self.verify()
        self.assertEqual(self.start(None, pin), 0)
        self.assertEqual(self.start(), 0)
        self.verify()

    def test_invalid_installer_and_provider(self):
        for name in ["install.py", "smart_fades/remote.py"]:
            self.start(archive(corrupt=name))
            self.assertEqual((self.target / "manifest.json").read_bytes(), b"stock")
            self.assertFalse(list(self.storage.glob("*.zip")))

    def test_missing_download_starts_original(self):
        self.assertEqual(self.start(), 1)
        self.assertEqual((self.target / "manifest.json").read_bytes(), b"stock")

    def test_pin(self):
        self.assertEqual(hashlib.sha256((ROOT / "install.py").read_bytes()).hexdigest(), PIN.split(":")[1])


if __name__ == "__main__":
    unittest.main()
