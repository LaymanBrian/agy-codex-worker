"""Offline tests for rollout accounting, ledger repair, and reconnect recovery."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugin" / "agy-codex-worker" / "server"))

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
    def test_panel_bridge_and_bootstrap(self):
        result = subprocess.run(
            ["node", str(ROOT / "tests" / "panel_bridge.cjs"),
             str(ROOT / "plugin" / "agy-codex-worker" / "assets" / "app.html")],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for the panel JavaScript checks")
    def test_panel_displays_legacy_usage_and_does_not_flag_reconnect_notices(self):
        self.run_record("legacy", None, 10, 19, tokens_used=500)
        stats = self.stats()
        self.assertTotals(stats["totals"], 0, 1)
        self.assertEqual(stats["totals"]["unattributed_tokens"], 500)
        self.assertEqual(stats["heatmap"]["max_tokens"], 500)
        html = (ROOT / "plugin" / "agy-codex-worker" / "assets" / "app.html").read_text(encoding="utf-8")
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
const usagePeriod = "today", usageLoading = false, usageError = false, selectedHeatmapDate = "2026-12-03";
const usageProject = null, usageProjects = usageStats.projects;
const ie = String, fmtTok = String, be = {{}};
assert.equal(displayedUsage(usageStats.totals), 500);
assert.match(renderUsageContent(), /周期总计含旧版未细分用量 500 tok/);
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

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for the panel JavaScript checks")
    def test_panel_usage_snapshot_paints_first_and_guards_overlapping_syncs(self):
        html = (ROOT / "plugin" / "agy-codex-worker" / "assets" / "app.html").read_text(encoding="utf-8")
        fetch = html[html.index("let usageStats ="):html.index("async function fetchUpdateInfo(")]
        render = html[html.index("function displayedUsage("):html.index("function Zn(")]
        test = """
const assert = require("node:assert/strict");
const ie = String, document = {hidden: false};
let selectedHeatmapDate = "2026-12-03";
const frames = new Map(), timers = new Map(), requests = [], renders = [];
let callbackId = 0;
const requestAnimationFrame = callback => (frames.set(++callbackId, callback), callbackId);
const cancelAnimationFrame = id => frames.delete(id);
const setTimeout = (callback, delay) => {
  assert.ok(delay <= 50, "stall fallback should run promptly");
  timers.set(++callbackId, callback);
  return callbackId;
};
const clearTimeout = id => timers.delete(id);
function nextFrame() {
  const [id, callback] = frames.entries().next().value;
  frames.delete(id);
  callback();
}
const onUsagePage = () => true;
const Ee = () => renders.push(usageSyncMessage() + (usageError ? ' id="retry-usage-btn"' : "") + renderUsageContent());
const lastRender = () => renders.at(-1);
const tick = () => new Promise(setImmediate);
const Re = {
  callServerTool({name, arguments: {period, mode}}) {
    assert.equal(name, "get_codex_usage");
    return new Promise((resolve, reject) => requests.push({period, mode, resolve, reject}));
  }
};
function response(request, total, source = request.mode, date = "2026-12-03") {
  const stats = {period: request.period, source, snapshot_available: source === "snapshot"};
  if (total !== null) Object.assign(stats, {
    snapshot_created_at: 1796256000, totals: {total_tokens: total},
    heatmap: {days: [{date, runs: 1, total_tokens: total}]}
  });
  request.resolve({structuredContent: stats});
}

