"""Per-request public identity of the remote (Streamable HTTP) server.

``initialize`` answers with ``serverInfo`` and ``instructions``. The same
process serves a white-label dealer under the dealer's own host, where our
brand must not appear. The SDK builds ``InitializationOptions`` per session
from process-wide attributes and has no request in reach, so this module
carries the request's canonical ``Host`` in a context variable that
``create_mcp`` reads when it fills those options.

Only the allowlist decides: an unlisted or malformed ``Host`` leaves no
identity here, and stdio has no middleware at all, so both keep the native
name and website.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Callable, Optional

from .config import canonical_host, get_config

_dealer_host: ContextVar[Optional[str]] = ContextVar(
    "finedata_mcp_dealer_host", default=None
)


def dealer_host_from_scope(scope: dict[str, Any]) -> Optional[str]:
    """Canonical ``Host`` of an HTTP request, if it is an allowlisted dealer."""
    if scope.get("type") != "http":
        return None
    raw = ""
    for name, value in scope.get("headers") or ():
        if name == b"host":
            raw = value.decode("latin-1")
            break
    host = canonical_host(raw)
    if not host or host not in get_config(require_api_key=False).dealer_hosts:
        return None
    return host


def current_dealer_host() -> Optional[str]:
    """Dealer host of the request being served, or ``None``."""
    return _dealer_host.get()


def dealer_server_name(host: str) -> str:
    """Neutral service name for a dealer: its own leftmost DNS label."""
    return host.split(".")[0]


class PublishHostMiddleware:
    """Publish the request's dealer host for the duration of that request."""

    def __init__(self, app: Callable[..., Any]):
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        host = dealer_host_from_scope(scope)
        if host is None:
            await self.app(scope, receive, send)
            return
        token = _dealer_host.set(host)
        try:
            await self.app(scope, receive, send)
        finally:
            _dealer_host.reset(token)


def install(mcp) -> None:
    """Report the identity of the host each ``initialize`` arrived on.

    The session manager builds the options per session but reads them off one
    server object with no request in scope, so the host comes from the context
    variable that ``PublishHostMiddleware`` sets in front of the HTTP app. The
    stdio transport never builds that app: there the values stay as configured.
    """
    build_options = mcp._mcp_server.create_initialization_options

    def create_initialization_options(notification_options=None, experimental_capabilities=None):
        options = build_options(notification_options, experimental_capabilities)
        host = current_dealer_host()
        if not host:
            return options
        return options.model_copy(
            update={
                "server_name": dealer_server_name(host),
                "website_url": f"https://{host}",
            }
        )

    setattr(mcp._mcp_server, "create_initialization_options", create_initialization_options)

    build_app = mcp.streamable_http_app

    def streamable_http_app():
        app = build_app()
        app.add_middleware(PublishHostMiddleware)
        return app

    setattr(mcp, "streamable_http_app", streamable_http_app)
