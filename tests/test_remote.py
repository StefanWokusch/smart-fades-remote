"""Real TLS server and worker sessions on loopback with synthetic MA and inference."""
import asyncio
import logging
import os
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import worker
from beat_analyzer import beat_hits
from smart_fades.transport import CHUNK, DATA, FILE_BLOCK, PROTOCOL, close, receive, send, tls_context

with patch.dict(sys.modules, {
    "music_assistant_models.enums": NS(MediaType=NS(TRACK=1),
                                       StreamType=NS(LOCAL_FILE=1)),
    "music_assistant_models.errors": NS(SetupFailedError=RuntimeError),
    "music_assistant.models.audio_analysis": NS(AudioAnalysisData=NS(from_dict=lambda d: NS(**d))),
    "music_assistant.models.audio_analysis_provider": NS(AudioAnalysisProvider=object),
}):
    from smart_fades.remote import PullQueue, RemoteSmartFades, RemoteSonic, RemoteBeats, validate_beats, validate_sonic


def sonic_result():
    return dict.fromkeys(
        "energy danceability valence arousal instrumentalness acousticness brightness "
        "harmonic_complexity roughness rhythmic_regularity".split(), 0.5
    ) | dict(duration=1, true_peak=-1, loudness_integrated=-16, loudness_range=3,
             rms_energy=[0.1] * 1800, spectral_centroid=[300] * 1800,
             clap_embedding=[1.0] + [0.0] * 1023)


class SonicValidation(unittest.TestCase):
    def test_strict_measurements(self):
        data = sonic_result()
        self.assertFalse(hasattr(validate_sonic(data | {"bpm": 120}, 1), "bpm"))
        for field, value in (("energy", float("nan")), ("duration", 99), ("valence", 2),
                             ("brightness", False), ("danceability", None), ("rms_energy", []),
                             ("clap_embedding", [0] * 1024), ("clap_embedding", [1.0])):
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_sonic(data | {field: value}, 1)


def result():
    data = dict.fromkeys("bpm beats_per_bar key mode rms_energy spectral_centroid "
                         "vocal_activity band_rms_low band_rms_low_mid band_rms_mid "
                         "band_rms_high".split())
    data.update(duration=1, beats=[0], downbeats=[0])
    return NS(to_dict=lambda: data)


class HitTests(unittest.TestCase):
    def test_only_model_peaks_with_acoustic_evidence(self):
        import numpy as np
        logits = np.full(360, -8.0)
        down = logits.copy()
        inputs = np.zeros((360, 128))
        # Uneven hits, a double peak, a predicted beat in silence and an
        # acoustic edge with no network peak. Neither alone can fire a light.
        logits[[5, 6, 33, 99, 233]] = [9, 6, 3, 5, 4]
        down[[6, 99, 123]] = 5
        inputs[[6, 32, 123, 233]] = 2
        inputs[6, 7:] = 0
        inputs[32, :90] = 0
        hits = beat_hits(logits, down, inputs)
        self.assertEqual(hits["frames"], [5, 33, 233])
        self.assertEqual(hits["downbeats"], [5])
        self.assertEqual(hits["bass"][:2], [100, 0])
        self.assertEqual(hits["high"][:2], [0, 100])
        self.assertLess(hits["strength"][0], hits["strength"][2])
        self.assertTrue(all(not v for v in beat_hits(logits, down, inputs * 0).values()))

    def test_reject_incomplete_or_forged_hit_rows(self):
        data = result().to_dict()
        for bad in (None, {}, {"frames": [1, 2]}, {"frames": [52], "downbeats": []},
                    {"frames": [10], "downbeats": [11]},
                    dict(frames=[5], downbeats=[], strength=[1], bass=[101], high=[2]),
                    dict(frames=[5], downbeats=[], strength=[], bass=[0], high=[2])):
            data["extra_data"] = {"beat_detection_v1": bad}
            with self.assertRaises(ValueError):
                validate_beats(data, 1)


