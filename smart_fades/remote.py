"""Pull-based Smart Fades provider. The MA host owns file access, storage and mixing."""
from __future__ import annotations

import asyncio
import math
import os
import stat
import uuid
from contextlib import aclosing

from music_assistant_models.enums import MediaType, StreamType
from music_assistant_models.errors import SetupFailedError

from music_assistant.models.audio_analysis import AudioAnalysisData
from music_assistant.models.audio_analysis_provider import AudioAnalysisProvider

from . import SUPPORTED_FEATURES
from .dispatch import PullQueue
from .transport import (
    ABORT, CHUNK, DATA, FILE_BLOCK, MAX_FILE_BYTES, MAX_RESULT, MAX_SECONDS, PORT, PROTOCOL, VERSION,
    BEAT_VERSION, SONIC_VERSION, close, receive, send, tls_context, write_frame,
)

SOURCE_RETRY_SECONDS = 3600


class LocalAudioError(Exception):
    """The library file could not be opened or read."""


async def setup(mass, manifest, config, *, auto_setup=False):
    try:
        context = tls_context(server=True)
    except (ValueError, RuntimeError) as exc:
        raise SetupFailedError(f"Smart Fades Remote configuration: {exc}") from exc
    provider = RemoteSmartFades(mass, manifest, config, SUPPORTED_FEATURES)
    provider.context = context
    return provider


class RemoteAnalysis(AudioAnalysisProvider):
    """Local-file queue with no inference or playback tap on the server."""

    max_analysis_duration = MAX_SECONDS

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
        rows = await aa._find_candidates_missing_analysis(
            {self.domain: self.analysis_version}, limit=0
        )
        self.logger.debug("%s: %d pending", self.domain, len(rows))
        return rows


class OptionalAnalysis(RemoteAnalysis):
    """The Smart Fades listener routes capable workers to this optional queue."""

    async def handle_async_init(self):
        await super().handle_async_init()
        self._queue = PullQueue(self._fetch)


class RemoteSonic(OptionalAnalysis):
    analysis_version = SONIC_VERSION


class RemoteBeats(OptionalAnalysis):
    analysis_version = BEAT_VERSION


