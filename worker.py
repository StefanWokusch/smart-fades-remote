"""Independent worker entrypoint. Uses only the stock image's Smart Fades analyzer."""
import asyncio
import datetime as dt
import hmac
import json
import logging
import os
import ssl
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import ContentType, ProviderType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.provider import ProviderManifest
from music_assistant_models.streamdetails import StreamDetails

VERSION = 3
PROTOCOL = f"smart-fades-pcm-v1:{VERSION}"
RATE = 44100
LIMIT = RATE * 2 * 1800


def transport(folder):
    """Keep the per-install worker identity stable across container restarts."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    identity = folder / "worker.pem"
    if not identity.exists():
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Smart Fades Worker")])
        now = dt.datetime.now(dt.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - dt.timedelta(days=1))
                .not_valid_after(now + dt.timedelta(days=3650)).sign(key, hashes.SHA256()))
        with identity.open("xb") as file:
            identity.chmod(0o600)
            file.write(cert.public_bytes(serialization.Encoding.PEM))
            file.write(key.private_bytes(serialization.Encoding.PEM,
                                         serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()))
    cert = x509.load_pem_x509_certificate(identity.read_bytes())
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(identity)
    pin = cert.fingerprint(hashes.SHA256()).hex()
    return context, pin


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


def application(engine, token):
    lock = asyncio.Lock()

    @web.middleware
    async def authorize(request, handler):
        value = request.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(value, ("Bearer " + token).encode()):
            raise web.HTTPUnauthorized()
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

    app = web.Application(middlewares=[authorize], client_max_size=LIMIT,
                          handler_args={"auto_decompress": False})
    app.router.add_get("/ready", ready)
    app.router.add_post("/analyze", analyze)
    return app


async def init():
    token = Path(os.environ.get("SF_TOKEN_FILE", "/run/secrets/sf_token")).read_text().strip()
    if not token.isascii() or not token.isalnum() or len(token) < 32:
        raise ValueError("Invalid worker token")
    return application(await analyzer(), token)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    context, fingerprint = transport(Path("/models/identity"))
    print(f"SF_WORKER_SHA256={fingerprint}", flush=True)
    web.run_app(init(), host="0.0.0.0", port=8943, ssl_context=context, access_log=None)
