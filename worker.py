"""One pull consumer per Swarm replica. No listening ports or mounted library."""
import asyncio
import logging
import os
import random
import socket
import tempfile
import time
from types import SimpleNamespace

from smart_fades.transport import (
    ABORT, CHUNK, DATA, FILE_BLOCK, MAX_FILE_BYTES, MAX_SECONDS, PORT, PROTOCOL, RATE, VERSION,
    HIT_VERSION, SONIC_VERSION, close, read_frame, receive, send, tls_context,
)

LOGGER = logging.getLogger("smart_fades.worker")


def beat_hits(beat_logits, downbeat_logits, features):
    """Keep local model peaks at 50 Hz. Never insert events at predicted intervals."""
    import numpy as np

    # Logit > 0 means probability > 0.5. Keep one maximum within +/- 60 ms.
    # Require a simultaneous rise in the same log-mel input: a model can
    # continue predicting beats during a silent break or a sustained tone.
    beats = np.asarray(beat_logits).reshape(-1)
    downs = np.asarray(downbeat_logits).reshape(-1)
    if len(beats) != len(downs) or len(beats) != len(features):
        raise ValueError("Mismatched beat frame counts")
    rise = np.empty(len(features), dtype=np.float32)
    for start in range(0, len(features), 2048):
        end = min(len(features), start + 2048)
        prev = features[start - 1:start] if start else np.zeros_like(features[:1])
        delta = np.diff(features[start:end], axis=0, prepend=prev)
        rise[start:end] = np.maximum(delta, 0, out=delta).mean(axis=1)
    hits, accents = [], []
    for frame in np.flatnonzero(beats > 0):
        i = int(frame)
        start, stop = max(0, i - 3), i + 4
        if start + int(beats[start:stop].argmax()) != i:
            continue
        if hits and i - hits[-1] <= 3:
            continue
        if not rise[start:stop].max() > 0.01:
            continue
        hits.append(i)
        if downs[start:stop].max() > 0:
            accents.append(i)
    return {"frames": hits, "downbeats": accents}


def with_hits(base):
    """One sequential file per worker. Reuse the stock model's stitched logits."""
    class HitProvider(base):
        hit_version = HIT_VERSION

        def _beat_activations(self, beat_logits, downbeat_logits):
            self._raw_peaks = (beat_logits.detach().cpu().numpy(),
                               downbeat_logits.detach().cpu().numpy())
            return super()._beat_activations(beat_logits, downbeat_logits)

        async def _infer_beat_timings(self, feats):
            self._raw_peaks = self._hits = None
            try:
                grid = await super()._infer_beat_timings(feats)
                self._hits = await asyncio.to_thread(beat_hits, *self._raw_peaks, feats)
                return grid
            finally:
                self._raw_peaks = None

        def _build_analysis(self, *args, **kwargs):
            result = super()._build_analysis(*args, **kwargs)
            result.extra_data = {**(result.extra_data or {}), "beat_hits_v1": self._hits}
            return result

    return HitProvider


async def analyzer(domain="smart_fades"):
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.enums import ProviderType
    from music_assistant_models.provider import ProviderManifest
    from music_assistant.helpers.util import verify_system_meets_requirements
    if domain == "smart_fades":
        await verify_system_meets_requirements(
            feature_name="Smart Fades", min_memory_gb=4, min_cpu_cores=2, require_ml_inference=True
        )
        import torch
        from music_assistant.providers.smart_fades.provider import SmartFadesProvider
        provider_type, version = with_hits(SmartFadesProvider), VERSION
        torch.set_num_threads(2)
        torch.set_num_interop_threads(1)
    elif domain == "sonic_analysis":
        # Always started after the worker's initial CPU check and torch setup.
        from music_assistant.providers.sonic_analysis import SonicAnalysisProvider
        provider_type, version = SonicAnalysisProvider, SONIC_VERSION
    else:
        raise ValueError("Unknown analyzer")
    if provider_type.analysis_version != version:
        raise RuntimeError("Unsupported analyzer version. Use the specified worker image.")
    # Only the analysis hooks run here. MA's database and playback never run on the worker.
    controller = SimpleNamespace(analysis_semaphore=asyncio.Semaphore(2),
                                 playback_active=lambda: False)
    mass = SimpleNamespace(cache=None, streams=SimpleNamespace(audio_analysis=controller),
                           create_task=asyncio.create_task)
    base = dict(type=ProviderType.AUDIO_ANALYSIS, domain=domain)
    provider = provider_type(
        mass, ProviderManifest(**base, name=domain, description="", codeowners=[]),
        ProviderConfig(**base, values={}, instance_id=domain), set(),
    )
    await provider._load_models()
    return provider


