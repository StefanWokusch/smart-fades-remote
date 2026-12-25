"""Install this release from the verified provider archive. Runs before Music Assistant."""
from hashlib import sha256
from os.path import ismount
from pathlib import Path
import shutil
import sysconfig
import tempfile


PROVIDERS = {
    "smart_fades": ("__init__.py", "dispatch.py", "manifest.json", "remote.py", "transport.py"),
    "beat_detection": ("__init__.py", "manifest.json"),
    "sonic_analysis": ("__init__.py", "manifest.json"),
}
NAMES = tuple(f"{domain}/{name}" for domain, names in PROVIDERS.items() for name in names)
# Digest of all provider packages, independent of ZIP compression.
EXPECTED = "449027ecd77680102f77be41dbc28f4e5fc758cfe1da2d080df41b171e97a748"


def checksum(files):
    return sha256(b"".join(sha256(files[name]).digest() for name in NAMES)).hexdigest()


def install(archive, root, cache, raw):
    base = Path(sysconfig.get_path("purelib")) / "music_assistant/providers"
    for domain in PROVIDERS:
        target = base / domain
        if domain == "beat_detection":
            if target.is_symlink() or (target.exists() and
                    (ismount(target) or not (target / ".remote-managed").is_file())):
                raise RuntimeError("Refusing to overwrite an unrelated beat_detection provider")
            continue
        if ismount(target) or not (target / "manifest.json").is_file():
            raise RuntimeError(f"Missing or mounted {domain} provider")
    files = {}
    for name in NAMES:
        info = archive.getinfo(root + name)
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
    with tempfile.TemporaryDirectory(dir=base.parent) as temp:
        new, old = Path(temp) / "new", Path(temp) / "old"
        old.mkdir()
        (new / "smart_fades").mkdir(parents=True)
        (new / "beat_detection").mkdir()
        (new / "beat_detection" / ".remote-managed").touch()
        # Sonic Similarity optionally imports the stock vendored CLAP text encoder.
        shutil.copytree(base / "sonic_analysis", new / "sonic_analysis",
                        ignore=shutil.ignore_patterns("__pycache__"))
        for name, body in files.items():
            (new / name).write_bytes(body)
        moved = []
        try:
            for domain in PROVIDERS:
                if (base / domain).exists():
                    shutil.move(str(base / domain), str(old / domain))
                moved.append(domain)
                (new / domain).rename(base / domain)
        except Exception:
            for domain in reversed(moved):
                if (base / domain).exists():
                    (base / domain).rename(new / domain)
                if (old / domain).exists():
                    (old / domain).rename(base / domain)
            raise
    print("Smart Fades Remote + Beat Detection Remote + Sonic Analysis Remote installed from",
          "cache" if cached else "download", sha256(raw).hexdigest()[:12], flush=True)


if __name__ == "bootstrap":
    install(archive, root, cache, raw)
elif __name__ == "__main__":
    # Maintainer check. Produces the release pin without installing anything.
    import subprocess
    folder = Path(__file__).parent
    actual = checksum({name: (folder / name).read_bytes() for name in NAMES})
    if actual != EXPECTED:
        raise SystemExit("Set EXPECTED to " + actual)
    rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=folder, text=True).strip()
    print(rev + ":" + sha256(Path(__file__).read_bytes()).hexdigest())
