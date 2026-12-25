"""Install the plugin paired with the verified loader before MA starts."""
import hashlib
import io
import os
import re
from urllib.request import urlopen
import zipfile


RELEASE = re.compile(r"([0-9a-f]{40}):([0-9a-f]{64})")
ARCHIVES = "https://codeload.github.com/StefanWokusch/smart-fades-remote/zip/"


def fetch(request, timeout=5, limit=1024 * 1024):
    with urlopen(request, timeout=timeout) as response:
        body = response.read(limit + 1)
    if len(body) > limit:
        raise ValueError("Oversized download")
    return body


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


def start(data, pin, offline=False):
    version = os.environ.get("SF_PLUGIN_VERSION", "latest")
    install(data, pin if version == "latest" else version, offline=offline)