class SonicEngine:
    """Lazily load once per replica. Keep pulls for Smart Fades alive on model errors."""

    def __init__(self):
        self.provider = None
        self.retry_at = 0

    async def get(self):
        if self.provider is None:
            LOGGER.info("Loading Sonic Analysis model")
            try:
                self.provider = await analyzer("sonic_analysis")
            except Exception:
                self.retry_at = time.monotonic() + 300
                LOGGER.exception("Sonic model unavailable, pausing Sonic pulls for 5 minutes")
                raise
        return self.provider


def audio_input(duration):
    from music_assistant_models.enums import ContentType
    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.streamdetails import StreamDetails

    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=RATE, bit_depth=16, channels=1)
    return StreamDetails(provider="remote", item_id="audio", audio_format=fmt, duration=duration), fmt


async def receive_file(reader, source):
    size = 0
    while True:
        async with asyncio.timeout(90):
            frame = await read_frame(reader, FILE_BLOCK + 1)
        if frame == ABORT:
            return None
        if not frame:
            if not size:
                raise ValueError("Empty file")
            await asyncio.to_thread(source.seek, 0)
            return size
        size += len(frame) - 1
        if not frame.startswith(DATA) or len(frame) == 1 or size > MAX_FILE_BYTES:
            raise ValueError("Invalid file block")
        await asyncio.to_thread(source.write, memoryview(frame)[1:])


class DecodeError(ValueError):
    """The input could not be decoded into sufficiently complete audio."""


async def decoder_message(stream):
    # Drain continuously even for corrupt files. Keep only a small diagnostic.
    sample = bytearray()
    while block := await stream.read(8192):
        sample.extend(block[:512 - len(sample)])
    text = sample.decode("utf-8", "replace")
    safe = "".join(c if c.isprintable() else " " for c in text)
    return " ".join(safe.split())[:320]


