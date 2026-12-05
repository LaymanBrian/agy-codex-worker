#!/usr/bin/env python3
"""Stdio MCP server & MCP App host for agy-codex-worker.

Exposes:
- Model + UI tools: `start_codex_task`, `open_codex_panel`
- Model-only tools: `wait_codex_task`
- App-only tools (zero model token overhead): `get_run_events`, `list_runs`, `cancel_run`
- UI resource: `ui://agy-codex-worker/app.html` (MIME `text/html;profile=mcp-app`)
"""

from __future__ import annotations

import argparse
import atexit
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SERVER_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SERVER_DIR.parent
APP_URI = "ui://agy-codex-worker/app.html"
MCP_SERVER_NAME = "agy-codex-worker_codex_worker"
MAX_PERSISTED_RUNS = 100
CONVERSATION_CACHE_TTL = 60.0
LOCAL_TITLE_MISS_TTL = 2.0
MAX_RUN_LIST_BYTES = 29_000
MAX_RUN_EVENTS_BYTES = 750_000
LIVE_USAGE_REFRESH_INTERVAL_SEC = 3.0
TERMINAL_USAGE_REFRESH_INTERVAL_SEC = 5.0
ALLOWED_EFFORTS = ("medium", "high")
MAX_DIFF_LINES = 120
MAX_DIFF_CHARS = 4500
DIFF_TIMEOUT_SEC = 1.5
WAIT_DEFAULT_TIMEOUT = 150
WAIT_DEFAULT_MAX_TIMEOUT = 150
WAIT_MIN_TIMEOUT = 150
WAIT_MAX_TIMEOUT_CAP = 900
WAIT_PROGRESS_INTERVAL_SEC = 15
WAIT_RETRY_HINT = (
    "Omit timeout on the first wait. If still running, estimate remaining time from progress. "
    "Wait directly in chunks of up to max_timeout_sec while elapsed time is below 300s and "
    "the estimate is at most 300s; otherwise use a background CLI wait or the waiter fallback. "
    "For batch mode 'any', wait only on running_run_ids next."
)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _wait_limits() -> tuple[int, int]:
    maximum = min(WAIT_MAX_TIMEOUT_CAP, max(WAIT_MIN_TIMEOUT, _env_int("CODEX_WAIT_MAX_TIMEOUT", WAIT_DEFAULT_MAX_TIMEOUT)))
    default = min(maximum, max(WAIT_MIN_TIMEOUT, _env_int("CODEX_WAIT_DEFAULT_TIMEOUT", WAIT_DEFAULT_TIMEOUT)))
    return default, maximum


class InvalidWaitTimeout(ValueError):
    pass


class WaitBudget:
    def __init__(self, timeout: int | None, on_progress: Callable[[float, int], None] | None) -> None:
        self.requested = timeout
        self.default, self.maximum = _wait_limits()
        if timeout is not None and (type(timeout) is not int or timeout <= 0):
            raise InvalidWaitTimeout("'timeout' must be a positive integer in seconds.")
        self.effective = self.default if timeout is None else min(self.maximum, max(self.default, timeout))
        self.started = time.monotonic()
        self.deadline = self.started + self.effective
        self.next_progress = self.started + WAIT_PROGRESS_INTERVAL_SEC
        self.on_progress = on_progress

    def wait_slice(self, now: float) -> float:
        if self.on_progress is None:
            return self.deadline - now
        if now >= self.next_progress:
            self.on_progress(round(now - self.started, 2), self.effective)
            self.next_progress = now + WAIT_PROGRESS_INTERVAL_SEC
            now = time.monotonic()
        return max(0.0, min(self.deadline, self.next_progress) - now)

    def limits(self) -> dict[str, int | None]:
        return {"requested_timeout_sec": self.requested, "effective_timeout_sec": self.effective}


WAIT_PROGRESS_FIELDS = (
    "elapsed_sec", "waited_sec", "default_timeout_sec", "max_timeout_sec", "latest_seq", "event_count",
    "idle_sec", "last_event_summary", "suggested_next_wait_sec",
    "delta_events", "command_elapsed_sec", "active_command_hint",
)
SAFE_COMMAND_NAMES = frozenset({
    "pytest", "unittest", "npm", "pnpm", "yarn", "make", "cmake", "git", "docker", "node",
})


def _safe_command_hint(command: str) -> str | None:
    # Only constants leave this parser; arbitrary executable names can be secrets too.
    command = strip_shell_wrapper(command)
    match = re.match(r"""["']([^"']+)["']|([^\s;&|<>()]+)""", command)
    if match is None:
        return None
    executable = re.split(r"[/\\]", match[1] or match[2])[-1].lower()
    executable = re.sub(r"\.(?:exe|cmd|bat)$", "", executable)
    args = command[match.end():].split(maxsplit=1)
    subcommand = args[0] if args else ""
    if executable == "cargo":
        return {"test": "cargo test", "build": "cargo build"}.get(subcommand, "cargo")
    if executable == "go":
        return "go test" if subcommand == "test" else "go"
    if re.fullmatch(r"python(?:3(?:\.\d+)?)?|py", executable):
        return "python"
    if executable in {"sh", "bash", "zsh", "fish", "cmd", "powershell", "pwsh"}:
        return "shell"
    return executable if executable in SAFE_COMMAND_NAMES else None


def _persisted_command_progress(snapshot: dict[str, Any], events: list[Any]) -> tuple[float | None, str | None]:
    active: dict[str, dict[str, Any]] = {}
    for event in events:
        if not isinstance(event, dict) or event.get("kind") != "command":
            continue
        item_id = event.get("item_id")
        if not isinstance(item_id, str) or not item_id:
            continue
        if event.get("status") == "in_progress":
            active.setdefault(item_id, event)
        else:
            active.pop(item_id, None)
    if not active:
        return None, None
    event = active[next(reversed(active))]
    started, offset = snapshot.get("started_at"), event.get("ts")
    elapsed = (
        max(0.0, time.time() - started - offset)
        if isinstance(started, (int, float)) and isinstance(offset, (int, float)) else None
    )
    return elapsed, _safe_command_hint(str(event.get("command") or ""))


def _event_sequence(snapshot: dict[str, Any]) -> int:
    events = snapshot.get("events")
    count = len(events) if isinstance(events, list) else 0
    seq = snapshot.get("seq")
    return max(seq, count) if type(seq) is int else count


def _last_event_summary(event: dict[str, Any] | None) -> str | None:
    if not event:
        return None
    kind = event.get("kind")
    if kind == "command":
        # Command arguments and output can contain credentials.
        status = event.get("status")
        return {"in_progress": "Command in progress", "completed": "Command completed",
                "failed": "Command failed"}.get(status, "Command activity")
    if kind == "file_change":
        return "File change"
    if kind == "commentary":
        msg = str(event.get("text") or "").splitlines()
        line = "".join(c if c.isprintable() else " " for c in (msg[0] if msg else "")).strip()
        if re.search(r"(?i)token|credential|password|secret|bearer|api[-_ ]?key|\bsk-|\bgh[pousr]_|://[^ ]+@", line):
            return "Worker commentary"
        return line[:120] or "Worker commentary"
    return {"session": "Session started", "turn_done": "Turn completed",
            "error": "Worker reported an error", "reconnect": "Worker reconnecting",
            "log": "Worker log updated"}.get(kind, "Worker event")


def _handoff_fields(summary: dict[str, Any], *, include_diff: bool = False) -> dict[str, Any]:
    keys = ("ok", "status", "run_id", "session_id", "changed_files", "result")
    handoff = {key: summary.get(key) for key in keys}
    for key in ("worktree", "diff_summary", "error", "diagnostic", "config_note"):
        if key == "diff_summary" and not include_diff:
            continue
        if summary.get(key):
            handoff[key] = summary[key]
    return handoff

def load_codex_run_module() -> Any:
    """Import `codex_run.py` from sibling server directory or source repo."""
    candidates = [
        SERVER_DIR / "codex_run.py",
        PLUGIN_ROOT.parent.parent / "skill" / "codex-worker" / "scripts" / "codex_run.py",
    ]
    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("codex_run", path)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                # Ensure DEFAULT_SCHEMA resolves even when installed standalone in plugin/server/
                schema_candidates = [
                    SERVER_DIR / "handoff_schema.json",
                    path.parent.parent / "resources" / "handoff_schema.json",
                ]
                for schema_path in schema_candidates:
                    if schema_path.is_file():
                        mod.DEFAULT_SCHEMA = schema_path
                        break
                return mod
    raise FileNotFoundError("Could not locate codex_run.py for agy-codex-worker MCP server.")


codex_run = load_codex_run_module()
strip_shell_wrapper = codex_run.strip_shell_wrapper
is_structured_handoff_text = codex_run.is_structured_handoff_text


def _has_conversation_api_env() -> bool:
    return bool(
        os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        and os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    )


def _json_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8", errors="replace"))


def _to_run_list_item(run: dict[str, Any]) -> dict[str, Any]:
    fields = (
        "run_id", "source", "ok", "status", "cwd", "project_name", "project_path",
        "project_id", "conversation_id", "conversation_title", "mode", "config_mode",
        "model", "effort", "started_at", "finished_at", "elapsed_sec", "duration_sec",
        "tokens_used",
    )
    return {key: run[key] for key in fields if key in run}


def _limit_run_events(data: dict[str, Any], run_id: str) -> dict[str, Any]:
    if _json_size(data) <= MAX_RUN_EVENTS_BYTES:
        return data

    summary = {**data, "events": []}
    size = _json_size(summary)
    if size > MAX_RUN_EVENTS_BYTES:
        summary["result"] = "[Run result truncated]"
        size = _json_size(summary)
    if size > MAX_RUN_EVENTS_BYTES:
        status = data.get("status")
        summary = {
            "run_id": run_id,
            "status": status if status in ("running", "done", "error", "cancelled") else "error",
            "cwd": ".",
            "latest_seq": data["latest_seq"],
            "events": [],
        }
        size = _json_size(summary)
        for key in ("effort", "model"):
            if key in data:
                field_size = _json_size({key: data[key]})
                if size + field_size <= MAX_RUN_EVENTS_BYTES:
                    summary[key] = data[key]
                    size += field_size

    events = list(data["events"])
    # Allow two bytes per event for list separators, including the final entry.
    event_sizes = [_json_size(event) + 2 for event in events]
    total = size + sum(event_sizes)
    for index, event in enumerate(events):
        if total <= MAX_RUN_EVENTS_BYTES:
            break
        if event.get("output"):
            truncated = {**event, "output": "[Output truncated]"}
            truncated_size = _json_size(truncated) + 2
            if truncated_size < event_sizes[index]:
                total -= event_sizes[index] - truncated_size
                events[index] = truncated
                event_sizes[index] = truncated_size

    if total > MAX_RUN_EVENTS_BYTES:
        # Keep the newest events that fit when output truncation alone is insufficient.
        kept = []
        for event, event_size in zip(reversed(events), reversed(event_sizes)):
            if size + event_size <= MAX_RUN_EVENTS_BYTES:
                kept.append(event)
                size += event_size
        events = list(reversed(kept))
    summary["events"] = events
    return summary


_APP_HTML_CACHE: tuple[str, int, int, str] | None = None


def load_app_html() -> str:
    """Load the single-file MCP App HTML bundle (cached by path, mtime_ns, and size)."""
    global _APP_HTML_CACHE
    env_override = os.environ.get("CODEX_APP_HTML")
    candidates = [
        Path(env_override).expanduser() if env_override else None,
        PLUGIN_ROOT / "assets" / "app.html",
    ]
    for candidate in candidates:
        if candidate and candidate.is_file():
            try:
                st = candidate.stat()
                key_path = str(candidate)
                cached = _APP_HTML_CACHE
                if cached and cached[0] == key_path and cached[1] == st.st_mtime_ns and cached[2] == st.st_size:
                    return cached[3]
                text = candidate.read_text(encoding="utf-8")
                _APP_HTML_CACHE = (key_path, st.st_mtime_ns, st.st_size, text)
                return text
            except OSError:
                continue
    return (
        "<!doctype html><html><body><p>agy-codex-worker UI asset missing "
        "(expected assets/app.html).</p></body></html>"
    )


def safe_parse_handoff(raw_text: str) -> Any:
    """Parse JSON handoff if valid, otherwise return raw text."""
    stripped = raw_text.strip()
    if not stripped:
        return ""
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return stripped


@dataclass
class ActiveCommand:
    started_mono: float
    hint: str | None


