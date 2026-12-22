"""Turn owner checks and sender hints through Hermes's real manager."""
import importlib
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
import test_provider as fixtures
from agent.memory_manager import MemoryManager
from gateway.session_context import set_session_vars, clear_session_vars

plugin = fixtures.plugin


class GateTests(unittest.TestCase):
    def test_adapter_values_and_fail_closed_reasons(self):
        self.assertTrue((fixtures.ROOT / 'penny_gate.py').exists(), 'P3 gate is missing')
        gate = importlib.import_module(plugin.__name__ + '.penny_gate')
        rows = [
            ('telegram', 'dm', '123', False, True, 'primary', '', None),
            ('telegram', 'group', '123', False, True, 'primary', '', 'gateway_not_dm'),
            ('telegram', 'dm', '456', False, True, 'primary', '', 'author_not_owner'),
            ('telegram', 'dm', '123', True, True, 'primary', '', 'author_is_bot'),
            ('telegram', '', '123', False, True, 'primary', '', 'gateway_not_dm'),
            ('telegram', 'thread', '123', False, True, 'primary', '', 'gateway_not_dm'),
            ('telegram', 'dm', None, False, False, 'primary', '', 'author_unknown'),
            ('telegram', 'dm', '123', False, False, 'primary', '', 'multiple_authors'),
            ('telegram', 'dm', '123', False, True, 'cron', '', 'not_primary'),
            ('simplex', 'direct', '123', False, True, 'primary', '', None),
            ('discord', 'dm', '123', False, True, 'primary', '', None),
            ('slack', 'dm', '123', False, True, 'primary', 'D123', None),
            ('slack', 'dm', '123', False, True, 'primary', 'G123', 'gateway_not_dm'),
            ('slack', 'dm', '123', False, True, 'primary', '', 'gateway_not_dm'),
            ('whatsapp', 'dm', '123', False, True, 'primary', '', None),
            ('whatsapp_cloud', 'dm', '123', False, True, 'primary', '', None),
            ('signal', 'dm', '123', False, True, 'primary', '', None),
            ('email', 'dm', '123', False, True, 'primary', '', None),
            ('unknown', 'dm', '123', False, True, 'primary', '', 'platform_unsupported'),
        ]
        for platform, chat_type, author, bot, single, context, chat_id, reason in rows:
            with self.subTest(platform=platform, reason=reason):
                turn = gate.Turn(context, platform, chat_type, author, bot, single, chat_id=chat_id)
                self.assertEqual(gate.allowed(turn, [f'{platform}:123']),
                                 ('refused', reason) if reason else ('ok', None))
        for platform in ('cli', 'terminal', 'tui', 'desktop'):
            for context in ('primary', 'cron', 'subagent'):
                self.assertEqual(gate.allowed(gate.Turn(context, platform, '', None, False, False), []),
                                 ('ok', None) if context == 'primary' else ('refused', 'not_primary'))
        # Email: From: is only trustworthy while Hermes's sender authentication is on.
        email = gate.Turn('primary', 'email', 'dm', '123', False, True, sender_verified=False)
        self.assertEqual(gate.allowed(email, ['email:123']), ('refused', 'sender_unverified'))
        turn = gate.Turn('primary', 'telegram', 'private', '123', False, True)
        self.assertEqual(gate.allowed(turn, []), ('refused', 'author_not_owner'))
        self.assertEqual(gate.allowed(turn, ['telegram:123']), ('ok', None))

    def test_senders_are_distinct_bounded_newest_first_and_private(self):
        self.assertTrue((fixtures.ROOT / 'penny_senders.py').exists(), 'P3 recorder is missing')
        senders = importlib.import_module(plugin.__name__ + '.penny_senders')
        with tempfile.TemporaryDirectory() as home:
            for author in ('1', '2', '3', '4', '5', '6', '3'):
                senders.record(home, 'telegram', author)
            senders.record(home, 'telegram', None)
            path = Path(home) / 'penny' / 'senders.json'
            self.assertEqual(json.loads(path.read_text()),
                             ['telegram:3', 'telegram:6', 'telegram:5', 'telegram:4', 'telegram:2'])
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            path.write_text('{')
            senders.record(home, 'signal', '7')
            self.assertEqual(json.loads(path.read_text()), ['signal:7'])


