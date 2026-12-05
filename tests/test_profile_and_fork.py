"""Regression tests for worker profile migration and Codex fork compatibility."""

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugin" / "agy-codex-worker" / "server"))

import install
import mcp_server

worker = mcp_server.codex_run


class ProfileAndForkTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        home = patch.dict(os.environ, {"CODEX_HOME": str(self.root)})
        home.start()
        self.addCleanup(home.stop)
        self.profile = self.root / "worker.config.toml"
        self.binary = self.root / "codex.exe"
        self.binary.write_bytes(b"codex")

    def manager(self):
        manager = mcp_server.RunManager(self.root / "plugin-data")
        self.addCleanup(manager.shutdown)
        return manager

    def test_shipped_profile_passes_codex_validation(self):
        contents = ROOT / "profiles" / "worker.config.toml"
        parsed = worker.parse_toml(contents.read_bytes())
        for server in parsed.get("mcp_servers", {}).values():
            self.assertTrue(server.get("command") or server.get("url"))
        codex = shutil.which("codex")
        if not codex:
            self.skipTest("Codex CLI is unavailable")
        shutil.copyfile(contents, self.profile)
        result = subprocess.run(
            [*worker.codex_command(codex), "-p", "worker", "mcp", "list"],
            capture_output=True, text=True, env=worker.build_exec_env(), timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_installer_removes_only_legacy_stubs_and_preserves_crlf_and_comments(self):
        preserved = (
            'model = "my-model"\r\n'
            'developer_instructions = """\r\n'
            '[mcp_servers.computer-use]\r\n'
            'enabled = false\r\n'
            '"""\r\n\r\n'
            '# Keep this comment.\r\n'
        )
        valid_server = '[mcp_servers.my-custom]\r\ncommand = "custom.cmd"\r\n'
        self.profile.write_bytes((preserved + (
            '[mcp_servers.computer-use] # Keep my note.\r\n'
            'enabled = false\r\n\r\n'
            '[mcp_servers.node_repl]\r\n'
            'enabled = false\r\n\r\n'
        ) + valid_server).encode())
        with (
            patch.object(sys, "argv", [
                "install.py", "--skill-only", "--skip-doctor", "--codex-home", str(self.root),
                "--skills-dir", str(self.root / "skills"),
            ]),
            redirect_stdout(io.StringIO()) as stdout,
        ):
            self.assertEqual(install.main(), 0)
        self.assertIn("Removed legacy MCP stubs for computer-use, node_repl", stdout.getvalue())
        expected = preserved + "# Keep my note.\r\n\r\n\r\n" + valid_server
        self.assertEqual(self.profile.read_bytes(), expected.encode())
        self.assertEqual(install.migrate_legacy_worker_mcp_stubs(self.profile), [])

    def test_migration_preserves_valid_or_customized_servers_on_python_310(self):
        parser_globals = install._worker_toml_parser().__globals__
        for custom in (
            'command = "custom.cmd"\n',
            'url = "http://localhost:8080/mcp"\n',
            'startup_timeout_sec = 15\n',
            '[mcp_servers."computer-use".env]\nCUSTOM = "value"\n',
        ):
            with self.subTest(custom=custom), patch.dict(parser_globals, tomllib=None, tomli=None):
                valid = '[mcp_servers.computer-use]\nenabled = false\n' + custom
                self.profile.write_text(
                    valid + "\n[mcp_servers.node_repl]\nenabled = false\n", encoding="utf-8-sig",
                )
                self.assertEqual(install.migrate_legacy_worker_mcp_stubs(self.profile), ["node_repl"])
                self.assertEqual(self.profile.read_bytes(), (valid + "\n").encode("utf-8-sig"))

    def test_profile_overrides_target_only_inherited_servers_with_transport(self):
        (self.root / "config.toml").write_text(
            '[mcp_servers.computer-use]\ncommand = "server"\n'
            '[mcp_servers.node_repl]\nurl = "http://localhost:8080/mcp"\n'
            '[mcp_servers.missing]\nenabled = false\n'
            '[mcp_servers.empty]\ncommand = ""\n'
            '[mcp_servers.conflicting]\ncommand = "server"\nurl = "http://localhost:8080/mcp"\n'
            '[mcp_servers."with.dot"]\ncommand = "server"\n'
            '[mcp_servers.opt_in]\ncommand = "server"\n',
            encoding="utf-8",
        )
        self.profile.write_text('[mcp_servers.opt_in]\nenabled = true\n', encoding="utf-8")
        cmd = [str(self.binary), "exec"]
        with patch.multiple(worker, tomllib=None, tomli=None):
            worker.append_codex_flags(
                cmd, argparse.Namespace(model=None, effort=None), self.root, self.root / "output.json",
                config_mode="profile", codex_home=self.root, sandbox="read-only", allow_ephemeral=False,
                allow_schema=False, allow_extra_dirs=False, allow_search=False, allow_json=True, check_git=False,
            )
        self.assertIn("worker", cmd)
        self.assertEqual(
            [arg for arg in cmd if arg.startswith("mcp_servers.")],
            ["mcp_servers.computer-use.enabled=false", "mcp_servers.node_repl.enabled=false"],
        )

    def test_mcp_starts_isolated_with_bundled_toml_backend(self):
        (self.root / "config.toml").write_text('model = "config-model"\n', encoding="utf-8-sig")
        manager = self.manager()
        with (
            patch.multiple(worker, tomllib=None, tomli=None),
            patch.object(manager, "_get_codex_bin", return_value=str(self.binary)),
            patch.object(mcp_server.threading, "Thread") as thread,
        ):
            reply = mcp_server.McpServer(manager)._call_tool(
                "start_codex_task", {"prompt": "Check", "cwd": str(self.root)},
            )
        self.assertEqual(reply["structuredContent"]["config_mode"], "isolated")
        self.assertEqual(reply["structuredContent"]["model"], "config-model")
        self.assertNotIn("config_note", reply["structuredContent"])
        self.assertIn("--ignore-user-config", thread.call_args.kwargs["args"][1])

    def test_fork_probe_caches_by_executable_and_file_signature(self):
        env = worker.build_exec_env()
        prefix = [str(self.binary)]
        with patch.object(worker.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 2, "", "unrecognized subcommand 'fork'")
            self.assertFalse(worker.probe_codex_exec_fork(prefix, env))
            self.assertFalse(worker.probe_codex_exec_fork(prefix, env))
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0], [*prefix, "exec", "help", "fork"])
            run.return_value = subprocess.CompletedProcess([], 0, "Usage: codex exec fork", "")
            self.binary.write_bytes(b"updated binary 0.148.0")
            self.assertTrue(worker.probe_codex_exec_fork(prefix, env))
            self.assertTrue(worker.probe_codex_exec_fork(prefix, env))
            self.assertEqual(run.call_count, 2)
            info = self.binary.stat()
            os.utime(self.binary, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
            self.assertTrue(worker.probe_codex_exec_fork(prefix, env))
            self.assertEqual(run.call_count, 3)

    def test_old_cli_fork_fails_fast_in_both_entry_points(self):
        manager = self.manager()
        with (
            patch.object(worker, "find_codex_bin", return_value=str(self.binary)),
            patch.object(worker, "_run_codex_check", side_effect=[
                subprocess.CompletedProcess([], 2, "", "unrecognized subcommand 'fork'"),
                subprocess.CompletedProcess([], 0, "codex-cli 0.147.0\n", ""),
            ]) as check,
            patch.object(worker.subprocess, "Popen") as popen,
            patch.object(sys, "argv", [
                "codex_run.py", "fork", "base-session", "--prompt", "Check", "--log-dir", str(self.root / "logs"),
            ]),
            redirect_stdout(io.StringIO()) as stdout,
        ):
            self.assertEqual(worker.main(), 1)
            reply = mcp_server.McpServer(manager)._call_tool(
                "start_codex_task", {
                    "cwd": str(self.root), "prompt": "Check", "fork_from_session_id": "base-session",
                },
            )
            self.assertEqual(check.call_count, 2)
        self.assertTrue(reply["isError"])
        for failure in (json.loads(stdout.getvalue()), reply["structuredContent"]):
            self.assertIn(">= 0.148.0", failure["error"])
            for required in (str(self.binary), "codex-cli 0.147.0", "Upgrade", "without fork_from_session_id", "prompt"):
                self.assertIn(required, failure["diagnostic"])
        popen.assert_not_called()
        self.assertFalse((self.root / "logs").exists())
        self.assertEqual(list(manager.runs_dir.iterdir()), [])

    def test_supported_fork_forwards_the_base_session_and_windows_stdin_marker(self):
        manager = self.manager()
        with (
            patch.object(manager, "_get_codex_bin", return_value=str(self.binary)),
            patch.object(worker, "_run_codex_check", return_value=subprocess.CompletedProcess([], 0)),
            patch.object(mcp_server, "os", SimpleNamespace(**{**vars(os), "name": "nt"})),
            patch.object(mcp_server.threading, "Thread") as thread,
        ):
            state = manager.start_run({
                "cwd": str(self.root), "prompt": "Check", "fork_from_session_id": "  base-session ",
            })
        self.assertEqual(state.fork_from_session_id, "base-session")
        cmd = thread.call_args.kwargs["args"][1]
        self.assertEqual(cmd[-3:], ["fork", "base-session", "-"])
        self.assertNotIn("--ephemeral", cmd)
        self.assertLess(cmd.index("-C"), cmd.index("fork"))

    def test_invalid_ids_never_reach_codex(self):
        manager = self.manager()
        with patch.object(worker, "find_codex_bin") as find:
            for name in ("session_id", "fork_from_session_id"):
                for value in ("", "  ", " --foo"):
                    with self.subTest(name=name, value=value), self.assertRaisesRegex(ValueError, name):
                        manager.start_run({"cwd": str(self.root), "prompt": "Check", name: value})
            for command in ("fork", "resume"):
                for value in ("", "--foo"):
                    with (
                        self.subTest(command=command, value=value),
                        patch.object(sys, "argv", ["codex_run.py", command, "--", value]),
                        redirect_stdout(io.StringIO()) as stdout,
                    ):
                        self.assertEqual(worker.main(), 1)
                        self.assertIn("session_id", json.loads(stdout.getvalue())["error"])
        find.assert_not_called()

    def test_exit_two_surfaces_first_cli_error_in_both_entry_points(self):
        manager = self.manager()
        child = self.root / "fake_codex.py"
        child.write_text(
            "import sys\n"
            "if '--version' in sys.argv:\n"
            "    print('codex-cli 0.172.0')\n"
            "else:\n"
            "    print('WARNING: incidental launcher warning', file=sys.stderr)\n"
            "    print(\"\\x1b[31merror:\\x1b[0m unexpected argument '-s' found\", file=sys.stderr)\n"
            "    print('error: secondary detail', file=sys.stderr)\n"
            "    sys.exit(2)\n",
            encoding="utf-8",
        )
        prefix = [sys.executable, str(child)]
        cmd = [*prefix, "exec", "--json"]
        with patch.object(worker, "get_shared_runs_dir", return_value=manager.runs_dir):
            cli = worker.run_codex(
                cmd, self.root / "cli.log", self.root / "output.json", 10,
                quiet=True, cwd=self.root, codex_argv_prefix=prefix,
            )
        state = mcp_server.RunState(
            run_id="parse-error", cwd=str(self.root), mode="read-only", config_mode="inherit",
            model=None, effort=None, prompt="Check",
        )
        manager._execute_worker(
            state, cmd, self.root / "mcp.log", self.root / "output.json", 10,
            codex_argv_prefix=prefix,
        )
        for summary in (cli, state.to_summary_dict()):
            self.assertEqual(summary["exit_code"], 2)
            self.assertEqual(summary["error"], "codex exited with code 2: error: unexpected argument '-s' found")
            self.assertIn(str(child), summary["diagnostic"])
            self.assertIn("codex-cli 0.172.0", summary["diagnostic"])

    def test_doctor_reports_profile_schema_failure_and_fork_upgrade(self):
        self.profile.write_text("[mcp_servers.computer-use]\nenabled = false\n", encoding="utf-8")
        (self.root / "auth.json").write_text("{}", encoding="utf-8")
        with (
            patch.object(worker, "find_codex_bin", return_value=str(self.binary)),
            patch.object(worker, "_run_codex_check", side_effect=[
                subprocess.CompletedProcess([], 0, "codex-cli 0.147.0\n", ""),
                subprocess.CompletedProcess([], 2, "", "unrecognized subcommand 'fork'"),
                subprocess.CompletedProcess([], 1, "", "invalid transport in mcp_servers.computer-use"),
            ]) as check,
            redirect_stdout(io.StringIO()) as stdout,
        ):
            self.assertEqual(worker.run_doctor(), 1)
        report = json.loads(stdout.getvalue())["checks"]
        self.assertEqual(check.call_args.args[1], ("-p", "worker", "mcp", "list"))
        self.assertFalse(report["worker_profile"]["ok"])
        self.assertIn("invalid transport", report["worker_profile"]["error"])
        self.assertFalse(report["codex_exec_fork"]["required"])
        self.assertFalse(report["codex_exec_fork"]["ok"])
        self.assertIn("Upgrade Codex CLI", report["codex_exec_fork"]["warning"])
