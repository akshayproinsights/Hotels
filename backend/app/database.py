import logging
import time

import httpx
from postgrest import SyncPostgrestClient
from postgrest.utils import SyncClient
from supabase import create_client, Client
from app.config import settings

logger = logging.getLogger(__name__)

# Initialize the Supabase Client with the configuration settings
supabase: Client = create_client(settings.supabase_url, settings.supabase_service_key)


# ---------------------------------------------------------------------------
# Database connection: HTTP/1.1 + retry for read-only requests
#
# By default the supabase library sends every database request over ONE shared
# HTTP/2 connection. FastAPI runs endpoints in parallel threads, so when that
# connection hiccups, every request on it fails at once with
# httpx.ReadError "[Errno 11] Resource temporarily unavailable" (HTTP 500).
#
# Here the client uses HTTP/1.1 instead, so each concurrent request gets its
# own connection from the pool, and read-only requests (GET/HEAD = selects)
# are retried if the connection drops. Writes (insert/update/delete/rpc) are
# NEVER retried: the write may already be saved, and a retry could save it twice.
# ---------------------------------------------------------------------------

_READ_ONLY_METHODS = {"GET", "HEAD"}
_TRANSIENT_ERRORS = (
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.RemoteProtocolError,
)


class _RetryReadsTransport(httpx.BaseTransport):
    def __init__(self, verify=True, attempts=3, initial_delay=0.2):
        self._transport = httpx.HTTPTransport(verify=verify, http2=False)
        self._attempts = attempts
        self._initial_delay = initial_delay

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.method not in _READ_ONLY_METHODS:
            return self._transport.handle_request(request)

        delay = self._initial_delay
        for attempt in range(1, self._attempts + 1):
            try:
                return self._transport.handle_request(request)
            except _TRANSIENT_ERRORS as exc:
                if attempt == self._attempts:
                    raise
                logger.warning(
                    "[supabase] %s %s failed (%r), retrying in %.1fs (%d/%d)",
                    request.method, request.url.path, exc, delay,
                    attempt, self._attempts - 1,
                )
                time.sleep(delay)
                delay *= 2

    def close(self) -> None:
        self._transport.close()


class _Http1PostgrestClient(SyncPostgrestClient):
    def create_session(self, base_url, headers, timeout, verify=True, *args, **kwargs):
        return SyncClient(
            base_url=base_url,
            headers=headers,
            timeout=timeout,
            follow_redirects=True,
            transport=_RetryReadsTransport(verify=verify),
        )


def _build_http1_postgrest(rest_url, headers, schema, timeout, verify=True):
    return _Http1PostgrestClient(
        rest_url, headers=headers, schema=schema, timeout=timeout, verify=verify
    )


def _use_http1_with_read_retries(client: Client) -> None:
    # The library rebuilds its database client on every login, logout and
    # token refresh, so we replace the builder itself, not just today's client.
    try:
        client._init_postgrest_client = _build_http1_postgrest
        client._postgrest = None
        client.postgrest  # build it now so any incompatibility shows at startup
    except Exception:
        # Fall back to the library's default client rather than fail to boot.
        logger.exception("[supabase] HTTP/1.1 setup failed; using library default")
        client.__dict__.pop("_init_postgrest_client", None)
        client._postgrest = None


_use_http1_with_read_retries(supabase)
