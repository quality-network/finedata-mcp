"""A2A 1.0 adapter: JSON-RPC binding plus Agent Card on the remote MCP server.

One skill (`scrape_url`), synchronous and stateless: the A2A path runs the same
FineData scrape the MCP tool runs, and stores no tasks — `GetTask` and
`CancelTask` always answer `TaskNotFound`.

Access and money are the gateway's call, not this adapter's: the caller's
credential is read from the request's own `Authorization`/`x-api-key` header and
forwarded verbatim. The server's `FINEDATA_API_KEY` is never used here, because
an anonymous A2A call must not spend somebody else's tokens.
"""

from __future__ import annotations

import ipaddress
import logging
import uuid
from typing import Any, AsyncGenerator
from urllib.parse import urlsplit

from a2a.server.context import ServerCallContext
from a2a.server.request_handlers.request_handler import RequestHandler
from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.common import DefaultServerCallContextBuilder
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentProvider,
    CancelTaskRequest,
    DeleteTaskPushNotificationConfigRequest,
    GetExtendedAgentCardRequest,
    GetTaskPushNotificationConfigRequest,
    GetTaskRequest,
    ListTaskPushNotificationConfigsRequest,
    ListTaskPushNotificationConfigsResponse,
    ListTasksRequest,
    ListTasksResponse,
    Message,
    Part,
    Role,
    SendMessageRequest,
    SubscribeToTaskRequest,
    Task,
    TaskPushNotificationConfig,
)
from a2a.utils.constants import (
    AGENT_CARD_WELL_KNOWN_PATH,
    PROTOCOL_VERSION_1_0,
)
from a2a.utils.errors import (
    ExtendedAgentCardNotConfiguredError,
    InvalidParamsError,
    InvalidRequestError,
    PushNotificationNotSupportedError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from google.protobuf.json_format import MessageToDict
from mcp.server.fastmcp import FastMCP
from mcp.types import ImageContent, TextContent

from . import __version__
from .client import FineDataAPIError, ScrapeOptions, get_client
from .client_ip import MCP_CLIENT_IP_HEADER, extract_client_ip
from .config import get_config
from .formatting import format_scrape_failure, format_scrape_success, options_from_args

logger = logging.getLogger("finedata-mcp.a2a")

A2A_PATH = "/a2a"
AGENT_CARD_PATH = AGENT_CARD_WELL_KNOWN_PATH

# The public origin of the MCP endpoint, used when no resource URL is configured
# (stdio and tests). Deployed pods set FINEDATA_MCP_RESOURCE_URL, so the card
# names the host clients actually reach instead of a hard-coded prod one.
DEFAULT_PUBLIC_ORIGIN = "https://mcp.finedata.ai"

SECURITY_SCHEME = "fineDataApiKey"

_MISSING_CREDENTIAL = (
    "Authorization required: send your FineData API key as "
    "'Authorization: Bearer fd_...' (or the x-api-key header)."
)


def _public_origin() -> str:
    """Scheme and host clients reach this server on."""
    resource_url = get_config(require_api_key=False).resource_url
    if resource_url:
        split = urlsplit(resource_url)
        if split.scheme and split.netloc:
            return f"{split.scheme}://{split.netloc}"
    return DEFAULT_PUBLIC_ORIGIN


def agent_card() -> AgentCard:
    """The A2A 1.0 Agent Card served at /.well-known/agent-card.json."""
    card = AgentCard(
        name="FineData",
        description=(
            "Retrieve web pages for AI agents. Reads one public URL per call, "
            "through FineData's rendering and proxy pipeline, and returns the page "
            "as markdown or JSON."
        ),
        version=__version__,
        provider=AgentProvider(organization="FineData", url="https://finedata.ai"),
        documentation_url="https://finedata.ai/docs/",
        capabilities=AgentCapabilities(streaming=False, push_notifications=False),
        default_input_modes=["text/plain", "application/json"],
        default_output_modes=["text/markdown", "application/json"],
    )
    card.supported_interfaces.append(
        AgentInterface(
            url=f"{_public_origin()}{A2A_PATH}",
            protocol_binding="JSONRPC",
            protocol_version=PROTOCOL_VERSION_1_0,
        )
    )
    skill = card.skills.add()
    skill.id = "scrape_url"
    skill.name = "Scrape URL"
    skill.description = (
        "Read one public web page with a GET request and return its content, by "
        "default as markdown. The URL is passed in a text part, or in a data part "
        'as {"url": "...", "formats": ["markdown"]}.'
    )
    skill.tags.extend(["web-scraping", "markdown", "url"])
    scheme = card.security_schemes[SECURITY_SCHEME].http_auth_security_scheme
    scheme.scheme = "bearer"
    scheme.description = "FineData API key (fd_...), passed as Authorization: Bearer"
    scheme.bearer_format = "fd_..."
    card.security_requirements.add().schemes[SECURITY_SCHEME].SetInParent()
    return card


def credential_from_request(request: Any) -> str | None:
    """The caller's own credential. Never the server's FINEDATA_API_KEY."""
    if request is None:
        return None
    authorization = request.headers.get("authorization", "")
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        return value.strip()
    api_key = request.headers.get("x-api-key", "").strip()
    return api_key or None


def _hop_headers(request: Any) -> dict[str, str]:
    """Per-call gateway headers carrying the client IP, as the MCP path does."""
    ip = extract_client_ip(request)
    if not ip:
        return {}
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        return {}
    return {MCP_CLIENT_IP_HEADER: ip}


def _input_from_message(message: Message) -> tuple[str | None, list[str] | None]:
    """URL and optional formats out of a text part or a data part."""
    url: str | None = None
    formats: list[str] | None = None
    for part in message.parts:
        kind = part.WhichOneof("content")
        if kind == "text" and url is None:
            for token in part.text.split():
                if token.startswith(("http://", "https://")):
                    url = token
                    break
        elif kind == "data" and url is None:
            data = _value_to_python(part.data)
            if isinstance(data, dict):
                if isinstance(data.get("url"), str):
                    url = data["url"].strip()
                raw_formats = data.get("formats")
                if isinstance(raw_formats, list):
                    formats = [
                        str(item) for item in raw_formats if isinstance(item, str)
                    ]
    return url, formats


def _value_to_python(value: Any) -> Any:
    """JSON value of a proto Part's data field."""
    try:
        return MessageToDict(value)
    except Exception:  # pragma: no cover - malformed data part
        return None


def _text_parts(contents: list[TextContent | ImageContent]) -> str:
    """Text of the scrape response. The skill's output mode is markdown/JSON."""
    return "\n".join(
        part.text for part in contents if isinstance(part, TextContent) and part.text
    )


class FineDataA2AHandler(RequestHandler):
    """Stateless handler for the single `scrape_url` skill."""

    async def on_message_send(
        self,
        params: SendMessageRequest,
        context: ServerCallContext,
    ) -> Task | Message:
        request = context.state.get("request")
        credential = credential_from_request(request)
        if not credential:
            raise InvalidRequestError(message=_MISSING_CREDENTIAL)

        url, formats = _input_from_message(params.message)
        if not url:
            raise InvalidParamsError(
                message=(
                    "No URL in the message. Send a text part containing an absolute "
                    'HTTP(S) URL, or a data part {"url": "https://..."}.'
                )
            )

        args = {"formats": formats} if formats else {}
        options = ScrapeOptions(**options_from_args(args))
        client = get_client(credential).with_call_headers(_hop_headers(request))
        try:
            result = await client.scrape(url, options)
        except FineDataAPIError as exc:
            # 401/402/403/429 from the gateway: the request was refused, and an
            # error is what the client must see — not a 200 with an apology.
            raise InvalidRequestError(
                message=f"FineData gateway refused the request: {exc}"
            ) from exc

        if not result.success:
            contents = format_scrape_failure(url, result)
        else:
            contents = format_scrape_success(url, result)
        return Message(
            message_id=uuid.uuid4().hex,
            role=Role.ROLE_AGENT,
            parts=[Part(text=_text_parts(contents))],
        )

    # Nothing is stored: a task id from a previous call is always unknown.

    async def on_get_task(
        self, params: GetTaskRequest, context: ServerCallContext
    ) -> Task | None:
        raise TaskNotFoundError

    async def on_cancel_task(
        self, params: CancelTaskRequest, context: ServerCallContext
    ) -> Task | None:
        raise TaskNotFoundError

    async def on_list_tasks(
        self, params: ListTasksRequest, context: ServerCallContext
    ) -> ListTasksResponse:
        return ListTasksResponse()

    async def on_message_send_stream(
        self, params: SendMessageRequest, context: ServerCallContext
    ) -> AsyncGenerator[Any, None]:
        raise UnsupportedOperationError(message="Streaming is not supported")
        yield

    async def on_subscribe_to_task(
        self, params: SubscribeToTaskRequest, context: ServerCallContext
    ) -> AsyncGenerator[Any, None]:
        raise UnsupportedOperationError(message="Streaming is not supported")
        yield

    async def on_create_task_push_notification_config(
        self, params: TaskPushNotificationConfig, context: ServerCallContext
    ) -> TaskPushNotificationConfig:
        raise PushNotificationNotSupportedError

    async def on_get_task_push_notification_config(
        self, params: GetTaskPushNotificationConfigRequest, context: ServerCallContext
    ) -> TaskPushNotificationConfig:
        raise PushNotificationNotSupportedError

    async def on_list_task_push_notification_configs(
        self, params: ListTaskPushNotificationConfigsRequest, context: ServerCallContext
    ) -> ListTaskPushNotificationConfigsResponse:
        raise PushNotificationNotSupportedError

    async def on_delete_task_push_notification_config(
        self,
        params: DeleteTaskPushNotificationConfigRequest,
        context: ServerCallContext,
    ) -> None:
        raise PushNotificationNotSupportedError

    async def on_get_extended_agent_card(
        self, params: GetExtendedAgentCardRequest, context: ServerCallContext
    ) -> AgentCard:
        raise ExtendedAgentCardNotConfiguredError


class _A2AContextBuilder(DefaultServerCallContextBuilder):
    """Keeps the Starlette request on the call context for the handler."""

    def build(self, request: Any) -> ServerCallContext:
        context = super().build(request)
        context.state["request"] = request
        return context


def build_a2a_routes() -> list[Any]:
    """A2A routes to mount into the MCP Starlette app."""
    handler = FineDataA2AHandler()
    return [
        *create_agent_card_routes(agent_card(), card_url=AGENT_CARD_PATH),
        *create_jsonrpc_routes(
            handler, rpc_url=A2A_PATH, context_builder=_A2AContextBuilder()
        ),
    ]


def register_a2a(mcp: FastMCP) -> None:
    """Serve POST /a2a and GET /.well-known/agent-card.json from the MCP app."""
    for route in build_a2a_routes():
        methods = sorted(m for m in (route.methods or set()) if m != "HEAD")
        mcp.custom_route(route.path, methods=methods)(route.endpoint)
