"""Exercise authenticated SMTP over a verified local TLS connection."""

import base64
import secrets
import shutil
import socket
import ssl
import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest

from aftercheck_server.notifications import deliver


@pytest.mark.skipif(
    not shutil.which("openssl"), reason="OpenSSL required for ephemeral test certificate"
)
def test_smtp(tmp_path, monkeypatch):
    cert = tmp_path / "smtp.crt"
    key = tmp_path / "smtp.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-out",
            str(cert),
            "-keyout",
            str(key),
        ],
        check=True,
        capture_output=True,
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    password = secrets.token_hex(24)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    monkeypatch.setenv("SYNTHETIC_SMTP", password)

    def accept(server):
        conn, _ = server.accept()
        conn.settimeout(5)
        with (
            tls.wrap_socket(conn, server_side=True) as encrypted,
            encrypted.makefile("rb") as stream,
        ):

            def reply(line):
                encrypted.sendall(line + b"\r\n")

            reply(b"220 localhost")
            assert stream.readline().upper().startswith(b"EHLO ")
            reply(b"250-localhost\r\n250 AUTH PLAIN")
            auth = stream.readline().split()
            if (
                auth[:2] != [b"AUTH", b"PLAIN"]
                or base64.b64decode(auth[2]) != b"\0operator\0" + password.encode()
            ):
                raise AssertionError("Unexpected SMTP authentication")
            reply(b"235 Authenticated")
            for cmd in (b"MAIL FROM:", b"RCPT TO:"):
                assert stream.readline().upper().startswith(cmd)
                reply(b"250 OK")
            assert stream.readline().strip().upper() == b"DATA"
            reply(b"354 Send")
            lines = []
            while (line := stream.readline()) and line != b".\r\n":
                lines.append(line)
            reply(b"250 OK")
            assert stream.readline().strip().upper() == b"QUIT"
            reply(b"221 Bye")
            return b"".join(lines)

    with socket.create_server(("127.0.0.1", 0)) as server, ThreadPoolExecutor(1) as pool:
        server.settimeout(5)
        msg = pool.submit(accept, server)
        config = {
            "type": "smtp",
            "host": "127.0.0.1",
            "port": server.getsockname()[1],
            "secret": "SYNTHETIC_SMTP",
            "from": "monitor@example.invalid",
            "to": "ops@example.invalid",
            "user": "operator",
        }
        job = {
            "incident_id": 3,
            "sequence": 1,
            "kind": "opened",
            "body": b'{"reference":"test-line"}',
        }
        assert deliver(job, config) == ("accepted", False, 0)
        assert b"test-line" in msg.result() and password.encode() not in msg.result()
