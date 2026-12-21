"""Run against the stock MA image, a disposable DB, and two synthetic tracks."""
import asyncio
import subprocess
import aiohttp
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.enums import ContentType
import os
import ssl
import sys
import hashlib
from pathlib import Path
import tempfile
import traceback

from music_assistant.mass import MusicAssistant
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import ProviderType, MediaType
from music_assistant.constants import CONF_PATH


def tracks(folder):
    folder.mkdir()
    for i, freq in enumerate((220, 330)):
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                        f"aevalsrc=sin(2*PI*{freq}*t)*exp(-9*mod(t\\,0.5)):s=48000:d=32",
                        "-ac", "2", "-metadata", f"title=Pulse {i}", "-metadata", "artist=Lab",
                        str(folder / f"Pulse{i}.flac")], check=True)

async def main():
    assert os.getenv("SF_ISOLATED_TEST") == "1"
    for _ in range(90):
        try:
            cert = ssl.get_server_certificate(("127.0.0.1", 8943), timeout=5)
            break
        except OSError:
            await asyncio.sleep(1)
    else:
        raise RuntimeError("Test worker never became ready")
    pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert)).hexdigest()
    async with aiohttp.ClientSession() as client:
        url = "https://127.0.0.1:8943"
        tls = aiohttp.Fingerprint(bytes.fromhex(pin))
        async with client.get(url + "/ready", ssl=tls) as response:
            assert response.status == 401
        async with client.post(url + "/analyze", ssl=tls,
                               headers={"Authorization": "Bearer " + "test" * 10}) as response:
            assert response.status == 409
        try:
            await client.get(url + "/ready", ssl=aiohttp.Fingerprint(bytes(32)))
        except aiohttp.ServerFingerprintMismatch:
            pass
        else:
            raise AssertionError("Mismatched worker certificate accepted")
        print("Token, version and certificate checks passed")
    with tempfile.TemporaryDirectory() as root:
        path = Path(root)
        token = path / "dummy"
        token.write_text("test" * 10)
        os.environ.update(SF_WORKER_SHA256=pin, SF_WORKER_URL="https://127.0.0.1:8943",
                          SF_TOKEN_FILE=str(token))
        (path / "cache").mkdir()
        mass = MusicAssistant(root, str(path / "cache"), safe_mode=True)
        try:
            await mass.start()
            music = path / "music"
            await asyncio.to_thread(tracks, music)
            local = ProviderConfig(values={}, type=ProviderType.MUSIC, domain="filesystem_local",
                                   instance_id="filesystem_local_lab",
                                   setup_data={CONF_PATH: str(music), "content_type": "music"})
            mass.config.set(f"providers/{local.instance_id}", {**local.to_dict(), "setup_data":local.setup_data})
            await mass.load_provider_config(local)
            source = mass.get_provider(local.instance_id)
            await source.sync_library(MediaType.TRACK)
            aa = mass.streams.audio_analysis
            print("Candidates", await aa._find_candidates_missing_analysis({"smart_fades":3}, 0))
            config = ProviderConfig(values={}, type=ProviderType.AUDIO_ANALYSIS,
                                    domain="smart_fades", instance_id="smart_fades")
            mass.config.set("providers/smart_fades", config.to_dict())
            await mass.load_provider_config(config)
            plugin = mass.get_provider("smart_fades")
            print("Loaded", plugin.name, mass.streams.audio_analysis.smart_fades_provider_available)
            print("torch:", "torch" in sys.modules)
            assert aa.smart_fades_provider_available and "torch" not in sys.modules
            for _ in range(60):
                if await aa.get_audio_analysis_count("smart_fades") == 2:
                    break
                await asyncio.sleep(0.5)
            print("Coverage", await aa.get_coverage("smart_fades"))
            for i in range(2):
                a = await aa.get_audio_analysis(f"Pulse{i}.flac", local.instance_id,
                                                priority=("smart_fades",))
                assert a and 31.9 < a.duration < 32.1 and len(a.rms_energy) == 1800
                print("Verified", i, a.duration, a.bpm, len(a.beats), a.key)
            assert not await aa._find_candidates_missing_analysis({"smart_fades":3}, 0)
            # Reload with an unreachable worker. Only stored rows can be used now.
            await mass.unload_provider("smart_fades")
            os.environ["SF_WORKER_URL"] = "https://127.0.0.1:1"
            await mass.load_provider_config(config)
            await asyncio.sleep(.2)
            assert aa.smart_fades_provider_available
            mixer = mass.streams.audio.smart_fades_mixer
            fmt = AudioFormat(content_type=ContentType.PCM_S16LE,
                              sample_rate=44100, bit_depth=16, channels=2)
            pcm, streams = [], []
            for i in range(2):
                stream = await source.get_stream_details(f"Pulse{i}.flac", MediaType.TRACK)
                streams.append(stream)
                pcm.append(b"".join([b async for b in mass.streams.audio.get_media_stream(stream, fmt)]))
            samples = 14 * 44100 * 4
            fade, _ = await mixer._build_smart_crossfade(streams[1], streams[0], samples, samples, fmt)
            assert fade is not None, "standard fallback instead of SmartCrossFade"
            rendered = b"".join([b async for b in mixer.mix(fade, pcm[1][:samples], pcm[0][-samples:], fmt)])
            assert rendered and any(rendered)
            print("Offline", type(fade).__name__, len(rendered), "bytes rendered")
            assert "torch" not in sys.modules
        except Exception:
            traceback.print_exc()
            raise
        finally:
            await mass.stop()

asyncio.run(main())
