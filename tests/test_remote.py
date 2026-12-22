"""Real TLS server and worker sessions on loopback with synthetic MA and inference."""
import asyncio
import logging
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import worker
from smart_fades.transport import CHUNK, PROTOCOL, close, receive, send, tls_context

with patch.dict(sys.modules, {
    "music_assistant_models.enums": NS(ContentType=NS(PCM_S16LE=1), MediaType=NS(TRACK=1),
                                       StreamType=NS(LOCAL_FILE=1)),
    "music_assistant_models.errors": NS(SetupFailedError=RuntimeError),
    "music_assistant_models.media_items": NS(AudioFormat=NS),
    "music_assistant.models.audio_analysis": NS(AudioAnalysisData=NS(from_dict=lambda d: NS(**d))),
    "music_assistant.models.audio_analysis_provider": NS(AudioAnalysisProvider=object),
}):
    from smart_fades.remote import RemoteSmartFades


def result():
    data = dict.fromkeys("bpm beats_per_bar key mode rms_energy spectral_centroid "
                         "vocal_activity band_rms_low band_rms_low_mid band_rms_mid "
                         "band_rms_high".split())
    data.update(duration=1, beats=[0], downbeats=[0])
    return NS(to_dict=lambda: data)


class Sessions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.items = ["one", "two", "three"]
        self.reads = []
        self.saved = []
        self.tasks = []
        self.done = asyncio.Event()
        self.target = 3

        async def pcm(details, fmt):
            self.reads.append(details.path)
            yield bytes(CHUNK // 2)
            if details.path == "broken":
                raise OSError("FFmpeg: excessive decode errors")
            yield bytes(CHUNK // 2)

        async def save(**kwargs):
            self.saved.append(kwargs["item_id"])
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
                    streams=NS(audio_analysis=aa, audio=NS(get_media_stream=pcm)))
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

    def start_worker(self, finalize=None):
        engine = NS(_start_analysis=AsyncMock(return_value=True), process_pcm_chunk=AsyncMock(),
                    _finalize=AsyncMock(side_effect=finalize, return_value=result()), cancel=AsyncMock())
        self.tasks.append(asyncio.create_task(worker.session(engine, self.client, "127.0.0.1", self.port)))
        return engine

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

    async def test_skip_broken_keep_session(self):
        self.items = ["broken", "radio", "good"]
        self.target = 1
        with self.assertLogs("remote-test", level="WARNING") as logs:
            engine = self.start_worker()
            await asyncio.wait_for(self.done.wait(), 5)
        self.assertIn("local/broken", logs.output[0])
        self.assertEqual(self.saved, ["good"])
        self.assertEqual(self.reads, ["broken", "good"])
        self.assertIn(("local", "broken"), self.provider._queue.deferred)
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
            while await worker.read_frame(reader, CHUNK):
                pass
            await send(writer, "result", job="stale", bytes=CHUNK, analysis=result().to_dict())
            self.assertEqual(await asyncio.wait_for(reader.read(), 4), b"")
            self.assertEqual(self.saved, [])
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
