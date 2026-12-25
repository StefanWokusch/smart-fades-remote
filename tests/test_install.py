"""Exercise the actual startup script without Docker or writes to the NAS."""
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch
import zipfile


ROOT = Path(__file__).resolve().parents[1]
STACK = (ROOT / "docker-stack.yml").read_text(encoding="utf-8")
REV = "b" * 40
PIN = REV + ":" + hashlib.sha256((ROOT / "install.py").read_bytes()).hexdigest()
LOADER = (ROOT / "bootstrap.py").read_bytes()
LABEL = "io.github.stefanwokusch.smart-fades.plugin"
SCRIPT = textwrap.dedent(STACK.split("      - |\n", 1)[1].split("      - /usr/local", 1)[0])
ARGS = ["/usr/local/bin/entrypoint.sh", "--data-dir", "/data", "--cache-dir", "/data/.cache"]
FILES = ["__init__.py", "dispatch.py", "manifest.json", "remote.py", "transport.py"]


def archive(rev=REV, corrupt=None, repo="smart-fades-remote"):
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as z:
        for name in ["install.py", *["smart_fades/" + f for f in FILES],
                     "sonic_analysis/__init__.py", "sonic_analysis/manifest.json",
                     "beat_detection/__init__.py", "beat_detection/manifest.json"]:
            data = (ROOT / name).read_bytes()
            if name == corrupt:
                data += b"\nraise Exception('tamper')\n"
            z.writestr(f"{repo}-{rev}/{name}", data)
    return raw.getvalue()


def registry(pin, indexed=True, loader=LOADER):
    """Minimal registry with content-addressed image metadata."""
    responses = {}

    def add(path, obj):
        body = json.dumps(obj).encode()
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        responses[path + "/" + digest] = body
        return digest

    config = add("blobs", {"config": {"Labels": {LABEL: pin, LABEL.replace(".plugin", ".loader"): hashlib.sha256(loader).hexdigest()}}})
    manifest = {"config": {"digest": config}}
    if indexed:
        manifest = {"manifests": [
            {"platform": {"os": "unknown"}},
            {"platform": {"os": "linux", "architecture": "amd64"},
             "digest": add("manifests", manifest)},
        ]}
    responses["manifests/file-v2"] = json.dumps(manifest).encode()
    return responses


