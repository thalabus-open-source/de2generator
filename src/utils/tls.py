"""One SSL context per process for outgoing HTTP clients.

httpx builds a new SSL context for every client unless a ready one is passed as ``verify``.
Building it loads the whole CA bundle (certifi, or SSL_CERT_FILE / SSL_CERT_DIR as httpx reads
them), which takes about a second with OpenSSL 3 on some machines and runs synchronously in the
event loop. The context here is built once, on first use or at server start, from the
environment at that moment; a changed SSL_CERT_FILE takes effect after a restart.
"""

import functools
import ssl

import httpx


@functools.lru_cache(maxsize=1)
def shared_ssl_context() -> ssl.SSLContext:
    """The process-wide context, with the same verification settings httpx uses by default."""
    return httpx.create_ssl_context()


__all__ = ["shared_ssl_context"]
