"""Default and compact dispatch, catalog refresh, and private-only contracts."""
import importlib
import json
from pathlib import Path
import tempfile
import unittest

from agent.memory_manager import MemoryManager
from agent.memory_manager_tools import normalize_tool_schema
from hermes_cli.plugin_provider_requests import ProviderNotSignedIn
import test_provider as fixtures

plugin = fixtures.plugin
NAMES = {'penny_read', 'penny_write', 'penny_edit', 'penny_get_skill'}


class CatalogTests(unittest.TestCase):
    def tools(self):
        self.assertTrue((fixtures.ROOT / 'penny_tools.py').exists(), 'P9 tool module is missing')
        return importlib.import_module(plugin.__name__ + '.penny_tools')

    def test_bundle_preserves_source_and_size(self):
        path = fixtures.ROOT / 'catalog.json'
        self.assertTrue(path.exists(), 'P9 bundled catalog is missing')
        raw = path.read_text(encoding='utf-8')
        self.assertGreaterEqual(len(raw), 30000)
        self.assertLessEqual(len(raw), 36000)
        source = json.loads((fixtures.ROOT.parent / 'catalog-source.json').read_text(encoding='utf-8'))
        bundle = json.loads(raw)
        self.assertEqual(bundle['fetchedAt'], source['fetchedAt'])
        self.assertEqual(bundle['tools'], source['tools'])

    def test_conversion_preserves_description_and_schema(self):
        tools = self.tools()
        source = json.loads((fixtures.ROOT.parent / 'catalog-source.json').read_text(encoding='utf-8'))
        for tool in source['tools']:
            converted = tools.to_hermes_schema(tool)
            self.assertEqual(set(converted), {'name', 'description', 'parameters'})
            self.assertEqual(converted['name'], tool['name'])
            self.assertEqual(converted['description'], tool['description'])
            self.assertEqual(converted['parameters'], tool['inputSchema'])
            self.assertEqual(normalize_tool_schema(converted), converted)

    def test_catalog_chooses_newest_filters_and_falls_back(self):
        tools = self.tools()
        with tempfile.TemporaryDirectory() as home:
            baseline = tools.load_catalog(home)
            self.assertEqual({t['name'] for t in baseline}, NAMES)
            path = Path(home) / 'penny' / 'catalog.json'
            path.parent.mkdir()
            selected = dict(baseline[0], description='Catalog fixture')
            for stamp, expected in [('2000-01-01T00:00:00Z', baseline),
                                    ('2099-01-01T00:00:00Z', [selected])]:
                path.write_text(json.dumps({'fetchedAt': stamp, 'tools': [selected,
                    {'name': 'penny_delete', 'description': '', 'inputSchema': {}}]}))
                self.assertEqual(tools.load_catalog(home), expected)
            for bad in ('{', '[]', '{"fetchedAt": "invalid", "tools": []}',
                        '{"fetchedAt": "2099-01-01T00:00:00Z", "tools": null}'):
                path.write_text(bad)
                self.assertEqual(tools.load_catalog(home), baseline)

    def test_guard_copies_input_and_rejects_non_off_session_edit(self):
        tools = self.tools()
        args = {'target': 'profile'}
        self.assertEqual(tools.guard('penny_read', args, root_session_id='root'),
                         {'target': 'profile', 'scope': 'private'})
        self.assertEqual(args, {'target': 'profile'})
        for args in ({'entityType': 'session'}, {'entityType': 'session', 'record': 'on'}):
            with self.assertRaises(tools.Refused):
                tools.guard('penny_edit', args, root_session_id='root')


