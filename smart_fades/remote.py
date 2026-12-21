"""Drop-in audio analysis provider for Music Assistant. No inference on the player host."""

from __future__ import annotations

import asyncio
import json
import math
import os
from contextlib import aclosing
from pathlib import Path

import aiohttp
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import SetupFailedError
from music_assistant_models.media_items import AudioFormat
from yarl import URL

from music_assistant.models.audio_analysis import AudioAnalysisData
from music_assistant.models.audio_analysis_provider import AudioAnalysisProvider

from . import SUPPORTED_FEATURES

VERSION = 3
PROTOCOL = "smart-fades-pcm-v1"
RATE = 44100
MAX_SECONDS = 1800
MAX_RESPONSE = 1024 * 1024


def settings():
    url = URL(os.environ.get("SF_WORKER_URL", ""))
    if url.scheme != "https" or not url.host or url.user or url.query or url.fragment:
        raise ValueError("Set SF_WORKER_URL to the HTTPS worker address")
    pin = bytes.fromhex(os.environ.get("SF_WORKER_SHA256", "").replace(":", ""))
    if len(pin) != 32:
        raise ValueError("Set SF_WORKER_SHA256 to the worker certificate fingerprint")
    token = Path(os.environ.get("SF_TOKEN_FILE", "/run/secrets/sf_token")).read_text().strip()
    if not token.isascii() or not token.isalnum() or len(token) < 32:
        raise ValueError("Use a random hex token with at least 32 characters")
    return url, aiohttp.Fingerprint(pin), token


async def setup(mass, manifest, config):
    try:
        url, pin, token = settings()
    except (ValueError, OSError) as exc:
        raise SetupFailedError(f"Smart Fades Remote configuration: {exc}") from exc
    provider = RemoteSmartFades(mass, manifest, config, SUPPORTED_FEATURES)
    provider.url, provider.pin, provider.token = url, pin, token
    return provider


class RemoteSmartFades(AudioAnalysisProvider):
    """Keep smart playback available independently of worker uptime."""

    analysis_version = VERSION
    max_analysis_duration = MAX_SECONDS
    _job = None

    async def loaded_in_mass(self):
        await super().loaded_in_mass()
        self._job = asyncio.create_task(self._loop(), name="smart_fades_remote")

    async def unload(self, is_removed=False):
        if self._job:
            self._job.cancel()
            await asyncio.gather(self._job, return_exceptions=True)
            self._job = None
        await super().unload(is_removed)

    # Live playback and regular scans must never block on a sleeping worker.
    # This provider owns a single serial background pass for local files only.
    async def start_analysis(self, session_id, streamdetails, audio_format):
        return False

    async def _start_analysis(self, session_id, streamdetails, audio_format):
        return False

    async def process_pcm_chunk(self, session_id, pcm_chunk):
        pass

    async def _finalize(self, session_id):
        return None

    async def _loop(self):
        offline = False
        startup = True
        timeout = aiohttp.ClientTimeout(total=900, sock_connect=5, sock_read=300)
        async with aiohttp.ClientSession(
            headers={"Authorization": "Bearer " + self.token},
            connector=aiohttp.TCPConnector(ssl=self.pin, limit=1),
            timeout=timeout, auto_decompress=False, trust_env=False,
        ) as client:
            while not self.unloading:
                try:
                    async with client.get(self.url / "ready", timeout=8, allow_redirects=False) as r:
                        if r.status != 200 or await r.text() != f"{PROTOCOL}:{VERSION}":
                            raise ConnectionError(f"worker not ready or incompatible (HTTP {r.status})")
                    if offline:
                        self.logger.info("Worker online again, checking pending tracks")
                    offline = False
                    await self.scan(client)
                except (aiohttp.ClientError, OSError, TimeoutError) as exc:
                    if not offline:
                        self.logger.warning("Worker unavailable (%s). Retrying in 60s.", exc)
                    offline = True
                    await asyncio.sleep(60)
                except Exception:
                    self.logger.exception("Smart Fades Remote scan interrupted")
                    await asyncio.sleep(300)
                else:
                    # The local filesystem providers can load after the analysis provider.
                    await asyncio.sleep(60 if startup else 900)
                    startup = False

    async def scan(self, client):
        aa = self.mass.streams.audio_analysis
        # The same query as MA's filesystem analysis, including version and retry rules.
        tracks = await aa._find_candidates_missing_analysis({self.domain: VERSION}, limit=0)
        self.logger.info("Smart Fades Remote: %d pending tracks", len(tracks))
        for row in tracks:
            if self.unloading:
                return
            instance, item = row["provider_instance"], row["item_id"]
            source = self.mass.get_provider(instance)
            if not source or not source.available:
                continue
            try:
                details = await source.get_stream_details(item, MediaType.TRACK)
                if (details.stream_type != StreamType.LOCAL_FILE
                        or not isinstance(details.path, str)
                        or not details.duration or not 1 <= details.duration <= MAX_SECONDS):
                    continue
                version = await aa.get_audio_analysis_version(item, instance, self.domain)
                if version is not None and version >= VERSION:
                    continue
            except Exception:
                self.logger.warning("Skipping unreadable local track %s", item, exc_info=True)
                continue
            try:
                analysis = await self.analyze(client, details)
            except (aiohttp.ClientError, OSError, TimeoutError):
                # Stop the batch on network loss. Never label the track as defective.
                raise
            except Exception:
                self.logger.warning("No valid analysis for %s", item, exc_info=True)
                continue
            if self.mass.get_provider(instance) is source and source.available:
                await aa.set_audio_analysis(
                    item_id=item, provider_instance_id_or_domain=instance,
                    aa_provider_domain=self.domain, analysis=analysis, analysis_version=VERSION,
                )
                self.logger.debug("Analyzed %s", item)

    async def analyze(self, client, details):
        fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=RATE,
                          bit_depth=16, channels=1)
        sent = 0

        async def pcm():
            nonlocal sent
            async with aclosing(self.mass.streams.audio.get_media_stream(details, fmt)) as stream:
                async for chunk in stream:
                    sent += len(chunk)
                    if sent > MAX_SECONDS * RATE * 2:
                        raise ValueError("PCM limit exceeded")
                    yield chunk

        async with client.post(self.url / "analyze", data=pcm(), allow_redirects=False,
                               headers={"X-Protocol": f"{PROTOCOL}:{VERSION}"}) as r:
            if r.status == 422:
                raise ValueError("Worker rejected audio")
            if r.status != 200:
                raise ConnectionError(f"worker HTTP {r.status}")
            if not r.content_length or r.content_length > MAX_RESPONSE:
                raise ValueError("Invalid response size")
            body = json.loads(await r.read())
        duration = sent / (2 * RATE)
        if (details.stream_error or sent % 2 or abs(duration - details.duration) > 2
                or body["version"] != VERSION or body["bytes"] != sent):
            raise ValueError("Incomplete audio or incompatible result")
        return validate(body["analysis"], duration)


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
