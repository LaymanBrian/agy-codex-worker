"""Offline tests for CLI/MCP wait contracts and guarded reloads."""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugin" / "agy-codex-worker" / "server"))

import install
import mcp_server

worker = mcp_server.codex_run


class RunFilesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        home = patch.object(Path, "home", return_value=self.data / "home")
        home.start()
        self.addCleanup(home.stop)

    def write_run(self, run_id, status="running", *, files=("summary.json", "state.json"), data_dir=None, **fields):
        directory = (data_dir or self.data) / "runs" / run_id
        directory.mkdir(parents=True, exist_ok=True)
        snapshot = {"run_id": run_id, "status": status, "ok": status == "done",
                    "source": "mcp", "server_pid": os.getpid(), **fields}
        for name in files:
            worker.atomic_write_json(directory / name, snapshot)
        return directory


class CliWaitTests(RunFilesTest):
    def cli(self, *args):
        output = io.StringIO()
        with (
            patch.object(sys, "argv", ["codex_run.py", "wait", "--data-dir", str(self.data), *args]),
            patch.object(worker, "find_codex_bin", side_effect=AssertionError("Codex launched")),
            redirect_stdout(output),
            redirect_stderr(io.StringIO()),
        ):
            try:
                code = worker.main()
            except SystemExit as exc:
                code = exc.code
        return code, json.loads(output.getvalue()) if output.getvalue() else None

    def test_terminal_status_is_a_successful_wakeup(self):
        for status in ("done", "error", "cancelled"):
            with self.subTest(status=status):
                self.write_run(status, status, result={"summary": "not part of CLI output"})
                code, result = self.cli("--run-id", status)
                self.assertEqual(code, 0)
                self.assertTrue(result["ok"])
                self.assertEqual(result["completed_run_ids"], [status])
                self.assertEqual(result["runs"], {status: {"status": status}})

        self.write_run("summary-only", "done", files=("summary.json",))
        self.assertEqual(self.cli("--run-id", "summary-only")[0], 0)

    def test_cancel_marker_and_external_state_only_cancellation(self):
        for marker_only in (True, False):
            with self.subTest(marker_only=marker_only):
                run_id = f"cancel-{marker_only}"
                directory = self.write_run(run_id)
                if not marker_only:
                    self.write_run(run_id, "cancelled", files=("state.json",))
                (directory / ".cancelled").touch()
                code, result = self.cli("--run-id", run_id)
                self.assertEqual(code, 0)
                self.assertEqual(result["runs"][run_id]["status"], "cancelled")
                self.assertEqual(json.loads((directory / "summary.json").read_text())["status"], "running")

    def test_publication_lag_waits_for_full_state_and_does_not_edit_it(self):
        directory = self.write_run("publish")
        self.write_run("publish", "done", files=("summary.json",))
        now = 10.0

        def publish(delay):
            nonlocal now
            self.assertEqual(json.loads((directory / "state.json").read_text())["status"], "running")
            now += delay
            self.write_run("publish", "done", files=("state.json",), result={"summary": "ready"})

        with patch.object(worker.time, "monotonic", side_effect=lambda: now), patch.object(
            worker.time, "sleep", side_effect=publish,
        ) as wait:
            code, result = self.cli("--run-id", "publish")
        wait.assert_called_once_with(1.0)
        self.assertEqual((code, result["elapsed_sec"]), (0, 1.0))

    def test_dead_owner_recheck_can_observe_final_publication(self):
        for publishes in (True, False):
            with self.subTest(publishes=publishes):
                directory = self.write_run("orphan", source="cli", pid=0)
                now = 10.0

                def recheck(delay):
                    nonlocal now
                    now += delay
                    if publishes:
                        self.write_run("orphan", "done", source="cli")

                with patch.object(worker.time, "monotonic", side_effect=lambda: now), patch.object(
                    worker.time, "sleep", side_effect=recheck,
                ) as wait:
                    code, result = self.cli("--run-id", "orphan")
                wait.assert_called_once_with(worker.RunWaitReader.grace_sec)
                self.assertEqual(code, 0)
                self.assertEqual(result["runs"]["orphan"], {"status": "done"} if publishes else {
                    "status": "error", "reason": "owner_exited",
                })
                if not publishes:
                    self.assertEqual(json.loads((directory / "state.json").read_text())["status"], "running")

    def test_wrapper_owns_cli_run_while_child_has_exited_and_usage_is_finishing(self):
        sync = worker.PanelStateSyncer(self.data / "runs", {"run_id": "finalizing"})
        sync.state["pid"] = 1234  # Still the PID used to cancel the Codex child.
        sync.write()
        now = 10.0

        def finalize(delay):
            nonlocal now
            now += delay
            if now >= 13:
                sync.state.update(pid=None, status="done", ok=True)
                sync.write()

        for path in (sync.summary_path, sync.state_path):
            record = json.loads(path.read_text())
            self.assertEqual((record["pid"], record["wrapper_pid"]), (1234, os.getpid()))
        with (
            patch.object(worker, "is_pid_alive", side_effect=lambda pid: pid == os.getpid()) as probe,
            patch.object(worker.time, "monotonic", side_effect=lambda: now),
            patch.object(worker.time, "sleep", side_effect=finalize),
        ):
            self.assertEqual(worker.find_active_runs(self.data), ["finalizing"])
            code, result = self.cli("--run-id", "finalizing", "--timeout", "5")
        self.assertEqual((code, result["elapsed_sec"]), (0, 3.0))
        self.assertEqual(result["runs"]["finalizing"], {"status": "done"})
        self.assertEqual({call.args[0] for call in probe.call_args_list}, {os.getpid()})

    def test_terminal_summary_survives_damaged_state_after_publication_grace(self):
        directory = self.write_run("damaged", "done")
        state_path = directory / "state.json"
        state_path.write_text("{", encoding="utf-8")
        now = 10.0

        def advance(delay):
            nonlocal now
            now += delay

        with patch.object(worker.time, "monotonic", side_effect=lambda: now), patch.object(
            worker.time, "sleep", side_effect=advance,
        ) as wait:
            code, result = self.cli("--run-id", "damaged")
        wait.assert_called_once_with(worker.RunWaitReader.grace_sec)
        self.assertEqual((code, result["runs"]["damaged"]["status"]), (0, "done"))
        self.assertEqual(state_path.read_text(), "{")

    def test_empty_directory_retries_then_rejects_unpublished_run(self):
        for publishes in (True, False):
            with self.subTest(publishes=publishes):
                run_id = f"empty-{publishes}"
                (self.data / "runs" / run_id).mkdir(parents=True)
                now = 10.0

                def retry(delay):
                    nonlocal now
                    now += delay
                    if publishes:
                        self.write_run(run_id, "done")

                with patch.object(worker.time, "monotonic", side_effect=lambda: now), patch.object(
                    worker.time, "sleep", side_effect=retry,
                ) as wait:
                    code, result = self.cli("--run-id", run_id, "--timeout", "900")
                wait.assert_called_once_with(worker.RunWaitReader.grace_sec)
                self.assertEqual(code, 0 if publishes else 2)
                if not publishes:
                    self.assertIn("Unknown run_id", result["error"])

    def link(self, path, target, *, directory=False):
        try:
            path.symlink_to(target, target_is_directory=directory)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unavailable: {exc}")

    def test_symlinked_run_directory_and_snapshot_files_are_refused(self):
        outside = self.data / "outside"
        outside.mkdir()
        (outside / "summary.json").write_text('{"status":"done"}', encoding="utf-8")
        runs = self.data / "runs"
        runs.mkdir()
        self.link(runs / "linked", outside, directory=True)
        self.assertEqual(self.cli("--run-id", "linked")[0], 2)
        for index, filename in enumerate(("summary.json", "state.json", ".cancelled")):
            with self.subTest(filename=filename):
                run_id = f"linked-file-{index}"
                directory = self.write_run(run_id, "done")
                link = directory / filename
                link.unlink(missing_ok=True)
                # Reject links even when their targets stay inside the run directory.
                self.link(link, directory / "other.json")
                (directory / "other.json").write_text('{"status":"done"}', encoding="utf-8")
                self.assertEqual(self.cli("--run-id", run_id)[0], 2)
        self.assertEqual(worker._usage_disk_manifest(self.data), {})
    def test_any_all_and_timeout(self):
        self.write_run("finish", "done")
        self.write_run("active")
        args = ("--run-id", "finish", "--run-id", "active", "--timeout", "0.1")
        code, result = self.cli(*args)
        self.assertEqual(code, 0)
        self.assertEqual(result["running_run_ids"], ["active"])

        now = 10.0

        def advance(delay):
            nonlocal now
            now += delay

        with patch.object(worker.time, "monotonic", side_effect=lambda: now), patch.object(
            worker.time, "sleep", side_effect=advance,
        ):
            code, result = self.cli(*args, "--mode", "all")
        self.assertEqual(code, 124)
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["completed_run_ids"], ["finish"])
        self.assertEqual(result["running_run_ids"], ["active"])
        self.assertEqual(result["elapsed_sec"], 0.1)
        self.write_run("active", "error")
        self.assertEqual(self.cli(*args, "--mode", "all")[0], 0)

    def test_invalid_and_unknown_ids_rejected_before_waiting(self):
        invalid = [
            (), ("--run-id", ""), ("--run-id", "../other"), ("--run-id", r"folder\other"),
            ("--run-id", "C:drive"), ("--run-id", "bad..id"), ("--run-id", "NUL.txt"),
            ("--run-id", "one", "--run-id", "one"), ("--run-id", "missing"),
            ("--run-id", "one", "--timeout", "inf"), ("--run-id", "one", "--poll-interval", "nan"),
            ("--run-id", "one", "--timeout", "0"),
        ]
        with patch.object(worker.time, "sleep") as wait:
            for args in invalid:
                with self.subTest(args=args):
                    self.assertEqual(self.cli(*args)[0], 2)
            wait.assert_not_called()

    def test_transient_reads_are_distinct_from_pruned_runs(self):
        directory = self.write_run("moving")
        reader = worker.RunWaitReader(self.data)
        self.assertEqual(reader.read("moving", 1)["status"], "running")
        (directory / "summary.json").write_text("{", encoding="utf-8")
        (directory / "state.json").write_text("{", encoding="utf-8")
        self.assertEqual(reader.read("moving", 2)["status"], "running")
        shutil.rmtree(directory)
        self.assertEqual(reader.read("moving", 3)["wait_reason"], "state_disappeared")


