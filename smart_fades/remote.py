"""Pull-based Smart Fades provider. The MA host owns decoding, storage and mixing."""
from __future__ import annotations

import asyncio
import math
import uuid
from contextlib import aclosing

from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import SetupFailedError
from music_assistant_models.media_items import AudioFormat

from music_assistant.models.audio_analysis import AudioAnalysisData
from music_assistant.models.audio_analysis_provider import AudioAnalysisProvider

from . import SUPPORTED_FEATURES
from .dispatch import PullQueue
from .transport import (
    ABORT, CHUNK, MAX_RESULT, MAX_SECONDS, PORT, PROTOCOL, RATE, VERSION,
    close, receive, send, tls_context, write_frame,
)

SOURCE_RETRY_SECONDS = 3600


class LocalAudioError(Exception):
    """The local PCM producer failed independently of the worker connection."""


async def setup(mass, manifest, config, *, auto_setup=False):
    try:
        context = tls_context(server=True)
    except (ValueError, RuntimeError) as exc:
        raise SetupFailedError(f"Smart Fades Remote configuration: {exc}") from exc
    provider = RemoteSmartFades(mass, manifest, config, SUPPORTED_FEATURES)
    provider.context = context
    return provider


class RemoteSmartFades(AudioAnalysisProvider):
    """Keep smart playback available independently of worker uptime."""

    analysis_version = VERSION
    max_analysis_duration = MAX_SECONDS
    _server = None

    async def handle_async_init(self):
        await super().handle_async_init()
        # Fail setup on a bind conflict, before MA announces this provider.
        await self._bind("0.0.0.0", PORT)

    async def _bind(self, host, port):
        self._sessions_remote = set()
        self._stopping = False
        self._queue = PullQueue(self._fetch)
        self._decoders = asyncio.Semaphore(2)
        self._server = await asyncio.start_server(
            self._accept, host, port, ssl=self.context, ssl_handshake_timeout=10,
            ssl_shutdown_timeout=3, start_serving=False,
        )

    async def loaded_in_mass(self):
        await super().loaded_in_mass()
        await self._server.start_serving()
        self.logger.info("Smart Fades Remote listening for workers on port %d", PORT)

    async def _stop(self):
        if self._server is None:
            return
        self._stopping = True
        self._server.close()
        tasks = list(self._sessions_remote)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._server.wait_closed()
        self._server = None

    async def unload(self, is_removed=False):
        await self._stop()
        await super().unload(is_removed)

    # Only local files requested through the pull queue are sent to a worker.
    async def start_analysis(self, session_id, streamdetails, audio_format):
        return False

    async def _start_analysis(self, session_id, streamdetails, audio_format):
        return False

    async def process_pcm_chunk(self, session_id, pcm_chunk):
        pass

    async def _finalize(self, session_id):
        return None

    async def _fetch(self):
        aa = self.mass.streams.audio_analysis
        rows = await aa._find_candidates_missing_analysis({self.domain: VERSION}, limit=0)
        self.logger.debug("Smart Fades Remote: %d pending", len(rows))
        return rows

    def _accept(self, reader, writer):
        if self._stopping:
            writer.close()
            return
        task = asyncio.create_task(self._serve(reader, writer))
        self._sessions_remote.add(task)
        def disconnected(done):
            # A task cancelled before its first step never enters _serve's finally.
            writer.close()
            self._sessions_remote.discard(done)
        task.add_done_callback(disconnected)

    async def _serve(self, reader, writer):
        name = "unknown"
        try:
            hello = await receive(reader, timeout=10)
            if hello["type"] != "register" or hello.get("protocol") != PROTOCOL:
                raise ValueError("Incompatible Smart Fades worker")
            name = str(hello.get("name", "worker"))[:80]
            await send(writer, "registered", protocol=PROTOCOL)
            self.logger.info("Smart Fades worker %r registered", name)
            while not self._stopping:
                if (await receive(reader))["type"] != "ready":
                    raise ValueError("Expected a worker pull")
                if self._decoders.locked():
                    await send(writer, "wait", seconds=2)
                    continue
                await self._job(reader, writer, name)
        except (OSError, EOFError, ValueError) as exc:
            self.logger.info("Smart Fades worker %r disconnected: %s", name, exc)
        except Exception:
            self.logger.exception("Smart Fades session failed for %r", name)
        finally:
            await close(writer)

    async def _job(self, reader, writer, name):
        key = None
        retry = True
        delay = 0
        try:
            async with self._decoders:
                key = await self._queue.claim()
                if key is None:
                    await send(writer, "wait", seconds=10)
                    return
                instance, item = key
                job = uuid.uuid4().hex
                started = False
                try:
                    async with asyncio.timeout(60):
                        source, details = await self._details(instance, item)
                    if details is None:
                        retry = False
                        await send(writer, "wait", seconds=0.1)
                        return
                    await send(writer, "job", job=job)
                    started = True
                    async with asyncio.timeout(600):
                        sent = await self._stream(writer, details)
                except LocalAudioError as exc:
                    retry = False
                    delay = SOURCE_RETRY_SECONDS
                    self.logger.warning("Local audio failed for %s/%s; skipping for %ds: %s",
                                        instance, item, delay, exc)
                    if started:
                        await write_frame(writer, ABORT)
                    else:
                        await send(writer, "wait", seconds=0.1)
                    return
            # Release the NAS decoder while this replica does the expensive work.
            async with asyncio.timeout(900):
                while True:
                    msg = await receive(reader, MAX_RESULT, timeout=90)
                    if msg.get("job") != job:
                        raise ValueError("Mismatched job id")
                    if msg["type"] != "busy":
                        break
            if msg["type"] == "failed":
                retry = False
                delay = SOURCE_RETRY_SECONDS
                self.logger.warning("Worker %r could not analyze %s/%s", name, instance, item)
                return
            if msg["type"] != "result" or msg.get("bytes") != sent:
                raise ValueError("Incomplete worker result")
            analysis = validate(msg["analysis"], sent / CHUNK)
            if self.mass.get_provider(instance) is source and source.available:
                await self.mass.streams.audio_analysis.set_audio_analysis(
                    item_id=item, provider_instance_id_or_domain=instance,
                    aa_provider_domain=self.domain, analysis=analysis, analysis_version=VERSION,
                )
                self.logger.debug("Analyzed %s via %r", item, name)
            retry = False
        finally:
            if key is not None:
                self._queue.finish(key, retry=retry, delay=delay)

    async def _details(self, instance, item):
        source = self.mass.get_provider(instance)
        if not source or not source.available:
            return source, None
        try:
            details = await source.get_stream_details(item, MediaType.TRACK)
            if (details.stream_type != StreamType.LOCAL_FILE
                    or not isinstance(details.path, str)
                    or not details.duration or not 1 <= details.duration <= MAX_SECONDS):
                return source, None
        except Exception as exc:
            raise LocalAudioError(str(exc)) from exc
        version = await self.mass.streams.audio_analysis.get_audio_analysis_version(
            item, instance, self.domain
        )
        return source, None if version is not None and version >= VERSION else details

    async def _pcm(self, details):
        fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=RATE,
                          bit_depth=16, channels=1)
        try:
            async with aclosing(self.mass.streams.audio.get_media_stream(details, fmt)) as stream:
                async for chunk in stream:
                    yield chunk
        except Exception as exc:
            raise LocalAudioError(str(exc)) from exc

    async def _stream(self, writer, details):
        sent = 0
        buffer = bytearray()
        async with aclosing(self._pcm(details)) as pcm:
            async for chunk in pcm:
                sent += len(chunk)
                if sent > MAX_SECONDS * CHUNK:
                    raise LocalAudioError("PCM limit exceeded")
                buffer.extend(chunk)
                while len(buffer) >= CHUNK:
                    await write_frame(writer, buffer[:CHUNK])
                    del buffer[:CHUNK]
        if (details.stream_error or sent < CHUNK or sent % 2
                or abs(sent / CHUNK - details.duration) > 2):
            raise LocalAudioError("Incomplete audio")
        if buffer:
            await write_frame(writer, buffer)
        await write_frame(writer, b"")
        return sent


def validate(data, seconds):
    """Accept only Smart Fades fields, never foreign metadata or arbitrary objects."""
    fields = ("duration", "bpm", "beats", "downbeats", "beats_per_bar", "key", "mode",
              "rms_energy", "spectral_centroid", "vocal_activity", "band_rms_low",
              "band_rms_low_mid", "band_rms_mid", "band_rms_high")
    result = AudioAnalysisData.from_dict({k: data[k] for k in fields})
    if not result.duration or not math.isclose(result.duration, seconds, abs_tol=0.1):
        raise ValueError("Worker returned wrong duration")
    for field in fields[7:]:
        seq = getattr(result, field)
        if seq is not None and (len(seq) != 1800 or not all(map(math.isfinite, seq))):
            raise ValueError(f"Invalid {field}")
    for seq in (result.beats, result.downbeats):
        if seq is None or any(not 0 <= t <= seconds + 0.1 for t in seq) or sorted(seq) != seq:
            raise ValueError("Bad beat sequence")
    return result