(async () => {
  const initial = fetchUsageStats("all");
  fetchUsageStats("all");
  assert.deepEqual(requests.map(r => r.mode), ["snapshot"]);
  response(requests[0], 12);
  await tick();
  assert.match(lastRender(), /快照 .+ · 同步中…/);
  assert.match(lastRender(), /12 tok/);
  assert.equal(requests.length, 1);
  nextFrame();
  await tick();
  assert.equal(requests.length, 1);
  nextFrame();
  await tick();
  assert.equal(requests[1].mode, "full");
  response(requests[1], 19);
  await initial;
  assert.equal(usageStats.source, "full");
  assert.equal(selectedHeatmapDate, "2026-12-03");
  assert.doesNotMatch(lastRender(), /同步中|快照/);

  // Returning to the same period supersedes its earlier in-flight generation.
  const staleToday = fetchUsageStats("today");
  const staleSeven = fetchUsageStats("7d");
  const today = fetchUsageStats("today");
  assert.equal(requests.length, 5);
  assert.doesNotMatch(lastRender(), /周期总计|19 tok/);
  response(requests[2], 80);
  await tick();
  assert.equal(requests.length, 5);
  assert.equal(usageStats, null);
  response(requests[4], null, "snapshot_miss");
  await tick();
  assert.match(lastRender(), /同步中…/);
  assert.doesNotMatch(lastRender(), /周期总计/);
  assert.deepEqual([requests[5].mode, requests[5].period], ["full", "today"]);
  response(requests[5], 23);
  await today;
  response(requests[3], 70); // Late snapshot cannot replace completed full data.
  await Promise.all([staleToday, staleSeven]);
  assert.equal(requests.length, 6);
  assert.equal(usageStats.totals.total_tokens, 23);
  assert.equal(usageStats.period, "today");

  const snapshotError = fetchUsageStats("30d");
  response(requests[6], 35);
  await tick();
  assert.equal(requests.length, 7);
  assert.equal(timers.size, 1);
  assert.equal(frames.size, 1);
  document.hidden = true;
  timers.values().next().value(); // No frames fire after the iframe is hidden.
  await tick();
  assert.equal(frames.size, 0);
  assert.equal(requests[7].mode, "full");
  requests[7].reject(new Error("offline"));
  await snapshotError;
  assert.match(lastRender(), /快照 .+ · 同步失败/);
  assert.match(lastRender(), /id="retry-usage-btn"/);
  assert.match(lastRender(), /35 tok/);

  const oldFull = fetchUsageStats("all");
  response(requests[8], 12);
  await tick();
  assert.equal(usageStats.totals.total_tokens, 19); // Never downgrade a same-period full result.
  const current = fetchUsageStats("7d");
  response(requests[10], null, "snapshot_miss");
  await tick();
  response(requests[9], 99);
  await oldFull;
  assert.equal(usageLoading, true);
  assert.equal(usageStats, null);
  response(requests[11], 44, "full", "2026-12-04");
  await current;
  assert.equal(usageStats.totals.total_tokens, 44);
  assert.equal(selectedHeatmapDate, "");

  const hidden = fetchUsageStats("30d");
  response(requests[12], 36);
  await tick();
  assert.equal(frames.size + timers.size, 0);
  assert.equal(requests[13].mode, "full");
  response(requests[13], 37);
  await hidden;
  assert.equal(usageStats.totals.total_tokens, 37);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node"], input=fetch + render + test, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for the panel JavaScript checks")
    def test_panel_isolates_timeline_when_stopping_a_newly_selected_run(self):
        html = (ROOT / "plugin" / "agy-codex-worker" / "assets" / "app.html").read_text(encoding="utf-8")
        fragments = (
            html[html.index("function nf("):html.index("function Wo(")],
            html[html.index("async function pl("):html.index("function af(")],
            html[html.index("let sfSeq ="):html.index("async function vl(")],
            html[html.index("async function sf("):html.index("async function jy(")],
            html[html.index("const scrollerSelectors ="):html.index("function fl(")],
        )
        test = """
const assert = require("node:assert/strict");
const root = {querySelector: () => null, classList: {contains: () => true}};
const document = {
  getElementById: id => id === "root" ? root : null,
  documentElement: {classList: {toggle() {}}}
};
const requests = [];
const Re = {callServerTool({name, arguments: args}) {
  return new Promise((resolve, reject) => requests.push({name, args, resolve, reject}));
}};
const Ct = "panel", Or = [{run_id:"one"}, {run_id:"two"}];
const onUsagePage = () => false, onRunsPage = () => true, timelineVisible = () => true;
let lt, xe, filterMenuOpen = false;
let Nr, Un, ut, Dn, An, Cn, ct, Er, Rr, hl, ll = false;
const Wo = () => {}, ef = () => {};
const renderPanelHeader = () => `tab:${lt}`;
const renderRunsControls = () => "";
const renderRunHeader = run => `header:${run.run_id}`;
const renderPrompt = () => "", Oy = () => "";
const renderTimeline = run => `timeline:${run.run_id}:${Nr.map(event => event.message).join(",")}`;
(async () => {
  const first = sf("one");
  assert.match(root.innerHTML, /tab:one.*header:one.*正在加载过程记录/);
  const second = sf("two");
  assert.match(root.innerHTML, /tab:two.*header:two.*正在加载过程记录/);
  requests[0].resolve({structuredContent:{run_id:"one", status:"done"}});
  await first;
  await new Promise(setImmediate);
  assert.doesNotMatch(root.innerHTML, /timeline:one/);
  requests[1].reject(new Error("offline"));
  await second;
  assert.match(root.innerHTML, /tab:two.*header:two.*过程记录加载失败/);
  const retry = sf("two");
  assert.equal(requests[2].args.run_id, "two");
  requests[2].resolve({structuredContent:{
    run_id:"two", status:"done", latest_seq:92, events:[{kind:"log", message:"previous-run-event"}]
  }});
  await retry;
  assert.match(root.innerHTML, /tab:two.*header:two.*timeline:two:previous-run-event/);
  assert.equal(ct, 92);

  const selection = sf("one");
  assert.equal(ct, 0);
  assert.deepEqual(Nr, []);
  assert.doesNotMatch(root.innerHTML, /previous-run-event/);
  await pl();
  assert.equal(requests.length, 4, "incremental polling must wait for initial events");
  const stop = stopSelectedRun();
  assert.deepEqual([requests[4].name, requests[4].args], ["cancel_run", {run_id:"one"}]);
  requests[4].resolve({structuredContent:{ok:true}});
  await new Promise(setImmediate);
  requests[3].resolve({structuredContent:{
    run_id:"one", status:"done", latest_seq:17, events:[{kind:"log", message:"before-cancel-result"}]
  }});
  await selection;
  await new Promise(setImmediate);
  assert.doesNotMatch(root.innerHTML, /previous-run-event|before-cancel-result/);
  assert.deepEqual(requests[5].args, {run_id:"one", since_seq:0});
  requests[5].resolve({structuredContent:{
    run_id:"one", status:"cancelled", latest_seq:4, events:[{kind:"log", message:"selected-run-event"}]
  }});
  await stop;
  assert.equal(ct, 4);
  assert.match(root.innerHTML, /tab:one.*header:one.*timeline:one:selected-run-event/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node"], input="\n".join(fragments) + test, capture_output=True, text=True, timeout=10,
        )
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
                    pid=123, returncode=exit_code, wait=lambda: None,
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

    def test_mcp_timeline_throttles_running_usage_but_completion_and_wait_stay_fresh(self):
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        state = mcp_server.RunState(
            run_id="worker", cwd=str(self.root), mode="read-only", config_mode="isolated",
            model="test", effort=None, prompt="test",
        )
        manager._runs[state.run_id] = state
        now = 100

        def tally(summary, data_dir):
            self.assertEqual(data_dir, self.data)
            self.assertFalse(state.lock.locked())
            self.assertFalse(manager._cache_lock.locked())
            units = round(now) - 90
            return {"tokens_used": units * 11, "usage": usage(units)}

        with (
            patch.object(mcp_server.time, "monotonic", side_effect=lambda: now),
            patch.object(worker, "run_usage_updates", side_effect=tally) as account,
        ):
            for offset in range(9):
                now = 100 + offset * 0.35
                result = manager.get_run_events("worker")
                self.assertEqual(result["tokens_used"], 110)
                self.assertEqual(result["usage"], usage(10))
            self.assertEqual(account.call_count, 1)

            now = 103
            self.assertEqual(manager.get_run_events("worker")["tokens_used"], 143)
            self.assertEqual(account.call_count, 2)

            now = 104
            state.status, state.finished_at = "error", self.at(4)
            state.usage_finalized = True
            self.assertEqual(manager.get_run_events("worker")["tokens_used"], 154)
            self.assertEqual(account.call_count, 3)
            now = 105
            self.assertEqual(manager.get_run_events("worker")["tokens_used"], 154)
            self.assertEqual(manager.wait_run("worker")["tokens_used"], 165)
            self.assertEqual(account.call_count, 4)

            state.status = "done"
            state.usage_result = {"tokens_used": 176, "usage": usage(16)}
            self.assertEqual(manager.get_run_events("worker")["tokens_used"], 176)
            self.assertEqual(manager.wait_run("worker")["tokens_used"], 176)
            self.assertEqual(account.call_count, 4)

    def test_mcp_timeline_terminal_usage_refreshes_on_finish_or_expiry(self):
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        self.run_record("external", None, 1, 3, status="error")
        now = 100
        with (
            patch.object(mcp_server.time, "monotonic", side_effect=lambda: now),
            patch.object(worker, "run_usage_updates", side_effect=lambda *_: {"tokens_used": now}) as account,
        ):
            self.assertEqual(manager.get_run_events("external")["tokens_used"], 100)
            now = 104
            self.assertEqual(manager.get_run_events("external")["tokens_used"], 100)
            self.assertEqual(account.call_count, 1)
            now = 105
            self.assertEqual(manager.get_run_events("external")["tokens_used"], 105)
            self.run_record("external", None, 1, 4, status="error")
            now = 106
            self.assertEqual(manager.get_run_events("external")["tokens_used"], 106)
            self.run_record("external", None, 1, 4, status="error", usage_accounting_version=1)
            now = 107
            self.assertEqual(manager.get_run_events("external")["tokens_used"], 107)
            self.assertEqual(account.call_count, 4)

    def test_mcp_timeline_cancelled_preview_cannot_mask_final_usage(self):
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        state = mcp_server.RunState(
            run_id="worker", cwd=str(self.root), mode="read-only", config_mode="isolated",
            model="test", effort=None, prompt="test",
        )
        manager._runs[state.run_id] = state
        run_dir = manager.runs_dir / state.run_id
        run_dir.mkdir()
        finish = self.at(20)
        gap_calls = 0

        def account(summary, _data_dir):
            nonlocal gap_calls
            if summary["status"] == "running":
                return {"tokens_used": 11, "usage": usage(1)}
            if "usage_cumulative_total" in summary:
                self.assertFalse(state.usage_finalized)
                for units in (2, 3):
                    interim = manager.get_run_events("worker")
                    self.assertEqual((interim["status"], interim["finished_at"]), ("cancelled", finish))
                    self.assertEqual(interim["tokens_used"], units * 11)
                self.assertEqual(manager._timeline_usage_cache["worker"].key, ("running",))
                return {"tokens_used": 44, "usage": usage(4)}
            if state.usage_finalized:
                return {}  # Verified final state already carries usage.
            gap_calls += 1
            units = gap_calls + 1
            return {"tokens_used": units * 11, "usage": usage(units)}

        proc = SimpleNamespace(
            returncode=0, stdout=io.StringIO(),
            wait=lambda: (run_dir / ".cancelled").touch(),
        )
        with (
            patch.object(mcp_server.subprocess, "Popen", return_value=proc),
            patch.object(mcp_server.time, "time", return_value=finish),
            patch.object(mcp_server.time, "monotonic", return_value=100),
            patch.object(worker, "run_usage_updates", side_effect=account) as reconcile,
        ):
            self.assertEqual(manager.get_run_events("worker")["tokens_used"], 11)
            manager._execute_worker(state, ["codex"], run_dir / "codex.log", run_dir / "output.json", timeout=0)
            self.assertTrue(state.usage_finalized)
            self.assertNotIn("worker", manager._timeline_usage_cache)
            final = manager.get_run_events("worker")
            self.assertEqual((final["status"], final["finished_at"]), ("cancelled", finish))
            self.assertEqual((final["tokens_used"], final["usage"]), (44, usage(4)))
            self.assertEqual(manager.get_run_events("worker")["usage"], usage(4))
            self.assertEqual(reconcile.call_count, 5)

    def test_mcp_timeline_usage_cache_returns_independent_dicts(self):
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        self.run_record("external", None, 1, 3, status="error")
        with patch.object(worker, "run_usage_updates", return_value={"usage": usage(7)}) as account:
            first = manager.get_run_events("external")
            first["usage"]["input_tokens"] = -1
            second = manager.get_run_events("external")
            self.assertEqual(second["usage"], usage(7))
            second["usage"].clear()
            self.assertEqual(manager.get_run_events("external")["usage"], usage(7))
            account.assert_called_once()

    def test_mcp_timeline_shares_concurrent_usage_refresh(self):
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        self.run_record("external", None, 1, 3, status="cancelled")
        entered, joined, release = threading.Event(), threading.Event(), threading.Event()

        class ObservedFuture(Future):
            def result(self, timeout=None):
                joined.set()
                return super().result(timeout)

        def tally(*_):
            entered.set()
            if not release.wait(3):
                raise AssertionError("Timeline call did not share reconciliation")
            return {"tokens_used": 11}

        entry_type = mcp_server.TimelineUsage
        with (
            patch.object(mcp_server, "TimelineUsage", side_effect=lambda key: entry_type(key, value=ObservedFuture())),
            patch.object(worker, "run_usage_updates", side_effect=tally) as account,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first = pool.submit(manager.get_run_events, "external")
            try:
                self.assertTrue(entered.wait(2))
                second = pool.submit(manager.get_run_events, "external")
                self.assertTrue(joined.wait(2))
                account.assert_called_once()
            finally:
                release.set()
            self.assertEqual(first.result()["tokens_used"], 11)
            self.assertEqual(second.result()["tokens_used"], 11)

    def assert_snapshot_parity(self):
        for period in ("today", "7d", "30d", "all"):
            for model in (None, "test", "OTHER", "unknown", "no-such-model"):
                with self.subTest(period=period, model=model):
                    options = dict(period=period, model_filter=model)
                    self.assertEqual(json.dumps(self.stats(**options)), json.dumps(self.stats(**options, use_snapshot=False)))

    def test_project_usage_matches_cold_incremental_and_snapshot_across_periods(self):
        a, b, c = (self.root / name for name in ("one/shared", "two/shared", "solo"))
        a_key, b_key, c_key = (worker._project_path_key(str(path.resolve())) for path in (a, b, c))
        self.run_record("today", None, 1, 3, 1, project_path=str(a))
        self.run_record("seven", None, -5 * 86400, -5 * 86400 + 1, 2, cwd=str(a))
        self.run_record("other-model", None, 4, 5, 3, project_path=str(b), model="Other")
        self.run_record("thirty", None, -15 * 86400, -15 * 86400 + 1, 4, cwd=str(c))
        self.run_record("older", None, -40 * 86400, -40 * 86400 + 1, 5, cwd=str(c))
        worker.append_usage_ledger(self.data, dict(run_id="undated", status="done", tokens_used=23))
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        metadata = {"source", "is_stale", "snapshot_available", "snapshot_created_at"}
        catalog = self.stats("all")["projects"]
        self.assertEqual([row["project_key"] for row in self.stats("all")["by_project"]],
                         [c_key, a_key, b_key, "unknown"])
        self.assertEqual({row["project_key"]: (row["runs"], row["total_tokens"]) for row in catalog},
                         {a_key: (2, 33), b_key: (1, 33), c_key: (2, 99), "unknown": (1, 0)})
        for row in catalog:
            if row["project_name"] == "shared":
                self.assertIn(row["project_path"], row["display_name"])
        for period, all_units, a_units in (("all", 15, 3), ("today", 4, 1), ("7d", 6, 3), ("30d", 10, 3)):
            for project, model, expected in (
                (None, None, all_units), (a_key, "TEST", a_units), (b_key, "test", 0),
                ("solo", None, {"all": 9, "30d": 4}.get(period, 0)), ("unknown", None, 0),
            ):
                with self.subTest(period=period, project=project, model=model):
                    args = dict(project_filter=project, model_filter=model)
                    cold = self.stats(period, use_snapshot=False, **args)
                    for mode in ("snapshot", "full"):
                        result = self.stats(period, mode=mode, **args)
                        self.assertEqual(cold, {k: v for k, v in result.items() if k not in metadata})
                    self.assertEqual(cold["totals"]["total_tokens"], 11 * expected)
                    self.assertEqual(cold["projects"], catalog)
                    self.assertEqual(cold["project_filter"], c_key if project == "solo" else project)
                    self.assertEqual(sum(row["total_tokens"] for row in cold["by_project"]), 11 * expected)
                    if project == "unknown":
                        self.assertEqual(cold["totals"]["unattributed_tokens"], 23 if period == "all" else 0)
                    if project == a_key:
                        self.assertEqual(cold["today"]["total_tokens"], 11)
                        self.assertEqual(sum(day["total_tokens"] for day in cold["heatmap"]["days"]), 33)
        for mode in ("full", "snapshot"):
            with self.assertRaisesRegex(ValueError, "Ambiguous.*full project path key"):
                self.stats(project_filter="shared", mode=mode)
        self.assertEqual(self.stats("all", project_filter=str(a / ".." / "shared"))["project_filter"], a_key)

        # Moving a run must debit its previous bucket without mutating the loaded checkpoint.
        self.run_record("today", None, 1, 3, 1, project_path=str(b))
        self.assertTotals(self.stats("today", project_filter=a_key)["totals"], 0, 0)
        self.assertTotals(self.stats("today", project_filter=a_key, mode="snapshot")["totals"], 1, 1)
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        self.assertTotals(self.stats("today", project_filter=b_key, mode="snapshot")["totals"], 4, 2)

    def test_project_identity_groups_worktrees_without_running_git(self):
        main = self.root / "repo"
        gitdir = main / ".git" / "worktrees" / "linked"
        gitdir.mkdir(parents=True)
        (main / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        linked = self.root / "linked"
        (linked / "src").mkdir(parents=True)
        (linked / ".git").write_text(f"gitdir: {os.path.relpath(gitdir, linked)}\n")
        (gitdir / "commondir").write_text("../..\n")
        missing = self.root / "removed-worktree"
        roots = (
            dict(cwd=str(linked / "src")), dict(cwd=str(linked / "src")), dict(project_path=str(linked)),
            dict(project_path=str(missing), worktree={"base_repo": str(main)}),
            dict(cwd=str(missing), worktree={"repo_root": str(main)}), dict(project_name="no-path", project_id="host"),
        )
        for i, fields in enumerate(roots):
            self.run_record(f"run-{i}", None, i + 1, i + 10, 1, **fields)
        with (
            patch.object(worker.subprocess, "run", side_effect=AssertionError("git subprocess")),
            patch.object(worker, "find_git_root_fast", wraps=worker.find_git_root_fast) as find,
        ):
            stats = self.stats()
            self.assertEqual([call.args[0] for call in find.call_args_list].count((linked / "src").resolve()), 1)
            record = worker.build_usage_record(roots[4], source="cli")
            self.assertEqual((record["project_name"], record["project_path"]), ("repo", str(main.resolve())))
            self.assertTrue(worker.refresh_usage_snapshot(self.data))
        self.assertEqual([row["project_name"] for row in stats["by_project"]], ["repo", "Unknown project"])
        self.assertTotals(stats["by_project"][0], 5, 5)
        self.assertTotals(self.stats(mode="snapshot", project_filter="unknown")["totals"], 1, 1)

    def test_separate_git_dir_groups_main_checkout_and_linked_worktrees(self):
        common = self.root / "repo-data"
        main = self.root / "main"
        linked = [self.root / name for name in ("linked-a", "linked-b")]
        for checkout in (main, *linked):
            checkout.mkdir()
            gitdir = common if checkout == main else common / "worktrees" / checkout.name
            gitdir.mkdir(parents=True, exist_ok=True)
            (checkout / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
            if checkout != main:
                (gitdir / "commondir").write_text("../..\n", encoding="utf-8")
            self.run_record(checkout.name, None, 1, 3, 1, cwd=str(checkout))
        with patch.object(worker.subprocess, "run", side_effect=AssertionError("git subprocess")):
            fallback = self.stats()
            self.assertEqual([row["project_path"] for row in fallback["projects"]], [str(common.resolve())])
            self.assertTotals(fallback["by_project"][0], 3, 3)
            relative_checkout = json.dumps(os.path.relpath(main, common))
            (common / "config").write_text(f"[core]\n\tworktree = {relative_checkout}\n", encoding="utf-8")
            self.assertTrue(worker.refresh_usage_snapshot(self.data))
            stats = self.stats(mode="snapshot", project_filter="main")
            self.assertEqual([row["project_path"] for row in stats["projects"]], [str(main.resolve())])
            self.assertTotals(stats["totals"], 3, 3)

    def test_project_aliases_include_canonical_basenames_with_distinct_display_names(self):
        paths = {name: str((self.root / relative).resolve()) for name, relative in (
            ("Docs", "reports"), ("North", "north/shared"), ("South", "south/shared"), ("Real", "unknown"),
        )}
        for i, (name, path) in enumerate(paths.items(), 1):
            self.run_record(name, None, i, i + 2, i, project_path=path, project_name=name)
        self.run_record("unattributed", None, 5, 7, 5)
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        for mode in ("full", "snapshot"):
            for alias, name, units in (("reports", "Docs", 1), ("Docs", "Docs", 1), ("North", "North", 2),
                                       (f"North — {paths['North']}", "North", 2), (paths["Real"], "Real", 4)):
                stats = self.stats(mode=mode, project_filter=alias)
                self.assertEqual(stats["project_filter"], worker._project_path_key(paths[name]))
                self.assertTotals(stats["totals"], units, 1)
            catalog = {row["project_name"]: row for row in stats["projects"]}
            for shared in ("North", "South"):
                self.assertEqual(catalog[shared]["display_name"], f"{shared} — {paths[shared]}")
            with self.assertRaisesRegex(ValueError, "Ambiguous.*full project path key"):
                self.stats(mode=mode, project_filter="shared")
            self.assertTotals(self.stats(mode=mode, project_filter="unknown")["totals"], 5, 1)

    @unittest.skipUnless(os.name == "posix", "POSIX permits trailing spaces in directory names")
    def test_project_paths_and_filters_preserve_trailing_whitespace(self):
        plain, spaced = (self.root / name for name in ("repo", "repo "))
        for path in (plain, spaced):
            path.mkdir()
        self.run_record("plain", None, 1, 3, 2, project_path=str(plain))
        self.run_record("spaced", None, 4, 6, 3, worktree={"base_repo": str(spaced)}, cwd=str(plain))
        self.assertEqual(worker.resolve_project_identity(spaced), ("repo ", str(spaced.resolve())))
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        for mode in ("full", "snapshot"):
            for path, units in ((plain, 2), (spaced, 3)):
                stats = self.stats(mode=mode, project_filter=str(path.resolve()))
                self.assertEqual(stats["project_filter"], str(path.resolve()))
                self.assertTotals(stats["totals"], units, 1)
            with self.assertRaisesRegex(ValueError, "non-blank"):
                self.stats(mode=mode, project_filter=" \t")

    def test_cwd_inference_never_overrides_explicit_disk_ledger_or_live_attribution(self):
        fallback = str((self.root / "cwd-only").resolve())
        repaired = dict(usage_repaired=True, usage_accounting="responses", usage=usage(4), tokens_used=44,
                        usage_accounting_version=worker.USAGE_ACCOUNTING_VERSION)
        live = []
        for source in ("ledger", "disk", "live"):
            with self.subTest(explicit_source=source):
                path = str((self.root / f"{source}-project").resolve())
                explicit = {"project_path": path}
                row = self.run_record(source, None, 1, 3, 1, cwd=fallback, **(explicit if source == "disk" else {}))
                ledger_row = worker.build_usage_record(
                    {**row, **repaired, "project_path": path if source == "ledger" else None}, source="mcp",
                )
                self.assertEqual(ledger_row["project_inferred"], source != "ledger")
                self.assertTrue(worker.append_usage_ledger(self.data, ledger_row))
                if source == "ledger":
                    # Also pass through normalization on a later append before reading the ledger.
                    self.assertTrue(worker.append_usage_ledger(self.data, worker.build_usage_record(row, source="cli")))
                live.append({**row, "project_path": path if source == "live" else None})
                stats = self.stats(mode="full", live_records=live, project_filter=path)
                self.assertTotals(stats["totals"], 4, 1)
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        self.assertTotals(self.stats(mode="full", live_records=live, project_filter=fallback)["totals"], 0, 0)
        disk_and_ledger = self.stats(mode="snapshot", project_filter=fallback)
        self.assertTotals(disk_and_ledger["totals"], 4, 1)  # The live-only binding is not checkpointed.
        self.assertTotals(self.stats(mode="snapshot", project_filter="ledger-project")["totals"], 4, 1)
        self.assertTotals(self.stats(mode="snapshot", project_filter="disk-project")["totals"], 4, 1)

    def test_repaired_ledger_rows_keep_explicit_state_attribution_through_both_pruners(self):
        path = str((self.root / "project").resolve())
        fallback = str((self.root / "cwd-only").resolve())
        for name in ("a", "b"):
            row = self.run_record(name, None, 1, 3, 1, cwd=fallback)
            explicit = {"worktree": {"repo_root": path}} if name == "a" else {"project_path": path}
            state = self.data / "runs" / name / "state.json"
            state.write_text(json.dumps({**row, **explicit}), encoding="utf-8")
            repaired = dict(row, usage_repaired=True, usage=usage(4), tokens_used=44,
                            usage_accounting="responses", usage_accounting_version=worker.USAGE_ACCOUNTING_VERSION)
            self.assertTrue(worker.append_usage_ledger(self.data, worker.build_usage_record(repaired, source="mcp")))
        project = worker._project_path_key(path)
        self.assertTotals(self.stats(project_filter=project)["totals"], 8, 2)
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        manager._init_runs_state(keep=1)
        self.assertFalse((manager.runs_dir / "a").exists())
        manager._prune_old_runs(keep=0)
        self.assertFalse((manager.runs_dir / "b").exists())
        ledger, _ = worker._load_usage_records(self.data)
        self.assertEqual({(row["project_path"], row["usage_repaired"], row["project_inferred"])
                          for row in ledger.values()}, {(path, True, False)})
        self.assertTotals(self.stats(project_filter=project)["totals"], 8, 2)
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        self.assertTotals(self.stats(project_filter=project, mode="snapshot")["totals"], 8, 2)

    def test_cross_midnight_response_ownership_is_global_across_projects(self):
        common = dict(usage_responses=[["shared-response", self.at(5), usage(7)]],
                      usage_accounting="responses", usage_accounting_version=worker.USAGE_ACCOUNTING_VERSION)
        self.run_record("owner", None, -4, 6, cwd=str(self.root / "owner"), usage_unattributed=20, **common)
        self.run_record("copy", None, 3, 6, cwd=str(self.root / "copy"), **common)
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        for mode in ("snapshot", "full"):
            owner = self.stats(project_filter="owner", mode=mode)["totals"]
            self.assertTotals(owner, 7, 0)
            self.assertEqual(owner["unattributed_tokens"], 20)
            self.assertTotals(self.stats(project_filter="copy", mode=mode)["totals"], 0, 1)
        shutil.rmtree(self.data / "runs" / "owner")
        self.assertTotals(self.stats(project_filter="copy", mode="full")["totals"], 7, 1)
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        self.assertTotals(self.stats(project_filter="copy", mode="snapshot")["totals"], 7, 1)
        self.assertEqual(list(worker.load_usage_snapshot(self.data)["projects"]),
                         [worker._project_path_key(str((self.root / "copy").resolve()))])

    def test_snapshot_only_matches_current_buckets_and_rolls_windows_at_midnight(self):
        self.run_record("today", None, 1, 3, 1)
        self.run_record("yesterday", None, -3, -1, 2, model="Other")
        self.run_record("seven", None, -6 * 86400 + 3600, -6 * 86400 + 3601, 3)
        self.run_record("thirty", None, -29 * 86400 + 3600, -29 * 86400 + 3601, 4)
        self.run_record("older", None, -40 * 86400 + 3600, -40 * 86400 + 3601, 5)
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        created = worker.load_usage_snapshot(self.data)["created_at_utc"]
        metadata = {"source", "is_stale", "snapshot_available", "snapshot_created_at"}
        for period, units in (("today", 1), ("7d", 6), ("30d", 10), ("all", 15)):
            for model in (None, "TEST", " Other ", "absent"):
                with self.subTest(period=period, model=model):
                    cached = self.stats(period, model_filter=model, mode="snapshot")
                    full = self.stats(period, model_filter=model, mode="full")
                    self.assertEqual(
                        {key: value for key, value in cached.items() if key not in metadata},
                        {key: value for key, value in full.items() if key not in metadata},
                    )
                    self.assertEqual(
                        {key: cached[key] for key in metadata},
                        dict(source="snapshot", is_stale=True, snapshot_available=True, snapshot_created_at=created),
                    )
                    self.assertEqual(
                        {key: full[key] for key in metadata},
                        dict(source="full", is_stale=False, snapshot_available=True, snapshot_created_at=created),
                    )
                    if model is None:
                        self.assertEqual(cached["totals"]["total_tokens"], 11 * units)
                    if model == "absent":
                        self.assertTotals(cached["totals"], 0, 0)

        class AfterMidnight(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromtimestamp(datetime(2026, 12, 4, 0, 1).timestamp(), tz)

        with patch.object(worker, "datetime", AfterMidnight):
            self.assertTotals(self.stats("today", mode="snapshot")["totals"], 0, 0)
            self.assertTotals(self.stats("7d", mode="snapshot")["totals"], 3, 2)
            self.assertEqual(self.stats("30d", mode="snapshot")["totals"], self.stats("30d")["totals"])

    def test_snapshot_only_never_reads_sources_or_locks_live_runs(self):
        self.run_record("one", None, 1, 3, 2, cwd=str(self.root / "project"))
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        with ExitStack() as stack:
            for name in (
                "_usage_ledger_view", "_usage_disk_manifest", "_usage_disk_records",
                "_usage_rollout_index", "_read_usage_rollout", "_reconcile_usage_records",
                "_load_usage_records", "_usage_file_lock", "get_codex_home",
                "_canonical_project_path",
            ):
                stack.enter_context(patch.object(worker, name, side_effect=AssertionError(name)))
            stack.enter_context(patch.object(Path, "iterdir", side_effect=AssertionError("directory scan")))
            stack.enter_context(patch.object(manager, "_lock", None))
            stats = manager.get_usage_stats("today", project="project", mode="snapshot")
            self.assertTotals(stats["totals"], 2, 1)
            (self.data / worker.USAGE_SNAPSHOT_FILENAME).unlink()
            self.assertFalse(manager.get_usage_stats(mode="snapshot")["snapshot_available"])

    def test_snapshot_only_reports_unavailable_without_faking_totals(self):
        def assert_miss():
            with patch.object(worker, "_load_usage_records", side_effect=AssertionError("full scan")):
                self.assertEqual(
                    self.stats("7d", model_filter=" test ", mode="snapshot"),
                    dict(period="7d", model_filter="test", project_filter=None, source="snapshot_miss", is_stale=True,
                         snapshot_available=False),
                )

        assert_miss()
        self.run_record("one", None, 1, 3, 2)
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        snapshot_path = self.data / worker.USAGE_SNAPSHOT_FILENAME
        original = snapshot_path.read_bytes()
        for version in ("USAGE_SNAPSHOT_VERSION", "USAGE_ACCOUNTING_VERSION", "USAGE_ROLLOUT_PARSER_VERSION"):
            worker._read_usage_snapshot.cache_clear()
            with self.subTest(version=version), patch.object(worker, version, getattr(worker, version) + 1):
                assert_miss()
        worker._read_usage_snapshot.cache_clear()
        with patch.object(worker, "_timezone_identity", return_value={"tz_key": "other"}):
            assert_miss()
            self.assertEqual(self.stats(mode="full")["source"], "full")
        (self.data / ".usage_ledger.generation").write_text("changed", encoding="ascii")
        assert_miss()
        (self.data / ".usage_ledger.generation").unlink()
        rewritten = json.loads(original)
        rewritten["created_at_utc"] += 1
        snapshot_path.write_text(json.dumps(rewritten), encoding="utf-8")
        assert_miss()  # Valid JSON, invalid checksum.
        snapshot_path.write_text('{"truncated":', encoding="utf-8")
        assert_miss()

    def test_usage_mcp_modes_and_panel_open_without_detail_reads(self):
        self.run_record("one", None, 1, 3, 2, conversation_id="conv")
        self.run_record("two", None, 4, 6, 3)
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        server = mcp_server.McpServer(manager)

        def call(name, **arguments):
            return server.handle_request({
                "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments},
            })["result"]

        schemas = server.handle_request({"id": 1, "method": "tools/list"})["result"]["tools"]
        mode = next(tool for tool in schemas if tool["name"] == "get_codex_usage")["inputSchema"]["properties"]["mode"]
        self.assertEqual(
            (mode["type"], mode["enum"], mode["default"]),
            (["string", "null"], ["full", "snapshot", None], "full"),
        )
        missing = call("get_codex_usage", mode="snapshot")
        self.assertFalse(missing["isError"])
        self.assertEqual(missing["structuredContent"]["source"], "snapshot_miss")
        self.assertNotIn("Period Total", missing["content"][0]["text"])
        default = call("get_codex_usage", period="today", model="test")
        self.assertEqual(default, call("get_codex_usage", period="today", model="test", mode="full"))
        self.assertTotals(default["structuredContent"]["totals"], 5, 2)
        self.assertFalse(default["structuredContent"]["snapshot_available"])
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        cached = call("get_codex_usage", mode="snapshot", period="today", model="TEST")
        self.assertEqual(cached["structuredContent"]["source"], "snapshot")
        self.assertTotals(cached["structuredContent"]["totals"], 5, 2)

        with (
            patch.object(manager, "get_run_events", side_effect=AssertionError("detail preload")) as detail,
            patch.object(worker, "run_usage_updates", side_effect=AssertionError("rollout scan")) as reconcile,
        ):
            panel = call("open_codex_panel", conversation_id=" conv ")["structuredContent"]
            self.assertEqual(panel["view"], "panel")
            self.assertEqual(panel["active_conversation_id"], "conv")
            self.assertEqual(panel["selected_run_id"], "one")
            self.assertEqual([run["run_id"] for run in panel["runs"]], ["two", "one"])
            self.assertNotIn("selected_run", panel)
            self.assertEqual(
                call("open_codex_panel", conversation_id="conv", run_id="two")["structuredContent"]["selected_run_id"],
                "two",
            )
            detail.assert_not_called()
            reconcile.assert_not_called()

    def test_usage_mcp_rejects_malformed_wire_arguments_before_collecting(self):
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        server = mcp_server.McpServer(manager)

        def call(**params):
            return server.handle_request({
                "id": 1, "method": "tools/call", "params": {"name": "get_codex_usage", **params},
            })

        with patch.object(manager, "get_usage_stats") as stats:
            for arguments in ([], [["period", "today"]], "", "x", 0, 123, False):
                with self.subTest(arguments=arguments):
                    self.assertEqual(call(arguments=arguments)["error"]["code"], -32602)
            for key, values in {
                "unknown": (None, 1),
                "period": (False, 1, [], "", " today ", "month"),
                "model": ([], False, 123),
                "project": ([], False, 123, {}, "", " \t"),
                "mode": (False, 1, [], {}, "other", " FULL "),
            }.items():
                for value in values:
                    with self.subTest(key=key, value=value):
                        result = call(arguments={key: value})["result"]
                        self.assertTrue(result["isError"])
                        self.assertIn(f"'{key}'" if key != "unknown" else "Expected only", result["content"][0]["text"])
            stats.assert_not_called()

        default = call()["result"]
        self.assertFalse(default["isError"])
        self.assertEqual(default, call(arguments=None)["result"])
        self.assertEqual(default, call(arguments={"period": None, "model": None, "mode": None, "project": None})["result"])

    def test_mcp_and_cli_project_filters_and_reports(self):
        solo = str((self.root / "solo").resolve())
        self.run_record("one", None, 1, 3, 2, cwd=solo)
        self.run_record("two", None, 4, 6, 3, cwd=str(self.root / "a/shared"))
        self.run_record("three", None, 7, 9, 4, cwd=str(self.root / "b/shared"))
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        server = mcp_server.McpServer(manager)
        tools = server.handle_request({"id": 1, "method": "tools/list"})["result"]["tools"]
        schema = next(tool["inputSchema"] for tool in tools if tool["name"] == "get_codex_usage")
        self.assertEqual(schema["properties"]["project"]["type"], ["string", "null"])

        def call(**arguments):
            return server.handle_request({
                "id": 1, "method": "tools/call", "params": {"name": "get_codex_usage", "arguments": arguments},
            })["result"]

        for mode in ("snapshot", "full"):
            for project in (solo, "solo"):
                result = call(project=project, mode=mode, period="7d", model="test")
                self.assertFalse(result["isError"])
                self.assertTotals(result["structuredContent"]["totals"], 2, 1)
                self.assertEqual(result["structuredContent"]["project_filter"], worker._project_path_key(solo))
                self.assertIn("project: solo", result["content"][0]["text"])
            ambiguous = call(project="shared", mode=mode)
            self.assertTrue(ambiguous["isError"])
            self.assertIn("full project path key", ambiguous["content"][0]["text"])
        self.assertIn("**By Project**", call()["content"][0]["text"])

        command = [sys.executable, "-B", worker.__file__, "stats", "--data-dir", str(self.data), "--period", "all"]
        output = subprocess.check_output([*command, "--project", solo, "--model", "TEST"], text=True)
        self.assertTotals(json.loads(output)["totals"], 2, 1)
        report = subprocess.check_output([*command, "--project", "solo", "--table"], text=True)
        self.assertIn("project: solo", report)
        self.assertIn("**By Project**", subprocess.check_output([*command, "--table"], text=True))
        bad = subprocess.run([*command, "--project", "shared"], capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2)
        self.assertIn("full project path key", bad.stderr)

    def test_snapshot_active_transition_late_owner_and_legacy_parity(self):
        self.rollout("active", -11, self.token(5, "active", "turn", "active-response", 10))
        self.run_record("active", "active", -10, None, status="running")
        owner = self.run_record(
            "old-owner", None, 20, 30, 4, usage_accounting_version=worker.USAGE_ACCOUNTING_VERSION,
            usage_accounting="responses", usage_responses=[["shared", self.at(23), usage(4)]],
        )
        worker.append_usage_ledger(self.data, worker.build_usage_record(owner, source="mcp"))
        self.run_record("legacy", None, -86400 * 19, -86400 * 18, tokens_used=77, model="unknown")
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        self.assertIn("active", worker.load_usage_snapshot(self.data)["mutable_run_ids"])
        self.assert_snapshot_parity()
        self.run_record(
            "late-owner", None, 1, 2, 4, model="other", usage_accounting="responses",
            usage_accounting_version=worker.USAGE_ACCOUNTING_VERSION,
            usage_responses=[["shared", self.at(1), usage(4)]],
        )
        final = self.run_record("active", "active", -10, 33, exit_code=0)
        worker.append_usage_ledger(self.data, worker.build_usage_record(final, source="mcp"))
        self.assert_snapshot_parity()
        self.assertEqual(self.stats(model_filter="OTHER")["totals"]["total_tokens"], 44)
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        self.assert_snapshot_parity()
        self.assertFalse(worker.refresh_usage_snapshot(self.data))

    def test_snapshot_cold_start_and_resume_fork_only_sample_sealed_prefixes(self):
        parent = self.rollout("parent", 1, self.token(3, "parent", "old", "old-response", 8))
        with parent.open("ab") as stream:
            stream.write((b'{"type":"other"}' + b" " * 1000 + b"\n") * 20)
        final = self.run_record(
            "old-run", "parent", 1, 4, 8, usage_accounting="responses",
            usage_accounting_version=worker.USAGE_ACCOUNTING_VERSION,
            usage_responses=[["old-response", self.at(3), usage(8)]],
            project_id="old-project", project_path="/old/project",
        )
        worker.append_usage_ledger(self.data, worker.build_usage_record(final, source="mcp"))
        ledger = self.data / worker.USAGE_LEDGER_FILENAME
        with ledger.open("ab") as stream:
            stream.write((b"{}" + b" " * 1000 + b"\n") * 20)
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        offset = parent.stat().st_size
        ledger_offset = ledger.stat().st_size
        summary = self.data / "runs" / "old-run" / "summary.json"
        worker._read_usage_snapshot.cache_clear()
        worker._read_usage_rollout.cache_clear()
        worker._usage_rollout_index.cache_clear()
        open_path = Path.open
        scan_rollout = worker._scan_usage_rollout

        reads = []
        digest = worker._prefix_boundary_digest

        def monitored_digest(stream, end):
            sampled = 0

            class MonitorBoundary:
                seek = stream.seek

                def read1(self, size):
                    nonlocal sampled
                    data = stream.read1(size)
                    sampled += len(data)
                    return data

            value = digest(MonitorBoundary(), end)
            reads.append((Path(stream.name), end, sampled))
            self.assertLessEqual(sampled, 8192)
            return value

        def monitored_open(path, *args, **kwargs):
            self.assertNotEqual(path, summary, "sealed summary was opened")
            return open_path(path, *args, **kwargs)

        with (
            patch.object(Path, "open", monitored_open),
            patch.object(worker, "_prefix_boundary_digest", monitored_digest),
            patch.object(worker, "_scan_usage_rollout", side_effect=AssertionError("sealed rollout was parsed")),
            patch.object(worker, "_usage_rollout_index", side_effect=AssertionError("unchanged rollout directory was enumerated")),
        ):
            manager = mcp_server.RunManager(self.data)
            self.addCleanup(manager.shutdown)
            self.assertEqual(manager._project_id_map, {"/old/project": "old-project"})
            self.assertTotals(manager.get_usage_stats("today")["totals"], 8, 1)
            self.assertEqual(worker.usage_rollouts(self.home, self.data).baseline("parent", self.at(4)), usage(8))
        self.assertIn((parent, offset, 8192), reads)
        self.assertIn((ledger, ledger_offset, 8192), reads)

        with parent.open("a", encoding="utf-8") as stream:
            for row in (self.event(7, "task_started", turn_id="new"),
                        self.token(8, "parent", "new", "resumed-response", 3, 11)):
                stream.write(json.dumps(row) + "\n")
        resume = self.run_record("resume", "parent", 6, 10, resume_session_id="parent", resumed=True)
        worker.append_usage_ledger(self.data, worker.build_usage_record(resume, source="mcp"))
        self.rollout(
            "fork", 11, self.event(12, "task_started", turn_id="fork-turn"),
            self.token(13, "fork", "fork-turn", "old-response", 8, 8),
            self.token(14, "fork", "fork-turn", "fork-response", 4, 12),
            parent="parent", history_base={"thread_id": "parent", "end_byte_offset": offset},
        )
        self.run_record("fork", "fork", 11, 15, fork_from_session_id="parent")

        def monitored_scan(stream, size, session_id, start=0, prefix=None, *, stop=None):
            if Path(stream.name) == parent:
                self.assertEqual(start, offset, "sealed rollout prefix was parsed")
            return scan_rollout(stream, size, session_id, start, prefix, stop=stop)

        class MonitorLedger:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                self.stream.__enter__()
                return self

            def __exit__(self, *args):
                return self.stream.__exit__(*args)

            def __getattr__(self, name):
                return getattr(self.stream, name)

            def readline(self, *args):
                if self.stream.tell() < ledger_offset:
                    raise AssertionError("sealed ledger prefix was read")
                return self.stream.readline(*args)

        def monitor_delta(path, *args, **kwargs):
            self.assertNotEqual(path, summary)
            stream = open_path(path, *args, **kwargs)
            return MonitorLedger(stream) if path == ledger and args == ("rb",) else stream

        with (
            patch.object(Path, "open", monitor_delta),
            patch.object(worker, "_scan_usage_rollout", monitored_scan),
            patch.object(worker, "_prefix_boundary_digest", monitored_digest),
        ):
            self.assertEqual(worker.usage_rollouts(self.home, self.data).baseline("parent", self.at(9)), usage(11))
            self.assertTotals(self.stats()["totals"], 15, 3)
            self.assertTrue(worker.refresh_usage_snapshot(self.data))
        self.assert_snapshot_parity()
        archived = self.home / "archived_sessions"
        archived.mkdir()
        moved = parent.rename(archived / parent.name)
        with (
            patch.object(Path, "open", monitored_open),
            patch.object(worker, "_scan_usage_rollout", side_effect=AssertionError("archived rollout was parsed")),
            patch.object(worker, "_prefix_boundary_digest", monitored_digest),
        ):
            self.assertEqual(worker.usage_rollouts(self.home, self.data).baseline("parent", self.at(9)), usage(11))
        self.assertIn((moved, moved.stat().st_size, 8192), reads)

    @unittest.skipUnless(hasattr(time, "tzset"), "time.tzset is required")
    def test_snapshot_timezone_rebins_responses_and_cumulative_steps(self):
        old_tz = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "UTC"
            time.tzset()
            self.rollout(
                "midnight", -45, self.token(-10, "midnight", "turn", "before", 2, 3),
                self.snapshot(15, 8, 5), self.token(16, "midnight", "turn", "after", 3, 8),
            )
            self.run_record("cross-midnight", "midnight", -45, 20)
            self.run_record("20261203-000000-legacy", None, 0, 1, units=1)
            legacy = self.data / "runs" / "20261203-000000-legacy" / "summary.json"
            row = json.loads(legacy.read_text())
            legacy.write_text(json.dumps({**row, "started_at": None, "finished_at": None}))
            worker.refresh_usage_snapshot(self.data)
            before = self.stats()["totals"]
            self.assert_snapshot_parity()
            os.environ["TZ"] = "Asia/Shanghai"
            time.tzset()
            self.assert_snapshot_parity()
            self.assertNotEqual(self.stats()["totals"], before)
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()

    def test_snapshot_invalid_fallback_external_ledger_edit_and_cli_rebuild(self):
        row = self.run_record("legacy", None, 1, 3, units=2)
        row = worker.build_usage_record(row, source="mcp")
        worker.append_usage_ledger(self.data, row)
        worker.refresh_usage_snapshot(self.data)
        ledger = self.data / worker.USAGE_LEDGER_FILENAME
        # An in-place rewrite that grows the same inode must invalidate the cursor.
        ledger.write_bytes(worker._usage_ledger_line({**row, "usage": usage(700), "tokens_used": 7700}))
        self.assert_snapshot_parity()
        self.assertTotals(self.stats()["totals"], 700, 1)
        snapshot = self.data / worker.USAGE_SNAPSHOT_FILENAME
        snapshot.write_text('{"truncated":')
        self.assert_snapshot_parity()
        snapshot.unlink()
        self.assert_snapshot_parity()
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        original = worker.load_usage_snapshot(self.data)
        command = [sys.executable, "-B", str(Path(worker.__file__)), "stats", "--data-dir", str(self.data)]
        for switch in ("--repair", "--rebuild-snapshot"):
            result = subprocess.run([*command, switch], capture_output=True, text=True, check=True)
            stats = json.loads(result.stdout)
            self.assertEqual(stats["totals"]["total_tokens"], 7700)
            self.assertNotIn("source", stats)
            newer = worker.load_usage_snapshot(self.data)
            self.assertGreater(newer["created_at_utc"], original["created_at_utc"])
            if switch == "--repair":
                self.assertNotEqual(original["ledger"]["generation"], newer["ledger"]["generation"])
            original = newer

    def test_snapshot_version_and_failed_publish_leave_full_path_available(self):
        self.run_record("one", None, 1, 3, 2)
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        snapshot = self.data / worker.USAGE_SNAPSHOT_FILENAME
        before = snapshot.read_bytes()
        with patch.object(worker.os, "fsync", side_effect=OSError("failed snapshot sync")):
            with self.assertRaisesRegex(OSError, "failed snapshot sync"):
                worker.refresh_usage_snapshot(self.data, rebuild=True)
        self.assertEqual(snapshot.read_bytes(), before)
        self.assertEqual(list(self.data.glob(".usage_snapshot.json-*")), [])
        worker._read_usage_snapshot.cache_clear()
        with patch.object(worker, "USAGE_SNAPSHOT_VERSION", worker.USAGE_SNAPSHOT_VERSION + 1):
            self.assertIsNone(worker.load_usage_snapshot(self.data))
            self.assert_snapshot_parity()
        worker._read_usage_snapshot.cache_clear()

    def test_snapshot_cross_process_publish_and_scheduled_idle_stop(self):
        self.run_record("one", None, 1, 3, 2)
        command = [sys.executable, "-B", str(Path(worker.__file__)), "stats",
                   "--data-dir", str(self.data), "--snapshot"]
        children = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
        for child in children:
            out, err = child.communicate(timeout=15)
            self.assertEqual(child.returncode, 0, err)
            self.assertEqual(json.loads(out)["totals"]["total_tokens"], 22)
        snapshot = self.data / worker.USAGE_SNAPSHOT_FILENAME
        before = snapshot.stat().st_mtime_ns
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        results = []
        called = threading.Event()
        refresh = worker.refresh_usage_snapshot

        def capture_refresh(*args, **kwargs):
            result = refresh(*args, **kwargs)
            results.append(result)
            called.set()
            return result

        with patch.dict(os.environ, {"CODEX_USAGE_SNAPSHOT_INTERVAL_SEC": "1"}), patch.object(
            worker, "refresh_usage_snapshot", side_effect=capture_refresh,
        ):
            manager.start_usage_snapshots()
            thread = manager._usage_snapshot_thread
            manager.start_usage_snapshots()
            self.assertIs(manager._usage_snapshot_thread, thread)
            try:
                self.assertTrue(called.wait(5))
                self.assertEqual(results, [False])
                self.assertEqual(snapshot.stat().st_mtime_ns, before)
                called.clear()
                self.run_record("two", None, 5, 7, 3)
                self.assertTrue(called.wait(5))
                self.assertEqual(results, [False, True])
                self.assertNotEqual(snapshot.stat().st_mtime_ns, before)
            finally:
                manager.shutdown()
            self.assertFalse(thread.is_alive())

    def test_snapshot_detects_rollout_prefix_rewrite_with_unchanged_stamp_and_growth(self):
        original = self.token(3, "s", "turn", "response", 2)
        edited = self.token(3, "s", "turn", "response", 7)
        path = self.rollout("s", 1, original)
        self.run_record("one", "s", 1, None, status="running")
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        before = path.stat()
        source = path.read_bytes()
        rewritten = source.replace(json.dumps(original).encode(), json.dumps(edited).encode())
        self.assertNotEqual(source, rewritten)
        self.assertEqual(len(source), len(rewritten))
        path.write_bytes(rewritten)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        fingerprint = worker._file_fingerprint

        def use_windows_like_stamp(info):
            if (info.st_dev, info.st_ino) == (before.st_dev, before.st_ino):
                return fingerprint(before)
            return fingerprint(info)

        with patch.object(worker, "_file_fingerprint", side_effect=use_windows_like_stamp):
            self.assertTotals(self.stats()["totals"], 7, 1)

        with path.open("ab") as stream:
            stream.write((json.dumps(self.token(6, "s", "turn", "later", 3, 10)) + "\n").encode())
        self.assert_snapshot_parity()
        self.assertTotals(self.stats()["totals"], 10, 1)

    def test_snapshot_ledger_boundary_rejects_rewrite_with_matching_append_witness(self):
        ledger = self.data / worker.USAGE_LEDGER_FILENAME
        old = dict(run_id="one", tokens_used=2, status="done")
        self.assertTrue(worker.append_usage_ledger(self.data, old))
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        checkpoint = worker.load_usage_snapshot(self.data)["ledger"]
        ledger.write_bytes(worker._usage_ledger_line({**old, "tokens_used": 7}))
        self.assertTrue(worker.append_usage_ledger(self.data, dict(run_id="two", tokens_used=3, status="done")))
        witness = dict(fingerprint=worker._fingerprint(ledger), epoch=checkpoint["append_epoch"])
        with patch.object(worker, "_ledger_append_stamp", return_value=witness):
            _, rows = worker._usage_ledger_view(self.data, checkpoint)
        self.assertEqual({rid: row["tokens_used"] for rid, row in rows.items()}, {"one": 7, "two": 3})

    def test_late_worker_finalization_preserves_repaired_terminal_row(self):
        rollout = self.rollout("late", 1, self.token(4, "late", "turn", "resp", 7))
        stale = self.run_record("one", "late", 1, 9, 2)
        initial = worker.build_usage_record(stale, source="mcp")
        self.assertTrue(worker.append_usage_ledger(self.data, initial))
        finalizing, release = threading.Event(), threading.Event()
        outcomes = []

        def finish_worker():
            finalizing.set()
            if release.wait(5):
                (self.data / "runs" / "one" / "summary.json").write_text(json.dumps(stale))
                outcomes.append(worker.append_usage_ledger(self.data, initial))

        thread = threading.Thread(target=finish_worker)
        thread.start()
        try:
            self.assertTrue(finalizing.wait(5))
            self.assertEqual(worker.repair_usage(self.data)["ledger_rows_updated"], 1)
            self.assertTrue(worker.refresh_usage_snapshot(self.data))
        finally:
            release.set()
            thread.join(timeout=5)
        self.assertEqual(outcomes, [True])
        rollout.unlink()
        self.assertTotals(self.stats()["totals"], 7, 1)
        self.assert_snapshot_parity()
        self.assertEqual(worker.repair_usage(self.data)["ledger_rows_updated"], 0)

    def test_missing_snapshot_seeds_early_and_retries_after_contention(self):
        self.run_record("one", None, 1, 3, 2)
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        blocked, published = threading.Event(), threading.Event()
        refresh = worker.refresh_usage_snapshot

        def refresh_and_notify(*args, **kwargs):
            result = refresh(*args, **kwargs)
            (published if result else blocked).set()
            return result

        with (
            patch.dict(os.environ, {"CODEX_USAGE_SNAPSHOT_INTERVAL_SEC": "1800"}),
            patch.object(worker, "refresh_usage_snapshot", side_effect=refresh_and_notify),
        ):
            with worker._usage_file_lock(self.data, ".usage_snapshot.lock"):
                manager.start_usage_snapshots()
                self.assertTrue(blocked.wait(5), "early seed must try without waiting for the regular interval")
                self.assertIsNone(worker.load_usage_snapshot(self.data))
            self.assertTrue(published.wait(5), "early seed must retry after the lock is released")
            manager.shutdown()
        self.assertFalse(manager._usage_snapshot_thread.is_alive())
        self.assertTotals(manager.get_usage_stats(mode="snapshot")["totals"], 2, 1)

    def test_invalid_v5_buckets_and_v4_snapshot_miss_then_seed_rebuilds(self):
        self.run_record("one", None, 1, 3, 2, duration_sec=2.5)
        self.assertTrue(worker.refresh_usage_snapshot(self.data))
        path = self.data / worker.USAGE_SNAPSHOT_FILENAME
        original = path.read_bytes()

        def publish(snapshot):
            checksum = hashlib.sha256(worker._snapshot_bytes(snapshot)).hexdigest()
            path.write_bytes(worker._snapshot_bytes({**snapshot, "checksum": checksum}))

        for field, invalid in (
            ("counts", {}),
            ("input_tokens", True),
            ("input_tokens", 1.5),
            ("input_tokens", "20"),
            ("durations", []),
            ("durations", {"absent-run": 1}),
            ("durations", {"one": False}),
            ("durations", {"one": float("inf")}),
            ("projects", {}),
            ("projects", {"unknown": ["Unknown project", "/not-unknown"]}),
            ("project_attribution_version", None),
        ):
            with self.subTest(field=field, value=invalid):
                snapshot = json.loads(original)
                del snapshot["checksum"]
                bucket = next(iter(snapshot["buckets"].values()))["test"]["unknown"]
                if field == "input_tokens":
                    bucket["counts"][field] = invalid
                elif field in ("projects", "project_attribution_version"):
                    snapshot[field] = invalid
                else:
                    bucket[field] = invalid
                publish(snapshot)
                self.assertIsNone(worker.load_usage_snapshot(self.data))
                self.assertEqual(self.stats(mode="snapshot")["source"], "snapshot_miss")

        legacy = json.loads(original)
        del legacy["checksum"], legacy["projects"]
        legacy["snapshot_version"] = 4
        legacy["buckets"] = {day: {model: projects["unknown"] for model, projects in models.items()}
                             for day, models in legacy["buckets"].items()}
        publish(legacy)
        with patch.object(worker, "_load_usage_records", side_effect=AssertionError("full scan")):
            miss = self.stats(mode="snapshot", project_filter="unknown")
            self.assertEqual((miss["source"], miss["project_filter"]), ("snapshot_miss", "unknown"))
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        published = threading.Event()
        refresh = worker.refresh_usage_snapshot

        def notify(*args, **kwargs):
            written = refresh(*args, **kwargs)
            if written:
                published.set()
            return written

        with (
            patch.dict(os.environ, {"CODEX_USAGE_SNAPSHOT_INTERVAL_SEC": "1800"}),
            patch.object(worker, "refresh_usage_snapshot", side_effect=notify),
        ):
            manager.start_usage_snapshots()
            try:
                self.assertTrue(published.wait(5), "v4 should trigger the early v5 seed")
            finally:
                manager.shutdown()
        self.assertEqual(worker.load_usage_snapshot(self.data)["snapshot_version"], 5)
        rebuilt = manager.get_usage_stats(mode="snapshot", project="unknown")
        self.assertTotals(rebuilt["totals"], 2, 1)
        self.assertEqual(rebuilt["totals"]["duration_sec"], 2.5)

    def test_shutdown_interrupts_snapshot_disk_and_rollout_scans(self):
        self.rollout("active", 1, self.token(3, "active", "turn", "response", 2))
        self.run_record("one", "active", 2, 4)
        self.run_record("two", None, 5, 6, 1)
        for module, method in ((worker.json, "load"), (worker, "_rollout_timestamp")):
            with self.subTest(method=method):
                manager = mcp_server.RunManager(self.data)
                entered = threading.Event()
                reads = []
                original = getattr(module, method)

                def observe(value):
                    if value is not None:
                        reads.append(value)
                        entered.set()
                        manager._shutting_down.wait(5)
                    return original(value)

                with (
                    patch.dict(os.environ, {"CODEX_USAGE_SNAPSHOT_INTERVAL_SEC": "1800"}),
                    patch.object(module, method, side_effect=observe),
                ):
                    manager.start_usage_snapshots()
                    try:
                        self.assertTrue(entered.wait(5), f"snapshot did not reach {method}")
                    finally:
                        manager.shutdown()
                self.assertFalse(manager._usage_snapshot_thread.is_alive())
                self.assertEqual(len(reads), 1, "shutdown must stop before the next record is scanned")
                self.assertFalse((self.data / worker.USAGE_SNAPSHOT_FILENAME).exists())

    def test_snapshot_scheduler_disabled_and_shutdown_during_seed_delay(self):
        for interval in ("0", "1800"):
            with self.subTest(interval=interval):
                manager = mcp_server.RunManager(self.data)
                with (
                    patch.dict(os.environ, {"CODEX_USAGE_SNAPSHOT_INTERVAL_SEC": interval}),
                    patch.object(worker, "refresh_usage_snapshot") as refresh,
                ):
                    try:
                        manager.start_usage_snapshots()
                    finally:
                        manager.shutdown()
                    if interval == "0":
                        self.assertIsNone(manager._usage_snapshot_thread)
                    else:
                        self.assertFalse(manager._usage_snapshot_thread.is_alive())
                    refresh.assert_not_called()

    def test_scheduled_snapshot_skips_contended_locks_during_shutdown(self):
        self.run_record("one", None, 1, 3, 2)
        for filename in (".usage_snapshot.lock", ".usage_ledger.lock"):
            with self.subTest(lock=filename):
                manager = mcp_server.RunManager(self.data)
                results = []
                ticked = threading.Event()
                refresh = worker.refresh_usage_snapshot

                def refresh_and_notify(*args, **kwargs):
                    result = refresh(*args, **kwargs)
                    results.append(result)
                    ticked.set()
                    return result

                with (
                    patch.dict(os.environ, {"CODEX_USAGE_SNAPSHOT_INTERVAL_SEC": "1"}),
                    patch.object(worker, "refresh_usage_snapshot", side_effect=refresh_and_notify),
                ):
                    try:
                        with worker._usage_file_lock(self.data, filename):
                            manager.start_usage_snapshots()
                            self.assertTrue(ticked.wait(3), "snapshot tick blocked on a held lock")
                            self.assertEqual(results, [False])
                            manager.shutdown()
                            self.assertFalse(manager._usage_snapshot_thread.is_alive())
                    finally:
                        manager.shutdown()

    def test_prune_retains_directory_on_ledger_append_failure(self):
        self.run_record("000-old", None, 1, 2, 1)
        self.run_record("001-new", None, 4, 5, 1)
        manager = mcp_server.RunManager(self.data)
        self.addCleanup(manager.shutdown)
        old = self.data / "runs" / "000-old"
        for prune in (manager._init_runs_state, manager._prune_old_runs):
            with self.subTest(prune=prune.__name__), patch.object(worker, "append_usage_ledger", return_value=False) as append:
                prune(keep=1)
                append.assert_called_once()
                self.assertEqual(append.call_args.args[1]["run_id"], old.name)
                self.assertTrue(old.is_dir())
        manager._prune_old_runs(keep=1)
        self.assertFalse(old.exists())
        self.assertTrue((self.data / "runs" / "001-new").is_dir())

    def test_cross_process_mcp_cancel_signals_owner_without_terminating_server(self):
        owner = mcp_server.RunManager(self.data)
        remote = mcp_server.RunManager(self.data)
        self.addCleanup(owner.shutdown)
        self.addCleanup(remote.shutdown)
        state = mcp_server.RunState(
            run_id="owned", cwd=str(self.root), mode="read-only", config_mode="isolated",
            model="test", effort=None, prompt="test", process=SimpleNamespace(pid=45678),
        )
        owner._persist_state(state)
        active = remote._load_persisted_state(state.run_id)
        self.assertEqual(active["server_pid"], os.getpid())
        self.assertEqual(active["pid"], 45678)
        self.run_record("legacy", None, 1, None, status="running", source="mcp", pid=os.getpid())

        with patch.object(worker, "terminate_pid") as terminate, patch.object(mcp_server.threading, "Timer"):
            for run_id in (state.run_id, "legacy"):
                persisted = remote._load_persisted_state(run_id)
                self.assertEqual(remote._normalize_persisted_state(persisted)["status"], "running")
                self.assertEqual(remote.cancel_run(run_id)["status"], "cancelled")
                self.assertTrue((self.data / "runs" / run_id / ".cancelled").exists())
            terminate.assert_not_called()
        with state.lock:
            self.assertTrue(owner._apply_cancel_marker(state))
            self.assertEqual(state.status, "cancelled")
            self.assertTrue(state.done_event.is_set())


class WaitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.manager = mcp_server.RunManager(Path(temp.name))
        self.addCleanup(self.manager.shutdown)
        self.server = mcp_server.McpServer(self.manager)
        self.state = mcp_server.RunState(
            run_id="wait", cwd=temp.name, mode="read-only", config_mode="isolated",
            model="test", effort=None, prompt="test", started_at=950, last_activity_mono=99,
        )
        self.manager._runs["wait"] = self.state
        self.state.changed_files.append("changed.py")

    def request(self, *, _meta=None, **args):
        params = {"name": "wait_codex_task", "arguments": {"run_id": "wait", **args}}
        if _meta is not None:
            params["_meta"] = _meta
        response = self.server.handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params,
        })
        return response.get("result", response.get("error"))

    def test_readme_wait_contract_matches_server_limits(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        wait = next(line for line in readme.splitlines() if line.startswith("- **长任务分段等待**"))
        limits = next(line for line in readme.splitlines() if line.startswith("- **等待配置**"))
        self.assertIn("主模型在主对话中直接调用 `wait_codex_task({ run_id })`", wait)
        self.assertIn("省略 `timeout`", wait)
        self.assertIn("已运行 < 300 秒", readme)
        self.assertIn("wait --run-id 20261205-103000-a1b2c3 --timeout 900", readme)
        with patch.dict(os.environ):
            os.environ.pop("CODEX_WAIT_MAX_TIMEOUT", None)
            os.environ.pop("CODEX_WAIT_DEFAULT_TIMEOUT", None)
            default, maximum = mcp_server._wait_limits()
        self.assertEqual(default, maximum)
        self.assertIn(f"两者默认都是 {maximum} 秒", limits)
        self.assertIn(f"`{mcp_server.WAIT_MIN_TIMEOUT}–{mcp_server.WAIT_MAX_TIMEOUT_CAP}`", limits)
        self.assertIn("`CODEX_WAIT_DEFAULT_TIMEOUT`", limits)
        self.assertIn(f"`{mcp_server.WAIT_MIN_TIMEOUT}–max_timeout_sec`", limits)

    def test_env_cannot_lower_production_wait_floor(self):
        for requested_maximum, requested_default, expected in (
            ("1", "-5", (150, 150)),
            ("300", "1", (150, 300)),
            ("180", "300", (180, 180)),
            ("1000", "950", (900, 900)),
            ("invalid", "invalid", (150, 150)),
        ):
            with self.subTest(maximum=requested_maximum, default=requested_default), patch.dict(os.environ, {
                "CODEX_WAIT_MAX_TIMEOUT": requested_maximum, "CODEX_WAIT_DEFAULT_TIMEOUT": requested_default,
            }):
                self.assertEqual(mcp_server._wait_limits(), expected)

    def test_wait_validation_and_progress_card(self):
        self.manager._append_event(self.state, {"kind": "commentary", "text": "Checked data. " * 30 + "\nsecond line"})
        now = 100

        def elapse(*, timeout):
            nonlocal now
            now += 55 if now == 100 and simulate_early_wake else timeout
            return False

        with patch.dict(os.environ), patch.object(
            self.state.done_event, "wait", side_effect=elapse,
        ) as wait, patch.object(
            mcp_server.time, "monotonic", side_effect=lambda: now,
        ), patch.object(mcp_server.time, "time", return_value=1000), patch.object(
            worker, "run_usage_updates", side_effect=AssertionError("timeout response reconciled usage"),
        ):
            os.environ.pop("CODEX_WAIT_MAX_TIMEOUT", None)
            os.environ.pop("CODEX_WAIT_DEFAULT_TIMEOUT", None)
            for args in (
                {}, {"timeout": None}, {"timeout": 55}, {"timeout": 10},
                {"timeout": 300}, {"timeout": 1200},
            ):
                requested = args.get("timeout")
                now = 100
                simulate_early_wake = requested == 55
                wait.reset_mock()
                result = self.request(**args)
                text = json.loads(result["content"][0]["text"])
                structured = result["structuredContent"]
                self.assertEqual(
                    [call.kwargs["timeout"] for call in wait.call_args_list],
                    [150, 95] if simulate_early_wake else [150],
                )
                self.assertEqual(text["requested_timeout_sec"], requested)
                self.assertEqual(text["effective_timeout_sec"], 150)
                self.assertEqual(text["default_timeout_sec"], 150)
                self.assertEqual(text["max_timeout_sec"], 150)
                self.assertTrue(text["wait_timed_out"])
                self.assertEqual(text["waited_sec"], 150)
                self.assertFalse(result["isError"])
                self.assertEqual(text["elapsed_sec"], 50)
                self.assertEqual(text["idle_sec"], 151)
                self.assertEqual(text["latest_seq"], 1)
                self.assertEqual(text["event_count"], 1)
                self.assertEqual(text["changed_files"], ["changed.py"])
                self.assertEqual(text["last_event_summary"], ("Checked data. " * 30)[:120])
                self.assertEqual(text["suggested_next_wait_sec"], 150)
                self.assertEqual(text["hint"], mcp_server.WAIT_RETRY_HINT)
                self.assertEqual(text["delta_events"], 0)
                self.assertIsNone(text["active_command_hint"])
                self.assertIsNone(text["command_elapsed_sec"])
                self.assertEqual({key: structured[key] for key in text}, text)
            for bad in (0, -1, 2.5, True, "10", []):
                result = self.request(timeout=bad)
                self.assertEqual(result["code"], -32602)
                self.assertIn("positive integer", result["message"])
            self.assertIn("Unknown run_id", self.request(run_id="missing")["message"])
            tools = self.server.handle_request({"id": 1, "method": "tools/list"})["result"]["tools"]
            tool = next(tool for tool in tools if tool["name"] == "wait_codex_task")
            timeout_schema = tool["inputSchema"]["properties"]["timeout"]
            self.assertEqual(timeout_schema["default"], 150)
            self.assertIn("Requests below 150s or above 150s are clamped", timeout_schema["description"])
            self.assertIn("Antigravity's 180s deadline", tool["description"])

    def test_wait_can_raise_maximum_on_other_hosts(self):
        now = 100

        def elapse(*, timeout):
            nonlocal now
            now += timeout
            return False

        with (
            patch.dict(os.environ, {"CODEX_WAIT_MAX_TIMEOUT": "900", "CODEX_WAIT_DEFAULT_TIMEOUT": "150"}),
            patch.object(self.state.done_event, "wait", side_effect=elapse) as wait,
            patch.object(mcp_server.time, "monotonic", side_effect=lambda: now),
        ):
            for requested, expected in ((55, 150), (300, 300), (1200, 900)):
                with self.subTest(timeout=requested):
                    wait.reset_mock()
                    result = self.request(timeout=requested)["structuredContent"]
                    wait.assert_called_once_with(timeout=expected)
                    self.assertTrue(result["wait_timed_out"])
                    self.assertEqual(result["default_timeout_sec"], 150)
                    self.assertEqual(result["max_timeout_sec"], 900)
                    self.assertEqual(result["effective_timeout_sec"], expected)
                    self.assertEqual(result["waited_sec"], expected)
            with patch.dict(os.environ, {"CODEX_WAIT_MAX_TIMEOUT": "1200"}):
                self.assertEqual(self.request(timeout=1200)["structuredContent"]["effective_timeout_sec"], 900)

    def test_progress_notifications_and_response_share_stdio(self):
        now = 100

        def elapse(*, timeout):
            nonlocal now
            now += timeout
            return False

        request = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "wait_codex_task", "arguments": {"run_id": "wait", "timeout": 300},
                       "_meta": {"progressToken": 0}},
        }
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.dict(os.environ, {"CODEX_WAIT_MAX_TIMEOUT": "900", "CODEX_WAIT_DEFAULT_TIMEOUT": "150"}),
            patch.object(mcp_server, "WAIT_PROGRESS_INTERVAL_SEC", 100),
            patch.object(mcp_server, "RunManager", return_value=self.manager),
            patch.object(self.manager, "start_usage_snapshots"),
            patch.object(self.state.done_event, "wait", side_effect=elapse),
            patch.object(mcp_server.time, "monotonic", side_effect=lambda: now),
            patch.object(sys, "argv", ["mcp_server.py"]),
            patch.object(sys, "stdin", io.StringIO(json.dumps(request) + "\n")),
            patch.object(sys, "stdout", stdout),
            patch.object(sys, "stderr", stderr),
        ):
            self.assertEqual(mcp_server.main(), 0)
        first, second, response = map(json.loads, stdout.getvalue().splitlines())
        for progress, notification in ((100, first), (200, second)):
            self.assertEqual(notification, {
                "jsonrpc": "2.0", "method": "notifications/progress",
                "params": {"progressToken": 0, "progress": progress, "total": 300,
                           "message": "Codex task is running."},
            })
        self.assertEqual(response["id"], 1)
        summary = response["result"]["structuredContent"]
        self.assertTrue(summary["wait_timed_out"])
        self.assertEqual(summary["effective_timeout_sec"], 300)
        self.assertEqual(summary["waited_sec"], 300)
        self.assertEqual(stderr.getvalue(), "")

    def test_progress_requires_valid_metadata_token(self):
        now = 100

        def elapse(*, timeout):
            nonlocal now
            now += timeout
            return False

        with (
            patch.dict(os.environ, {"CODEX_WAIT_MAX_TIMEOUT": "900", "CODEX_WAIT_DEFAULT_TIMEOUT": "150"}),
            patch.object(self.state.done_event, "wait", side_effect=elapse) as wait,
            patch.object(mcp_server.time, "monotonic", side_effect=lambda: now),
            patch.object(self.server, "write_message") as write,
        ):
            for meta in (None, {}, {"progressToken": True}, {"progressToken": 2.5}):
                with self.subTest(meta=meta):
                    wait.reset_mock()
                    result = self.request(_meta=meta, timeout=300)["structuredContent"]
                    self.assertTrue(result["wait_timed_out"])
                    wait.assert_called_once_with(timeout=300)
            write.assert_not_called()

    def test_wire_wait_accepts_empty_progress_token_and_rejects_undeclared_keys(self):
        now = 100

        def elapse(*, timeout):
            nonlocal now
            now += timeout

        with (
            patch.object(mcp_server, "_wait_limits", return_value=(2, 2)),
            patch.object(mcp_server, "WAIT_PROGRESS_INTERVAL_SEC", 1),
            patch.object(mcp_server.time, "monotonic", side_effect=lambda: now),
            patch.object(self.state.done_event, "wait", side_effect=elapse),
            patch.object(self.server, "write_message") as write,
        ):
            result = self.request(_meta={"progressToken": "", "conversationId": "from-host"})
            self.assertTrue(result["structuredContent"]["wait_timed_out"])
            write.assert_called_once()
            self.assertEqual(write.call_args.args[0]["params"]["progressToken"], "")
        for key in ("surprise", "conversation_id"):
            with self.subTest(argument=key):
                result = self.request(**{key: "not allowed"})
                self.assertTrue(result["isError"])
                self.assertIn(key, result["structuredContent"]["error"])

    def test_wait_advice_stays_between_default_and_smaller_maximum(self):
        now = 200

        def elapse(*, timeout):
            nonlocal now
            now += timeout
            return False

        with (
            patch.dict(os.environ, {"CODEX_WAIT_MAX_TIMEOUT": "120", "CODEX_WAIT_DEFAULT_TIMEOUT": "80"}),
            patch.object(mcp_server, "WAIT_MIN_TIMEOUT", 1),
            patch.object(self.state.done_event, "wait", side_effect=elapse) as wait,
            patch.object(mcp_server.time, "time", return_value=1700),
            patch.object(mcp_server.time, "monotonic", side_effect=lambda: now),
        ):
            idle = self.request(timeout=10)["structuredContent"]
            self.assertEqual(idle["default_timeout_sec"], 80)
            self.assertEqual(idle["max_timeout_sec"], 120)
            self.assertEqual(idle["effective_timeout_sec"], 80)
            self.assertEqual(idle["suggested_next_wait_sec"], 80)
            self.state.last_activity_mono = now + 79
            active = self.request()["structuredContent"]
            wait.assert_called_with(timeout=80)
            self.assertEqual(active["suggested_next_wait_sec"], 120)
            with patch.dict(os.environ, {"CODEX_WAIT_MAX_TIMEOUT": "45"}):
                clamped = self.request()["structuredContent"]
                self.assertEqual(clamped["default_timeout_sec"], 45)
                self.assertEqual(clamped["suggested_next_wait_sec"], 45)

    def test_wait_expires_with_short_configured_window(self):
        with patch.object(mcp_server, "WAIT_MIN_TIMEOUT", 1), patch.dict(os.environ, {"CODEX_WAIT_MAX_TIMEOUT": "1"}):
            result = self.request()["structuredContent"]
        self.assertTrue(result["wait_timed_out"])
        self.assertEqual(result["effective_timeout_sec"], 1)
        self.assertGreaterEqual(result["waited_sec"], 1)

    def test_wait_external_uses_monotonic_remaining_and_rechecks_terminal(self):
        self.manager._runs.clear()
        active = dict(status="running", run_id="wait", pid=os.getpid(), started_at=990,
                      last_activity_at=998, seq=3, events=[{"kind": "command", "status": "in_progress"}])
        with patch.dict(os.environ, {
            "CODEX_WAIT_MAX_TIMEOUT": "150", "CODEX_WAIT_DEFAULT_TIMEOUT": "150",
        }), patch.object(worker, "read_run_snapshot", return_value=active.copy()), patch.object(
            mcp_server.time, "monotonic", side_effect=[10, 159.9, 160, 160, 160],
        ), patch.object(mcp_server.time, "time", return_value=1000), patch.object(
            mcp_server.time, "sleep",
        ) as sleep:
            result = self.request(timeout=55)["structuredContent"]
            self.assertAlmostEqual(sleep.call_args.args[0], 0.1)
            self.assertEqual(result["effective_timeout_sec"], 150)
            self.assertEqual(result["waited_sec"], 150)
            self.assertEqual(result["idle_sec"], 2)
            self.assertEqual(result["last_event_summary"], "Command in progress")
        with patch.object(worker, "read_run_snapshot", side_effect=[
            active.copy(), active.copy(), {**active, "status": "done", "ok": True},
        ]), patch.object(
            mcp_server.time, "monotonic", side_effect=[10, 10, 10.25, 10.25, 10.25, 10.5, 10.5],
        ), patch.object(mcp_server.time, "sleep") as sleep, patch.object(
            mcp_server, "WAIT_PROGRESS_INTERVAL_SEC", 0.25,
        ), patch.object(self.server, "write_message") as write:
            result = self.request(_meta={"progressToken": "external"})["structuredContent"]
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.25, 0.25])
            write.assert_called_once()
            self.assertEqual(write.call_args.args[0]["params"]["progressToken"], "external")
            self.assertEqual(write.call_args.args[0]["params"]["progress"], 0.25)
            self.assertEqual(result["status"], "done")
            self.assertNotIn("wait_timed_out", result)

    def test_wait_returns_on_live_completion_before_deadline(self):
        now = 100

        def complete(*, timeout):
            nonlocal now
            now += 0.25
            with self.state.lock:
                self.state.status = "done"
                self.state.done_event.set()
            return True

        with (
            patch.dict(os.environ, {"CODEX_WAIT_MAX_TIMEOUT": "150", "CODEX_WAIT_DEFAULT_TIMEOUT": "150"}),
            patch.object(self.state.done_event, "wait", side_effect=complete) as wait,
            patch.object(mcp_server.time, "monotonic", side_effect=lambda: now),
            patch.object(self.server, "write_message") as write,
        ):
            result = self.request(_meta={"progressToken": "live"}, timeout=10)["structuredContent"]
            wait.assert_called_once_with(timeout=mcp_server.WAIT_PROGRESS_INTERVAL_SEC)
            write.assert_not_called()
            self.assertEqual(now, 100.25)
            self.assertEqual(result["status"], "done")
            self.assertNotIn("wait_timed_out", result)

    def test_cancel_wakes_live_wait(self):
        def cancel(*, timeout):
            self.manager.cancel_run(self.state.run_id)
            return self.state.done_event.is_set()

        with patch.object(self.state.done_event, "wait", side_effect=cancel) as wait:
            result = self.request()["structuredContent"]
        wait.assert_called_once()
        self.assertTrue(self.state.done_event.is_set())
        self.assertEqual(result["status"], "cancelled")
        self.assertNotIn("wait_timed_out", result)


if __name__ == "__main__":
    unittest.main()