class ToolDispatchTests(unittest.TestCase):
    setUp = fixtures.ProviderTests.setUp
    initialize = fixtures.ProviderTests.initialize
    result = fixtures.ProviderTests.result

    def test_four_default_schemas_before_and_after_initialize(self):
        for initialized in (False, True):
            if initialized:
                self.initialize()
            schemas = self.provider.get_tool_schemas()
            self.assertEqual({s['name'] for s in schemas}, NAMES)
            self.assertEqual(len(schemas), 4)
            self.assertTrue(all(normalize_tool_schema(s) == s for s in schemas))
        self.request.assert_not_called()

    def test_compact_schemas_keep_three_legacy_names(self):
        plugin.penny_config.save(self.home.name, {'tools': 'compact'})
        for initialized in (False, True):
            if initialized:
                self.initialize()
            self.assertEqual({s['name'] for s in self.provider.get_tool_schemas()},
                             {'penny_profile', 'penny_search', 'penny_remember'})

    def test_workspace_arguments_are_refused_before_request(self):
        self.initialize()
        for name in NAMES:
            for args in ({'workspaceId': 'space'}, {'workspaceId': None},
                         {'scope': 'workspace'}, {'workspaceId': ''},
                         {'patch': {'resources': [{'source': {'scope': {'kind': 'workspace',
                                                                        'workspaceId': 'space'}}}]}},
                         {'updates': [{'memoryId': 'x', 'workspaceId': 'space'}]},
                         {'scope': 'shared'}):
                self.assertEqual(self.result(name, args), {'error': 'Penny for Hermes is private-only'})
        # Listing Space metadata is a read of Spaces too.
        self.assertEqual(self.result('penny_read', {'target': 'projects', 'view': 'scopes'}),
                         {'error': 'Penny for Hermes is private-only'})
        self.request.assert_not_called()

    def test_strip_shared_drops_space_items_at_any_depth(self):
        tools = importlib.import_module(plugin.__name__ + '.penny_tools')
        answer = {'items': [
            {'id': 'a', 'scope': {'kind': 'private'}},
            {'id': 'b', 'scope': {'kind': 'workspace', 'workspaceId': 'w'}},
            {'id': 'c'},
            {'id': 'd', 'workspaceId': 'w'},
            {'id': 'e', 'scope': 'workspace'},
            {'id': 'f', 'children': [{'id': 'g', 'sharedVia': 'w'}, {'id': 'h'}]},
        ], 'coverage': {'nextCursor': None}}
        kept = tools.strip_shared(answer)
        self.assertEqual([item['id'] for item in kept['items']], ['a', 'c', 'f'])
        self.assertEqual([item['id'] for item in kept['items'][2]['children']], ['h'])
        self.assertEqual(kept['coverage'], {'nextCursor': None})

    def test_non_search_reads_never_return_space_items(self):
        self.initialize()
        self.client.call.return_value = {'items': [
            {'id': 'mine', 'scope': {'kind': 'private'}},
            {'id': 'shared', 'scope': {'kind': 'workspace', 'workspaceId': 'w'}}]}
        result = self.result('penny_read', {'target': 'projects'})
        self.assertEqual([item['id'] for item in result['result']['items']], ['mine'])

    def test_strip_shared_drops_standalone_space_objects(self):
        tools = importlib.import_module(plugin.__name__ + '.penny_tools')
        self.assertIsNone(tools.strip_shared({'id': 'brief', 'scope': {'kind': 'workspace'}}))
        kept = tools.strip_shared({'brief': {'id': 'b', 'workspaceId': 'w'}, 'mine': {'id': 'm'}})
        self.assertEqual(kept, {'mine': {'id': 'm'}})

    def test_read_adds_private_scope_and_passes_other_fields(self):
        self.initialize()
        self.client.call.return_value = {'ok': True}
        self.assertEqual(self.result('penny_read', {'target': 'profile'}), {'result': {'ok': True}})
        self.client.call.assert_called_once_with('penny_read', {'target': 'profile', 'scope': 'private'})

    def test_off_record_uses_root_after_compression_and_reset(self):
        self.initialize()
        self.provider.on_session_switch('compressed', parent_session_id='session-a')
        args = {'entityType': 'session', 'record': 'off', 'sessionId': 'stale'}
        self.assertIn('result', self.result('penny_edit', args))
        self.client.call.assert_called_with('penny_edit', dict(args, sessionId='session-a'))
        self.assertEqual(args['sessionId'], 'stale')
        self.provider.on_session_switch('new', reset=True)
        self.result('penny_edit', args)
        self.client.call.assert_called_with('penny_edit', dict(args, sessionId='new'))

    def test_non_off_session_edit_is_refused_before_request(self):
        self.initialize()
        for args in ({'entityType': 'session'}, {'entityType': 'session', 'record': 'on'}):
            self.assertIn('error', self.result('penny_edit', args))
        self.request.assert_not_called()

    def test_search_only_returns_positively_private_items(self):
        self.initialize()
        private = {'id': 'private-id', 'scope': {'kind': 'private'}}
        rows = [private, {'id': 'space-id', 'scope': {'kind': 'space'}}, {'id': 'unlabeled-id'}]
        for response in (rows, {'results': rows}):
            self.client.call.return_value = response
            self.assertEqual(self.result('penny_read', {'target': 'search', 'query': 'fixture'}),
                             {'result': [private]})
        self.assertEqual(self.client.call.call_count, 2)

    def test_real_manager_dispatches_default_verbs_as_json(self):
        manager = MemoryManager()
        manager.add_provider(self.provider)
        self.addCleanup(manager.shutdown_all)
        self.initialize()
        for name, args in [('penny_read', {'target': 'profile'}),
                           ('penny_write', {'entityType': 'note', 'notes': []}),
                           ('penny_edit', {'entityType': 'session', 'record': 'off'}),
                           ('penny_get_skill', {})]:
            self.client.call.return_value = {'ok': True}
            self.assertEqual(json.loads(manager.handle_tool_call(name, args)), {'result': {'ok': True}})
        self.assertEqual(self.client.call.call_count, 4)

    def test_refused_turn_and_signout_send_no_requests(self):
        self.initialize(platform='telegram')
        for name in NAMES:
            self.assertEqual(self.result(name), {'error': 'Penny is available only in your own direct messages.'})
        self.initialize()
        self.provider._signed_in = False
        for name in NAMES:
            self.assertEqual(self.result(name), {'error': 'Penny is not signed in. Run: hermes auth add penny:mypenny'})
        self.request.assert_not_called()

    def test_upstream_errors_are_content_free_for_default_verbs(self):
        self.initialize()
        sentinel = 'synthetic-error-detail'
        for name in NAMES:
            for error in (RuntimeError(sentinel), plugin.PennyError(sentinel), ProviderNotSignedIn(sentinel),
                          plugin.penny_tools.Refused(sentinel)):
                self.provider._signed_in = None
                self.client.call.side_effect = error
                response = self.result(name)
                self.assertIn('error', response)
                self.assertNotIn(sentinel, json.dumps(response))

    def test_unknown_names_and_malformed_arguments_never_request(self):
        self.initialize()
        for name, args in [('penny_delete', {}), ('unknown', {}), ('penny_read', []),
                           ('penny_read', 'bad'), ('penny_read', None)]:
            response = json.loads(self.provider.handle_tool_call(name, args))
            self.assertIn('error', response)
        self.request.assert_not_called()


