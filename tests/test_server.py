import asyncio
import base64
import importlib
import json
import sys
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx


_TEST_AUTHKIT_ENV = {
    "WORKOS_AUTHKIT_DOMAIN": "https://example.authkit.app",
    "MCP_PUBLIC_BASE_URL": "https://mcp.example.test",
}


class TestServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._auth_env = patch.dict("os.environ", _TEST_AUTHKIT_ENV)
        cls._auth_env.start()
        cls._previous_server = sys.modules.pop("server", None)
        cls.server = importlib.import_module("server")
        cls.tools = asyncio.run(cls.server.mcp.list_tools())

    @classmethod
    def tearDownClass(cls):
        sys.modules.pop("server", None)
        cls._auth_env.stop()
        if cls._previous_server is not None:
            sys.modules["server"] = cls._previous_server

    def test_responses_carry_security_headers(self):
        app = self.server.app

        async def get(path):
            transport = httpx.ASGITransport(app=app)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://test"
                ) as client:
                    return await client.get(path)

        # A normal route, the MCP setup page and the router's 404.
        for path, status in (("/health", 200), ("/mcp", 200), ("/no-such-path", 404)):
            with self.subTest(path=path):
                response = asyncio.run(get(path))
                self.assertEqual(status, response.status_code)
                for name, value in self.server._SECURITY_HEADERS:
                    self.assertEqual(value.decode(), response.headers[name.decode()])

    def test_get_mcp_serves_setup_page_but_not_an_event_stream(self):
        app = self.server.app

        async def get(accept):
            transport = httpx.ASGITransport(app=app)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://test"
                ) as client:
                    if accept is None:
                        return await client.post("/mcp", json={})
                    return await client.get("/mcp", headers={"accept": accept})

        page = asyncio.run(get("text/html"))
        self.assertEqual(200, page.status_code)
        self.assertTrue(page.headers["content-type"].startswith("text/html"))
        self.assertIn("https://mcp.artie.com/mcp", page.text)

        stream = asyncio.run(get("text/event-stream"))
        self.assertEqual(405, stream.status_code)
        self.assertEqual("POST, DELETE", stream.headers["allow"])

        # POST still reaches the authenticated MCP endpoint.
        self.assertEqual(401, asyncio.run(get(None)).status_code)

    def test_server_publishes_exactly_the_policy_tools(self):
        names = [tool.name for tool in self.tools]
        self.assertEqual(
            {tool.name for tool in self.server.policy_contract.tools},
            set(names),
        )
        self.assertIn("unsaved_connector_ping", names)
        self.assertIn("connector_create", names)
        self.assertIn("connector_detail", names)
        self.assertIn("pipeline_detail", names)
        self.assertIn("source_reader_detail", names)
        self.assertIn("source_reader_update", names)
        self.assertNotIn("Ping_a_connector", names)

    def test_generated_tools_use_policy_metadata(self):
        contracts = {tool.name: tool for tool in self.server.policy_contract.tools}
        for tool in self.tools:
            with self.subTest(tool=tool.name):
                contract = contracts[tool.name]
                self.assertEqual(contract.title, tool.title)
                self.assertEqual(contract.trigger_description, tool.description)
                self.assertEqual(
                    contract.annotations,
                    tool.annotations.model_dump(by_alias=True, exclude_none=True),
                )

    def test_initialize_sends_server_title_and_description(self):
        from fastmcp import Client

        async def server_info():
            async with Client(self.server.mcp, mode="legacy") as client:
                return client.initialize_result.server_info

        info = asyncio.run(server_info())
        self.assertEqual("Artie", info.title)
        self.assertEqual(
            "Set up and operate Artie real-time CDC pipelines that replicate "
            "databases into warehouses and lakes.",
            info.description,
        )

    def test_bodiless_policy_tools_publish_a_success_schema(self):
        tools = {tool.name: tool for tool in self.tools}
        for contract in self.server.policy_contract.tools:
            if contract.bodiless_success:
                with self.subTest(tool=contract.name):
                    schema = tools[contract.name].output_schema
                    success = schema["properties"]["success"]
                    self.assertEqual(True, success["const"])
                    expected = (
                        "in the background"
                        if contract.success[0]["status"] == "202"
                        else "the request succeeded"
                    )
                    self.assertIn(expected, success["description"])
                    self.assertEqual(["success"], schema["required"])
                    self.assertFalse(schema["additionalProperties"])

    def test_failed_upstream_response_is_replaced_before_fastmcp_formats_it(self):
        response = httpx.Response(
            500,
            content=b'{"sharedConfig":{"password":"secret"}}',
            headers={"content-type": "application/json"},
            request=httpx.Request("GET", "https://api.artie.com/column-hashing-salts"),
        )

        asyncio.run(self.server._shape_policy_response(response))

        self.assertEqual({"error": "upstream request failed"}, response.json())

    def test_upstream_client_error_message_is_passed_through(self):
        response = httpx.Response(
            400,
            content=b'{"error":"host is required","detail":{"password":"secret"}}',
            headers={"content-type": "application/json"},
            request=httpx.Request("POST", "https://api.artie.com/ssh-tunnels"),
        )

        asyncio.run(self.server._shape_policy_response(response))

        self.assertEqual({"error": "host is required"}, response.json())

    def test_upstream_error_log_records_the_message_without_sibling_fields(self):
        response = httpx.Response(
            400,
            content=b'{"error":"host is required","detail":{"password":"secret"}}',
            headers={"content-type": "application/json"},
            request=httpx.Request("POST", "https://api.artie.com/ssh-tunnels"),
        )

        with self.assertLogs(self.server.logger, level="WARNING") as logs:
            asyncio.run(self.server._shape_policy_response(response))

        record = json.loads(logs.records[0].getMessage())
        self.assertEqual("upstream_error", record["event"])
        self.assertEqual(400, record["status"])
        self.assertEqual("host is required", record["detail"])
        self.assertNotIn("secret", logs.output[0])

    def test_upstream_error_log_describes_an_unreadable_body_by_shape(self):
        response = httpx.Response(
            500,
            content=b"<html>secret internals</html>",
            headers={"content-type": "text/html; charset=utf-8"},
            request=httpx.Request("GET", "https://api.artie.com/column-hashing-salts"),
        )

        with self.assertLogs(self.server.logger, level="WARNING") as logs:
            asyncio.run(self.server._shape_policy_response(response))

        record = json.loads(logs.records[0].getMessage())
        self.assertEqual("<unparsed text/html body, 29 bytes>", record["detail"])
        self.assertNotIn("secret", logs.output[0])

    def test_upstream_client_error_without_a_message_stays_generic(self):
        response = httpx.Response(
            400,
            content=b"<html>bad request</html>",
            headers={"content-type": "text/html"},
            request=httpx.Request("POST", "https://api.artie.com/ssh-tunnels"),
        )

        asyncio.run(self.server._shape_policy_response(response))

        self.assertEqual({"error": "upstream request failed"}, response.json())

    def test_server_configures_json_observability_logging(self):
        self.assertTrue(self.server.logger.isEnabledFor(20))
        self.assertFalse(self.server.logger.propagate)
        self.assertTrue(
            any(
                handler.name == "artie-mcp-json"
                and handler.formatter._fmt == "%(message)s"
                for handler in self.server.logger.handlers
            )
        )

    def test_server_card_describes_the_authenticated_streamable_http_endpoint(self):
        response = self.server._server_card_response()
        card = json.loads(response.body)

        self.assertEqual(200, response.status_code)
        self.assertEqual(
            "application/mcp-server-card+json", response.headers["content-type"]
        )
        self.assertEqual("*", response.headers["access-control-allow-origin"])
        self.assertEqual("com.artie/mcp", card["name"])
        self.assertEqual(
            self.server.policy_release_tag.removeprefix("v"), card["version"]
        )
        # OAuth clients discover AuthKit; the card must not require a bearer header.
        remote = card["remotes"][0]
        self.assertEqual("https://mcp.artie.com/mcp", remote["url"])
        self.assertNotIn("headers", remote)
        self.assertIn("OAuth", card["description"])

    def test_initialize_advertises_server_metadata_and_instructions(self):
        from fastmcp import Client

        async def initialize():
            async with Client(self.server.mcp, mode="legacy") as client:
                return client.initialize_result

        result = asyncio.run(initialize())
        info = result.server_info
        self.assertEqual("Artie", info.name)
        self.assertEqual(self.server.policy_release_tag.removeprefix("v"), info.version)
        self.assertEqual("https://www.artie.com/docs/api/mcp", info.website_url)
        self.assertEqual("image/svg+xml", info.icons[0].mime_type)
        self.assertIn("pipeline_create_from_source", result.instructions)
        # Claude Code truncates server instructions past 2 KB.
        self.assertLess(len(result.instructions.encode()), 2048)

    def test_agent_auth_metadata_describes_supported_registration(self):
        self.assertEqual(
            {
                "agent_auth": {
                    "skill": "https://artie.com/auth.md",
                    "register_uri": "https://example.authkit.app/oauth2/register",
                    "credential_types_supported": ["access_token"],
                    "identity_types_supported": ["anonymous"],
                }
            },
            self.server._authorization_server_metadata("https://example.authkit.app"),
        )

    def test_authorization_server_metadata_route_overrides_fastmcp_metadata_route(self):
        metadata_routes = [
            route
            for route in self.server.app.routes
            if route.path == "/.well-known/oauth-authorization-server"
        ]

        self.assertEqual(1, len(metadata_routes))
        self.assertIs(
            self.server.oauth_authorization_server_metadata,
            metadata_routes[0].endpoint,
        )

    def test_authorization_server_metadata_preserves_upstream_oauth_fields(self):
        async def get_metadata():
            upstream = httpx.Response(
                200,
                json={
                    "issuer": "https://example.authkit.app",
                    "token_endpoint": "https://example.authkit.app/oauth2/token",
                },
                request=httpx.Request(
                    "GET",
                    "https://example.authkit.app/.well-known/oauth-authorization-server",
                ),
            )
            with patch.object(
                httpx.AsyncClient, "get", new=AsyncMock(return_value=upstream)
            ):
                return await self.server._oauth_authorization_server_metadata(None)

        response = asyncio.run(get_metadata())

        self.assertEqual(200, response.status_code)
        self.assertEqual("application/json", response.headers["content-type"])
        self.assertEqual(
            "https://example.authkit.app",
            json.loads(response.body)["issuer"],
        )
        self.assertEqual(
            "https://example.authkit.app/oauth2/register",
            json.loads(response.body)["agent_auth"]["register_uri"],
        )

    def test_openai_domain_challenge_is_public_and_exact(self):
        async def get_challenge():
            transport = httpx.ASGITransport(app=self.server.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                return await client.get("/.well-known/openai-apps-challenge")

        response = asyncio.run(get_challenge())

        self.assertEqual(200, response.status_code)
        self.assertEqual("text/plain; charset=utf-8", response.headers["content-type"])
        self.assertEqual(self.server._OPENAI_APPS_CHALLENGE_TOKEN, response.text)

    def test_authkit_provider_requires_both_settings(self):
        cases = [
            {"WORKOS_AUTHKIT_DOMAIN": "https://example.authkit.app"},
            {"MCP_PUBLIC_BASE_URL": "https://example.ngrok.app"},
            {},
        ]
        for environ in cases:
            with self.subTest(environ=environ):
                with patch.dict("os.environ", environ, clear=True):
                    with self.assertRaisesRegex(RuntimeError, "must be set together"):
                        self.server._build_auth_provider()

    def test_authkit_provider_uses_public_mcp_resource_url(self):
        with patch.dict(
            "os.environ",
            {
                "WORKOS_AUTHKIT_DOMAIN": "https://example.authkit.app",
                "MCP_PUBLIC_BASE_URL": "https://example.ngrok.app/",
            },
            clear=True,
        ):
            provider = self.server._build_auth_provider()

        self.assertIsInstance(provider, self.server.AuthKitProvider)
        self.assertEqual("https://example.authkit.app", provider.authkit_domain)
        self.assertEqual(
            "https://example.ngrok.app", str(provider.base_url).rstrip("/")
        )
        provider.set_mcp_path("/mcp")
        self.assertEqual(
            "https://example.ngrok.app/mcp", str(provider._resource_url).rstrip("/")
        )
        self.assertEqual("Artie MCP", provider.resource_name)

    def test_is_jwt_detects_three_segment_tokens(self):
        self.assertTrue(self.server._is_jwt("aaa.bbb.ccc"))
        self.assertFalse(self.server._is_jwt("artie-api-key"))
        self.assertFalse(self.server._is_jwt("aaa.bbb"))
        self.assertFalse(self.server._is_jwt("aaa..ccc"))
        self.assertFalse(self.server._is_jwt(""))

    def test_device_link_auth_rejects_opaque_api_keys(self):
        auth = self.server._DeviceLinkAuth()
        request = httpx.Request("GET", "https://api.artie.com/pipelines")

        with (
            patch.object(auth, "_credential") as credential,
            patch.object(self.server, "get_access_token", return_value=None),
            patch.object(
                self.server,
                "get_http_headers",
                return_value={"authorization": "Bearer artie-api-key"},
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "OAuth access token required"):
                asyncio.run(_collect_auth_requests(auth, request))

        credential.assert_not_called()
        self.assertNotIn("Authorization", request.headers)

    def test_device_link_auth_prefers_access_token_over_headers(self):
        auth = self.server._DeviceLinkAuth()
        request = httpx.Request("GET", "https://api.artie.com/pipelines")
        access = unittest.mock.Mock(token="aaa.bbb.ccc")

        async def credential(token: str) -> str:
            self.assertEqual("aaa.bbb.ccc", token)
            return "linked-artie-token"

        with (
            patch.object(
                auth, "_credential", side_effect=credential
            ) as credential_mock,
            patch.object(self.server, "get_access_token", return_value=access),
            patch.object(
                self.server,
                "get_http_headers",
                return_value={"authorization": "Bearer ignored-header"},
            ),
        ):
            requests = asyncio.run(_collect_auth_requests(auth, request))

        credential_mock.assert_awaited_once_with("aaa.bbb.ccc")
        self.assertEqual(
            "Bearer linked-artie-token", requests[0].headers["Authorization"]
        )

    def test_device_link_auth_resolves_jwt_via_device_link(self):
        auth = self.server._DeviceLinkAuth()
        request = httpx.Request("GET", "https://api.artie.com/pipelines")
        jwt = "aaa.bbb.ccc"

        async def credential(_token: str) -> str:
            return "linked-artie-token"

        with (
            patch.object(
                auth, "_credential", side_effect=credential
            ) as credential_mock,
            patch.object(self.server, "get_access_token", return_value=None),
            patch.object(
                self.server,
                "get_http_headers",
                return_value={"authorization": f"Bearer {jwt}"},
            ),
        ):
            requests = asyncio.run(_collect_auth_requests(auth, request))

        credential_mock.assert_awaited_once_with(jwt)
        self.assertEqual(
            "Bearer linked-artie-token", requests[0].headers["Authorization"]
        )

    def test_credential_asks_to_reconnect_when_no_grant(self):
        auth = self.server._DeviceLinkAuth()

        async def exchange(_token: str):
            return "error", {"error": "authorization_required"}

        with patch.object(auth, "_exchange", side_effect=exchange):
            with self.assertRaises(RuntimeError) as ctx:
                asyncio.run(auth._credential(_encode_jwt({"sub": "acct-123"})))

        self.assertIn("Re-authenticate", str(ctx.exception))

    def test_credential_passes_through_denials_it_cannot_fix(self):
        auth = self.server._DeviceLinkAuth()

        async def exchange(_token: str):
            return "error", {
                "error": "invalid_client",
                "error_description": "the MCP client must register via CIMD or DCR",
            }

        with patch.object(auth, "_exchange", side_effect=exchange):
            with self.assertRaises(RuntimeError) as ctx:
                asyncio.run(auth._credential(_encode_jwt({"sub": "acct-123"})))

        self.assertIn("must register via CIMD or DCR", str(ctx.exception))
        self.assertNotIn("Re-authenticate", str(ctx.exception))

    def test_credential_asks_to_reauthenticate_on_access_denied(self):
        auth = self.server._DeviceLinkAuth()

        async def exchange(_token: str):
            return "error", {
                "error": "access_denied",
                "error_description": "account is not a member of the granted company",
            }

        with patch.object(auth, "_exchange", side_effect=exchange):
            with self.assertRaises(RuntimeError) as ctx:
                asyncio.run(auth._credential(_encode_jwt({"sub": "acct-123"})))

        self.assertIn("not a member of the granted company", str(ctx.exception))
        self.assertIn("Re-authenticate", str(ctx.exception))

    def test_credential_asks_to_reconnect_on_invalid_token(self):
        auth = self.server._DeviceLinkAuth()

        async def exchange(_token: str):
            return "error", {
                "error": "invalid_token",
                "error_description": "subject token verification failed",
            }

        with (
            patch.object(auth, "_exchange", side_effect=exchange),
            self.assertLogs(self.server.logger, level="WARNING") as logs,
        ):
            with self.assertRaises(RuntimeError) as ctx:
                asyncio.run(auth._credential(_encode_jwt({"sub": "acct-123"})))

        self.assertIn("subject token verification failed", logs.output[0])
        self.assertIn("subject token verification failed", str(ctx.exception))
        self.assertIn("Re-authenticate", str(ctx.exception))

    def test_credential_ignores_a_non_string_error(self):
        auth = self.server._DeviceLinkAuth()

        async def exchange(_token: str):
            return "error", {"error": {"code": 1}, "error_description": "bad gateway"}

        with patch.object(auth, "_exchange", side_effect=exchange):
            with self.assertRaises(RuntimeError) as ctx:
                asyncio.run(auth._credential(_encode_jwt({"sub": "acct-123"})))

        self.assertEqual(
            "Artie token exchange failed: bad gateway.", str(ctx.exception)
        )

    def test_exchange_asks_to_reconnect_without_an_error_description(self):
        auth = self.server._DeviceLinkAuth()

        async def post(*_args, **_kwargs):
            return httpx.Response(400, json={"error": "authorization_required"})

        with patch.object(auth._client, "post", side_effect=post):
            with self.assertRaises(RuntimeError) as ctx:
                asyncio.run(auth._credential(_encode_jwt({"sub": "acct-123"})))

        self.assertIn("Re-authenticate", str(ctx.exception))

    def test_exchange_reports_status_for_a_non_json_error(self):
        # A proxy's HTML 502 (or a 404 from a wrong URL) parses to {}.
        auth = self.server._DeviceLinkAuth()

        async def post(*_args, **_kwargs):
            return httpx.Response(502, text="<html>Bad Gateway</html>")

        with (
            patch.object(auth._client, "post", side_effect=post),
            self.assertLogs(self.server.logger, level="WARNING") as logs,
        ):
            with self.assertRaises(RuntimeError) as ctx:
                asyncio.run(auth._exchange(_encode_jwt({"sub": "acct-123"})))

        self.assertIn("HTTP 502", str(ctx.exception))
        self.assertIn("502", logs.output[0])

    def test_exchange_keeps_the_support_reference_from_server_errors(self):
        auth = self.server._DeviceLinkAuth()

        async def post(*_args, **_kwargs):
            return httpx.Response(
                500, json={"error": "Something went wrong; reference abc123."}
            )

        with (
            patch.object(auth._client, "post", side_effect=post),
            self.assertLogs(self.server.logger, level="WARNING"),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                asyncio.run(auth._exchange(_encode_jwt({"sub": "acct-123"})))

        self.assertIn("HTTP 500", str(ctx.exception))
        self.assertIn("reference abc123", str(ctx.exception))

    def test_credential_exchanges_approved_grant(self):
        auth = self.server._DeviceLinkAuth()
        token = _encode_jwt({"sub": "acct-123"})

        async def exchange(_token: str):
            return "ok", {"access_token": "amcp_credential", "expires_in": 600}

        with patch.object(auth, "_exchange", side_effect=exchange) as exchange_mock:
            credential = asyncio.run(auth._credential(token))
            # A cached credential is reused without exchanging again.
            self.assertEqual("amcp_credential", asyncio.run(auth._credential(token)))

        self.assertEqual("amcp_credential", credential)
        exchange_mock.assert_awaited_once()

    def test_credential_reports_pending_with_user_code_from_response(self):
        auth = self.server._DeviceLinkAuth()
        token = _encode_jwt({"sub": "acct-123"})

        async def exchange(_token: str):
            return "pending", {
                "error": "authorization_pending",
                "user_code": "K7QM-3PXR",
                "verification_uri": "https://dash.artie.com/mcp/link",
            }

        # The user_code comes from the exchange response.
        with patch.object(auth, "_exchange", side_effect=exchange):
            with self.assertRaises(RuntimeError) as ctx:
                asyncio.run(auth._credential(token))

        self.assertIn("K7QM-3PXR", str(ctx.exception))
        self.assertIn("https://dash.artie.com/mcp/link", str(ctx.exception))

    def test_exchange_returns_slow_down_status(self):
        auth = self.server._DeviceLinkAuth()
        response = httpx.Response(
            400,
            json={"error": "slow_down"},
            request=httpx.Request("POST", self.server._ARTIE_TOKEN_EXCHANGE_URL),
        )

        async def post(*_args, **_kwargs):
            return response

        with patch.object(auth._client, "post", side_effect=post):
            status, payload = asyncio.run(
                auth._exchange(_encode_jwt({"sub": "acct-123"}))
            )

        self.assertEqual("slow_down", status)
        self.assertEqual({"error": "slow_down"}, payload)

    def test_credential_retries_slow_down_then_succeeds(self):
        auth = self.server._DeviceLinkAuth()
        token = _encode_jwt({"sub": "acct-123"})
        exchanges = [
            ("slow_down", {"error": "slow_down"}),
            ("ok", {"access_token": "amcp_credential", "expires_in": 600}),
        ]

        async def exchange(_token: str):
            return exchanges.pop(0)

        with (
            patch.object(auth, "_exchange", side_effect=exchange) as exchange_mock,
            patch.object(
                self.server.asyncio, "sleep", new_callable=AsyncMock
            ) as sleep_mock,
        ):
            credential = asyncio.run(auth._credential(token))

        self.assertEqual("amcp_credential", credential)
        self.assertEqual(2, exchange_mock.await_count)
        sleep_mock.assert_awaited_once_with(self.server._SLOW_DOWN_SECONDS)

    def test_credential_slow_down_gives_up_after_max_attempts(self):
        auth = self.server._DeviceLinkAuth()
        token = _encode_jwt({"sub": "acct-123"})

        async def exchange(_token: str):
            return "slow_down", {"error": "slow_down"}

        with (
            patch.object(auth, "_exchange", side_effect=exchange) as exchange_mock,
            patch.object(self.server.asyncio, "sleep", new_callable=AsyncMock),
        ):
            with self.assertRaisesRegex(RuntimeError, "rate-limited"):
                asyncio.run(auth._credential(token))

        self.assertEqual(self.server._SLOW_DOWN_MAX_ATTEMPTS, exchange_mock.await_count)

    def test_token_key_hashes_full_bearer(self):
        token_a = _encode_jwt(
            {"sub": "acct-123", "sid": "sess-A", "client_id": "claude"}
        )
        token_b = _encode_jwt(
            {"sub": "acct-123", "sid": "sess-A", "client_id": "codex"}
        )
        # Same user+session, different client → different keys.
        self.assertNotEqual(
            self.server._token_key(token_a), self.server._token_key(token_b)
        )
        self.assertEqual(
            self.server._token_key(token_a), self.server._token_key(token_a)
        )
        self.assertEqual(64, len(self.server._token_key(token_a)))

    def test_credential_does_not_share_cache_across_clients(self):
        auth = self.server._DeviceLinkAuth()
        claude = _encode_jwt(
            {"sub": "acct-123", "sid": "sess-A", "client_id": "claude"}
        )
        codex = _encode_jwt({"sub": "acct-123", "sid": "sess-A", "client_id": "codex"})
        auth._credentials[self.server._token_key(claude)] = (
            "amcp_claude",
            time.monotonic() + 600,
        )

        async def exchange(_token: str):
            return "ok", {"access_token": "amcp_codex", "expires_in": 600}

        with patch.object(auth, "_exchange", side_effect=exchange) as exchange_mock:
            self.assertEqual("amcp_claude", asyncio.run(auth._credential(claude)))
            self.assertEqual("amcp_codex", asyncio.run(auth._credential(codex)))

        exchange_mock.assert_awaited_once_with(codex)


async def _collect_auth_requests(auth, request):
    return [req async for req in auth.async_auth_flow(request)]


def _encode_jwt(claims: dict) -> str:
    """Build a JWT-shaped token whose payload segment carries the given claims."""
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=")
    return f"aaa.{payload.decode()}.ccc"


if __name__ == "__main__":
    unittest.main()
