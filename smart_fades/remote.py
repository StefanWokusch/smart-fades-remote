"""Drop-in audio analysis provider for Music Assistant. No inference on the player host."""

from __future__ import annotations

import asyncio
import json
import math
import os
import time
from contextlib import AsyncExitStack, aclosing

import aiohttp
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import SetupFailedError
from music_assistant_models.media_items import AudioFormat
from yarl import URL

from music_assistant.models.audio_analysis import AudioAnalysisData
from music_assistant.models.audio_analysis_provider import AudioAnalysisProvider

from . import SUPPORTED_FEATURES
from .dispatch import dispatch
from .transport import tls_context

VERSION = 3
PROTOCOL = "smart-fades-pcm-v1"
RATE = 44100
MAX_SECONDS = 1800
MAX_RESPONSE = 1024 * 1024
OFFLINE = (aiohttp.ClientError, OSError, TimeoutError)
SOURCE_RETRY_SECONDS = 3600


class LocalAudioError(Exception):
    """The local PCM producer failed, even if the HTTP client reports a send error."""


def endpoint(prefix):
    url = URL(os.environ.get(prefix + "_URL", ""))
    if url.scheme != "https" or not url.host or url.user or url.query or url.fragment:
        raise ValueError(f"Set {prefix}_URL to the HTTPS worker address")
    return url


async def setup(mass, manifest, config):
    try:
        endpoints = [endpoint("SF_WORKER")]
        if os.environ.get("SF_WORKER_2_URL"):
            endpoints.append(endpoint("SF_WORKER_2"))
            if endpoints[0] == endpoints[1]:
                raise ValueError("Worker addresses must differ")
        context = tls_context()
    except (ValueError, RuntimeError) as exc:
        raise SetupFailedError(f"Smart Fades Remote configuration: {exc}") from exc
    provider = RemoteSmartFades(mass, manifest, config, SUPPORTED_FEATURES)
    provider.endpoints, provider.context = endpoints, context
    return provider


