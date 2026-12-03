"""Offline tests for rollout accounting, ledger repair, and reconnect recovery."""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugin" / "codex-in-anti" / "server"))

import mcp_server

worker = mcp_server.codex_run


def usage(units):
    return {
        "input_tokens": units * 10,
        "cached_input_tokens": units * 6,
        "output_tokens": units,
        "reasoning_output_tokens": units,
    }


class UsageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / "plugin_data"
        self.home = self.root / ".codex"
        self.sessions = self.home / "sessions" / "2026" / "12" / "03"
        self.sessions.mkdir(parents=True)
        self.midnight = datetime(2026, 12, 3).timestamp()
        now = self.midnight + 3600
        for cache in (worker._usage_rollout_index, worker._read_usage_rollout):
            cache.cache_clear()
            self.addCleanup(cache.cache_clear)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromtimestamp(now, tz)

        for override in (
            patch.dict(os.environ, {"CODEX_HOME": str(self.home), "ANTIGRAVITY_BRAIN_DIR": str(self.root)}),
            patch.object(worker, "datetime", Clock),
        ):
            override.start()
            self.addCleanup(override.stop)

    def at(self, second):
        return self.midnight + second

    def row(self, second, kind, **payload):
        return {
            "timestamp": datetime.fromtimestamp(self.at(second), timezone.utc).isoformat(),
            "type": kind,
            "payload": payload,
        }

    def event(self, second, kind, **payload):
        return self.row(second, "event_msg", type=kind, **payload)

    def token(self, second, session, turn, response, units, cumulative=None, turn_total=None):
        return self.row(
            second, "token_usage_record", thread_id=session, session_id=session, turn_id=turn,
            response_id=response, usage=usage(units),
            thread_token_usage=usage(cumulative if cumulative is not None else units),
            turn_token_usage=usage(turn_total) if turn_total is not None else None,
        )

    def snapshot(self, second, cumulative, last):
        return self.event(second, "token_count", info={
            "total_token_usage": usage(cumulative), "last_token_usage": usage(last),
        })

    def rollout(self, session, created, *rows, parent=None, history_base=None):
        path = self.sessions / f"rollout-2026-12-03T00-00-00-{session}.jsonl"
        meta = self.row(created, "session_meta", id=session, forked_from_id=parent, history_base=history_base)
        path.write_text("".join(json.dumps(row) + "\n" for row in (meta, *rows)), encoding="utf-8")
        return path

    def run_record(self, name, session, start, end, units=None, *, status="done", **fields):
        record = {
            "run_id": name, "session_id": session, "started_at": self.at(start),
            "finished_at": self.at(end) if end is not None else None, "status": status, "model": "test",
            "usage": usage(units) if units is not None else None,
            "tokens_used": 11 * units if units is not None else None,
            **fields,
        }
        directory = self.data / "runs" / name
        directory.mkdir(parents=True, exist_ok=True)
        for filename in ("summary.json", "state.json"):
            (directory / filename).write_text(json.dumps(record), encoding="utf-8")
        return record

    def stats(self, period="today", **params):
        return worker.collect_usage_stats(self.data, period=period, **params)

    def assertTotals(self, totals, units, runs):
        self.assertEqual(totals["runs"], runs)
        self.assertEqual(totals["total_tokens"], 11 * units)
        for field, count in usage(units).items():
            self.assertEqual(totals[field], count, field)

    def test_fork_lineage_and_multiple_resumes(self):
        self.rollout(
            "base", 11, self.event(12, "task_started", turn_id="a"),
            self.token(13, "base", "a", "first", 10),
        )
        copied = self.token(24, "child", "b", "first", 10)
        self.rollout(
            "child", 21, self.event(22, "task_started", turn_id="b"), copied,
            self.token(25, "child", "b", "second", 20, 30),
            self.snapshot(26, 30, 20), self.snapshot(27, 30, 20), parent="base",
        )
        self.rollout(
            "grandchild", 31, self.event(32, "task_started", turn_id="c"),
            self.token(33, "grandchild", "c", "first", 10),
            self.token(34, "grandchild", "c", "second", 20),
            self.token(35, "grandchild", "c", "third", 30, 60),
            self.token(36, "base", "c", "foreign-owner", 90),
            self.event(42, "task_started", turn_id="d"),
            self.token(43, "grandchild", "d", "third", 30),
            self.token(44, "grandchild", "d", "fourth", 40, 100),
            self.token(45, "grandchild", "d", "fourth", 40, 100),
            self.event(52, "task_started", turn_id="e"),
            self.token(53, "grandchild", "e", "fifth", 50, 150),
            self.token(54, "grandchild", "d", "old-turn", 90, 240),
            parent="child",
        )
        for record in (
            ("new", "base", 10, 19, 10), ("fork", "child", 20, 29, 30),
            ("fork-again", "grandchild", 30, 39, 60), ("resume", "grandchild", 40, 49, 100),
            ("resume-again", "grandchild", 50, 59, 150),
        ):
            self.run_record(*record)
        _, records = worker._load_usage_records(self.data)
        worker._reconcile_usage_records(records, worker.UsageRollouts(self.home))
        self.assertEqual(
            [records[name]["tokens_used"] for name in ("new", "fork", "fork-again", "resume", "resume-again")],
            [110, 220, 330, 440, 550],
        )
        self.assertTotals(self.stats()["today"], 150, 5)

    def test_active_and_interrupted_runs_without_completion(self):
        self.rollout(
            "active", 11, self.event(12, "task_started", turn_id="live"),
            self.token(13, "active", "live", "first", 10),
        )
        self.rollout(
            "aborted", 21, self.event(22, "task_started", turn_id="dead"),
            self.token(24, "aborted", "dead", "second", 20),
            self.event(25, "turn_aborted"),
        )
        self.run_record("interrupted", "aborted", 20, 23, status="error")
        live = {
            "run_id": "running", "session_id": "active", "started_at": self.at(10),
            "status": "running", "model": "test",
        }
        totals = self.stats(live_records=[live])["today"]
        self.assertTotals(totals, 30, 2)
        self.assertEqual(totals["running_runs"], 1)
        self.assertEqual(totals["error_runs"], 1)

    def test_overlapping_resumes_keep_late_responses_with_their_turn_owner(self):
        self.rollout(
            "shared", 1, self.event(12, "task_started", turn_id="first"),
            self.token(13, "shared", "first", "a", 10, 10, 10),
            self.event(22, "task_started", turn_id="second"),
            self.token(23, "shared", "second", "b", 30, 40, 30),
            self.token(24, "shared", "first", "c", 20, 60, 30),
            self.token(25, "shared", "second", "b", 30, 60, 30),
        )
        self.run_record("first", "shared", 10, 28, 60)
        self.run_record("second", "shared", 20, 29, 60)
        _, records = worker._load_usage_records(self.data)
        worker._reconcile_usage_records(records, worker.UsageRollouts(self.home))
        self.assertEqual(records["first"]["tokens_used"], 330)
        self.assertEqual(records["second"]["tokens_used"], 330)
        self.assertTotals(self.stats()["today"], 60, 2)

    def test_explicit_turn_ids_win_when_workers_start_turns_out_of_order(self):
        self.rollout(
            "shared", 1, self.event(22, "task_started", turn_id="second"),
            self.token(23, "shared", "second", "b", 10, 10, 10),
            self.event(24, "task_started", turn_id="first"),
            self.token(25, "shared", "first", "a", 20, 30, 20),
        )
        self.run_record("a", "shared", 10, 29, 30, usage_turn_ids=["first"])
        self.run_record("b", "shared", 20, 29, 30, usage_turn_ids=["second"])
        _, records = worker._load_usage_records(self.data)
        worker._reconcile_usage_records(records, worker.UsageRollouts(self.home))
        self.assertEqual(records["a"]["tokens_used"], 220)
        self.assertEqual(records["b"]["tokens_used"], 110)
        self.assertTotals(self.stats()["today"], 30, 2)

    def test_response_ids_are_deduplicated_across_runs_before_model_filtering(self):
        for model, start in (("first", 10), ("second", 20)):
            self.rollout(model, start + 1, self.token(start + 2, model, "turn", "duplicate", 10))
            self.run_record(model, model, start, start + 3, 10, model=model)
        self.assertTotals(self.stats()["today"], 10, 2)
        self.assertTotals(self.stats(model_filter="second")["today"], 0, 1)

    def test_cross_midnight_uses_response_timestamps(self):
        self.rollout(
            "long", -19, self.event(-18, "task_started", turn_id="a"),
            self.token(-2, "long", "a", "yesterday", 20),
            self.token(0, "long", "a", "midnight", 10, 30),
            self.token(5, "long", "a", "today", 10, 40),
        )
        self.run_record("long", "long", -20, 10, 40)
        stats = self.stats("7d")
        self.assertTotals(stats["totals"], 40, 1)
        self.assertTotals(stats["today"], 20, 0)
        self.assertTotals(self.stats()["by_model"][0], 20, 0)
        self.assertEqual([(row["date"], row["total_tokens"], row["runs"]) for row in stats["by_day"]], [
            ("2026-12-03", 220, 0), ("2026-12-02", 220, 1),
        ])
        self.assertEqual(sum(row["total_tokens"] for row in stats["heatmap"]["days"]), 440)
        worker.repair_usage(self.data)
        shutil.rmtree(self.home)
        self.assertTotals(self.stats()["today"], 20, 0)

    def test_cross_midnight_cumulative_fallback_uses_each_snapshot_day(self):
        self.rollout(
            "legacy", -20, self.snapshot(-3, 10, 10), self.snapshot(-1, 10, 10),
            self.snapshot(1, 18, 8), self.snapshot(2, 18, 8), self.snapshot(8, 24, 6),
        )
        self.run_record("legacy", "legacy", -25, 10, 24)
        stats = self.stats("7d")
        self.assertTotals(stats["totals"], 24, 1)
        self.assertTotals(stats["today"], 14, 0)
        self.assertEqual([row["total_tokens"] for row in stats["by_day"]], [154, 110])
        worker.repair_usage(self.data)
        shutil.rmtree(self.home)
        self.assertTotals(self.stats()["today"], 14, 0)

    def test_partial_response_coverage_keeps_known_delta_and_exact_response_ids(self):
        self.rollout(
            "legacy", -10, self.snapshot(1, 20, 20), self.event(12, "task_started", turn_id="resume"),
            self.snapshot(13, 30, 10),
            self.token(14, "legacy", "resume", "known", 10, 40),
            self.snapshot(15, 50, 10),
        )
        self.run_record("partial", "legacy", 10, 19, 50, resume_session_id="legacy")
        self.assertTotals(self.stats()["today"], 30, 1)
        self.assertEqual(worker.repair_usage(self.data)["ledger_rows_updated"], 1)
        ledger = json.loads((self.data / worker.USAGE_LEDGER_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(ledger["usage_accounting"], "cumulative_delta")
        self.assertEqual(ledger["usage"], usage(30))
        self.assertEqual([record[0] for record in ledger["usage_responses"]], ["known"])
        self.assertEqual(sum(step[1]["input_tokens"] for step in ledger["usage_steps"]), 200)

    def test_terminal_cumulative_telemetry_fills_truncated_rollout_with_known_baseline(self):
        self.rollout(
            "legacy", -10, self.snapshot(1, 20, 20), self.event(12, "task_started", turn_id="resume"),
            self.token(14, "legacy", "resume", "known", 10, 30),
        )
        self.run_record("partial", "legacy", 10, 19, resume_session_id="legacy", usage_cumulative=usage(50))
        self.assertTotals(self.stats()["today"], 30, 1)

    def test_old_rollout_deltas_and_missing_baselines(self):
        parent = self.rollout("parent", 11, self.snapshot(13, 10, 10))
        fork_offset = parent.stat().st_size
        with parent.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(self.snapshot(15, 25, 15)) + "\n")
        self.rollout(
            "child", 21, self.snapshot(22, 10, 10), self.snapshot(24, 30, 20),
            self.snapshot(25, 30, 20), self.snapshot(35, 50, 20),
            parent="parent", history_base={"thread_id": "parent", "end_byte_offset": fork_offset},
        )
        self.rollout("unknown-fork", 41, self.snapshot(45, 200, 90), parent="deleted")
        self.rollout("unknown-resume", 5, self.snapshot(55, 400, 70))
        for record in (
            ("parent", "parent", 10, 19, 25), ("fork", "child", 20, 29, 30),
            ("resume", "child", 30, 39, 50), ("no-parent", "unknown-fork", 40, 49, 200),
            ("no-baseline", "unknown-resume", 50, 59, 400),
        ):
            self.run_record(*record)
        totals = self.stats()["today"]
        self.assertTotals(totals, 65, 5)
        self.assertEqual(totals["unverified_runs"], 2)

    def test_fallback_without_rollout_uses_only_captured_baseline(self):
        rollouts = worker.UsageRollouts(self.home)
        resume = {
            "session_id": "missing", "resume_session_id": "missing", "started_at": self.at(1),
            "finished_at": self.at(2), "usage_cumulative": usage(50),
        }
        self.assertEqual(rollouts.account(resume)["usage_accounting"], "unavailable")
        self.assertEqual(rollouts.account({**resume, "usage_baseline": usage(30)})["usage"], usage(20))
        self.assertEqual(rollouts.account({**resume, "usage_baseline": usage(60)})["usage_accounting"], "unavailable")

    def test_repair_is_idempotent_and_preserves_missing_rollout(self):
        self.rollout(
            "retained", 11, self.event(12, "task_started", turn_id="a"),
            self.token(13, "retained", "a", "response", 20, 90), parent="deleted",
        )
        corrected = self.run_record("old", "retained", 10, 19, 90, error="Reconnecting... 1/5 (timeout)")
        missing = self.run_record("missing", "missing", 20, 29, 30, status="error", error="Permission denied")
        for record in (corrected, missing):
            legacy = {k: v for k, v in record.items() if k != "session_id"}
            worker.append_usage_ledger(self.data, worker.build_usage_record(legacy, source="mcp"))
        ledger = self.data / worker.USAGE_LEDGER_FILENAME
        before = ledger.read_bytes()
        self.assertTotals(self.stats()["totals"], 50, 2)
        self.assertEqual(ledger.read_bytes(), before)
        self.assertEqual(worker.repair_usage(self.data), {
            "ledger_rows_updated": 1, "run_files_updated": 2, "unverified_runs": 1,
        })
        after = ledger.read_bytes()
        self.assertEqual(len(after.splitlines()), len(before.splitlines()))
        self.assertEqual(after.splitlines()[1], before.splitlines()[1])
        self.assertEqual(ledger.with_suffix(".jsonl.bak").read_bytes(), before)
        for name in ("state.json", "summary.json"):
            stored = json.loads((self.data / "runs" / "old" / name).read_text(encoding="utf-8"))
            self.assertEqual(stored["usage"], usage(20))
            self.assertIsNone(stored["error"])
            unchanged = json.loads((self.data / "runs" / "missing" / name).read_text(encoding="utf-8"))
            self.assertEqual(unchanged, missing)
        self.assertEqual(worker.repair_usage(self.data)["ledger_rows_updated"], 0)
        self.assertEqual(worker.repair_usage(self.data)["run_files_updated"], 0)
        self.assertEqual(ledger.read_bytes(), after)
        shutil.rmtree(self.home)
        shutil.rmtree(self.data / "runs")
        self.assertTotals(self.stats()["today"], 50, 2)

    def test_ledger_repair_fsync_failure_keeps_original_and_next_append_valid(self):
        self.rollout("retained", 11, self.token(12, "retained", "turn", "response", 10))
        original = self.run_record("old", "retained", 10, 19, 90)
        worker.append_usage_ledger(self.data, worker.build_usage_record(original, source="mcp"))
        ledger = self.data / worker.USAGE_LEDGER_FILENAME
        previous = ledger.read_bytes()
        with patch.object(worker.os, "fsync", side_effect=[None, OSError("simulated fsync failure")]):
            with self.assertRaisesRegex(OSError, "simulated fsync failure"):
                worker.repair_usage(self.data)
        self.assertEqual(ledger.read_bytes(), previous)
        self.assertEqual(ledger.with_suffix(".jsonl.bak").read_bytes(), previous)
        self.assertEqual(list(self.data.glob(".usage_ledger.jsonl-*")), [])
        summary = self.data / "runs" / "old" / "summary.json"
        self.assertEqual(json.loads(summary.read_text(encoding="utf-8")), original)

        open_temp = worker.tempfile.NamedTemporaryFile

        @contextmanager
        def short_write(*args, **kwargs):
            with open_temp(*args, **kwargs) as stream:
                yield SimpleNamespace(name=stream.name, write=lambda data: stream.write(data[: len(data) // 2]))

        with patch.object(worker.tempfile, "NamedTemporaryFile", side_effect=short_write):
            with self.assertRaisesRegex(OSError, "Incomplete write"):
                worker.repair_usage(self.data)
        self.assertEqual(ledger.read_bytes(), previous)
        self.assertEqual(list(self.data.glob(".usage_ledger.jsonl-*")), [])
        worker.append_usage_ledger(self.data, {"run_id": "another", "status": "done", "tokens_used": 200})
        self.assertEqual([json.loads(line)["run_id"] for line in ledger.read_bytes().splitlines()], ["old", "another"])
        self.assertEqual(worker.repair_usage(self.data)["ledger_rows_updated"], 1)
        rows = [json.loads(line) for line in ledger.read_bytes().splitlines()]
        self.assertEqual(rows[0]["tokens_used"], 110)
        self.assertEqual(rows[1]["tokens_used"], 200)

    def test_terminal_mcp_memory_does_not_mask_repaired_ledger(self):
        self.rollout("retained", 11, self.token(12, "retained", "turn", "response", 10))
        original = self.run_record("old", "retained", 10, 19, 90)
        worker.append_usage_ledger(self.data, worker.build_usage_record(original, source="mcp"))
        worker.repair_usage(self.data)
        shutil.rmtree(self.home)
        stale = mcp_server.RunState(
            run_id="old", cwd=str(self.root), mode="read-only", config_mode="isolated",
            model="test", effort=None, prompt="test", started_at=self.at(10),
            finished_at=self.at(19), exit_code=0, status="done", session_id="retained",
            usage_result={
                "usage": usage(90), "tokens_used": 990, "usage_accounting": "cumulative_delta",
                "usage_accounting_version": worker.USAGE_ACCOUNTING_VERSION,
            },
        )
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        manager._runs[stale.run_id] = stale
        self.assertTotals(manager.get_usage_stats(period="today")["today"], 10, 1)

    def test_custom_codex_home_on_active_and_interrupted_runs(self):
        self.rollout("active", 11, self.token(12, "active", "turn", "active-response", 10))
        self.rollout("aborted", 21, self.token(22, "aborted", "turn", "aborted-response", 20))
        custom = self.root / "custom"
        shutil.move(self.home, custom)
        aborted = self.run_record(
            "closed", "aborted", 20, 23, status="error", codex_home=str(custom),
        )
        worker.append_usage_ledger(self.data, worker.build_usage_record(aborted, source="mcp"))
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        live = mcp_server.RunState(
            run_id="live", cwd=str(self.root), mode="read-only", config_mode="isolated",
            model="test", effort=None, prompt="test", started_at=self.at(10), session_id="active",
            codex_home=str(custom),
        )
        manager._runs[live.run_id] = live
        self.assertEqual(manager.get_run_events(live.run_id)["tokens_used"], 110)
        self.assertTotals(manager.get_usage_stats(period="today")["today"], 30, 2)
        self.assertEqual(worker.build_usage_record(aborted, source="mcp")["codex_home"], str(custom))

    def test_polling_reuses_rollout_index_and_parses_and_skips_finalized_history(self):
        self.rollout("active", 11, self.token(12, "active", "turn", "active-response", 10))
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        live = mcp_server.RunState(
            run_id="live", cwd=str(self.root), mode="read-only", config_mode="isolated",
            model="test", effort=None, prompt="test", started_at=self.at(10), session_id="active",
        )
        manager._runs[live.run_id] = live
        with patch.object(worker.time, "monotonic", return_value=20):
            for _ in range(3):
                self.assertEqual(manager.get_run_events(live.run_id)["tokens_used"], 110)
                self.assertTotals(manager.get_usage_stats(period="today")["today"], 10, 1)
        self.assertEqual(worker._usage_rollout_index.cache_info().misses, 1)
        self.assertEqual(worker._read_usage_rollout.cache_info().misses, 1)
        self.run_record("live", "active", 10, 19, 10)
        worker.repair_usage(self.data)
        manager._runs.clear()
        with patch.object(worker.UsageRollouts, "get", side_effect=AssertionError("finalized rollout reread")):
            self.assertTotals(manager.get_usage_stats(period="today")["today"], 10, 1)

    def test_cli_finalization_reads_rollout_without_panel_sync(self):
        self.rollout(
            "resumed", 5, self.event(6, "task_started", turn_id="old"),
            self.token(7, "resumed", "old", "earlier", 20),
            self.event(12, "task_started", turn_id="new"),
            self.token(13, "resumed", "new", "new-response", 10, 30),
        )
        events = (
            {"type": "thread.started", "thread_id": "resumed"},
            {"type": "turn.completed", "usage": usage(30), "timestamp": self.row(19, "event")["timestamp"]},
        )
        proc = SimpleNamespace(
            returncode=0, wait=lambda: None, stdout=io.StringIO("".join(json.dumps(e) + "\n" for e in events)),
        )
        with patch.object(worker.subprocess, "Popen", return_value=proc), patch.object(worker.time, "time", side_effect=[
            self.at(10), self.at(20),
        ]):
            summary = worker.run_codex(
                ["codex", "exec", "--json"], self.root / "codex.log", self.root / "output.json",
                0, quiet=True, resume_session_id="resumed", resumed=True,
            )
        self.assertEqual(summary["usage"], usage(10))
        self.assertEqual(summary["tokens_used"], 110)

    def test_ephemeral_stream_usage_survives_interruption_without_rollout(self):
        events = [
            {"type": "thread.started", "thread_id": "ephemeral"},
            self.row(12, "token_usage_record", response_id="first", turn_id="turn", usage=usage(10)),
            self.row(13, "token_usage_record", response_id="first", turn_id="turn", usage=usage(10)),
            self.snapshot(14, 30, 20),
            {"type": "turn.failed", "error": {"message": "Connection lost"}},
        ]
        proc = SimpleNamespace(
            pid=123, returncode=1, wait=lambda: None,
            stdout=io.StringIO("".join(json.dumps(e) + "\n" for e in events)),
        )
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        live = mcp_server.RunState(
            run_id="live", cwd=str(self.root), mode="read-only", config_mode="isolated",
            model="test", effort=None, prompt="test", started_at=self.at(10), ephemeral=True,
        )
        manager._runs[live.run_id] = live
        args = ["codex", "exec", "--json", "--ephemeral"]
        custom = self.root / "custom"
        with (
            patch.object(worker.UsageRollouts, "get", side_effect=AssertionError("ephemeral rollout lookup")),
            patch.object(worker.subprocess, "Popen", return_value=proc),
            patch.object(worker, "build_exec_env", return_value={"CODEX_HOME": str(custom)}),
            patch.object(worker, "get_shared_runs_dir", return_value=self.data / "runs"),
            patch.object(worker.time, "time", return_value=self.at(20)),
        ):
            for event in events[:-1]:
                manager._handle_json_event(live, event)
            self.assertTotals(manager.get_usage_stats(period="today")["today"], 30, 1)
            result = worker.run_codex(
                args, self.root / "codex.log", self.root / "output.json", 0, quiet=True,
                panel_meta={"run_id": "cli", "started_at": self.at(10)},
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["usage"], usage(30))
        ledger = json.loads((self.data / worker.USAGE_LEDGER_FILENAME).read_text(encoding="utf-8"))
        self.assertTrue(ledger["ephemeral"])
        self.assertEqual(ledger["codex_home"], str(custom))
        self.assertEqual(ledger["tokens_used"], 330)

    def test_cli_success_clears_transient_error_but_preserves_real_error(self):
        reconnect = {"type": "error", "message": "Reconnecting... 1/5"}
        genuine = {"type": "error", "message": "Authentication failed"}
        for name, events, expected in (
            ("recovered", [reconnect, {"type": "item.updated"}], None),
            ("finish", [reconnect], None),
            ("real", [genuine, reconnect, {"type": "item.updated"}], "Authentication failed"),
        ):
            with self.subTest(name=name):
                proc = SimpleNamespace(
                    pid=123, returncode=0, wait=lambda: None,
                    stdout=io.StringIO("".join(json.dumps(event) + "\n" for event in events)),
                )
                with (
                    patch.object(worker.subprocess, "Popen", return_value=proc),
                    patch.object(worker, "get_shared_runs_dir", return_value=self.data / "runs"),
                ):
                    result = worker.run_codex(
                        ["codex", "exec", "--json"], self.root / "codex.log", self.root / "output.json",
                        0, quiet=True, panel_meta={"run_id": name},
                    )
                self.assertTrue(result["ok"])
                self.assertEqual(result.get("error"), expected)
                path = self.data / "runs" / name / "state.json"
                stored = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(stored["error"], expected)
                self.assertEqual(
                    next(event["kind"] for event in stored["events"] if event.get("message") == reconnect["message"]),
                    "reconnect",
                )

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for the panel JavaScript checks")
    def test_panel_displays_legacy_usage_and_does_not_flag_reconnect_notices(self):
        self.run_record("legacy", None, 10, 19, tokens_used=500)
        stats = self.stats()
        self.assertTotals(stats["totals"], 0, 1)
        self.assertEqual(stats["totals"]["unattributed_tokens"], 500)
        self.assertEqual(stats["heatmap"]["max_tokens"], 500)
        html = (ROOT / "plugin" / "codex-in-anti" / "assets" / "app.html").read_text(encoding="utf-8")
        module = html.split('<script type="module">', 1)[1].split("</script>", 1)[0]
        result = subprocess.run(
            ["node", "--input-type=module", "--check"], input=module, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        fragments = (
            module[module.index("function displayedUsage("):module.index("function Zn(")],
            module[module.index("function isReconnectEvent("):module.index("function nf(")],
            module[module.index("function Py("):module.index("function Oy(")],
        )
        script = "\n".join(fragments) + f"""
const assert = require("node:assert/strict");
const usageStats = {json.dumps(stats)};
const usagePeriod = "today", usageLoading = false, selectedHeatmapDate = "2026-12-03";
const ie = String, fmtTok = String, be = {{}};
assert.equal(displayedUsage(usageStats.totals), 500);
assert.match(renderUsagePanel(), /周期总计含旧版未细分用量 500 tok/);
assert.match(renderHeatmap(usageStats.heatmap), /500 tok/);
const legacy = {{kind:"error", message:"Reconnecting... 1/5"}};
const reconnect = {{kind:"reconnect", message:"Reconnecting... 2/5"}};
const failure = {{kind:"error", message:"Authentication failed"}};
assert.doesNotMatch(wy([legacy, reconnect]).title, /失败/);
assert.match(wy([legacy, reconnect, failure]).title, /1 项失败/);
assert.match(Py(legacy, 0, "."), /log-notice/);
assert.match(Py(failure, 0, "."), /log-error/);
"""
        result = subprocess.run(["node"], input=script, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_mcp_progress_and_success_clear_only_transient_error(self):
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        reconnect = {"type": "error", "message": "Reconnecting... 1/5 (upstream disconnected)"}
        terminal = {"type": "turn.failed", "error": {"message": "Authentication failed"}}

        def new_state(name):
            return mcp_server.RunState(
                run_id=name, cwd=str(self.root), mode="read-only", config_mode="isolated",
                model="test", effort=None, prompt="test",
            )

        progress = new_state("progress")
        manager._handle_json_event(progress, reconnect)
        self.assertEqual(progress.error, reconnect["message"])
        self.assertEqual(progress.events[-1]["kind"], "reconnect")
        manager._handle_json_event(progress, {"type": "item.updated"})
        self.assertIsNone(progress.error)

        for events, exit_code, error in (
            ([reconnect], 0, None),
            ([reconnect, terminal, reconnect], 1, "Authentication failed"),
        ):
            with self.subTest(exit_code=exit_code):
                state = new_state(f"exit-{exit_code}")
                proc = SimpleNamespace(
                    returncode=exit_code, wait=lambda: None,
                    stdout=io.StringIO("".join(json.dumps(e) + "\n" for e in events)),
                )
                with patch.object(mcp_server.subprocess, "Popen", return_value=proc):
                    manager._execute_worker(
                        state, ["codex"], self.root / "codex.log", self.root / "output.json", timeout=0,
                    )
                summary = state.to_summary_dict()
                self.assertEqual(summary["exit_code"], exit_code)
                self.assertEqual(summary["status"], "done" if exit_code == 0 else "error")
                self.assertEqual(summary["error"], error)
                self.assertEqual(summary["ok"], exit_code == 0)

    def test_mcp_exposes_incremental_live_usage_and_persists_it_on_exit(self):
        self.rollout(
            "resumed", 5, self.event(6, "task_started", turn_id="old"),
            self.token(7, "resumed", "old", "earlier", 20),
            self.event(12, "task_started", turn_id="new"),
            self.token(13, "resumed", "new", "latest", 10, 30),
        )
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        state = mcp_server.RunState(
            run_id="worker", cwd=str(self.root), mode="read-only", config_mode="isolated",
            model="test", effort=None, prompt="test", started_at=self.at(10),
            resume_session_id="resumed",
        )
        manager._runs[state.run_id] = state
        manager._handle_json_event(state, {"type": "thread.started", "thread_id": "resumed"})
        self.assertEqual(manager.get_run_events(state.run_id)["tokens_used"], 110)
        self.assertTotals(manager.get_usage_stats(period="today")["today"], 10, 1)

        event = {"type": "turn.completed", "usage": usage(30)}
        proc = SimpleNamespace(returncode=0, wait=lambda: None, stdout=io.StringIO(json.dumps(event)))

        def account_unlocked(*args, **kwargs):
            self.assertFalse(state.lock.locked())
            return account(*args, **kwargs)

        account = worker.run_usage_updates
        with (
            patch.object(mcp_server.subprocess, "Popen", return_value=proc),
            patch.object(worker.time, "time", return_value=self.at(20)),
            patch.object(worker, "run_usage_updates", side_effect=account_unlocked),
        ):
            manager._execute_worker(
                state, ["codex"], self.root / "codex.log", self.root / "output.json", timeout=0,
            )
        saved = json.loads((self.data / worker.USAGE_LEDGER_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(saved["usage"], usage(10))
        self.assertEqual(saved["tokens_used"], 110)
        self.assertEqual(saved["usage_responses"][0][0], "latest")
        self.assertNotIn("usage_responses", manager.wait_run(state.run_id))


if __name__ == "__main__":
    unittest.main()
