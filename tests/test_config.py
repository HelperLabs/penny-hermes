"""Settings persistence and the actual Hermes setup-schema boundary."""

import importlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "penny_hermes_config_tests"
spec = importlib.util.spec_from_file_location(
    PACKAGE, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
)
plugin = importlib.util.module_from_spec(spec)
sys.modules[PACKAGE] = plugin
spec.loader.exec_module(plugin)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="penny-config-test-")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        home_patch = patch.object(plugin, "get_hermes_home", return_value=self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)
        self.provider = plugin.PennyMemoryProvider()
        self.addCleanup(self.provider.shutdown)

    def config_module(self):
        self.assertTrue((ROOT / "penny_config.py").is_file(), "P2 settings module is missing")
        return importlib.import_module(f"{PACKAGE}.penny_config")

    def test_missing_file_defaults_are_independent_and_do_not_write(self):
        module = self.config_module()
        first = module.load(self.home)
        self.assertEqual((first.capture, first.tools, first.owner_ids), ("on", "default", []))
        first.owner_ids.append("telegram:123")
        self.assertEqual(module.load(self.home).owner_ids, [])
        self.assertFalse((self.home / "penny").exists())

    def test_round_trip_and_owner_normalization(self):
        module = self.config_module()
        module.save(self.home, {"capture": "off", "tools": "compact",
                                "owner_ids": " Telegram:123 , discord:9,telegram:123 "})
        config = module.load(self.home)
        self.assertEqual((config.capture, config.tools, config.owner_ids),
                         ("off", "compact", ["telegram:123", "discord:9"]))
        self.assertEqual(json.loads((self.home / "penny/config.json").read_text()),
                         {"capture": "off", "tools": "compact", "owner_ids": ["telegram:123", "discord:9"]})
        module.save(self.home, {"capture": "on"})
        self.assertEqual(module.load(self.home).tools, "compact")
        module.save(self.home, {"owner_ids": ["Slack:AbC", "slack:AbC"]})
        self.assertEqual(module.load(self.home).owner_ids, ["slack:AbC"])

    def test_invalid_settings_are_refused_without_replacing_file_or_echoing_values(self):
        module = self.config_module()
        module.save(self.home, {})
        path = self.home / "penny/config.json"
        original = path.read_bytes()
        for values in ({"owner_ids": "bob"}, {"owner_ids": ":123"}, {"owner_ids": "telegram:"},
                       {"owner_ids": [9]}, {"capture": "invalid-capture"}, {"tools": "invalid-tools"}):
            with self.subTest(keys=list(values)):
                with self.assertRaises(ValueError) as error:
                    module.save(self.home, values)
                self.assertNotIn(str(next(iter(values.values()))), str(error.exception))
                self.assertEqual(path.read_bytes(), original)

    def test_atomic_owner_only_writes_and_cleanup_after_replace_failure(self):
        module = self.config_module()
        module.save(self.home, {})
        directory = self.home / "penny"
        path = directory / "config.json"
        directory.chmod(0o755)
        path.chmod(0o644)
        module.save(self.home, {"capture": "off"})
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        original = path.read_bytes()
        with patch("os.replace", side_effect=OSError("Synthetic replacement failure")):
            with self.assertRaises(OSError):
                module.save(self.home, {"capture": "on"})
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual({p.name for p in directory.iterdir()}, {"config.json"})

    def test_setup_fields_and_cloud_disclosure(self):
        schema = self.provider.get_config_schema()
        self.assertEqual([field["key"] for field in schema], ["client_id", "capture", "tools", "owner_ids"])
        client, capture, tools, owners = schema
        self.assertEqual(client["env_var"], "PENNY_OAUTH_CLIENT_ID")
        self.assertEqual(client["default"], "gp5BYA7KMCFWBq9k")
        self.assertFalse(client.get("secret", False))
        self.assertEqual(capture["choices"], ["on", "off"])
        self.assertEqual(capture["default"], "on")
        for phrase in ("each turn", "tool output", "search queries", "saved notes", "cloud", "encrypted at rest", "background model"):
            self.assertIn(phrase, capture["description"].lower())
        self.assertEqual(tools["choices"], ["default", "compact"])
        self.assertEqual(tools["default"], "default")
        self.assertEqual(owners["default"], "")
        self.assertIn("telegram:7654321", owners["description"])
        self.assertNotIn("Hermes recently saw these senders:", owners["description"])

    def test_sender_hint_is_dynamic_and_limited_to_five_pairs(self):
        self.assertEqual(len(self.provider.get_config_schema()), 4)
        directory = self.home / "penny"
        directory.mkdir()
        # A bounded list of platform:id strings, matching owner_ids on disk.
        (directory / "senders.json").write_text(json.dumps([f"telegram:{i}" for i in range(7)]))
        description = self.provider.get_config_schema()[-1]["description"]
        self.assertIn("Hermes recently saw these senders:", description)
        for i in range(5):
            self.assertIn(f"telegram:{i}", description)
        self.assertNotIn("telegram:5", description)
        self.assertNotIn("telegram:6", description)

    def test_real_setup_loop_writes_public_client_default_to_env(self):
        from hermes_cli import memory_setup
        schema = self.provider.get_config_schema()
        self.assertEqual(len(schema), 4)
        config, env_writes = {}, {}
        def prompt(description, default=None, **kwargs):
            return default or ""
        with patch.dict(os.environ, {"HERMES_HOME": str(self.home)}), \
             patch.object(memory_setup, "_prompt", side_effect=prompt), \
             patch.object(memory_setup, "_curses_select", side_effect=lambda *a, default=0, **k: default), \
             redirect_stdout(io.StringIO()):
            self.assertTrue(memory_setup._prompt_schema_fields("penny", schema, config, env_writes))
        self.assertEqual(env_writes, {"PENNY_OAUTH_CLIENT_ID": "gp5BYA7KMCFWBq9k"})
        self.provider.save_config(config, str(self.home))
        self.assertEqual(json.loads((self.home / "penny/config.json").read_text()),
                         {"capture": "on", "tools": "default", "owner_ids": []})

    def test_initialize_binds_active_home_config_once(self):
        self.provider.save_config({"capture": "off", "tools": "compact", "owner_ids": "telegram:123"}, str(self.home))
        self.assertTrue((self.home / "penny/config.json").is_file())
        with patch.object(plugin, "get_secret", return_value=""), patch.object(plugin, "spawn_context_thread"):
            self.provider.initialize("session", hermes_home=str(self.home), platform="cli")
        config = self.provider._config
        self.assertEqual((config.capture, config.tools, config.owner_ids), ("off", "compact", ["telegram:123"]))
        self.provider.save_config({"capture": "on"}, str(self.home))
        self.assertEqual(self.provider._config.capture, "off")

    def test_dashboard_schema_can_load_without_runtime_and_stores_list_as_json(self):
        path = ROOT / "config_schema.py"
        self.assertTrue(path.is_file(), "P2 dashboard schema is missing")
        spec = importlib.util.spec_from_file_location("penny_dashboard_config_tests", path)
        schema_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(schema_module)
        schema = schema_module.CONFIG_SCHEMA
        self.assertEqual((schema.name, schema.storage), ("penny", "flat_json"))
        self.assertEqual([field.key for field in schema.fields], ["client_id", "capture", "tools", "owner_ids"])
        fields = {field.key: field for field in schema.fields}
        self.assertEqual(fields["owner_ids"].kind, "json")
        self.assertEqual(fields["owner_ids"].default, "[]")
        self.assertEqual(fields["capture"].allowed_values(), {"on", "off"})
        self.assertEqual(fields["tools"].allowed_values(), {"default", "compact"})
        self.assertFalse(any(field.is_secret or "token" in field.key.lower() for field in schema.fields))


if __name__ == "__main__":
    unittest.main()
