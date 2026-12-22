"""TLS contexts for Cairn's own HTTP clients.

``ssl.create_default_context``, and so httpx when it is left to choose, also
reads ``SSLKEYLOGFILE`` and writes each connection's secrets to the file it
names. The contexts here never do, and are otherwise at least as strict.
"""

from __future__ import annotations

import os
import ssl
import sys

import certifi


def client_context(
    cafile: str | None = None, capath: str | None = None
) -> ssl.SSLContext:
    """A verifying client context: the given roots alone, or certifi's, which
    are httpx's own default."""
    # PROTOCOL_TLS_CLIENT requires a certificate and checks the host name.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = max(context.minimum_version, ssl.TLSVersion.TLSv1_2)
    if sys.version_info >= (3, 13):
        # As create_default_context sets since Python 3.13.
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN | ssl.VERIFY_X509_STRICT
    if cafile is None and capath is None:
        cafile = certifi.where()
    context.load_verify_locations(cafile=cafile, capath=capath)
    return context


def environment_context() -> ssl.SSLContext | None:
    """The roots ``SSL_CERT_FILE`` names, else ``SSL_CERT_DIR``, as httpx
    chooses them; None when neither is set."""
    if cafile := os.environ.get("SSL_CERT_FILE"):
        return client_context(cafile=cafile)
    if capath := os.environ.get("SSL_CERT_DIR"):
        return client_context(capath=capath)
    return None
