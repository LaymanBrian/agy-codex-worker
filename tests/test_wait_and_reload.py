"""Offline tests for CLI/MCP wait contracts and guarded reloads."""

import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugin" / "codex-in-anti" / "server"))

import install
import mcp_server

worker = mcp_server.codex_run


class RunFilesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)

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
        plugin_dir = plugins / "codex-in-anti"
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
            ("~/custom", Path.home() / "custom"),
        ):
            with self.subTest(config=configured):
                manifest.write_text(json.dumps({
                    "mcpServers": {"codex-in-anti_codex_worker": {"args": ["--data-dir", configured]}},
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


if __name__ == "__main__":
    unittest.main()