class McpWaitTests(RunFilesTest):
    def setUp(self):
        super().setUp()
        self.manager = mcp_server.RunManager(self.data)
        self.addCleanup(self.manager.shutdown)
        self.server = mcp_server.McpServer(self.manager)

    def live_run(self, run_id, **fields):
        state = mcp_server.RunState(run_id=run_id, cwd=str(self.data), mode="read-only",
                                    config_mode="isolated", model=None, effort=None, prompt="", **fields)
        self.manager._runs[run_id] = state
        return state

    def call(self, *, token=None, **args):
        params = {"name": "wait_codex_task", "arguments": args}
        if token is not None:
            params["_meta"] = {"progressToken": token}
        result = self.server.handle_request({"id": 1, "method": "tools/call", "params": params})
        return result.get("result", result.get("error"))

    def command(self, state, event, item_id, raw, status):
        self.manager._handle_json_event(state, {
            "type": event, "item": {"id": item_id, "type": "command_execution", "command": raw,
                                    "status": status, "aggregated_output": "SUPER_SECRET"},
        })

    def test_live_timeout_counts_events_and_exposes_only_fixed_labels(self):
        state = self.live_run("worker")
        now = 10.0
        secret = '"/private path/cargo" test --token SUPER_SECRET /private/checkout'
        with patch.object(mcp_server.time, "monotonic", side_effect=lambda: now):
            self.command(state, "item.started", "first", secret, "in_progress")

            def step(*, timeout):
                nonlocal now
                now += timeout
                self.command(state, "item.started", "second", "npm --token SUPER_SECRET", "in_progress")
                self.command(state, "item.completed", "second", "npm --token SUPER_SECRET", "failed")

            with (
                patch.object(state.done_event, "wait", side_effect=step),
                patch.object(mcp_server, "_wait_limits", return_value=(1, 1)),
            ):
                response = self.call(run_id="worker")
        handoff = json.loads(response["content"][0]["text"])
        self.assertFalse(response["isError"])
        self.assertEqual(response["structuredContent"]["delta_events"], 2)
        self.assertEqual(handoff["delta_events"], 2)
        self.assertEqual(handoff["command_elapsed_sec"], 1.0)
        self.assertEqual(handoff["active_command_hint"], "cargo test")
        self.assertNotIn("SUPER_SECRET", json.dumps(response))
        self.assertNotIn("/private", json.dumps(response))
        self.assertEqual(mcp_server._safe_command_hint(r'"C:\Program Files\Python\python3.exe" script.py'), "python")
        self.assertIsNone(mcp_server._safe_command_hint("/private/SUPER_SECRET --token SUPER_SECRET"))

    def test_external_timeout_uses_persisted_item_identity_and_sequence(self):
        first = {"kind": "command", "status": "in_progress", "item_id": "a", "ts": 10,
                 "command": "go test --secret SUPER_SECRET"}
        other = {"kind": "command", "status": "completed", "item_id": "b", "ts": 15}
        self.write_run("external", source="cli", pid=os.getpid(), started_at=100, seq=1, events=[first])
        now = 10.0

        def update(delay):
            nonlocal now
            now += delay
            self.write_run("external", source="cli", pid=os.getpid(), started_at=100, seq=2, events=[first, other])

        with (
            patch.object(mcp_server.time, "monotonic", side_effect=lambda: now),
            patch.object(mcp_server.time, "time", return_value=120),
            patch.object(mcp_server.time, "sleep", side_effect=update),
            patch.object(mcp_server, "_wait_limits", return_value=(1, 1)),
        ):
            summary = self.call(run_id="external")["structuredContent"]
        self.assertEqual(summary["delta_events"], 1)
        self.assertEqual(summary["command_elapsed_sec"], 10.0)
        self.assertEqual(summary["active_command_hint"], "go test")
        self.assertNotIn("SUPER_SECRET", json.dumps(summary))

    def test_batch_any_returns_failures_as_handoffs_and_all_waits_for_rest(self):
        self.live_run("broken", status="error", error="worker failed")
        self.live_run("active")
        self.write_run("old", "done", diff_summary="old persisted diff")
        with patch.object(mcp_server, "_summarize_run_diff", side_effect=AssertionError("batch diff")):
            response = self.call(run_ids=["broken", "active", "old"])
        self.assertFalse(response["isError"])
        batch = response["structuredContent"]
        self.assertEqual(batch, json.loads(response["content"][0]["text"]))
        self.assertEqual(batch["completed_run_ids"], ["broken", "old"])
        self.assertEqual(batch["running_run_ids"], ["active"])
        self.assertFalse(batch["runs"]["broken"]["ok"])
        self.assertIsNone(batch["runs"]["broken"]["result"])
        self.assertNotIn("diff_summary", batch["runs"]["old"])
        self.assertNotIn("result", batch["runs"]["active"])
        now = 10.0

        def advance(predicate, timeout):
            nonlocal now
            now += timeout

        with (
            patch.object(mcp_server, "_wait_limits", return_value=(1, 1)),
            patch.object(mcp_server.time, "monotonic", side_effect=lambda: now),
            patch.object(self.manager._completion, "wait_for", side_effect=advance),
        ):
            batch = self.call(run_ids=["broken", "active"], wait_mode="all")["structuredContent"]
        self.assertTrue(batch["wait_timed_out"])
        self.assertEqual(batch["effective_timeout_sec"], 1)

    def test_batch_live_completion_notifies_condition_without_external_polling(self):
        self.live_run("first", status="done")
        self.live_run("second")
        waiting = threading.Event()
        output = []
        real_wait = self.manager._completion.wait_for

        def wait(predicate, timeout):
            self.assertGreater(timeout, 1)
            waiting.set()
            return real_wait(predicate, min(2, timeout))

        with patch.object(self.manager._completion, "wait_for", side_effect=wait), patch.object(
            worker, "read_run_snapshot", side_effect=AssertionError("live batch polled disk"),
        ):
            thread = threading.Thread(
                target=lambda: output.append(self.call(run_ids=["first", "second"], wait_mode="all")), daemon=True,
            )
            thread.start()
            self.assertTrue(waiting.wait(2))
            self.manager.cancel_run("second")
            thread.join(2)
        self.assertFalse(thread.is_alive())
        batch = output[0]["structuredContent"]
        self.assertFalse(batch["wait_timed_out"])
        self.assertEqual(batch["completed_run_ids"], ["first", "second"])
        self.assertEqual(batch["runs"]["second"]["status"], "cancelled")

    def test_mixed_batch_polls_external_and_reports_mcp_progress(self):
        self.live_run("live")
        self.write_run("external")
        now = 100.0
        sleeps = []

        def advance(predicate, timeout):
            nonlocal now
            now += timeout
            sleeps.append(timeout)
            if now >= 101:
                self.write_run("external", "done", result={"status": "done"})

        with (
            patch.object(mcp_server.time, "monotonic", side_effect=lambda: now),
            patch.object(self.manager._completion, "wait_for", side_effect=advance),
            patch.object(mcp_server, "WAIT_PROGRESS_INTERVAL_SEC", 0.5),
            patch.object(self.server, "write_message") as notify,
        ):
            batch = self.call(run_ids=["live", "external"], token="mixed")["structuredContent"]
        self.assertEqual(sleeps, [0.5, 0.5])
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[0]["params"]["progressToken"], "mixed")
        self.assertEqual(notify.call_args.args[0]["params"]["progress"], 0.5)
        self.assertEqual(batch["completed_run_ids"], ["external"])
        self.assertEqual(batch["running_run_ids"], ["live"])
        self.assertEqual(batch["runs"]["external"]["result"], {"status": "done"})

    def test_invalid_selection_and_batch_arguments_are_tool_errors(self):
        for args in (
            {}, {"run_id": "one", "run_ids": ["two"]}, {"run_ids": []}, {"run_ids": "one"},
            {"run_ids": ["one", "one"]}, {"run_ids": ["../../bad"]}, {"run_ids": [8]},
            {"run_ids": ["missing"]}, {"run_ids": ["one"], "wait_mode": "first"},
            {"run_ids": [str(i) for i in range(21)]}, {"run_ids": ["one"], "timeout": 0},
            {"run_id": "../bad"},
        ):
            with self.subTest(args=args):
                self.assertTrue(self.call(**args)["isError"])