@dataclass
class TimelineUsage:
    key: tuple[Any, ...]
    value: Future[dict[str, Any]] = field(default_factory=Future)
    expires_at: float = float("inf")


@dataclass
class RunState:
    run_id: str
    cwd: str
    mode: str
    config_mode: str
    model: str | None
    effort: str | None
    prompt: str
    persist: bool = True
    resume_session_id: str | None = None
    fork_from_session_id: str | None = None
    worktree: dict[str, str] | None = None
    project_name: str | None = None
    project_path: str | None = None
    project_id: str | None = None
    conversation_id: str | None = None
    conversation_title: str | None = None
    status: str = "running"  # running | done | error | cancelled
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    duration_sec: float | None = None
    exit_code: int | None = None
    session_id: str | None = None
    codex_home: str | None = None
    ephemeral: bool = False
    usage_baseline: dict[str, int] | None = None
    usage_stream: Any = field(default_factory=codex_run.UsageStream)
    usage_result: dict[str, Any] = field(default_factory=dict)
    usage_finalized: bool = False
    changed_files: list[str] = field(default_factory=list)
    result: Any = None
    error: str | None = None
    diagnostic: str | None = None
    config_note: str | None = None
    log_file: str = ""
    output_file: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)
    seq: int = 0
    last_agent_message: str = ""
    last_activity_mono: float = field(default_factory=time.monotonic, repr=False)
    last_activity_at: float = field(default_factory=time.time)
    active_commands: dict[str, ActiveCommand] = field(default_factory=dict, repr=False)
    process: subprocess.Popen[str] | None = field(default=None, repr=False)
    done_event: threading.Event = field(default_factory=threading.Event, repr=False)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def to_summary_dict(self, *, include_usage_details: bool = True) -> dict[str, Any]:
        elapsed = (
            self.duration_sec
            if self.duration_sec is not None
            else round(max(0.0, time.time() - self.started_at), 2)
        )
        summary = {
            "run_id": self.run_id,
            "source": "mcp",
            "ok": self.status == "done" and (self.exit_code == 0 or self.exit_code is None),
            "status": self.status,
            "server_pid": os.getpid(),
            "pid": self.process.pid if self.process is not None and self.status == "running" else None,
            "cwd": self.cwd,
            "project_name": self.project_name,
            "project_path": self.project_path,
            "project_id": self.project_id,
            "conversation_id": self.conversation_id,
            "conversation_title": self.conversation_title,
            "mode": self.mode,
            "config_mode": self.config_mode,
            "model": self.model,
            "effort": self.effort,
            "prompt_preview": self.prompt[:180],
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_sec": elapsed,
            "last_activity_at": self.last_activity_at,
            "duration_sec": self.duration_sec,
            "exit_code": self.exit_code,
            "session_id": self.session_id,
            "codex_home": self.codex_home,
            "ephemeral": self.ephemeral,
            "resume_session_id": self.resume_session_id,
            "fork_from_session_id": self.fork_from_session_id,
            "tokens_used": None,
            "usage": None,
            **({"usage_baseline": self.usage_baseline, **self.usage_stream.fields(), **self.usage_result}
               if include_usage_details else {}),
            "changed_files": list(self.changed_files),
            "worktree": self.worktree,
            "result": self.result,
            "error": self.error,
            "log_file": self.log_file,
            "output_file": self.output_file,
        }
        if self.diagnostic:
            summary["diagnostic"] = self.diagnostic
        if self.config_note:
            summary["config_note"] = self.config_note
        return summary


def _record_changed_files(state: RunState, paths: list[str]) -> None:
    """Normalize and append unique non-empty changed file paths onto `state.changed_files`."""
    normalized = [
        codex_run.normalize_workspace_path(str(p), state.cwd)
        for p in paths
        if isinstance(p, str)
    ]
    codex_run.merge_unique_paths(state.changed_files, normalized)


def _summarize_run_diff(summary: dict[str, Any]) -> str | None:
    """Build a bounded working-tree diff for the completed handoff only."""
    if summary.get("status") != "done" or summary.get("mode") != "write":
        return None
    changed_files = summary.get("changed_files")
    cwd_value = summary.get("cwd")
    if (
        not isinstance(changed_files, list) or not changed_files
        or not isinstance(cwd_value, str) or not cwd_value
    ):
        return None

    deadline = time.monotonic() + DIFF_TIMEOUT_SEC
    try:
        cwd = Path(cwd_value).resolve()
        root = codex_run.find_git_root_fast(cwd)
        if root is None:
            return None
        paths: set[str] = set()
        for name in changed_files:
            if not isinstance(name, str) or not name:
                continue
            path = Path(os.path.abspath(cwd / name))
            if (
                path.is_relative_to(root) and path != root
                and path.parent.resolve().is_relative_to(root)
                and (path.is_symlink() or not path.is_dir())
            ):
                paths.add(path.relative_to(root).as_posix())
        if not paths:
            return None
        path_args = ["--", *sorted(paths)]

        def git(args: list[str]) -> tuple[int, str, bool]:
            # Spool output so a large patch or a single long line stays out of memory.
            with tempfile.TemporaryFile() as output:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired("git diff", DIFF_TIMEOUT_SEC)
                rc = subprocess.run(
                    ["git", "-C", str(root), "--literal-pathspecs", *args],
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    timeout=remaining,
                    check=False,
                ).returncode
                output.seek(0)
                limit = MAX_DIFF_CHARS * 4
                raw = output.read(limit + 1)
                return rc, raw[:limit].decode("utf-8", errors="replace"), len(raw) > limit

        diff_args = [
            "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color",
            "--stat=100,64,20", "--patch", "--unified=3",
        ]
        rc, tracked, clipped = git([*diff_args, "HEAD", *path_args])
        if rc != 0:
            # An unborn branch can be compared to the empty tree without writing it.
            rc, empty_tree, _ = git(["hash-object", "-t", "tree", "/dev/null"])
            if rc != 0 or not empty_tree.strip():
                return None
            rc, tracked, clipped = git([*diff_args, empty_tree.strip(), *path_args])
        if rc != 0:
            return None
        stats: list[str] = []
        patches: list[str] = []

        def add_diff(output: str) -> None:
            stat, marker, patch = output.partition("\ndiff --git ")
            if stat.strip():
                stats.append(stat.strip("\n"))
            if marker:
                patches.append((marker[1:] + patch).rstrip("\n"))

        add_diff(tracked)
        rc, untracked, names_clipped = git(["ls-files", "-z", "--others", *path_args])
        new_paths = [name for name in untracked.split("\0")[:-1] if name in paths]
        incomplete = rc != 0 or names_clipped or len(new_paths) > 20
        for path in new_paths[:20]:
            try:
                rc, added, added_clipped = git([*diff_args, "--no-index", "--", "/dev/null", path])
            except subprocess.TimeoutExpired:
                incomplete = True
                break
            if rc == 1 and added:
                add_diff(added)
                clipped |= added_clipped
            else:
                incomplete = True

        stat = "\n".join(stats)
        patch = "\n".join(patches)
        full = "\n\n".join(part for part in (stat, patch) if part)
        if not full and not incomplete:
            return None
        if (
            incomplete or clipped or len(full) > MAX_DIFF_CHARS
            or len(full.splitlines()) > MAX_DIFF_LINES
        ):
            note = "[Diff truncated. Inspect changed_files for the full diff.]"
            stat = stat[:MAX_DIFF_CHARS - len(note) - 2].rstrip()
            return "\n\n".join(part for part in (stat, note) if part)
        return full
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None


