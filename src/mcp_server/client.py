"""HTTP client for FineData public API."""

from __future__ import annotations

import asyncio
import http.cookiejar
import logging
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import quote

import httpx

from . import __version__
from .config import get_config

logger = logging.getLogger(__name__)

CONTENT_TRUNCATE_CHARS = 60_000

# Attribution headers (WP-EXT-KEYS-STATS-1, §Атрибуция): the gateway labels the
# reservation ``mcp:<tool>`` off these two. They ride the same per-call clone as
# the client IP, so a cached client never carries another caller's label.
MCP_CLIENT_HEADER = "X-FineData-Client"
MCP_TOOL_HEADER = "X-FineData-Mcp-Tool"
MCP_CLIENT_VALUE = "mcp"


def mcp_call_headers(tool: str) -> dict[str, str]:
    return {MCP_CLIENT_HEADER: MCP_CLIENT_VALUE, MCP_TOOL_HEADER: tool}


class FineDataAPIError(Exception):
    """API error with HTTP status and parsed body for agents."""

    def __init__(self, status_code: int, message: str, body: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.body = body

    def __str__(self) -> str:
        return f"HTTP {self.status_code}: {self.message}"


@dataclass
class ScrapeOptions:
    method: str = "GET"
    headers: dict[str, str] = field(default_factory=dict)
    body: Optional[str] = None
    tls_profile: str = "chrome136"
    max_retries: int = 5
    timeout: int = 120
    auto_retry: bool = True

    use_antibot: bool = True
    use_js_render: bool = False
    use_isp: bool = False
    use_residential: bool = False
    use_mobile: bool = False
    proxy_sticky: bool = False
    proxy_country: Optional[str] = None
    proxy_profile_id: Optional[int] = None

    use_undetected: bool = False  # stealth_antibot
    use_nodriver: bool = False  # stealth_antibot_headful
    use_patchright: bool = False  # stealth_new
    use_botbrowser: bool = False  # stealth_premium
    use_botbrowser_headful: bool = False  # stealth_premium_headful

    js_wait_for: str = "networkidle"
    js_scroll: bool = False
    js_actions: Optional[list[dict[str, Any]]] = None
    solve_captcha: bool = False
    session_id: Optional[str] = None
    session_ttl: int = 1800

    formats: Optional[list[str]] = None
    only_main_content: bool = False

    extract_rules: Optional[dict[str, Any]] = None
    extract_schema: Optional[dict[str, Any]] = None
    extract_prompt: Optional[str] = None
    ai_content_mode: str = "full"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "method": self.method,
            "headers": self.headers,
            "body": self.body,
            "tls_profile": self.tls_profile,
            "max_retries": self.max_retries,
            "timeout": self.timeout,
            "auto_retry": self.auto_retry,
            "use_antibot": self.use_antibot,
            "use_js_render": self.use_js_render,
            "use_isp": self.use_isp,
            "use_residential": self.use_residential,
            "use_mobile": self.use_mobile,
            "proxy_sticky": self.proxy_sticky,
            "proxy_country": self.proxy_country,
            "proxy_profile_id": self.proxy_profile_id,
            "stealth_antibot": self.use_undetected,
            "stealth_antibot_headful": self.use_nodriver,
            "stealth_new": self.use_patchright,
            "stealth_premium": self.use_botbrowser,
            "stealth_premium_headful": self.use_botbrowser_headful,
            "js_wait_for": self.js_wait_for,
            "js_scroll": self.js_scroll,
            "js_actions": self.js_actions,
            "solve_captcha": self.solve_captcha,
            "session_id": self.session_id,
            "session_ttl": self.session_ttl,
            "formats": self.formats,
            "only_main_content": self.only_main_content,
            "extract_rules": self.extract_rules,
            "extract_schema": self.extract_schema,
            "extract_prompt": self.extract_prompt,
            "ai_content_mode": self.ai_content_mode,
        }
        return {k: v for k, v in payload.items() if v is not None}


@dataclass
class ScrapeResult:
    success: bool
    status_code: int
    headers: dict[str, Any]
    body: str
    data: Optional[dict[str, Any]] = None
    meta: dict[str, Any] = field(default_factory=dict)
    tokens_used: int = 0
    captcha_detected: bool = False
    captcha_type: Optional[str] = None
    captcha_solved: bool = False
    error: Optional[str] = None


@dataclass
class AsyncJob:
    job_id: str
    status: str
    url: str
    created_at: str
    estimated_completion: Optional[str] = None
    result: Optional[ScrapeResult] = None
    error: Optional[str] = None
    tokens_used: int = 0
    raw: Optional[dict[str, Any]] = None