class ReloadGuardTests(RunFilesTest):
    def test_external_cancel_is_active_until_terminal_state_is_published(self):
        directory = self.write_run("active")
        (directory / ".cancelled").touch()
        self.assertEqual(worker.find_active_runs(self.data), ["active"])
        self.write_run("active", "cancelled", files=("state.json",))
        self.assertEqual(worker.find_active_runs(self.data), [])

    def test_installer_defers_active_runs_but_preserves_force_and_skip(self):
        self.write_run("old", server_pid=0)
        directory = self.write_run("active", source="cli", pid=os.getpid())
        active = directory / "summary.json"
        for flags, expected, active_status in (
            ([], False, "running"), (["--force"], False, "running"),
            (["--force-reload"], True, "running"),
            (["--force-reload", "--skip-reload"], False, "running"),
            ([], True, "cancelled"),
        ):
            with self.subTest(flags=flags, status=active_status):
                self.write_run("active", active_status, source="cli", pid=os.getpid())
                output = io.StringIO()
                argv = ["install.py", "--plugin-only", "--skip-doctor",
                        "--plugins-dir", str(self.data / "plugins"), "--codex-home", str(self.data / "codex"), *flags]
                with (
                    patch.object(sys, "argv", argv),
                    patch.dict(os.environ, {"CODEX_WORKER_DATA_DIR": str(self.data), "ANTIGRAVITY_CSRF_TOKEN": "test"}),
                    patch.object(install, "install_plugin") as copy,
                    patch.object(install, "refresh_antigravity_mcp") as reload,
                    redirect_stdout(output),
                ):
                    self.assertEqual(install.main(), 0)
                copy.assert_called_once()
                self.assertEqual(reload.called, expected)
                self.assertEqual(json.loads(active.read_text())["status"], active_status)
                if not expected and "--skip-reload" not in flags:
                    self.assertIn("active or unresolved runs: active", output.getvalue())

    def test_unreadable_snapshot_is_a_reload_blocker_but_empty_directory_is_not(self):
        directory = self.write_run("unreadable", server_pid=0)
        (directory / "state.json").write_text("{", encoding="utf-8")
        (self.data / "runs" / "empty").mkdir()
        self.assertEqual(worker.find_active_runs(self.data), ["unreadable"])
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        # Damage it after startup reconciliation so the updater sees the unreadable file.
        self.write_run("unreadable", server_pid=0)
        (directory / "state.json").write_text("{", encoding="utf-8")
        with (
            patch.dict(os.environ, {"ANTIGRAVITY_CSRF_TOKEN": "test"}),
            patch.object(worker, "apply_local_update", return_value={"ok": True}),
            patch.object(mcp_server.threading, "Timer") as timer,
        ):
            status = manager.apply_update()
        self.assertTrue(status["reload_deferred"])
        self.assertEqual(status["active_run_ids"], ["unreadable"])
        timer.assert_not_called()

    def test_installer_checks_configured_data_dir_and_honors_explicit_override(self):
        plugins = self.data / "plugins"
        plugin_dir = plugins / "agy-codex-worker"
        plugin_dir.mkdir(parents=True)
        config = plugin_dir / "mcp_config.json"
        runtime = self.data / "configured data"
        config.write_text(json.dumps({
            "mcpServers": {"codex_worker": {"args": ["server.py", f"--data-dir={runtime}"]}},
        }), encoding="utf-8")
        self.write_run("custom", data_dir=runtime)
        argv = ["install.py", "--plugin-only", "--skip-doctor", "--plugins-dir", str(plugins),
                "--codex-home", str(self.data / "codex")]
        with (
            patch.dict(os.environ, {"CODEX_WORKER_DATA_DIR": str(self.data / "env"), "ANTIGRAVITY_CSRF_TOKEN": "test"}),
            patch.object(install, "detect_codex_bin", return_value=None),
            patch.object(install, "refresh_antigravity_mcp") as reload,
            redirect_stdout(io.StringIO()) as stdout,
        ):
            with patch.object(sys, "argv", argv):
                self.assertEqual(install.main(), 0)
            reload.assert_not_called()
            self.assertIn("active or unresolved runs: custom", stdout.getvalue())
            installed_args = json.loads(config.read_text())["mcpServers"]["codex_worker"]["args"]
            self.assertEqual(installed_args[-2:], ["--data-dir", str(runtime)])
            with patch.object(sys, "argv", argv + ["--data-dir", str(self.data / "override")]):
                self.assertEqual(install.main(), 0)
            reload.assert_called_once()

    def test_manifest_data_dir_expands_plugin_data_and_home(self):
        plugin = self.data / "plugin"
        plugin.mkdir()
        manifest = plugin / "plugin.json"
        for configured, expected in (
            ("${PLUGIN_DATA}/custom", self.data / "host-data" / "custom"),
            ("~/custom", Path("~/custom").expanduser()),
        ):
            with self.subTest(config=configured):
                manifest.write_text(json.dumps({
                    "mcpServers": {"agy-codex-worker_codex_worker": {"args": ["--data-dir", configured]}},
                }), encoding="utf-8")
                with patch.dict(os.environ, {"PLUGIN_DATA": str(self.data / "host-data")}):
                    value = install._configured_data_dir(plugin)
                    self.assertEqual(install._runtime_data_dir(plugin, value, None), expected.resolve())

    def test_panel_update_checks_its_data_dir_before_scheduling_and_before_posting(self):
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        self.write_run("stale", server_pid=0)
        self.write_run("active")
        with (
            patch.dict(os.environ, {"ANTIGRAVITY_CSRF_TOKEN": "test"}),
            patch.object(worker, "apply_local_update", side_effect=lambda *a, **kw: {"ok": True, "message": "Installed."}) as install_update,
            patch.object(worker, "check_github_update", return_value={"ok": True}),
            patch.object(mcp_server.threading, "Timer") as timer,
            patch.object(mcp_server.urllib.request, "build_opener") as opener,
        ):
            deferred = manager.apply_update()
            self.assertTrue(deferred["ok"])
            self.assertTrue(deferred["reload_deferred"])
            self.assertFalse(deferred["auto_reloading"])
            self.assertEqual(deferred["active_run_ids"], ["active"])
            self.assertIn("Installed.", deferred["message"])
            timer.assert_not_called()

            self.write_run("active", "done")
            self.assertTrue(manager.apply_update()["auto_reloading"])
            callback = timer.call_args.args[1]
            self.write_run("late")
            callback()
            opener.assert_not_called()
            late_status = manager.check_update()
            self.assertTrue(late_status["reload_deferred"])
            self.assertFalse(late_status["auto_reloading"])
            self.assertEqual(late_status["active_run_ids"], ["late"])
            self.assertIn("late", late_status["reload_message"])

            self.write_run("late", "cancelled")
            self.assertTrue(manager.apply_update()["auto_reloading"])
            timer.call_args.args[1]()
            opener.return_value.open.assert_called_once()
            self.assertTrue(install_update.call_args.kwargs["skip_reload"])

    def test_panel_update_wire_skip_takes_precedence_over_force(self):
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        server = mcp_server.McpServer(manager)
        self.write_run("active")

        def apply(**args):
            reply = server.handle_request({
                "id": 1, "method": "tools/call",
                "params": {"name": "apply_codex_update", "arguments": args},
            })
            return reply["result"]

        schema = next(tool["inputSchema"] for tool in server.handle_request({"id": 1, "method": "tools/list"})[
            "result"
        ]["tools"] if tool["name"] == "apply_codex_update")
        self.assertEqual(set(schema["properties"]), {"force_reload", "skip_reload"})
        with (
            patch.dict(os.environ, {"ANTIGRAVITY_CSRF_TOKEN": "test"}),
            patch.object(worker, "apply_local_update", side_effect=lambda *a, **kw: {"ok": True}) as install_update,
            patch.object(mcp_server.threading, "Timer") as timer,
            patch.object(mcp_server.urllib.request, "build_opener") as opener,
        ):
            self.assertTrue(apply(force_reload=1)["isError"])
            self.assertFalse(apply(force_reload=True, skip_reload=True)["structuredContent"]["auto_reloading"])
            timer.assert_not_called()
            self.assertTrue(apply(force_reload=True)["structuredContent"]["auto_reloading"])
            timer.call_args.args[1]()
            opener.return_value.open.assert_called_once()
            self.assertEqual(install_update.call_count, 2)
            self.assertTrue(all(call.kwargs["skip_reload"] for call in install_update.call_args_list))

    def test_worker_admission_and_reload_cannot_cross_the_scan_and_post(self):
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        params = {"cwd": str(self.data), "prompt": "Test admission"}

        def update_during_start():
            status = manager.apply_update()
            self.assertTrue(status["reload_deferred"])
            self.assertEqual(len(status["active_run_ids"]), 1)
            raise ValueError("Test stops before launching Codex.")

        def start_during_post(*args, **kwargs):
            with self.assertRaisesRegex(ValueError, "reload is pending"):
                manager.start_run(params)
            return opener.return_value.open.return_value

        with (
            patch.dict(os.environ, {"ANTIGRAVITY_CSRF_TOKEN": "test"}),
            patch.object(worker, "apply_local_update", side_effect=lambda *a, **kw: {"ok": True}),
            patch.object(mcp_server.threading, "Timer") as timer,
            patch.object(mcp_server.urllib.request, "build_opener") as opener,
            patch.object(manager, "_get_codex_bin", side_effect=update_during_start) as discover,
        ):
            with self.assertRaisesRegex(ValueError, "Test stops"):
                manager.start_run(params)
            timer.assert_not_called()
            self.assertTrue(manager.apply_update()["auto_reloading"])
            with self.assertRaisesRegex(ValueError, "reload is pending"):
                manager.start_run(params)
            opener.return_value.open.side_effect = start_during_post
            timer.call_args.args[1]()
            discover.assert_called_once()
            opener.return_value.open.assert_called_once()
            self.assertFalse(manager._reload_pending)