async def decode(engine, job, source, duration):
    # A seekable input handles MP4/M4A with metadata at the end. Only allow the
    # inherited descriptor as input, including for any nested demuxer requests.
    proc = await asyncio.create_subprocess_exec(
        # A bad packet (including junk after the last MP3 frame) need not
        # invalidate the entire track. Still reject widespread frame errors.
        "ffmpeg", "-nostdin", "-v", "error", "-max_error_rate", "0.01", "-threads", "1",
        "-protocol_whitelist", "fd", "-i", "fd:", "-map", "0:a:0",
        "-ac", "1", "-ar", str(RATE), "-f", "s16le", "pipe:1",
        stdin=source, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    diagnostic = asyncio.create_task(decoder_message(proc.stderr))
    count = 0
    try:
        while True:
            try:
                chunk = await proc.stdout.readexactly(CHUNK)
            except asyncio.IncompleteReadError as exc:
                chunk = exc.partial
            if not chunk:
                break
            count += len(chunk)
            if count > min(MAX_SECONDS, duration + 2) * CHUNK or len(chunk) % 2:
                raise DecodeError("Decoded audio exceeds declared duration")
            await engine.process_pcm_chunk(job, chunk)
            if len(chunk) < CHUNK:
                break
        code = await proc.wait()
        message = await diagnostic
        seconds = count / CHUNK
        if code:
            raise DecodeError(f"FFmpeg exit {code} at {seconds:.2f}/{duration:.2f}s: {message}")
        # A single broken header can hide many missing frames. Require close
        # agreement with the library duration even for short damaged tracks.
        tolerance = min(2, duration * 0.01) if message else 2
        if count < CHUNK or abs(seconds - duration) > tolerance:
            raise DecodeError(f"Incomplete audio {seconds:.2f}/{duration:.2f}s: {message}")
        if message:
            LOGGER.info("Recovered audio for %s (%.2f/%.2fs): %s", job, seconds, duration, message)
        return count
    finally:
        try:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                # stderr already has its own reader. Drain stdout before waiting.
                while await proc.stdout.read(65536):
                    pass
                await proc.wait()
        finally:
            await asyncio.gather(diagnostic, return_exceptions=True)


async def analyze_file(engine, job, source, duration):
    if isinstance(engine, SonicEngine):
        engine = await engine.get()
    details, fmt = audio_input(duration)
    try:
        if not await engine._start_analysis(job, details, fmt):
            raise RuntimeError("Could not start analyzer")
        count = await decode(engine, job, source, duration)
        result = await engine._finalize(job)
        if result is None:
            raise ValueError("No analysis")
        return count, result.to_dict()
    finally:
        await engine.cancel(job)


async def analyze(engine, job, reader, writer, duration):
    if type(duration) not in (int, float) or not 1 <= duration <= MAX_SECONDS:
        raise ValueError("Invalid job duration")
    with tempfile.TemporaryFile() as source:
        size = await receive_file(reader, source)
        if size is None:
            LOGGER.warning("Source aborted job %s, ready for next track", job)
            return
        LOGGER.info("Received %d original bytes for %s, decoding locally", size, job)
        task = asyncio.create_task(analyze_file(engine, job, source, duration))
        try:
            while not (await asyncio.wait({task}, timeout=20))[0]:
                if reader.at_eof():
                    raise ConnectionError("Server disconnected")
                await send(writer, "busy", job=job)
            try:
                count, data = task.result()
            except Exception as exc:
                LOGGER.warning("Decode or analysis failed for %s: %s", job, exc)
                await send(writer, "failed", job=job, decode=isinstance(exc, DecodeError))
                return
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    try:
        await send(writer, "result", job=job, bytes=size, pcm_bytes=count, analysis=data)
    except ValueError as exc:
        # A non-finite score must not cause a reconnect and an immediate retry loop.
        LOGGER.warning("Invalid analysis for %s: %s", job, exc)
        await send(writer, "failed", job=job, decode=False)
        return
    LOGGER.info("Sent analysis for %s (%.1fs of audio)", job, count / CHUNK)


async def session(engine, context, host, port=PORT, *, sonic=None):
    async with asyncio.timeout(15):
        reader, writer = await asyncio.open_connection(host, port, ssl=context,
                                                       ssl_shutdown_timeout=3)
    try:
        await send(writer, "register", protocol=PROTOCOL, name=socket.gethostname())
        reply = await receive(reader, timeout=15)
        if reply["type"] != "registered" or reply.get("protocol") != PROTOCOL:
            raise ValueError("Incompatible server")
        LOGGER.info("Registered with %s:%d, waiting for tracks", host, port)
        while True:
            capable = sonic is not None and time.monotonic() >= sonic.retry_at
            await send(writer, "ready", hit_version=getattr(engine, "hit_version", None),
                       sonic_version=SONIC_VERSION if capable else None)
            msg = await receive(reader, timeout=120)
            if msg["type"] == "wait":
                await asyncio.sleep(min(30, max(0.1, msg["seconds"])))
                continue
            if msg["type"] != "job":
                raise ValueError("Expected a job")
            domain = msg.get("domain", "smart_fades")  # original file-v2 server
            if domain != "smart_fades" and not (domain == "sonic_analysis" and capable):
                raise ValueError("Unsupported analysis request")
            selected = sonic if domain == "sonic_analysis" else engine
            LOGGER.info("Starting job %s (%s)", msg["job"], domain)
            async with asyncio.timeout(1500):
                await analyze(selected, msg["job"], reader, writer, msg["duration"])
    finally:
        await close(writer)


async def main():
    context = tls_context()
    host = os.environ.get("SF_SERVER", "music-assistant")
    LOGGER.info("Preparing analyzer for %s:%d", host, PORT)
    engine = await analyzer()
    sonic = SonicEngine()
    while True:
        try:
            await session(engine, context, host, sonic=sonic)
        except (OSError, EOFError) as exc:
            LOGGER.warning("Connection to %s interrupted (%s), reconnecting", host, exc)
        except Exception:
            LOGGER.exception("Worker session failed, reconnecting")
        await asyncio.sleep(random.uniform(3, 8))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
