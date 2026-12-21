"""Independent worker entrypoint. Uses only the stock image's Smart Fades analyzer."""
import asyncio
import json
import logging
from types import SimpleNamespace

from aiohttp import web
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import ContentType, ProviderType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.provider import ProviderManifest
from music_assistant_models.streamdetails import StreamDetails

from smart_fades.transport import tls_context

VERSION = 3
PROTOCOL = f"smart-fades-pcm-v1:{VERSION}"
RATE = 44100
LIMIT = RATE * 2 * 1800


async def analyzer():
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


def application(engine):
    lock = asyncio.Lock()

    @web.middleware
    async def check_request(request, handler):
        if request.headers.get("Content-Encoding"):
            raise web.HTTPUnsupportedMediaType()
        if lock.locked():
            raise web.HTTPServiceUnavailable()
        return await handler(request)

    async def ready(request):
        return web.Response(text=PROTOCOL)

    async def analyze(request):
        if request.headers.get("X-Protocol") != PROTOCOL:
            raise web.HTTPConflict()
        async with lock, asyncio.timeout(900):
            fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=RATE,
                              bit_depth=16, channels=1)
            details = StreamDetails(provider="remote", item_id="audio", audio_format=fmt)
            session = "remote"
            count = 0
            try:
                await engine._start_analysis(session, details, fmt)
                while True:
                    try:
                        chunk = await request.content.readexactly(RATE * 2)
                    except asyncio.IncompleteReadError as exc:
                        chunk = exc.partial
                    if not chunk:
                        break
                    count += len(chunk)
                    if count > LIMIT or len(chunk) % 2:
                        raise web.HTTPUnprocessableEntity()
                    await engine.process_pcm_chunk(session, chunk)
                    if len(chunk) < RATE * 2:
                        break
                if count < RATE * 2:
                    raise web.HTTPUnprocessableEntity()
                result = await engine._finalize(session)
                if result is None:
                    raise web.HTTPUnprocessableEntity()
                return web.Response(content_type="application/json", body=json.dumps(
                    {"version": VERSION, "bytes": count, "analysis": result.to_dict()},
                    allow_nan=False, separators=(",", ":")).encode())
            finally:
                await engine.cancel(session)

    app = web.Application(middlewares=[check_request], client_max_size=LIMIT,
                          handler_args={"auto_decompress": False})
    app.router.add_get("/ready", ready)
    app.router.add_post("/analyze", analyze)
    return app


async def init():
    return application(await analyzer())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    web.run_app(init(), host="0.0.0.0", port=8943, ssl_context=tls_context(server=True),
                access_log=None)