class ManagerGateTests(unittest.TestCase):
    setUp = fixtures.ProviderTests.setUp
    initialize = fixtures.ProviderTests.initialize

    def manager(self, platform='telegram', owners='telegram:123'):
        plugin.penny_config.save(self.home.name, {'owner_ids': owners})
        self.initialize(platform=platform)
        manager = MemoryManager()
        manager.add_provider(self.provider)
        self.addCleanup(manager.shutdown_all)
        return manager

    def bind(self, platform='telegram', chat_type='dm', user_id='123', alt='', chat_id='123'):
        tokens = set_session_vars(platform=platform, chat_type=chat_type, user_id=user_id,
                                  user_id_alt=alt, chat_id=chat_id)
        self.addCleanup(clear_session_vars, tokens)

    def turn(self, manager, author='123', bot=False):
        with patch.object(plugin, 'spawn_context_thread'):
            manager.on_turn_start(1, '', author_id=author, author_is_bot=bot)

    def test_owner_then_nonowner_cannot_recall_or_request(self):
        manager = self.manager()
        self.bind()
        self.turn(manager)
        self.assertIn('result', json.loads(manager.handle_tool_call('penny_read', {'target': 'profile'})))
        self.request.reset_mock()
        self.provider._profile = ['synthetic']
        self.turn(manager, '456')
        self.assertEqual(manager.prefetch_all(''), '')
        self.assertEqual(json.loads(manager.handle_tool_call('penny_read', {'target': 'profile'})),
                         {'error': 'Penny is available only in your own direct messages.'})
        self.request.assert_not_called()
        self.assertEqual(json.loads((Path(self.home.name) / 'penny' / 'senders.json').read_text()),
                         ['telegram:456', 'telegram:123'])

    def test_each_turn_rechecks_chat_type_and_requires_author(self):
        manager = self.manager()
        self.bind()
        self.turn(manager)
        self.assertTrue(self.provider._allowed)
        self.bind(chat_type='group')
        self.turn(manager)
        self.assertFalse(self.provider._allowed)
        self.bind()
        self.turn(manager, None)
        self.assertFalse(self.provider._allowed)
        self.request.assert_not_called()

    def test_slack_group_dm_is_refused_even_for_owner(self):
        manager = self.manager('slack', 'slack:U123')
        for chat_id, permitted in (('D123', True), ('G123', False)):
            self.bind(platform='slack', user_id='U123', chat_id=chat_id)
            self.turn(manager, 'U123')
            self.assertEqual(self.provider._allowed, permitted)
        self.request.assert_not_called()

    def test_signal_alt_only_matches_same_turn_author(self):
        manager = self.manager('signal', 'signal:uuid-123')
        self.bind(platform='signal', user_id='+15550001', alt='uuid-123')
        self.turn(manager, '+15550001')
        self.assertTrue(self.provider._allowed)
        self.turn(manager, '+15550002')
        self.assertFalse(self.provider._allowed)
        self.turn(manager, None)
        self.assertFalse(self.provider._allowed)
        self.request.assert_not_called()

    def test_whatsapp_does_not_trust_alt_not_populated_by_adapter(self):
        manager = self.manager('whatsapp', 'whatsapp:123@lid')
        self.bind(platform='whatsapp', user_id='123@s.whatsapp.net', alt='123@lid')
        self.turn(manager, '123@s.whatsapp.net')
        self.assertFalse(self.provider._allowed)
        self.request.assert_not_called()

    def test_sync_never_changes_the_current_turns_decision(self):
        # sync_turn can run after the next turn started; a late sync for the owner's turn
        # must not re-allow a stranger's turn, and a sync must not loosen or tighten it.
        manager = self.manager()
        self.bind()
        self.turn(manager, '456')
        self.assertFalse(self.provider._allowed)
        manager.sync_all('synthetic', '', turn_author={'id': '123', 'is_bot': False})
        self.assertTrue(manager.flush_pending(timeout=2))
        self.assertFalse(self.provider._allowed)
        self.assertEqual(self.provider._decision, ('refused', 'multiple_authors'
            if plugin.get_session_env('HERMES_SESSION_ACTOR_ID', None) is not None else 'author_not_owner'))
        self.assertEqual(manager.prefetch_all(''), '')
        self.turn(manager)
        self.assertTrue(self.provider._allowed)
        manager.sync_all('synthetic', '', turn_author={'id': '456', 'is_bot': False})
        self.assertTrue(manager.flush_pending(timeout=2))
        self.assertTrue(self.provider._allowed)
        self.request.assert_not_called()

    def test_recorded_turns_are_bounded_for_long_running_gateways(self):
        manager = self.manager()
        self.bind()
        with patch.object(plugin, '_MAX_RECORDED_TURNS', 5):
            for number in range(1, 9):
                with patch.object(plugin, 'spawn_context_thread'):
                    manager.on_turn_start(number, f'synthetic message {number}', author_id='123')
        self.assertEqual(len(self.provider._turns), 5)
        self.assertEqual(min(serial for _, serial in self.provider._turns), 4)

    def test_email_sender_check_reads_hermes_and_fails_closed(self):
        from types import SimpleNamespace
        import gateway.config as gateway_config

        def config(extra):
            platforms = {} if extra is None else {gateway_config.Platform.EMAIL: SimpleNamespace(extra=extra)}
            return SimpleNamespace(platforms=platforms)

        cases = [
            ({}, None, True),                                     # Hermes default: authentication required
            (None, None, True),                                   # no email block: default
            ({'require_authenticated_sender': False}, None, False),
            ({'require_authenticated_sender': 'false'}, None, False),
            ({'require_authenticated_sender': True}, 'true', True),  # explicit setting wins over the env
            ({}, 'true', False),                                  # EMAIL_TRUST_FROM_HEADER=true
        ]
        for extra, trust_from, expected in cases:
            with self.subTest(extra=extra, trust_from=trust_from):
                with patch.object(gateway_config, 'load_gateway_config', return_value=config(extra)), \
                        patch.object(plugin, 'get_secret', return_value=trust_from):
                    self.assertIs(plugin._email_sender_check_on(), expected)
        with patch.object(gateway_config, 'load_gateway_config', side_effect=RuntimeError('broken')):
            self.assertFalse(plugin._email_sender_check_on())
