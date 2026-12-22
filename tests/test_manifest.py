from pathlib import Path
import unittest
from pm.plugin_declarations import read_native_manifest
from hermes_cli.plugin_oauth import parse_oauth_clients, oauth_admission_problems

ROOT = Path(__file__).resolve().parents[1]

class ManifestTests(unittest.TestCase):
    def test_oauth_manifest(self):
        manifest = read_native_manifest(ROOT / "plugin.yaml")
        clients, problems = parse_oauth_clients(manifest)
        self.assertEqual(problems, [])
        self.assertEqual([client.id for client in clients], ["mypenny"])
        self.assertEqual(oauth_admission_problems(manifest, ROOT), [])
        self.assertEqual(manifest["version"], "0.2.0")
        self.assertEqual(manifest["requires_hermes"], ">=0.22.3")
        self.assertEqual(manifest["optional_env"], ["PENNY_OAUTH_CLIENT_ID"])
        self.assertEqual(manifest["kind"], "exclusive")
        self.assertEqual(manifest["python_dependencies"], [])
        self.assertEqual(manifest["platforms"], ["linux", "macos"])
