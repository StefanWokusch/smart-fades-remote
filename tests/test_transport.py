"""Exercise the actual TLS contexts on an ephemeral loopback socket."""
import os
import ssl
import socket
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from smart_fades.transport import tls_context


class Transport(unittest.TestCase):
    def exchange(self, other):
        with patch.dict(os.environ, SF_TOKEN="af" * 32):
            server = tls_context(server=True)
        with patch.dict(os.environ, SF_TOKEN=other):
            client = tls_context()
        self.assertEqual(client.verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(client.get_ca_certs(), [])
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(4)

            def serve():
                conn, _ = listener.accept()
                with conn:
                    conn.settimeout(4)
                    with server.wrap_socket(conn, server_side=True) as channel:
                        self.assertEqual(channel.recv(16), b"ready")
                        channel.sendall(b"ok")

            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(serve)
                with socket.create_connection(listener.getsockname(), 4) as conn:
                    with client.wrap_socket(conn, server_hostname="smart-fades-laptop") as channel:
                        self.assertEqual(channel.version(), "TLSv1.3")
                        self.assertTrue(channel.session_reused)
                        channel.sendall(b"ready")
                        self.assertEqual(channel.recv(16), b"ok")
                future.result()

    def test_match(self):
        self.exchange("af" * 32)

    def test_mismatch(self):
        with self.assertRaises((ssl.SSLError, ConnectionResetError)):
            self.exchange("aa" * 32)

    def test_missing(self):
        with patch.dict(os.environ, SF_TOKEN=""):
            with self.assertRaises(ValueError):
                tls_context()


if __name__ == "__main__":
    unittest.main()