class Sessions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.items = ["one", "two", "three"]
        self.reads = []
        self.saved = []
        self.versions = []
        self.tasks = []
        self.done = asyncio.Event()
        self.target = 3

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.track = self.folder / "tone.flac"
        await asyncio.to_thread(subprocess.run, ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=1",
                        "-c:a", "flac", str(self.track)], check=True)
        self.files = {}
        self.fds = []

        async def open_files(details, paths):
            self.reads.append(details.path)
            if details.path == "missing":
                raise OSError("Access refused by provider")
            path = self.files.get(details.path, self.track)
            if details.path == "by_descriptor":
                fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
                self.fds.append(fd)
                return ["provider-checked-file"], (fd,)
            return [str(path)], ()

        async def save(**kwargs):
            self.saved.append(kwargs["item_id"])
            self.last = kwargs["analysis"]
            self.versions.append((kwargs["aa_provider_domain"], kwargs["analysis_version"]))
            if len(self.saved) >= self.target:
                self.done.set()

        async def rows(*args, **kwargs):
            return [dict(provider_instance="local", item_id=item) for item in self.items]

        async def details(item, media):
            return NS(stream_type=2 if item == "radio" else 1, path=item,
                      duration=1, stream_error=False)

        source = NS(available=True, get_stream_details=details)
        aa = NS(get_audio_analysis_version=AsyncMock(return_value=None), set_audio_analysis=save,
                _find_candidates_missing_analysis=rows)
        self.provider = p = RemoteSmartFades()
        p.mass = NS(get_provider=Mock(return_value=source),
                    streams=NS(audio_analysis=aa, audio=NS(open_local_files=open_files)))
        p.domain = "smart_fades"
        p.logger = logging.getLogger("remote-test")
        with patch.dict(os.environ, SF_TOKEN="af" * 32):
            p.context = tls_context(server=True)
            self.client = tls_context()
        await p._bind("127.0.0.1", 0)
        await p._server.start_serving()
        self.port = p._server.sockets[0].getsockname()[1]
        fake = patch.object(worker, "audio_input", return_value=(None, None))
        fake.start()
        self.addCleanup(fake.stop)

    async def asyncTearDown(self):
        for task in self.tasks:
            task.cancel()
        results = await asyncio.gather(*self.tasks, return_exceptions=True)
        await asyncio.wait_for(self.provider._stop(), 5)
        for r in results:
            if isinstance(r, Exception):
                raise r

    def start_worker(self, finalize=None, sonic=None, beats=None):
        engine = NS(_start_analysis=AsyncMock(return_value=True), process_pcm_chunk=AsyncMock(),
                    _finalize=AsyncMock(side_effect=finalize, return_value=result()), cancel=AsyncMock())
        self.tasks.append(asyncio.create_task(worker.session(
            engine, self.client, "127.0.0.1", self.port, sonic=sonic, beats=beats)))
        return engine

    def enable_sonic(self):
        p = self.provider
        source = p.mass.get_provider("local")
        sonic = RemoteSonic()
        sonic.domain, sonic.mass, sonic.logger = "sonic_analysis", p.mass, p.logger
        sonic.available = True
        sonic._queue = PullQueue(sonic._fetch)
        p.mass.get_provider.side_effect = lambda name: sonic if name == sonic.domain else source
        return sonic

    async def test_only_capable_workers_store_hit_rows(self):
        p = self.provider
        source = p.mass.get_provider("local")
        beats = RemoteBeats()
        beats.domain, beats.mass, beats.logger = "beat_detection", p.mass, p.logger
        beats.available = True
        beats._queue = PullQueue(beats._fetch)
        p.mass.get_provider.side_effect = lambda name: beats if name == beats.domain else source
        p.mass.streams.audio_analysis.get_audio_analysis_version.side_effect = (
            lambda item, instance, domain: (4 if item == "one" else 3) if domain == "smart_fades" else None)
        old = self.start_worker()
        await asyncio.sleep(.2)
        old._start_analysis.assert_not_awaited()
        self.assertFalse(self.reads)
        hits = dict(frames=[5], downbeats=[5], strength=[80], bass=[90], high=[0])
        row = dict(beats=[99], extra_data={"beat_detection_v1": hits, "other": "ignored"})
        engine = NS(_start_analysis=AsyncMock(return_value=True), process_pcm_chunk=AsyncMock(),
                    _finalize=AsyncMock(return_value=NS(to_dict=lambda: row)), cancel=AsyncMock())
        self.start_worker(beats=engine)
        await asyncio.wait_for(self.done.wait(), 10)
        self.assertEqual(self.versions, [("beat_detection", 1)] * 3)
        self.assertEqual(self.last.extra_data, {"beat_detection_v1": hits})
        self.assertFalse(hasattr(self.last, "beats"))

    async def test_old_worker_only_pulls_fades(self):
        sonic = self.enable_sonic()
        self.start_worker()
        await asyncio.wait_for(self.done.wait(), 10)
        self.assertEqual(self.versions, [("smart_fades", 3)] * 3)
        self.assertFalse(sonic._queue.refresh_at)

    async def test_alternating_domains(self):
        self.enable_sonic()
        self.items, self.target = ["one", "two"], 4
        engine = worker.SonicEngine()
        engine.provider = NS(_start_analysis=AsyncMock(return_value=True), process_pcm_chunk=AsyncMock(),
                             _finalize=AsyncMock(return_value=NS(to_dict=sonic_result)), cancel=AsyncMock())
        self.start_worker(sonic=engine)
        await asyncio.wait_for(self.done.wait(), 10)
        self.assertEqual(self.versions, [("smart_fades", 3), ("sonic_analysis", 1)] * 2)
        self.assertEqual(self.saved, ["one", "one", "two", "two"])

    async def test_invalid_sonic_deferred_without_blocking_fades(self):
        sonic = self.enable_sonic()
        self.items, self.target = ["one", "two"], 2
        engine = worker.SonicEngine()
        engine.provider = NS(_start_analysis=AsyncMock(return_value=True), process_pcm_chunk=AsyncMock(),
                             _finalize=AsyncMock(return_value=result()), cancel=AsyncMock())
        self.start_worker(sonic=engine)
        await asyncio.wait_for(self.done.wait(), 10)
        self.assertIn(("local", "one"), sonic._queue.deferred)
        self.assertEqual(self.versions, [("smart_fades", 3)] * 2)

    async def test_disable_during_sonic_job(self):
        sonic = self.enable_sonic()
        self.items, self.target = ["one", "two"], 2
        async def disable(job):
            sonic.available = False
            return NS(to_dict=sonic_result)
        engine = worker.SonicEngine()
        engine.provider = NS(_start_analysis=AsyncMock(return_value=True), process_pcm_chunk=AsyncMock(),
                             _finalize=AsyncMock(side_effect=disable), cancel=AsyncMock())
        self.start_worker(sonic=engine)
        await asyncio.wait_for(self.done.wait(), 10)
        self.assertEqual(self.versions, [("smart_fades", 3)] * 2)
        self.assertEqual(engine.provider._finalize.await_count, 1)
        self.assertFalse(sonic._queue.active)

    async def test_scale_from_one_to_three(self):
        started = set()
        ready = asyncio.Event()
        async def finalize(job):
            started.add(job)
            if len(started) == 3:
                ready.set()
            await ready.wait()
            return result()
        first = self.start_worker(finalize)
        async with asyncio.timeout(6):
            while not started:
                await asyncio.sleep(.01)
            self.start_worker(finalize)
            self.start_worker(finalize)
            await self.done.wait()
        self.assertEqual(len(started), 3)
        self.assertCountEqual(self.items, self.saved)
        self.assertEqual(first.process_pcm_chunk.await_count, 1)
        self.assertEqual(len(first.process_pcm_chunk.await_args.args[1]), CHUNK)

    async def test_mp3_recovers_tail_and_single_frame_but_rejects_long_gap(self):
        path = self.folder / "six.mp3"
        await asyncio.to_thread(subprocess.run, [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=6", "-c:a", "libmp3lame",
            "-b:a", "128k", "-id3v2_version", "0", str(path),
        ], check=True)
        data = path.read_bytes()
        header = data.index(bytes.fromhex("fffb"), len(data) // 2)
        engine = NS(process_pcm_chunk=AsyncMock())
        for label, content in (("tail", data + b"junk" * 128),
                               ("frame", data[:header] + bytes(4) + data[header + 4:])):
            with self.subTest(label=label), tempfile.TemporaryFile() as source:
                source.write(content)
                source.seek(0)
                with self.assertLogs("smart_fades.worker", level="INFO") as logs:
                    count = await worker.decode(engine, label, source, 6)
                self.assertAlmostEqual(count / CHUNK, 6, delta=.06)
                self.assertIn("Recovered audio", logs.output[0])
        with tempfile.TemporaryFile() as source:
            source.write(data[:header] + bytes(11000) + data[header + 11000:])
            source.seek(0)
            with self.assertRaises(worker.DecodeError):
                await worker.decode(engine, "gap", source, 6)

    async def test_diagnostics_are_drained_and_bounded(self):
        stream = asyncio.StreamReader()
        stream.feed_data(b"first error\n" + b"x" * 500000)
        stream.feed_eof()
        message = await worker.decoder_message(stream)
        self.assertTrue(stream.at_eof())
        self.assertLessEqual(len(message), 320)
        self.assertTrue(message.startswith("first error "))

    async def test_skip_broken_keep_session(self):
        self.files["broken"] = self.folder / "corrupt.mp3"
        self.files["broken"].write_bytes(b"not an audio file")
        self.items = ["broken", "radio", "missing", "good"]
        self.target = 1
        with self.assertLogs("remote-test", level="WARNING") as logs:
            engine = self.start_worker()
            await asyncio.wait_for(self.done.wait(), 5)
        self.assertRegex(logs.output[0], r"local/broken .*job [0-9a-f]{32}.*retry in 3600s")
        self.assertEqual(self.provider._queue.decode_failures, {("local", "broken"): 1})
        self.assertEqual(self.saved, ["good"])
        self.assertEqual(self.reads, ["broken", "missing", "good"])
        self.assertIn(("local", "broken"), self.provider._queue.deferred)
        self.assertIn(("local", "missing"), self.provider._queue.deferred)
        self.assertEqual(engine.cancel.await_count, 2)

    async def test_disconnect_reassigns_job(self):
        self.items = ["one"]
        self.target = 1
        started = asyncio.Event()
        async def hold(job):
            started.set()
            await asyncio.Event().wait()
        self.start_worker(hold)
        await asyncio.wait_for(started.wait(), 5)
        self.tasks[0].cancel()
        async with asyncio.timeout(6):
            while self.provider._queue.active:
                await asyncio.sleep(.01)
            self.start_worker()
            await self.done.wait()
        self.assertEqual(self.reads, ["one", "one"])
        self.assertEqual(self.saved, ["one"])

    async def test_wrong_job_rejected(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port, ssl=self.client)
        try:
            await send(writer, "register", protocol=PROTOCOL, name="test")
            self.assertEqual((await receive(reader))["type"], "registered")
            await send(writer, "ready")
            self.assertEqual((await receive(reader))["type"], "job")
            while await worker.read_frame(reader, FILE_BLOCK + 1):
                pass
            await send(writer, "result", job="stale", bytes=CHUNK, analysis=result().to_dict())
            self.assertEqual(await asyncio.wait_for(reader.read(), 4), b"")
            self.assertEqual(self.saved, [])
        finally:
            await close(writer)

    async def test_original_bytes_and_single_byte_tail(self):
        path = self.folder / "raw"
        original = os.urandom(FILE_BLOCK * 2) + b"!"
        path.write_bytes(original)
        self.files["one"] = path
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port, ssl=self.client)
        try:
            await send(writer, "register", protocol=PROTOCOL, name="test")
            await receive(reader)
            await send(writer, "ready")
            msg = await receive(reader)
            self.assertEqual(msg["type"], "job")
            self.assertNotIn("path", msg)
            received = bytearray()
            while frame := await worker.read_frame(reader, FILE_BLOCK + 1):
                self.assertEqual(frame[:1], DATA)
                received.extend(frame[1:])
            self.assertEqual(original, received)
        finally:
            await close(writer)

    async def test_provider_descriptor_and_seekable_inputs(self):
        self.items = ["by_descriptor", "aac"]
        self.target = 2
        for key, codec, ext in (("by_descriptor", "libmp3lame", "mp3"), ("aac", "aac", "m4a")):
            path = self.folder / ("sample." + ext)
            await asyncio.to_thread(subprocess.run, ["ffmpeg", "-v", "error", "-i", str(self.track), "-c:a", codec,
                            str(path)], check=True)
            self.files[key] = path
        engine = self.start_worker()
        await asyncio.wait_for(self.done.wait(), 10)
        self.assertEqual(self.saved, self.items)
        self.assertEqual(engine._finalize.await_count, 2)
        with self.assertRaises(OSError):
            os.fstat(self.fds[0])

    async def test_old_pcm_worker_is_rejected(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port, ssl=self.client)
        try:
            await send(writer, "register", protocol="smart-fades-pull-v1:3", name="old")
            self.assertEqual(await asyncio.wait_for(reader.read(), 4), b"")
            self.assertFalse(self.reads)
        finally:
            await close(writer)

    async def test_offline_no_files_and_unload(self):
        self.assertEqual(self.reads, [])
        self.items = []
        self.start_worker()
        async with asyncio.timeout(5):
            while not self.provider._queue.refresh_at:
                await asyncio.sleep(.01)
            await self.provider._stop()
        self.assertFalse(self.provider._sessions_remote)
        self.assertEqual(self.reads, [])


if __name__ == "__main__":
    unittest.main()
