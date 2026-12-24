"""Network error handling utilities for providers."""

import os
import re
import ssl
from typing import Any

import httpx

from astrbot import logger
from astrbot.core.utils.error_redaction import safe_error
from astrbot.utils.http_ssl_common import build_ssl_context_with_certifi

_SYSTEM_SSL_CTX = build_ssl_context_with_certifi()
# Transport errors may echo a proxy URL without its original credentials.
_URL_PATTERN = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://\S+")


def _find_transport_error(exc: BaseException) -> BaseException | None:
    """Return the first network error in the cause chain, including ``exc``."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, (httpx.RequestError, OSError)):
            return current
        seen.add(id(current))
        current = current.__cause__
    return None


def is_connection_error(exc: BaseException) -> bool:
    """Check if an exception is a connection/network related error.

    Uses explicit exception type checking instead of brittle string matching.
    Handles httpx network errors, timeouts, and common Python network exceptions.

    Args:
        exc: The exception to check

    Returns:
        True if the exception is a connection/network error
    """
    return _find_transport_error(exc) is not None


def describe_transport_cause(exc: BaseException) -> str:
    """Describe the network error that an SDK exception wraps.

    SDKs report DNS, TLS, and timeout failures with one generic message, such as
    "Connection error.". The wrapped error tells them apart.

    Args:
        exc: The exception raised by the provider SDK.

    Returns:
        A redacted suffix such as " (cause: ReadTimeout)", or an empty string if
        ``exc`` wraps no network error or is the network error itself.
    """
    cause = _find_transport_error(exc)
    if cause is None or cause is exc:
        return ""
    detail = _URL_PATTERN.sub("[REDACTED]", safe_error("", cause)).strip()
    name = type(cause).__name__
    return f" (cause: {name}: {detail})" if detail else f" (cause: {name})"


def log_connection_failure(
    provider_label: str,
    error: Exception,
    proxy: str | None = None,
) -> None:
    """Log proxy configuration without inferring the failed request's route.

    Args:
        provider_label: The provider name for log prefix (e.g., "OpenAI", "Gemini")
        error: The exception that occurred
        proxy: The proxy address if configured, or None/empty string
    """
    context = ""
    if proxy:
        context = " [Provider proxy configured]"
    else:
        variables = [
            name
            for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
            if os.getenv(name) or os.getenv(name.lower())
        ]
        if variables:
            context = f" [Proxy environment variables set: {', '.join(variables)}]"

    detail = _URL_PATTERN.sub("[REDACTED]", safe_error("", error))
    logger.error(
        f"[{provider_label}] Network connection failed ({type(error).__name__}): "
        f"{detail}{describe_transport_cause(error)}{context}"
    )


def create_proxy_client(
    provider_label: str,
    proxy: str | None = None,
    headers: dict[str, str] | None = None,
    verify: ssl.SSLContext | str | bool | None = None,
    httpx_module: Any = httpx,
) -> httpx.AsyncClient:
    """Create an httpx AsyncClient with proxy configuration if provided.

    Uses a hybrid SSL context that combines the system SSL certificate store
    with certifi as a fallback, ensuring compatibility across different
    environments including Windows where the system store may be incomplete.

    Note: The caller is responsible for closing the client when done.
    Consider using the client as a context manager or calling aclose() explicitly.

    Args:
        provider_label: The provider name for log prefix (e.g., "OpenAI", "Gemini")
        proxy: The proxy address (e.g., "http://127.0.0.1:7890"), or None/empty
        headers: Optional custom headers to include in every request
        verify: Optional override for TLS verification. Defaults to the hybrid
                SSL context (system store + certifi) when not provided. Pass
                True for httpx's own verified context (certifi only).
        httpx_module: Optional httpx module to construct AsyncClient from. This is
            useful when a provider SDK performs isinstance checks against its own
            httpx import.

    Returns:
        An httpx.AsyncClient created with the resolved TLS verification setting; the proxy is applied only if one is provided.
    """
    resolved_verify = _SYSTEM_SSL_CTX if verify is None else verify
    if proxy:
        logger.info(f"[{provider_label}] Using proxy: {proxy}")
        return httpx_module.AsyncClient(
            proxy=proxy, verify=resolved_verify, headers=headers
        )
    return httpx_module.AsyncClient(verify=resolved_verify, headers=headers)
