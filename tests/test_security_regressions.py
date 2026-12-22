"""Offline regressions for the reviewed turn and account boundaries."""
import json
import inspect
import os
import stat
import unittest
from pathlib import Path
from unittest.mock import patch

import test_provider as fixtures
from gateway.session_context import set_session_vars, clear_session_vars

plugin = fixtures.plugin


class SecurityRegressions(unittest.TestCase):
    setUp = fixtures.ProviderTests.setUp
    initialize = fixtures.ProviderTests.initialize

    def ready(self, **kwargs):
        self.initialize(**kwargs)
        self.provider._signed_in = True
        self.provider._account_tag = 'account-a'

    def tick(self, number, text, **kwargs):
        with patch.object(plugin, 'spawn_context_thread'):
            self.provider.on_turn_start(number, text, **kwargs)

    def bind(self, **kwargs):
        # Floor Hermes has no actor ContextVar yet; exercise its env fallback.
        if 'actor_id' in kwargs and 'actor_id' not in inspect.signature(set_session_vars).parameters:
            actor = kwargs.pop('actor_id')
            actor_patch = patch.dict(os.environ, {'HERMES_SESSION_ACTOR_ID': actor})
            actor_patch.start()
            self.addCleanup(actor_patch.stop)
        tokens = set_session_vars(platform='telegram', chat_type='dm', user_id='owner', **kwargs)
        self.addCleanup(clear_session_vars, tokens)

    def test_local_bot_turn_has_no_memory_access_or_capture(self):
        self.ready()
        self.provider._profile = [{'blockName': 'persona', 'content': 'synthetic profile'}]
        for bot, author in ((True, 'automated'), (False, 'bot:teammate')):
            self.tick(1, 'synthetic automated prompt', author_id=author, author_is_bot=bot)
            self.assertEqual(self.provider._decision, ('refused', 'author_is_bot'))
            self.assertEqual(self.provider.prefetch('synthetic automated prompt'), '')
            self.assertEqual(self.provider.system_prompt_block(), '')
            result = json.loads(self.provider.handle_tool_call('penny_read', {'target': 'profile'}))
            self.assertIn('error', result)
            self.provider.sync_turn('synthetic automated prompt', 'synthetic reply',
                                    turn_author={'id': author, 'is_bot': bot})
            self.assertTrue(self.provider._outbox.oldest() is None)
        self.request.assert_not_called()
        self.tick(2, 'ordinary local prompt')
        self.assertTrue(self.provider._allowed)

    def test_off_record_edit_drops_queue_and_survives_restart(self):
        self.ready()
        self.tick(1, 'synthetic first prompt')
        self.provider.sync_turn('synthetic first prompt', 'synthetic reply')
        self.assertIsNotNone(self.provider._outbox.oldest())
        self.client.call.return_value = {'offRecord': True, 'sessionId': 'session-a',
                                       'droppedMessages': 0, 'message': 'Off the record from now on.'}
        result = json.loads(self.provider.handle_tool_call('penny_edit', {'entityType': 'session', 'record': 'off'}))
        self.assertIn('result', result)
        self.assertTrue('session-a' in self.provider._off_record)
        self.assertIsNone(self.provider._outbox.oldest())
        self.tick(2, 'synthetic later prompt')
        self.provider.sync_turn('synthetic later prompt', 'synthetic reply')
        self.assertIsNone(self.provider._outbox.oldest())
        path = Path(self.home.name) / 'penny' / 'off_record.json'
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertTrue('session-a' in json.loads(path.read_text()))
        restarted = plugin.PennyMemoryProvider()
        self.addCleanup(restarted.shutdown)
        with patch.object(plugin, 'spawn_context_thread'):
            restarted.initialize('session-a', hermes_home=self.home.name)
        restarted._signed_in, restarted._account_tag = True, 'account-a'
        restarted.on_turn_start(1, 'synthetic resumed prompt')
        restarted.sync_turn('synthetic resumed prompt', 'synthetic reply')
        self.assertIsNone(restarted._outbox.oldest())
        # A persisted queue from before the restart must be discarded by the sender too.
        restarted._outbox.append({'batchId': 'synthetic-batch', 'sessionId': 'session-a',
            'projectKey': 'chat://hermes/session-a', 'accountTag': 'account-a', 'attempts': 0,
            'messages': [{'role': 'user', 'content': 'synthetic queued text', 'timestamp': 1}]})
        self.request.reset_mock()
        self.assertTrue(restarted._sender.send_once())
        self.assertIsNone(restarted._outbox.oldest())
        self.request.assert_not_called()

    def test_initialize_creates_private_penny_parent_on_fresh_home(self):
        self.initialize()
        directory = Path(self.home.name) / 'penny'
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)

    def test_sender_hints_exclude_groups_and_bots_but_include_direct_senders(self):
        self.ready(platform='telegram')
        path = Path(self.home.name) / 'penny' / 'senders.json'
        for kind, bot, author in (('group', False, 'group-member'), ('dm', True, 'automated'),
                                  ('dm', False, 'bot:teammate')):
            tokens = set_session_vars(platform='telegram', chat_type=kind)
            try:
                self.tick(1, 'synthetic prompt', author_id=author, author_is_bot=bot)
            finally:
                clear_session_vars(tokens)
            self.assertFalse(path.exists())
        self.bind()
        self.tick(2, 'synthetic direct prompt', author_id='owner')
        self.assertTrue(json.loads(path.read_text()) == ['telegram:owner'])

    def test_actor_mismatch_refuses_turn_start_and_sync(self):
        plugin.penny_config.save(self.home.name, {'owner_ids': ['telegram:owner']})
        self.ready(platform='telegram')
        self.bind(actor_id='different-actor')
        self.tick(1, 'synthetic mixed prompt', author_id='owner')
        self.assertEqual(self.provider._decision, ('refused', 'multiple_authors'))
        self.provider.sync_turn('synthetic mixed prompt', 'synthetic reply', turn_author={'id': 'owner'})
        self.assertIsNone(self.provider._outbox.oldest())

    def test_background_prefetch_uses_unique_matching_turn_decision(self):
        plugin.penny_config.save(self.home.name, {'owner_ids': ['telegram:owner']})
        self.ready(platform='telegram')
        self.bind()
        refused = 'recall the refused synthetic decision'
        permitted = 'recall the permitted synthetic decision'
        self.tick(1, refused, author_id='stranger')
        self.tick(2, permitted, author_id='owner')
        # Drain the profile job so queue capacity cannot mask a mistaken admission.
        while not self.provider._jobs.empty():
            self.provider._jobs.get_nowait()
            self.provider._jobs.task_done()
        self.provider._pending.clear()
        self.provider._completions.clear()
        self.provider.queue_prefetch(refused)
        self.assertEqual(self.provider._jobs.qsize(), 0)
        self.provider.queue_prefetch('recall an unknown synthetic decision')
        self.assertEqual(self.provider._jobs.qsize(), 0)
        self.provider.queue_prefetch(permitted, session_id='other-session')
        self.assertEqual(self.provider._jobs.qsize(), 0)
        self.tick(3, refused, author_id='owner')
        self.provider.queue_prefetch(refused)
        self.assertEqual(self.provider._jobs.qsize(), 0)
        self.provider.queue_prefetch(permitted)
        self.assertEqual(self.provider._jobs.qsize(), 1)

    def test_account_tag_change_invalidates_cached_memory_and_generation(self):
        self.ready()
        query = 'recall the synthetic previous decision'
        self.provider._recall[('session-a', query)] = [
            {'content': 'synthetic old account note', 'scope': {'kind': 'private'}}]
        self.provider._profile = [{'blockName': 'persona', 'content': 'synthetic old profile'}]
        generation = self.provider._generation
        self.client.call.return_value = {'global': [], 'meta': {'accountTag': 'account-b'}}
        self.provider._call(self.provider._client, 'penny_session_start', {})
        self.assertGreater(self.provider._generation, generation)
        self.assertEqual(self.provider._recall, {})
        self.assertIsNone(self.provider._profile)
        with patch.object(plugin, '_RECALL_TIMEOUT', 0):
            self.assertEqual(self.provider.prefetch(query), '')

    def test_actor_change_after_start_blocks_explicit_and_implicit_sync(self):
        plugin.penny_config.save(self.home.name, {'owner_ids': ['telegram:owner']})
        self.ready(platform='telegram')
        self.bind()
        self.tick(1, 'synthetic initially single prompt', author_id='owner')
        read_env = plugin.get_session_env
        for actor in ('different-actor', ''):
            with patch.object(plugin, 'get_session_env', side_effect=lambda name, default='':
                              actor if name == 'HERMES_SESSION_ACTOR_ID' else read_env(name, default)):
                self.provider.sync_turn('synthetic initially single prompt', 'synthetic reply')
                self.assertTrue(self.provider._outbox.oldest() is None)
                self.provider.sync_turn('synthetic initially single prompt', 'synthetic reply',
                                        turn_author={'id': 'owner'})
                self.assertTrue(self.provider._outbox.oldest() is None)

    def test_unconfirmed_off_record_edit_does_not_mark_or_drop(self):
        self.ready()
        self.tick(1, 'synthetic pending prompt')
        self.provider.sync_turn('synthetic pending prompt', 'synthetic reply')
        for response in ({'offRecord': False}, {}, {'offRecord': True, 'sessionId': 'different-root'}):
            self.client.call.return_value = response
            self.provider.handle_tool_call('penny_edit', {'entityType': 'session', 'record': 'off'})
            self.assertFalse(self.provider._off_record)
            self.assertTrue(self.provider._outbox.oldest() is not None)
        self.assertFalse((Path(self.home.name) / 'penny' / 'off_record.json').exists())

    def test_sender_checks_new_persisted_marker_before_delivery(self):
        self.ready()
        self.tick(1, 'synthetic pending prompt')
        self.provider.sync_turn('synthetic pending prompt', 'synthetic reply')
        plugin.penny_state.mark_off_record(self.home.name, 'session-a')
        self.assertFalse(self.provider._off_record)
        self.assertTrue(self.provider._sender.send_once())
        self.assertTrue(self.provider._outbox.oldest() is None)
        self.request.assert_not_called()

    def test_slack_group_dm_is_not_a_sender_hint(self):
        self.ready(platform='slack')
        path = Path(self.home.name) / 'penny' / 'senders.json'
        for chat, expected in (('Gsynthetic', False), ('', False), ('Dsynthetic', True)):
            tokens = set_session_vars(platform='slack', chat_type='dm', chat_id=chat, user_id='owner')
            try:
                self.tick(1, 'synthetic slack prompt', author_id='owner')
            finally:
                clear_session_vars(tokens)
            self.assertEqual(path.exists(), expected)
        self.assertTrue(json.loads(path.read_text()) == ['slack:owner'])

    def test_recorded_background_query_is_scrubbed_and_sent_once(self):
        self.ready()
        self.client.call.side_effect = lambda name, args: {'global': []} if name == 'penny_session_start' else []
        fixtures.SessionPromptTests.run_worker(self)
        self.provider._jobs.join()
        self.client.call.reset_mock()
        raw = 'Recall password="synthetic" from the earlier decision'
        self.tick(1, raw)
        for _ in range(10):
            self.provider.queue_prefetch(raw)
        self.provider._jobs.join()
        calls = [call.args for call in self.client.call.call_args_list if call.args[0] == 'penny_read']
        self.assertTrue(calls == [('penny_read', {'target': 'search',
            'query': 'Recall [REDACTED] from the earlier decision', 'limit': 5, 'graphTraversal': False})])
