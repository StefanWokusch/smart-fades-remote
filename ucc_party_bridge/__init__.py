"""Read-only, player-scoped timing data for UCC. No access to audio or lights."""
from bisect import bisect_left, bisect_right
from math import ceil
from time import monotonic

from music_assistant.models.plugin import PluginProvider
from music_assistant_models.auth import Scope
from music_assistant_models.enums import MediaType, PlaybackState


async def setup(mass, manifest, config):
    return UCCPartyBridge(mass, manifest, config, set())


def preview(data, duration, position, speed):
    """Media timestamps in ms. Include history for delayed lights and a phase anchor."""
    start = max(0, position - 2 * speed)
    end = position + 10 * speed
    if duration:
        end = min(end, duration)
    beats = data.beats or []
    first = max(0, bisect_left(beats, start) - 1)
    last = bisect_right(beats, end)
    down = data.downbeats or []
    result = {
        "untilMs": round(end * 1000),
        "firstBeat": first,
        "beats": [round(t * 1000) for t in beats[first:last]],
        "downbeats": [round(t * 1000) for t in down[bisect_left(down, start):bisect_right(down, end)]],
        "beatsPerBar": data.beats_per_bar,
        "character": {
            "arousal": data.arousal, "valence": data.valence,
            "danceability": data.danceability, "energyLevel": data.energy_level,
        },
        "bands": {},
    }
    # Keep the original sample grid across overlapping windows.
    if duration and duration > 0:
        for name, values in (
            ("level", data.rms_energy), ("bass", data.band_rms_low),
            ("lowMid", data.band_rms_low_mid), ("mid", data.band_rms_mid),
            ("high", data.band_rms_high),
        ):
            if values:
                step = duration / len(values)
                i = int(start / step)
                j = ceil(end / step) + 1
                result["bands"][name] = {
                    "startMs": i * step * 1000, "stepMs": step * 1000,
                    "values": [round(v, 4) for v in values[i:j]],
                }
    return result


class UCCPartyBridge(PluginProvider):
    """Use MA's existing authenticated command transport and queue permissions."""

    _unregister = ()

    async def handle_async_init(self):
        outputs = self.mass.register_api_command(
            "ucc_party_bridge/outputs", self.get_outputs, required_scope=Scope.PLAYERS_READ
        )
        try:
            preview_command = self.mass.register_api_command(
                "ucc_party_bridge/preview", self.get_preview, required_scope=Scope.QUEUES_READ
            )
        except Exception:
            outputs()
            raise
        self._unregister = (preview_command, outputs)

    async def unload(self, is_removed=False):
        for unregister in self._unregister:
            unregister()
        self._unregister = ()
        await super().unload(is_removed)

    async def get_outputs(self) -> dict:
        """Expose only the permitted, available players' stable IDs and display names."""
        return {"version": 1, "outputs": [
            {"id": player.player_id, "name": player.name}
            for player in self.mass.players.all_players(return_unavailable=False)
        ]}

    async def get_preview(self, player_id: str) -> dict:
        """Follow the selected player's actual output, including group playback."""
        started = monotonic()
        result = {"version": 1}

        def reply(state):
            return {**result, "state": state, "processingMs": (monotonic() - started) * 1000}

        active = self.mass.player_queues.get_player_active_queue
        queue = active(player_id)
        if queue is None:
            return reply("idle")
        result["queueId"] = queue.queue_id
        item = queue.current_item
        if queue.state != PlaybackState.PLAYING or not queue.active or not item:
            return reply("paused" if queue.state == PlaybackState.PAUSED else "idle")
        sd = item.streamdetails
        if not sd or sd.media_type != MediaType.TRACK:
            return reply("missing")
        data = await self.mass.streams.audio_analysis.get_audio_analysis(
            sd.item_id, sd.provider, media_type=sd.media_type,
            priority=("smart_fades", "sonic_analysis", "loudness_analysis"),
        )
        # An awaited lookup can straddle a seek, skip or change of permissions.
        current = active(player_id)
        if (not current or current.queue_id != queue.queue_id or not current.active or current.state != PlaybackState.PLAYING
                or not current.current_item or current.current_item.queue_item_id != item.queue_item_id):
            return reply("changed")
        if not data or not (data.beats or data.downbeats or data.rms_energy
                            or data.arousal is not None):
            return reply("missing")
        position = max(0, current.corrected_elapsed_time)
        speed = current.playback_speed
        result.update(preview(data, data.duration or sd.duration or item.duration, position, speed))
        result.update(trackId=item.queue_item_id, positionMs=position * 1000,
                      speed=speed, crossfade=current.crossfade_enabled)
        return reply("playing")
