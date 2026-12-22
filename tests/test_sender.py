"""Sender delivery and isolation with real disk queue and scripted HTTP transport."""
import importlib
import threading
import unittest
from unittest.mock import patch

import test_provider as fixtures
from hermes_cli.plugin_provider_requests import ProviderNotSignedIn, ProviderResponse

plugin = fixtures.plugin


class SenderTests(unittest.TestCase):
    setUp = fixtures.ProviderTests.setUp
    initialize = fixtures.ProviderTests.initialize

    def ready(self, replies):
        self.assertTrue((fixtures.ROOT / 'penny_sender.py').exists(), 'P8 sender is missing')
        self.module = importlib.import_module(plugin.__name__ + '.penny_sender')
        self.initialize()
        self.provider._signed_in = True
        self.provider._account_tag = 'a'
        self.sent = []
        self.replies = iter(replies)
        def request(method, url, *, json, headers, timeout):
            self.sent.append(json)
            answer = next(self.replies)
            if isinstance(answer, Exception):
                raise answer
            status, response_headers, body = answer
            return ProviderResponse(status, response_headers, __import__('json').dumps(body).encode())
        self.provider._client = plugin.PennyClient(request=request)
        return self.provider._sender

    def batch(self, id='root:1', session='root', tag='a', count=2):
        batch = {'batchId': id, 'sessionId': session, 'projectKey': 'chat://hermes/' + session,
                 'accountTag': tag, 'attempts': 0,
                 'messages': [{'role': 'user', 'content': 'private-message', 'timestamp': 1}] * count}
        self.provider._outbox.append(batch)
        return batch

    def test_success_and_duplicate_remove_file(self):
        sender = self.ready([(200, {}, {}), (200, {}, {'duplicate': True})])
        for i in range(2):
            self.batch(id=f'root:{i}')
            sender.send_once()
            self.assertIsNone(self.provider._outbox.oldest())
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(set(self.sent[0]), {'sessionId', 'projectKey', 'batchId', 'messages', 'accountTag'})
        self.assertTrue(self.sent[0]['accountTag'] == 'a')

    def test_off_record_drops_other_batches_and_blocks_future_capture_only_for_root(self):
        sender = self.ready([(200, {}, {'offRecord': True})])
        self.batch(session='session-a')
        self.batch(id='root:2', session='session-a')
        self.batch(id='other:1', session='other')
        sender.send_once()
        self.assertEqual(self.provider._outbox.oldest()['sessionId'], 'other')
        self.provider._outbox.drop_session('other')
        self.provider.on_turn_start(1, 'later')
        self.provider.sync_turn('later', 'reply')
        self.assertIsNone(self.provider._outbox.oldest())
        self.provider.on_session_switch('new', reset=True)
        self.provider.on_turn_start(1, 'new turn')
        self.provider.sync_turn('new turn', 'reply')
        self.assertEqual(self.provider._outbox.oldest()['sessionId'], 'new')

    def test_413_splits_with_distinct_stable_ids_then_delivers(self):
        sender = self.ready([(413, {}, {}), (200, {}, {}), (200, {}, {})])
        self.batch(count=4)
        sender.send_once()
        sender.send_once()
        sender.send_once()
        self.assertIsNone(self.provider._outbox.oldest())
        self.assertEqual([len(x['messages']) for x in self.sent], [4, 2, 2])
        self.assertEqual(len({x['batchId'] for x in self.sent}), 3)
        self.assertTrue(all(len(x['batchId']) < 128 for x in self.sent))

    def test_413_single_message_is_dropped_and_counted(self):
        sender = self.ready([(413, {}, {})])
        self.batch(count=1)
        sender.send_once()
        self.assertIsNone(self.provider._outbox.oldest())
        self.assertEqual(sender.dropped_count, 1)

    def test_retry_after_is_honored_capped_and_file_retained(self):
        sender = self.ready([(429, {'Retry-After': '7'}, {}), (429, {'retry-after': '900'}, {}), (200, {}, {})])
        self.batch()
        with patch.object(self.module.time, 'sleep') as sleep:
            sender.send_once()
            sleep.assert_called_with(7)
            self.assertIsNotNone(self.provider._outbox.oldest())
            sender.send_once()
            sleep.assert_called_with(300)
            sender.send_once()
        self.assertIsNone(self.provider._outbox.oldest())

    def test_unknown_failures_back_off_without_logging_content(self):
        sender = self.ready([RuntimeError('private-note-query-response'), (500, {}, {'private-response': 'secret'}), (200, {}, {})])
        self.batch()
        with self.assertLogs(self.module.logger, level='WARNING') as logs, patch.object(self.module.time, 'sleep') as sleep:
            sender.send_once()
            sleep.assert_called_with(2)
            sender.send_once()
            sleep.assert_called_with(4)
        self.assertNotIn('private', ' '.join(logs.output))
        self.assertNotIn('secret', ' '.join(logs.output))
        sender.send_once()
        self.assertIsNone(self.provider._outbox.oldest())

    def test_signout_pauses_warns_once_resets_session_and_resumes_after_request(self):
        sender = self.ready([ProviderNotSignedIn('private-response'), (200, {}, {})])
        warnings = []
        self.provider._warning_callback = warnings.append
        self.batch()
        self.provider._client._session = 'old-mcp'
        sender.send_once()
        sender.send_once()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(warnings), 1)
        self.assertIsNone(self.provider._account_tag)
        self.assertIsNone(self.provider._client._session)
        self.assertIsNotNone(self.provider._outbox.oldest())
        # An explicit successful profile request restores identity, not a sender retry.
        with patch.object(self.provider._client, 'call', return_value={'meta': {'accountTag': 'a'}}):
            self.provider._call(self.provider._client, 'penny_session_start', {})
        sender.send_once()
        self.assertIsNone(self.provider._outbox.oldest())

    def test_http_401_clears_account_and_pauses(self):
        sender = self.ready([(401, {}, {'private-response': 'secret'})])
        self.batch()
        sender.send_once()
        sender.send_once()
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.provider._signed_in)
        self.assertIsNone(self.provider._account_tag)
        self.assertIsNotNone(self.provider._outbox.oldest())

    def test_account_mismatch_drops_without_network_and_counts(self):
        sender = self.ready([])
        self.batch(tag='b')
        sender.send_once()
        self.assertEqual(self.sent, [])
        self.assertIsNone(self.provider._outbox.oldest())
        self.assertEqual(sender.dropped_count, 1)

    def test_signed_out_unknown_identity_pauses_even_untagged_batches(self):
        sender = self.ready([(200, {}, {})])
        self.batch(tag=None)
        self.provider._signed_in = False
        self.provider._account_tag = None
        sender.send_once()
        self.assertEqual(self.sent, [])
        self.assertIsNone(self.provider._outbox.oldest())
        self.provider._signed_in = True
        sender.send_once()
        self.assertEqual(len(self.sent), 0)
        self.assertIsNone(self.provider._outbox.oldest())

    def test_untagged_legacy_batches_drop_and_count_without_network(self):
        sender = self.ready([])
        for index, tag in enumerate((None, "")):
            self.batch(id=f'legacy:{index}', tag=tag)
            self.provider._signed_in = False
            self.provider._account_tag = None
            sender.send_once()
            self.assertEqual(len(self.sent), 0)
            self.assertTrue(self.provider._outbox.oldest() is None)
            self.assertEqual(sender.dropped_count, index + 1)

    def test_untagged_off_record_batch_is_also_counted(self):
        sender = self.ready([])
        self.batch(tag=None)
        self.provider._off_record.add('root')
        sender.send_once()
        self.assertEqual(sender.dropped_count, 1)
        self.assertTrue(self.provider._outbox.oldest() is None)
        self.assertEqual(len(self.sent), 0)

    def test_server_account_mismatch_drops_resets_and_relearns_identity(self):
        sender = self.ready([(409, {}, {'error': 'account_mismatch'})])
        self.batch()
        # Model a completed startup, so recovery must enqueue a fresh profile job.
        self.provider._jobs.get_nowait()
        self.provider._jobs.task_done()
        self.provider._pending.clear()
        self.provider._completions.clear()
        self.provider._client._session = 'old-mcp'
        with patch.object(self.module.time, 'sleep') as sleep:
            sender.send_once()
        self.assertTrue(self.provider._outbox.oldest() is None)
        self.assertEqual(sender.dropped_count, 1)
        self.assertIsNone(self.provider._account_tag)
        self.assertIsNone(self.provider._client._session)
        sleep.assert_not_called()
        self.assertEqual(self.provider._jobs.qsize(), 1)
        # Run the real profile worker to prove identity can be learned again.
        with patch.object(self.provider._client, 'call', return_value={
                'global': [], 'meta': {'accountTag': '0123456789abcdef'}}):
            worker = threading.Thread(target=self.provider._run, daemon=True)
            worker.start()
            self.addCleanup(worker.join, 2)
            self.addCleanup(self.provider._stop.set)
            self.provider._jobs.join()
        self.assertTrue(self.provider._account_tag == '0123456789abcdef')

    def test_mismatch_relearns_identity_when_recall_queue_is_full(self):
        sender = self.ready([(409, {}, {'error': 'account_mismatch'})])
        self.provider._jobs.get_nowait()
        self.provider._jobs.task_done()
        self.provider._pending.clear()
        self.provider._completions.clear()
        self.provider._enqueue('search', 'first query', 'root')
        self.provider._enqueue('search', 'second query', 'root')
        self.batch()
        sender.send_once()
        learned = threading.Event()
        def call(name, args):
            if name == 'penny_session_start':
                learned.set()
                return {'global': [], 'meta': {'accountTag': '0123456789abcdef'}}
            return []
        with patch.object(self.provider._client, 'call', side_effect=call):
            worker = threading.Thread(target=self.provider._run, daemon=True)
            worker.start()
            self.addCleanup(worker.join, 2)
            self.addCleanup(self.provider._stop.set)
            self.assertTrue(learned.wait(1))
            self.provider._jobs.join()
        self.assertTrue(self.provider._account_tag == '0123456789abcdef')

    def test_invalid_account_tag_drops_and_counts_without_retry(self):
        sender = self.ready([(400, {}, {'error': 'invalid_account_tag'})])
        self.batch()
        with patch.object(self.module.time, 'sleep') as sleep:
            sender.send_once()
        self.assertTrue(self.provider._outbox.oldest() is None)
        self.assertEqual(sender.dropped_count, 1)
        sleep.assert_not_called()

    def test_tagged_batch_waits_for_identity_even_after_nonprofile_success(self):
        sender = self.ready([])
        self.batch()
        self.provider._account_tag = None
        sender.send_once()
        self.assertEqual(self.sent, [])
        self.assertIsNotNone(self.provider._outbox.oldest())

    def test_real_sender_flush_and_shutdown_preserve_undelivered_files(self):
        sender = self.ready([(200, {}, {})])
        self.batch()
        worker = threading.Thread(target=sender.run, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 1)
        self.addCleanup(self.provider._stop.set)
        self.assertTrue(self.provider.flush_now(.5))
        self.provider.shutdown()
        self.assertIsNone(self.provider._outbox.oldest())
        self.batch(id='undelivered')
        self.provider.shutdown()
        self.assertIsNotNone(self.provider._outbox.oldest())
