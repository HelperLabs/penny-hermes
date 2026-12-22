"""Catalog translation and private-only guards for Penny's own tools."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import json
import os
from .penny_state import private_directory
import tempfile
from urllib.parse import urlsplit

import yaml

TOOL_NAMES = frozenset({'penny_read', 'penny_write', 'penny_edit', 'penny_get_skill'})
MAX_CATALOG_CHARS = 200_000


class Refused(ValueError):
    """A local refusal carrying only a fixed, safe message."""


def to_hermes_schema(mcp_tool):
    return {'name': mcp_tool['name'], 'description': mcp_tool['description'],
            'parameters': mcp_tool['inputSchema']}


def _selected_tools(tools):
    if not isinstance(tools, list):
        raise ValueError()
    selected = []
    for tool in tools:
        if not isinstance(tool, dict):
            raise ValueError()
        if tool.get('name') in TOOL_NAMES:
            if not isinstance(tool.get('description'), str) or not isinstance(tool.get('inputSchema'), dict):
                raise ValueError()
            schema = tool['inputSchema']
            if (schema.get('type') != 'object'
                    or not isinstance(schema.get('properties', {}), dict)
                    or any(not isinstance(value, (dict, bool)) for value in schema.get('properties', {}).values())
                    or not isinstance(schema.get('required', []), list)
                    or any(not isinstance(key, str) for key in schema.get('required', []))
                    or not isinstance(schema.get('additionalProperties', True), (bool, dict))):
                raise ValueError()
            selected.append(tool)
    if not selected or len({t['name'] for t in selected}) != len(selected):
        raise ValueError()
    return selected


def _catalog(path):
    with path.open(encoding='utf-8') as stream:
        raw = stream.read(MAX_CATALOG_CHARS + 1)
    if len(raw) > MAX_CATALOG_CHARS:
        raise ValueError()
    value = json.loads(raw)
    stamp = datetime.fromisoformat(value['fetchedAt'].replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp, _selected_tools(value['tools'])


def load_catalog(hermes_home):
    """Prefer a newer valid profile catalog; malformed caches use the bundle."""
    bundled = _catalog(Path(__file__).with_name('catalog.json'))
    try:
        cached = _catalog(Path(hermes_home) / 'penny' / 'catalog.json')
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return bundled[1]
    return cached[1] if cached[0] > bundled[0] else bundled[1]


def refresh_catalog(client, hermes_home, current):
    """Refresh schemas only, after session start has initialized the MCP transport.

    Reuse the client's serialized RPC transport; tools/list is not a tools/call.
    Any invalid reply or failed cache write leaves the current catalog intact.
    """
    temporary = None
    try:
        with client._lock:
            reply = client._rpc('tools/list', {})
        if not isinstance(reply, dict) or len(json.dumps(reply)) > MAX_CATALOG_CHARS:
            return current
        selected = _selected_tools(reply.get('tools'))
        merged = {tool['name']: tool for tool in _catalog(Path(__file__).with_name('catalog.json'))[1]}
        merged.update({tool['name']: tool for tool in current if tool['name'] in TOOL_NAMES})
        # Strip server-supplied fields other than the schema and description.
        merged.update({tool['name']: {key: tool[key] for key in ('name', 'description', 'inputSchema')}
                       for tool in selected})
        tools = list(merged.values())
        payload = json.dumps({'fetchedAt': datetime.now(timezone.utc).isoformat(), 'tools': tools})
        if len(payload) > MAX_CATALOG_CHARS:
            return current
        directory = private_directory(hermes_home)
        fd, temporary = tempfile.mkstemp(prefix='catalog-', suffix='.tmp', dir=directory)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, directory / 'catalog.json')
        return tools
    except Exception:
        # Catalog refresh is optional; never expose server/config/error contents.
        return current
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def detect_duplicate_mcp(hermes_home) -> bool:
    """Inspect only config.yaml; never resolve or contact a configured server."""
    try:
        with (Path(hermes_home) / 'config.yaml').open(encoding='utf-8') as stream:
            config = yaml.safe_load(stream)
        servers = config.get('mcp_servers', {}) if isinstance(config, dict) else {}
        if not isinstance(servers, dict):
            return False
        for server in servers.values():
            url = server.get('url') if isinstance(server, dict) else None
            if isinstance(url, str) and urlsplit(url).hostname in {'app.mypenny.ai', 'engine.mypenny.ai'}:
                return True
    except (OSError, ValueError, TypeError, yaml.YAMLError, RecursionError):
        pass
    return False


# "global" is the profile's own scope; anything but these two reaches a Space.
_PRIVATE_SCOPES = frozenset({'private', 'global'})
_SHARED_MARKERS = ('workspaceId', 'sharedVia', 'author')


def _looks_shared(item):
    scope = item.get('scope')
    if isinstance(scope, dict) and scope.get('kind', 'private') != 'private':
        return True
    if isinstance(scope, str) and scope not in _PRIVATE_SCOPES:
        return True
    return any(key in item for key in _SHARED_MARKERS)


def strip_shared(value):
    """Drop everything labelled as Space content, at any depth, from a penny_read answer.

    A list item or a dict field that looks shared is removed; an answer that is itself
    Space content becomes None.
    """
    if isinstance(value, dict) and _looks_shared(value):
        return None
    if isinstance(value, list):
        return [strip_shared(item) for item in value
                if not (isinstance(item, dict) and _looks_shared(item))]
    if isinstance(value, dict):
        return {key: strip_shared(item) for key, item in value.items()
                if not (isinstance(item, dict) and _looks_shared(item))}
    return value


def _reaches_a_space(value):
    """True if any level names a Space: a workspaceId key, or a scope of workspace.

    Nested shapes count too, such as penny_write's patch.resources[].source.scope
    {"kind": "workspace", "workspaceId": ...}.
    """
    if isinstance(value, dict):
        scope = value.get('scope')
        if ('workspaceId' in value or value.get('kind') == 'workspace'
                or (isinstance(scope, str) and scope not in _PRIVATE_SCOPES)):
            return True
        return any(_reaches_a_space(item) for item in value.values())
    if isinstance(value, list):
        return any(_reaches_a_space(item) for item in value)
    return False


def guard(name, args, *, root_session_id):
    """Copy arguments before applying the provider's private session boundary."""
    if name not in TOOL_NAMES or not isinstance(args, dict):
        raise Refused('Invalid Penny tool arguments.')
    if _reaches_a_space(args):
        raise Refused('Penny for Hermes is private-only')
    if name == 'penny_read' and args.get('view') == 'scopes':
        raise Refused('Penny for Hermes is private-only')  # Lists Space metadata.
    result = dict(args)
    if name == 'penny_read' and 'scope' not in result:
        result['scope'] = 'private'
    if name == 'penny_edit' and result.get('entityType') == 'session':
        if result.get('record') != 'off' or not root_session_id:
            raise Refused('Invalid Penny tool arguments.')
        result['sessionId'] = root_session_id
        result['record'] = 'off'
    return result
