"""Resolve the current plugin from the public worker image before MA starts."""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.request import Request, urlopen
import zipfile


IMAGE = "stefanwokusch/smart-fades-worker"
CHANNEL = "file-v2"
LABEL = "io.github.stefanwokusch.smart-fades.plugin"
RELEASE = re.compile(r"([0-9a-f]{40}):([0-9a-f]{64})")
ARCHIVES = "https://codeload.github.com/StefanWokusch/smart-fades-remote/zip/"
ACCEPT = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))


def fetch(request, timeout=5, limit=1024 * 1024):
    with urlopen(request, timeout=timeout) as response:
        body = response.read(limit + 1)
    if len(body) > limit:
        raise ValueError("Oversized download")
    return body


def latest():
    """Read only the manifest and image config, never worker layers."""
    token = json.loads(fetch(f"https://ghcr.io/token?service=ghcr.io&scope=repository:{IMAGE}:pull"))["token"]

    def metadata(path, ref):
        if ref != CHANNEL and not re.fullmatch(r"sha256:[0-9a-f]{64}", ref):
            raise ValueError("Invalid image digest")
        req = Request(f"https://ghcr.io/v2/{IMAGE}/{path}/{ref}", headers={"Accept": ACCEPT})
        req.add_unredirected_header("Authorization", "Bearer " + token)
        body = fetch(req)
        if ref != CHANNEL and ref != "sha256:" + hashlib.sha256(body).hexdigest():
            raise ValueError("Image metadata checksum mismatch")
        return json.loads(body)

    manifest = metadata("manifests", CHANNEL)
    if "manifests" in manifest:
        linux = next(item for item in manifest["manifests"]
                     if item.get("platform", {}).get("os") == "linux"
                     and item["platform"].get("architecture") == "amd64")
        manifest = metadata("manifests", linux["digest"])
    config = metadata("blobs", manifest["config"]["digest"])
    return config["config"]["Labels"][LABEL]


def install(data, pin, offline=False):
    match = RELEASE.fullmatch(pin)
    if not match:
        raise ValueError("Invalid plugin version")
    rev, sha = match.groups()
    path = data / f".smart-fades-{rev}.zip"

    def run(body):
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            root = f"smart-fades-remote-{rev}/"
            code = archive.read(root + "install.py")
            if hashlib.sha256(code).hexdigest() != sha:
                raise ValueError("Invalid installer checksum")
            exec(code, dict(__name__="bootstrap", archive=archive, root=root, cache=path, raw=body))

    if path.exists() or offline:
        try:
            run(path.read_bytes())
            return
        except (ValueError, KeyError, zipfile.BadZipFile):
            if offline:
                raise
    run(fetch(ARCHIVES + rev, timeout=20, limit=4194304))


def start(data):
    version = os.environ.get("SF_PLUGIN_VERSION", "latest")
    if version != "latest":
        install(data, version)
        return
    last = data / f".smart-fades-{CHANNEL}.last"
    try:
        pin = latest()
        install(data, pin)
    except Exception as error:
        print("Smart Fades Remote update failed:", error, flush=True)
        if not last.exists():
            raise
        install(data, last.read_text(encoding="ascii"), offline=True)
        return
    try:
        with tempfile.TemporaryDirectory(dir=data) as temp:
            path = Path(temp) / "version"
            path.write_text(pin, encoding="ascii")
            path.replace(last)
    except OSError as error:
        print("Smart Fades Remote cannot remember version:", error, flush=True)
