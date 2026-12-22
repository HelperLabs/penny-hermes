"""Turns that finish before Penny has answered session start: kept, bounded, and delivered once."""
import importlib
import json
import logging
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch

import test_provider as fixtures
from hermes_cli.plugin_provider_requests import ProviderNotSignedIn, ProviderResponse

plugin = fixtures.plugin
SCALE = .02  # One fake second. The client's 8-second timeout becomes 160 ms.


class SlowServer:
    """Transport double that honours the client's timeout and drops repeated batch ids, as Penny does."""

    def __init__(self, tag='account-a', delay=0, down=0):
        self.tag, self.delay, self.down = tag, delay, down
        self.starts, self.posts, self.stored = 0, [], {}
        self.signed_out = False
        self.lose_replies = 0
        self.release = threading.Event()  # Ends every wait when the test is over.

    def wait(self, seconds, timeout):
        self.release.wait(min(seconds, timeout) * SCALE)
        if seconds >= timeout or self.release.is_set():
            raise TimeoutError()

    def __call__(self, provider, method, url, *, json, headers, timeout):
        if self.signed_out:
            raise ProviderNotSignedIn('synthetic')
        if url.endswith('/api/ingestTranscript'):
            self.posts.append(json['batchId'])
            if json['accountTag'] != self.tag:
                return self.reply({'error': 'account_mismatch'}, 409)
            self.stored.setdefault(json['batchId'], json)
            if self.lose_replies:
                self.lose_replies -= 1
                raise TimeoutError()
            return self.reply({'ok': True})
        if json['method'] == 'initialize':
            self.starts += 1
            self.wait(timeout if self.starts <= self.down else self.delay, timeout)
            return self.rpc(json, {'protocolVersion': '2025-03-26'})
        if json['method'] == 'notifications/initialized':
            return ProviderResponse(202, {}, b'')
        value = ({'global': [], 'meta': {'accountTag': self.tag}}
                 if json['params']['name'] == 'penny_session_start' else [])
        return self.rpc(json, {'structuredContent': {'value': value}})

    def rpc(self, request, result):
        return self.reply({'jsonrpc': '2.0', 'id': request['id'], 'result': result})

    @staticmethod
    def reply(body, status=200):
        return ProviderResponse(status, {}, json.dumps(body).encode())

    def texts(self):
        return [batch['messages'][0]['content'] for batch in self.stored.values()]


