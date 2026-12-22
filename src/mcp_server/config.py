"""Configuration for FineData MCP Server.

Environment variables:
- FINEDATA_API_KEY: API key (required for stdio; optional for HTTP — per-request Bearer)
- FINEDATA_API_URL: Base URL (default: https://api.finedata.ai)
- FINEDATA_TIMEOUT: Default client timeout seconds (default: 180)
- FINEDATA_MCP_HOST / FINEDATA_MCP_PORT: HTTP bind (default 0.0.0.0:8080)
- FINEDATA_OAUTH_ISSUER: Authorization server URL (gateway) for remote MCP
- FINEDATA_MCP_RESOURCE_URL: Public MCP endpoint URL, path included
  (https://mcp.finedata.ai/mcp). It is published verbatim as `resource` in the
  protected-resource document and decides where that document is served, so the
  origin alone makes the server advertise an identifier that is not itself.
- FINEDATA_JWT_SECRET: Shared secret to verify OAuth access tokens (aud=mcp)
- FINEDATA_MCP_DEALER_HOSTS: comma-separated white-label dealer hosts. A
  request whose own ``Host`` is on this list goes to the gateway over that host,
  so a key bound to ``api_keys.api_host`` passes the gateway's host admission.
  Empty (default) keeps every call on FINEDATA_API_URL. Must mirror the
  gateway's EXT_BILLING_HOSTS.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# One DNS label: letters/digits/hyphen, no leading or trailing hyphen.
# Same rule as gateway/services/billing_ext_hosts.py::canonical_host — the
# package is published independently and must not import from the gateway.
_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
_MAX_HOST = 253


def canonical_host(value: str | None) -> str | None:
    """Lowercase host without a port; ``None`` for an empty or invalid value.

    ``Host`` may carry a port (``dealer.example:8443``) and any case; both are
    noise for the comparison. A value that is not a hostname is not a host.
    """
    if not value:
        return None
    host = value.strip().lower()
    if host.startswith("["):  # IPv6 literal: never a dealer hostname
        return None
    if host.count(":") == 1:
        host, _, port = host.partition(":")
        if not port.isdigit():
            return None
    elif ":" in host:
        return None
    if host.endswith("."):
        host = host[:-1]
    if not host or len(host) > _MAX_HOST:
        return None
    if any(not _LABEL.match(label) for label in host.split(".")):
        return None
    return host


def _parse_dealer_hosts(raw: str) -> frozenset[str]:
    hosts = set()
    for item in (raw or "").split(","):
        host = canonical_host(item)
        if host:
            hosts.add(host)
        elif item.strip():
            logger.warning("FINEDATA_MCP_DEALER_HOSTS: ignoring invalid host %r", item)
    return frozenset(hosts)


@dataclass
class Config:
    api_key: str
    api_url: str
    timeout: int
    host: str
    port: int
    oauth_issuer: str | None
    resource_url: str | None
    jwt_secret: str | None
    jwt_algorithm: str
    dealer_hosts: frozenset[str] = frozenset()

    @classmethod
    def from_env(cls, *, require_api_key: bool = True) -> "Config":
        api_key = os.environ.get("FINEDATA_API_KEY", "")
        if require_api_key and not api_key:
            raise ValueError(
                "FINEDATA_API_KEY environment variable is required. "
                "Get your API key at https://finedata.ai"
            )
        return cls(
            api_key=api_key,
            api_url=os.environ.get("FINEDATA_API_URL", "https://api.finedata.ai"),
            timeout=int(os.environ.get("FINEDATA_TIMEOUT", "180")),
            host=os.environ.get("FINEDATA_MCP_HOST", "0.0.0.0"),
            port=int(os.environ.get("FINEDATA_MCP_PORT", "8080")),
            oauth_issuer=os.environ.get("FINEDATA_OAUTH_ISSUER") or None,
            resource_url=os.environ.get("FINEDATA_MCP_RESOURCE_URL") or None,
            jwt_secret=os.environ.get("FINEDATA_JWT_SECRET")
            or os.environ.get("JWT_SECRET")
            or None,
            jwt_algorithm=os.environ.get("FINEDATA_JWT_ALGORITHM", "HS256"),
            dealer_hosts=_parse_dealer_hosts(
                os.environ.get("FINEDATA_MCP_DEALER_HOSTS", "")
            ),
        )


_config: Config | None = None


def get_config(*, require_api_key: bool = True) -> Config:
    global _config
    if _config is None:
        _config = Config.from_env(require_api_key=require_api_key)
    return _config


def reset_config() -> None:
    """Test helper."""
    global _config
    _config = None
