"""Public, credential-free contract probes. Opt in with PENNY_LIVE=1."""

import json
import os
from pathlib import Path
import unittest
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


ROOT = Path(__file__).resolve().parents[1]


def _manifest_oauth_client():
    import yaml  # A Hermes dependency; this test runs with Hermes on the path.
    manifest = yaml.safe_load((ROOT / "plugin.yaml").read_text())
    return next(entry for entry in manifest["oauth"] if entry["id"] == "mypenny")
TOOLS = frozenset({"penny_read", "penny_write", "penny_edit", "penny_get_skill"})
MAX_BYTES = 2_000_000


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_public(url, payload=None):
    """No credentials, redirects, body logging, or unbounded reads."""
    headers = {"Accept": "application/json", "User-Agent": "penny-hermes-contract/0.2.0"}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        headers["MCP-Protocol-Version"] = "2025-03-26"
        data = json.dumps(payload).encode("utf-8")
    request = Request(url, data=data, headers=headers)
    try:
        with build_opener(NoRedirect).open(request, timeout=15) as response:
            body = response.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise AssertionError("Public contract response exceeds size limit")
            try:
                value = json.loads(body)
            except (ValueError, UnicodeError):
                raise AssertionError("Public contract response is not JSON") from None
            return response.status, value
    except HTTPError as error:
        status = error.code
        error.close()
        return status, None
    except (URLError, OSError):
        raise AssertionError("Public contract endpoint could not be reached") from None


def property_shape(schema):
    """Compare property names at each schema path, ignoring prose and key order."""
    result = {}

    def visit(value, path):
        if isinstance(value, dict):
            if "properties" in value:
                properties = value["properties"]
                if not isinstance(properties, dict):
                    raise AssertionError("Catalog properties must be an object")
                result[path] = frozenset(properties)
            for key, child in value.items():
                if isinstance(child, (dict, list)):
                    visit(child, path + (key,))
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, path + (index,))

    visit(schema, ())
    return result


@unittest.skipUnless(os.environ.get("PENNY_LIVE") == "1", "set PENNY_LIVE=1 for public contract checks")
class LiveContractTests(unittest.TestCase):
    def test_tools_list_requires_sign_in(self):
        status, _ = request_public("https://app.mypenny.ai/mcp", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {},
        })
        self.assertEqual(status, 401, "Unauthenticated tools/list must return HTTP 401")

    def test_oauth_discovery_endpoints(self):
        for host in ("app.mypenny.ai", "clerk.mypenny.ai"):
            with self.subTest(host=host):
                status, value = request_public(f"https://{host}/.well-known/oauth-authorization-server")
                self.assertEqual(status, 200)
                self.assertTrue(isinstance(value, dict), "OAuth discovery must be an object")
                # The expected endpoints come from plugin.yaml, the one place the plugin names them.
                client = _manifest_oauth_client()
                self.assertTrue(value.get("authorization_endpoint") == client["authorize_url"],
                                "Authorization endpoint changed")
                self.assertTrue(value.get("token_endpoint") == client["token_url"],
                                "Token endpoint changed")
                for field, expected in (("grant_types_supported", "refresh_token"),
                                        ("scopes_supported", "offline_access"),
                                        ("code_challenge_methods_supported", "S256"),
                                        ("token_endpoint_auth_methods_supported", "none")):
                    self.assertTrue(expected in value.get(field, []), f"OAuth discovery changed: {field}")

    def test_public_catalog_property_names_match_bundle(self):
        status, public = request_public("https://app.mypenny.ai/docs/mcp-tools.json")
        self.assertEqual(status, 200)
        self.assertTrue(isinstance(public, dict), "Public catalog must be an object")
        bundled = json.loads((ROOT / "catalog.json").read_text(encoding="utf-8"))
        live_tools = public.get("tools")
        self.assertTrue(isinstance(live_tools, list), "Public catalog must contain tools")
        selected = [tool for tool in live_tools if isinstance(tool, dict) and tool.get("name") in TOOLS]
        self.assertTrue(len(selected) == len(TOOLS), "Public catalog must contain each provider verb once")
        live = {tool["name"]: tool for tool in selected}
        bundle = {tool["name"]: tool for tool in bundled["tools"]}
        self.assertTrue(set(live) == TOOLS, "Public catalog is missing a provider verb")
        for name in sorted(TOOLS):
            with self.subTest(tool=name):
                schema = live[name].get("inputSchema")
                self.assertTrue(isinstance(schema, dict), "Tool inputSchema must be an object")
                self.assertTrue(property_shape(schema) == property_shape(bundle[name]["inputSchema"]),
                                "Tool schema property names changed; review the bundled catalog")


if __name__ == "__main__":
    unittest.main()