class SlowStartTests(unittest.TestCase):
    setUp = fixtures.ProviderTests.setUp

    def start(self, server, session='session-a', **kwargs):
        """Start a real provider, with its own worker and sender threads, against the fake server."""
        self.request.side_effect = server
        self.addCleanup(server.release.set)
        for name, value in (('_IDENTITY_RETRY_SECONDS', 1 * SCALE), ('_IDENTITY_RETRY_MAX_SECONDS', 4 * SCALE)):
            patcher = patch.object(plugin, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        provider = plugin.PennyMemoryProvider()
        self.addCleanup(provider.shutdown)
        provider.initialize(session, hermes_home=self.home.name, platform='cli', agent_context='primary', **kwargs)
        return provider

    def turn(self, provider, number, text):
        provider.on_turn_start(number, text)
        before = time.monotonic()
        provider.sync_turn(text, f'reply to {text}')
        self.assertLess(time.monotonic() - before, .1, 'capture must never wait for the server')

    def until(self, condition, seconds=4):
        deadline = time.monotonic() + seconds
        while not condition() and time.monotonic() < deadline:
            time.sleep(.01)
        return condition()

    def settle(self):
        time.sleep(.5)  # Long enough for a second delivery to show up.

    def on_disk(self):
        return [json.loads(path.read_text()) for path in
                sorted((Path(self.home.name) / 'penny' / 'outbox').glob('*.json'))]

    def test_slow_but_within_the_limit_delivers_the_first_turn_once(self):
        server = SlowServer(delay=7)
        provider = self.start(server)
        self.turn(provider, 1, 'first')
        self.assertTrue(self.until(lambda: server.stored), 'the first turn was lost')
        self.settle()
        self.assertEqual(server.texts(), ['first'])
        self.assertEqual(len(server.posts), 1)
        self.assertEqual(server.starts, 1)

    def test_over_the_limit_is_retried_and_delivers_in_order_once(self):
        server = SlowServer(down=3)
        provider = self.start(server)
        self.turn(provider, 1, 'first')
        self.turn(provider, 2, 'second')
        self.assertTrue(self.until(lambda: len(server.stored) == 2), 'turns were lost after a timed-out start')
        self.turn(provider, 3, 'third')
        self.assertTrue(self.until(lambda: len(server.stored) == 3))
        self.settle()
        self.assertEqual(server.texts(), ['first', 'second', 'third'])
        self.assertEqual(len(server.posts), 3)
        self.assertEqual(server.starts, 4)

    def test_a_lost_reply_resends_the_same_batch_id(self):
        server = SlowServer(down=1)
        server.lose_replies = 1
        sender = importlib.import_module(plugin.__name__ + '.penny_sender')
        with patch.object(sender.time, 'sleep'):
            provider = self.start(server)
            self.turn(provider, 1, 'first')
            self.assertTrue(self.until(lambda: len(server.posts) == 2))
        self.assertEqual(server.posts, ['session-a:1'] * 2)
        self.assertEqual(server.texts(), ['first'])

    def test_a_server_that_never_answers_cannot_hang_hermes(self):
        server = SlowServer(delay=10**6)
        with self.assertLogs(plugin._log, level=logging.WARNING) as logs:
            provider = self.start(server)
            self.turn(provider, 1, 'private-text')
            self.turn(provider, 2, 'private-text-two')
            before = time.monotonic()
            provider.on_session_end([])
            self.assertLess(time.monotonic() - before, 5)
            before = time.monotonic()
            provider.shutdown()
            self.assertLess(time.monotonic() - before, 2.5)
        self.assertEqual(server.posts, [])
        # No account has ever been confirmed here, so nothing could safely be left for a later run.
        self.assertEqual(self.on_disk(), [])
        self.assertIn('dropped=2', ' '.join(logs.output))
        self.assertNotIn('private-text', ' '.join(logs.output))

    def test_closing_gives_a_first_run_the_flush_window_to_deliver(self):
        server = SlowServer(down=2)
        provider = self.start(server)
        self.turn(provider, 1, 'first')
        provider.on_session_end([])
        provider.shutdown()
        self.assertEqual(server.texts(), ['first'])

    def close_while_waiting(self):
        """One good run on account-a, then a run whose server never answers."""
        first = self.start(SlowServer())
        self.assertTrue(self.until(lambda: first._account_tag))
        first.shutdown()
        second = self.start(SlowServer(delay=10**6), session='session-b')
        self.turn(second, 1, 'waiting')
        second.shutdown()
        self.assertEqual([batch['accountTag'] for batch in self.on_disk()], ['account-a'])

    def test_closing_while_waiting_keeps_the_turn_for_the_next_run(self):
        self.close_while_waiting()
        server = SlowServer(down=1)
        self.start(server, session='session-c')
        self.assertTrue(self.until(lambda: server.stored), 'the turn did not survive a restart')
        self.settle()
        self.assertEqual(server.texts(), ['waiting'])
        self.assertEqual(server.posts, ['session-b:1'])
        self.assertEqual(self.on_disk(), [])

    def test_a_kept_turn_never_reaches_another_account(self):
        self.close_while_waiting()
        server = SlowServer(tag='account-b')
        provider = self.start(server, session='session-c')
        self.assertTrue(self.until(lambda: not self.on_disk()))
        self.assertEqual(server.posts, [])
        self.turn(provider, 1, 'new account')
        self.assertTrue(self.until(lambda: server.stored))
        self.assertEqual(server.texts(), ['new account'])

    def test_sign_out_discards_turns_whose_account_was_never_confirmed(self):
        server = SlowServer(down=1)
        provider = self.start(server)
        self.turn(provider, 1, 'whose')
        server.signed_out = True
        self.assertTrue(self.until(lambda: provider._signed_in is False))
        server.signed_out, server.tag = False, 'account-b'
        provider._call(provider._client, 'penny_session_start', {'tz': 'UTC'})
        self.assertEqual(provider._account_tag, 'account-b')
        self.settle()
        self.assertEqual(server.posts, [])
        self.assertEqual(self.on_disk(), [])


class WaitingTurnTests(unittest.TestCase):
    """The same rules without threads, where the clock and the account can be set exactly."""
    setUp = fixtures.ProviderTests.setUp
    initialize = fixtures.ProviderTests.initialize
    tick = fixtures.CaptureHookTests.tick

    def capture(self, number, text):
        self.tick(number, text)
        self.provider.sync_turn(text, 'reply')

    def learn(self, tag):
        self.client.call.return_value = {'global': [], 'meta': {'accountTag': tag}}
        self.provider._call(self.provider._client, 'penny_session_start', {'tz': 'UTC'})

    def queued(self):
        return [json.loads(path.read_text())['messages'][0]['content'] for path in
                sorted((Path(self.home.name) / 'penny' / 'outbox').glob('*.json'))]

    def test_off_record_discards_waiting_turns_of_that_session(self):
        self.initialize()
        self.capture(1, 'secret')
        self.provider._mark_off_record('session-a')
        self.learn('account-a')
        self.assertEqual(self.queued(), [])

    def test_size_limit_drops_the_oldest(self):
        self.initialize()
        with patch.object(plugin, '_MAX_WAITING_BYTES', 3000):
            with self.assertLogs(plugin._log, level='WARNING') as logs:
                for number in range(1, 5):
                    self.capture(number, f'{number}' * 1000)
        self.assertIn('dropped=1', ' '.join(logs.output))
        self.learn('account-a')
        self.assertEqual([text[0] for text in self.queued()], ['3', '4'])

    def test_age_limit_drops_what_waited_too_long(self):
        self.initialize()
        self.capture(1, 'old')
        now = time.monotonic()
        with patch.object(plugin.time, 'monotonic', return_value=now + plugin._MAX_WAITING_SECONDS + 1):
            self.capture(2, 'new')
            self.learn('account-a')
        self.assertEqual(self.queued(), ['new'])

    def test_a_turn_begun_under_one_account_never_moves_to_the_next(self):
        self.initialize()
        self.learn('account-a')
        self.tick(1, 'began under a')
        self.provider._account_tag = None  # What the sender does after a 409 from Penny.
        self.provider.sync_turn('began under a', 'reply')
        self.capture(2, 'began unknown')
        self.learn('account-b')
        box = self.provider._outbox
        self.assertEqual((box.oldest()['messages'][0]['content'], box.oldest()['accountTag']),
                         ('began under a', 'account-a'))
        self.assertTrue(self.provider._sender.send_once())  # The sender drops it: this is account-b.
        self.assertEqual(self.queued(), ['began unknown'])
        self.assertEqual(box.oldest()['accountTag'], 'account-b')

    def test_local_delegation_waits_too(self):
        self.initialize()
        self.provider.on_delegation('task', 'result')
        self.learn('account-a')
        self.assertEqual(len(self.queued()), 1)

    def test_a_failed_disk_write_keeps_the_turn_waiting(self):
        self.initialize()
        self.capture(1, 'first')
        with patch.object(self.provider._outbox, 'append', side_effect=OSError('disk full')):
            self.learn('account-a')
        self.assertEqual(self.provider._account_tag, 'account-a')
        self.assertEqual(self.queued(), [])
        self.capture(2, 'second')
        self.assertEqual(self.queued(), ['first', 'second'])

    def test_remembered_account_is_private_and_unreadable_state_is_ignored(self):
        self.initialize()
        self.learn('account-a')
        path = Path(self.home.name) / 'penny' / 'account.json'
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(path.read_text()), {'accountTag': 'account-a'})
        for text in ('{broken', '[]', '{"accountTag": 7}', '{"accountTag": ""}'):
            path.write_text(text)
            self.assertIsNone(plugin.penny_state.load_account(self.home.name))


if __name__ == '__main__':
    unittest.main()