class LegacyMigrationTests(RunFilesTest):
    def setUp(self):
        super().setUp()
        self.plugins = self.data / "plugins"
        self.legacy = self.plugins / "codex-in-anti"
        self.current = self.plugins / "agy-codex-worker"
        self.source = worker.get_default_plugin_data_dir("codex-in-anti")
        self.target = worker.get_default_plugin_data_dir()
        self.argv = [
            "install.py", "--plugin-only", "--skip-doctor", "--plugins-dir", str(self.plugins),
            "--codex-home", str(self.data / "codex"),
        ]
        environment = patch.dict(os.environ, {"ANTIGRAVITY_CSRF_TOKEN": "test"})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("CODEX_WORKER_DATA_DIR", "PLUGIN_DATA", "CODEX_BIN"):
            os.environ.pop(name, None)

    def legacy_plugin(self, *, repo=None, data_dir="${PLUGIN_DATA}", env=None, command="python3"):
        (self.legacy / "server").mkdir(parents=True)
        for name in ("mcp_server.py", "codex_run.py"):
            (self.legacy / "server" / name).touch()
        args = ["${PLUGIN_ROOT}/server/mcp_server.py"]
        if data_dir is not None:
            args.extend(("--data-dir", data_dir))
        (self.legacy / "plugin.json").write_text('{"name":"codex-in-anti"}', encoding="utf-8")
        (self.legacy / "mcp_config.json").write_text(json.dumps({
            "mcpServers": {"codex_worker": {
                "command": command, "args": args,
                "env": env or {},
            }},
        }), encoding="utf-8")
        if repo is not None:
            (self.legacy / "install_meta.json").write_text(json.dumps({"repo": repo}), encoding="utf-8")

    def install(self, *extra):
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(sys, "argv", [*self.argv, *extra]),
            patch.object(install, "detect_codex_bin", return_value=None),
            patch.object(install, "refresh_antigravity_mcp") as refresh,
            redirect_stdout(out), redirect_stderr(err),
        ):
            code = install.main()
        return code, out.getvalue() + err.getvalue(), refresh

    def tree(self, root):
        return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}

    def ledger(self, root):
        return [json.loads(line) for line in (root / "usage_ledger.jsonl").read_text().splitlines()]

    def test_legacy_install_preserves_original_and_relocates_run_paths(self):
        self.legacy_plugin(repo="LaymanBrian/codex-worker")
        run_path = self.source / "runs" / "legacy"
        outside = self.source.with_name("codex-in-anti-other") / "codex.log"
        self.write_run("legacy", "done", data_dir=self.source, log_file=str(run_path / "codex.log"),
                       result={"output_file": str(run_path / "output.json"), "elsewhere": str(outside)})
        (run_path / "codex.log").write_text("worker log")
        archived = {"run_id": "pruned", "source": "mcp", "model": "test", "status": "done",
                    "usage_repaired": True, "tokens_used": 27}
        self.assertTrue(worker.append_usage_ledger(self.source, archived))
        self.assertTrue(worker.refresh_usage_snapshot(self.source, rebuild=True))
        self.assertTrue(worker.append_usage_ledger(self.source, archived))
        for name in ("sessions.json", "update_check.json", "usage_ledger.jsonl.bak", "install_meta.json"):
            (self.source / name).write_text(name)
        for name in (".usage_snapshot.lock", ".usage_ledger.lock", "legacy.lock"):
            (self.source / name).write_bytes(b"source lock")
        self.target.mkdir()
        (self.target / "usage_snapshot.json").write_bytes((self.source / "usage_snapshot.json").read_bytes())
        before = self.tree(self.source)

        code, output, refresh = self.install()
        self.assertEqual(code, 0, output)
        self.assertEqual(set(self.plugins.iterdir()), {self.current})
        refresh.assert_called_once_with()
        plugin = json.loads((self.current / "plugin.json").read_bytes())
        self.assertEqual((plugin["name"], plugin["displayName"]), (worker.PLUGIN_NAME, worker.PLUGIN_NAME))
        self.assertEqual(install._configured_data_dir(self.current), "${PLUGIN_DATA}")
        self.assertEqual(worker.get_shared_runs_dir(), self.target / "runs")

        run = self.target / "runs" / "legacy"
        for name in ("state.json", "summary.json"):
            state = json.loads((run / name).read_bytes())
            self.assertEqual(state["log_file"], str(run / "codex.log"))
            self.assertEqual(state["result"]["output_file"], str(run / "output.json"))
            self.assertEqual(state["result"]["elsewhere"], str(outside))
        self.assertEqual((run / "codex.log").read_text(), "worker log")
        self.assertEqual(self.ledger(self.target), [archived])
        for name in ("sessions.json", "update_check.json", "usage_ledger.jsonl.bak", "install_meta.json"):
            self.assertEqual((self.target / name).read_text(), name)
        self.assertEqual(worker._ledger_append_stamp(self.target)["fingerprint"],
                         worker._fingerprint(self.target / "usage_ledger.jsonl"))
        for name in (".usage_snapshot.lock", ".usage_ledger.lock", "legacy.lock"):
            filename = self.target / name
            self.assertTrue(not filename.exists() or filename.read_bytes() != b"source lock")
        self.assertFalse((self.target / "usage_snapshot.json").exists())
        self.assertTrue(worker.refresh_usage_snapshot(self.target, rebuild=True))
        self.assertEqual(worker.load_usage_snapshot(self.target)["data_dir"], str(self.target.resolve()))
        self.assertEqual(self.tree(self.source), before)

    def test_existing_destination_wins_run_conflicts_and_ledger_respects_repairs(self):
        self.legacy_plugin()
        for root, note in ((self.source, "old"), (self.target, "new")):
            self.write_run("collision", "done", data_dir=root, note=note)
            self.assertTrue(worker.append_usage_ledger(root, {
                "run_id": "collision", "status": "done", "tokens_used": 3 if note == "old" else 8,
            }))
            (root / "sessions.json").write_text(note)
        self.write_run("only-old", "done", data_dir=self.source)
        self.write_run("only-new", "done", data_dir=self.target)
        for root, repaired, count in ((self.source, True, 27), (self.target, False, 2)):
            self.assertTrue(worker.append_usage_ledger(root, {
                "run_id": "pruned", "status": "done", "tokens_used": count, "usage_repaired": repaired,
            }))
        self.assertTrue(worker.append_usage_ledger(self.target, {"run_id": "new-only", "tokens_used": 10}))
        before = self.tree(self.source)
        for _ in range(2):
            code, output, _ = self.install()
            self.assertEqual(code, 0, output)
            runs = self.target / "runs"
            self.assertEqual({p.name for p in runs.iterdir()}, {"collision", "only-old", "only-new"})
            self.assertEqual(json.loads((runs / "collision/state.json").read_text())["note"], "new")
            rows = self.ledger(self.target)
            self.assertEqual(len(rows), 3)
            self.assertEqual({row["run_id"]: row["tokens_used"] for row in rows},
                             {"collision": 8, "pruned": 27, "new-only": 10})
            self.assertEqual((self.target / "sessions.json").read_text(), "new")
            self.assertEqual(self.tree(self.source), before)
        shutil.rmtree(self.target / "runs" / "only-old")
        self.assertEqual(self.install()[0], 0)
        self.assertFalse((self.target / "runs" / "only-old").exists(), "retained backup must not resurrect pruned runs")

    def test_active_or_unresolved_in_any_candidate_root_blocks_all_writes(self):
        custom, override, env = (self.data / name for name in ("custom", "override", "env"))
        self.legacy_plugin(data_dir=str(custom))
        self.current.mkdir()
        (self.current / "sentinel").write_text("existing plugin")
        os.environ["CODEX_WORKER_DATA_DIR"] = str(env)
        roots = (self.source, self.target, custom, override, env)
        for active_root in roots:
            with self.subTest(active_root=active_root):
                run = self.write_run("active", data_dir=active_root, source="cli",
                                     wrapper_pid=os.getpid(), pid=0)
                if active_root == override:
                    (run / "state.json").write_text("{")
                paths = (self.plugins, *roots)
                before = [self.tree(path) for path in paths]
                code, output, refresh = self.install("--data-dir", str(override), "--skip-reload")
                self.assertEqual(code, worker.LEGACY_CUTOVER_DEFERRED)
                self.assertIn(str(active_root.resolve()), output)
                self.assertIn("active or unresolved runs", output)
                self.assertEqual([self.tree(path) for path in paths], before)
                self.assertFalse((self.data / "codex").exists())
                refresh.assert_not_called()
                shutil.rmtree(run)

    def test_late_start_aborts_before_publishing_staged_plugin(self):
        self.legacy_plugin()
        original = install.install_plugin

        def stage_and_start(*args, **kwargs):
            module = original(*args, **kwargs)
            self.write_run("late", data_dir=self.source)
            return module

        with patch.object(install, "install_plugin", side_effect=stage_and_start):
            code, output, refresh = self.install()
        self.assertEqual(code, worker.LEGACY_CUTOVER_DEFERRED)
        self.assertIn("late", output)
        self.assertTrue(self.legacy.is_dir())
        self.assertFalse(self.current.exists())
        refresh.assert_not_called()

    def test_run_starting_during_copy_never_publishes_staged_data(self):
        self.legacy_plugin()
        historical = self.write_run("historical", "done", data_dir=self.source).resolve()
        historical_row = {"run_id": "historical", "status": "done", "tokens_used": 27}
        self.assertTrue(worker.append_usage_ledger(self.source, historical_row))
        self.write_run("existing", "done", data_dir=self.target)
        self.assertTrue(worker.append_usage_ledger(self.target, {"run_id": "existing", "status": "done"}))
        (self.target / "usage_snapshot.json").write_bytes(b"original snapshot")
        copytree = shutil.copytree

        for root in (self.source, self.target):
            with self.subTest(late_root=root):
                after_worker_start = None

                def copy_then_start(src, dest, *args, **kwargs):
                    nonlocal after_worker_start
                    result = copytree(src, dest, *args, **kwargs)
                    if src == historical:
                        self.write_run("new-active", data_dir=root)
                        after_worker_start = self.tree(self.target)
                    return result

                with patch.object(install.shutil, "copytree", side_effect=copy_then_start):
                    code, output, refresh = self.install()
                self.assertEqual(code, worker.LEGACY_CUTOVER_DEFERRED, output)
                self.assertIn("new-active", output)
                self.assertEqual(self.tree(self.target), after_worker_start)
                self.assertFalse((self.target / "runs" / "historical").exists())
                self.assertFalse(list(self.data.rglob(".agy-data-*")))
                self.assertTrue(self.legacy.is_dir())
                self.assertFalse(self.current.exists())
                refresh.assert_not_called()
                shutil.rmtree(root / "runs" / "new-active")

        self.write_run("historical", "done", data_dir=self.source, handoff="updated before retry")
        code, output, _ = self.install()
        self.assertEqual(code, 0, output)
        run = json.loads((self.target / "runs/historical/summary.json").read_bytes())
        self.assertEqual(run["handoff"], "updated before retry")
        self.assertIn(historical_row, self.ledger(self.target))

    def test_final_guard_failure_leaves_even_an_absent_destination_untouched(self):
        self.legacy_plugin()
        self.write_run("historical", "done", data_dir=self.source)
        error = install.CutoverDeferred("could not verify run state before publication")
        with patch.object(install, "_check_cutover_runs", side_effect=[None, None, error]):
            code, output, refresh = self.install()
        self.assertEqual(code, worker.LEGACY_CUTOVER_DEFERRED, output)
        self.assertIn(str(error), output)
        self.assertTrue(self.legacy.is_dir())
        self.assertFalse(self.current.exists())
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.data.rglob(".agy-data-*")))
        refresh.assert_not_called()

    def test_terminal_ledger_append_during_staging_is_not_overwritten(self):
        self.legacy_plugin()
        self.write_run("historical", "done", data_dir=self.source)
        self.assertTrue(worker.append_usage_ledger(self.source, {"run_id": "historical", "status": "done"}))
        first = {"run_id": "existing", "status": "done"}
        late = {"run_id": "newly-archived", "status": "done"}
        self.assertTrue(worker.append_usage_ledger(self.target, first))
        stage = install._stage_legacy_data

        def stage_then_append(*args, **kwargs):
            result = stage(*args, **kwargs)
            self.assertTrue(worker.append_usage_ledger(self.target, late))
            return result

        with patch.object(install, "_stage_legacy_data", side_effect=stage_then_append):
            code, output, refresh = self.install()
        self.assertEqual(code, worker.LEGACY_CUTOVER_DEFERRED, output)
        self.assertIn("Usage history changed while staging", output)
        self.assertEqual(self.ledger(self.target), [first, late])
        self.assertFalse((self.target / "runs").exists())
        self.assertTrue(self.legacy.is_dir())
        self.assertFalse(list(self.data.rglob(".agy-data-*")))
        refresh.assert_not_called()

    def test_retirement_failure_restores_existing_plugin_and_leaves_backup_data(self):
        self.legacy_plugin()
        self.current.mkdir()
        (self.current / "sentinel").write_text("previous installation")
        self.write_run("legacy", "done", data_dir=self.source)
        self.assertTrue(worker.append_usage_ledger(self.source, {"run_id": "legacy", "status": "done"}))
        self.write_run("existing", "done", data_dir=self.target)
        self.assertTrue(worker.append_usage_ledger(self.target, {"run_id": "existing", "status": "done"}))
        (self.target / "usage_snapshot.json").write_bytes(b"previous snapshot")
        before = self.tree(self.plugins), self.tree(self.source), self.tree(self.target)
        rename = Path.rename

        def fail_on_legacy(path, target):
            if path == self.legacy:
                raise PermissionError("legacy plugin still open")
            return rename(path, target)

        with patch.object(Path, "rename", fail_on_legacy):
            code, output, refresh = self.install()
        self.assertNotEqual(code, 0)
        self.assertIn("legacy plugin still open", output)
        self.assertEqual((self.tree(self.plugins), self.tree(self.source), self.tree(self.target)), before)
        refresh.assert_not_called()
        self.assertEqual(self.install()[0], 0)
        self.assertFalse(self.legacy.exists())
        self.assertTrue((self.target / "runs/legacy/state.json").is_file())

    def test_default_data_can_migrate_without_legacy_plugin_files(self):
        self.write_run("orphan-history", "done", data_dir=self.source)
        before = self.tree(self.source)
        code, output, _ = self.install()
        self.assertEqual(code, 0, output)
        self.assertTrue((self.target / "runs/orphan-history/summary.json").is_file())
        self.assertEqual(self.tree(self.source), before)

    def test_unrelated_legacy_directory_and_data_are_left_alone(self):
        self.legacy_plugin(repo="Somebody/codex-in-anti")
        self.write_run("other-plugin", data_dir=self.source)
        before = self.tree(self.legacy), self.tree(self.source)
        code, output, _ = self.install()
        self.assertEqual(code, 0, output)
        self.assertIn("Leaving unrelated or unrecognized plugin", output)
        self.assertTrue(self.current.is_dir())
        self.assertEqual((self.tree(self.legacy), self.tree(self.source)), before)
        self.assertFalse(self.target.exists())

    def test_ambiguous_legacy_identity_never_retires_plugin(self):
        self.write_run("legacy", "done", data_dir=self.source)
        for missing, repo in (
            (("mcp_config.json",), "LaymanBrian/codex-worker"),
            (("server/mcp_server.py",), "LaymanBrian/codex-worker"),
            (("plugin.json",), "LaymanBrian/codex-worker"),
            (("server/codex_run.py",), None),
        ):
            with self.subTest(missing=missing):
                self.legacy_plugin(repo=repo)
                for path in missing:
                    (self.legacy / path).unlink()
                before = self.tree(self.legacy), self.tree(self.source)
                code, output, _ = self.install()
                self.assertEqual(code, 0, output)
                self.assertIn("Leaving unrelated or unrecognized plugin", output)
                self.assertEqual((self.tree(self.legacy), self.tree(self.source)), before)
                self.assertFalse(self.target.exists())
                shutil.rmtree(self.legacy)

    def test_configured_data_env_is_checked_for_legacy_and_current_and_preserved(self):
        legacy_root, current_root = (self.data / name for name in ("legacy env", "current env"))
        self.legacy_plugin(data_dir=None, env={"CODEX_WORKER_DATA_DIR": str(legacy_root)})
        self.current.mkdir()
        config = self.current / "mcp_config.json"
        config.write_text(json.dumps({"mcpServers": {"codex_worker": {
            "args": ["${PLUGIN_ROOT}/server/mcp_server.py", "--data-dir", "${PLUGIN_DATA}"],
            "env": {"CODEX_WORKER_DATA_DIR": str(current_root)},
        }}}), encoding="utf-8")
        for root in (legacy_root, current_root):
            with self.subTest(root=root):
                active = self.write_run("env-active", data_dir=root)
                before = self.tree(self.plugins)
                code, output, refresh = self.install()
                self.assertEqual(code, worker.LEGACY_CUTOVER_DEFERRED, output)
                self.assertIn(str(root), output)
                self.assertEqual(self.tree(self.plugins), before)
                refresh.assert_not_called()
                shutil.rmtree(active)
        shutil.rmtree(self.current)
        code, output, _ = self.install()
        self.assertEqual(code, 0, output)
        server = json.loads(config.read_bytes())["mcpServers"]["codex_worker"]
        self.assertEqual(server["env"]["CODEX_WORKER_DATA_DIR"], str(legacy_root))
        self.assertEqual(server["args"][-2:], ["--data-dir", str(legacy_root)])

    def test_in_place_reload_checks_custom_config_env_even_with_default_argument(self):
        custom = self.data / "current env only"
        self.current.mkdir(parents=True)
        config = self.current / "mcp_config.json"
        config.write_text(json.dumps({"mcpServers": {"codex_worker": {
            "args": ["${PLUGIN_ROOT}/server/mcp_server.py", "--data-dir", "${PLUGIN_DATA}"],
            "env": {"CODEX_WORKER_DATA_DIR": str(custom)},
        }}}), encoding="utf-8")
        self.write_run("env-active", data_dir=custom)
        code, output, refresh = self.install()
        self.assertEqual(code, 0, output)
        self.assertIn("active or unresolved runs: env-active", output)
        refresh.assert_not_called()
        server = json.loads(config.read_bytes())["mcpServers"]["codex_worker"]
        self.assertEqual(server["env"]["CODEX_WORKER_DATA_DIR"], str(custom))
        self.assertEqual(server["args"][-2:], ["--data-dir", "${PLUGIN_DATA}"])

    def test_inherited_env_inside_retired_plugin_is_relocated_separately_from_args(self):
        explicit = self.data / "explicit data"
        old_env = self.legacy / "env data"
        env = "CODEX_WORKER_DATA_DIR"
        self.legacy_plugin(data_dir=str(explicit), env={env: str(old_env)})
        self.write_run("old-env", "done", data_dir=old_env, output_file=str(old_env / "artifact"))
        code, output, _ = self.install()
        self.assertEqual(code, 0, output)
        new_env = self.current / old_env.name
        server = json.loads((self.current / "mcp_config.json").read_bytes())["mcpServers"]["codex_worker"]
        self.assertEqual(server["args"][-2:], ["--data-dir", str(explicit)])
        self.assertEqual(server["env"][env], str(new_env))
        state = json.loads((new_env / "runs/old-env/state.json").read_bytes())
        self.assertEqual(state["output_file"], str(new_env / "artifact"))

    def test_external_custom_config_and_pins_survive_migration(self):
        custom = self.data / "custom data"
        interpreter = self.data / "pinned Python"
        codex = self.data / "pinned Codex"
        interpreter.touch()
        codex.touch()
        self.legacy_plugin(data_dir=str(custom), command=str(interpreter),
                           env={"CODEX_BIN": str(codex), "CODEX_WORKER_NODE_EXE": "node-pin",
                                "CODEX_WAIT_MAX_TIMEOUT": "230"})
        self.write_run("custom-history", "done", data_dir=custom)
        before = self.tree(custom)
        code, output, _ = self.install()
        self.assertEqual(code, 0, output)
        server = json.loads((self.current / "mcp_config.json").read_bytes())["mcpServers"]["codex_worker"]
        self.assertEqual(server["command"], str(interpreter))
        self.assertEqual(server["args"][-1], str(custom))
        self.assertEqual({k: server["env"][k] for k in ("CODEX_BIN", "CODEX_WORKER_NODE_EXE", "CODEX_WAIT_MAX_TIMEOUT")},
                         {"CODEX_BIN": str(codex), "CODEX_WORKER_NODE_EXE": "node-pin", "CODEX_WAIT_MAX_TIMEOUT": "230"})
        self.assertEqual(self.tree(custom), before)

    def test_scoped_custom_data_remains_within_equivalent_new_root(self):
        for variable, original, renamed in (
            ("${PLUGIN_DATA}", self.source, self.target),
            ("${PLUGIN_ROOT}", self.legacy, self.current),
        ):
            with self.subTest(variable=variable):
                self.legacy_plugin(data_dir=f"{variable}/My Data")
                source, target = original / "My Data", renamed / "My Data"
                self.write_run("custom-history", "done", data_dir=source, output_file=str(source / "artifact"))
                before = self.tree(self.source)
                code, output, _ = self.install()
                self.assertEqual(code, 0, output)
                self.assertEqual(install._configured_data_dir(self.current), f"{variable}/My Data")
                state = json.loads((target / "runs/custom-history/state.json").read_bytes())
                self.assertEqual(state["output_file"], str(target / "artifact"))
                self.assertEqual(self.tree(self.source), before)
                shutil.rmtree(self.current)

    def test_force_bypasses_legacy_guard_but_skip_still_controls_refresh(self):
        self.legacy_plugin()
        self.write_run("active", data_dir=self.source)
        code, output, refresh = self.install("--force-reload", "--skip-reload")
        self.assertEqual(code, 0, output)
        self.assertTrue((self.source / "runs/active/state.json").is_file())
        self.assertTrue(self.current.is_dir())
        refresh.assert_not_called()
        self.assertIn("codex-in-anti was retired and agy-codex-worker was installed", output)
        self.assertIn("codex-in-anti_codex_worker from the old updater is expected", output)
        self.assertIn("Plugins Manager", output)


