"""Shared worker transport. TLS 1.3 with a random external PSK, no certificate fallback."""
import asyncio
import json
import os
import ssl
import struct


def tls_context(*, server=False):
    value = os.environ.get("SF_TOKEN", "")
    if len(value) != 64 or not all(c in "0123456789abcdefABCDEF" for c in value):
        raise ValueError("Set SF_TOKEN to 64 random hex characters in the stack")
    if not getattr(ssl, "HAS_PSK", False):
        raise RuntimeError("Python with OpenSSL PSK support is required")
    key = bytes.fromhex(value)
    identity = "smart-fades-v1"
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    if server:
        ctx.num_tickets = 0
        ctx.set_psk_server_callback(lambda peer: key if peer == identity else b"")
    else:
        # Keep CERT_REQUIRED and an empty trust store. Never accept a server
        # declining the PSK and offering a certificate in its place.
        ctx.set_psk_client_callback(lambda hint: (identity, key))
    return ctx


# One authenticated connection per replica. Each frame has a four-byte network-order
# length. A job carries original file data, with a DATA prefix so even a one-byte
# tail is distinct from ABORT. An empty frame completes the file.
VERSION = 3  # existing MA analysis format, independent of the wire protocol
BEAT_VERSION = 1  # independent per-hit analysis, not a Smart Fades schema change
SONIC_VERSION = 1  # independently negotiated on every pull
PROTOCOL = f"smart-fades-file-v2:{VERSION}"
PORT = 8943
RATE = 44100
CHUNK = RATE * 2
MAX_SECONDS = 1800
MAX_RESULT = 1024 * 1024
FILE_BLOCK = 256 * 1024
MAX_FILE_BYTES = 2 * 1024**3
DATA = b"+"
ABORT = b"!"


async def write_frame(writer, data):
    writer.write(struct.pack("!I", len(data)) + data)
    await writer.drain()


async def read_frame(reader, limit):
    size, = struct.unpack("!I", await reader.readexactly(4))
    if size > limit:
        raise ValueError("Oversized worker frame")
    return await reader.readexactly(size)


async def send(writer, kind, **values):
    data = json.dumps(dict(type=kind, **values), allow_nan=False, separators=(",", ":")).encode()
    if len(data) > MAX_RESULT:
        raise ValueError("Oversized worker message")
    await write_frame(writer, data)


async def receive(reader, limit=1024, timeout=60):
    async with asyncio.timeout(timeout):
        msg = json.loads(await read_frame(reader, limit))
    if not isinstance(msg, dict) or not isinstance(msg.get("type"), str):
        raise ValueError("Expected worker message")
    return msg


async def close(writer):
    writer.close()
    try:
        async with asyncio.timeout(3):
            await writer.wait_closed()
    except (OSError, TimeoutError):
        writer.transport.abort()
