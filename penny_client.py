"""Bounded, credential-redacting MCP transport for Penny's public endpoint."""

from __future__ import annotations

import json
import threading
from urllib.error import URLError

from hermes_cli.plugin_provider_requests import ProviderNotSignedIn

MCP_URL = "https://app.mypenny.ai/mcp"
INGEST_URL = "https://engine.mypenny.ai/api/ingestTranscript"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class PennyError(RuntimeError):
    """Safe to display: never carries a token, server body, or memory content."""


def _default_request(method, url, *, json, headers, timeout):
    from hermes_cli.plugin_provider_requests import credentialed_provider_request
    return credentialed_provider_request("mypenny", method, url, json=json, headers=headers, timeout=timeout)


def unpack_result(result):
    """Prefer the structured result, otherwise parse the first JSON text block."""
    if not isinstance(result, dict) or result.get("isError"):
        raise PennyError("Penny rejected the memory request.")
    if "structuredContent" in result:
        value = result["structuredContent"]
        return value.get("value", value) if isinstance(value, dict) else value
    blocks = result.get("content", [])
    if not isinstance(blocks, list):
        raise PennyError("Penny returned an unsupported memory response.")
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            try:
                return json.loads(block.get("text", ""))
            except (ValueError, TypeError):
                continue
    raise PennyError("Penny returned an unsupported memory response.")


class PennyClient:
    def __init__(self, request=_default_request, *, mcp_url=MCP_URL, timeout=8):
        self._request = request
        self._mcp_url = mcp_url
        self._timeout = timeout
        self._lock = threading.Lock()
        self._next_id = 0
        self._initialized = False
        self._session = None

    def reset_session(self):
        """Forget the MCP session so the next call starts a new one under the current sign-in."""
        self._session = None
        self._initialized = False

    def _post(self, url, payload, headers):
        try:
            response = self._request("POST", url, json=payload, headers=headers, timeout=self._timeout)
        except ProviderNotSignedIn:
            self.reset_session()
            raise
        except (URLError, OSError, TimeoutError):
            raise PennyError("Penny could not be reached. Retry when connected.") from None
        except Exception:
            raise PennyError("Penny request failed. Retry when connected.") from None
        if 300 <= response.status < 400:
            raise PennyError("Penny redirected the request")
        if response.status in (401, 403):
            self.reset_session()
            raise PennyError("Penny authorization failed. Run: hermes auth add penny:mypenny")
        if len(response.body) > MAX_RESPONSE_BYTES:
            raise PennyError("Penny returned more data than this plugin can accept.")
        return response

    def ingest(self, payload):
        response = self._post(INGEST_URL, payload, {
            "Content-Type": "application/json", "Accept": "application/json",
            "User-Agent": "penny-hermes/0.2.0",
        })
        try:
            body = json.loads(response.body)
        except (ValueError, TypeError, UnicodeError):
            body = None
        return response.status, response.headers, body

    def _rpc(self, method, params, *, notification=False):
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-03-26",
            "User-Agent": "penny-hermes/0.2.0",
        }
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            self._next_id += 1
            payload["id"] = self._next_id
        response = self._post(self._mcp_url, payload, headers)
        if response.status >= 400:
            raise PennyError(f"Penny request failed (HTTP {response.status}).")
        response_headers = {key.lower(): value for key, value in response.headers.items()}
        self._session = response_headers.get("mcp-session-id", self._session)
        raw = response.body
        content_type = response_headers.get("content-type", "")
        if notification:
            return None
        try:
            if "text/event-stream" in content_type:
                replies = []
                # SSE data lines join within an event. Comments/notifications have no matching id.
                data_lines = []
                for line in raw.decode("utf-8").splitlines() + [""]:
                    if line.startswith("data:"):
                        data_lines.append(line[5:].lstrip(" "))
                    elif not line and data_lines:
                        replies.append(json.loads("\n".join(data_lines)))
                        data_lines = []
                body = next(item for item in replies if item.get("id") == payload["id"])
            else:
                body = json.loads(raw)
            if body.get("id") != payload["id"] or body.get("jsonrpc") != "2.0":
                raise ValueError("invalid envelope")
            if "error" in body:
                raise PennyError("Penny rejected the memory request.")
            return body["result"]
        except (ValueError, KeyError, TypeError, AttributeError, StopIteration, UnicodeError):
            raise PennyError("Penny returned an invalid MCP response.") from None

    def call(self, name, arguments):
        with self._lock:
            if not self._initialized:
                result = self._rpc("initialize", {
                    "protocolVersion": "2025-03-26", "capabilities": {},
                    "clientInfo": {"name": "penny-hermes", "version": "0.2.0"},
                })
                if not isinstance(result, dict) or result.get("protocolVersion") != "2025-03-26":
                    raise PennyError("Penny negotiated an unsupported MCP version.")
                self._rpc("notifications/initialized", {}, notification=True)
                self._initialized = True
            return unpack_result(self._rpc("tools/call", {"name": name, "arguments": arguments}))