def _error_message_from_body(status_code: int, body: Any) -> str:
    if isinstance(body, dict):
        detail = body.get("detail") or body.get("error") or body.get("message")
        if isinstance(detail, list):
            # FastAPI validation errors
            parts = []
            for item in detail[:5]:
                if isinstance(item, dict):
                    loc = ".".join(str(x) for x in item.get("loc", [])[-2:])
                    parts.append(f"{loc}: {item.get('msg')}")
                else:
                    parts.append(str(item))
            detail = "; ".join(parts)
        if detail:
            return str(detail)
    if isinstance(body, str) and body.strip():
        return body[:500]
    return f"Request failed with status {status_code}"


class _RejectCookies(http.cookiejar.CookieJar):
    """Drop every Set-Cookie so a shared client cannot replay another tenant."""

    def extract_cookies(self, response, request) -> None:  # type: ignore[no-untyped-def]
        return

    def set_cookie(self, cookie) -> None:  # type: ignore[no-untyped-def]
        return

    def add_cookie_header(self, request) -> None:  # type: ignore[no-untyped-def]
        return


class _HttpTransport:
    """Holds one httpx.AsyncClient. Clones borrow it; only the owner closes it.

    Auth and per-call hop headers never go on this client: they are sent on
    each request so concurrent callers cannot see each other's credentials.
    Cookies are rejected for the same reason: one tenant's Set-Cookie must
    not ride the next caller's request.
    """

    def __init__(self) -> None:
        self.client: Optional[httpx.AsyncClient] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._closed = False
        self._lock = asyncio.Lock()

    async def get(self, timeout: float) -> httpx.AsyncClient:
        if self._closed:
            raise RuntimeError("HTTP transport is closed")
        async with self._lock:
            if self._closed:
                raise RuntimeError("HTTP transport is closed")
            loop = asyncio.get_running_loop()
            if self.client is not None and self._client_is_stale(loop):
                await self._drop_client()
            if self.client is None or self.client.is_closed:
                self.client = httpx.AsyncClient(
                    timeout=httpx.Timeout(timeout),
                    headers={
                        "Content-Type": "application/json",
                        "User-Agent": f"finedata-mcp/{__version__}",
                    },
                    cookies=_RejectCookies(),
                )
                self._loop = loop
            return self.client

    def _client_is_stale(self, loop: asyncio.AbstractEventLoop) -> bool:
        if self.client is None:
            return False
        if self.client.is_closed:
            return True
        if self._loop is None:
            return False
        return self._loop is not loop or self._loop.is_closed()

    async def _drop_client(self) -> None:
        client = self.client
        self.client = None
        self._loop = None
        if client is None or client.is_closed:
            return
        try:
            await client.aclose()
        except Exception:
            # The creating loop may already be closed; replace the client anyway.
            pass

    async def aclose(self, *, permanent: bool = False) -> None:
        async with self._lock:
            if permanent:
                self._closed = True
            await self._drop_client()


