"""Ported recall-query cases, plus Hermes gating and JS/Python edge cases."""
import unittest
from unittest.mock import patch
import importlib
import sys
import types
from pathlib import Path

# Load pure modules in a package namespace without running provider startup.
package = sys.modules.setdefault("penny_p5_tests", types.ModuleType("penny_p5_tests"))
package.__path__ = [str(Path(__file__).resolve().parents[1])]

penny_query = importlib.import_module("penny_p5_tests.penny_query")
derive_search_query = penny_query.derive_search_query
MAX_QUERY_CHARS = penny_query.MAX_QUERY_CHARS
MIN_WORDS = penny_query.MIN_WORDS


def long(head):
    return (head + '\n\nThe rest of this message is background the search should never see, '
            'padded so the whole prompt clears the two hundred character threshold.')


class QueryTests(unittest.TestCase):
    def same(self, prompt, expected):
        self.assertTrue(derive_search_query(prompt) == expected, 'query mismatch')

    def test_short_and_skipped_prompts(self):
        self.assertEqual((MAX_QUERY_CHARS, MIN_WORDS), (200, 3))
        for index, prompt in enumerate(['ok', 'lgtm', 'yes', 'continue', 'looks good', 'commit',
                                       'fix it', '/help', '/review-pr 1685 please and thanks',
                                       'go ahead!!!', 'thank you :)', '']):
            with self.subTest(case=index):
                self.same(prompt, None)
        self.same('  How did we decide to bound the guidance cache TTL?  ',
                  'How did we decide to bound the guidance cache TTL?')
        prompt = 'How should we rotate ' + 'mpt_' + 'a' * 40 + ' ' + 'x' * 83 + '?'
        self.assertEqual(len(prompt), 150)
        self.same('  ' + prompt + '  ', prompt.replace('mpt_' + 'a' * 40, '[REDACTED]'))

    def test_hermes_gate_runs_first(self):
        with patch.object(penny_query, 'is_trivial_prompt', return_value=True) as gate:
            self.same('This would otherwise search', None)
            self.assertEqual(gate.call_count, 1)

    def test_boundary(self):
        at200 = 'a' * 10 + ' ' + 'b' * 10 + ' ' + 'c' * 178
        self.assertEqual(len(at200), 200)
        self.same(at200, at200)
        self.same('First sentence is the query. ' + 'x' * 172, 'First sentence is the query.')

    def test_prose_exceptions(self):
        heads = [
            'Update the plugin core, e.g. the Stop hook and the recall gate, before Friday.',
            'Do these in order: 1. fix recall 2. fix the shipper 3. open the PR.',
            '#1729 fails in CI because the drift gate cannot see the new args.',
            'Error: the stop hook exits 1 every turn since the upgrade, and nothing lands.',
        ]
        for index, head in enumerate(heads):
            with self.subTest(case=index):
                self.same(long(head), head)
        for abbreviation in ('i.e', 'etc', 'vs', 'cf', 'approx', 'incl', 'no', 'fig', 'A', '42'):
            head = 'Please consider ' + abbreviation + '. before changing the recall gate.'
            self.same(long(head) + ' More background.' * 10, head)

    def test_each_log_or_trace_rule(self):
        traces = [
            '    at handler (claudeCodeIngestion.ts:90:13)',
            'at async runMutation (index.js:1201:17)',
            '  File "ship.py", line 12, in main',
            'Traceback (most recent call last):',
            '#3  0x00007fff2a1b in objc_msgSend () at x.c:12',
            '    ... 42 more',
            '2026-10-02T21:14:07.118Z processing 412 new lines',
            '21:14:07 processing 412 new lines', '[WARN] cursor anchor mismatch',
            'npm ERR! code ELIFECYCLE',
            "TypeError: Cannot read properties of null (reading 'type')",
            'java.lang.NullPointerException: at Foo.bar',
            ' FAIL  tests/unit/case.test.ts > case', '      Tests  3 failed | 289 passed (292)',
        ]
        prose = 'The shipper broke after the rebase and I need to know why.'
        for index, trace in enumerate(traces):
            with self.subTest(rule=index):
                self.same(trace + '\n' + long(prose), prose)

    def test_pastes_and_fences(self):
        prose = 'Why does this paste break the recall hook on long prompts?'
        self.same('<pasted_content id="x">\n' + 'pasted line\n' * 30 + '</pasted_content>\n' + prose, prose)
        self.same('~~~\n' + 'fenced output line\n' * 20 + '~~~\n' + prose, prose)
        self.same('Fix this:\n```\n' + 'TypeError: boom\n    at a (a.ts:1:1)\n' * 10 + '```', None)
        self.same('Fix this:\n' + 'TypeError: boom\n    at a (a.ts:1:1)\n' * 10, None)
        self.same('```\n' + 'synthetic output line\n' * 30 + '```', None)
        head = 'The ingest tests started failing after the rebase onto the epic:'
        self.same(head + '\n```\n' + 'TypeError: boom\n' * 30 + '```\nWhat changed?', head)
        head = 'Stop hook keeps exiting 1 on this machine and nothing reaches the server'
        self.same(head + '\n2026-10-02T21:14:07.118Z processing\n[ERROR] ingest failed\n'
                  'Error: Transcript size cap exceeded (812044 > 800000 bytes)\n'
                  '    at handler (test.ts:90:13)\nnpm ERR! code ELIFECYCLE', head)

    def test_long_prose_and_word_boundary_fallback(self):
        head = 'Fix the three capture and recall defects in the coding plugin core.'
        self.same(head + ' Background on the request.' * 25, head)
        self.same(head + ' ' + 'x' * (600 - len(head) - 1), head)
        words = ' '.join('w' * ((i % 7) + 1) + str(i) for i in range(60))
        query = derive_search_query(words)
        self.assertTrue(query is not None and len(query) <= MAX_QUERY_CHARS)
        self.assertTrue(words.startswith(query) and words[len(query)] == ' ')
        prompt = ('Hi. I want the recall hook to keep working when I paste a long request, '
                  'because right now anything over two hundred characters gets no notes '
                  'at all and that is most of what I type when I am actually working.')
        query = derive_search_query(prompt)
        self.assertTrue(query.startswith('Hi. I want the recall hook') and len(query) <= 200)
        self.same('/security-review ' + 'context ' * 60, None)

    def test_scrub_before_cut(self):
        head = 'Here is the deploy key that broke the staging pipeline and the token that I rotated afterwards so please check it'
        self.same(head + '\n-----BEGIN RSA PRIVATE KEY-----\n' + 'a' * 140 +
                  '\n-----END RSA PRIVATE KEY-----', head + ' [REDACTED]')
        self.same(long('Rotate the key sk-ant-' + 'a' * 40 + ' before the demo tonight.'),
                  'Rotate the key [REDACTED] before the demo tonight.')
        head = 'Please check the deployment ' + 'word ' * 31
        self.assertTrue(len(head) < 200 < len(head + 'mpt_' + 'a' * 40))
        self.same(head + 'mpt_' + 'a' * 40, head + '[REDACTED]')

    def test_javascript_unicode_semantics(self):
        self.same('\ufeffPlease check this request\ufeff', 'Please check this request')
        self.same('Please\u0085check this', None)
        head = 'Please review this. '
        self.same(head + '😀' * 91, 'Please review this.')
        prompt = 'word ' + '😀' * 120 + ' tail'
        self.same(prompt, None)
