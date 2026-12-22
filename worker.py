"""One pull consumer per Swarm replica. No listening ports or mounted library."""
import asyncio
import logging
import os
import random
import socket
from types import SimpleNamespace

from smart_fades.transport import (
    ABORT, CHUNK, MAX_SECONDS, PORT, PROTOCOL, RATE, VERSION,
    close, read_frame, receive, send, tls_context,
)

LOGGER = logging.getLogger("smart_fades.worker")


async def analyzer():
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.enums import ProviderType
    from music_assistant_models.provider import ProviderManifest
    from music_assistant.helpers.util import verify_system_meets_requirements
    await verify_system_meets_requirements(
        feature_name="Smart Fades", min_memory_gb=4, min_cpu_cores=2, require_ml_inference=True
    )
    import torch
    from music_assistant.providers.smart_fades.provider import SmartFadesProvider
    if SmartFadesProvider.analysis_version != VERSION:
        raise RuntimeError("Unsupported analyzer version. Use the specified worker image.")
    torch.set_num_threads(2)
    torch.set_num_interop_threads(1)
    # Only the analysis hooks run here. MA's database and playback never run on the worker.
    controller = SimpleNamespace(analysis_semaphore=asyncio.Semaphore(2),
                                 playback_active=lambda: False)
    mass = SimpleNamespace(cache=None, streams=SimpleNamespace(audio_analysis=controller))
    base = dict(type=ProviderType.AUDIO_ANALYSIS, domain="smart_fades")
    provider = SmartFadesProvider(
        mass, ProviderManifest(**base, name="Smart Fades", description="", codeowners=[]),
        ProviderConfig(**base, values={}, instance_id="smart_fades"), set(),
    )
    await provider._load_models()
    return provider


def audio_input():
    from music_assistant_models.enums import ContentType
    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.streamdetails import StreamDetails

    fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=RATE, bit_depth=16, channels=1)
    return StreamDetails(provider="remote", item_id="audio", audio_format=fmt), fmt


async def analyze(engine, job, reader, writer):
    count = 0
    details, fmt = audio_input()
    try:
        if not await engine._start_analysis(job, details, fmt):
            raise RuntimeError("Could not start analyzer")
        while True:
            async with asyncio.timeout(90):
                chunk = await read_frame(reader, CHUNK)
            if chunk == ABORT:
                LOGGER.warning("Source aborted job %s, ready for next track", job)
                return
            if not chunk:
                break
            count += len(chunk)
            if count > CHUNK * MAX_SECONDS or len(chunk) % 2:
                raise ValueError("Invalid PCM")
            await engine.process_pcm_chunk(job, chunk)
        if count < CHUNK:
            raise ValueError("Missing PCM")
        # A long inference must not look like a lost worker.
        task = asyncio.create_task(engine._finalize(job))
        try:
            while not (await asyncio.wait({task}, timeout=20))[0]:
                if reader.at_eof():
                    raise ConnectionError("Server disconnected")
                await send(writer, "busy", job=job)
            result = task.result()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if result is None:
            await send(writer, "failed", job=job)
            LOGGER.warning("No analysis for job %s", job)
            return
        await send(writer, "result", job=job, bytes=count, analysis=result.to_dict())
        LOGGER.info("Sent analysis for %s (%.1fs of audio)", job, count / CHUNK)
    finally:
        await engine.cancel(job)


async def session(engine, context, host, port=PORT):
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
            await send(writer, "ready")
            msg = await receive(reader, timeout=120)
            if msg["type"] == "wait":
                await asyncio.sleep(min(30, max(0.1, msg["seconds"])))
                continue
            if msg["type"] != "job":
                raise ValueError("Expected a job")
            LOGGER.info("Starting job %s", msg["job"])
            async with asyncio.timeout(1500):
                await analyze(engine, msg["job"], reader, writer)
    finally:
        await close(writer)


async def main():
    context = tls_context()
    host = os.environ.get("SF_SERVER", "music-assistant")
    LOGGER.info("Preparing analyzer for %s:%d", host, PORT)
    engine = await analyzer()
    while True:
        try:
            await session(engine, context, host)
        except (OSError, EOFError) as exc:
            LOGGER.warning("Connection to %s interrupted (%s), reconnecting", host, exc)
        except Exception:
            LOGGER.exception("Worker session failed, reconnecting")
        await asyncio.sleep(random.uniform(3, 8))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
