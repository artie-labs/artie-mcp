import asyncio
import atexit
import hashlib
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
import os

import httpx
from fastmcp import FastMCP
from fastmcp.server.auth.providers.workos import AuthKitProvider
from fastmcp.exceptions import NotFoundError
from fastmcp.server.dependencies import (
    get_access_token,
    get_http_headers,
    get_http_request,
)
from fastmcp.server.middleware import Middleware as MCPMiddleware
from fastmcp.server.providers.openapi import MCPType
from mcp.types import Icon, ToolAnnotations
from starlette.middleware import Middleware
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mcp_observability import MCPObservability, OpenTelemetryMetrics
from policy_adapter import PolicyAdapterError, SafeTrafficAdapter
from policy_contract import (
    PolicyContract,
    compile_policy,
    load_policy_bundle,
    snapshot_policy_contract,
)

logger = logging.getLogger("artie-mcp")

_DIAGNOSTIC_CLAIMS_ENABLED = "WORKOS_AUTHKIT_DIAGNOSTIC_CLAIMS"
_DIAGNOSTIC_CLAIM_NAMES = frozenset[str](
    {"iss", "aud", "sub", "sid", "scope", "org_id", "exp", "iat"}
)
_BUNDLE_DIR = Path(__file__).with_name("contract")
_UPSTREAM_DETAIL_LIMIT = 500
_SERVER_CARD_MEDIA_TYPE = "application/mcp-server-card+json"
_OPENAI_APPS_CHALLENGE_TOKEN = "1kqGXSE8W91ZoiNotedhP3QeSzKShfsvP88VE_epI-A"
_WEBSITE_URL = "https://www.artie.com/docs/api/mcp"
_ICONS = [
    {
        "src": "https://www.artie.com/brand/logo.svg",
        "mimeType": "image/svg+xml",
        "sizes": ["any"],
    }
]
# Sent in the initialize result. Keep it under Claude Code's 2 KB limit.
_INSTRUCTIONS = """Artie runs real-time CDC pipelines that replicate a source database into a warehouse or lake, and keeps a data catalog of the tables in connected databases and warehouses.

- Resolve names to UUIDs with connector_list (includeSourceConnectors=true for sources) and pipeline_list. Never guess a UUID. Take UUIDs from app.artie.com URLs instead of fetching them.
- connector_fetch_* tools take a connector UUID, not a pipeline or source reader UUID.
- New pipeline from a saved source: pipeline_create_from_source, then pipeline_update with the destination and a non-empty tables list in one body, then pipeline_start.
- pipeline_update replaces the whole pipeline. Start from pipeline_detail; omitting tables removes every table.
- Lag and rows processed: pipeline_usage. Failures: pipeline_error_logs. pipeline_list status is lifecycle, not health.
- Ask the user before any delete, key rotation, replication slot drop, or automatic schema change.
- pipeline_start success means the pipeline deployed, not that rows landed in the destination.
- Data catalog: before writing SQL or changing a table, call data_catalog_table_search, then data_catalog_table_context (columns, joins, owner) or data_catalog_table_impact (what a change breaks). Prefer certified tables. These read the last catalog sync and never run SQL. If available is false, the catalog is not set up: say so and link https://www.artie.com/docs/catalog/setup.
- Never echo secrets or connector passwords."""
_SERVER_CARD = {
    "$schema": "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json",
    "name": "com.artie/mcp",
    "description": (
        "Set up and monitor Artie CDC pipelines and Kafka, and search Artie's data "
        "catalog for tables, owners, lineage and schema history. Authenticate with "
        "OAuth (AuthKit); clients discover the authorization server via "
        "protected-resource metadata on this origin."
    ),
    "title": "Artie MCP Server",
    "websiteUrl": _WEBSITE_URL,
    "icons": _ICONS,
    # Remotes carry no required API-key header so discovery clients follow
    # AuthKit via /.well-known/oauth-protected-resource.
    "remotes": [
        {
            "type": "streamable-http",
            "url": "https://mcp.artie.com/mcp",
        }
    ],
}


