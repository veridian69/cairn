"""A throwaway TLS server on loopback, to see what a client does in a handshake."""

from __future__ import annotations

import contextlib
import socket
import ssl
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path


def assert_as_strict(context: ssl.SSLContext, expected: ssl.SSLContext) -> None:
    """The client context refuses all that ``expected`` does, on equal roots."""
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    # Some builds leave the default at MINIMUM_SUPPORTED, which is lower.
    assert context.minimum_version >= ssl.TLSVersion.TLSv1_2
    assert context.minimum_version >= expected.minimum_version
    assert context.verify_flags & expected.verify_flags == expected.verify_flags
    assert context.options & expected.options == expected.options
    assert context.get_ciphers() == expected.get_ciphers()
    assert context.get_ca_certs() == expected.get_ca_certs()


@dataclass
class TlsServer:
    url: str
    # The server's certificate, which is its own root.
    cafile: Path
    # The application protocol of each completed handshake.
    handshakes: list[str | None] = field(default_factory=list)


@contextlib.contextmanager
def tls_server(directory: Path) -> Iterator[TlsServer]:
    """Answers every request on a new connection with 500 and an empty object."""
    cafile, key = directory / "tls-server.pem", directory / "tls-server.key"
    subprocess.run(
        [
            *("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes"),
            *("-days", "1", "-subj", "/CN=Cairn test"),
            *("-addext", "subjectAltName=IP:127.0.0.1"),
            *("-addext", "keyUsage=critical,digitalSignature,keyCertSign"),
            *("-keyout", str(key), "-out", str(cafile)),
        ],
        check=True,
        capture_output=True,
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cafile, key)
    tls.set_alpn_protocols(["http/1.1"])
    with socket.create_server(("127.0.0.1", 0)) as listener:
        server = TlsServer(f"https://127.0.0.1:{listener.getsockname()[1]}", cafile)

        def serve() -> None:
            while True:
                try:
                    raw, _ = listener.accept()
                except OSError:
                    return  # The listener was shut down.
                raw.settimeout(5)
                # A client that refuses the certificate ends the handshake.
                with raw, contextlib.suppress(OSError):
                    with tls.wrap_socket(raw, server_side=True) as connection:
                        server.handshakes.append(connection.selected_alpn_protocol())
                        with connection.makefile("rb") as request:
                            length = 0
                            while (line := request.readline()) not in (b"\r\n", b""):
                                if line.lower().startswith(b"content-length:"):
                                    length = int(line.split(b":")[1])
                            request.read(length)
                        connection.sendall(
                            b"HTTP/1.1 500 Refused\r\nContent-Type: application/json"
                            b"\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"
                        )

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            listener.shutdown(socket.SHUT_RDWR)
            thread.join(timeout=10)
