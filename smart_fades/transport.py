"""Shared worker transport. TLS 1.3 with a random external PSK, no certificate fallback."""
import os
import ssl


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
