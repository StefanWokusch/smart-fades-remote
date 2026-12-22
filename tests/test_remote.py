"""Exercise upload failures over real loopback HTTP. Only the MA host is simulated."""
import logging
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

sys.path.append(str(Path(__file__).resolve().parents[1]))
with patch.dict(sys.modules, {
    "music_assistant_models.enums": NS(ContentType=NS(PCM_S16LE=1), MediaType=NS(TRACK=1),
                                       StreamType=NS(LOCAL_FILE=1)),
    "music_assistant_models.errors": NS(SetupFailedError=RuntimeError),
    "music_assistant_models.media_items": NS(AudioFormat=NS),
    "music_assistant.models.audio_analysis": NS(AudioAnalysisData=NS(from_dict=lambda d: NS(**d))),
    "music_assistant.models.audio_analysis_provider": NS(AudioAnalysisProvider=object),
}):
    from smart_fades.remote import OFFLINE, RATE, VERSION, RemoteSmartFades, dispatch


class Upload(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.reads = []

        async def pcm(details, fmt):
            self.reads.append(details.path)
            yield bytes(RATE)
            if details.path == "broken.mp3":
                raise RuntimeError("FFmpeg: excessive decode errors")
            yield bytes(RATE)

        async def analyze(request):
            try:
                data = await request.read()
            except ConnectionResetError:
                return web.Response(status=400)
            if self.disconnect:
                request.transport.abort()
                return web.Response(status=503)
            result = dict.fromkeys("bpm beats_per_bar key mode rms_energy spectral_centroid "
                                   "vocal_activity band_rms_low band_rms_low_mid band_rms_mid "
                                   "band_rms_high".split())
            result.update(duration=1, beats=[0], downbeats=[0])
            return web.json_response({"version": VERSION, "bytes": len(data), "analysis": result})

        self.disconnect = False
        app = web.Application()
        app.router.add_post("/analyze", analyze)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        client = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=1),
                                       timeout=aiohttp.ClientTimeout(total=5))
        self.addAsyncCleanup(client.close)
        self.worker = (server.make_url("/"), client)
        source = NS(available=True, get_stream_details=AsyncMock(side_effect=lambda item, media:
                    NS(stream_type=1, path=item, duration=1, stream_error=False)))
        self.saved = AsyncMock()
        aa = NS(get_audio_analysis_version=AsyncMock(return_value=None), set_audio_analysis=self.saved)
        self.provider = RemoteSmartFades()
        self.provider.mass = NS(get_provider=Mock(return_value=source),
                                streams=NS(audio_analysis=aa, audio=NS(get_media_stream=pcm)))
        self.provider.domain = "smart_fades"
        self.provider.logger = logging.getLogger("remote-test")
        self.provider._retry_after = {}

    async def send(self, *names):
        rows = [dict(provider_instance="local", item_id=name) for name in names]
        return await dispatch(rows, [self.worker], self.provider.process, OFFLINE)

    async def test_bad_pcm_skips_only_one_track(self):
        with self.assertLogs("remote-test", level="WARNING") as logs:
            failures = await self.send("broken.mp3", "next.mp3")
            self.assertFalse(failures)
        self.assertIn("local/broken.mp3", logs.output[0])
        self.saved.assert_awaited_once()
        self.assertEqual(self.saved.await_args.kwargs["item_id"], "next.mp3")
        self.assertFalse(await self.send("broken.mp3"))
        self.assertEqual(self.reads, ["broken.mp3", "next.mp3"])
        self.provider._retry_after[("local", "broken.mp3")] = 0
        with self.assertLogs("remote-test", level="WARNING"):
            self.assertFalse(await self.send("broken.mp3"))
        self.assertEqual(self.reads.count("broken.mp3"), 2)

    async def test_disconnected_worker_still_unavailable(self):
        self.disconnect = True
        failures = await self.send("ok.mp3", "next.mp3")
        self.assertEqual([w for w, _ in failures], [self.worker])
        self.assertFalse(self.provider._retry_after)
        self.saved.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