def _authkit_domain() -> str:
    return os.getenv("WORKOS_AUTHKIT_DOMAIN", "").rstrip("/")


def _build_auth_provider():
    authkit_domain = _authkit_domain()
    public_base_url = os.getenv("MCP_PUBLIC_BASE_URL", "").rstrip("/")

    if not authkit_domain or not public_base_url:
        raise RuntimeError(
            "WORKOS_AUTHKIT_DOMAIN and MCP_PUBLIC_BASE_URL must be set together"
        )

    return AuthKitProvider(
        authkit_domain=authkit_domain,
        base_url=public_base_url,
        resource_base_url=public_base_url,
        resource_name="Artie MCP",
    )


def _is_jwt(token: str) -> bool:
    # WorkOS access tokens are JWTs.
    parts = token.split(".")
    return len(parts) == 3 and all(parts)


# Exchange credential is only valid on the host that issued it — exchange and
# tool calls must target the same base URL.
_ARTIE_API_BASE_URL = os.getenv("ARTIE_API_BASE_URL", "https://api.artie.com").rstrip(
    "/"
)
_ARTIE_TOKEN_EXCHANGE_URL = os.getenv(
    "ARTIE_TOKEN_EXCHANGE_URL", f"{_ARTIE_API_BASE_URL}/oauth/token"
)
_ARTIE_DEVICE_AUTHORIZATION_URL = os.getenv(
    "ARTIE_DEVICE_AUTHORIZATION_URL",
    f"{_ARTIE_API_BASE_URL}/oauth/device_authorization",
)
# Local testing against a self-signed Dashboard only.
_ARTIE_API_VERIFY_TLS = (
    os.getenv("ARTIE_API_INSECURE_SKIP_VERIFY", "").lower() != "true"
)

_ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"
_TOKEN_EXCHANGE_GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"
# Re-exchange slightly before expiry to avoid racing the upstream call.
_EXCHANGE_EXPIRY_SKEW_SECONDS = 30.0
# Bounded retry when Dashboard rate-limits minting (RFC 8628 slow_down).
_SLOW_DOWN_MAX_ATTEMPTS = 5
_SLOW_DOWN_SECONDS = 5.0


@dataclass
class _PendingLink:
    user_code: str
    verification_uri: str


