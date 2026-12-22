"""Offline CLI contract, using only synthetic profile data."""
import argparse
from contextlib import redirect_stdout
import importlib
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = 'penny_cli_tests'
package = sys.modules.setdefault(PACKAGE, types.ModuleType(PACKAGE))
package.__path__ = [str(ROOT)]


class CliTests(unittest.TestCase):
    def setUp(self):
        self.cli = importlib.import_module(PACKAGE + '.cli')
        self.temp = tempfile.TemporaryDirectory(prefix='penny-cli-')
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.config = importlib.import_module(PACKAGE + '.penny_config')
        self.senders = importlib.import_module(PACKAGE + '.penny_senders')
        self.outbox = importlib.import_module(PACKAGE + '.penny_outbox')

    def run_command(self, command, secret=''):
        parser = argparse.ArgumentParser(prog='hermes penny')
        self.cli.register_cli(parser)
        args = parser.parse_args(command.split())
        output = io.StringIO()
        with patch.dict(os.environ, {'HERMES_HOME': str(self.home)}), \
                patch('agent.secret_scope.get_secret', return_value=secret) as get_secret, \
                patch('socket.socket', side_effect=AssertionError('Network forbidden')), \
                patch('socket.create_connection', side_effect=AssertionError('Network forbidden')), \
                patch.object(self.cli.time, 'time', return_value=1000), \
                redirect_stdout(output):
            args.func(args)
        return output.getvalue(), get_secret

    def assert_setup(self, output):
        self.assertIn('hermes memory setup', output)
        self.assertIn('choose penny from the list', output)
        self.assertNotIn('hermes memory setup penny', output)
        self.assertIn('hermes auth add penny:mypenny', output)
        self.assertIn('hermes auth status penny:mypenny', output)

    def test_empty_profile_status_and_sign_in_instructions(self):
        output, lookup = self.run_command('status')
        for line in ('capture: on', 'tools: default', 'owner_ids: 0',
                     'PENNY_OAUTH_CLIENT_ID set: no', 'Outbox size: 0 bytes',
                     'Oldest batch age: none'):
            self.assertIn(line, output)
        self.assert_setup(output)
        lookup.assert_called_once_with('PENNY_OAUTH_CLIENT_ID')
        self.assertNotIn('signed in: yes', output.lower())
        self.assertNotIn('Warning:', output)
        self.assertNotRegex(output, r'[A-Za-z0-9_-]{32,}')

    def test_status_reports_local_state_and_only_outbox_metadata(self):
        sentinel = 'synthetic_private_value_' + 'X' * 48
        self.config.save(self.home, {'capture': 'off', 'tools': 'compact',
                                    'owner_ids': ['telegram:123', 'discord:456']})
        self.senders.record(self.home, 'telegram', '123')
        box = self.outbox.Outbox(self.home)
        box.append({'batchId': sentinel, 'sessionId': sentinel,
                    'projectKey': sentinel, 'accountTag': sentinel,
                    'messages': [{'role': 'user', 'content': sentinel, 'timestamp': 880000}],
                    'attempts': 0})
        (self.home / 'config.yaml').write_text(
            'mcp_servers:\n  penny:\n    url: https://app.mypenny.ai/mcp\n')
        output, lookup = self.run_command('status', secret=sentinel)
        for line in ('capture: off', 'tools: compact', 'owner_ids: 2',
                     'PENNY_OAUTH_CLIENT_ID set: yes',
                     f'Outbox size: {box.size_bytes()} bytes', 'Oldest batch age: 120 seconds',
                     'telegram:123', 'Warning:', 'MCP'):
            self.assertIn(line, output)
        self.assert_setup(output)
        lookup.assert_called_once_with('PENNY_OAUTH_CLIENT_ID')
        self.assertNotIn(sentinel, output)
        self.assertNotRegex(output, r'[A-Za-z0-9_-]{32,}')

    def test_senders_lists_recent_pairs_and_owner_rule(self):
        for index in range(7):
            self.senders.record(self.home, 'telegram', str(index))
        output, lookup = self.run_command('senders')
        for index in range(2, 7):
            self.assertIn(f'telegram:{index}', output)
        self.assertNotIn('telegram:0', output)
        self.assertNotIn('telegram:1', output)
        self.assertIn('owner_ids decides whose messages Penny reads', output)
        self.assertIn('platform:id', output)
        lookup.assert_not_called()

    def test_senders_missing_or_malformed_file_has_safe_empty_output(self):
        directory = self.home / 'penny'
        directory.mkdir()
        path = directory / 'senders.json'
        for text in (None, '{private malformed data', '{}', '[42]', '[]'):
            if text is not None:
                path.write_text(text)
            with self.subTest(text=text):
                output, _ = self.run_command('senders')
                self.assertIn('No recent gateway senders', output)
                self.assertNotIn('private malformed data', output)

    def test_invalid_config_is_reported_without_echoing_private_data(self):
        directory = self.home / 'penny'
        directory.mkdir()
        sentinel = 'synthetic_private_value_' + 'X' * 48
        (directory / 'config.json').write_text(json.dumps({'capture': sentinel}))
        output, _ = self.run_command('status')
        self.assertIn('Penny settings could not be read', output)
        self.assert_setup(output)
        self.assertNotIn(sentinel, output)

    def test_status_empty_messages_and_future_timestamp(self):
        box = self.outbox.Outbox(self.home)
        batch = {'batchId': 'b', 'sessionId': 's', 'projectKey': 'chat://hermes/s',
                 'accountTag': None, 'messages': [], 'attempts': 0}
        box.append(batch)
        output, _ = self.run_command('status')
        self.assertIn('Oldest batch age: unknown', output)
        batch['messages'] = [{'role': 'user', 'content': 'synthetic', 'timestamp': 2000000}]
        box.append(batch)
        output, _ = self.run_command('status')
        self.assertIn('Oldest batch age: 0 seconds', output)


if __name__ == '__main__':
    unittest.main()
