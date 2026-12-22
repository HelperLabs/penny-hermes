"""Capture tests use synthetic content and never echo message bodies."""
import importlib
from pathlib import Path
import sys
import types
import unittest

package = sys.modules.setdefault('penny_p7_tests', types.ModuleType('penny_p7_tests'))
package.__path__ = [str(Path(__file__).resolve().parents[1])]


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.capture = importlib.import_module('penny_p7_tests.penny_capture')

    def test_current_turn_preserves_order_and_scrubs_every_content(self):
        secret = 'mpt_' + 'a' * 40
        rows = [{'role': 'tool', 'content': 'old'}, {'role': 'user'},
                {'role': 'assistant', 'tool_calls': [
                    {'function': {'name': 'first', 'arguments': secret}},
                    {'function': {'name': 'second', 'arguments': secret}}]},
                {'role': 'tool', 'content': 'one ' + secret},
                {'role': 'tool', 'content': 'two ' + secret}]
        result = self.capture.turn_messages(secret, secret, rows, now_ms=123)
        self.assertEqual([r['role'] for r in result], ['user', 'tool', 'tool', 'tool', 'tool', 'assistant'])
        self.assertTrue([r['content'] for r in result] == ['[REDACTED]', 'first [REDACTED]',
            'second [REDACTED]', 'one [REDACTED]', 'two [REDACTED]', '[REDACTED]'])
        self.assertTrue(all(r['timestamp'] == 123 for r in result))

    def test_tool_cut_is_4000_plus_marker_after_scrub(self):
        result = self.capture.turn_messages('u', 'a', [{'role': 'tool', 'content': 'x' * 10000}], now_ms=1)
        self.assertTrue(result[1]['content'] == 'x' * 4000 + '… [cut]')
        text = 'x' * 3990 + 'mpt_' + 'a' * 100
        result = self.capture.turn_messages('u', 'a', [{'role': 'tool', 'content': text}], now_ms=1)
        self.assertTrue(result[1]['content'] == 'x' * 3990 + '[REDACTED]')

    def test_no_transcript_keeps_full_user_and_assistant(self):
        result = self.capture.turn_messages('x' * 5000, 'a', None, now_ms=2)
        self.assertEqual([r['role'] for r in result], ['user', 'assistant'])
        self.assertEqual(len(result[0]['content']), 5000)

    def test_delegation_scrubs_and_caps_one_tool_message(self):
        secret = 'mpt_' + 'a' * 40
        result = self.capture.delegation_message(secret, secret)
        self.assertEqual(result['role'], 'tool')
        self.assertTrue(result['content'] == '[delegation] task: [REDACTED]\nresult: [REDACTED]')
        self.assertEqual(len(self.capture.delegation_message('x' * 10000, 'r')['content']), 4007)

    def test_batch_id_is_stable_bounded_and_turn_specific(self):
        self.assertEqual(self.capture.batch_id('root', 2), 'root:2')
        value = self.capture.batch_id('r' * 1000, 123)
        self.assertLess(len(value), 128)
        self.assertEqual(value, self.capture.batch_id('r' * 1000, 123))
        self.assertNotEqual(value, self.capture.batch_id('r' * 1000, 124))