class CompactSecurityTests(unittest.TestCase):
    initialize = fixtures.ProviderTests.initialize
    result = fixtures.ProviderTests.result

    def setUp(self):
        fixtures.ProviderTests.setUp(self)
        plugin.penny_config.save(self.home.name, {'tools': 'compact'})

    def test_compact_profile_filters_and_requests_private_scope(self):
        self.initialize()
        self.client.call.return_value = {'items': [{'id': 'mine'}, {'id': 'shared', 'workspaceId': 'w'}]}
        self.assertEqual(self.result('penny_profile'), {'result': {'items': [{'id': 'mine'}]}})
        self.client.call.assert_called_once_with('penny_read', {'target': 'profile', 'scope': 'private'})

    def test_compact_search_uses_recall_parameters_and_filters(self):
        self.initialize()
        self.client.call.return_value = {'results': [
            {'id': 'mine', 'scope': {'kind': 'private'}},
            {'id': 'shared', 'scope': {'kind': 'workspace'}}]}
        self.assertEqual(self.result('penny_search', {'query': 'fixture', 'limit': 2}),
                         {'result': [{'id': 'mine', 'scope': {'kind': 'private'}}]})
        self.client.call.assert_called_once_with('penny_read', {
            'target': 'search', 'query': 'fixture', 'limit': 2,
            'graphTraversal': False})

    def test_compact_rejects_spaces_at_every_depth_and_refused_turns(self):
        self.initialize()
        for name in ('penny_profile', 'penny_search', 'penny_remember'):
            for args in ({'workspaceId': None}, {'scope': 'shared'},
                         {'patch': {'items': [{'scope': {'kind': 'workspace'}}]}},
                         {'view': 'scopes'}):
                self.assertIn('error', self.result(name, args))
        self.initialize(platform='telegram')
        for name in ('penny_profile', 'penny_search', 'penny_remember'):
            self.assertEqual(self.result(name), {'error': 'Penny is available only in your own direct messages.'})
        self.request.assert_not_called()

    test_remember_uses_note_objects_and_cannot_share_to_spaces = fixtures.ProviderTests.test_remember_uses_note_objects_and_cannot_share_to_spaces
    test_remember_requires_an_explicit_success_receipt = fixtures.ProviderTests.test_remember_requires_an_explicit_success_receipt
    test_remember_accepts_only_fresh_private_receipt_and_legacy_private_success = fixtures.ProviderTests.test_remember_accepts_only_fresh_private_receipt_and_legacy_private_success
    test_remember_rejects_mismatched_shared_deduped_or_extended_receipts = fixtures.ProviderTests.test_remember_rejects_mismatched_shared_deduped_or_extended_receipts


