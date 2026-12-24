"""Synthetic analysis and real MA command registration. No playback required."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from music_assistant.mass import MusicAssistant
from music_assistant.models.audio_analysis import AudioAnalysisData
from music_assistant_models.auth import Scope
from music_assistant_models.api import SuccessResultMessage
from music_assistant_models.enums import MediaType, PlaybackState
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.provider import ProviderManifest
from music_assistant_models.streamdetails import StreamDetails

import ucc_party_bridge


class PartyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        manifest = ProviderManifest.from_dict(json.loads(
            (Path(ucc_party_bridge.__file__).parent / "manifest.json").read_text()))
        self.queue = q = PlayerQueue("id1", True, "Wohnzimmer", True, 1)
        q.state = PlaybackState.PLAYING
        q.elapsed_time = 3.25
        q.current_item = SimpleNamespace(
            streamdetails=SimpleNamespace(provider="filesystem", item_id="test",
                                          media_type=MediaType.TRACK, duration=18),
            duration=18, queue_item_id="song")
        self.assertIn("duration", StreamDetails.__annotations__)
        self.data = AudioAnalysisData(
            beats=[x / 2 for x in range(36)], downbeats=list(range(0, 18, 2)),
            beats_per_bar=4, rms_energy=[0.6] * 1800, band_rms_low=[0.7] * 1800,
            arousal=0.85, danceability=0.42)
        self.mass = mass = Mock()
        mass.command_handlers = {}
        mass.register_api_command = MusicAssistant.register_api_command.__get__(mass)
        mass.players.all_players.return_value = [SimpleNamespace(player_id="speaker", name="Wohnzimmer")]
        mass.player_queues.get_player_active_queue.return_value = q
        self.analysis = mass.streams.audio_analysis.get_audio_analysis = AsyncMock(return_value=self.data)
        with patch.object(ucc_party_bridge.UCCPartyBridge, "_set_log_level_from_config"):
            self.plugin = await ucc_party_bridge.setup(mass, manifest, Mock())
        await self.plugin.handle_async_init()
        handler = mass.command_handlers["ucc_party_bridge/preview"]
        self.assertTrue(handler.authenticated)
        self.assertEqual(handler.required_scope, Scope.QUEUES_READ)

    async def asyncTearDown(self):
        await self.plugin.unload()
        self.assertFalse(self.mass.command_handlers)

    async def test_outputs(self):
        handler = self.mass.command_handlers["ucc_party_bridge/outputs"]
        self.assertTrue(handler.authenticated)
        self.assertEqual(handler.required_scope, Scope.PLAYERS_READ)
        self.assertEqual(await self.plugin.get_outputs(), {
            "version": 1, "outputs": [{"id": "speaker", "name": "Wohnzimmer"}],
        })
        self.mass.players.all_players.assert_called_once_with(return_unavailable=False)

    async def test_preview(self):
        with patch("time.time", return_value=self.queue.elapsed_time_last_updated):
            result = await self.plugin.get_preview("speaker")
        self.assertEqual(result["positionMs"], 3250)
        self.assertEqual(result["untilMs"], 13250)
        self.assertEqual(result["beats"][-1], 13000)
        self.assertEqual(result["downbeats"][0], 2000)
        self.assertEqual(result["character"]["arousal"], 0.85)
        self.assertEqual(result["bands"]["bass"]["stepMs"], 10)
        serialized = json.loads(SuccessResultMessage("42", result).to_json())
        self.assertEqual(serialized["result"], result)
        self.assertNotIn("clap_embedding", json.dumps(result))
        second = ucc_party_bridge.preview(self.data, 18, 8.25, 1)
        self.assertEqual(second["untilMs"], 18000)
        self.assertEqual(result["firstBeat"] + result["beats"].index(9000),
                         second["firstBeat"] + second["beats"].index(9000))

    async def test_character_without_beats(self):
        self.analysis.return_value = AudioAnalysisData(arousal=0.65)
        result = await self.plugin.get_preview("speaker")
        self.assertEqual(result["character"]["arousal"], 0.65)
        self.assertEqual(result["beats"], [])
        self.assertEqual(result["downbeats"], [])
        self.assertIn("loudness_analysis", self.analysis.await_args.kwargs["priority"])

    async def test_changes(self):
        active = self.mass.player_queues.get_player_active_queue
        active.return_value = None
        self.assertEqual((await self.plugin.get_preview("other"))["state"], "idle")
        active.return_value = self.queue
        self.queue.state = PlaybackState.PAUSED
        self.assertEqual((await self.plugin.get_preview("speaker"))["state"], "paused")
        self.analysis.assert_not_awaited()
        self.queue.state = PlaybackState.PLAYING
        self.analysis.return_value = None
        self.assertEqual((await self.plugin.get_preview("speaker"))["state"], "missing")
        active.side_effect = (self.queue, SimpleNamespace(queue_id="another-group"))
        self.assertEqual((await self.plugin.get_preview("speaker"))["state"], "changed")