class Installation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.storage = Path(temp.name)
        self.target = self.storage / "music_assistant/providers/smart_fades"
        self.sonic = self.target.parent / "sonic_analysis"
        self.original()

    def original(self):
        self.sonic.mkdir(parents=True, exist_ok=True)
        (self.sonic / "manifest.json").write_bytes(b"stock")
        (self.sonic / "vendored_clap.py").write_bytes(b"stock helper")
        self.target.mkdir(parents=True, exist_ok=True)
        (self.target / "manifest.json").write_bytes(b"stock")
        (self.target / "provider.py").write_bytes(b"stock")

    def start(self, response=None, pin=PIN, metadata=None, loader=LOADER):
        script = SCRIPT.replace('Path("/data")', "Path(" + repr(str(self.storage)) + ")")
        requests = []
        self.loaders = []
        if metadata is None and pin != "latest":
            metadata = registry(PIN)

        def download(request, timeout):
            url = request if isinstance(request, str) else request.full_url
            if url.endswith("/bootstrap.py"):
                self.loaders.append(url)
                return io.BytesIO(loader)
            if url.startswith("https://ghcr.io/token?"):
                if metadata is None:
                    raise OSError("offline")
                return io.BytesIO(b'{"token":"test"}')
            if url.startswith("https://ghcr.io/v2/stefanwokusch/smart-fades-worker/"):
                return io.BytesIO(metadata[url.split("smart-fades-worker/")[1]])
            requests.append(url)
            if response is None:
                raise OSError("offline")
            return io.BytesIO(response)

        with patch.dict(os.environ, SF_PLUGIN_VERSION=pin), \
                patch.object(sys, "argv", ["-c", *ARGS]), \
                patch("sysconfig.get_path", return_value=str(self.storage)), \
                patch("urllib.request.urlopen", side_effect=download), patch("os.execv") as start:
            exec(script, {"__name__": "__main__"})
            start.assert_called_once_with(ARGS[0], ARGS)
            self.requests = requests
            return len(requests)

    def test_renamed_archive(self):
        self.start(archive(repo="music-assistant-remote-analysis"))
        self.verify()

    def verify(self):
        for name in ("__init__.py", "manifest.json"):
            self.assertEqual((self.target.parent / "beat_detection" / name).read_bytes(),
                             (ROOT / "beat_detection" / name).read_bytes())
            self.assertEqual((self.sonic / name).read_bytes(), (ROOT / "sonic_analysis" / name).read_bytes())
        self.assertEqual((self.sonic / "vendored_clap.py").read_bytes(), b"stock helper")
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
        for name in ["install.py", "smart_fades/remote.py", "sonic_analysis/__init__.py"]:
            self.start(archive(corrupt=name))
            self.assertEqual((self.target / "manifest.json").read_bytes(), b"stock")
            self.assertFalse(list(self.storage.glob("*.zip")))

    def test_preserve_unmanaged_provider(self):
        existing = self.target.parent / "beat_detection"
        existing.mkdir()
        (existing / "manifest.json").write_bytes(b"other")
        self.start(archive())
        self.assertEqual((existing / "manifest.json").read_bytes(), b"other")
        self.assertEqual((self.target / "manifest.json").read_bytes(), b"stock")

    def test_third_provider_failure_restores_all(self):
        rename = Path.rename
        def fail_second(path, dest):
            if path.parent.name == "new" and path.name == "sonic_analysis":
                raise OSError("Unable to install Sonic")
            return rename(path, dest)
        with patch.object(Path, "rename", fail_second):
            self.start(archive())
        self.assertFalse((self.target.parent / "beat_detection").exists())
        for folder in (self.sonic, self.target):
            self.assertEqual((folder / "manifest.json").read_bytes(), b"stock")
        self.assertTrue((self.target / "provider.py").exists())
        self.assertTrue((self.sonic / "vendored_clap.py").exists())

    def test_missing_download_starts_original(self):
        self.assertEqual(self.start(), 1)
        self.assertEqual((self.target / "manifest.json").read_bytes(), b"stock")

    def test_stack(self):
        self.assertIn('SF_PLUGIN_VERSION: "${SF_PLUGIN_VERSION:-latest}"', STACK)
        self.assertEqual(STACK.count("smart-fades-worker:file-v2"), 2)
        self.assertNotIn(hashlib.sha256(LOADER).hexdigest(), SCRIPT)
        self.assertNotRegex(SCRIPT, r"/[0-9a-f]{40}/bootstrap")
        self.assertNotIn(PIN, STACK)

    def test_latest_upgrade_and_offline(self):
        self.assertEqual(self.start(archive(), "latest", registry(PIN)), 1)
        self.assertTrue(self.requests[0].endswith("/zip/" + REV))
        self.verify()
        self.assertEqual(self.start(None, "latest", registry(PIN)), 0)
        new = "a" * 40
        newer = PIN.replace(REV + ":", new + ":")
        self.assertEqual(self.start(archive(new), "latest", registry(newer, False)), 1)
        self.assertTrue(self.requests[0].endswith("/zip/" + new))
        self.verify()
        self.original()
        (self.storage / f".smart-fades-{REV}.zip").unlink()
        self.assertEqual(self.start(None, "latest", loader=b""), 0)
        self.verify()

    def test_failed_upgrade_keeps_verified_version(self):
        self.start(archive(), "latest", registry(PIN))
        other = "a" * 40
        newer = PIN.replace(REV + ":", other + ":")
        for download, meta in [(None, registry(newer)), (archive(other, "install.py"), registry(newer)),
                               (archive(other, "smart_fades/remote.py"), registry(newer)),
                               (None, registry("broken"))]:
            self.original()
            self.start(download, "latest", meta)
            self.verify()
            self.assertEqual((self.storage / ".smart-fades-file-v2.release").read_text().split()[0], PIN)

    def test_corrupt_metadata_and_loader(self):
        meta = registry(PIN)
        meta[next(key for key in meta if key.startswith("blobs/"))] += b" "
        self.assertEqual(self.start(archive(), "latest", meta), 0)
        self.assertEqual((self.target / "manifest.json").read_bytes(), b"stock")
        for path in self.storage.glob(".smart-fades-loader-*"):
            path.write_bytes(b"invalid")
        self.assertEqual(self.start(archive(), "latest", registry(PIN), loader=b"invalid"), 0)
        self.assertEqual((self.target / "manifest.json").read_bytes(), b"stock")

    def test_loader_changes_with_release_and_recovers_offline(self):
        self.start(archive(), "latest", registry(PIN))
        self.assertEqual(len(self.loaders), 1)
        self.assertTrue(self.loaders[0].endswith("/" + REV + "/bootstrap.py"))
        other = "a" * 40
        newer = PIN.replace(REV + ":", other + ":")
        updated = LOADER + b"\n# new loader\n"
        meta = registry(newer, loader=updated)
        self.original()
        self.start(archive(other), "latest", meta, loader=b"invalid")
        self.verify()
        self.assertEqual(self.requests, [])
        self.start(archive(other), "latest", meta, loader=updated)
        self.assertTrue(self.loaders[0].endswith("/" + other + "/bootstrap.py"))
        self.assertEqual((self.storage / ".smart-fades-file-v2.release").read_text().split(),
                         [newer, hashlib.sha256(updated).hexdigest()])
        self.original()
        self.start(None, "latest")
        self.assertEqual(self.loaders, [])
        self.verify()
        self.original()
        (self.storage / (".smart-fades-loader-" + hashlib.sha256(updated).hexdigest())).write_bytes(b"bad")
        self.start(None, "latest")
        self.assertEqual((self.target / "manifest.json").read_bytes(), b"stock")

    def test_corrupt_archive_recovers(self):
        self.start(archive(), "latest", registry(PIN))
        (self.storage / f".smart-fades-{REV}.zip").write_bytes(b"broken")
        self.assertEqual(self.start(archive(), "latest", registry(PIN)), 1)
        self.original()
        self.start(None, "latest")
        self.verify()


if __name__ == "__main__":
    unittest.main()
