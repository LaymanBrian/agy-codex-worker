"""Offline coverage of Windows worker launch and file handling."""

import argparse
import ctypes
import hashlib
import io
import json
import ntpath
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "plugin" / "agy-codex-worker" / "server"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(SERVER))

import install
import mcp_server

worker = mcp_server.codex_run


def windows_os(**overrides):
    return SimpleNamespace(**{**vars(os), "name": "nt", **overrides})


class WindowsWorkerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def flags(self, sandbox, *, config_mode="isolated", extra_dirs=(), resume=False):
        command = ["codex", "exec"]
        worker.append_codex_flags(
            command,
            argparse.Namespace(model=None, effort=None, add_dir=extra_dirs),
            self.root,
            self.root / "output.json",
            config_mode=config_mode,
            codex_home=self.root,
            sandbox=sandbox,
            allow_ephemeral=False,
            allow_schema=False,
            allow_extra_dirs=True,
            allow_search=False,
            allow_json=False,
            check_git=False,
            resume=resume,
        )
        return command

    def test_windows_durable_publish_uses_write_through_and_falls_back_if_missing(self):
        target = self.root / "checkpoint.json"
        move = Mock(side_effect=lambda staged, path, flags: os.replace(staged, path) or True)
        windll = SimpleNamespace(kernel32=SimpleNamespace(MoveFileExW=move))
        with patch.object(worker, "os", windows_os()), patch.object(ctypes, "windll", windll, create=True):
            worker._replace_usage_ledger(target, b"first", sync_directory=True)
        staged, path, flags = move.call_args.args
        self.assertEqual(Path(staged).parent, target.parent)
        self.assertEqual(path, str(target))
        self.assertEqual(flags, 0x1 | 0x8)
        self.assertEqual(target.read_bytes(), b"first")
        unavailable = SimpleNamespace(kernel32=SimpleNamespace())
        with patch.object(worker, "os", windows_os()), patch.object(ctypes, "windll", unavailable, create=True):
            worker._replace_usage_ledger(target, b"second", sync_directory=True)
        self.assertEqual(target.read_bytes(), b"second")

    def test_windows_owner_liveness_uses_wait_handle(self):
        open_process = Mock(side_effect=[100, 100, None, None])
        wait = Mock(side_effect=[258, 0])
        close = Mock()
        kernel32 = SimpleNamespace(OpenProcess=open_process, WaitForSingleObject=wait, CloseHandle=close)
        kill = Mock(side_effect=AssertionError("Windows liveness sent a signal"))
        with (
            patch.object(worker, "os", windows_os(kill=kill)),
            patch.object(ctypes, "WinDLL", return_value=kernel32, create=True) as load,
            patch.object(ctypes, "get_last_error", side_effect=[5, 87], create=True),
        ):
            self.assertTrue(worker.is_pid_alive(456))
            self.assertFalse(worker.is_pid_alive(456))
            self.assertTrue(worker.is_pid_alive(456))  # ERROR_ACCESS_DENIED
            self.assertFalse(worker.is_pid_alive(456))  # ERROR_INVALID_PARAMETER
            load.assert_called_with("kernel32", use_last_error=True)
        open_process.assert_called_with(0x00100000, False, 456)
        wait.assert_called_with(100, 0)
        self.assertEqual(close.call_count, 2)
        kill.assert_not_called()

    def test_isolated_configuration_round_trips_and_respects_sandbox_mode(self):
        (self.root / "config.toml").write_text(
            r"""
approval_policy = "on-request"
sandbox_mode = "danger-full-access"
[windows]
sandbox = "elevated"
[features]
windows_sandbox = true
experimental_windows_sandbox = true
elevated_windows_sandbox = true
windows_sandbox_service = false
hooks = true
[sandbox_workspace_write]
writable_roots = ['C:\source tree', '\\server\共享']
network_access = true
exclude_tmpdir_env_var = true
exclude_slash_tmp = false
[shell_environment_policy]
inherit = "all"
exclude = ["SENSITIVE_*"]
include_only = ["Path", "SystemRoot", "TEMP"]
ignore_default_excludes = true
[shell_environment_policy.set]
TEMP = 'C:\Users\测试\Temp'
""",
            encoding="utf-8",
        )
        (self.root / "worker.config.toml").write_text(
            r"""
approval_policy = "on-failure"
sandbox_mode = "workspace-write"
[windows]
sandbox = "unelevated"
sandbox_private_desktop = true
[features]
elevated_windows_sandbox = false
[sandbox_workspace_write]
network_access = false
[shell_environment_policy]
exclude = ["ANOTHER_SECRET"]
[shell_environment_policy.set]
"PROXY.EXTRA" = 'C:\proxy\A "quoted" path'
TEMP = 'D:\%LOCALAPPDATA% & temp'
'KEY WITH "QUOTES"' = 'quoted key'
""",
            encoding="utf-8",
        )
        for sandbox in ("workspace-write", "read-only"):
            with self.subTest(sandbox=sandbox):
                cmd = self.flags(sandbox)
                overrides = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-c"]
                env_sets = [value for value in overrides if value.startswith("shell_environment_policy.set")]
                self.assertEqual(len(env_sets), 1)
                self.assertTrue(env_sets[0].startswith("shell_environment_policy.set={"))
                self.assertIn('"PROXY.EXTRA"=', env_sets[0])
                redacted = worker.sanitize_command_for_meta(cmd, has_prompt=False)
                self.assertIn('shell_environment_policy.set="<redacted>"', redacted)
                self.assertNotIn(env_sets[0], redacted)
                config = worker.parse_toml("\n".join(overrides).encode())
                self.assertIn("--ignore-user-config", cmd)
                self.assertEqual(cmd[cmd.index("-s") + 1], sandbox)
                self.assertEqual(config["approval_policy"], "never")
                self.assertNotIn("sandbox_mode", config)
                self.assertEqual(config["windows"], {
                    "sandbox": "unelevated", "sandbox_private_desktop": True,
                })
                self.assertEqual(config["features"], {
                    "windows_sandbox": True,
                    "experimental_windows_sandbox": True,
                    "elevated_windows_sandbox": False,
                    "windows_sandbox_service": False,
                    "hooks": False,
                })
                self.assertEqual(config["shell_environment_policy"], {
                    "inherit": "all",
                    "exclude": ["ANOTHER_SECRET"],
                    "include_only": ["Path", "SystemRoot", "TEMP"],
                    "ignore_default_excludes": True,
                    "set": {
                        "PROXY.EXTRA": 'C:\\proxy\\A "quoted" path',
                        "TEMP": r"D:\%LOCALAPPDATA% & temp",
                        'KEY WITH "QUOTES"': "quoted key",
                    },
                })
                if sandbox == "read-only":
                    self.assertNotIn("sandbox_workspace_write", config)
                else:
                    self.assertEqual(config["sandbox_workspace_write"], {
                        "writable_roots": [r"C:\source tree", r"\\server\共享"],
                        "network_access": False,
                        "exclude_tmpdir_env_var": True,
                        "exclude_slash_tmp": False,
                    })
        self.assertEqual(worker.parse_toml(
            f"{worker.to_toml_key('🔧.key')}={worker.to_toml_literal(chr(127))}".encode()
        ), {"🔧.key": chr(127)})

    def test_other_config_modes_also_force_approval_and_read_only(self):
        for config_mode in ("profile", "inherit"):
            cmd = self.flags("read-only", config_mode=config_mode)
            self.assertIn('approval_policy="never"', cmd)
            self.assertEqual(cmd[cmd.index("-s") + 1], "read-only")
        with self.assertRaisesRegex(ValueError, "workspace-write"):
            self.flags("read-only", extra_dirs=[self.root])

    def test_windows_paths_expand_home_and_validate_before_filesystem_lookup(self):
        with (
            patch.object(worker, "os", windows_os(path=ntpath)),
            patch.object(worker, "Path") as path,
            patch.dict(os.environ, {"USERPROFILE": r"C:\Users\worker"}),
        ):
            for raw in (r"C:repo", "/c/repo", "/mnt/c/repo", r"\repo", "repo", "."):
                with self.subTest(raw=raw), self.assertRaisesRegex(
                    ValueError, "absolute native Windows path"
                ):
                    worker.resolve_directory(raw, label="cwd")
            path.assert_not_called()
            for raw, expected in (
                (r"C:\repo", r"C:\repo"),
                ("D:/some repo", "D:/some repo"),
                (r"\\server\share", r"\\server\share"),
                (r"~\repo", r"C:\Users\worker\repo"),
            ):
                with self.subTest(raw=raw):
                    resolved = Mock(is_dir=Mock(return_value=True))
                    path.return_value = Mock(
                        is_absolute=PureWindowsPath(expected).is_absolute,
                        resolve=Mock(return_value=resolved),
                    )
                    self.assertIs(worker.resolve_directory(raw, label="add_dir", require_absolute=True), resolved)
                    path.assert_called_with(expected)

    def test_resume_extra_directories_probe_the_parent_exec_option(self):
        result = SimpleNamespace(returncode=0)
        with patch.object(worker.subprocess, "run", return_value=result) as probe:
            cmd = self.flags("workspace-write", config_mode="inherit", extra_dirs=[self.root], resume=True)
            self.assertEqual(cmd[cmd.index("--add-dir") + 1], str(self.root))
            self.assertEqual(probe.call_args.args[0], [
                "codex", "exec", "--add-dir", str(self.root), "resume", "--help",
            ])
            result.returncode = 2
            with self.assertRaisesRegex(ValueError, "does not accept --add-dir with exec resume"):
                self.flags("workspace-write", config_mode="inherit", extra_dirs=[self.root], resume=True)

    def test_cli_streams_large_utf8_prompt_and_sets_process_cwd(self):
        prompt = '中文 "&%"\n' * 16000
        output = self.root / "output.json"
        child = [
            sys.executable, "-c",
            "import hashlib,json,os,sys; "
            "sys.stdout.write('ready\\n'*20000); sys.stdout.flush(); "
            "print(json.dumps([os.getcwd(), hashlib.sha256(sys.stdin.buffer.read()).hexdigest()]), "
            "file=open(sys.argv[1], 'w', encoding='utf-8'))",
            str(output),
        ]
        with patch.object(worker.subprocess, "Popen", wraps=subprocess.Popen) as popen:
            summary = worker.run_codex(
                child, self.root / "codex.log", output, 10,
                quiet=True, cwd=self.root, stdin_prompt=prompt,
            )
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["result"], [str(self.root), hashlib.sha256(prompt.encode()).hexdigest()])
        self.assertEqual(popen.call_args.kwargs["cwd"], str(self.root))
        self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.PIPE)

    def test_windows_cli_resume_uses_stdin_and_parent_extra_dir_flag(self):
        prompt = '正文 & "quoted"'
        prefix_dir = self.root / "npm & 100%"
        package = prefix_dir / "node_modules" / "@openai" / "codex"
        node = prefix_dir / "node.exe"
        shim = prefix_dir / "codex.cmd"
        js = package / "bin" / "codex.js"
        js.parent.mkdir(parents=True)
        for path in (node, shim, js):
            path.touch()
        workspace = self.root / "workspace & 50% ^!"
        workspace.mkdir()
        with (
            patch.object(worker, "os", windows_os()),
            patch.object(worker, "resolve_directory", return_value=workspace),
            patch.dict(os.environ, {"CODEX_BIN": str(shim), "CODEX_HOME": str(workspace)}),
            patch.object(worker, "check_resume_add_dir") as check_support,
            patch.object(worker, "run_codex", return_value={"ok": True}) as run,
            patch.object(sys, "argv", [
                "codex_run.py", "resume", "session", "--prompt", prompt,
                "-C", str(workspace), "--add-dir", str(workspace), "--log-dir", str(self.root),
                "--config-mode", "inherit", "--no-panel-sync",
            ]),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(worker.main(), 0)
        check_support.assert_called_once_with((str(node), str(js), "exec"), workspace)
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[:3], [str(node), str(js), "exec"])
        self.assertEqual(cmd[cmd.index("-C") + 1], str(workspace))
        self.assertEqual(cmd[cmd.index("--add-dir") + 1], str(workspace))
        self.assertLess(cmd.index("--add-dir"), cmd.index("resume"))
        self.assertEqual(cmd[-3:], ["resume", "session", "-"])
        self.assertNotIn(prompt, cmd)
        self.assertEqual(run.call_args.kwargs["stdin_prompt"], prompt)
        self.assertEqual(run.call_args.kwargs["cwd"], workspace)

    def test_mcp_passes_add_dir_and_cwd_and_reports_windows_write_denials(self):
        manager = mcp_server.RunManager(self.root / "plugin-data")
        self.addCleanup(manager.shutdown)
        extra = self.root / "extra dir"
        extra.mkdir()
        request = {
            "cwd": str(self.root), "prompt": '正文 & "quoted"',
            "config_mode": "inherit", "add_dir": [str(extra)],
            "conversation_id": "test", "conversation_title": "Test",
        }
        mcp_os = windows_os()
        with (
            patch.object(manager, "_get_codex_bin", return_value="codex.exe"),
            patch.object(mcp_server, "_has_conversation_api_env", return_value=False),
            patch.object(mcp_server.threading, "Thread") as thread,
            patch.object(mcp_server, "os", mcp_os),
        ):
            state = manager.start_run(request)
            args = thread.call_args.kwargs["args"]
        cmd = args[1]
        self.assertEqual(cmd[cmd.index("-C") + 1], str(self.root))
        self.assertEqual(cmd[cmd.index("--add-dir") + 1], str(extra))
        self.assertEqual(cmd[-1], "-")
        self.assertNotIn(request["prompt"], cmd)
        self.assertIn("add_dir", mcp_server.TOOLS_DEF[0]["inputSchema"]["properties"])
        with self.assertRaisesRegex(ValueError, "requires mode='write'"):
            manager.start_run({**request, "mode": "read-only"})
        with self.assertRaisesRegex(ValueError, "absolute directory"):
            manager.start_run({**request, "add_dir": ["relative"]})
        with self.assertRaisesRegex(ValueError, "array"):
            manager.start_run({**request, "add_dir": str(extra)})

        process = Mock(returncode=0, stdout=io.StringIO("Access is denied. (os error 5)\n"))
        with (
            patch.object(mcp_server, "os", mcp_os),
            patch.object(worker, "os", mcp_os),
            patch.object(worker, "build_exec_env", return_value={}),
            patch.object(worker, "get_codex_home", return_value=self.root),
            patch.object(worker, "feed_codex_prompt") as feed,
            patch.object(mcp_server.subprocess, "Popen", return_value=process) as popen,
        ):
            manager._execute_worker(*args[:-1], timeout=0)
        self.assertEqual(popen.call_args.kwargs["cwd"], state.cwd)
        self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.PIPE)
        feed.assert_called_once_with(process, request["prompt"])
        handoff = mcp_server.McpServer(manager)._call_tool("wait_codex_task", {"run_id": state.run_id})
        diagnostic = json.loads(handoff["content"][0]["text"])["diagnostic"]
        for term in ("[windows]", "codex doctor", "CODEX_HOME", "sandbox.log"):
            self.assertIn(term, diagnostic)

    def test_windows_prefers_discoverable_exe_to_cmd(self):
        shim = self.root / "codex.cmd"
        exe = self.root / "Programs" / "codex" / "codex.exe"
        shim.touch()
        exe.parent.mkdir(parents=True)
        exe.touch()
        mock_os = windows_os(environ={"LOCALAPPDATA": str(self.root)})
        with (
            patch.object(worker, "os", mock_os),
            patch.object(install, "os", mock_os),
            patch.object(shutil, "which", side_effect=lambda name: str(shim) if name == "codex.cmd" else None),
        ):
            self.assertEqual(worker.find_codex_bin(), str(exe))
            self.assertEqual(install.detect_codex_bin(fallback_bin=str(shim)), str(exe))
            mock_os.environ["CODEX_BIN"] = str(shim)
            self.assertEqual(worker.find_codex_bin(), str(shim))
            self.assertEqual(install.detect_codex_bin(), str(shim))

    def test_windows_unwraps_explicit_npm_shim_to_native_binary(self):
        prefix = self.root / "npm & 100%"
        scope = prefix / "node_modules" / "@openai"
        package = scope / "codex"
        package.mkdir(parents=True)
        shim = prefix / "codex.cmd"
        shim.touch()
        target = "x86_64-pc-windows-msvc"
        with (
            patch.object(worker, "os", windows_os(environ={"CODEX_BIN": str(shim)})),
            patch.object(worker.platform, "machine", return_value="AMD64"),
        ):
            for exe in (
                scope / "codex-win32-x64" / "vendor" / target / "bin" / "codex.exe",
                package / "node_modules" / "@openai" / "codex-win32-x64" / "vendor" / target / "bin" / "codex.exe",
                package / "vendor" / target / "codex" / "codex.exe",
            ):
                with self.subTest(exe=exe):
                    exe.parent.mkdir(parents=True)
                    exe.touch()
                    self.assertEqual(worker.codex_command(worker.find_codex_bin()), [str(exe)])
                    exe.unlink()
            with self.assertRaisesRegex(FileNotFoundError, "Set CODEX_BIN to a native codex.exe"):
                worker.codex_command(worker.find_codex_bin())

    def test_installer_records_node_fallback_for_gui_without_node_on_path(self):
        prefix = self.root / "npm & 100%"
        shim = prefix / "codex.cmd"
        js = prefix / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        js.parent.mkdir(parents=True)
        node = self.root / "Node 100% & tools" / "node.exe"
        node.parent.mkdir()
        for path in (shim, js, node):
            path.touch()
        plugins = self.root / "plugins"
        with (
            patch.object(install, "os", windows_os()),
            patch.object(install, "detect_codex_bin", return_value=str(shim)),
            patch.object(install.runpy, "run_path", return_value={"codex_command": worker.codex_command}),
            patch.object(worker, "os", windows_os()),
            patch.object(worker.shutil, "which", return_value=str(node)),
        ):
            install.install_plugin(ROOT, plugins)
        config = json.loads((plugins / "agy-codex-worker" / "mcp_config.json").read_text(encoding="utf-8"))
        env = config["mcpServers"]["codex_worker"]["env"]
        self.assertEqual(env["CODEX_BIN"], str(shim))
        self.assertEqual(env["CODEX_WORKER_NODE_EXE"], str(node))
        with (
            patch.object(worker, "os", windows_os(environ=env)),
            patch.object(worker.shutil, "which", return_value=None),
        ):
            self.assertEqual(worker.codex_command(worker.find_codex_bin()), [str(node), str(js)])

    def test_import_and_help_do_not_need_writable_temp(self):
        with patch.object(tempfile, "gettempdir", side_effect=PermissionError("test-temp")) as temp:
            scripts = runpy.run_path(str(SERVER / "codex_run.py"))
            with patch.object(sys, "argv", ["codex_run.py", "exec", "--help"]), redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as exits:
                    scripts["main"]()
            self.assertEqual(exits.exception.code, 0)
            temp.assert_not_called()
            with self.assertRaisesRegex(OSError, "codex-worker-runs.*TEMP.*test-temp"):
                scripts["temp_root"]("codex-worker-runs")

    def test_installer_preserves_and_overrides_codex_home(self):
        template = json.loads((SERVER.parent / "mcp_config.json").read_text(encoding="utf-8"))
        previous = {"CODEX_HOME": r"D:\previous home"}
        selected = self.root / "custom home"
        for kwargs, expected in (
            ({"existing_env": previous}, previous["CODEX_HOME"]),
            ({"existing_env": previous, "codex_home": selected}, str(selected)),
            ({}, None),
        ):
            with self.subTest(expected=expected):
                result = install.build_mcp_config(template, None, **kwargs)
                self.assertEqual(result["mcpServers"]["codex_worker"]["env"].get("CODEX_HOME"), expected)
        plugins = self.root / "plugins"
        with (
            patch.object(sys, "argv", [
                "install.py", "--plugin-only", "--skip-doctor", "--skip-reload",
                "--plugins-dir", str(plugins), "--codex-home", str(selected),
            ]),
            patch.object(Path, "home", return_value=self.root / "home"),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(install.main(), 0)
        installed = json.loads(
            (plugins / "agy-codex-worker" / "mcp_config.json").read_text(encoding="utf-8")
        )
        self.assertEqual(installed["mcpServers"]["codex_worker"]["env"]["CODEX_HOME"], str(selected))
        self.assertTrue((selected / "worker.config.toml").is_file())


class FileUriTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node is required to verify the panel script")
    def test_file_uri_and_script_syntax(self):
        html = (SERVER.parent / "assets" / "app.html").read_text(encoding="utf-8")
        script = html.split('<script type="module">', 1)[1].split("</script>", 1)[0]
        subprocess.run(["node", "--input-type=module", "--check"], input=script, text=True, check=True)
        helper = script[script.index("function fileUri("):script.index("function zy(")]
        cases = [
            (r"C:\repo\中文 #1.txt", ".", "file:///C:/repo/%E4%B8%AD%E6%96%87%20%231.txt"),
            ("C:/repo/a.txt", ".", "file:///C:/repo/a.txt"),
            (r"\\server\share\a b.txt", "C:/repo", "file://server/share/a%20b.txt"),
            (r"\\?\UNC\server\share\a b.txt", ".", "file://server/share/a%20b.txt"),
            (r"src\#1.txt", r"\\server\share", "file://server/share/src/%231.txt"),
            ("a% #?.txt", "/checkout", "file:///checkout/a%25%20%23%3F.txt"),
            ("/tmp/a.txt", "/checkout", "file:///tmp/a.txt"),
            ("file:///tmp/a%20b.txt", ".", "file:///tmp/a%20b.txt"),
        ]
        assertion = """
const assert = require('node:assert/strict');
for (const [path, cwd, expected] of JSON.parse(require('fs').readFileSync(0, 'utf8'))) {
  assert.equal(fileUri(path, cwd), expected);
}
"""
        subprocess.run(["node", "-e", helper + assertion], input=json.dumps(cases), text=True, check=True)