class _DeviceLinkAuth(httpx.Auth):
    """Attach an Artie API credential to upstream requests.

    JWT Bearers (WorkOS) are exchanged (RFC 8693) for a short-lived Artie
    credential against a durable grant the user approved once (environment +
    scopes). Exchange is stateless: every request trades the live WorkOS token
    for a fresh credential, so no long-lived token is held and any replica can
    serve any request. Pending grants surface authorization_pending + user_code;
    missing grants bootstrap via device authorization. Non-JWT bearers are
    rejected; Artie API keys are not accepted.

    Cache and single-flight locks are keyed by a hash of the full bearer token
    so distinct OAuth clients (and refreshed tokens) never share credentials,
    without parsing unverified JWT claims. Only the short-lived Artie credential
    is cached; a WorkOS refresh re-exchanges against the durable grant.
    """

    def __init__(self) -> None:
        self._credentials: dict[str, tuple[str, float]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()
        self._client = httpx.AsyncClient(timeout=10.0, verify=_ARTIE_API_VERIFY_TLS)

    def _cached_credential(self, key: str, now: float) -> str | None:
        cached = self._credentials.get(key)
        if cached is not None and cached[1] - _EXCHANGE_EXPIRY_SKEW_SECONDS > now:
            return cached[0]
        return None

    async def _lock_for(self, key: str) -> asyncio.Lock:
        async with self._locks_guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[key] = lock
            return lock

    async def _credential(self, workos_token: str) -> str:
        key = _token_key(workos_token)
        now = time.monotonic()
        credential = self._cached_credential(key, now)
        if credential is not None:
            return credential

        lock = await self._lock_for(key)
        async with lock:
            credential = self._cached_credential(key, time.monotonic())
            if credential is not None:
                return credential

            for attempt in range(_SLOW_DOWN_MAX_ATTEMPTS):
                status, payload = await self._exchange(workos_token)
                if status == "ok":
                    return self._store_credential(key, payload)

                # Pending with user_code: surface it without creating another link.
                # The Dashboard is the source of truth for the pending state, so each
                # retry re-reads it from the exchange rather than caching it here.
                if status == "pending":
                    if payload.get("user_code"):
                        raise _authorization_required(
                            _PendingLink(
                                user_code=payload["user_code"],
                                verification_uri=payload.get("verification_uri", ""),
                            )
                        )
                    raise RuntimeError(
                        "Artie authorization is pending; try this command again shortly."
                    )

                if status == "slow_down":
                    if attempt + 1 >= _SLOW_DOWN_MAX_ATTEMPTS:
                        raise RuntimeError(
                            "Artie token exchange is rate-limited; try this command again shortly."
                        )
                    await asyncio.sleep(_SLOW_DOWN_SECONDS)
                    continue

                if status == "reauth":
                    raise _reauthentication_required(payload)

                if status == "unavailable":
                    raise RuntimeError(
                        "Artie token exchange is temporarily unavailable; try this command again shortly."
                    )

                if status == "rejected":
                    raise RuntimeError(
                        "Artie token exchange was rejected; reconnect Artie in your app and try again."
                    )

                # No usable grant (authorization_required or access_denied): bootstrap.
                try:
                    pending = await self._device_authorize(workos_token)
                except _SignedSelectionDeviceAuthError as err:
                    if payload.get("error") == "access_denied":
                        raise RuntimeError(
                            "Artie denied access for the selected workspace or "
                            "permissions. Reconnect Artie in your app to sign in "
                            "and choose permissions again."
                        ) from err
                    raise
                raise _authorization_required(pending)

    def _store_credential(self, key: str, payload: dict[str, Any]) -> str:
        access_token = payload.get("access_token")
        if not access_token:
            raise RuntimeError("Artie token exchange response is missing access_token")
        expires_in = float(payload.get("expires_in", 0) or 0)
        self._credentials[key] = (access_token, time.monotonic() + expires_in)
        return access_token

    async def _exchange(self, workos_token: str) -> tuple[str, dict[str, Any]]:
        response = await self._client.post(
            _ARTIE_TOKEN_EXCHANGE_URL,
            data={
                "grant_type": _TOKEN_EXCHANGE_GRANT,
                "subject_token": workos_token,
                "subject_token_type": _ACCESS_TOKEN_TYPE,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if response.status_code == 200:
            return "ok", response.json()

        body = _safe_json(response)
        error = _oauth_error_code(body)
        if response.status_code >= 500:
            logger.warning(
                "Artie token exchange unavailable (%s): %s",
                response.status_code,
                error or response.reason_phrase,
            )
            return "unavailable", body
        if error == "authorization_pending":
            return "pending", body
        if error == "slow_down":
            return "slow_down", body
        if error in ("invalid_token", "invalid_client") or response.status_code == 401:
            logger.info(
                "Artie token exchange rejected (%s): %s",
                response.status_code,
                error or response.reason_phrase,
            )
            return "reauth", body
        if error in ("authorization_required", "access_denied"):
            logger.info(
                "Artie token exchange not ready (%s): %s",
                response.status_code,
                error,
            )
            return "error", body
        logger.warning(
            "Artie token exchange rejected (%s): %s",
            response.status_code,
            error or response.reason_phrase,
        )
        return "rejected", body

    async def _device_authorize(self, workos_token: str) -> _PendingLink:
        response = await self._client.post(
            _ARTIE_DEVICE_AUTHORIZATION_URL,
            data={
                "subject_token": workos_token,
                "subject_token_type": _ACCESS_TOKEN_TYPE,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if response.status_code != 200:
            body = _safe_json(response)
            error = _oauth_error_code(body)
            if response.status_code >= 500:
                logger.warning(
                    "Artie device authorization unavailable (%s): %s",
                    response.status_code,
                    error or response.reason_phrase,
                )
                raise RuntimeError(
                    "Artie authorization is temporarily unavailable; try this command again shortly."
                )
            if error == "slow_down":
                logger.info(
                    "Artie device authorization rate-limited (%s): %s",
                    response.status_code,
                    error,
                )
                raise RuntimeError(
                    "Artie authorization is rate-limited; try this command again shortly."
                )
            if (
                error in ("invalid_token", "invalid_client")
                or response.status_code == 401
            ):
                logger.info(
                    "Artie device authorization rejected (%s): %s",
                    response.status_code,
                    error or response.reason_phrase,
                )
                raise _reauthentication_required(body)
            if (
                response.status_code == 400
                and error == "invalid_request"
                and _is_signed_selection_rejection(body)
            ):
                logger.info(
                    "Artie device authorization unavailable for signed session (%s): %s",
                    response.status_code,
                    error,
                )
                raise _SignedSelectionDeviceAuthError(
                    "Artie access was revoked or expired. Reconnect Artie in your app "
                    "to sign in and choose permissions again."
                )
            logger.warning(
                "Artie device authorization failed (%s): %s",
                response.status_code,
                error or response.reason_phrase,
            )
            raise RuntimeError(
                f"Artie device authorization failed ({response.status_code})"
            )
        payload = response.json()
        return _PendingLink(
            user_code=payload.get("user_code", ""),
            verification_uri=payload.get("verification_uri", ""),
        )

    def _bearer_token(self) -> str:
        # get_access_token() is reliable for Streamable HTTP; header is fallback.
        access = get_access_token()
        if access is not None and access.token:
            return access.token

        auth_header = get_http_headers(include={"authorization"}).get(
            "authorization", ""
        )
        if auth_header.lower().startswith("bearer "):
            return auth_header[len("bearer ") :].strip()
        return ""

    async def async_auth_flow(self, request):
        bearer_token = self._bearer_token()

        if bearer_token:
            if not _is_jwt(bearer_token):
                raise RuntimeError("OAuth access token required")
            credential = await self._credential(bearer_token)
            request.headers["Authorization"] = f"Bearer {credential}"
        yield request


def _authorization_required(pending: _PendingLink) -> RuntimeError:
    location = pending.verification_uri or "the Artie Dashboard linking page"
    return RuntimeError(
        "Authorization required to use Artie tools. In a browser signed in to "
        f"the Artie Dashboard, open {location} and enter code "
        f"{pending.user_code}, choose the environment and scopes, then run this "
        "command again."
    )


class _SignedSelectionDeviceAuthError(RuntimeError):
    """Raised when device authorization rejects a signed-selection token."""


def _oauth_error_code(payload: dict[str, Any]) -> str:
    error = payload.get("error")
    if isinstance(error, str):
        return error[:_UPSTREAM_DETAIL_LIMIT]
    return ""


def _is_signed_selection_rejection(payload: dict[str, Any]) -> bool:
    description = payload.get("error_description")
    return isinstance(description, str) and "signed selection" in description.lower()


def _reauthentication_required(payload: dict[str, Any]) -> RuntimeError:
    if _oauth_error_code(payload) == "invalid_client":
        return RuntimeError(
            "Artie could not identify this MCP client. Reconnect Artie in your app "
            "and try again."
        )
    description = payload.get("error_description")
    if isinstance(description, str) and "refresh" in description.lower():
        return RuntimeError(
            "Artie needs a refreshed session token. Reconnect Artie in your app, "
            "or retry once your session refreshes."
        )
    return RuntimeError(
        "Artie access was revoked or expired. Reconnect Artie in your app to "
        "sign in and choose permissions again."
    )


def _safe_json(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except json.JSONDecodeError, ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _token_key(token: str) -> str:
    # Hash the full bearer so cache/locks stay scoped to this exact token
    # (client, session, and refresh) without parsing JWT claims.
    return hashlib.sha256(token.encode()).hexdigest()


def _load_contract() -> tuple[dict[str, Any], PolicyContract, str]:
    bundle = load_policy_bundle(_BUNDLE_DIR)
    contract = compile_policy(bundle.spec)
    policy_bytes = (_BUNDLE_DIR / "policy.openapi.yaml").read_bytes()
    expected_snapshot = json.loads((_BUNDLE_DIR / "policy.contract.json").read_text())
    actual_snapshot = snapshot_policy_contract(
        bundle.release_tag, hashlib.sha256(policy_bytes).hexdigest(), contract
    )
    if actual_snapshot != expected_snapshot:
        raise ValueError(
            "policy contract snapshot does not match the local policy bundle"
        )
    return bundle.spec, contract, bundle.release_tag


openapi_spec, policy_contract, policy_release_tag = _load_contract()
_SERVER_CARD["version"] = policy_release_tag.removeprefix("v")
policy_adapter = SafeTrafficAdapter(policy_contract)
_policy_tools = {(tool.method, tool.path): tool for tool in policy_contract.tools}


def _log_upstream_event(event: str, tool_name: str, **fields: Any) -> None:
    logger.warning(
        json.dumps(
            {"event": event, "tool": tool_name, **fields},
            separators=(",", ":"),
            sort_keys=True,
        )
    )


def _upstream_error_message(response: httpx.Response) -> str | None:
    message = _safe_json(response).get("error")
    if isinstance(message, str) and message:
        return message[:_UPSTREAM_DETAIL_LIMIT]
    return None


def _client_error_content(response: httpx.Response) -> bytes:
    # Dashboard 4xx bodies say what the caller must change (missing fields,
    # bad UUIDs), so their error message is passed through. 5xx bodies can
    # leak internals and stay generic.
    if 400 <= response.status_code < 500:
        if message := _upstream_error_message(response):
            return json.dumps({"error": message}).encode()
    return b'{"error":"upstream request failed"}'


def _upstream_error_detail(response: httpx.Response) -> str:
    # Only the dashboard's own error string is recorded: sibling fields in an
    # upstream error body can carry credentials. A body we cannot read that
    # string from is described by shape alone, which still distinguishes a
    # malformed payload from an empty one.
    if message := _upstream_error_message(response):
        return message
    content_type = response.headers.get("content-type", "unknown").split(";", 1)[0]
    return f"<unparsed {content_type.strip()} body, {len(response.content)} bytes>"


async def _shape_policy_response(response: httpx.Response) -> None:
    tool = policy_adapter.tool_for_route(
        response.request.method, response.request.url.path
    )
    await response.aread()
    if response.is_success:
        try:
            shaped = policy_adapter.shape_response(
                tool.name,
                response.status_code,
                response.headers.get("content-type", ""),
                response.content,
            )
        except PolicyAdapterError as error:
            # An approved upstream success we could not shape is our defect, not
            # the caller's; the client only sees a generic tool error.
            _log_upstream_event(
                "response_shaping_error",
                tool.name,
                status=response.status_code,
                detail=str(error),
            )
            raise
        content = json.dumps(shaped).encode()
    else:
        # 5xx details never reach the client, so the operator-facing reason has
        # to be recorded here or it is lost.
        _log_upstream_event(
            "upstream_error",
            tool.name,
            status=response.status_code,
            detail=_upstream_error_detail(response),
        )
        content = _client_error_content(response)
    response._content = content
    response.headers["content-type"] = "application/json"


def _route_map(route, _default_type):
    if (route.method.lower(), route.path) in _policy_tools:
        return MCPType.TOOL
    return MCPType.EXCLUDE


def _configure_tool(route, component):
    from fastmcp.server.providers.openapi.components import OpenAPITool

    if not isinstance(component, OpenAPITool):
        return
    tool = _policy_tools[(route.method.lower(), route.path)]
    component.title = tool.title
    component.description = tool.trigger_description
    component.annotations = ToolAnnotations(**tool.annotations)
    if tool.bodiless_success:
        # BODILESS_SUCCESS_PLANS admits exactly one 202 or 204 response.
        if tool.success[0]["status"] == "202":
            meaning = "Always true: Artie accepted the request and finishes it in the background."
        else:
            meaning = (
                "Always true: the request succeeded. The API returns no other data."
            )
        component.output_schema = {
            "type": "object",
            "properties": {"success": {"const": True, "description": meaning}},
            "required": ["success"],
            "additionalProperties": False,
        }


# A second URL for the same server that shows only the read-only data catalog
# tools, so someone who wants the free catalog is not asked to weigh ninety
# pipeline and infrastructure tools first. It sits under /mcp so the OAuth
# resource, and with it the token audience the Artie API checks, is unchanged.
_CATALOG_PATH = "/mcp/catalog"
_CATALOG_TOOL_PREFIX = "data_catalog_"
_CATALOG_TITLE = "Artie Catalog"
_CATALOG_DESCRIPTION = (
    "Search Artie's free data catalog: find the right table, read its columns, "
    "owner and common joins, see what a change would break, check schema "
    "history and list columns that may hold personal data. Read-only."
)
_CATALOG_INSTRUCTIONS = """Artie Catalog is a free data catalog of the tables in the databases and warehouses connected to Artie. These tools are read-only: they read the last catalog sync and never run SQL.

- Before writing SQL or changing a table, call data_catalog_table_search, then data_catalog_table_context (columns, joins, owner) or data_catalog_table_impact (what a change breaks). Prefer certified tables.
- data_catalog_table_schema_history says when a column was added, dropped or retyped. data_catalog_pii_columns lists columns that may hold personal data; no search is needed first.
- Take connectorUUID, database, schema and table from search results. Never guess them.
- If available is false, the catalog has no finished sync yet: say so. If a database or warehouse is connected, the Catalog page at https://app.artie.com shows whether the first sync is running or failed. Otherwise link https://www.artie.com/docs/catalog/setup.
- Pipelines, Kafka and connectors are not on this URL. They are on https://mcp.artie.com/mcp."""


def _is_catalog_request() -> bool:
    try:
        path = get_http_request().url.path
    except RuntimeError:
        # No HTTP request: an in-process client, which gets every tool.
        return False
    return path.rstrip("/") == _CATALOG_PATH


class CatalogOnly(MCPMiddleware):
    """Narrows requests that arrive on _CATALOG_PATH to the catalog tools."""

    async def on_initialize(self, context, call_next):
        result = await call_next(context)
        if result is None or not _is_catalog_request():
            return result
        return result.model_copy(
            update={
                "instructions": _CATALOG_INSTRUCTIONS,
                "server_info": result.server_info.model_copy(
                    update={
                        "title": _CATALOG_TITLE,
                        "description": _CATALOG_DESCRIPTION,
                    }
                ),
            }
        )

    async def on_discover(self, context, call_next):
        # server/discover replaces initialize for clients on the newer protocol.
        result = await call_next(context)
        if not _is_catalog_request():
            return result
        if isinstance(result, dict):
            return {**result, "instructions": _CATALOG_INSTRUCTIONS}
        return result.model_copy(update={"instructions": _CATALOG_INSTRUCTIONS})

    async def on_list_tools(self, context, call_next):
        tools = await call_next(context)
        if not _is_catalog_request():
            return tools
        return [tool for tool in tools if tool.name.startswith(_CATALOG_TOOL_PREFIX)]

    async def on_call_tool(self, context, call_next):
        if _is_catalog_request() and not context.message.name.startswith(
            _CATALOG_TOOL_PREFIX
        ):
            # The same answer as for a tool that does not exist, with the way out.
            raise NotFoundError(
                f"Unknown tool: {context.message.name!r}. This URL has only the "
                "data catalog tools; the rest are on https://mcp.artie.com/mcp."
            )
        return await call_next(context)


client = httpx.AsyncClient(
    base_url=_ARTIE_API_BASE_URL,
    auth=_DeviceLinkAuth(),
    verify=_ARTIE_API_VERIFY_TLS,
    timeout=15.0,
    event_hooks={"response": [_shape_policy_response]},
)
mcp = FastMCP.from_openapi(
    openapi_spec=openapi_spec,
    client=client,
    name="Artie",
    instructions=_INSTRUCTIONS,
    version=_SERVER_CARD["version"],
    website_url=_WEBSITE_URL,
    icons=[Icon(**icon) for icon in _ICONS],
    auth=_build_auth_provider(),
    mcp_names={tool.name: tool.name for tool in policy_contract.tools},
    route_map_fn=_route_map,
    mcp_component_fn=_configure_tool,
    strict_input_validation=True,
)
# FastMCP has no title/description arguments; the low-level server sends both
# in the initialize serverInfo when set before the first request.
mcp._mcp_server.title = "Artie"
mcp._mcp_server.description = (
    "Set up and operate Artie real-time CDC pipelines that replicate databases "
    "into warehouses and lakes, and search Artie's data catalog for tables, "
    "owners, lineage and schema history."
)
mcp_metrics = OpenTelemetryMetrics.create()
atexit.register(mcp_metrics.shutdown)
mcp.add_middleware(
    MCPObservability(
        mcp_metrics,
        frozenset(tool.name for tool in policy_contract.tools),
    )
)
mcp.add_middleware(CatalogOnly())

_SERVER_CARD_BODY = json.dumps(_SERVER_CARD, separators=(",", ":"))
_SERVER_CARD_ETAG = f'"{hashlib.sha256(_SERVER_CARD_BODY.encode()).hexdigest()}"'


def _server_card_headers():
    return {
        "access-control-allow-headers": "Content-Type, If-None-Match",
        "access-control-allow-methods": "GET",
        "access-control-allow-origin": "*",
        "access-control-expose-headers": "ETag",
        "cache-control": "public, max-age=3600",
        "etag": _SERVER_CARD_ETAG,
    }


def _server_card_response(status_code=200):
    return Response(
        content=None if status_code == 304 else _SERVER_CARD_BODY,
        headers=_server_card_headers(),
        media_type=_SERVER_CARD_MEDIA_TYPE,
        status_code=status_code,
    )


if os.getenv(_DIAGNOSTIC_CLAIMS_ENABLED) == "true":

    @mcp.tool(name="AuthKit_token_diagnostics")
    def authkit_token_diagnostics() -> dict:
        """Returns a safe summary of the verified token for non-production OAuth diagnostics."""
        token = get_access_token()
        if token is None:
            raise RuntimeError("No authenticated access token is available")

        claims = {
            name: value
            for name, value in token.claims.items()
            if name in _DIAGNOSTIC_CLAIM_NAMES or name.startswith("urn:artie:")
        }
        return {
            "claims": claims,
            "client_id": token.client_id,
            "resource": token.resource,
            "scopes": token.scopes,
            "token_fingerprint": hashlib.sha256(token.token.encode()).hexdigest()[:16],
        }


def _authorization_server_metadata(authkit_domain: str) -> dict[str, Any]:
    return {
        "agent_auth": {
            "skill": "https://artie.com/auth.md",
            "register_uri": f"{authkit_domain}/oauth2/register",
            "credential_types_supported": ["access_token"],
            "identity_types_supported": ["anonymous"],
        }
    }


async def _oauth_authorization_server_metadata(request):
    authkit_domain = _build_auth_provider().authkit_domain
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(
                f"{authkit_domain}/.well-known/oauth-authorization-server"
            )
            response.raise_for_status()
            metadata = response.json()
    except (httpx.HTTPError, ValueError) as error:
        return Response(
            content=json.dumps(
                {
                    "error": "server_error",
                    "error_description": f"Failed to fetch AuthKit metadata: {error}",
                }
            ),
            media_type="application/json",
            status_code=500,
        )

    metadata.update(_authorization_server_metadata(authkit_domain))
    return Response(content=json.dumps(metadata), media_type="application/json")


@mcp.custom_route("/.well-known/oauth-authorization-server", methods=["GET"])
async def oauth_authorization_server_metadata(request):
    return await _oauth_authorization_server_metadata(request)


@mcp.custom_route("/mcp/server-card", methods=["GET"])
async def server_card(request):
    if request.headers.get("if-none-match") == _SERVER_CARD_ETAG:
        return _server_card_response(status_code=304)
    return _server_card_response()


@mcp.custom_route("/.well-known/openai-apps-challenge", methods=["GET"])
async def openai_apps_challenge(_request):
    return Response(_OPENAI_APPS_CHALLENGE_TOKEN, media_type="text/plain")


# Browsers and directory checkers that open the MCP URL get setup steps
# instead of a bare 405. No inline styles: the CSP is default-src 'self'.
_SETUP_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Artie MCP server</title>
</head>
<body>
<h1>Artie MCP server</h1>
<p>This is the Model Context Protocol endpoint for <a href="https://www.artie.com">Artie</a>.
Add it to an MCP client that supports remote Streamable HTTP servers and OAuth.
You'll be asked to sign in to Artie on first use. Don't add an API key or bearer token.</p>
<pre>https://mcp.artie.com/mcp</pre>
<h2>Claude Code</h2>
<pre>claude mcp add --transport http artie https://mcp.artie.com/mcp</pre>
<h2>Cursor, Codex, and other clients</h2>
<pre>{
  "mcpServers": {
    "artie": {
      "url": "https://mcp.artie.com/mcp"
    }
  }
}</pre>
<h2>Data catalog only</h2>
<p>To give an agent just the free, read-only data catalog tools, use this URL instead:</p>
<pre>https://mcp.artie.com/mcp/catalog</pre>
<p>Full setup guide and tool list: <a href="https://www.artie.com/docs/api/mcp">artie.com/docs/api/mcp</a></p>
</body>
</html>
"""


async def mcp_setup_page(request):
    # Stateless Streamable HTTP has no GET stream; MCP clients asking for one
    # keep getting the 405 they already handle.
    if "text/event-stream" in request.headers.get("accept", ""):
        return Response(
            "Method Not Allowed",
            status_code=405,
            headers={"allow": "POST, DELETE"},
        )
    return Response(_SETUP_PAGE, media_type="text/html")


@mcp.custom_route("/health", methods=["GET"])
async def health_check(_request):
    return Response(status_code=200)


@mcp.custom_route("/ready", methods=["GET"])
async def ready_check(_request):
    return Response(status_code=200)


# The same response headers api.artie.com sends. Strict-Transport-Security is
# already added in front of this app, so it isn't repeated here.
_SECURITY_HEADERS = (
    (b"content-security-policy", b"default-src 'self'; frame-ancestors 'none'"),
    (b"permissions-policy", b"geolocation=(), microphone=(), camera=()"),
    (b"referrer-policy", b"strict-origin-when-cross-origin"),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
)


class SecurityHeadersMiddleware:
    """Adds _SECURITY_HEADERS to every HTTP response, including errors.

    A plain ASGI middleware rather than BaseHTTPMiddleware, so streamed MCP
    responses aren't buffered. A header the route already set is kept.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                headers.extend(h for h in _SECURITY_HEADERS if h[0] not in present)
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


class _HealthCheckFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return not any(path in msg for path in ("/health", "/ready"))


def _configure_logging() -> None:
    if any(handler.name == "artie-mcp-json" for handler in logger.handlers):
        return
    handler = logging.StreamHandler()
    handler.name = "artie-mcp-json"
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


_configure_logging()
app = mcp.http_app(
    transport="streamable-http",
    stateless_http=True,
    middleware=[Middleware(SecurityHeadersMiddleware)],
)
app.router.routes = [
    Route(
        "/.well-known/oauth-authorization-server",
        oauth_authorization_server_metadata,
        methods=["GET"],
    ),
    Route("/mcp", mcp_setup_page, methods=["GET"]),
    Route(_CATALOG_PATH, mcp_setup_page, methods=["GET"]),
    *[
        route
        for route in app.routes
        if route.path != "/.well-known/oauth-authorization-server"
    ],
    # The authenticated MCP endpoint again, at the catalog path.
    *[
        Route(_CATALOG_PATH, route.endpoint, methods=sorted(route.methods))
        for route in app.routes
        if route.path == "/mcp" and "POST" in (route.methods or ())
    ],
]

if __name__ == "__main__":
    import uvicorn

    logging.getLogger("uvicorn.access").addFilter(_HealthCheckFilter())
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8000")),
        ws="none",
        timeout_graceful_shutdown=30,
    )