class RunManager:
    """Thread-safe manager for live and persisted Codex runs."""

    def __init__(self, data_dir: Path) -> None:
        data_dir = data_dir.resolve()
        self.data_dir = data_dir
        self._brain_dir = codex_run.resolve_antigravity_brain(data_dir)
        self.runs_dir = data_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._runs: dict[str, RunState] = {}
        self._starting_run_ids: set[str] = set()
        self._reload_pending = False
        self._reload_status: dict[str, Any] = {}
        self._reserved_sessions: dict[str, str] = {}
        self._conv_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
        self._local_title_cache: dict[str, tuple[float, str | None]] = {}
        self._conv_refreshing: set[str] = set()
        self._shutting_down = threading.Event()
        self._conversation_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="conversation")
        self._project_id_map: dict[str, str] = {}
        self._summary_cache: dict[str, tuple[str, int, int, dict[str, Any]]] = {}
        self._timeline_usage_cache: OrderedDict[str, TimelineUsage] = OrderedDict()
        self._codex_bin_cache: str | None = None
        # Strict lock order: self._lock -> state.lock -> self._cache_lock (leaf)
        self._lock = threading.RLock()
        self._cache_lock = threading.Lock()
        self._completion = threading.Condition()
        self._completion_generation = 0
        self._update_lock = threading.Lock()
        self._usage_snapshot_thread: threading.Thread | None = None
        self._init_runs_state()

    def start_usage_snapshots(self) -> None:
        interval = _env_int("CODEX_USAGE_SNAPSHOT_INTERVAL_SEC", 1800)
        if interval <= 0:
            return

        def refresh() -> bool:
            try:
                return codex_run.refresh_usage_snapshot(self.data_dir, stop=self._shutting_down)
            except (OSError, ValueError) as exc:
                print(f"Usage snapshot refresh failed: {exc}", file=sys.stderr)
                return False

        def refresh_periodically() -> None:
            delay = 1.0
            if self._shutting_down.wait(delay):
                return
            if codex_run.load_usage_snapshot(self.data_dir, require_current_timezone=True) is None:
                for attempt in range(3):
                    if attempt and self._shutting_down.wait(delay):
                        return
                    if attempt and codex_run.load_usage_snapshot(
                        self.data_dir, require_current_timezone=True,
                    ) is not None:
                        break
                    if refresh():
                        break
            elif not self._shutting_down.wait(min(interval - delay, threading.TIMEOUT_MAX)):
                refresh()

            while not self._shutting_down.wait(min(interval, threading.TIMEOUT_MAX)):
                refresh()

        with self._cache_lock:
            if self._shutting_down.is_set() or self._usage_snapshot_thread is not None:
                return
            self._usage_snapshot_thread = threading.Thread(
                target=refresh_periodically, name="usage-snapshot", daemon=True,
            )
            self._usage_snapshot_thread.start()

    def shutdown(self) -> None:
        with self._cache_lock:
            self._shutting_down.set()
            snapshot_thread = self._usage_snapshot_thread
        if snapshot_thread is not None:
            snapshot_thread.join(timeout=2.0)
        self._conversation_pool.shutdown(wait=True, cancel_futures=True)

    def _get_codex_bin(self) -> str:
        cached = self._codex_bin_cache
        if cached and Path(cached).is_file():
            return cached
        resolved = codex_run.find_codex_bin()
        self._codex_bin_cache = resolved
        return resolved

    def _summary_path(self, run_id: str) -> Path:
        return self.runs_dir / run_id / "summary.json"

    def _load_persisted_summary(self, run_id: str) -> dict[str, Any] | None:
        """Load lightweight run summary (prefers ~1KB summary.json; cached by mtime/size)."""
        try:
            checked = codex_run.run_snapshot_paths(self.data_dir, run_id)
            if checked is None:
                return None
            directory, files = checked
            target = files.get("summary.json") or files.get("state.json")
            if target is None:
                return None
            st = target.stat()
        except (OSError, ValueError):
            return None
        t_str = str(target)
        with self._cache_lock:
            cached = self._summary_cache.get(run_id)
            if cached and cached[0] == t_str and cached[1] == st.st_mtime_ns and cached[2] == st.st_size:
                return dict(cached[3])
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        data.pop("events", None)
        data.pop("seq", None)
        data.setdefault("changed_files", [])
        # Lazily backfill tiny summary.json for legacy runs so future startups skip huge state.json.
        if "summary.json" not in files:
            summary_path = directory / "summary.json"
            try:
                codex_run.atomic_write_json(summary_path, data, indent=None)
                st2 = summary_path.stat()
                t_str, st = str(summary_path), st2
            except OSError:
                pass
        with self._cache_lock:
            self._summary_cache[run_id] = (t_str, st.st_mtime_ns, st.st_size, dict(data))
        return data

    def _init_runs_state(self, keep: int = MAX_PERSISTED_RUNS) -> None:
        """Single-pass startup: reconcile orphaned runs, prune oldest dirs, and seed project map."""
        if not self.runs_dir.is_dir():
            return
        now = time.time()
        try:
            dirs = sorted(
                (p for p in self.runs_dir.iterdir() if p.is_dir()),
                key=lambda p: p.name,
                reverse=True,
            )
        except OSError:
            return

        snapshot = codex_run.load_usage_snapshot(self.data_dir)
        snapshot_disk = snapshot["disk"] if snapshot else {}
        mutable = set(snapshot["mutable_run_ids"]) if snapshot else set()
        for idx, child in enumerate(dirs):
            run_id = child.name
            try:
                checked = codex_run.run_snapshot_paths(self.data_dir, run_id)
            except (OSError, ValueError):
                continue
            if checked is None:
                continue
            summary_path = checked[1].get("summary.json")
            entry = snapshot_disk.get(run_id)
            if (
                entry and run_id not in mutable and entry["name"] == "summary.json"
                and summary_path is not None and codex_run._fingerprint(summary_path) == entry["fingerprint"]
                and ("project_state_fingerprint" not in entry or entry["project_state_fingerprint"]
                     == codex_run._fingerprint(summary_path.with_name("state.json")))
            ):
                summary = dict(entry["summary"])
            else:
                summary = self._load_persisted_summary(run_id)
            if not isinstance(summary, dict):
                if idx >= keep:
                    shutil.rmtree(child, ignore_errors=True)
                continue

            if summary.get("status") == "running":
                source = str(summary.get("source") or "mcp")
                if not codex_run.run_owner_alive(summary):
                    started = summary.get("started_at")
                    elapsed = summary.get("elapsed_sec")
                    if isinstance(started, (int, float)) and isinstance(elapsed, (int, float)):
                        finished = float(started) + max(0.0, float(elapsed))
                        duration = round(max(0.0, float(elapsed)), 2)
                    else:
                        finished = now
                        duration = (
                            round(max(0.0, now - float(started)), 2)
                            if isinstance(started, (int, float))
                            else 0.0
                        )
                    err_msg = (
                        "External CLI process exited unexpectedly."
                        if source == "cli"
                        else "MCP server restarted before this run completed."
                    )
                    summary["status"] = "error"
                    summary["ok"] = False
                    summary["finished_at"] = finished
                    summary["duration_sec"] = duration
                    summary["elapsed_sec"] = duration
                    summary["error"] = err_msg
                    full_state = self._load_persisted_state(run_id)
                    if isinstance(full_state, dict):
                        full_state.update(
                            {
                                "status": "error",
                                "ok": False,
                                "finished_at": finished,
                                "duration_sec": duration,
                                "elapsed_sec": duration,
                                "error": err_msg,
                            }
                        )
                        try:
                            codex_run.atomic_write_json(self._state_path(run_id), full_state, indent=None)
                        except OSError:
                            pass
                    try:
                        codex_run.atomic_write_json(self._summary_path(run_id), summary, indent=None)
                    except OSError:
                        pass
                    with self._cache_lock:
                        self._summary_cache.pop(run_id, None)

            if idx < 40:
                ppath = summary.get("project_path") or summary.get("cwd")
                pid = summary.get("project_id")
                if isinstance(ppath, str) and ppath and isinstance(pid, str) and pid:
                    with self._cache_lock:
                        self._project_id_map.setdefault(ppath, pid)

            if idx >= keep:
                if summary.get("status") == "running" and codex_run.run_owner_alive(summary):
                    continue
                summary.setdefault("run_id", run_id)
                if not codex_run.append_usage_ledger(
                    self.data_dir, self._archive_usage_record(summary),
                ):
                    continue
                shutil.rmtree(child, ignore_errors=True)
                with self._cache_lock:
                    self._summary_cache.pop(run_id, None)

    def _cache_local_title(self, cid: str, title: str | None) -> None:
        ttl = CONVERSATION_CACHE_TTL if title else LOCAL_TITLE_MISS_TTL
        with self._cache_lock:
            self._local_title_cache[cid] = (time.monotonic() + ttl, title)

    def _get_local_title(self, cid: str) -> str | None:
        cid = cid.strip()
        with self._cache_lock:
            cached = self._local_title_cache.get(cid)
            if cached and time.monotonic() < cached[0]:
                return cached[1]
        title = codex_run.read_antigravity_conversation_title(self._brain_dir, cid)
        self._cache_local_title(cid, title)
        return title

    def _get_cached_conversation(
        self, conversation_id: str, *, allow_network: bool = True
    ) -> dict[str, Any] | None:
        if self._shutting_down.is_set() or not _has_conversation_api_env():
            return None
        cid = conversation_id.strip()
        if not cid:
            return None
        with self._cache_lock:
            cached = self._conv_cache.get(cid)
            info = cached[1] if cached else None
            stale = dict(info) if info is not None else None
            if cached and time.monotonic() - cached[0] < CONVERSATION_CACHE_TTL:
                return stale
        if not allow_network:
            self._schedule_conversation_refresh(cid)
            return stale
        info = self._fetch_and_cache_conversation(cid)
        return dict(info) if info is not None else stale

    def _fetch_and_cache_conversation(self, cid: str) -> dict[str, Any] | None:
        if self._shutting_down.is_set():
            return None
        try:
            info = codex_run.fetch_antigravity_conversation(cid)
        except ValueError:
            info = None
        with self._cache_lock:
            self._conv_cache[cid] = (time.monotonic(), info)
        return info

    def _schedule_conversation_refresh(self, conversation_id: str) -> None:
        if self._shutting_down.is_set() or not _has_conversation_api_env():
            return
        cid = conversation_id.strip()
        if not cid:
            return

        def _bg() -> None:
            try:
                self._fetch_and_cache_conversation(cid)
            finally:
                with self._cache_lock:
                    self._conv_refreshing.discard(cid)

        with self._cache_lock:
            if self._shutting_down.is_set() or cid in self._conv_refreshing:
                return
            cached = self._conv_cache.get(cid)
            if cached and time.monotonic() - cached[0] < CONVERSATION_CACHE_TTL:
                return
            self._conv_refreshing.add(cid)
            self._conversation_pool.submit(_bg)

    def _resolve_run_binding_async(
        self,
        state: RunState,
        cwd: Path,
        worktree: dict[str, str] | None,
        *,
        explicit_conv_id: str | None = None,
        explicit_conv_title: str | None = None,
    ) -> None:
        """Resolve conversation title/projectId off the start_codex_task critical path."""
        try:
            binding = self._resolve_run_binding(
                cwd,
                worktree,
                explicit_conv_id=explicit_conv_id,
                explicit_conv_title=explicit_conv_title,
            )
            changed = False
            with state.lock:
                for field_name in ("project_id", "conversation_id", "conversation_title"):
                    val = binding.get(field_name)
                    if val and getattr(state, field_name) != val:
                        setattr(state, field_name, val)
                        changed = True
                if changed:
                    self._persist_state(state)
        except Exception:
            pass

    def _resolve_run_binding(
        self,
        cwd: Path,
        worktree: dict[str, str] | None,
        *,
        explicit_conv_id: str | None = None,
        explicit_conv_title: str | None = None,
    ) -> dict[str, str | None]:
        """Resolve project name/path and calling Antigravity conversation metadata."""
        project_name, project_path = codex_run.resolve_project_identity(cwd, worktree)
        conv_id = explicit_conv_id.strip() if isinstance(explicit_conv_id, str) and explicit_conv_id.strip() else None
        conv_title = (
            explicit_conv_title.strip()
            if isinstance(explicit_conv_title, str) and explicit_conv_title.strip()
            else None
        )
        project_id: str | None = None

        if conv_id:
            info = self._get_cached_conversation(conv_id)
            if info:
                conv_title = conv_title or info.get("conversation_title")
                project_id = info.get("project_id")
        elif _has_conversation_api_env() and not self._shutting_down.is_set():
            convs = codex_run.list_antigravity_conversations(page_size=20)
            running = [c for c in convs if c.get("run_state") == "RUN_STATE_RUNNING"]
            chosen: dict[str, Any] | None = None
            if len(running) == 1:
                chosen = running[0]
            elif len(running) > 1 and project_path:
                with self._cache_lock:
                    known_pid = self._project_id_map.get(project_path)
                if known_pid:
                    matched = [c for c in running if c.get("project_id") == known_pid]
                    if len(matched) == 1:
                        chosen = matched[0]
            if chosen:
                conv_id = chosen.get("conversation_id")
                conv_title = conv_title or chosen.get("conversation_title")
                project_id = chosen.get("project_id")
                if conv_id:
                    with self._cache_lock:
                        self._conv_cache[conv_id] = (time.monotonic(), chosen)

        if conv_id and not conv_title:
            conv_title = self._get_local_title(conv_id)

        if project_path and project_id:
            with self._cache_lock:
                self._project_id_map[project_path] = project_id

        return {
            "project_name": project_name,
            "project_path": project_path,
            "project_id": project_id,
            "conversation_id": conv_id,
            "conversation_title": conv_title,
        }

    def _find_active_run_for_session_locked(self, session_id: str) -> str | None:
        """Return active run_id currently using `session_id`, if any (caller holds self._lock)."""
        reserved_by = self._reserved_sessions.get(session_id)
        if reserved_by:
            return reserved_by
        for run_id, st in self._runs.items():
            with st.lock:
                if st.status == "running" and (
                    st.session_id == session_id or st.resume_session_id == session_id
                ):
                    return run_id
        # Also check active external CLI runs persisted on disk (using tiny summary.json).
        if self.runs_dir.is_dir():
            for child in self.runs_dir.iterdir():
                if not child.is_dir() or child.name in self._runs:
                    continue
                persisted = self._load_persisted_summary(child.name)
                if not isinstance(persisted, dict) or persisted.get("status") != "running":
                    continue
                if persisted.get("session_id") != session_id:
                    continue
                normalized = self._normalize_persisted_state(persisted)
                if normalized.get("status") == "running":
                    return str(normalized.get("run_id") or child.name)
        return None

    def _state_path(self, run_id: str) -> Path:
        return self.runs_dir / run_id / "state.json"

    def _persist_state(self, state: RunState) -> None:
        summary = state.to_summary_dict()
        summary_target = self._summary_path(state.run_id)
        codex_run.atomic_write_json(summary_target, summary, indent=None)
        try:
            st = summary_target.stat()
            with self._cache_lock:
                self._summary_cache[state.run_id] = (
                    str(summary_target),
                    st.st_mtime_ns,
                    st.st_size,
                    dict(summary),
                )
        except OSError:
            pass
        payload = {**summary, "events": state.events, "seq": state.seq}
        target = self._state_path(state.run_id)
        codex_run.atomic_write_json(target, payload, indent=None)

    def _prune_old_runs(self, keep: int = MAX_PERSISTED_RUNS) -> None:
        """Best-effort cleanup of oldest completed run directories beyond `keep`."""
        try:
            if not self.runs_dir.is_dir():
                return
            dirs = sorted(
                (p for p in self.runs_dir.iterdir() if p.is_dir()),
                key=lambda p: p.name,
                reverse=True,
            )
            if len(dirs) <= keep:
                return
            with self._lock:
                active_ids = set(self._runs.keys())
            for child in dirs[keep:]:
                if child.name in active_ids:
                    continue
                persisted = self._load_persisted_summary(child.name)
                if (
                    persisted is not None
                    and persisted.get("status") == "running"
                    and codex_run.run_owner_alive(persisted)
                ):
                    continue
                if persisted is not None:
                    persisted.setdefault("run_id", child.name)
                    if not codex_run.append_usage_ledger(
                        self.data_dir, self._archive_usage_record(persisted),
                    ):
                        continue
                shutil.rmtree(child, ignore_errors=True)
                with self._cache_lock:
                    self._summary_cache.pop(child.name, None)
        except Exception:
            pass

    def _archive_usage_record(self, summary: dict[str, Any]) -> dict[str, Any]:
        record = codex_run.build_usage_record(summary, source=str(summary.get("source") or "mcp"))
        if not codex_run._has_explicit_usage_project(record):
            state = self._load_persisted_state(record["run_id"])
            if state is not None:
                codex_run._merge_usage_project(record, record, codex_run._usage_project_metadata(state, {}))
        return record

    def _load_persisted_state(self, run_id: str) -> dict[str, Any] | None:
        try:
            checked = codex_run.run_snapshot_paths(self.data_dir, run_id)
            path = checked[1].get("state.json") if checked else None
            if path is None:
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError, RecursionError):
            return None

    def start_run(self, params: dict[str, Any]) -> RunState:
        prompt = str(params.get("prompt") or "").strip()
        if not prompt:
            raise ValueError("'prompt' is required.")

        raw_cwd = params.get("cwd")
        if not isinstance(raw_cwd, str):
            raise ValueError("'cwd' must be a working directory path.")
        initial_cwd = codex_run.resolve_directory(raw_cwd, label="Working directory")

        mode = str(params.get("mode") or "write")
        if mode not in ("write", "read-only"):
            raise ValueError("'mode' must be 'write' or 'read-only'.")
        raw_extra_dirs = params.get("add_dir", [])
        if not isinstance(raw_extra_dirs, list) or not all(
            isinstance(path, str) for path in raw_extra_dirs
        ):
            raise ValueError("'add_dir' must be an array of absolute directory paths.")
        if raw_extra_dirs and mode != "write":
            raise ValueError("'add_dir' requires mode='write'.")
        extra_dirs = [
            codex_run.resolve_directory(path, label="add_dir", require_absolute=True)
            for path in raw_extra_dirs
        ]

        requested_config_mode = str(params.get("config_mode") or "isolated")
        if requested_config_mode not in ("isolated", "profile", "inherit"):
            raise ValueError("'config_mode' must be 'isolated', 'profile', or 'inherit'.")

        # Model always comes from config. Only these effort overrides are supported.
        effort = params.get("effort")
        effort_str = effort if isinstance(effort, str) and effort in ALLOWED_EFFORTS else None
        persist = bool(params.get("persist", True))
        resume_sid_str = None
        if "session_id" in params:
            resume_sid_str = codex_run.validate_session_id(params["session_id"], "session_id")
        fork_sid_str = None
        if "fork_from_session_id" in params:
            fork_sid_str = codex_run.validate_session_id(params["fork_from_session_id"], "fork_from_session_id")
        raw_conv_id = params.get("conversation_id")
        explicit_conv_id = (
            str(raw_conv_id).strip()
            if isinstance(raw_conv_id, str) and raw_conv_id.strip()
            else None
        )
        raw_conv_title = params.get("conversation_title")
        explicit_conv_title = (
            str(raw_conv_title).strip()
            if isinstance(raw_conv_title, str) and raw_conv_title.strip()
            else None
        )
        if resume_sid_str and fork_sid_str:
            raise ValueError("Cannot specify both 'session_id' and 'fork_from_session_id'.")
        worktree_arg = params.get("worktree")
        if resume_sid_str and worktree_arg is not None:
            raise ValueError(
                "Cannot create a new 'worktree' when resuming an existing 'session_id'; "
                "pass the existing worktree path as 'cwd' instead."
            )
        timeout = int(params.get("timeout") or 1200)

        run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        reserved_key: str | None = None
        with self._lock:
            if self._reload_pending:
                raise ValueError("MCP reload is pending. Refresh the MCP server connection before starting another worker.")
            if resume_sid_str:
                active_rid = self._find_active_run_for_session_locked(resume_sid_str)
                if active_rid is not None:
                    raise ValueError(
                        f"Session '{resume_sid_str}' is currently in use by active run '{active_rid}'. "
                        "Do not resume the same session_id concurrently across parallel tasks (e.g., "
                        "frontend + backend); omit 'session_id' to start an independent session, or "
                        "fork from a completed read-only warmup session via 'fork_from_session_id'."
                    )
                self._reserved_sessions[resume_sid_str] = run_id
                reserved_key = resume_sid_str
            elif fork_sid_str:
                active_rid = self._find_active_run_for_session_locked(fork_sid_str)
                if active_rid is not None:
                    raise ValueError(
                        f"Cannot fork from session '{fork_sid_str}' while run '{active_rid}' is still "
                        f"running. Wait for it to finish via wait_codex_task(run_id={active_rid!r}) "
                        "before fanning out with 'fork_from_session_id'."
                    )
            self._starting_run_ids.add(run_id)

        worktree_info: dict[str, str] | None = None
        try:
            command = codex_run.codex_command(self._get_codex_bin())
            if fork_sid_str:
                codex_run.require_codex_exec_fork(command, codex_run.build_exec_env())
            run_dir = self.runs_dir / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            log_file = run_dir / "codex.log"
            output_file = run_dir / "output.json"

            effective_config_mode = codex_run.resolve_config_mode(requested_config_mode, no_worker_profile=False)
            codex_home = codex_run.get_codex_home()

            cwd = initial_cwd
            if worktree_arg is not None and not resume_sid_str:
                wt_name = (
                    str(worktree_arg).strip()
                    if isinstance(worktree_arg, str) and str(worktree_arg).strip()
                    else None
                )
                worktree_info = codex_run.create_isolated_worktree(initial_cwd, wt_name, run_id)
                cwd = Path(worktree_info["path"])

            ns = argparse.Namespace(
                model=None,
                effort=effort_str,
                search=False,
                add_dir=extra_dirs,
                persist=persist,
                raw=False,
            )
            cmd = [*command, "exec"]
            sandbox = "read-only" if mode == "read-only" else "workspace-write"
            isolated_meta = codex_run.append_codex_flags(
                cmd,
                ns,
                cwd,
                output_file,
                config_mode=effective_config_mode,
                codex_home=codex_home,
                sandbox=sandbox,
                allow_ephemeral=(resume_sid_str is None and fork_sid_str is None),
                allow_schema=True,
                allow_extra_dirs=True,
                allow_search=False,
                allow_json=True,
                check_git=True,
                resume=resume_sid_str is not None,
            )
            prompt_arg = "-" if os.name == "nt" else prompt
            if resume_sid_str:
                cmd.extend(["resume", resume_sid_str, prompt_arg])
            elif fork_sid_str:
                cmd.extend(["fork", fork_sid_str, prompt_arg])
            else:
                cmd.append(prompt_arg)

            resolved_model = isolated_meta.get("model")
            resolved_effort = (
                effort_str
                or (
                    isolated_meta.get("model_reasoning_effort")
                    if isinstance(isolated_meta.get("model_reasoning_effort"), str)
                    else None
                )
            )

            project_name, project_path = codex_run.resolve_project_identity(
                initial_cwd, worktree_info
            )
            has_api_env = _has_conversation_api_env()
            init_conv_id = explicit_conv_id
            if not init_conv_id and not has_api_env:
                local_match = codex_run.find_recent_antigravity_conversation(
                    self._brain_dir, project_path, initial_cwd
                )
                if local_match:
                    init_conv_id, local_title = local_match
                    self._cache_local_title(init_conv_id, local_title)
            cached_conv = (
                self._get_cached_conversation(init_conv_id, allow_network=False)
                if init_conv_id and has_api_env
                else None
            )
            init_conv_title = explicit_conv_title or (
                cached_conv.get("conversation_title") if cached_conv else None
            )
            if init_conv_id and not init_conv_title:
                init_conv_title = self._get_local_title(init_conv_id)
            init_project_id = cached_conv.get("project_id") if cached_conv else None
            if not init_project_id and project_path:
                with self._cache_lock:
                    init_project_id = self._project_id_map.get(project_path)

            state = RunState(
                run_id=run_id,
                cwd=str(cwd),
                mode=mode,
                config_mode=effective_config_mode,
                model=resolved_model if isinstance(resolved_model, str) else None,
                effort=resolved_effort,
                prompt=prompt,
                persist=persist,
                codex_home=str(codex_home),
                ephemeral="--ephemeral" in cmd,
                resume_session_id=resume_sid_str,
                fork_from_session_id=fork_sid_str,
                worktree=worktree_info,
                project_name=project_name,
                project_path=project_path,
                project_id=init_project_id,
                conversation_id=init_conv_id,
                conversation_title=init_conv_title,
                log_file=str(log_file),
                output_file=str(output_file),
            )
            with self._lock:
                self._starting_run_ids.discard(run_id)
                self._runs[run_id] = state
                if reserved_key and self._reserved_sessions.get(reserved_key) == run_id:
                    self._reserved_sessions.pop(reserved_key, None)
                    reserved_key = None
            with state.lock:
                self._persist_state(state)

            thread = threading.Thread(
                target=self._execute_worker,
                args=(state, cmd, log_file, output_file, timeout),
                kwargs={"codex_argv_prefix": command},
                daemon=True,
            )
            thread.start()

            if has_api_env and not (
                explicit_conv_id and init_conv_title and init_project_id
            ):
                with self._cache_lock:
                    if not self._shutting_down.is_set():
                        self._conversation_pool.submit(
                            self._resolve_run_binding_async,
                            state,
                            initial_cwd,
                            worktree_info,
                            explicit_conv_id=explicit_conv_id,
                            explicit_conv_title=explicit_conv_title,
                        )
        except Exception:
            with self._lock:
                self._starting_run_ids.discard(run_id)
                self._runs.pop(run_id, None)
                if reserved_key and self._reserved_sessions.get(reserved_key) == run_id:
                    self._reserved_sessions.pop(reserved_key, None)
            codex_run.cleanup_isolated_worktree(worktree_info)
            raise

        self._prune_old_runs()
        return state

    def _append_event(self, state: RunState, event_payload: dict[str, Any]) -> None:
        state.seq += 1
        event_payload["seq"] = state.seq
        event_payload.setdefault("ts", round(time.time() - state.started_at, 2))
        state.events.append(event_payload)

    def _signal_run_done(self, state: RunState) -> None:
        state.done_event.set()
        with self._completion:
            self._completion_generation += 1
            self._completion.notify_all()

    def _persist_final_state(self, state: RunState) -> None:
        """Publish final state and retire any preview usage, with state.lock held."""
        self._persist_state(state)
        state.usage_finalized = True
        with self._cache_lock:
            self._timeline_usage_cache.pop(state.run_id, None)
        self._signal_run_done(state)

    def _apply_cancel_marker(self, state: RunState) -> bool:
        # The owner process handles cancellation of its worker and process group.
        if state.status != "running" or not (self.runs_dir / state.run_id / ".cancelled").is_file():
            return False
        state.status = "cancelled"
        state.error = "Cancelled by user."
        self._append_event(state, {"kind": "error", "message": state.error})
        self._signal_run_done(state)
        return True

    def _execute_worker(
        self,
        state: RunState,
        cmd: list[str],
        log_file: Path,
        output_file: Path,
        timeout: int,
        *,
        codex_argv_prefix: list[str] | None = None,
    ) -> None:
        env = codex_run.build_exec_env()
        codex_home = codex_run.usage_codex_home(
            {"codex_home": env.get("CODEX_HOME") or state.codex_home}, codex_run.get_codex_home(),
        )
        stdin_prompt = state.prompt if os.name == "nt" else None
        sandbox = "workspace-write" if state.mode == "write" else "read-only"
        timed_out = False
        log_lines: list[str] = []
        baseline_id = state.resume_session_id or state.fork_from_session_id
        baseline = codex_run.usage_rollouts(codex_home, self.data_dir).baseline(baseline_id, state.started_at) if baseline_id else None

        with state.lock:
            state.codex_home = str(codex_home)
            state.ephemeral = "--ephemeral" in cmd
            state.usage_baseline = baseline
            self._apply_cancel_marker(state)
            if state.status == "cancelled":
                state.finished_at = time.time()
                state.duration_sec = round(state.finished_at - state.started_at, 2)
                state.exit_code = -15
                self._persist_final_state(state)
                return

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE if stdin_prompt is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=state.cwd,
                env=env,
                start_new_session=(os.name != "nt"),
            )
        except Exception as exc:
            with state.lock:
                state.status = "error"
                state.error = f"Failed to launch codex CLI: {exc}"
                state.diagnostic = codex_run.windows_write_diagnostic(str(exc), sandbox=sandbox)
                state.finished_at = time.time()
                state.duration_sec = round(state.finished_at - state.started_at, 2)
                state.exit_code = 1
                self._append_event(state, {"kind": "error", "message": state.error})
                self._persist_final_state(state)
            return

        with state.lock:
            state.process = proc
            self._apply_cancel_marker(state)
            already_cancelled = state.status == "cancelled"

        if already_cancelled:
            codex_run.terminate_process_group(proc)

            def _force_kill_startup() -> None:
                if proc.poll() is None:
                    codex_run.kill_process_group(proc)

            startup_kill_timer = threading.Timer(3.0, _force_kill_startup)
            startup_kill_timer.daemon = True
            startup_kill_timer.start()

        stop_watchdog = threading.Event()
        with state.lock:
            state.last_activity_mono = time.monotonic()
            state.last_activity_at = time.time()

        def _watchdog() -> None:
            nonlocal timed_out
            while not stop_watchdog.is_set():
                with state.lock:
                    cancelled = self._apply_cancel_marker(state)
                    remaining = state.last_activity_mono + timeout - time.monotonic() if timeout > 0 else float("inf")
                if cancelled or remaining <= 0:
                    timed_out = not cancelled
                    codex_run.terminate_process_group(proc)
                    if not stop_watchdog.wait(5.0) and proc.poll() is None:
                        codex_run.kill_process_group(proc)
                    return
                stop_watchdog.wait(min(remaining, 1.0))

        watchdog_thread = threading.Thread(target=_watchdog, daemon=True)
        watchdog_thread.start()

        prompt_writer = (
            codex_run.feed_codex_prompt(proc, stdin_prompt) if stdin_prompt is not None else None
        )
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                log_lines.append(raw_line)
                stripped = raw_line.strip()
                if not stripped:
                    continue

                if stripped.startswith("{"):
                    try:
                        evt = json.loads(stripped)
                    except json.JSONDecodeError:
                        evt = None
                    if isinstance(evt, dict):
                        self._handle_json_event(state, evt)
                        continue

                if codex_run.is_reconnect_error(stripped):
                    with state.lock:
                        state.error = state.error or stripped
                        self._append_event(state, codex_run.reconnect_notice(stripped))
                        self._persist_state(state)
                elif "ERROR" in stripped or "fatal" in stripped.lower() or "warning:" in stripped.lower():
                    with state.lock:
                        self._append_event(state, {"kind": "log", "text": stripped})
                        self._persist_state(state)

            if timed_out and proc.poll() is None:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    codex_run.kill_process_group(proc)
                    proc.wait()
            else:
                proc.wait()
        except Exception as exc:
            with state.lock:
                state.error = str(exc)
                self._append_event(state, {"kind": "error", "message": str(exc)})
        finally:
            stop_watchdog.set()
            if proc.stdout is not None:
                proc.stdout.close()
            watchdog_thread.join(timeout=2.0)
            if prompt_writer is not None:
                prompt_writer.join(timeout=2.0)

        combined_log = "".join(log_lines)
        log_file.write_text(combined_log, encoding="utf-8")
        exit_code = 124 if timed_out else (proc.returncode if proc.returncode is not None else 1)
        diagnostic = codex_run.windows_write_diagnostic(combined_log, sandbox=sandbox)
        parse_error = None
        if exit_code == 2:
            parse_error, diagnostic = codex_run.codex_cli_parse_error(
                combined_log, codex_argv_prefix or cmd[:1], env,
            )

        raw_output = output_file.read_text(encoding="utf-8").strip() if output_file.is_file() else ""
        if not raw_output and state.last_agent_message:
            raw_output = state.last_agent_message.strip()
        parsed_result = safe_parse_handoff(raw_output) if raw_output else None
        fallback = codex_run.parse_telemetry(combined_log)

        with state.lock:
            state.process = None
            state.finished_at = time.time()
            state.duration_sec = round(state.finished_at - state.started_at, 2)
            state.exit_code = exit_code
            state.result = parsed_result
            if diagnostic:
                state.diagnostic = diagnostic
                self._append_event(state, {"kind": "log", "text": diagnostic})
            if isinstance(parsed_result, dict) and isinstance(parsed_result.get("changed_files"), list):
                _record_changed_files(
                    state,
                    [p for p in parsed_result["changed_files"] if isinstance(p, str)],
                )
            if state.model is None and isinstance(fallback.get("model"), str):
                state.model = fallback["model"]
            if state.session_id is None and isinstance(fallback.get("session_id"), str):
                state.session_id = fallback["session_id"]
            self._apply_cancel_marker(state)
            final_status = state.status
            if final_status != "cancelled":
                if timed_out:
                    final_status = "error"
                    if not state.error or codex_run.is_reconnect_error(state.error):
                        state.error = f"Timed out after {timeout}s of inactivity (since last command/event)"
                        self._append_event(state, {"kind": "error", "message": state.error})
                elif state.exit_code == 0:
                    final_status = "done"
                    if codex_run.is_reconnect_error(state.error):
                        state.error = None
                else:
                    final_status = "error"
                    if parse_error:
                        state.error = parse_error
                        self._append_event(state, {"kind": "error", "message": parse_error})
                    elif not state.error or codex_run.is_reconnect_error(state.error):
                        state.error = f"codex exited with code {state.exit_code}"
            snapshot = {
                **state.to_summary_dict(), "status": final_status,
                "usage_cumulative_total": fallback.get("tokens_used"),
            }
        usage = codex_run.run_usage_updates(snapshot, self.data_dir)
        with state.lock:
            self._apply_cancel_marker(state)
            if state.status != "cancelled":
                state.status = final_status
            state.usage_result = usage
            self._persist_final_state(state)
            final_summary = state.to_summary_dict()
        codex_run.append_usage_ledger(
            self.data_dir,
            codex_run.build_usage_record(final_summary, source="mcp"),
        )

    def _handle_json_event(self, state: RunState, evt: dict[str, Any]) -> None:
        etype = evt.get("type")
        with state.lock:
            observed_usage = state.usage_stream.observe(evt)
            if etype in codex_run.PROGRESS_EVENTS or observed_usage:
                state.last_activity_mono = time.monotonic()
                state.last_activity_at = time.time()
            if (etype in codex_run.PROGRESS_EVENTS or observed_usage) and codex_run.is_reconnect_error(state.error):
                state.error = None
            if etype == "thread.started":
                tid = evt.get("thread_id")
                if isinstance(tid, str) and tid:
                    state.session_id = tid
                    self._append_event(state, {"kind": "session", "session_id": tid})
            elif etype in ("item.started", "item.completed"):
                item = evt.get("item") or {}
                item_id = str(item.get("id") or "")
                itype = str(item.get("type") or "")
                if itype == "command_execution":
                    raw_cmd = str(item.get("command") or "")
                    status = str(item.get("status") or ("in_progress" if etype == "item.started" else ""))
                    if item_id:
                        if etype == "item.started" and status == "in_progress":
                            # The event's run-relative wall timestamp serves persisted readers.
                            state.active_commands.setdefault(
                                item_id, ActiveCommand(state.last_activity_mono, _safe_command_hint(raw_cmd)),
                            )
                        else:
                            state.active_commands.pop(item_id, None)
                    self._append_event(
                        state,
                        {
                            "kind": "command",
                            "item_id": item_id,
                            "command": raw_cmd,
                            "display_command": strip_shell_wrapper(raw_cmd),
                            "status": status,
                            "exit_code": item.get("exit_code"),
                            "output": str(item.get("aggregated_output") or "")[:12000],
                        },
                    )
                elif itype == "file_change":
                    changes = item.get("changes") or []
                    norm_changes = [
                        {
                            "path": str(c.get("path") or ""),
                            "kind": str(c.get("kind") or "modify"),
                        }
                        for c in changes
                        if isinstance(c, dict)
                    ]
                    _record_changed_files(state, [nc["path"] for nc in norm_changes])
                    self._append_event(
                        state,
                        {
                            "kind": "file_change",
                            "item_id": item_id,
                            "status": str(item.get("status") or ""),
                            "changes": norm_changes,
                        },
                    )
                elif itype == "agent_message" and etype == "item.completed":
                    text = str(item.get("text") or "")
                    state.last_agent_message = text
                    if text.strip() and not is_structured_handoff_text(text):
                        self._append_event(
                            state,
                            {
                                "kind": "commentary",
                                "item_id": item_id,
                                "text": text.strip(),
                            },
                        )
            elif etype == "turn.completed":
                self._append_event(state, {"kind": "turn_done"})
            elif etype in ("error", "turn.failed"):
                err_obj = evt.get("error")
                msg = (
                    evt.get("message")
                    or (err_obj.get("message") if isinstance(err_obj, dict) else None)
                    or json.dumps(evt, ensure_ascii=False)
                )
                if not codex_run.is_reconnect_error(msg) or not state.error:
                    state.error = str(msg)
                self._append_event(state, codex_run.reconnect_notice(str(msg)))
            self._persist_state(state)

    def _enrich_run_binding(
        self, data: dict[str, Any], *, allow_network: bool = False
    ) -> dict[str, Any]:
        """Backfill project_name/project_path and refresh conversation_title (non-blocking by default)."""
        if not data.get("project_name") or not data.get("project_path"):
            pname, ppath = codex_run.resolve_project_identity(
                data.get("cwd"),
                data.get("worktree") if isinstance(data.get("worktree"), dict) else None,
                allow_git=False,
            )
            if pname and not data.get("project_name"):
                data["project_name"] = pname
            if ppath and not data.get("project_path"):
                data["project_path"] = ppath
        cid = data.get("conversation_id")
        if isinstance(cid, str) and cid.strip():
            info = self._get_cached_conversation(cid, allow_network=allow_network)
            if info:
                if info.get("conversation_title"):
                    data["conversation_title"] = info["conversation_title"]
                if info.get("project_id") and not data.get("project_id"):
                    data["project_id"] = info["project_id"]
            if not data.get("conversation_title"):
                title = self._get_local_title(cid)
                if title:
                    data["conversation_title"] = title
        return data

    def _normalize_persisted_state(self, data: dict[str, Any]) -> dict[str, Any]:
        """Normalize external/persisted state snapshots and detect dead external/orphaned processes."""
        if data.get("status") == "done" and codex_run.is_reconnect_error(data.get("error")):
            data["error"] = None
        if data.get("status") == "running":
            if codex_run.run_owner_alive(data):
                started_at = data.get("started_at")
                if isinstance(started_at, (int, float)):
                    data["elapsed_sec"] = round(max(0.0, time.time() - float(started_at)), 2)
            else:
                data["status"] = "error"
                data["ok"] = False
                source = str(data.get("source") or "mcp")
                data["error"] = (
                    "External CLI process exited unexpectedly."
                    if source == "cli"
                    else "MCP server restarted before this run completed."
                )
        return self._enrich_run_binding(data)

    def _timeline_usage(self, summary: dict[str, Any], usage_finalized: bool) -> dict[str, Any]:
        run_id = summary["run_id"]
        status = summary["status"]
        running = status == "running"
        key = (status,) if running else (
            status, summary.get("finished_at"), usage_finalized,
            summary.get("usage_accounting"), summary.get("usage_accounting_version"),
        )
        with self._cache_lock:
            entry = self._timeline_usage_cache.get(run_id)
            if entry is None or entry.key != key or time.monotonic() >= entry.expires_at:
                refresh = True
                entry = TimelineUsage(key)
                self._timeline_usage_cache[run_id] = entry
            else:
                refresh = False
            self._timeline_usage_cache.move_to_end(run_id)
            if len(self._timeline_usage_cache) > MAX_PERSISTED_RUNS:
                for old_key, old_entry in self._timeline_usage_cache.items():
                    if old_entry.value.done() and old_key != run_id:
                        del self._timeline_usage_cache[old_key]
                        break

        # Multiple views share a refresh. Neither the cache lock nor any run lock
        # is held while reconciling or waiting for the result.
        if not refresh:
            return entry.value.result()
        try:
            updates = codex_run.run_usage_updates(summary, self.data_dir)
            value = {
                name: updates.get(name, summary.get(name))
                for name in ("tokens_used", "usage") if name in updates or name in summary
            }
        except BaseException as exc:
            with self._cache_lock:
                if self._timeline_usage_cache.get(run_id) is entry:
                    del self._timeline_usage_cache[run_id]
            entry.value.set_exception(exc)
            raise
        interval = LIVE_USAGE_REFRESH_INTERVAL_SEC if running else TERMINAL_USAGE_REFRESH_INTERVAL_SEC
        with self._cache_lock:
            entry.value.set_result(value)
            entry.expires_at = time.monotonic() + interval
        return value

    def _with_current_usage(
        self, summary: dict[str, Any], *, timeline: bool = False, usage_finalized: bool = True,
    ) -> dict[str, Any]:
        status = summary.get("status")
        if status in ("running", "error", "cancelled"):
            if timeline and (status == "running" or usage_finalized):
                usage = self._timeline_usage(summary, usage_finalized)
            else:
                usage = codex_run.run_usage_updates(summary, self.data_dir)
            for key in ("tokens_used", "usage"):
                if key in usage:
                    summary[key] = usage[key]
        if timeline and "usage" in summary:
            summary["usage"] = deepcopy(summary["usage"])
        return self._without_usage_details(summary)

    @staticmethod
    def _without_usage_details(summary: dict[str, Any]) -> dict[str, Any]:
        for key in (
            "usage_baseline", "usage_cumulative", "usage_responses", "usage_steps",
            "usage_stream_responses", "usage_stream_snapshots", "usage_turn_ids",
        ):
            summary.pop(key, None)
        return summary

    def _external_wait_snapshot(self, snapshot: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        summary = dict(snapshot)
        summary.pop("wait_reason", None)
        seq = _event_sequence(summary)
        summary.pop("seq", None)
        events = summary.pop("events", None)
        if not isinstance(events, list):
            events = []
        summary.setdefault("changed_files", [])
        if summary["status"] != "running":
            if summary["status"] == "done" and codex_run.is_reconnect_error(summary.get("error")):
                summary["error"] = None
            return summary, {}

        now = time.time()
        started = summary.get("started_at")
        if isinstance(started, (int, float)):
            summary["elapsed_sec"] = round(max(0.0, now - started), 2)
        activity = summary.get("last_activity_at")
        if not isinstance(activity, (int, float)):
            try:
                activity = self._state_path(summary["run_id"]).stat().st_mtime
            except OSError:
                activity = None
        command_elapsed, hint = _persisted_command_progress(summary, events)
        return summary, {
            "seq": seq, "event": events[-1] if events and isinstance(events[-1], dict) else None,
            "idle": now - activity if activity is not None else None,
            "command_elapsed": command_elapsed, "command_hint": hint,
        }

    @staticmethod
    def _live_wait_snapshot(state: RunState, now: float) -> tuple[dict[str, Any], dict[str, Any]]:
        summary = state.to_summary_dict(include_usage_details=state.status != "running")
        if state.status != "running":
            return summary, {}
        active = state.active_commands
        command = active[next(reversed(active))] if active else None
        return summary, {
            "seq": state.seq, "event": state.events[-1] if state.events else None,
            "idle": now - state.last_activity_mono,
            "command_elapsed": now - command.started_mono if command else None,
            "command_hint": command.hint if command else None,
        }

    @staticmethod
    def _wait_progress(
        summary: dict[str, Any], budget: WaitBudget, start_seq: int, now: float, *,
        seq: int, event: dict[str, Any] | None, idle: float | None,
        command_elapsed: float | None, command_hint: str | None,
    ) -> dict[str, Any]:
        suggested = max(15, int((summary.get("elapsed_sec") or 0) / 2))
        if idle is not None and idle < 30:
            suggested = max(suggested, budget.effective)
        elif idle is not None and idle >= 60:
            suggested = min(suggested, 30)
        return {
            "elapsed_sec": summary.get("elapsed_sec"), "waited_sec": round(now - budget.started, 2),
            "default_timeout_sec": budget.default, "max_timeout_sec": budget.maximum,
            "latest_seq": seq, "event_count": seq,
            "idle_sec": round(max(0.0, idle), 2) if idle is not None else None,
            "last_event_summary": _last_event_summary(event),
            "suggested_next_wait_sec": min(budget.maximum, max(budget.default, suggested)),
            "delta_events": max(0, seq - start_seq),
            "command_elapsed_sec": round(max(0.0, command_elapsed), 2) if command_elapsed is not None else None,
            "active_command_hint": command_hint,
        }

    def wait_run(
        self, run_id: str, timeout: int | None = None, *,
        on_progress: Callable[[float, int], None] | None = None,
    ) -> dict[str, Any]:
        codex_run.validate_run_id(run_id)
        budget = WaitBudget(timeout, on_progress)
        with self._lock:
            state = self._runs.get(run_id)
        if state is None:
            reader = codex_run.RunWaitReader(self.data_dir, with_events=True)
            persisted = reader.read(run_id, budget.started)
            start_seq = _event_sequence(persisted)
            while True:
                now = time.monotonic()
                if persisted["status"] != "running" or now >= budget.deadline:
                    break
                time.sleep(min(reader.poll_delay(0.5), budget.wait_slice(now)))
                persisted = reader.read(run_id, time.monotonic())
            summary, progress = self._external_wait_snapshot(persisted)
            summary = self._enrich_run_binding(summary)
        else:
            with state.lock:
                start_seq = state.seq
            while True:
                with state.lock:
                    now = time.monotonic()
                    if state.status != "running" or now >= budget.deadline:
                        summary, progress = self._live_wait_snapshot(state, now)
                        break
                state.done_event.wait(timeout=budget.wait_slice(now))

        summary.update(budget.limits())
        if summary["status"] != "running":
            return self._with_current_usage(summary)

        summary.update(wait_timed_out=True, hint=WAIT_RETRY_HINT)
        summary.update(self._wait_progress(summary, budget, start_seq, time.monotonic(), **progress))
        return self._without_usage_details(summary)

    def wait_runs(
        self, run_ids: list[str], wait_mode: str = "any", timeout: int | None = None, *,
        on_progress: Callable[[float, int], None] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(run_ids, list) or len(run_ids) > 20:
            raise ValueError("'run_ids' must be an array of 1 to 20 run IDs.")
        run_ids = codex_run.validate_run_ids(run_ids)
        if wait_mode not in ("any", "all"):
            raise ValueError("'wait_mode' must be 'any' or 'all'.")
        budget = WaitBudget(timeout, on_progress)
        with self._lock:
            live = {run_id: self._runs[run_id] for run_id in run_ids if run_id in self._runs}
        start_seqs = {}
        for run_id, state in live.items():
            with state.lock:
                start_seqs[run_id] = state.seq

        reader = codex_run.RunWaitReader(self.data_dir, with_events=True)
        external = [run_id for run_id in run_ids if run_id not in live]
        external_snapshots = {}
        next_poll = budget.started
        while True:
            with self._completion:
                generation = self._completion_generation
            now = time.monotonic()
            if external and (now >= next_poll or now >= budget.deadline):
                for run_id in external:
                    snapshot = reader.read(run_id, now)
                    external_snapshots[run_id] = snapshot
                    start_seqs.setdefault(run_id, _event_sequence(snapshot))
                external = [run_id for run_id in external if external_snapshots[run_id]["status"] == "running"]
                next_poll = now + reader.poll_delay(0.5)

            snapshots = {}
            completed, running = [], []
            for run_id in run_ids:
                if run_id in live:
                    state = live[run_id]
                    with state.lock:
                        snapshots[run_id] = self._live_wait_snapshot(state, now)
                    status = snapshots[run_id][0]["status"]
                else:
                    status = external_snapshots[run_id]["status"]
                (running if status == "running" else completed).append(run_id)

            met = bool(completed) if wait_mode == "any" else not running
            if met or now >= budget.deadline:
                break
            duration = budget.wait_slice(now)
            if external:
                duration = min(duration, max(0.0, next_poll - time.monotonic()))
            # Never hold the condition while acquiring a state lock. The generation
            # also covers completions between the snapshot and entering wait_for.
            with self._completion:
                self._completion.wait_for(lambda: self._completion_generation != generation, timeout=duration)

        runs = {}
        for run_id in run_ids:
            if run_id not in live:
                snapshots[run_id] = self._external_wait_snapshot(external_snapshots[run_id])
            summary, progress = snapshots[run_id]
            if summary["status"] == "running":
                telemetry = self._wait_progress(summary, budget, start_seqs[run_id], now, **progress)
                for key in ("waited_sec", "default_timeout_sec", "max_timeout_sec"):
                    telemetry.pop(key)
                runs[run_id] = {"run_id": run_id, "status": "running", **telemetry}
            else:
                runs[run_id] = _handoff_fields(summary)
        return {
            "wait_mode": wait_mode, "completed_run_ids": completed, "running_run_ids": running,
            "wait_timed_out": not met, **budget.limits(), "waited_sec": round(now - budget.started, 2),
            "default_timeout_sec": budget.default, "max_timeout_sec": budget.maximum, "runs": runs,
        }

    def get_run_events(self, run_id: str, since_seq: int = 0) -> dict[str, Any]:
        with self._lock:
            state = self._runs.get(run_id)
        if state is not None:
            with state.lock:
                summary = state.to_summary_dict()
                events = [ev for ev in state.events if int(ev.get("seq", 0)) > since_seq]
                latest_seq = state.seq
                usage_finalized = state.usage_finalized
            summary["events"] = events
            summary["latest_seq"] = latest_seq
            return self._with_current_usage(summary, timeline=True, usage_finalized=usage_finalized)

        persisted = self._load_persisted_state(run_id)
        if persisted is None:
            raise ValueError(f"Unknown run_id: {run_id}")
        persisted = self._normalize_persisted_state(persisted)
        all_events = persisted.pop("events", [])
        latest_seq = int(persisted.pop("seq", len(all_events)))
        persisted["events"] = [ev for ev in all_events if int(ev.get("seq", 0)) > since_seq]
        persisted["latest_seq"] = latest_seq
        return self._with_current_usage(persisted, timeline=True)

    def list_runs(self, limit: int = 25) -> list[dict[str, Any]]:
        seen: dict[str, dict[str, Any]] = {}
        with self._lock:
            active_states = list(self._runs.values())
        for state in active_states:
            with state.lock:
                summary = state.to_summary_dict(include_usage_details=False)
                summary["tokens_used"] = state.usage_result.get("tokens_used")
            seen[state.run_id] = self._enrich_run_binding(summary)

        if self.runs_dir.is_dir():
            for child in sorted(self.runs_dir.iterdir(), reverse=True):
                if child.name in seen or not child.is_dir():
                    continue
                persisted = self._load_persisted_summary(child.name)
                if persisted is not None:
                    persisted = self._normalize_persisted_state(persisted)
                    seen[child.name] = persisted
                if len(seen) >= limit * 2:
                    break

        items = sorted(seen.values(), key=lambda r: float(r.get("started_at") or 0), reverse=True)
        runs = []
        size = 2
        for data in items[:limit]:
            item = _to_run_list_item(data)
            item_size = _json_size(item) + 2
            if size + item_size <= MAX_RUN_LIST_BYTES:
                runs.append(item)
                size += item_size
        return runs

    def get_usage_stats(
        self, period: str = "all", model: str | None = None, *,
        project: str | None = None, mode: str = "full",
    ) -> dict[str, Any]:
        if mode == "snapshot":
            return codex_run.collect_usage_stats(
                self.data_dir, period=period, model_filter=model, project_filter=project, mode=mode,
            )
        live_records: list[dict[str, Any]] = []
        with self._lock:
            active_states = list(self._runs.values())
        for state in active_states:
            with state.lock:
                live_records.append(state.to_summary_dict())
        return codex_run.collect_usage_stats(
            self.data_dir,
            period=period,
            model_filter=model,
            project_filter=project,
            live_records=live_records,
            mode=mode,
        )

    def check_update(self, force: bool = False) -> dict[str, Any]:
        install_base, data_dir = PLUGIN_ROOT, self.data_dir
        if PLUGIN_ROOT.name == codex_run.LEGACY_PLUGIN_NAME and not PLUGIN_ROOT.exists():
            migrated = PLUGIN_ROOT.with_name(codex_run.PLUGIN_NAME)
            if (migrated / "install_meta.json").is_file():
                install_base = migrated
                if data_dir == codex_run.get_default_plugin_data_dir(codex_run.LEGACY_PLUGIN_NAME).resolve():
                    data_dir = codex_run.get_default_plugin_data_dir().resolve()
        info = codex_run.check_github_update(data_dir, force=force, install_base_dir=install_base)
        with self._lock:
            return {**info, **self._reload_status}

    def _reload_blocker_locked(self) -> tuple[list[str], str | None]:
        active = set(self._starting_run_ids)
        for run_id, state in self._runs.items():
            with state.lock:
                if state.status == "running":
                    active.add(run_id)
        try:
            active.update(codex_run.find_active_runs(self.data_dir))
        except OSError as exc:
            return sorted(active), f"MCP reload deferred: could not check runs ({exc})."
        if active:
            run_ids = sorted(active)
            return run_ids, (
                f"MCP reload deferred; active or unresolved runs: {', '.join(run_ids)}. "
                "Refresh the MCP server after they finish or their state is resolved."
            )
        return [], None

    def _set_reload_status_locked(
        self, *, pending: bool = False, deferred: bool = False,
        active: list[str] | None = None, message: str | None = None,
    ) -> dict[str, Any]:
        self._reload_pending = pending
        self._reload_status = {
            "auto_reloading": pending, "reload_deferred": deferred,
            "active_run_ids": active or [],
        }
        if message:
            self._reload_status["reload_message"] = message
        return self._reload_status

    def apply_update(self, *, force_reload: bool = False, skip_reload: bool = False) -> dict[str, Any]:
        if not self._update_lock.acquire(blocking=False):
            return {"ok": False, "error": "An update is already in progress."}
        cutover_pending = False
        try:
            with self._lock:
                if self._reload_pending:
                    return {"ok": False, "error": "An MCP reload is already pending."}
                if PLUGIN_ROOT.name == codex_run.LEGACY_PLUGIN_NAME:
                    if not force_reload:
                        active, blocker = self._reload_blocker_locked()
                        if blocker:
                            status = self._set_reload_status_locked(deferred=True, active=active, message=blocker)
                            return {"ok": False, "error": blocker, **status}
                    # Unlike an in-place reinstall, cutover changes the active plugin registration.
                    self._reload_pending = cutover_pending = True
            result = codex_run.apply_local_update(
                self.data_dir, install_base_dir=PLUGIN_ROOT, skip_reload=True, force_reload=force_reload,
            )
            if not result.get("ok"):
                if result.get("reload_deferred"):
                    with self._lock:
                        self._set_reload_status_locked(deferred=True, message=result.get("reload_message"))
                        cutover_pending = False
                return result

            csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
            ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip() or "localhost:5387"
            with self._lock:
                if skip_reload or not csrf:
                    status = self._set_reload_status_locked(
                        message=f"Refresh '{MCP_SERVER_NAME}' manually to load the new version.",
                    )
                else:
                    active, blocker = ([], None) if force_reload else self._reload_blocker_locked()
                    status = self._set_reload_status_locked(
                        pending=not blocker, deferred=bool(blocker), active=active, message=blocker,
                    )
                cutover_pending = False

            if status["auto_reloading"]:
                def delayed_reload() -> None:
                    active: list[str] = []
                    blocker = None
                    failure = None
                    try:
                        with self._lock:
                            active, blocker = ([], None) if force_reload else self._reload_blocker_locked()
                        if blocker:
                            return
                        url = f"http://{ls_addr}/exa.language_server_pb.LanguageServerService/RefreshMcpServers"
                        req = urllib.request.Request(
                            url,
                            data=json.dumps({"serverName": MCP_SERVER_NAME}).encode("utf-8"),
                            headers={"Content-Type": "application/json", "x-codeium-csrf-token": csrf},
                            method="POST",
                        )
                        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                        with opener.open(req, timeout=5):
                            pass
                    except (OSError, ValueError) as exc:
                        failure = f"MCP reload failed: {exc}"
                    finally:
                        with self._lock:
                            self._set_reload_status_locked(
                                deferred=bool(blocker), active=active, message=blocker or failure,
                            )

                timer = threading.Timer(0.8, delayed_reload)
                timer.daemon = False
                try:
                    timer.start()
                except RuntimeError as exc:
                    with self._lock:
                        self._set_reload_status_locked(message=f"Could not schedule MCP reload: {exc}")
                with self._lock:
                    status = self._reload_status
            result.update(status)
            if status.get("reload_message"):
                result["message"] = f"{result.get('message', '')} {status['reload_message']}".strip()
            return result
        finally:
            if cutover_pending:
                with self._lock:
                    self._reload_pending = False
            self._update_lock.release()

    def cancel_run(self, run_id: str) -> dict[str, Any]:
        with self._lock:
            state = self._runs.get(run_id)
        if state is None:
            persisted = self._load_persisted_state(run_id)
            if persisted is None:
                raise ValueError(f"Unknown run_id: {run_id}")
            if persisted.get("status") == "running":
                cancel_marker = self.runs_dir / run_id / ".cancelled"
                cancel_marker.parent.mkdir(parents=True, exist_ok=True)
                cancel_marker.touch(exist_ok=True)

                pid = persisted.get("pid") if persisted.get("source") == "cli" else None
                if type(pid) is int and pid != os.getpid() and codex_run.is_pid_alive(pid):
                    codex_run.terminate_pid(pid, force=False)

                    def _force_kill_ext(target_pid: int = pid) -> None:
                        if codex_run.is_pid_alive(target_pid):
                            codex_run.terminate_pid(target_pid, force=True)

                    kill_timer = threading.Timer(3.0, _force_kill_ext)
                    kill_timer.daemon = True
                    kill_timer.start()

                persisted["status"] = "cancelled"
                persisted["ok"] = False
                persisted["error"] = "Cancelled by user."
                events = persisted.get("events")
                if isinstance(events, list):
                    next_seq = int(persisted.get("seq") or len(events)) + 1
                    events.append({"kind": "error", "message": "Cancelled by user.", "seq": next_seq})
                    persisted["seq"] = next_seq
                target = self._state_path(run_id)
                codex_run.atomic_write_json(target, persisted, indent=None)
            persisted.pop("events", None)
            persisted.pop("seq", None)
            persisted.setdefault("changed_files", [])
            return persisted

        with state.lock:
            if state.status != "running":
                return state.to_summary_dict()
            proc = state.process
            state.status = "cancelled"
            state.error = "Cancelled by user."
            self._append_event(state, {"kind": "error", "message": "Cancelled by user."})
            self._signal_run_done(state)
            self._persist_state(state)
            summary = state.to_summary_dict()

        if proc is not None:
            codex_run.terminate_process_group(proc)

            def _force_kill_inmem() -> None:
                if proc.poll() is None:
                    codex_run.kill_process_group(proc)

            kill_timer = threading.Timer(3.0, _force_kill_inmem)
            kill_timer.daemon = True
            kill_timer.start()
        return summary


TOOLS_DEF: list[dict[str, Any]] = [
    {
        "name": "start_codex_task",
        "title": "Run agy-codex-worker",
        "description": (
            "Start a bounded OpenAI Codex CLI task in the background with whitelist config "
            "isolation and render a live Codex-style process timeline inline. Returns a run_id "
            "immediately; follow up with wait_codex_task(run_id) to get the final result."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["prompt", "cwd"],
            "properties": {
                "prompt": {"type": "string", "description": "Bounded task prompt for Codex."},
                "cwd": {"type": "string", "description": "Absolute working directory path."},
                "mode": {
                    "type": "string",
                    "enum": ["write", "read-only"],
                    "default": "write",
                    "description": "Sandbox policy: workspace-write or read-only.",
                },
                "add_dir": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Additional absolute writable directories for write tasks.",
                },
                "config_mode": {
                    "type": "string",
                    "enum": ["isolated", "profile", "inherit"],
                    "default": "isolated",
                    "description": "Config isolation mode (default: isolated whitelist).",
                },
                "model": {
                    "type": "string",
                    "description": "Ignored server-side; model is read dynamically from ~/.codex/config.toml (or worker.config.toml).",
                },
                "effort": {
                    "type": "string",
                    "enum": list(ALLOWED_EFFORTS),
                    "description": "Optional reasoning effort override. Omit to use the configured default.",
                },
                "worktree": {
                    "type": "string",
                    "description": "Optional Git worktree name to isolate changes on a new branch.",
                },
                "persist": {
                    "type": "boolean",
                    "default": True,
                    "description": "Persist Codex session on disk for later resume and cross-call prompt cache reuse (default: true).",
                },
                "session_id": {
                    "type": "string",
                    "description": (
                        "Existing session_id to resume sequentially in place ONLY for follow-up turns "
                        "on the SAME task/module (mutually exclusive with fork_from_session_id and "
                        "worktree). NEVER pass the same session_id to two different/parallel tasks "
                        "(e.g., frontend + backend); omit both session_id and fork_from_session_id "
                        "for independent tasks."
                    ),
                },
                "fork_from_session_id": {
                    "type": "string",
                    "description": (
                        "Completed, persisted read-only audit or warmup session_id to fork into a new "
                        "independent session (mutually exclusive with session_id). Use when a write "
                        "implementation (single or parallel) benefits from substantial codebase context "
                        "already loaded; for loosely coupled tasks, omit both to start clean sessions."
                    ),
                },
                "timeout": {
                    "type": "integer",
                    "default": 1200,
                    "description": "Inactivity timeout in seconds counted from the latest command/event start (default: 1200).",
                },
                "conversation_id": {
                    "type": "string",
                    "description": (
                        "Calling Antigravity conversation ID (pass your Conversation ID from "
                        "<user_information>) so the agy-codex-worker panel binds this task to its "
                        "originating project and conversation."
                    ),
                },
                "conversation_title": {
                    "type": "string",
                    "description": "Optional display title for the calling conversation (auto-resolved via ConversationService when omitted).",
                },
            },
        },
        "_meta": {"ui": {"resourceUri": APP_URI}},
    },
    {
        "name": "wait_codex_task",
        "title": "Wait for agy-codex-worker",
        "description": (
            "Wait for a Codex worker handoff. " + WAIT_RETRY_HINT
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "run_id": {"type": "string", "description": "One run ID. Provide exactly one of run_id or run_ids."},
                "run_ids": {
                    "type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 20,
                    "uniqueItems": True, "description": "Batch of run IDs. Do not also pass run_id.",
                },
                "wait_mode": {
                    "type": "string", "enum": ["any", "all"], "default": "any",
                    "description": "For a batch, return after any run or all runs reach a terminal state.",
                },
                "timeout": {
                    "type": ["integer", "null"],
                    "default": WAIT_DEFAULT_TIMEOUT,
                    "minimum": 1,
                    "description": "Positive integer seconds, or null for the default. Requests below the default "
                    "or above the maximum are clamped.",
                },
            },
        },
    },
    {
        "name": "open_codex_panel",
        "title": "agy-codex-worker",
        "description": (
            "Open the agy-codex-worker live monitor and run history viewer in the side pane or "
            "full-page view."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "Optional run_id to focus initially.",
                },
                "conversation_id": {
                    "type": "string",
                    "description": "Optional Antigravity conversation_id to focus its latest run and enable quick filtering.",
                },
            },
        },
        "_meta": {
            "ui": {"resourceUri": APP_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "agy-codex-worker"},
                    {"type": "global", "title": "agy-codex-worker"},
                ]
            },
        },
    },
    {
        "name": "get_codex_usage",
        "title": "Get Codex Usage Stats",
        "description": (
            "Get aggregated Codex token usage statistics (total, today, per-project, per-model, and "
            "daily breakdown of input, cached, output, reasoning tokens, and cache hit rate)."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "period": {
                    "type": ["string", "null"],
                    "enum": ["all", "today", "7d", "30d", None],
                    "default": "all",
                    "description": "Aggregation time window (default: all).",
                },
                "model": {
                    "type": ["string", "null"],
                    "description": "Optional model name filter.",
                },
                "project": {
                    "type": ["string", "null"],
                    "description": "Optional project path key, unique project name, or 'unknown'.",
                },
                "mode": {
                    "type": ["string", "null"],
                    "enum": ["full", "snapshot", None],
                    "default": "full",
                    "description": "Read current usage (full) or a cached checkpoint without scanning (snapshot).",
                },
            },
        },
    },
    {
        "name": "check_codex_update",
        "title": "Check agy-codex-worker Update",
        "description": (
            "Check GitHub (or git remote fallback) for newer commits of agy-codex-worker, "
            "using a 6-hour cache unless force=true."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "force": {
                    "type": "boolean",
                    "default": False,
                    "description": "Bypass the 6-hour cache and query GitHub directly.",
                },
            },
        },
    },
    {
        "name": "apply_codex_update",
        "title": "Update agy-codex-worker",
        "description": (
            "App-only tool: update and reinstall agy-codex-worker (fast-forward pull from the local "
            "Git repo when writable, or download the latest GitHub archive automatically)."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "force_reload": {"type": "boolean", "default": False,
                                 "description": "Reload even if workers are active."},
                "skip_reload": {"type": "boolean", "default": False,
                                "description": "Install files without reloading; overrides force_reload."},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "get_run_events",
        "title": "Get Run Events",
        "description": "App-only tool: fetch incremental process timeline events for a Codex run.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["run_id"],
            "properties": {
                "run_id": {"type": "string"},
                "since_seq": {"type": "integer", "default": 0},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "list_runs",
        "title": "List Codex Runs",
        "description": "App-only tool: list recent and active Codex runs.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "limit": {"type": "integer", "default": 25},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "cancel_run",
        "title": "Cancel Codex Run",
        "description": "App-only tool: terminate an active Codex run.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["run_id"],
            "properties": {
                "run_id": {"type": "string"},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
]


class McpServer:
    """Minimal JSON-RPC 2.0 stdio MCP server."""

    def __init__(self, manager: RunManager) -> None:
        self.manager = manager
        self._write_lock = threading.Lock()

    def write_message(self, message: dict[str, Any]) -> None:
        line = json.dumps(message, ensure_ascii=False) + "\n"
        with self._write_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method = req.get("method")
        req_id = req.get("id")
        params = req.get("params") or {}

        if req_id is None:
            # JSON-RPC notification (e.g. notifications/initialized, notifications/cancelled)
            return None

        try:
            if method == "initialize":
                proto = str(params.get("protocolVersion") or "2025-03-26")
                result = {
                    "protocolVersion": proto,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {"name": "agy-codex-worker", "version": "0.2.0"},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                default, maximum = _wait_limits()
                tools = []
                for definition in TOOLS_DEF:
                    if definition["name"] != "wait_codex_task":
                        tools.append(definition)
                        continue
                    tool = deepcopy(definition)
                    timeout = tool["inputSchema"]["properties"]["timeout"]
                    timeout.update(
                        default=default,
                        description=f"Positive integer seconds, or null for the {default}s default. "
                        f"Requests below {default}s or above {maximum}s are clamped. The response includes "
                        "requested_timeout_sec and effective_timeout_sec.",
                    )
                    tool["description"] = (
                        "Wait for worker handoffs. Provide exactly one of run_id or run_ids. "
                        f"The budget ranges from {default}s to {maximum}s per call. "
                        f"The default {WAIT_DEFAULT_MAX_TIMEOUT}s cap stays below Antigravity's 180s deadline. "
                        f"Other hosts can raise CODEX_WAIT_MAX_TIMEOUT up to {WAIT_MAX_TIMEOUT_CAP}s. "
                        "Sends periodic MCP progress notifications when the client provides a progress token. "
                        + WAIT_RETRY_HINT
                    )
                    tools.append(tool)
                result = {"tools": tools}
            elif method == "tools/call":
                name = str(params.get("name") or "")
                raw_arguments = params.get("arguments")
                if name == "get_codex_usage" and raw_arguments is not None and not isinstance(raw_arguments, dict):
                    return self._error(req_id, -32602, "'arguments' must be an object or null.")
                arguments = dict(raw_arguments or {})
                meta = params.get("_meta")
                if name in ("start_codex_task", "open_codex_panel") and isinstance(meta, dict) and not arguments.get("conversation_id"):
                    for k in (
                        "conversation_id",
                        "conversationId",
                        "com.google.antigravity/conversationId",
                        "antigravity_conversation_id",
                    ):
                        v = meta.get(k)
                        if isinstance(v, str) and v.strip():
                            arguments["conversation_id"] = v.strip()
                            break
                progress_token = None
                if name == "wait_codex_task" and isinstance(meta, dict):
                    token = meta.get("progressToken")
                    if type(token) is int or isinstance(token, str):
                        progress_token = token
                result = self._call_tool(name, arguments, progress_token=progress_token)
            elif method == "resources/list":
                result = {
                    "resources": [
                        {
                            "uri": APP_URI,
                            "name": "agy-codex-worker UI",
                            "description": "Live Codex-style process timeline viewer",
                            "mimeType": "text/html;profile=mcp-app",
                        }
                    ]
                }
            elif method == "resources/read":
                uri = str(params.get("uri") or "")
                if uri != APP_URI:
                    return self._error(req_id, -32602, f"Unknown resource URI: {uri}")
                result = {
                    "contents": [
                        {
                            "uri": APP_URI,
                            "mimeType": "text/html;profile=mcp-app",
                            "text": load_app_html(),
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                }
            else:
                return self._error(req_id, -32601, f"Method not found: {method}")

            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except InvalidWaitTimeout as exc:
            return self._error(req_id, -32602, str(exc))
        except Exception as exc:
            return self._error(req_id, -32603, str(exc))

    def _call_tool(
        self, name: str, args: dict[str, Any], *, progress_token: str | int | None = None,
    ) -> dict[str, Any]:
        if name == "start_codex_task":
            try:
                state = self.manager.start_run(args)
            except codex_run.CodexForkUnsupported as exc:
                failure = {"ok": False, "status": "error", "error": str(exc), "diagnostic": exc.diagnostic}
                return {
                    "content": [{"type": "text", "text": json.dumps(failure, ensure_ascii=False)}],
                    "structuredContent": failure,
                    "isError": True,
                }
            summary = state.to_summary_dict()
            structured = {
                "view": "run",
                **summary,
            }
            fork_note = (
                f" fork_from={state.fork_from_session_id!r}"
                if state.fork_from_session_id
                else ""
            )
            text = (
                f"run_id={state.run_id} mode={state.mode} cwd={state.cwd!r}{fork_note}. "
                f"Call wait_codex_task(run_id={state.run_id!r}) next with timeout omitted."
            )
            if state.config_note:
                text += f" {state.config_note}"
            return {
                "content": [{"type": "text", "text": text}],
                "structuredContent": structured,
                "isError": False,
            }

        if name == "wait_codex_task":
            def report_progress(elapsed: float, total: int) -> None:
                self.write_message({
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {
                        "progressToken": progress_token,
                        "progress": elapsed,
                        "total": total,
                        "message": "Codex task is running.",
                    },
                })

            on_progress = report_progress if progress_token is not None else None
            wait_mode = args.get("wait_mode", "any")
            try:
                extra = args.keys() - {"run_id", "run_ids", "wait_mode", "timeout"}
                if extra:
                    raise ValueError(f"Unexpected wait argument(s): {', '.join(sorted(extra))}.")
                if ("run_id" in args) == ("run_ids" in args):
                    raise ValueError("Provide exactly one of 'run_id' or 'run_ids'.")
                if wait_mode not in ("any", "all"):
                    raise ValueError("'wait_mode' must be 'any' or 'all'.")
                if "run_ids" in args:
                    batch = self.manager.wait_runs(args["run_ids"], wait_mode, args.get("timeout"),
                                                   on_progress=on_progress)
                    return {
                        "content": [{"type": "text", "text": json.dumps(batch, ensure_ascii=False, separators=(",", ":"))}],
                        "structuredContent": batch,
                        "isError": False,
                    }
                # Preserve the legacy acceptance of whitespace around a single ID.
                raw_run_id = args["run_id"]
                run_id = codex_run.validate_run_id(raw_run_id.strip() if isinstance(raw_run_id, str) else raw_run_id)
            except ValueError as exc:
                return {
                    "content": [{"type": "text", "text": str(exc)}],
                    "structuredContent": {"error": str(exc)},
                    "isError": True,
                }
            summary = self.manager.wait_run(
                run_id, timeout=args.get("timeout"), on_progress=on_progress,
            )
            diff_summary = _summarize_run_diff(summary)
            if diff_summary:
                summary = {**summary, "diff_summary": diff_summary}
            handoff = _handoff_fields(summary, include_diff=True)
            still_running = bool(summary.get("wait_timed_out")) and summary.get("status") == "running"
            for key in ("requested_timeout_sec", "effective_timeout_sec"):
                handoff[key] = summary[key]
            if still_running:
                handoff.update(wait_timed_out=True, hint=summary.get("hint"))
                handoff.update({key: summary.get(key) for key in WAIT_PROGRESS_FIELDS})
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(handoff, ensure_ascii=False, separators=(",", ":")),
                    }
                ],
                "structuredContent": summary,
                "isError": (not bool(summary.get("ok"))) and (not still_running),
            }

        if name == "open_codex_panel":
            runs = self.manager.list_runs(limit=30)
            requested_id = args.get("run_id")
            raw_conv_id = args.get("conversation_id")
            active_conv_id = (
                str(raw_conv_id).strip()
                if isinstance(raw_conv_id, str) and raw_conv_id.strip()
                else None
            )
            if isinstance(requested_id, str) and requested_id:
                selected_run_id = requested_id
            elif active_conv_id:
                conv_match = next(
                    (r["run_id"] for r in runs if r.get("conversation_id") == active_conv_id),
                    None,
                )
                selected_run_id = conv_match or (runs[0]["run_id"] if runs else None)
            else:
                selected_run_id = runs[0]["run_id"] if runs else None
            payload = {
                "view": "panel",
                "selected_run_id": selected_run_id,
                "active_conversation_id": active_conv_id,
                "runs": runs,
            }
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"agy-codex-worker panel ready ({len(runs)} recent runs).",
                    }
                ],
                "structuredContent": payload,
                "isError": False,
            }

        if name == "get_codex_usage":
            period, model, mode = args.get("period"), args.get("model"), args.get("mode")
            project = args.get("project")
            error = None
            if args.keys() - {"period", "model", "project", "mode"}:
                error = "Expected only 'period', 'model', 'project', and 'mode'."
            elif period is not None and (not isinstance(period, str) or period not in ("all", "today", "7d", "30d")):
                error = "'period' must be one of: all, today, 7d, 30d."
            elif model is not None and not isinstance(model, str):
                error = "'model' must be a string or null."
            elif mode is not None and (not isinstance(mode, str) or mode not in ("full", "snapshot")):
                error = "'mode' must be one of: full, snapshot."
            if error is None:
                try:
                    project = codex_run._normalize_project_filter(project)
                    stats = self.manager.get_usage_stats(
                        period=period or "all", model=model, project=project, mode=mode or "full",
                    )
                except ValueError as exc:
                    error = str(exc)
            if error:
                return {
                    "content": [{"type": "text", "text": error}],
                    "isError": True,
                }
            report = ("No usable Codex usage snapshot." if stats["source"] == "snapshot_miss"
                      else codex_run.format_usage_report(stats))
            return {
                "content": [{"type": "text", "text": report}],
                "structuredContent": stats,
                "isError": False,
            }

        if name == "check_codex_update":
            force = bool(args.get("force", False))
            info = self.manager.check_update(force=force)
            return {
                "content": [{"type": "text", "text": codex_run.format_update_report(info)}],
                "structuredContent": info,
                "isError": not bool(info.get("ok")),
            }

        if name == "apply_codex_update":
            controls = {"force_reload", "skip_reload"}
            if args.keys() - controls or any(type(value) is not bool for value in args.values()):
                return {
                    "content": [{"type": "text", "text": "Expected only boolean force_reload and skip_reload."}],
                    "isError": True,
                }
            res = self.manager.apply_update(**args)
            return {
                "content": [{"type": "text", "text": "ok" if res.get("ok") else "Update failed."}],
                "structuredContent": res,
                "isError": False,
            }

        if name == "get_run_events":
            run_id = str(args.get("run_id") or "").strip()
            since_seq = int(args.get("since_seq") or 0)
            data = _limit_run_events(self.manager.get_run_events(run_id, since_seq), run_id)
            return {
                "content": [{"type": "text", "text": f"{len(data['events'])} events"}],
                "structuredContent": data,
                "isError": False,
            }

        if name == "list_runs":
            limit = int(args.get("limit") or 25)
            runs = self.manager.list_runs(limit=limit)
            payload = {"runs": runs}
            return {
                "content": [{"type": "text", "text": f"{len(runs)} runs"}],
                "structuredContent": payload,
                "isError": False,
            }

        if name == "cancel_run":
            run_id = str(args.get("run_id") or "").strip()
            summary = self.manager.cancel_run(run_id)
            return {
                "content": [{"type": "text", "text": "Run cancellation requested."}],
                "structuredContent": summary,
                "isError": False,
            }

        raise ValueError(f"Unknown tool: {name}")

    @staticmethod
    def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def main() -> int:
    for _stream in (sys.stdin, sys.stdout, sys.stderr):
        if _stream is not None and hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    parser = argparse.ArgumentParser(description="agy-codex-worker MCP App Server")
    parser.add_argument(
        "--data-dir",
        default=str(codex_run.get_shared_runs_dir().parent),
        help="Persistent directory for run state and logs.",
    )
    args = parser.parse_args()
    manager = RunManager(Path(args.data_dir).expanduser())
    atexit.register(manager.shutdown)
    manager.start_usage_snapshots()
    server = McpServer(manager)

    def _handle_and_reply(req: dict[str, Any]) -> None:
        try:
            resp = server.handle_request(req)
        except Exception as exc:
            req_id = req.get("id") if isinstance(req, dict) else None
            resp = McpServer._error(req_id, -32603, str(exc)) if req_id is not None else None
        if resp is not None:
            server.write_message(resp)

    try:
        with ThreadPoolExecutor(max_workers=32) as pool:
            for raw_line in sys.stdin:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    req = json.loads(line)
                except json.JSONDecodeError as exc:
                    server.write_message(McpServer._error(None, -32700, f"Parse error: {exc}"))
                    continue

                if not isinstance(req, dict):
                    server.write_message(McpServer._error(None, -32600, "Invalid Request"))
                    continue

                if req.get("method") == "initialize":
                    _handle_and_reply(req)
                else:
                    pool.submit(_handle_and_reply, req)
    finally:
        manager.shutdown()
        atexit.unregister(manager.shutdown)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
