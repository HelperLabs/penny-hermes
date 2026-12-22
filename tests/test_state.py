"""Offline checks for durable compression privacy boundaries."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_provider import plugin

state = plugin.penny_state


class LineageStateTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory(prefix='penny-lineage-test-')
        self.addCleanup(self.home.cleanup)
        self.directory = Path(self.home.name) / 'penny'

    def test_compression_chain_is_private_and_resolves_after_reload(self):
        state.remember_lineage(self.home.name, 'child', 'root')
        state.remember_lineage(self.home.name, 'grandchild', 'child')
        lineage = state.load_lineage(self.home.name)
        self.assertEqual(state.resolve_root(lineage, 'grandchild'), 'root')
        self.assertEqual(lineage, {'child': 'root', 'grandchild': 'root'})
        self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.directory / 'lineage.json').stat().st_mode & 0o777, 0o600)

    def test_failed_atomic_replace_keeps_previous_lineage(self):
        state.remember_lineage(self.home.name, 'child', 'root')
        before = (self.directory / 'lineage.json').read_bytes()
        with patch.object(state.os, 'replace', side_effect=OSError('synthetic failure')):
            with self.assertRaises(OSError):
                state.remember_lineage(self.home.name, 'grandchild', 'child')
        self.assertEqual((self.directory / 'lineage.json').read_bytes(), before)
        self.assertEqual([p.name for p in self.directory.iterdir()], ['lineage.json'])

    def test_full_lineage_keeps_existing_boundaries_and_refuses_unknown_sessions(self):
        with patch.object(state, '_MAX_LINEAGE', 2):
            state.remember_lineage(self.home.name, 'child', 'root')
            state.remember_lineage(self.home.name, 'grandchild', 'child')
            before = (self.directory / 'lineage.json').read_bytes()
            with self.assertRaises(ValueError):
                state.remember_lineage(self.home.name, 'overflow', 'grandchild')
            lineage = state.load_lineage(self.home.name)
            self.assertEqual(len(lineage), 2)
            self.assertEqual(state.resolve_root(lineage, 'grandchild'), 'root')
            with self.assertRaises(ValueError):
                state.resolve_root(lineage, 'overflow')
            self.assertEqual((self.directory / 'lineage.json').read_bytes(), before)

    def test_malformed_and_cyclic_lineage_fail_closed(self):
        state.private_directory(self.home.name)
        path = self.directory / 'lineage.json'
        for value in ([], {'child': 1}, {'child': ''}):
            path.write_text(json.dumps(value))
            with self.assertRaises(ValueError):
                state.load_lineage(self.home.name)
        path.write_text('{')
        with self.assertRaises(ValueError):
            state.load_lineage(self.home.name)
        with self.assertRaises(ValueError):
            state.resolve_root({'child': 'root', 'root': 'child'}, 'child')
