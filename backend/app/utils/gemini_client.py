"""
Centralized Gemini client helper with a paid API key and a free-key fallback.

Priority order for every generate_content call:
  1. Google AI Studio (settings.gemini_api_key) — paid key
  2. Google AI Studio (settings.gemini_api_key_free) — free-tier emergency key

Both keys are tried for the requested model, then again for
settings.gemini_fallback_model. Each attempt and the whole call have a time limit.
"""
import contextvars
import json
import logging
import threading
import time
from typing import Optional, Any

import requests
from google import genai
from google.genai import errors, types
from google.genai._api_client import HttpResponse, RequestJsonEncoder
from app.config import settings

logger = logging.getLogger(__name__)

# ── Singletons ────────────────────────────────────────────────────────────────
_paid_client:    Optional[genai.Client] = None
_free_client:    Optional[genai.Client] = None

# RLock, not Lock: _get_free_client calls _get_paid_client while holding it.
_lock = threading.RLock()

# Do not start another attempt with less time than this left.
_MIN_ATTEMPT_SECONDS = 3.0

# Time limit for the attempt running in the current thread.
_attempt_timeout: contextvars.ContextVar[Optional[float]] = contextvars.ContextVar(
    "gemini_attempt_timeout", default=None
)


def _add_timeout(client: genai.Client) -> genai.Client:
    """
    google-genai 0.3.0 has no timeout option and waits forever, so replace its
    HTTP call. Uses SDK internals: re-check this if the pinned version changes.
    """
    def request_with_timeout(http_request, stream=False):
        if stream:
            raise NotImplementedError("Streaming is not supported")
        with requests.Session() as session:
            response = session.request(
                http_request.method.upper(),
                http_request.url,
                headers=http_request.headers,
                data=json.dumps(http_request.data, cls=RequestJsonEncoder),
                timeout=_attempt_timeout.get() or settings.gemini_timeout_seconds,
            )
        errors.APIError.raise_for_response(response)
        return HttpResponse(response.headers, [response.text])

    client._api_client._request = request_with_timeout
    return client


def _get_paid_client() -> Optional[genai.Client]:
    """Return a cached AI Studio client backed by settings.gemini_api_key."""
    global _paid_client
    if _paid_client is None:
        with _lock:
            if _paid_client is None:
                try:
                    key = settings.gemini_api_key
                    if key:
                        _paid_client = _add_timeout(genai.Client(api_key=key))
                        logger.info("[GeminiClient] Paid API-key client initialized")
                    else:
                        logger.warning("[GeminiClient] GEMINI_API_KEY not set")
                except Exception as e:
                    logger.warning("[GeminiClient] Paid client init failed: %s", e)
    return _paid_client


def _get_free_client() -> Optional[genai.Client]:
    """Return a cached AI Studio client backed by settings.gemini_api_key_free."""
    global _free_client
    if _free_client is None:
        with _lock:
            if _free_client is None:
                try:
                    key = settings.gemini_api_key_free
                    # Only create a separate client if the free key is different from paid
                    if key and key != settings.gemini_api_key:
                        _free_client = _add_timeout(genai.Client(api_key=key))
                        logger.info("[GeminiClient] Free API-key client initialized")
                    else:
                        # Reuse paid client
                        _free_client = _get_paid_client()
                except Exception as e:
                    logger.warning("[GeminiClient] Free client init failed: %s", e)
    return _free_client


def generate_content_robust(
    model: str,
    contents: Any,
    config: Optional[types.GenerateContentConfig] = None,
    use_free_key: bool = True,
) -> Any:
    """
    Call generate_content with automatic fallback across keys and models.

    Keys, in order:
      GEMINI_API_KEY, GEMINI_API_KEY_FREE (only if use_free_key=True)
    Models, in order:
      `model`, then settings.gemini_fallback_model

    A timeout or server error moves straight to the next model, because the model
    is probably slow or overloaded. Any other error (quota, bad key) moves to the
    next key. Raises the last exception if nothing works in time.
    """
    candidates = [("API key 1", _get_paid_client())]
    if use_free_key:
        candidates.append(("API key 2", _get_free_client()))

    clients = []
    for label, client in candidates:
        # _get_free_client() returns the first client again when there is no second key.
        if client is not None and all(client is not other for _, other in clients):
            clients.append((label, client))

    models = [model]
    if settings.gemini_fallback_model and settings.gemini_fallback_model != model:
        models.append(settings.gemini_fallback_model)

    deadline = time.monotonic() + settings.gemini_total_timeout_seconds
    last_exc: Optional[Exception] = None

    for model_name in models:
        for label, client in clients:
            remaining = deadline - time.monotonic()
            if remaining < _MIN_ATTEMPT_SECONDS:
                raise last_exc or TimeoutError("Gemini time limit reached")

            token = _attempt_timeout.set(min(settings.gemini_timeout_seconds, remaining))
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config,
                )
                print(f"[GeminiClient] {label} OK | model={model_name}", flush=True)
                return resp
            except Exception as e:
                last_exc = e
                logger.warning("[GeminiClient] %s failed for model=%s: %s", label, model_name, e)
                slow = isinstance(e, (requests.Timeout, errors.ServerError))
                if slow and model_name != models[-1]:
                    break
            finally:
                _attempt_timeout.reset(token)

    raise last_exc or RuntimeError(f"No Gemini API key is configured for model={model}")


def reset_clients() -> None:
    """Force re-initialization of all clients (useful after credential rotation)."""
    global _paid_client, _free_client
    with _lock:
        _paid_client   = None
        _free_client   = None
    logger.info("[GeminiClient] All client singletons reset")