class RemoteSmartFades(AudioAnalysisProvider):
    """Keep smart playback available independently of worker uptime."""

    analysis_version = VERSION
    max_analysis_duration = MAX_SECONDS
    _job = None

    async def loaded_in_mass(self):
        await super().loaded_in_mass()
        self._retry_after = {}
        self._job = asyncio.create_task(self._loop(), name="smart_fades_remote")

    async def unload(self, is_removed=False):
        if self._job:
            self._job.cancel()
            await asyncio.gather(self._job, return_exceptions=True)
            self._job = None
        await super().unload(is_removed)

    # Live playback and regular scans must never block on a sleeping worker.
    # This provider owns a single shared background queue for local files only.
    async def start_analysis(self, session_id, streamdetails, audio_format):
        return False

    async def _start_analysis(self, session_id, streamdetails, audio_format):
        return False

    async def process_pcm_chunk(self, session_id, pcm_chunk):
        pass

    async def _finalize(self, session_id):
        return None

    async def _loop(self):
        timeout = aiohttp.ClientTimeout(total=900, sock_connect=5, sock_read=300)
        offline = set()
        startup = True
        async with AsyncExitStack() as stack:
            workers = []
            for url in self.endpoints:
                client = await stack.enter_async_context(aiohttp.ClientSession(
                    connector=aiohttp.TCPConnector(ssl=self.context, limit=1),
                    timeout=timeout, auto_decompress=False, trust_env=False,
                ))
                workers.append((url, client))

            def unavailable(worker, err):
                url = worker[0]
                if url not in offline:
                    self.logger.warning("Worker %s unavailable (%s)", url.host, err)
                offline.add(url)

            async def ready(worker):
                url, client = worker
                try:
                    async with client.get(url / "ready", timeout=8, allow_redirects=False) as r:
                        if r.status != 200 or await r.text() != f"{PROTOCOL}:{VERSION}":
                            raise ConnectionError(f"not ready or incompatible (HTTP {r.status})")
                except OFFLINE as exc:
                    unavailable(worker, exc)
                    return False
                if url in offline:
                    self.logger.info("Worker %s back online", url.host)
                    offline.discard(url)
                return True

            while not self.unloading:
                try:
                    flags = await asyncio.gather(*(ready(w) for w in workers))
                    active = [w for w, ok in zip(workers, flags) if ok]
                    if not active:
                        await asyncio.sleep(60)
                        continue
                    aa = self.mass.streams.audio_analysis
                    tracks = await aa._find_candidates_missing_analysis({self.domain: VERSION}, limit=0)
                    self.logger.info("Smart Fades Remote: %d pending, %d online", len(tracks), len(active))
                    # Check sleeping workers again between batches, even during a long first import.
                    for start in range(0, len(tracks), 16):
                        if start and offline:
                            active = [w for w in workers if w[0] not in offline or await ready(w)]
                        if not active:
                            break
                        failures = await dispatch(tracks[start:start + 16], active, self.process, OFFLINE)
                        for worker, error in failures:
                            unavailable(worker, error)
                            active.remove(worker)
                        if not active:
                            break
                except Exception:
                    self.logger.exception("Smart Fades Remote scan interrupted")
                    await asyncio.sleep(300)
                else:
                    await asyncio.sleep(60 if startup or offline else 900)
                    startup = False

    async def process(self, worker, row):
        url, client = worker
        aa = self.mass.streams.audio_analysis
        instance, item = row["provider_instance"], row["item_id"]
        key = (instance, item)
        if self._retry_after.get(key, 0) > time.monotonic():
            return
        self._retry_after.pop(key, None)
        source = self.mass.get_provider(instance)
        if not source or not source.available:
            return
        try:
            details = await source.get_stream_details(item, MediaType.TRACK)
            if (details.stream_type != StreamType.LOCAL_FILE
                    or not isinstance(details.path, str)
                    or not details.duration or not 1 <= details.duration <= MAX_SECONDS):
                return
            version = await aa.get_audio_analysis_version(item, instance, self.domain)
            if version is not None and version >= VERSION:
                return
        except Exception:
            self.logger.warning("Skipping unreadable local track %s", item, exc_info=True)
            return
        try:
            analysis = await self.analyze(url, client, details)
        except LocalAudioError as exc:
            self._retry_after[key] = time.monotonic() + SOURCE_RETRY_SECONDS
            self.logger.warning(
                "Local audio failed for %s/%s; skipping for %ds: %s",
                instance, item, SOURCE_RETRY_SECONDS, exc,
            )
            return
        except OFFLINE:
            # Let another worker retry this track if the connection fails.
            raise
        except Exception:
            self.logger.warning("No valid analysis for %s", item, exc_info=True)
            return
        if self.mass.get_provider(instance) is source and source.available:
            await aa.set_audio_analysis(
                item_id=item, provider_instance_id_or_domain=instance,
                aa_provider_domain=self.domain, analysis=analysis, analysis_version=VERSION,
            )
            self.logger.debug("Analyzed %s", item)

    async def analyze(self, url, client, details):
        fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=RATE,
                          bit_depth=16, channels=1)
        sent = 0
        source_error = None

        async def pcm():
            nonlocal sent, source_error
            try:
                async with aclosing(self.mass.streams.audio.get_media_stream(details, fmt)) as stream:
                    async for chunk in stream:
                        sent += len(chunk)
                        if sent > MAX_SECONDS * RATE * 2:
                            raise ValueError("PCM limit exceeded")
                        yield chunk
            except Exception as exc:
                # aiohttp wraps exceptions from its request body in ClientConnectionError.
                # Abort the upload, never let a truncated track look complete.
                source_error = exc
                raise

        try:
            body = await self._upload(url, client, pcm())
        except Exception:
            if source_error is not None:
                raise LocalAudioError(str(source_error)) from source_error
            raise
        duration = sent / (2 * RATE)
        if (details.stream_error or sent % 2 or abs(duration - details.duration) > 2
                or body["version"] != VERSION or body["bytes"] != sent):
            raise ValueError("Incomplete audio or incompatible result")
        return validate(body["analysis"], duration)

    @staticmethod
    async def _upload(url, client, pcm):
        async with client.post(url / "analyze", data=pcm, allow_redirects=False,
                               headers={"X-Protocol": f"{PROTOCOL}:{VERSION}"}) as r:
            if r.status == 422:
                raise ValueError("Worker rejected audio")
            if r.status != 200:
                raise ConnectionError(f"worker HTTP {r.status}")
            if not r.content_length or r.content_length > MAX_RESPONSE:
                raise ValueError("Invalid response size")
            return json.loads(await r.read())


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
