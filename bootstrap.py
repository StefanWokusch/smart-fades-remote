"""Install the plugin paired with the verified loader before MA starts."""
import hashlib
import io
import os
import re
from urllib.error import HTTPError
from urllib.request import urlopen
import zipfile


RELEASE = re.compile(r"([0-9a-f]{40}):([0-9a-f]{64})")
REPOS = ("music-assistant-remote-analysis", "smart-fades-remote")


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
            roots = [f"{repo}-{rev}/" for repo in REPOS]
            root, = [r for r in roots if r + "install.py" in archive.namelist()]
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
    for repo in REPOS:
        url = f"https://codeload.github.com/StefanWokusch/{repo}/zip/{rev}"
        try:
            body = fetch(url, timeout=20, limit=4194304)
        except HTTPError as error:
            if error.code != 404 or repo == REPOS[-1]:
                raise
            continue
        run(body)
        return


def start(data, pin, offline=False):
    version = os.environ.get("SF_PLUGIN_VERSION", "latest")
    install(data, pin if version == "latest" else version, offline=offline)
