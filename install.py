"""Install this release from the in-memory GitHub archive. Runs before Music Assistant."""
from hashlib import sha256
from pathlib import Path
import shutil
import sysconfig
import tempfile


NAMES = ("__init__.py", "dispatch.py", "manifest.json", "remote.py", "transport.py")
# Digest of the five provider files, independent of GitHub ZIP compression.
EXPECTED = "ab00d66d44d0b0b1c68ca806ace419da9e8676c2b042a76bf17d2e5b34cb2941"


def checksum(files):
    return sha256(b"".join(sha256(files[name]).digest() for name in NAMES)).hexdigest()


def install(archive, root, cache, raw):
    target = Path(sysconfig.get_path("purelib")) / "music_assistant/providers/smart_fades"
    if target.is_mount() or not (target / "manifest.json").is_file():
        raise RuntimeError("Missing or mounted Smart Fades provider")
    files = {}
    for name in NAMES:
        info = archive.getinfo(root + "smart_fades/" + name)
        if info.file_size > 524288:
            raise ValueError("Oversized plugin file")
        files[name] = archive.read(info)
    if checksum(files) != EXPECTED:
        raise ValueError("Plugin checksum mismatch")

    cached = cache.exists() and cache.read_bytes() == raw
    if not cached:
        with tempfile.TemporaryDirectory(dir=cache.parent) as temp:
            path = Path(temp) / "download.zip"
            path.write_bytes(raw)
            path.replace(cache)

    # Stage outside the scanned providers directory. OverlayFS may require
    # a copy instead of a directory rename for files in the original image.
    with tempfile.TemporaryDirectory(dir=target.parent.parent) as temp:
        new, old = Path(temp) / "new", Path(temp) / "old"
        new.mkdir()
        for name, body in files.items():
            (new / name).write_bytes(body)
        shutil.move(str(target), str(old))
        try:
            new.rename(target)
        except Exception:
            old.rename(target)
            raise
    print("Smart Fades Remote installed from", "cache" if cached else "GitHub", root, flush=True)


if __name__ == "bootstrap":
    install(archive, root, cache, raw)
elif __name__ == "__main__":
    # Maintainer check. Produces the release pin without installing anything.
    import subprocess
    folder = Path(__file__).parent
    actual = checksum({name: (folder / "smart_fades" / name).read_bytes() for name in NAMES})
    if actual != EXPECTED:
        raise SystemExit("Set EXPECTED to " + actual)
    rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=folder, text=True).strip()
    print(rev + ":" + sha256(Path(__file__).read_bytes()).hexdigest())
