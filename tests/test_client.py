"""MCP contract and defensive transport checks; every response is synthetic."""

from __future__ import annotations

from email.message import Message
import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch
from hermes_cli.plugin_provider_requests import ProviderNotSignedIn
from urllib.error import HTTPError, URLError
from urllib.request import Request


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("penny_client_test_module", ROOT / "penny_client.py")
client_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client_module)


class Response:
    def __init__(self, payload, content_type="application/json", session=None):
        self.raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.headers = Message()
        self.headers["Content-Type"] = content_type
        if session:
            self.headers["Mcp-Session-Id"] = session
        self.body = self.raw
        self.status = 200


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.request = MagicMock()
        self.client = client_module.PennyClient(self.request)

    def rpc_response(self, result, request_id=1):
        return Response({"jsonrpc": "2.0", "id": request_id, "result": result})

    def prime(self, result=None):
        self.client._initialized = True
        self.request.return_value = self.rpc_response(result or {"structuredContent": {"value": {"ok": True}}})

    def test_handshake_notification_and_call_use_fixed_origin_and_session(self):
        responses = [self.rpc_response({"protocolVersion": "2025-03-26"}), Response(b"", session="synthetic-session"), self.rpc_response({"structuredContent": {"value": {"ok": True}}}, 2)]
        self.request.side_effect = responses
        self.assertEqual(self.client.call("penny_read", {"target": "profile"}), {"ok": True})
        calls = self.request.call_args_list
        payloads = [call.kwargs["json"] for call in calls]
        self.assertEqual([payload["method"] for payload in payloads], ["initialize", "notifications/initialized", "tools/call"])
        self.assertNotIn("id", payloads[1])
        self.assertEqual(payloads[2]["params"], {"name": "penny_read", "arguments": {"target": "profile"}})
        for call in calls:
            self.assertEqual(call.args, ("POST", "https://app.mypenny.ai/mcp"))
            headers = call.kwargs["headers"]
            self.assertEqual(headers["Content-Type"], "application/json")
            self.assertEqual(headers["Accept"], "application/json, text/event-stream")
            self.assertEqual(headers["MCP-Protocol-Version"], "2025-03-26")
            self.assertEqual(headers["User-Agent"], "penny-hermes/0.2.0")
            self.assertEqual(call.kwargs["timeout"], 8)
        self.assertEqual(calls[2].kwargs["headers"]["Mcp-Session-Id"], "synthetic-session")

    def test_second_call_reuses_initialization(self):
        self.request.side_effect = [self.rpc_response({"protocolVersion": "2025-03-26"}), Response(b""), self.rpc_response({"structuredContent": {"value": 1}}, 2), self.rpc_response({"structuredContent": {"value": 2}}, 3)]
        self.assertEqual(self.client.call("first", {}), 1)
        self.assertEqual(self.client.call("second", {}), 2)
        self.assertEqual(self.request.call_count, 4)

    def test_sse_ignores_notifications_and_matches_request_id(self):
        self.client._initialized = True
        raw = b': keepalive\n\nevent: message\ndata: {"jsonrpc":"2.0","method":"notice"}\n\ndata: {"jsonrpc":"2.0",\ndata: "id":1,"result":{"content":[{"type":"text","text":"{\\"ok\\":true}"}]}}\n\n'
        self.request.return_value = Response(raw, "text/event-stream; charset=utf-8")
        self.assertEqual(self.client.call("penny_read", {}), {"ok": True})

    def test_structured_result_precedes_json_text_fallback(self):
        result = {"structuredContent": {"value": ["synthetic structured result"]}, "content": [{"type": "text", "text": '["synthetic text result"]'}]}
        self.assertEqual(client_module.unpack_result(result), ["synthetic structured result"])
        self.assertEqual(client_module.unpack_result({"content": [{"type": "image"}, {"type": "text", "text": "Not JSON"}, {"type": "text", "text": '{"ok":true}'}]}), {"ok": True})

    def test_unsupported_protocol_and_malformed_handshake_fail_cleanly(self):
        for result in ({"protocolVersion": "unsupported"}, None, [], "bad shape"):
            with self.subTest(result=result):
                self.client = client_module.PennyClient(self.request)
                self.request.return_value = self.rpc_response(result)
                with self.assertRaises(client_module.PennyError):
                    self.client.call("penny_read", {})

    def test_malformed_envelopes_are_safe_errors(self):
        for payload in (b"not json", b"\xff", {"jsonrpc": "2.0", "id": 999, "result": {}}, {"id": 1, "result": {}}, {"jsonrpc": "2.0", "id": 1}, [], None):
            with self.subTest(payload=payload):
                self.client = client_module.PennyClient(self.request)
                self.client._initialized = True
                self.request.return_value = Response(payload)
                with self.assertRaises(client_module.PennyError):
                    self.client.call("penny_read", {})

    def test_malformed_tool_content_is_safe_error(self):
        for result in ({"content": [None]}, {"content": ["bad shape"]}, {"content": "bad shape"}, {"content": []}, {"isError": True, "content": [{"text": "Synthetic private failure"}]}):
            with self.subTest(result=result):
                with self.assertRaises(client_module.PennyError):
                    client_module.unpack_result(result)

    def test_response_size_is_bounded(self):
        self.client._initialized = True
        response = Response(b"x" * (client_module.MAX_RESPONSE_BYTES + 2))
        self.request.return_value = response
        with self.assertRaisesRegex(client_module.PennyError, "more data"):
            self.client.call("penny_read", {})

    def test_http_and_network_errors_do_not_expose_server_body_or_credentials(self):
        sentinel = "Synthetic private content and synthetic credential"
        for error in (HTTPError("https://app.mypenny.ai/mcp", 401, sentinel, {}, io.BytesIO(sentinel.encode())), HTTPError("https://app.mypenny.ai/mcp", 500, sentinel, {}, io.BytesIO(sentinel.encode())), URLError(sentinel), TimeoutError(sentinel), OSError(sentinel)):
            with self.subTest(error=type(error).__name__):
                if isinstance(error, HTTPError):
                    self.addCleanup(error.close)
                self.client._initialized = True
                self.request.side_effect = error
                with self.assertRaises(client_module.PennyError) as caught:
                    self.client.call("penny_read", {})
                self.assertNotIn(sentinel, str(caught.exception))

    def test_json_rpc_error_body_is_not_exposed(self):
        self.client._initialized = True
        self.request.return_value = Response({"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": "Synthetic private failure"}})
        with self.assertRaises(client_module.PennyError) as caught:
            self.client.call("penny_read", {})
        self.assertNotIn("Synthetic private failure", str(caught.exception))

    def test_redirects_and_unauthorized_are_safe(self):
        self.client._initialized = True
        for status in (300, 302, 307, 399, 401, 403, 500):
            response = Response(b"synthetic")
            response.status = status
            self.request.return_value = response
            with self.assertRaises(client_module.PennyError) as caught:
                self.client.call("penny_read", {})
            message = str(caught.exception)
            self.assertNotIn("synthetic", message)
            self.assertNotIn("token", message.lower())
            if status == 401:
                self.assertIn("hermes auth add penny:mypenny", message)

    def test_not_signed_in_propagates_unchanged(self):
        error = ProviderNotSignedIn("not signed in")
        self.request.side_effect = error
        with self.assertRaises(ProviderNotSignedIn) as caught:
            self.client.call("penny_read", {})
        self.assertIs(caught.exception, error)

    def test_rejected_or_missing_sign_in_starts_a_new_mcp_session(self):
        # A session opened under one sign-in must not be reused after the sign-in changes.
        for failure in ("401", "403", "not_signed_in"):
            with self.subTest(failure=failure):
                self.request.reset_mock()
                self.client = client_module.PennyClient(self.request)
                rejected = Response(b"synthetic")
                rejected.status = 401 if failure == "401" else 403
                fail = ProviderNotSignedIn("not signed in") if failure == "not_signed_in" else rejected
                self.request.side_effect = [
                    self.rpc_response({"protocolVersion": "2025-03-26"}), Response(b"", session="old-session"),
                    self.rpc_response({"structuredContent": {"value": 1}}, 2), fail,
                    self.rpc_response({"protocolVersion": "2025-03-26"}, 4), Response(b"", session="new-session"),
                    self.rpc_response({"structuredContent": {"value": 2}}, 5),
                ]
                self.assertEqual(self.client.call("first", {}), 1)
                with self.assertRaises((client_module.PennyError, ProviderNotSignedIn)):
                    self.client.call("second", {})
                self.assertEqual(self.client.call("third", {}), 2)
                calls = self.request.call_args_list
                self.assertEqual(calls[4].kwargs["json"]["method"], "initialize")
                self.assertNotIn("Mcp-Session-Id", calls[4].kwargs["headers"])
                self.assertEqual(calls[6].kwargs["headers"]["Mcp-Session-Id"], "new-session")

    def test_source_does_not_handle_credentials(self):
        source = (ROOT / "penny_client.py").read_text()
        for forbidden in ("Authorization", "Bearer"):
            self.assertNotIn(forbidden, source)

    def test_default_request_delegates_to_hermes(self):
        with patch("hermes_cli.plugin_provider_requests.credentialed_provider_request") as request:
            request.return_value = Response({"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"value": 1}}})
            client = client_module.PennyClient()
            client._initialized = True
            self.assertEqual(client.call("penny_read", {}), 1)
            self.assertEqual(request.call_args.args, ("mypenny", "POST", client_module.MCP_URL))

    def test_lowercase_headers_preserve_session_and_sse(self):
        self.client._initialized = True
        response = Response(b'data: {"jsonrpc":"2.0","id":1,"result":{"structuredContent":{"value":1}}}\n\n')
        response.headers = {"content-type": "text/event-stream", "mcp-session-id": "session"}
        self.request.return_value = response
        self.assertEqual(self.client.call("penny_read", {}), 1)
        self.assertEqual(self.client._session, "session")

    def test_ingest_returns_status_headers_and_optional_json(self):
        for status, raw, expected in ((200, b'{"ok":true}', {"ok": True}), (204, b'', None), (429, b'not json', None), (413, b'', None)):
            response = Response(raw)
            response.status = status
            response.headers = {"retry-after": "10"}
            self.request.return_value = response
            self.assertEqual(self.client.ingest({"messages": []}), (status, response.headers, expected))
            self.assertEqual(self.request.call_args.args, ("POST", "https://engine.mypenny.ai/api/ingestTranscript"))
        self.request.return_value = Response(b'x' * (client_module.MAX_RESPONSE_BYTES + 1))
        with self.assertRaises(client_module.PennyError):
            self.client.ingest({})


if __name__ == "__main__":
    unittest.main()