class RenamedUpdateTests(RunFilesTest):
    def test_infer_install_args_preserves_paths_scope_and_reload_flags(self):
        skills = self.data / "My Skills"
        plugins = self.data / "My Plugins"
        runtime = self.data / "My Data"
        for name in ("codex-in-anti", "agy-codex-worker"):
            with self.subTest(name=name):
                self.assertEqual(worker._infer_install_args(
                    {"skills_dir": str(skills)}, plugins / name, data_dir=runtime,
                    skip_reload=True, force_reload=True,
                ), ["--plugins-dir", str(plugins), "--skills-dir", str(skills),
                    "--data-dir", str(runtime.resolve()), "--skip-reload", "--force-reload"])
        self.assertEqual(worker._infer_install_args({"plugins_dir": str(plugins), "skills_dir": None}, None),
                         ["--plugins-dir", str(plugins), "--plugin-only"])
        self.assertEqual(worker._infer_install_args({"plugins_dir": None}, skills / "codex-worker"),
                         ["--skills-dir", str(skills), "--skill-only"])

    def test_update_checks_canonical_repository_for_our_legacy_metadata(self):
        meta = {"repo": "LaymanBrian/codex-worker", "commit": "b" * 40, "branch": "main"}
        latest = {"remote_commit": "a" * 40, "remote_short_commit": "a" * 7}
        with (
            patch.dict(os.environ, {"CODEX_WORKER_UPDATE_REPO": "", "CODEX_WORKER_UPDATE_BRANCH": ""}),
            patch.object(worker, "load_install_meta", return_value=meta),
            patch.object(worker, "_fetch_github_latest_commit", return_value=latest) as fetch,
        ):
            info = worker.check_github_update(self.data, force=True)
        self.assertTrue(info["update_available"])
        self.assertEqual(info["repo"], "LaymanBrian/agy-codex-worker")
        fetch.assert_called_once_with(info["repo"], "main", meta["commit"])

    def test_git_and_archive_update_forward_paths_and_report_deferred_child(self):
        runtime = self.data / "worker data"
        archive_root = self.data / "release"
        base = self.data / "plugins" / "codex-in-anti"
        repo = "LaymanBrian/agy-codex-worker"
        command = ["--skip-doctor", "--plugins-dir", str(base.parent), "--plugin-only",
                   "--data-dir", str(runtime.resolve()), "--skip-reload", "--force-reload"]
        rejected = subprocess.CompletedProcess([], worker.LEGACY_CUTOVER_DEFERRED, "", "legacy workers active")
        accepted = subprocess.CompletedProcess([], 0, "", "")
        meta = {"repo": "LaymanBrian/codex-worker", "skills_dir": None}
        with (
            patch.dict(os.environ, {"CODEX_WORKER_UPDATE_REPO": "", "CODEX_WORKER_UPDATE_BRANCH": ""}),
            patch.object(worker, "load_install_meta", return_value=meta),
            patch.object(worker, "_fetch_github_latest_commit", return_value={"remote_commit": "a" * 40}),
            patch.object(worker, "_download_github_archive") as download,
            patch.object(worker, "_safe_extract_tar_gz", return_value=(archive_root, None)),
            patch.object(worker.subprocess, "run", return_value=rejected) as run,
        ):
            result = worker.apply_local_update(runtime, install_base_dir=base, skip_reload=True, force_reload=True)
        self.assertFalse(result["ok"])
        self.assertTrue(result["reload_deferred"])
        self.assertIn("legacy workers active", result["error"])
        download.assert_called_once()
        self.assertEqual(download.call_args.args[0], repo)
        self.assertEqual(run.call_args.args[0][1:], [str(archive_root / "install.py"), *command])
        self.assertEqual(run.call_args.kwargs["env"]["CODEX_WORKER_DATA_DIR"], str(runtime.resolve()))

        source = self.data / "checkout"
        base = base.with_name("agy-codex-worker")
        meta = {**meta, "source_repo_dir": str(source), "repo": repo}
        with (
            patch.object(worker, "load_install_meta", return_value=meta),
            patch.object(worker, "_can_auto_update_repo", return_value=True),
            patch.object(worker, "run_git", side_effect=[
                accepted, subprocess.CompletedProcess([], 0, "old", ""),
                subprocess.CompletedProcess([], 0, "new", ""), subprocess.CompletedProcess([], 0, "new", ""),
            ]),
            patch.object(worker.subprocess, "run", return_value=accepted) as run,
        ):
            result = worker.apply_local_update(runtime, install_base_dir=base, skip_reload=True, force_reload=True)
        self.assertTrue(result["ok"])
        self.assertTrue(result["updated"])
        self.assertEqual(run.call_args_list[0].args[0], ["git", "-C", str(source), "pull", "--ff-only", "origin", "main"])
        self.assertEqual(run.call_args.args[0][1:], [str(source / "install.py"), *command])

    def test_mcp_update_blocks_legacy_admission_and_refreshes_only_new_name(self):
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        base = self.data / "plugins" / "codex-in-anti"

        def update(*args, **kwargs):
            with self.assertRaisesRegex(ValueError, "reload is pending"):
                manager.start_run({"cwd": str(self.data), "prompt": "No concurrent legacy admission"})
            return {"ok": True}

        with (
            patch.object(mcp_server, "PLUGIN_ROOT", base),
            patch.dict(os.environ, {"ANTIGRAVITY_CSRF_TOKEN": "test"}),
            patch.object(worker, "apply_local_update", side_effect=update) as installer,
            patch.object(mcp_server.threading, "Timer") as timer,
            patch.object(mcp_server.urllib.request, "build_opener") as opener,
        ):
            self.write_run("active")
            blocked = manager.apply_update()
            self.assertFalse(blocked["ok"])
            self.assertEqual(blocked["active_run_ids"], ["active"])
            installer.assert_not_called()
            self.write_run("active", "done")
            self.assertTrue(manager.apply_update()["auto_reloading"])
            installer.assert_called_once_with(self.data.resolve(), install_base_dir=base,
                                              skip_reload=True, force_reload=False)
            timer.call_args.args[1]()
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(json.loads(request.data), {"serverName": "agy-codex-worker_codex_worker"})
        self.assertFalse(manager._reload_pending)

    def test_mcp_public_tool_names_and_new_resource_registration(self):
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        server = mcp_server.McpServer(manager)
        listed = server.handle_request({"id": 1, "method": "tools/list"})["result"]["tools"]
        tools = {tool["name"]: tool for tool in listed}
        self.assertTrue({"start_codex_task", "wait_codex_task", "open_codex_panel", "get_codex_usage",
                         "check_codex_update", "apply_codex_update"} <= tools.keys())
        uri = "ui://agy-codex-worker/app.html"
        for name in ("start_codex_task", "open_codex_panel"):
            self.assertEqual(tools[name]["_meta"]["ui"]["resourceUri"], uri)
        self.assertEqual(tools["open_codex_panel"]["_meta"]["com.google.antigravity/ui"]["entrypoints"], [
            {"type": "aux_pane", "title": "agy-codex-worker"}, {"type": "global", "title": "agy-codex-worker"},
        ])
        resources = server.handle_request({"id": 3, "method": "resources/list"})["result"]["resources"]
        self.assertEqual([resource["uri"] for resource in resources], [uri])
        read = server.handle_request({"id": 2, "method": "resources/read", "params": {"uri": uri}})
        self.assertIn("<title>agy-codex-worker</title>", read["result"]["contents"][0]["text"])


if __name__ == "__main__":
    unittest.main()