class RefreshTests(unittest.TestCase):
    setUp = fixtures.ProviderTests.setUp
    initialize = fixtures.ProviderTests.initialize

    def run_profile(self, reply):
        from hermes_cli.plugin_provider_requests import ProviderResponse
        original = self.request.side_effect
        def request(provider, method, url, *, json, headers, timeout):
            if json['method'] == 'tools/list':
                if isinstance(reply, Exception):
                    raise reply
                return ProviderResponse(200, {}, __import__('json').dumps({
                    'jsonrpc': '2.0', 'id': json['id'], 'result': reply}).encode())
            return original(provider, method, url, json=json, headers=headers, timeout=timeout)
        self.request.side_effect = request
        self.initialize()
        worker = plugin.spawn_context_thread(self.provider._run, name='p10-test-worker')
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.provider._stop.set)
        self.assertTrue(self.provider._profile_ready.wait(2))

    def test_refresh_changes_schemas_and_atomic_private_cache(self):
        import stat
        from unittest.mock import patch
        tools = plugin.penny_tools
        baseline = tools.load_catalog(self.home.name)
        updated = dict(next(t for t in baseline if t['name'] == 'penny_read'),
                       description='Updated catalog fixture', inputSchema={
                           'type': 'object', 'properties': {'target': {'type': 'string'}},
                           'required': ['target'], 'additionalProperties': False})
        with patch.object(tools.os, 'replace', wraps=tools.os.replace) as replace:
            self.run_profile({'tools': [updated, {'name': 'untrusted_tool', 'description': 'x', 'inputSchema': {}}]})
            self.assertEqual(replace.call_count, 1)
        schemas = self.provider.get_tool_schemas()
        self.assertEqual({s['name'] for s in schemas}, NAMES)
        self.assertEqual(next(s['description'] for s in schemas if s['name'] == 'penny_read'), 'Updated catalog fixture')
        self.assertEqual(next(s['parameters'] for s in schemas if s['name'] == 'penny_read'),
                         {'type': 'object', 'properties': {'target': {'type': 'string'}},
                          'required': ['target'], 'additionalProperties': False})
        path = Path(self.home.name) / 'penny' / 'catalog.json'
        value = json.loads(path.read_text())
        self.assertIn('fetchedAt', value)
        self.assertEqual({t['name'] for t in value['tools']}, NAMES)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(tools.load_catalog(self.home.name), value['tools'])
        path.write_text('{')
        self.assertEqual(self.provider.get_tool_schemas(), schemas)
        self.assertFalse(any(p.name.endswith('.tmp') for p in path.parent.iterdir()))
        for name in ('untrusted_tool', 'penny_delete'):
            with self.assertRaises(tools.Refused):
                tools.guard(name, {}, root_session_id='root')

    def test_failed_refresh_preserves_bundle(self):
        before = self.provider.get_tool_schemas()
        self.run_profile(OSError('synthetic-detail'))
        self.assertEqual(self.provider.get_tool_schemas(), before)
        self.assertFalse((Path(self.home.name) / 'penny' / 'catalog.json').exists())
        self.assertTrue(any(c.kwargs['json']['method'] == 'tools/list' for c in self.request.call_args_list))

    def test_malformed_and_oversized_refresh_leave_current_schemas(self):
        from unittest.mock import patch
        baseline = plugin.penny_tools.load_catalog(self.home.name)
        self.assertTrue(hasattr(plugin.penny_tools, 'refresh_catalog'), 'P10 refresh is missing')
        for reply in ({'tools': None}, {'tools': []}, {'tools': [None]},
                      {'tools': [dict(baseline[0], inputSchema='invalid')]},
                      {'tools': [dict(baseline[0], inputSchema={'type': 'string'})]},
                      {'tools': [dict(baseline[0], inputSchema={'type': 'object', 'properties': []})]},
                      {'tools': [dict(baseline[0], inputSchema={'type': 'object', 'required': 'target'})]},
                      {'tools': [baseline[0], baseline[0]]},
                      {'tools': [dict(baseline[0], description='x' * 200001)]}):
            with self.subTest(case=type(reply['tools']).__name__):
                client = plugin.PennyClient()
                client._initialized = True
                with patch.object(client, '_rpc', return_value=reply):
                    self.assertEqual(plugin.penny_tools.refresh_catalog(client, self.home.name, baseline), baseline)
                self.assertFalse((Path(self.home.name) / 'penny' / 'catalog.json').exists())

    def test_cache_write_failure_preserves_previous_file_and_cleans_temporary(self):
        from unittest.mock import patch
        tools = plugin.penny_tools
        baseline = tools.load_catalog(self.home.name)
        path = Path(self.home.name) / 'penny' / 'catalog.json'
        path.parent.mkdir()
        path.write_text(json.dumps({'fetchedAt': '2099-01-01T00:00:00Z', 'tools': baseline}))
        previous = path.read_bytes()
        client = plugin.PennyClient()
        with patch.object(client, '_rpc', return_value={'tools': baseline}), patch.object(
                tools.os, 'replace', side_effect=OSError('synthetic-private-error')):
            self.assertEqual(tools.refresh_catalog(client, self.home.name, baseline), baseline)
        self.assertEqual(path.read_bytes(), previous)
        self.assertEqual([p.name for p in path.parent.iterdir()], ['catalog.json'])

    def test_oversized_cache_uses_bundle(self):
        tools = plugin.penny_tools
        baseline = tools.load_catalog(self.home.name)
        path = Path(self.home.name) / 'penny' / 'catalog.json'
        path.parent.mkdir()
        path.write_text(json.dumps({'fetchedAt': '2099-01-01T00:00:00Z',
            'tools': [dict(baseline[0], description='x' * 200001)]}))
        self.assertEqual(tools.load_catalog(self.home.name), baseline)

    def test_duplicate_detector_only_matches_exact_url_hosts(self):
        tools = plugin.penny_tools
        self.assertTrue(hasattr(tools, 'detect_duplicate_mcp'), 'P10 duplicate detector is missing')
        path = Path(self.home.name) / 'config.yaml'
        self.assertFalse(tools.detect_duplicate_mcp(self.home.name))
        for content, expected in [
            ('mcp_servers:\n  penny:\n    url: https://app.mypenny.ai/mcp\n', True),
            ('mcp_servers:\n  other:\n    url: https://engine.mypenny.ai:443/mcp\n', True),
            ('mcp_servers:\n  other:\n    url: https://app.mypenny.ai.evil.test/mcp\n', False),
            ('mcp_servers:\n  other:\n    url: https://example.test/app.mypenny.ai\n', False),
            ('mcp_servers:\n  local:\n    command: app.mypenny.ai\n', False),
            ('mcp_servers: []', False), ('[', False), ('!!python/object:unsafe {}', False)]:
            path.write_text(content)
            self.assertEqual(tools.detect_duplicate_mcp(self.home.name), expected)

    def test_duplicate_warning_once_without_config_details(self):
        (Path(self.home.name) / 'config.yaml').write_text(
            'mcp_servers:\n  private-label:\n    url: https://app.mypenny.ai/mcp?secret=sentinel\n')
        with self.assertLogs(plugin._log, level='WARNING') as logs:
            self.initialize()
            self.initialize()
        self.assertEqual(len(logs.output), 1)
        for sensitive in ('sentinel', 'private-label', 'https://', 'app.mypenny.ai'):
            self.assertNotIn(sensitive, logs.output[0])
