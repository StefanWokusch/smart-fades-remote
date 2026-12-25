"""Run against the stock MA image, a disposable DB, and two synthetic tracks."""
import asyncio
import subprocess
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.enums import ContentType
import os
import sys
from pathlib import Path
import tempfile
import traceback

# Install all packages into the throwaway server before MA imports providers.
def install_test_packages():
    from io import BytesIO
    from zipfile import ZipFile
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    from install import install, NAMES
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        for name in NAMES:
            archive.write(root / name, name)
    with ZipFile(data) as archive, tempfile.TemporaryDirectory() as temp:
        install(archive, "", Path(temp) / "test.zip", data.getvalue())


if os.getenv("SF_ISOLATED_TEST") != "1":
    raise RuntimeError("Run only inside the disposable test image")
install_test_packages()
# Simulate an existing deployment. This obsolete flag must no longer change the version.
os.environ["SF_BEAT_HITS"] = "1"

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
    with tempfile.TemporaryDirectory() as root:
        path = Path(root)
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
            # MA only exposes the provider after loaded_in_mass starts the listener.
            await asyncio.wait_for(plugin.initialized.wait(), 10)
            assert plugin._server.is_serving(), "Pull listener was not started"
            print("Loaded", plugin.name, mass.streams.audio_analysis.smart_fades_provider_available)
            print("torch:", "torch" in sys.modules)
            assert aa.smart_fades_provider_available, "Smart Fades missing after initialization"
            assert "torch" not in sys.modules, "Inference imported on MA host"
            sonic = ProviderConfig(values={}, type=ProviderType.AUDIO_ANALYSIS,
                                   domain="sonic_analysis", instance_id="sonic_analysis")
            mass.config.set("providers/sonic_analysis", sonic.to_dict())
            await mass.load_provider_config(sonic)
            await asyncio.wait_for(mass.get_provider("sonic_analysis").initialized.wait(), 10)
            beats = ProviderConfig(values={}, type=ProviderType.AUDIO_ANALYSIS,
                                   domain="beat_detection", instance_id="beat_detection")
            mass.config.set("providers/beat_detection", beats.to_dict())
            await mass.load_provider_config(beats)
            await asyncio.wait_for(mass.get_provider("beat_detection").initialized.wait(), 10)
            for _ in range(600):
                if (await aa.get_audio_analysis_count("smart_fades") == 2
                        and await aa.get_audio_analysis_count("beat_detection") == 2
                        and await aa.get_audio_analysis_count("sonic_analysis") == 2):
                    break
                await asyncio.sleep(0.5)
            print("Coverage", await aa.get_coverage("smart_fades"))
            for i in range(2):
                a = await aa.get_audio_analysis(f"Pulse{i}.flac", local.instance_id,
                                                priority=("smart_fades",))
                assert a and 31.9 < a.duration < 32.1 and len(a.rms_energy) == 1800
                assert await aa.get_audio_analysis_version(f"Pulse{i}.flac", local.instance_id, "smart_fades") == 3
                item = f"Pulse{i}.flac"
                assert await aa.get_audio_analysis_version(item, local.instance_id, "beat_detection") == 1
                combined = await aa.get_audio_analysis(item, local.instance_id,
                                                       priority=("beat_detection", "smart_fades"))
                assert combined.beats == a.beats
                hits = combined.extra_data["beat_detection_v1"]
                assert all(len(hits[key]) == len(hits["frames"]) for key in ("strength", "bass", "high"))
                assert isinstance(hits["frames"], list) and set(hits["downbeats"]) <= set(hits["frames"])
                print("Verified", i, a.duration, a.bpm, len(a.beats), a.key)
                item = f"Pulse{i}.flac"
                assert await aa.get_audio_analysis_version(item, local.instance_id, "sonic_analysis") == 1
                sonic_row = await aa.get_audio_analysis(item, local.instance_id, priority=("sonic_analysis",))
                assert sonic_row and len(sonic_row.clap_embedding) == 1024
                print("Verified Sonic", i, sonic_row.energy, sonic_row.danceability)
            similarity = ProviderConfig(values={}, type=ProviderType.PLUGIN,
                                        domain="sonic_similarity", instance_id="sonic_similarity")
            mass.config.set("providers/sonic_similarity", similarity.to_dict())
            await mass.load_provider_config(similarity)
            engine = mass.get_provider("sonic_similarity")
            await asyncio.wait_for(engine.initialized.wait(), 10)
            for _ in range(60):
                status = await engine._handle_status()
                if status["index_size"] == 2:
                    break
                await asyncio.sleep(.5)
            print("Similarity", status)
            assert status["index_size"] == 2
            matches = await engine.get_similar_tracks(await source.get_track("Pulse0.flac"))
            print("Similar titles", [track.name for track in matches])
            assert [track.name for track in matches] == ["Pulse 1"]
            assert not await aa._find_candidates_missing_analysis({"smart_fades":3}, 0)
            # Reload with an unreachable worker. Only stored rows can be used now.
            await mass.unload_provider("smart_fades")
            await mass.load_provider_config(config)
            plugin = mass.get_provider("smart_fades")
            await asyncio.wait_for(plugin.initialized.wait(), 10)
            await plugin._stop()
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
