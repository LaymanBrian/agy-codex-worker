"""TOML backend, isolated hook, and instruction-file regression tests."""

import argparse
import io
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugin" / "agy-codex-worker" / "server"))

import codex_run as worker


PROFILE = ROOT / "profiles" / "worker.config.toml"
TASTE_MARKET = "gpt-with-taste-local"
TASTE_PLUGIN = f"gpt-with-taste@{TASTE_MARKET}"
TASTE_HOOK = f"{TASTE_PLUGIN}:hooks/hooks.json:user_prompt_submit:0:0"
TASTE_SUB = f"{TASTE_PLUGIN}:hooks/hooks.json:subagent_start:0:0"
HASH = "sha256:" + "a" * 64
CONTENT_HASH = "sha256:" + "b" * 64


class TomlBackendTests(unittest.TestCase):
    def test_bom_is_decoded_before_selecting_backend(self):
        optional = Mock()
        optional.loads = Mock(return_value={"key": 1})
        with patch.multiple(worker, tomllib=None, tomli=optional):
            self.assertEqual(worker.parse_toml(b"\xef\xbb\xbfkey=1"), {"key": 1})
            optional.loads.assert_called_once_with("key=1")
            optional.reset_mock()
            standard = SimpleNamespace(
                loads=Mock(side_effect=ValueError("backend failure")),
                TOMLDecodeError=type("TOMLDecodeError", (ValueError,), {}),
            )
            with patch.object(worker, "tomllib", standard):
                with self.assertRaisesRegex(ValueError, "backend failure"):
                    worker.parse_toml(b"key=1")
            optional.loads.assert_not_called()

    def test_toml_11_inline_tables_with_native_and_bundled_backends(self):
        source = b"""features = { hooks = false, }
plugins = { # after the opening brace
    taste = {
        enabled = true, # after a comma
    },
    empty = { # comment in an otherwise empty table
    },
    last = true # comment before the closing brace
}
"""
        expected = {
            "features": {"hooks": False},
            "plugins": {"taste": {"enabled": True}, "empty": {}, "last": True},
        }
        self.assertEqual(worker.parse_toml(source), expected)
        with patch.multiple(worker, tomllib=None, tomli=None):
            self.assertEqual(worker.parse_toml(source), expected)
            for malformed in (b"x = { a = 1,, }", b"x = { a = 1\n b = 2 }"):
                with self.subTest(malformed=malformed), self.assertRaisesRegex(ValueError, r"line \d+, column \d+"):
                    worker.parse_toml(malformed)

    def test_bundled_parser_matches_toml_types_and_codex_config(self):
        source = "\n".join((
            '# Host-style Codex configuration',
            'model = "mock-model"',
            'model_instructions_file = "C:\\\\Users\\\\某\\\\prompts\\\\main.md"',
            'developer_instructions = """',
            r'First\nline\t\"quoted\" \\ \u2603 \U0001F600 \ ',
            '    continued',
            '"""',
            "literal = '''",
            r'Literal \n # intact',
            "'''",
            'example."literal.dot" = { shell = { command = "tool", args = ["--json", 2] } }',
            'values = [',
            '   true, false, +1_000, -8, 0xA_F, 0o7_5, 0b1_01, # comment',
            '   -2.50e+1, +inf, -inf, 1e-9,',
            '   1979-05-27T07:32:00-07:00, 1979-05-27T07:32:00, 1979-05-27, 07:32:00.123456789,',
            ']',
            'special = nan',
            f'[hooks.state."{TASTE_HOOK}"]',
            f'trusted_hash = "{HASH}"',
            '[projects."C:\\\\work.folder"]',
            'trust_level = "trusted"',
            '[[model_providers.custom.tools]]',
            'name = "first"',
            '[[model_providers.custom.tools.tags]]',
            'name = "child"',
            '[[model_providers.custom.tools]]',
            'name = "second"',
            '[[model_providers.custom.tools.tags]]',
            'name = "new child"',
        ))
        standard = worker.tomllib
        with patch.multiple(worker, tomllib=None, tomli=None):
            parsed = worker.parse_toml(source.replace("\n", "\r\n").encode("utf-8-sig"))
            shipped = worker.parse_toml(PROFILE.read_bytes())
        self.assertTrue(math.isnan(parsed.pop("special")))
        self.assertEqual(parsed["model_instructions_file"], r"C:\Users\某\prompts\main.md")
        self.assertEqual(parsed["developer_instructions"], 'First\nline\t"quoted" \\ ☃ 😀 continued\n')
        self.assertEqual(parsed["literal"], "Literal \\n # intact\n")
        self.assertEqual(parsed["example"]["literal.dot"]["shell"]["args"], ["--json", 2])
        self.assertEqual(parsed["values"][:10], [True, False, 1000, -8, 175, 61, 5, -25, math.inf, -math.inf])
        self.assertEqual(parsed["values"][-1].microsecond, 123456)
        self.assertEqual(parsed["hooks"]["state"][TASTE_HOOK]["trusted_hash"], HASH)
        self.assertEqual(parsed["model_providers"]["custom"]["tools"][1]["tags"], [{"name": "new child"}])
        self.assertFalse(shipped["features"]["hooks"])
        if standard is not None:
            expected = standard.loads(source)
            self.assertTrue(math.isnan(expected.pop("special")))
            self.assertEqual(parsed, expected)
            self.assertEqual(shipped, standard.loads(PROFILE.read_text(encoding="utf-8")))

    def test_bundled_parse_failures_include_path_and_position(self):
        invalid = (
            'x = "ok"\nx = "duplicate"',
            'x = { y = 1 }\nx.z = false',
            '[x]\n[x]',
            'x = [1, 2,',
            r'x = "\uD800"',
            "x = 2025-02-31",
        )
        with tempfile.TemporaryDirectory() as tmp, patch.multiple(worker, tomllib=None, tomli=None):
            path = Path(tmp) / "config.toml"
            for source in invalid:
                with self.subTest(source=source):
                    path.write_text(source, encoding="utf-8-sig")
                    data, error = worker.load_toml_file(path)
                    self.assertEqual(data, {})
                    self.assertIn(str(path), error)
                    self.assertRegex(error, r"line \d+, column \d+")


class IsolatedConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.base = self.root / "config.toml"
        self.profile = self.root / "worker.config.toml"

    def command(self, cwd=None):
        cmd = ["codex", "exec"]
        cwd = cwd or self.root
        meta = worker.append_codex_flags(
            cmd, argparse.Namespace(model=None, effort=None, persist=False), cwd, cwd / "out.json",
            config_mode="isolated", codex_home=self.root, sandbox="read-only", allow_ephemeral=True,
            allow_schema=False, allow_extra_dirs=False, allow_search=False, allow_json=True, check_git=False,
        )
        return cmd, meta

    @staticmethod
    def cli_overrides(cmd):
        return [cmd[index + 1] for index, arg in enumerate(cmd) if arg == "-c"]

    def write_taste_config(self):
        self.base.write_text(
            f"""
model_instructions_file = "prompts/main.md"
[features]
hooks = true
[marketplaces.{TASTE_MARKET}]
source_type = "local"
source = "local-market"
[marketplaces.openai-bundled]
source_type = "local"
source = "desktop-market"
[plugins."{TASTE_PLUGIN}"]
enabled = true
[plugins."visualize@openai-bundled"]
enabled = true
[hooks.state."{TASTE_HOOK}"]
trusted_hash = "{HASH}"
trusted_content_hash = "{CONTENT_HASH}"
[hooks.state."{TASTE_SUB}"]
trusted_hash = "{HASH}"
[hooks.state."/tmp/.codex/hooks.json:session_start:0:0"]
trusted_hash = "{HASH}"
[hooks.state."other@{TASTE_MARKET}:hooks/hooks.json:session_start:0:0"]
trusted_hash = "{HASH}"
""",
            encoding="utf-8",
        )

    def test_prompt_path_inheritance_override_and_coexistence(self):
        cwd = self.root / "worktree"
        self.base.write_text('model_instructions_file = "prompts/base.md"\n', encoding="utf-8")
        self.profile.write_text('developer_instructions = "worker instructions"\n', encoding="utf-8")
        cmd, meta = self.command(cwd)
        overrides = worker.parse_toml("\n".join(self.cli_overrides(cmd)).encode())
        self.assertEqual(overrides["model_instructions_file"], str(self.root / "prompts/base.md"))
        self.assertEqual(meta["model_instructions_file"], overrides["model_instructions_file"])
        self.assertIn("model_instructions_file", meta["whitelisted_keys"])
        self.assertEqual(overrides["developer_instructions"], "worker instructions")
        with self.profile.open("a", encoding="utf-8") as profile:
            profile.write('model_instructions_file = "prompts/worker.md"\n')
        cmd, meta = self.command(cwd)
        self.assertEqual(meta["model_instructions_file"], str(self.root / "prompts/worker.md"))
        self.assertIn('developer_instructions="worker instructions"', self.cli_overrides(cmd))

    def test_prompt_path_home_windows_and_empty_worker_value(self):
        for path in ("~/prompts/main.md", r"C:\Users\测试\prompts\main.md", r"\\server\share\main.md"):
            with self.subTest(path=path):
                self.base.write_text(f"model_instructions_file={worker.to_toml_literal(path)}\n", encoding="utf-8")
                self.profile.write_text('model_instructions_file="  "\n', encoding="utf-8")
                cmd, meta = self.command()
                parsed = worker.parse_toml("\n".join(self.cli_overrides(cmd)).encode())
                self.assertEqual(parsed["model_instructions_file"], os.path.expanduser(path))
                self.assertEqual(meta["model_instructions_file"], parsed["model_instructions_file"])

    def test_exact_taste_configuration_with_shipped_profile(self):
        self.write_taste_config()
        shutil.copyfile(PROFILE, self.profile)
        with self.profile.open("a", encoding="utf-8") as profile:
            profile.write(f'\n[hooks.state."{TASTE_SUB}"]\nenabled = false\n')
        cmd, _ = self.command()
        args = self.cli_overrides(cmd)
        self.assertIn("features.hooks=true", args)
        self.assertIn("features.plugins=true", args)
        for key in ("marketplaces", "plugins", "hooks.state"):
            self.assertTrue(any(value.startswith(f"{key}={{") for value in args))
        overrides = worker.parse_toml("\n".join(args).encode())
        self.assertEqual(overrides["marketplaces"], {
            TASTE_MARKET: {"source_type": "local", "source": str(self.root / "local-market")},
        })
        self.assertEqual(overrides["plugins"], {TASTE_PLUGIN: {"enabled": True}})
        self.assertEqual(overrides["hooks"]["state"], {
            TASTE_HOOK: {"trusted_hash": HASH, "trusted_content_hash": CONTENT_HASH},
            TASTE_SUB: {"trusted_hash": HASH, "enabled": False},
        })

    def test_worker_profile_hooks_setting_does_not_disable_isolated_taste(self):
        self.write_taste_config()
        profile = PROFILE.read_text(encoding="utf-8")
        for label, contents in (
            ("inline comment", "[features]\nhooks = false # locally configured\n"),
            ("agents enabled", profile.replace("[agents]\nenabled = false", "[agents]\nenabled = true")),
            ("hooks alone", "[features]\nhooks = false\n"),
        ):
            with self.subTest(profile_edit=label):
                self.profile.write_text(contents, encoding="utf-8")
                cmd, _ = self.command()
                self.assertIn("features.hooks=true", self.cli_overrides(cmd))

    def test_taste_plugin_defaults_to_enabled_in_either_config(self):
        self.write_taste_config()
        plugin_table = f'[plugins."{TASTE_PLUGIN}"]\n'
        base = self.base.read_text(encoding="utf-8").replace(plugin_table + "enabled = true\n", "")
        for in_worker in (False, True):
            with self.subTest(in_worker=in_worker):
                self.base.write_text(base if in_worker else base + plugin_table, encoding="utf-8")
                self.profile.write_text(plugin_table if in_worker else "", encoding="utf-8")
                cmd, _ = self.command()
                self.assertIn("features.hooks=true", self.cli_overrides(cmd))

    def test_git_taste_marketplace_preserves_url_ref_and_sparse_paths(self):
        self.write_taste_config()
        source = "https://example.invalid/taste.git"
        self.profile.write_text(
            f'[marketplaces.{TASTE_MARKET}]\nsource_type = "git"\nsource = "{source}"\n'
            'ref = "test/ref"\nsparse_paths = ["plugins/taste", ".agents/plugins"]\n',
            encoding="utf-8",
        )
        cmd, _ = self.command()
        args = self.cli_overrides(cmd)
        self.assertIn("features.hooks=true", args)
        overrides = worker.parse_toml("\n".join(args).encode())
        self.assertEqual(overrides["marketplaces"], {
            TASTE_MARKET: {
                "source_type": "git", "source": source, "ref": "test/ref",
                "sparse_paths": ["plugins/taste", ".agents/plugins"],
            },
        })

    def test_taste_requires_enabled_plugin_marketplace_and_review(self):
        self.write_taste_config()
        valid = self.base.read_text(encoding="utf-8")
        variants = (
            ("", ""),
            (valid.replace(f'[plugins."{TASTE_PLUGIN}"]\nenabled = true', f'[plugins."{TASTE_PLUGIN}"]\nenabled = false'), ""),
            (valid.replace(f'[marketplaces.{TASTE_MARKET}]', '[marketplaces.other]'), ""),
            (valid.replace("trusted_hash =", "unused_hash ="), ""),
            (valid, f'[plugins."{TASTE_PLUGIN}"]\nenabled = false\n'),
            (valid.replace("hooks = true", "hooks = false"), PROFILE.read_text(encoding="utf-8")),
            (valid, f'[hooks.state."{TASTE_HOOK}"]\nenabled = false\n[hooks.state."{TASTE_SUB}"]\nenabled = false\n'),
        )
        for index, (base, profile) in enumerate(variants):
            with self.subTest(case=index):
                self.base.write_text(base, encoding="utf-8")
                self.profile.write_text(profile, encoding="utf-8")
                cmd, _ = self.command()
                args = self.cli_overrides(cmd)
                self.assertIn("features.hooks=false", args)
                self.assertFalse(any(arg.startswith(("hooks.state", "marketplaces=", "plugins=")) for arg in args))

    def test_doctor_uses_bundled_backend_and_reports_instruction_file(self):
        self.base.write_text('model_instructions_file = "prompts/main.md"\n', encoding="utf-8-sig")
        (self.root / "auth.json").write_text("{}", encoding="utf-8")
        with (
            patch.multiple(worker, tomllib=None, tomli=None),
            patch.object(worker, "get_codex_home", return_value=self.root),
            patch.object(worker, "find_codex_bin", return_value="codex"),
            patch.object(worker, "codex_command", return_value=["codex"]),
            patch.object(worker, "codex_cli_version", return_value="0.172.0"),
            patch.object(worker, "probe_codex_exec_fork", return_value=True),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(worker.run_doctor(), 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report["recommended_config_mode"], "isolated")
        self.assertEqual(report["checks"]["python"]["toml_backend"], "bundled")
        summary = report["checks"]["config"]["whitelisted_summary"]
        self.assertEqual(summary["model_instructions_file"], str(self.root / "prompts/main.md"))

    def test_real_codex_accepts_exact_generated_taste_and_instructions_overrides(self):
        codex = shutil.which("codex")
        if codex is None:
            self.skipTest("Codex CLI is unavailable")
        self.write_taste_config()
        self.profile.write_text('developer_instructions = "audit worker marker"\n', encoding="utf-8")
        prompt = self.root / "prompts" / "main.md"
        prompt.parent.mkdir()
        prompt.write_text("audit base instructions\n", encoding="utf-8")
        empty_home = self.root / "empty-codex-home"
        empty_home.mkdir()
        cmd, _ = self.command(empty_home)
        args = [arg for value in self.cli_overrides(cmd) for arg in ("-c", value)]
        result = subprocess.run(
            [*worker.codex_command(codex), "--strict-config", *args, "app-server", "--print-startup-config"],
            cwd=empty_home, env={**worker.build_exec_env(), "CODEX_HOME": str(empty_home)},
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("appServerVersion", json.loads(result.stdout))


if __name__ == "__main__":
    unittest.main()