class FineDataClient:
    def __init__(
        self,
        api_key: Optional[str] = None,
        api_url: Optional[str] = None,
        *,
        _transport: Optional[_HttpTransport] = None,
        _owns_transport: bool = True,
        _shared: bool = False,
    ):
        config = get_config(require_api_key=False)
        self.api_url = (api_url or config.api_url).rstrip("/")
        self.api_key = api_key if api_key is not None else config.api_key
        self.timeout = config.timeout
        self._shared = _shared
        if _transport is None:
            self._transport = _HttpTransport()
            self._owns_transport = True
        else:
            self._transport = _transport
            self._owns_transport = _owns_transport
        # Per-call hop headers. Never written onto the shared httpx client:
        # two users on a cached FineDataClient must not see each other's IP.
        self._call_headers: dict[str, str] = {}

    def _clone(
        self,
        *,
        api_key: Optional[str] = None,
        api_url: Optional[str] = None,
        call_headers: Optional[dict[str, str]] = None,
    ) -> "FineDataClient":
        clone = FineDataClient(
            api_key=self.api_key if api_key is None else api_key,
            api_url=self.api_url if api_url is None else api_url,
            _transport=self._transport,
            _owns_transport=False,
            _shared=self._shared,
        )
        if call_headers is not None:
            clone._call_headers = call_headers
        return clone

    def with_api_key(self, api_key: str) -> "FineDataClient":
        return self._clone(api_key=api_key)

    def with_api_url(self, api_url: str) -> "FineDataClient":
        """Return a clone that sends this call to ``api_url`` instead.

        Used for a dealer host: the gateway admits the key only on the host it
        was issued for, so the call has to arrive under that host. The shared
        client from ``get_client`` must keep the default URL.
        """
        return self._clone(api_url=api_url, call_headers=dict(self._call_headers))

    def with_call_headers(self, headers: dict[str, str]) -> "FineDataClient":
        """Return a client that sends ``headers`` on each HTTP call.

        Empty headers reuse this instance (nothing to leak). Non-empty headers
        always clone: the cached client from ``get_client`` must stay clean.
        The clone borrows the same httpx transport; it does not open a new one.
        """
        cleaned = {k: v for k, v in headers.items() if v}
        if not cleaned:
            return self
        return self._clone(call_headers=cleaned)

    def _auth_headers(self) -> dict[str, str]:
        if not self.api_key:
            return {}
        if self.api_key.startswith("fd_"):
            return {
                "x-api-key": self.api_key,
                "Authorization": f"Bearer {self.api_key}",
            }
        return {"Authorization": f"Bearer {self.api_key}"}

    def _http_headers(self) -> dict[str, str] | None:
        merged = {**self._auth_headers(), **self._call_headers}
        return merged or None

    def with_tool(self, tool: str) -> "FineDataClient":
        """Label the calls of ``tool`` as MCP traffic (attribution only).

        Always clones: the shared client from ``get_client`` must stay clean.
        """
        return self._clone(
            call_headers={**self._call_headers, **mcp_call_headers(tool)}
        )

    async def _get_client(self) -> httpx.AsyncClient:
        # Shared clones must not keep a closed process transport: look up the
        # current one so a shutdown cannot leave an orphan that recreates a client.
        transport = _get_process_transport() if self._shared else self._transport
        return await transport.get(self.timeout + 30)

    async def close(self) -> None:
        if self._owns_transport:
            await self._transport.aclose()

    async def __aenter__(self) -> "FineDataClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def _raise_for_status(self, response: httpx.Response) -> None:
        if response.status_code < 400:
            return
        body: Any
        try:
            body = response.json()
        except Exception:
            body = response.text
        msg = _error_message_from_body(response.status_code, body)
        if response.status_code == 401:
            msg = "Invalid or expired credentials. Check FINEDATA_API_KEY / OAuth token."
        elif response.status_code == 402:
            msg = "Payment required. Add tokens or upgrade your plan at https://finedata.ai"
        elif response.status_code == 429:
            msg = f"Rate limited. {msg}"
        raise FineDataAPIError(response.status_code, msg, body)

    def _parse_scrape_result(self, data: dict[str, Any], http_status: int) -> ScrapeResult:
        return ScrapeResult(
            success=data.get("success", False),
            status_code=data.get("status_code", http_status),
            headers=data.get("headers", {}) or {},
            body=data.get("body", "") or "",
            data=data.get("data"),
            meta=data.get("meta", {}) or {},
            tokens_used=int(data.get("tokens_used") or 0),
            captcha_detected=bool(data.get("captcha_detected", False)),
            captcha_type=data.get("captcha_type"),
            captcha_solved=bool(data.get("captcha_solved", False)),
            error=data.get("error") or data.get("detail"),
        )

    async def scrape(self, url: str, options: Optional[ScrapeOptions] = None) -> ScrapeResult:
        if options is None:
            options = ScrapeOptions()
        client = await self._get_client()
        payload = {"url": url, **options.to_dict()}
        try:
            response = await client.post(
                f"{self.api_url}/api/v1/scrape",
                json=payload,
                headers=self._http_headers(),
            )
            if response.status_code in (401, 402, 422, 429):
                await self._raise_for_status(response)
            if response.status_code >= 400:
                await self._raise_for_status(response)
            data = response.json()
            return self._parse_scrape_result(data, response.status_code)
        except FineDataAPIError:
            raise
        except httpx.TimeoutException:
            return ScrapeResult(
                success=False,
                status_code=504,
                headers={},
                body="",
                error=f"Request timed out after {self.timeout} seconds",
            )
        except Exception as e:
            logger.error("Scrape request failed: %s", e)
            return ScrapeResult(
                success=False,
                status_code=500,
                headers={},
                body="",
                error=str(e),
            )

    async def scrape_async(
        self,
        url: str,
        options: Optional[ScrapeOptions] = None,
        callback_url: Optional[str] = None,
        callback_headers: Optional[dict[str, str]] = None,
    ) -> AsyncJob:
        if options is None:
            options = ScrapeOptions(formats=["markdown"])
        client = await self._get_client()
        payload = {
            "url": url,
            **options.to_dict(),
            "callback_url": callback_url,
            "callback_headers": callback_headers,
        }
        response = await client.post(
            f"{self.api_url}/api/v1/async/scrape",
            json=payload,
            headers=self._http_headers(),
        )
        await self._raise_for_status(response)
        data = response.json()
        return AsyncJob(
            job_id=data["job_id"],
            status=data["status"],
            url=data["url"],
            created_at=data["created_at"],
            estimated_completion=data.get("estimated_completion"),
            raw=data,
        )

    async def get_job_status(self, job_id: str) -> AsyncJob:
        client = await self._get_client()
        response = await client.get(
            f"{self.api_url}/api/v1/async/jobs/{job_id}",
            headers=self._http_headers(),
        )
        await self._raise_for_status(response)
        data = response.json()
        result = None
        if data.get("result"):
            r = data["result"]
            result = self._parse_scrape_result(r, r.get("status_code", 0))
            if r.get("tokens_used") is None:
                result.tokens_used = int(data.get("tokens_used") or 0)
        return AsyncJob(
            job_id=data["job_id"],
            status=data["status"],
            url=data["url"],
            created_at=data["created_at"],
            result=result,
            error=data.get("error"),
            tokens_used=int(data.get("tokens_used") or 0),
            raw=data,
        )

    async def cancel_job(self, job_id: str) -> dict[str, Any]:
        client = await self._get_client()
        response = await client.delete(
            f"{self.api_url}/api/v1/async/jobs/{job_id}",
            headers=self._http_headers(),
        )
        await self._raise_for_status(response)
        if response.content:
            try:
                return response.json()
            except Exception:
                pass
        return {"job_id": job_id, "status": "cancelled"}

    async def list_jobs(self, limit: int = 20, offset: int = 0) -> dict[str, Any]:
        client = await self._get_client()
        response = await client.get(
            f"{self.api_url}/api/v1/async/jobs",
            params={"limit": limit, "offset": offset},
            headers=self._http_headers(),
        )
        await self._raise_for_status(response)
        return response.json()

    async def batch_scrape(
        self,
        requests: list[dict[str, Any]],
        callback_url: Optional[str] = None,
    ) -> dict[str, Any]:
        if len(requests) > 100:
            raise ValueError("Maximum 100 URLs per batch")
        client = await self._get_client()
        payload: dict[str, Any] = {"requests": requests}
        if callback_url:
            payload["callback_url"] = callback_url
        response = await client.post(
            f"{self.api_url}/api/v1/async/batch",
            json=payload,
            headers=self._http_headers(),
        )
        await self._raise_for_status(response)
        return response.json()

    async def get_batch_status(self, batch_id: str) -> dict[str, Any]:
        client = await self._get_client()
        response = await client.get(
            f"{self.api_url}/api/v1/async/batch/{batch_id}",
            headers=self._http_headers(),
        )
        await self._raise_for_status(response)
        return response.json()

    async def get_usage(self) -> dict[str, Any]:
        client = await self._get_client()
        response = await client.get(
            f"{self.api_url}/api/v1/usage",
            headers=self._http_headers(),
        )
        await self._raise_for_status(response)
        return response.json()

    async def serp(
        self,
        q: str,
        gl: str = "us",
        hl: str = "en",
        start: int = 0,
        num: int = 10,
        include_html: bool = False,
    ) -> dict[str, Any]:
        """Run a Google search via POST /api/v1/serp and return the JSON body."""
        client = await self._get_client()
        response = await client.post(
            f"{self.api_url}/api/v1/serp",
            json={
                "q": q,
                "gl": gl,
                "hl": hl,
                "start": start,
                "num": num,
                "include_html": include_html,
            },
            headers=self._http_headers(),
        )
        await self._raise_for_status(response)
        return response.json()

    async def serp_links(self, search_id: str) -> dict[str, Any]:
        """Re-read a SERP with late-resolved links via GET /api/v1/serp/{id}."""
        client = await self._get_client()
        response = await client.get(
            f"{self.api_url}/api/v1/serp/{quote(search_id, safe='')}",
            headers=self._http_headers(),
        )
        await self._raise_for_status(response)
        return response.json()


_process_transport: Optional[_HttpTransport] = None


def _get_process_transport() -> _HttpTransport:
    global _process_transport
    if _process_transport is None:
        _process_transport = _HttpTransport()
    return _process_transport


async def close_shared_http() -> None:
    """Close the process-wide httpx client used by ``get_client``."""
    global _process_transport
    if _process_transport is not None:
        await _process_transport.aclose(permanent=True)
        _process_transport = None


def get_client(api_key: Optional[str] = None) -> FineDataClient:
    """Return a client. If api_key is set, return a fresh keyed client.

    Every instance borrows the process-wide httpx transport. Per-call clones
    from ``with_api_key`` / ``with_call_headers`` do not open another client.
    """
    base = FineDataClient(
        _transport=_get_process_transport(),
        _owns_transport=False,
        _shared=True,
    )
    if api_key:
        return base.with_api_key(api_key)
    return base
