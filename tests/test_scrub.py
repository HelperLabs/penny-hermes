"""Credential pattern parity; every credential here is deliberately synthetic."""
import unittest
import importlib
import sys
import types
from pathlib import Path

# Load pure modules in a package namespace without running provider startup.
package = sys.modules.setdefault("penny_p5_tests", types.ModuleType("penny_p5_tests"))
package.__path__ = [str(Path(__file__).resolve().parents[1])]

scrub = importlib.import_module("penny_p5_tests.penny_scrub").scrub


class ScrubTests(unittest.TestCase):
    def test_every_pattern_positive_and_negative(self):
        cases = [
            ('anthropic', 'sk-ant-' + 'a' * 20, 'sk-ant-' + 'a' * 19),
            ('openai', 'sk-' + 'a' * 20, 'sk-' + 'a' * 19),
            ('perplexity', 'pplx-' + 'a' * 20, 'pplx-' + 'a' * 19),
            ('bearer', 'Bearer ' + 'x' * 20, 'Bearer ' + 'x' * 19),
            ('convex_admin', 'convex-self-hosted|a', 'convex-self-hosted|'),
            ('generic', 'api_key="' + 'a' * 16 + '"', 'api_key="' + 'a' * 15 + '"'),
            ('jwt', 'eyJ' + 'a' * 10 + '.' + 'b' * 10 + '.' + 'c' * 10,
             'eyJ' + 'a' * 9 + '.' + 'b' * 10 + '.' + 'c' * 10),
            ('password', 'password="aaaa"', 'password="aaa"'),
            ('private', '-----BEGIN PRIVATE KEY-----\nsynthetic\n-----END PRIVATE KEY-----',
             '-----BEGIN PUBLIC KEY-----\nsynthetic\n-----END PUBLIC KEY-----'),
            ('github', 'ghp_' + 'a' * 36, 'ghp_' + 'a' * 35),
            ('fine_grained', 'github_pat_' + 'a' * 22, 'github_pat_' + 'a' * 21),
            ('project', 'sk-proj-' + 'a' * 20, 'sk-proj-' + 'a' * 19),
            ('openrouter', 'sk-or-' + 'a' * 20, 'sk-or-' + 'a' * 19),
            ('aws_id', 'AKIA' + 'A' * 16, 'AKIA' + 'A' * 15),
            ('aws_secret', 'aws_secret_access_key = ' + 'a' * 40,
             'aws_secret_access_key = ' + 'a' * 39),
            ('slack', 'xoxb-111-aaa', 'xoxb-abc-aaa'),
            ('connection', 'postgres://synthetic:synthetic@db.invalid/app', 'https://db.invalid/app'),
            ('plane', 'plane_api_' + 'a' * 20, 'plane_api_' + 'a' * 19),
            ('deploy', 'prod:synthetic|' + 'a' * 20, 'prod:synthetic|' + 'a' * 19),
            ('openssh', '-----BEGIN OPENSSH PRIVATE KEY-----\nsynthetic\n-----END OPENSSH PRIVATE KEY-----',
             '-----BEGIN OPENSSH PUBLIC KEY-----\nsynthetic\n-----END OPENSSH PUBLIC KEY-----'),
            ('penny', 'mpt_' + 'a' * 40, 'mpt_' + 'a' * 39),
        ]
        for label, positive, negative in cases:
            with self.subTest(pattern=label):
                self.assertTrue(scrub(positive) == '[REDACTED]', 'positive pattern mismatch')
                self.assertTrue(scrub(negative) == negative, 'negative pattern mismatch')

    def test_json_shaped_secrets_are_redacted(self):
        # Hermes tool arguments are JSON; the key's closing quote sits before the colon.
        for key in ("password", "passwd", "pwd", "api_key", "apiKey", "secret_key",
                    "aws_secret_access_key", "client_secret", "access_token", "refresh_token"):
            with self.subTest(key=key):
                text = f'write_file {{"path": "a.txt", "{key}": "synthetic-value-zzzz"}}'
                result = scrub(text)
                self.assertNotIn("synthetic-value-zzzz", result)
                self.assertIn('"path": "a.txt"', result)
        self.assertEqual(scrub("the password field is required"), "the password field is required")
        self.assertEqual(scrub('{"password": ""}'), '{"password": ""}')

    def test_variants_global_replacement_and_order(self):
        variants = [
            *(prefix + 'a' * 36 for prefix in ('ghp_', 'gho_', 'ghu_', 'ghs_', 'ghr_')),
            *(prefix + '="' + 'a' * 16 + '"' for prefix in ('API-KEY', 'apikey', 'SECRET_KEY')),
            *(prefix + "='aaaa'" for prefix in ('PASSWORD', 'passwd', 'pwd')),
            *(f'-----BEGIN {kind}PRIVATE KEY-----\nsynthetic\n-----END {kind}PRIVATE KEY-----'
              for kind in ('ENCRYPTED ', 'RSA ', 'EC ', 'DSA ')),
            *(scheme + '://synthetic:synthetic@db.invalid/app' for scheme in
              ('postgresql', 'mysql', 'mongodb', 'mongodb+srv', 'redis', 'amqp', 'POSTGRES')),
            *(prefix + ':synthetic|' + 'a' * 20 for prefix in ('prod', 'dev', 'preview')),
            'secret_access_key: ' + 'a' * 40,
            *('xox' + kind + '-111-aaa' for kind in 'bpsar'),
        ]
        for index, value in enumerate(variants):
            with self.subTest(variant=index):
                self.assertTrue(scrub(value + ' ' + value) == '[REDACTED] [REDACTED]')
        self.assertTrue(scrub('Bearer sk-ant-' + 'a' * 30) == 'Bearer [REDACTED]')
        self.assertTrue(scrub('hello world, this is fine') == 'hello world, this is fine')

    def test_javascript_boundaries_whitespace_and_case(self):
        self.assertTrue(scrub('éAKIA' + 'A' * 16 + 'é') == 'é[REDACTED]é')
        self.assertTrue(scrub('xAKIA' + 'A' * 16) == 'xAKIA' + 'A' * 16)
        self.assertTrue(scrub('Bearer\ufeff' + 'a' * 20) == '[REDACTED]')
        self.assertTrue(scrub('Bearer\u0085' + 'a' * 20) == 'Bearer\u0085' + 'a' * 20)
        value = 'apıkey=' + 'a' * 20
        self.assertTrue(scrub(value) == value)

    def test_password_length_counts_utf16_units(self):
        self.assertTrue(scrub('password="😀😀"') == '[REDACTED]')
        self.assertTrue(scrub('password="😀"') == 'password="😀"')