class RemoteSmartFades(RemoteAnalysis):
    """Keep smart playback available independently of worker uptime."""

    analysis_version = VERSION
    _server = None

    async def handle_async_init(self):
        await super().handle_async_init()
        # Fail setup on a bind conflict, before MA announces this provider.
        await self._bind("0.0.0.0", PORT)

    async def _bind(self, host, port):
        self._sessions_remote = set()
        self._stopping = False
        self._queue = PullQueue(self._fetch)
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
            cursor = 0
            while not self._stopping:
                pull = await receive(reader)
                if pull["type"] != "ready":
                    raise ValueError("Expected a worker pull")
                providers = [self]
                for domain, capability, cls in (
                    ("sonic_analysis", "sonic_version", RemoteSonic),
                    ("beat_detection", "beat_version", RemoteBeats),
                ):
                    if pull.get(capability) == cls.analysis_version:
                        optional = self.mass.get_provider(domain)
                        if isinstance(optional, cls) and optional.available:
                            providers.append(optional)
                for offset in range(len(providers)):
                    index = (cursor + offset) % len(providers)
                    provider = providers[index]
                    key = await provider._queue.claim()
                    if key is not None:
                        await self._job(reader, writer, name, provider, key)
                        cursor = index + 1
                        break
                else:
                    await send(writer, "wait", seconds=10)
        except (OSError, EOFError, ValueError) as exc:
            self.logger.info("Smart Fades worker %r disconnected: %s", name, exc)
        except Exception:
            self.logger.exception("Smart Fades session failed for %r", name)
        finally:
            await close(writer)

    async def _job(self, reader, writer, name, provider, key):
        queue = provider._queue
        retry = True
        delay = 0
        try:
            instance, item = key
            job = uuid.uuid4().hex
            started = False
            try:
                async with asyncio.timeout(60):
                    source, details = await self._details(instance, item, provider)
                if details is None:
                    retry = False
                    await send(writer, "wait", seconds=0.1)
                    return
                await send(writer, "job", job=job, duration=details.duration, domain=provider.domain)
                started = True
                async with asyncio.timeout(600):
                    sent = await self._stream_file(writer, details)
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
            async with asyncio.timeout(900):
                while True:
                    msg = await receive(reader, MAX_RESULT, timeout=90)
                    if msg.get("job") != job:
                        raise ValueError("Mismatched job id")
                    if msg["type"] != "busy":
                        break
            if msg["type"] == "failed":
                retry = False
                delay = queue.decode_delay(key) if msg.get("decode") is True else SOURCE_RETRY_SECONDS
                self.logger.warning("%s worker %r could not analyze %s/%s (job %s), retry in %ds",
                                    provider.domain, name, instance, item, job, delay)
                return
            if msg["type"] != "result" or msg.get("bytes") != sent:
                raise ValueError("Incomplete worker result")
            decoded = msg.get("pcm_bytes")
            if (type(decoded) is not int or decoded % 2 or not CHUNK <= decoded <= MAX_SECONDS * CHUNK
                    or abs(decoded / CHUNK - details.duration) > 2):
                raise ValueError("Invalid decoded duration")
            if provider is self:
                analysis = validate(msg["analysis"], decoded / CHUNK)
            else:
                if self.mass.get_provider(provider.domain) is not provider or not provider.available:
                    retry = False
                    return
                try:
                    validator = validate_beats if isinstance(provider, RemoteBeats) else validate_sonic
                    analysis = validator(msg.get("analysis"), decoded / CHUNK)
                except ValueError as exc:
                    retry = False
                    delay = SOURCE_RETRY_SECONDS
                    self.logger.warning("Rejected %s result for %s/%s (job %s), retry in %ds: %s",
                                        provider.domain, instance, item, job, delay, exc)
                    return
            if self.mass.get_provider(instance) is source and source.available:
                await self.mass.streams.audio_analysis.set_audio_analysis(
                    item_id=item, provider_instance_id_or_domain=instance,
                    aa_provider_domain=provider.domain, analysis=analysis,
                    analysis_version=provider.analysis_version,
                )
                self.logger.debug("Analyzed %s via %r", item, name)
            retry = False
        finally:
            queue.finish(key, retry=retry, delay=delay)

    async def _details(self, instance, item, provider):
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
            item, instance, provider.domain
        )
        return source, None if version is not None and version >= provider.analysis_version else details

    async def _file_blocks(self, details):
        # Respect the filesystem provider's open-time checks. Never accept a path
        # from a worker, nor fall back to opening a path if the provider refuses.
        try:
            paths, fds = await self.mass.streams.audio.open_local_files(details, [details.path])
            if fds:
                source = os.fdopen(fds[0], "rb", buffering=0)
            else:
                source = await asyncio.to_thread(open, paths[0], "rb", buffering=0)
            with source:
                info = await asyncio.to_thread(os.fstat, source.fileno())
                if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_FILE_BYTES:
                    raise ValueError("Expected a regular audio file of at most 2 GiB")
                remaining = info.st_size
                while remaining:
                    data = await asyncio.to_thread(source.read, min(remaining, FILE_BLOCK))
                    if not data:
                        raise ValueError("Incomplete file")
                    remaining -= len(data)
                    yield data
                after = await asyncio.to_thread(os.fstat, source.fileno())
                if (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
                    raise ValueError("File changed during transfer")
        except Exception as exc:
            raise LocalAudioError(str(exc)) from exc

    async def _stream_file(self, writer, details):
        sent = 0
        async with aclosing(self._file_blocks(details)) as blocks:
            async for data in blocks:
                await write_frame(writer, DATA + data)
                sent += len(data)
        await write_frame(writer, b"")
        return sent


def validate_sonic(data, seconds):
    """Only accept complete MA 2.11.1 Sonic rows, never timing or tag overrides."""
    scalars = (
        "energy", "danceability", "valence", "arousal", "instrumentalness", "acousticness",
        "brightness", "harmonic_complexity", "roughness", "rhythmic_regularity",
    )
    fields = (*scalars, "duration", "true_peak", "loudness_integrated", "loudness_range")

    def finite(value):
        return type(value) in (float, int) and -1e10 < value < 1e10

    if not isinstance(data, dict) or not all(finite(data.get(k)) for k in fields):
        raise ValueError("Invalid Sonic measurements")
    if abs(data["duration"] - seconds) > 0.1 or any(not 0 <= data[k] <= 1 for k in scalars):
        raise ValueError("Invalid Sonic duration or score")
    clean = {k: data[k] for k in fields}
    for key, size in (("rms_energy", 1800), ("spectral_centroid", 1800), ("clap_embedding", 1024)):
        values = data.get(key)
        if not isinstance(values, list) or len(values) != size or not all(map(finite, values)):
            raise ValueError(f"Invalid Sonic {key}")
        clean[key] = values
    if not math.isclose(math.hypot(*clean["clap_embedding"]), 1, abs_tol=0.001):
        raise ValueError("Invalid Sonic embedding norm")
    return AudioAnalysisData.from_dict(clean)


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


def validate_beats(data, seconds):
    """Store only aligned detections. Never contribute timing fields to the mixer."""
    extra = data.get("extra_data") if isinstance(data, dict) else None
    hits = extra.get("beat_detection_v1") if isinstance(extra, dict) else None
    if not isinstance(hits, dict):
        raise ValueError("Missing hit analysis")
    clean = {}
    for key in ("frames", "downbeats"):
        seq = hits.get(key)
        if (not isinstance(seq, list) or len(seq) > seconds * 13 + 2
                or any(type(i) is not int or not 0 <= i <= seconds * 50 + 1 for i in seq)
                or any(b - a < 4 for a, b in zip(seq, seq[1:]))):
            raise ValueError("Invalid hit frames")
        clean[key] = seq
    if not set(clean["downbeats"]).issubset(clean["frames"]):
        raise ValueError("Downbeat without a hit")
    for key in ("strength", "bass", "high"):
        seq = hits.get(key)
        if (not isinstance(seq, list) or len(seq) != len(clean["frames"])
                or any(type(v) is not int or not 0 <= v <= 100 for v in seq)):
            raise ValueError(f"Invalid hit {key}")
        clean[key] = seq
    return AudioAnalysisData.from_dict({"extra_data": {"beat_detection_v1": clean}})
