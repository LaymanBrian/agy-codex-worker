#!/usr/bin/env python3
"""Wrapper CLI for delegating bounded coding tasks to OpenAI Codex CLI.

Features:
- Resolves the `codex` binary across macOS, Linux, and Windows (including non-login shells).
- Whitelist-isolated config mode (`--config-mode isolated`, default) via `--ignore-user-config`:
  keeps `$CODEX_HOME/auth.json` and forwards allowlisted worker settings and reviewed Taste hooks.
- Streams real-time progress milestones to stderr from `codex exec --json` while keeping stdout pure JSON.
- Supports isolated Git worktrees (`--worktree [NAME]`) for safe parallel workers.
- Enforces explicit sandbox mode (`workspace-write` or `read-only`) and structured JSON handoffs.
- Provides a built-in `doctor` subcommand to validate local prerequisites before running tasks.
"""

from __future__ import annotations

import argparse
import configparser
import errno
import hashlib
import json
import math
import os
import platform
import re
import shlex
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
from bisect import bisect_right
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from functools import lru_cache
from html import escape
from pathlib import Path, PureWindowsPath
from stat import S_ISDIR, S_ISLNK, S_ISREG
from typing import Any, BinaryIO, Callable, Iterable, Iterator, NamedTuple

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None

try:
    import tomli
except ModuleNotFoundError:
    tomli = None

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
DEFAULT_SCHEMA = (
    SKILL_DIR / "resources" / "handoff_schema.json"
    if (SKILL_DIR / "resources" / "handoff_schema.json").is_file()
    else SCRIPT_DIR / "handoff_schema.json"
)
USAGE_LEDGER_FILENAME = "usage_ledger.jsonl"
USAGE_SNAPSHOT_FILENAME = "usage_snapshot.json"
USAGE_SNAPSHOT_VERSION = 5
USAGE_PROJECT_ATTRIBUTION_VERSION = 1
UNKNOWN_PROJECT = "unknown"
USAGE_ROLLOUT_PARSER_VERSION = 1
USAGE_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")
USAGE_ACCOUNTING_VERSION = 2
VERIFIED_USAGE = frozenset({"responses", "cumulative_delta"})
TERMINAL_STATUSES = frozenset({"done", "error", "cancelled"})
PROGRESS_EVENTS = frozenset({
    "thread.started", "turn.started", "turn.completed", "item.started", "item.updated", "item.completed",
    "response.completed", "token_usage_record", "token_count",
})
DEFAULT_UPDATE_REPO = "LaymanBrian/agy-codex-worker"
LEGACY_UPDATE_REPO = "LaymanBrian/codex-worker"
PLUGIN_NAME = "agy-codex-worker"
LEGACY_PLUGIN_NAME = "codex-in-anti"
LEGACY_MIGRATION_MARKER = ".agy-codex-worker-migrated"
LEGACY_CUTOVER_DEFERRED = 3
DEFAULT_UPDATE_BRANCH = "main"
UPDATE_CACHE_FILENAME = "update_check.json"
UPDATE_CACHE_TTL_SEC = 6 * 3600
WINDOWS_SANDBOX_FEATURES = (
    "windows_sandbox",
    "experimental_windows_sandbox",
    "elevated_windows_sandbox",
    "windows_sandbox_service",
)

SHELL_WRAPPER_RE = re.compile(
    r"^(?:/opt/homebrew/bin/bash|/bin/bash|/bin/zsh|/usr/bin/env\s+\w+|bash|zsh)\s+-(?:l?c)\s+(.*)$",
    re.DOTALL,
)

DEFAULT_DEVELOPER_INSTRUCTIONS = (
    "You are running as a non-interactive worker invoked by an orchestrator agent. "
    "Execute the bounded task directly and thoroughly within the workspace. "
    "Do not spawn subagents, do not ask interactive follow-up questions, and do not modify "
    "files outside the requested scope. Keep command outputs compact: prefer targeted rg/sed "
    "line-range slices over dumping entire files or unfiltered logs. Run concrete verification "
    "commands (tests, linters, or scripts) for every change when possible. Report concise, "
    "factual results: changed file paths, exact verification commands and outcomes, and any "
    "remaining risks or blockers."
)

SENSITIVE_KEY_PATTERN = re.compile(
    r"(api_?key|bearer|secret|password|authorization|cookie|credential|_token$|^token$)",
    re.IGNORECASE,
)
MIN_CODEX_FORK_VERSION = "0.148.0"
_CODEX_PROBE_CACHE: dict[tuple, subprocess.CompletedProcess[str]] = {}
_CODEX_PROBE_LOCK = threading.Lock()


def get_codex_home() -> Path:
    """Resolve CODEX_HOME dynamically from environment or `~/.codex`."""
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().absolute()


def temp_root(name: str) -> Path:
    """Locate a writable system temp directory when an operation needs one."""
    try:
        return Path(tempfile.gettempdir()) / name
    except OSError as exc:
        raise OSError(
            f"Cannot use a temporary directory for {name}. Check TEMP, TMP, or TMPDIR: {exc}"
        ) from exc


def resolve_directory(
    raw_path: str, *, label: str, require_absolute: bool = False
) -> Path:
    """Validate user-supplied directories before resolving aliases or relative paths."""
    if not raw_path.strip():
        raise ValueError(f"{label} must be a non-empty directory path.")
    expanded = os.path.expanduser(raw_path)
    if os.name == "nt" and not PureWindowsPath(expanded).is_absolute():
        raise ValueError(
            f"{label} must use an absolute native Windows path. Got {raw_path!r}. "
            r"Use C:\repo or \\server\share\repo. Convert Git Bash or WSL paths first."
        )
    path = Path(expanded)
    if require_absolute and not path.is_absolute():
        raise ValueError(f"{label} must be an absolute directory path. Got {raw_path!r}.")
    resolved = path.resolve()
    if not resolved.is_dir():
        raise ValueError(f"{label} does not exist or is not a directory: {resolved}")
    return resolved


def _configure_utf8_stdio() -> None:
    """Force UTF-8 on stdio streams (prevents CP936/GBK garbling on Windows)."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def find_codex_bin() -> str:
    """Locate the `codex` CLI binary across macOS, Linux, and Windows."""
    env_bin = os.environ.get("CODEX_BIN")
    if env_bin:
        pinned = Path(env_bin).expanduser()
        if pinned.is_file():
            return str(pinned.absolute())

    candidates: list[str] = []
    for name in ("codex.exe", "codex.cmd", "codex") if os.name == "nt" else ("codex",):
        found = shutil.which(name)
        if found:
            candidates.append(found)

    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        localappdata = os.environ.get("LOCALAPPDATA")
        userprofile = os.environ.get("USERPROFILE")
        if appdata:
            candidates.extend(
                [
                    str(Path(appdata) / "npm" / "codex.cmd"),
                    str(Path(appdata) / "npm" / "codex.exe"),
                ]
            )
        if localappdata:
            candidates.append(str(Path(localappdata) / "Programs" / "codex" / "codex.exe"))
        if userprofile:
            candidates.extend(
                [
                    str(Path(userprofile) / "scoop" / "shims" / "codex.cmd"),
                    str(Path(userprofile) / "scoop" / "shims" / "codex.exe"),
                ]
            )
        candidates.extend(
            [
                str(Path.home() / ".local" / "bin" / "codex.exe"),
                str(Path.home() / ".local" / "bin" / "codex.cmd"),
            ]
        )
        candidates.sort(key=lambda candidate: Path(candidate).suffix.lower() != ".exe")
    else:
        candidates.extend(
            [
                "/opt/homebrew/bin/codex",
                "/usr/local/bin/codex",
                str(Path.home() / ".local" / "bin" / "codex"),
            ]
        )

    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).absolute())

    raise FileNotFoundError(
        "codex CLI not found. Checked CODEX_BIN, PATH, and standard OS install locations."
    )


def codex_command(codex_bin: str) -> list[str]:
    """Resolve Windows batch shims to an argv prefix that bypasses cmd.exe."""
    path = Path(codex_bin)
    if os.name != "nt" or path.suffix.lower() not in {".cmd", ".bat"}:
        return [codex_bin]

    shim = path.absolute()
    sibling_exe = shim.with_suffix(".exe")
    if sibling_exe.is_file():
        return [str(sibling_exe)]

    npm_scope = shim.parent / "node_modules" / "@openai"
    if shim.parent.name.lower() == ".bin":
        npm_scope = shim.parent.parent / "@openai"
    package = (npm_scope / "codex").resolve()
    if package.is_dir():
        machine = platform.machine().lower()
        targets = {
            "x86_64": ("x64",),
            "amd64": ("x64",),
            "arm64": ("arm64", "x64"),
            "aarch64": ("arm64", "x64"),
        }
        triples = {"arm64": "aarch64-pc-windows-msvc", "x64": "x86_64-pc-windows-msvc"}
        for arch in targets.get(machine, ()):
            platform_package = f"codex-win32-{arch}"
            for root in (
                package / "node_modules" / "@openai" / platform_package,
                npm_scope / platform_package,
                package.parent / platform_package,
                package,
            ):
                vendor = root / "vendor" / triples[arch]
                for subdir in ("bin", "codex", ""):
                    exe = vendor / subdir / "codex.exe"
                    if exe.is_file():
                        return [str(exe)]

        launcher = package / "bin" / "codex.js"
        if launcher.is_file():
            node_on_path = shutil.which("node.exe")
            node_candidates = [shim.parent / "node.exe"]
            if installed_node := os.environ.get("CODEX_WORKER_NODE_EXE"):
                node_candidates.append(Path(installed_node))
            if node_on_path:
                node_candidates.append(Path(node_on_path))
            for key in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
                if prefix := os.environ.get(key):
                    node_candidates.append(Path(prefix) / "nodejs" / "node.exe")
            for node in node_candidates:
                if node.suffix.lower() == ".exe" and node.is_file():
                    return [str(node.absolute()), str(launcher)]

    raise FileNotFoundError(
        f"Could not unwrap the Windows Codex batch launcher {shim}. "
        "Set CODEX_BIN to a native codex.exe, or install @openai/codex with Node.js."
    )


def build_exec_env() -> dict[str, str]:
    """Ensure standard CLI install directories and UTF-8 Python settings are present."""
    env = os.environ.copy()
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if env.get("CODEX_HOME"):
        env["CODEX_HOME"] = str(get_codex_home())
    path_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    extra: list[str] = []
    codex_bin_env = env.get("CODEX_BIN")
    if codex_bin_env and Path(codex_bin_env).is_file():
        extra.append(str(Path(codex_bin_env).resolve().parent))
    if os.name == "nt":
        extra.extend(
            p
            for p in (
                os.environ.get("APPDATA") and str(Path(os.environ["APPDATA"]) / "npm"),
                os.environ.get("LOCALAPPDATA")
                and str(Path(os.environ["LOCALAPPDATA"]) / "Programs" / "codex"),
                os.environ.get("USERPROFILE")
                and str(Path(os.environ["USERPROFILE"]) / "scoop" / "shims"),
            )
            if p
        )
    else:
        extra.extend(
            [
                "/opt/homebrew/bin",
                "/usr/local/bin",
                str(Path.home() / ".local" / "bin"),
            ]
        )
    for prefix in reversed(extra):
        if prefix not in path_parts:
            path_parts.insert(0, prefix)
    env["PATH"] = os.pathsep.join(path_parts)
    return env


def _resolved_codex_argv(prefix: list[str] | tuple[str, ...], env: dict[str, str]) -> tuple[Path, ...]:
    executable = shutil.which(prefix[0], path=env.get("PATH")) or prefix[0]
    return tuple(Path(arg).resolve() for arg in (executable, *prefix[1:]))


def _run_codex_check(
    prefix: list[str] | tuple[str, ...], args: tuple[str, ...], env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*prefix, *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=5,
    )


def _cached_codex_check(
    prefix: list[str] | tuple[str, ...], args: tuple[str, ...], env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    try:
        paths = _resolved_codex_argv(prefix, env)
        stats = [path.stat() for path in paths]
    except (OSError, RuntimeError):
        return _run_codex_check(prefix, args, env)

    key = (tuple((str(path), stat.st_mtime_ns, stat.st_size) for path, stat in zip(paths, stats)), args)
    with _CODEX_PROBE_LOCK:
        if key not in _CODEX_PROBE_CACHE:
            result = _run_codex_check(prefix, args, env)
            if len(_CODEX_PROBE_CACHE) >= 64:
                _CODEX_PROBE_CACHE.clear()
            _CODEX_PROBE_CACHE[key] = result
        return _CODEX_PROBE_CACHE[key]


def probe_codex_exec_fork(codex_argv_prefix: list[str] | tuple[str, ...], env: dict[str, str]) -> bool:
    """Check for the subcommand. Older CLIs show generic help for `exec fork --help`."""
    try:
        return _cached_codex_check(codex_argv_prefix, ("exec", "help", "fork"), env).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def codex_cli_version(prefix: list[str] | tuple[str, ...], env: dict[str, str]) -> str | None:
    try:
        result = _cached_codex_check(prefix, ("--version",), env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode == 0:
        return next((line.strip() for line in (result.stdout or result.stderr).splitlines()
                     if line.strip() and not line.lstrip().lower().startswith("warning")), None)
    return None


def codex_cli_description(prefix: list[str] | tuple[str, ...], env: dict[str, str]) -> str:
    try:
        paths = _resolved_codex_argv(prefix, env)
    except (OSError, RuntimeError):
        paths = prefix
    launcher = " ".join(f'"{path}"' for path in paths)
    version = codex_cli_version(prefix, env) or "version unavailable"
    return f"{launcher} ({version})"


class CodexForkUnsupported(RuntimeError):
    def __init__(self, cli_description: str):
        super().__init__(f"codex exec fork requires Codex CLI >= {MIN_CODEX_FORK_VERSION}.")
        self.diagnostic = (
            f"Resolved Codex CLI {cli_description}. Upgrade Codex CLI or start a fresh session "
            "without fork_from_session_id and include the needed context explicitly in the prompt."
        )


def require_codex_exec_fork(prefix: list[str] | tuple[str, ...], env: dict[str, str]) -> None:
    if not probe_codex_exec_fork(prefix, env):
        raise CodexForkUnsupported(codex_cli_description(prefix, env))


def validate_session_id(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"'{name}' must be a non-empty session ID.")
    session_id = value.strip()
    if session_id.startswith("-"):
        raise ValueError(f"'{name}' must not start with '-'. Pass the session ID without any CLI flags.")
    return session_id


def codex_cli_parse_error(
    log_text: str, prefix: list[str] | tuple[str, ...], env: dict[str, str],
) -> tuple[str, str]:
    # Both launch paths merge stderr into the log. Clap emits its error before the usage block.
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", log_text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    detail = next((line for line in lines if line.lower().startswith(("error:", "fatal:"))), None)
    if detail is None:
        detail = next((line for line in lines if not line.lower().startswith(
            ("warning", "warn", "info", "usage:", "tip:", "for more information")
        )), "No CLI error text was printed. See codex.log.")
    return f"codex exited with code 2: {detail}", f"Resolved Codex CLI {codex_cli_description(prefix, env)}"


def run_git(cwd: Path, args: list[str], timeout: int = 10) -> subprocess.CompletedProcess[str]:
    """Run a git command in `cwd`."""
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def find_git_root_fast(path: Path) -> Path | None:
    """Walk parent directories for a Git marker without spawning a subprocess."""
    try:
        cur = path.resolve() if path.exists() else path
    except OSError:
        cur = path
    if cur.is_file():
        cur = cur.parent
    for candidate in (cur, *cur.parents):
        git_entry = candidate / ".git"
        try:
            if git_entry.is_dir():
                if (git_entry / "HEAD").is_file():
                    return candidate
            elif git_entry.is_file():
                with git_entry.open("rb", buffering=0) as git_file:
                    header = git_file.read(512).decode("utf-8", errors="replace")
                if header.startswith("gitdir:"):
                    return candidate
        except OSError:
            continue
    return None


def is_git_repo(path: Path) -> bool:
    """Return True if `path` is inside a Git working tree."""
    try:
        res = run_git(path, ["rev-parse", "--is-inside-work-tree"], timeout=5)
        return res.returncode == 0 and res.stdout.strip() == "true"
    except Exception:
        return False


def get_git_root(path: Path) -> Path:
    """Resolve the top-level Git repository directory for `path`."""
    res = run_git(path, ["rev-parse", "--show-toplevel"], timeout=5)
    if res.returncode != 0 or not res.stdout.strip():
        raise ValueError(f"--worktree requires a Git repository, but {path} is not inside one.")
    return Path(res.stdout.strip()).resolve()


def create_isolated_worktree(cwd: Path, name: str | None, run_id: str) -> dict[str, str]:
    """Create a fresh Git worktree under `$TMPDIR/codex-worktrees` from HEAD."""
    base_repo = get_git_root(cwd)
    head_check = run_git(base_repo, ["rev-parse", "--verify", "HEAD"], timeout=5)
    if head_check.returncode != 0:
        raise ValueError(
            f"Cannot create worktree for {base_repo}: repository has no commits (HEAD missing)."
        )

    slug = name.strip() if name else run_id
    if not slug or not re.fullmatch(r"[A-Za-z0-9._-]+", slug):
        raise ValueError(
            f"Invalid worktree name {slug!r}. Use only letters, digits, '.', '_', or '-'."
        )

    worktree_root = temp_root("codex-worktrees")
    worktree_root.mkdir(parents=True, exist_ok=True)
    wt_path = worktree_root / slug
    branch = f"codex/{slug}"

    if wt_path.exists():
        raise FileExistsError(
            f"Worktree path already exists: {wt_path}. Choose another name or remove it first."
        )

    res = run_git(base_repo, ["worktree", "add", "-b", branch, str(wt_path), "HEAD"], timeout=20)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise RuntimeError(f"Failed to create git worktree at {wt_path}: {detail}")

    cleanup_cmd = (
        f"git -C {shlex.quote(str(base_repo))} worktree remove {shlex.quote(str(wt_path))}"
        if os.name != "nt"
        else f'git -C "{base_repo}" worktree remove "{wt_path}"'
    )
    return {
        "path": str(wt_path),
        "branch": branch,
        "base_repo": str(base_repo),
        "cleanup_command": cleanup_cmd,
    }


def cleanup_isolated_worktree(worktree_info: dict[str, str] | None) -> None:
    """Best-effort removal of an isolated Git worktree and branch after setup failure."""
    if not worktree_info:
        return
    base_repo_raw = worktree_info.get("base_repo")
    wt_path_raw = worktree_info.get("path")
    branch = worktree_info.get("branch")
    if not base_repo_raw or not wt_path_raw:
        return
    base_repo = Path(base_repo_raw)
    try:
        run_git(base_repo, ["worktree", "remove", "--force", wt_path_raw], timeout=15)
    except Exception:
        pass
    if branch:
        try:
            run_git(base_repo, ["branch", "-D", branch], timeout=10)
        except Exception:
            pass


def atomic_write_json(target: Path, payload: Any, *, indent: int | None = None, durable: bool = False) -> None:
    """Atomically write JSON via a collision-free temporary file in the same directory."""
    text = json.dumps(payload, ensure_ascii=False, indent=indent)
    if durable:
        target.parent.mkdir(parents=True, exist_ok=True)
        _replace_usage_ledger(target, text.encode("utf-8"), sync_directory=True)
    else:
        _atomic_write_text(target, text)


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f"{target.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
    tmp_path = target.parent / tmp_name
    try:
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, target)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def terminate_process_group(proc: subprocess.Popen[Any]) -> None:
    """Terminate a spawned subprocess and its POSIX process group when available."""
    if os.name != "nt" and proc.pid > 0:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.terminate()
    except OSError:
        pass


def kill_process_group(proc: subprocess.Popen[Any]) -> None:
    """Force-kill a spawned subprocess and its POSIX process group when available."""
    if os.name != "nt" and proc.pid > 0:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def terminate_pid(pid: int, *, force: bool = False) -> None:
    """Signal an external process (preferring its POSIX process group if applicable)."""
    if pid <= 0:
        return
    if os.name != "nt":
        sig = signal.SIGKILL if force else signal.SIGTERM
        try:
            os.killpg(pid, sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            os.kill(pid, sig)
        except OSError:
            pass
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass


def normalize_workspace_path(raw_path: str, cwd: Path | str | None) -> str:
    """Normalize a changed path to workspace-relative POSIX form when inside `cwd`."""
    cleaned = raw_path.strip()
    if not cleaned:
        return ""
    if cwd is None:
        return cleaned
    try:
        p = Path(cleaned)
        if p.is_absolute():
            rel = p.resolve().relative_to(Path(cwd).resolve())
            return rel.as_posix()
    except Exception:
        pass
    return cleaned


def merge_unique_paths(existing: list[str], new_paths: list[str]) -> list[str]:
    """Append non-empty paths into `existing` while preserving order and deduplicating."""
    seen = set(existing)
    for raw in new_paths:
        if isinstance(raw, str):
            val = raw.strip()
            if val and val not in seen:
                existing.append(val)
                seen.add(val)
    return existing


def read_prompt(prompt: str | None, prompt_file: str | None) -> str:
    """Read task instructions from `--prompt-file`, `--prompt`, or piped stdin."""
    if prompt_file:
        return Path(prompt_file).read_text(encoding="utf-8")
    if prompt is not None:
        return prompt
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise ValueError("A prompt is required via --prompt, --prompt-file, or stdin.")


def parse_toml(data: bytes) -> dict[str, Any]:
    """Parse UTF-8 TOML, including TOML 1.1 inline tables."""
    source = data.decode("utf-8-sig")
    backend = tomllib or tomli
    if backend is not None:
        try:
            return backend.loads(source)
        except backend.TOMLDecodeError:
            # Older backends reject TOML 1.1 inline-table syntax accepted by Codex.
            pass
    return _bundled_toml_loader()(source)


def load_toml_file(path: Path) -> tuple[dict[str, Any], str | None]:
    """Load optional TOML and report invalid or unreadable files by path."""
    try:
        return parse_toml(path.read_bytes()), None
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError, RecursionError) as exc:
        return {}, f"Failed to parse {path}: {exc}"


def to_toml_key(key: str) -> str:
    """Format a TOML key safely for `-c dotted.path=value`."""
    if re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return key
    return to_toml_literal(key)


def to_toml_literal(value: Any) -> str:
    """Serialize TOML scalars, lists, and inline tables for CLI overrides."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")
    if isinstance(value, list):
        return "[" + ", ".join(to_toml_literal(item) for item in value) + "]"
    if isinstance(value, dict):
        fields = (f"{to_toml_key(key)}={to_toml_literal(val)}" for key, val in value.items())
        return "{" + ", ".join(fields) + "}"
    raise TypeError(f"Unsupported TOML literal type: {type(value).__name__}")


def _is_toml_scalar_or_list(value: Any) -> bool:
    if isinstance(value, (str, bool, int, float)):
        return True
    if isinstance(value, list):
        return all(isinstance(item, (str, bool, int, float)) for item in value)
    return False


def _flatten_toml_table(
    prefix: str,
    table: dict[str, Any],
    overrides: dict[str, Any],
    recorded_keys: list[str] | None = None,
    rel_prefix: str = "",
) -> None:
    """Recursively flatten nested TOML tables into dotted overrides."""
    for key, val in table.items():
        dotted = f"{prefix}.{to_toml_key(key)}"
        rel_key = f"{rel_prefix}.{key}" if rel_prefix else key
        if isinstance(val, dict):
            _flatten_toml_table(dotted, val, overrides, recorded_keys, rel_key)
        elif _is_toml_scalar_or_list(val):
            overrides[dotted] = val
            if recorded_keys is not None and rel_key not in recorded_keys:
                recorded_keys.append(rel_key)


def _config_table(config: dict[str, Any], *keys: str) -> dict[str, Any]:
    for key in keys:
        value = config.get(key)
        if not isinstance(value, dict):
            return {}
        config = value
    return config


def _config_path(value: str, codex_home: Path) -> str:
    expanded = os.path.expanduser(value)
    path = Path(expanded)
    if path.is_absolute() or PureWindowsPath(expanded).is_absolute():
        return expanded
    return str((codex_home / path).resolve())


def _taste_hook_overrides(
    base: dict[str, Any], worker: dict[str, Any], codex_home: Path
) -> dict[str, Any]:
    base_plugins = _config_table(base, "plugins")
    worker_plugins = _config_table(worker, "plugins")
    hooks = _config_table(base, "hooks", "state")
    worker_hooks = _config_table(worker, "hooks", "state")
    marketplaces: dict[str, Any] = {}
    plugins: dict[str, Any] = {}
    reviewed_hooks: dict[str, Any] = {}

    for plugin_id in sorted(base_plugins.keys() | worker_plugins.keys()):
        name, _, market_id = plugin_id.partition("@")
        if name != "gpt-with-taste" or not market_id:
            continue
        if not isinstance(worker_plugins.get(plugin_id, base_plugins.get(plugin_id)), dict):
            continue
        plugin = _config_table(base_plugins, plugin_id) | _config_table(worker_plugins, plugin_id)
        if plugin.get("enabled", True) is False:
            continue
        market = _config_table(base, "marketplaces", market_id) | _config_table(worker, "marketplaces", market_id)
        source_type = market.get("source_type")
        source = market.get("source")
        if source_type not in ("local", "git") or not isinstance(source, str) or not source.strip():
            continue

        prefix = f"{plugin_id}:hooks/hooks.json:"
        plugin_hooks = {}
        for hook_id in sorted(hooks.keys() | worker_hooks.keys()):
            if not hook_id.startswith(prefix):
                continue
            state = _config_table(hooks, hook_id) | _config_table(worker_hooks, hook_id)
            if not isinstance(state.get("trusted_hash"), str) or not state["trusted_hash"]:
                continue
            record = {"trusted_hash": state["trusted_hash"]}
            if isinstance(state.get("trusted_content_hash"), str):
                record["trusted_content_hash"] = state["trusted_content_hash"]
            if isinstance(state.get("enabled"), bool):
                record["enabled"] = state["enabled"]
            plugin_hooks[hook_id] = record
        if any(record.get("enabled") is not False for record in plugin_hooks.values()):
            market_override: dict[str, Any] = {
                "source_type": source_type,
                "source": _config_path(source, codex_home) if source_type == "local" else source,
            }
            if source_type == "git":
                ref = market.get("ref")
                if isinstance(ref, str):
                    market_override["ref"] = ref
                sparse_paths = market.get("sparse_paths")
                if isinstance(sparse_paths, list) and all(isinstance(path, str) for path in sparse_paths):
                    market_override["sparse_paths"] = sparse_paths
            marketplaces[market_id] = market_override
            plugins[plugin_id] = {"enabled": True}
            reviewed_hooks.update(plugin_hooks)

    base_features = _config_table(base, "features")
    worker_features = _config_table(worker, "features")
    features = base_features | worker_features
    # The worker profile's features.hooks setting applies to native profile mode.
    if not plugins or features.get("plugins") is False or base_features.get("hooks") is False:
        return {"features.hooks": False}

    # Codex splits CLI keys on dots even inside quotes. Keep source and hook IDs inside the values.
    return {
        "features.hooks": True,
        "features.plugins": True,
        "marketplaces": marketplaces,
        "plugins": plugins,
        "hooks.state": reviewed_hooks,
    }


def collect_isolated_overrides(
    codex_home: Path,
    *,
    sandbox: str = "workspace-write",
    cli_model: str | None = None,
    cli_effort: str | None = None,
) -> tuple[list[tuple[str, Any]], dict[str, Any]]:
    """Build whitelisted `(dotted_key, scalar_value)` overrides for `--ignore-user-config`."""
    base_cfg, base_err = load_toml_file(codex_home / "config.toml")
    worker_cfg, worker_err = load_toml_file(codex_home / "worker.config.toml")
    if base_err:
        raise RuntimeError(base_err)
    if worker_err:
        raise RuntimeError(worker_err)

    overrides: dict[str, Any] = {}

    # 1. Scalar fields whitelisted from base config.toml
    for key in ("model", "model_provider", "model_reasoning_effort", "tool_output_token_limit"):
        val = base_cfg.get(key)
        if isinstance(val, (str, bool, int, float)):
            overrides[key] = val

    # 2. Overrides whitelisted from worker.config.toml
    for key in (
        "model",
        "model_provider",
        "model_reasoning_effort",
        "personality",
        "tool_output_token_limit",
        "developer_instructions",
    ):
        val = worker_cfg.get(key)
        if isinstance(val, (str, bool, int, float)):
            overrides[key] = val

    # 3. Safe non-interactive worker defaults
    overrides["approval_policy"] = "never"
    overrides["suppress_unstable_features_warning"] = True
    if "tool_output_token_limit" not in overrides:
        overrides["tool_output_token_limit"] = 10000
    if "developer_instructions" not in overrides:
        overrides["developer_instructions"] = DEFAULT_DEVELOPER_INSTRUCTIONS

    # Worker configuration takes precedence over the base configuration.
    for cfg in (base_cfg, worker_cfg):
        model_instructions = cfg.get("model_instructions_file")
        if isinstance(model_instructions, str) and model_instructions.strip():
            overrides["model_instructions_file"] = _config_path(model_instructions, codex_home)
        feats = cfg.get("features")
        if isinstance(feats, dict):
            for key in ("shell_snapshot", *WINDOWS_SANDBOX_FEATURES):
                if isinstance(feats.get(key), bool):
                    overrides[f"features.{key}"] = feats[key]
        windows = cfg.get("windows")
        if isinstance(windows, dict):
            _flatten_toml_table("windows", windows, overrides)
        workspace_policy = cfg.get("sandbox_workspace_write")
        if sandbox == "workspace-write" and isinstance(workspace_policy, dict):
            roots = workspace_policy.get("writable_roots")
            if isinstance(roots, list) and all(isinstance(path, str) for path in roots):
                overrides["sandbox_workspace_write.writable_roots"] = roots
            for key in ("network_access", "exclude_tmpdir_env_var", "exclude_slash_tmp"):
                if isinstance(workspace_policy.get(key), bool):
                    overrides[f"sandbox_workspace_write.{key}"] = workspace_policy[key]

    overrides.update(_taste_hook_overrides(base_cfg, worker_cfg, codex_home))

    # Apply explicit CLI overrides for provider selection accuracy
    if cli_model:
        overrides["model"] = cli_model
    if cli_effort:
        overrides["model_reasoning_effort"] = cli_effort

    # 4. Active model provider table (including nested tables and scalar lists)
    active_provider = overrides.get("model_provider")
    provider_keys: list[str] = []
    if isinstance(active_provider, str) and active_provider:
        base_providers = base_cfg.get("model_providers", {})
        worker_providers = worker_cfg.get("model_providers", {})
        p_prefix = f"model_providers.{to_toml_key(active_provider)}"
        if isinstance(base_providers, dict) and isinstance(base_providers.get(active_provider), dict):
            _flatten_toml_table(p_prefix, base_providers[active_provider], overrides, provider_keys)
        if isinstance(worker_providers, dict) and isinstance(
            worker_providers.get(active_provider), dict
        ):
            _flatten_toml_table(p_prefix, worker_providers[active_provider], overrides, provider_keys)

    # 5. Shell environment policy
    env_overrides: dict[str, str] = {}
    for cfg in (base_cfg, worker_cfg):
        policy = cfg.get("shell_environment_policy")
        if not isinstance(policy, dict):
            continue
        inherit = policy.get("inherit")
        if isinstance(inherit, str):
            overrides["shell_environment_policy.inherit"] = inherit
        for key in ("exclude", "include_only"):
            values = policy.get(key)
            if isinstance(values, list) and all(isinstance(value, str) for value in values):
                overrides[f"shell_environment_policy.{key}"] = values
        ignore_defaults = policy.get("ignore_default_excludes")
        if isinstance(ignore_defaults, bool):
            overrides["shell_environment_policy.ignore_default_excludes"] = ignore_defaults
        env_set = policy.get("set")
        if isinstance(env_set, dict):
            env_overrides.update(
                (key, val) for key, val in env_set.items() if isinstance(val, str)
            )
    if env_overrides:
        # Codex splits override keys on dots, even inside quoted TOML keys.
        overrides["shell_environment_policy.set"] = env_overrides

    meta = {
        "model": overrides.get("model"),
        "model_reasoning_effort": overrides.get("model_reasoning_effort"),
        "model_provider": active_provider,
        "model_instructions_file": overrides.get("model_instructions_file"),
        "provider_keys": provider_keys,
        "env_set_keys": list(env_overrides),
        "whitelisted_keys": list(overrides.keys()),
    }
    return list(overrides.items()), meta


def resolve_config_mode(requested_mode: str, no_worker_profile: bool, quiet: bool = False) -> str:
    """Resolve effective config mode (`isolated`, `profile`, or `inherit`)."""
    return "inherit" if no_worker_profile else requested_mode


def parse_telemetry(log_text: str) -> dict[str, object]:
    """Fallback regex telemetry parser for non-JSON Codex CLI output."""
    session_match = re.search(r"session id:\s*([0-9a-fA-F-]+)", log_text)
    tokens_match = re.search(r"tokens used\s*\n\s*([0-9,]+)", log_text)
    model_match = re.search(r"^model:\s*(.+)$", log_text, re.MULTILINE)
    return {
        "session_id": session_match.group(1) if session_match else None,
        "tokens_used": int(tokens_match.group(1).replace(",", "")) if tokens_match else None,
        "model": model_match.group(1).strip() if model_match else None,
    }


def is_reconnect_error(message: object) -> bool:
    return isinstance(message, str) and message.lstrip().casefold().startswith(
        ("reconnecting...", "reconnecting…")
    )


def reconnect_notice(text: str) -> dict[str, str]:
    return {"kind": "reconnect" if is_reconnect_error(text) else "error", "message": text}


def truncate_text(text: str, limit: int = 100) -> str:
    """Collapse whitespace and truncate long strings for clean stderr progress lines."""
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 3] + "..."


def strip_shell_wrapper(command: str) -> str:
    """Strip `/bin/zsh -lc '...'` wrapper for cleaner Codex-style command display."""
    text = command.strip()
    match = SHELL_WRAPPER_RE.match(text)
    if not match:
        return text
    inner = match.group(1).strip()
    if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in ("'", '"'):
        inner = inner[1:-1]
    return inner


def is_structured_handoff_text(text: str) -> bool:
    """Detect whether an agent_message is the final JSON schema payload."""
    stripped = text.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return False
    try:
        obj = json.loads(stripped)
    except json.JSONDecodeError:
        return False
    return isinstance(obj, dict) and {"status", "summary", "changed_files"}.issubset(obj.keys())


def get_default_plugin_data_dir(plugin_name: str = PLUGIN_NAME) -> Path:
    return Path.home() / ".gemini" / "antigravity" / "plugin_data" / plugin_name


def get_shared_runs_dir() -> Path:
    """Resolve the shared runs directory read by the agy-codex-worker MCP panel."""
    env_dir = os.environ.get("CODEX_WORKER_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser() / "runs"
    return get_default_plugin_data_dir() / "runs"


def is_pid_alive(pid: int | None) -> bool:
    """Probe a local PID without signalling or terminating it."""
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        if pid > 0xFFFFFFFF:
            return False
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        open_process.restype = wintypes.HANDLE
        wait = kernel32.WaitForSingleObject
        wait.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        wait.restype = wintypes.DWORD
        close = kernel32.CloseHandle
        close.argtypes = (wintypes.HANDLE,)
        close.restype = wintypes.BOOL
        synchronize, access_denied, wait_timeout = 0x00100000, 5, 258
        handle = open_process(synchronize, False, pid)
        if not handle:
            return ctypes.get_last_error() == access_denied
        try:
            return wait(handle, 0) == wait_timeout
        finally:
            close(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False


def run_owner_alive(run: dict[str, Any]) -> bool:
    if run.get("source") == "cli":
        return is_pid_alive(run.get("wrapper_pid", run.get("pid")))
    # Older MCP records stored the server PID in the worker PID field.
    return is_pid_alive(run.get("server_pid") if run.get("server_pid") is not None else run.get("pid"))


def validate_run_id(run_id: object) -> str:
    if (
        not isinstance(run_id, str)
        or not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,127}", run_id)
        or ".." in run_id
        or run_id.endswith(".")
        or re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])", run_id.split(".", 1)[0])
    ):
        raise ValueError("Invalid run_id: expected a safe run directory name.")
    return run_id


def validate_run_ids(values: list[Any]) -> list[str]:
    if not values:
        raise ValueError("At least one run ID is required.")
    run_ids = [validate_run_id(value) for value in values]
    if len({run_id.casefold() for run_id in run_ids}) != len(run_ids):
        raise ValueError("Duplicate run IDs are not allowed.")
    return run_ids


class UnsafeRunPath(ValueError):
    pass


class RunSnapshotPending(OSError):
    """An empty directory or a terminal summary waiting for full state to publish."""

    def __init__(self, run_id: str, terminal_summary: dict[str, Any] | None = None) -> None:
        super().__init__(f"Run state is pending: {run_id}")
        self.terminal_summary = terminal_summary


def run_snapshot_paths(data_dir: Path, run_id: str) -> tuple[Path, dict[str, Path]] | None:
    """Check the run directory and all snapshot entries without following links."""
    run_id = validate_run_id(run_id)
    root = (data_dir / "runs").resolve()
    directory = root / run_id

    def checked(path: Path, *, is_directory: bool = False) -> bool:
        try:
            stat = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return False
        if S_ISLNK(stat.st_mode) or path.resolve() != path or not path.is_relative_to(root):
            raise UnsafeRunPath(f"Unsafe run path: {run_id}/{path.name}")
        correct_type = S_ISDIR if is_directory else S_ISREG
        if not correct_type(stat.st_mode):
            raise UnsafeRunPath(f"Unexpected run path type: {run_id}/{path.name}")
        return True

    if not checked(directory, is_directory=True):
        return None
    files = {name: directory / name for name in ("summary.json", "state.json", ".cancelled")
             if checked(directory / name)}
    return directory, files


def read_run_snapshot(
    data_dir: Path, run_id: str, *, with_events: bool = False, observe_cancel: bool = True,
) -> dict[str, Any] | None:
    """Read checked files; retry an unpublished run or terminal summary briefly."""
    checked = run_snapshot_paths(data_dir, run_id)
    if checked is None:
        return None
    directory, files = checked
    if "summary.json" not in files and "state.json" not in files:
        raise RunSnapshotPending(run_id)

    # Anchor POSIX reads to the checked directory so replacing it or a file
    # with a symlink between the checks and open cannot redirect the read.
    directory_fd = None
    if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
        try:
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise UnsafeRunPath(f"Unsafe run directory: {run_id}") from exc
            raise

    def read(name: str) -> dict[str, Any] | None:
        if name not in files:
            return None
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(name if directory_fd is not None else files[name], flags, dir_fd=directory_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise UnsafeRunPath(f"Unsafe run file: {run_id}/{name}") from exc
            raise
        with os.fdopen(fd, "rb") as stream:
            if not S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise UnsafeRunPath(f"Unexpected run path type: {run_id}/{name}")
            try:
                payload = json.load(stream)
            except (ValueError, RecursionError) as exc:
                raise OSError(f"Unreadable {name} for run {run_id}") from exc
        if isinstance(payload, dict) and isinstance(payload.get("status"), str) and (
            payload["status"] == "running" or payload["status"] in TERMINAL_STATUSES
        ):
            return payload
        raise OSError(f"Invalid {name} for run {run_id}")

    try:
        try:
            summary = read("summary.json")
        except OSError:
            summary = None  # The full state can still be readable.
        cancel_requested = ".cancelled" in files
        terminal_summary = summary if summary and summary["status"] in TERMINAL_STATUSES else None
        # The full state is written after the summary; external cancellation writes only the full state.
        state = None
        if with_events or cancel_requested or summary is None or terminal_summary:
            try:
                state = read("state.json")
            except OSError:
                if terminal_summary is not None:
                    raise RunSnapshotPending(run_id, terminal_summary)
                raise
        snapshot = state or summary
        if snapshot is None:
            raise OSError(f"Run state is temporarily unavailable: {run_id}")
        if observe_cancel and cancel_requested and snapshot["status"] == "running":
            snapshot.update(status="cancelled", ok=False, error="Cancelled by user.")
        return snapshot
    finally:
        if directory_fd is not None:
            os.close(directory_fd)


class UnknownRunId(ValueError):
    pass


class RunWaitReader:
    """Recheck short publication gaps and apparently dead owners before acting."""

    grace_sec = 0.5

    def __init__(self, data_dir: Path, *, with_events: bool = False) -> None:
        self.data_dir = data_dir
        self.with_events = with_events
        self.snapshots: dict[str, dict[str, Any]] = {}
        self.dead_since: dict[str, float] = {}
        self.pending_since: dict[str, float] = {}

    def poll_delay(self, maximum: float) -> float:
        return min(maximum, self.grace_sec) if self.dead_since or self.pending_since else maximum

    def read(self, run_id: str, now: float) -> dict[str, Any]:
        waiting = {"run_id": run_id, "status": "running"}
        try:
            snapshot = read_run_snapshot(self.data_dir, run_id, with_events=self.with_events)
        except RunSnapshotPending as exc:
            if now < self.pending_since.setdefault(run_id, now) + self.grace_sec:
                return self.snapshots.get(run_id, waiting)
            snapshot = exc.terminal_summary
        except OSError:
            self.pending_since.pop(run_id, None)
            return self.snapshots.get(run_id, waiting)
        self.pending_since.pop(run_id, None)
        if snapshot is None:
            if run_id not in self.snapshots:
                raise UnknownRunId(f"Unknown run_id: {run_id}")
            snapshot = {**self.snapshots[run_id], "status": "error", "ok": False, "wait_reason": "state_disappeared",
                        "error": f"Run state disappeared: {run_id}"}
            self.dead_since.pop(run_id, None)
        elif snapshot["status"] == "running" and not run_owner_alive(snapshot):
            first_seen = self.dead_since.setdefault(run_id, now)
            if now >= first_seen + self.grace_sec:
                error = ("External CLI process exited unexpectedly." if snapshot.get("source") == "cli"
                         else "MCP server restarted before this run completed.")
                snapshot.update(status="error", ok=False, error=error, wait_reason="owner_exited")
                self.dead_since.pop(run_id, None)
        else:
            self.dead_since.pop(run_id, None)
        snapshot["run_id"] = run_id
        self.snapshots[run_id] = snapshot
        return snapshot


def find_active_runs(data_dir: Path) -> list[str]:
    """List active or unresolved run directories that should block a reload."""
    active = []
    try:
        entries = list((data_dir / "runs").iterdir())
    except FileNotFoundError:
        return active
    for entry in entries:
        try:
            mode = entry.lstat().st_mode
            if not (S_ISDIR(mode) or S_ISLNK(mode)):
                continue
            snapshot = read_run_snapshot(data_dir, entry.name, with_events=True, observe_cancel=False)
        except RunSnapshotPending:
            try:
                if any(entry.iterdir()):
                    active.append(entry.name)
            except FileNotFoundError:
                continue
            except OSError:
                active.append(entry.name)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            active.append(entry.name)
        else:
            if snapshot and snapshot["status"] == "running" and run_owner_alive(snapshot):
                active.append(entry.name)
    return sorted(active)


def _positive_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        seconds = 0.0
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("expected a positive finite number of seconds")
    return seconds


def wait_for_runs(
    data_dir: Path, run_ids: list[str], mode: str, timeout: float, poll_interval: float,
) -> tuple[dict[str, Any], int]:
    reader = RunWaitReader(data_dir)
    started = now = time.monotonic()
    deadline = started + timeout
    runs: dict[str, dict[str, Any]] = {}
    while True:
        for run_id in run_ids:
            if run_id not in runs or runs[run_id]["status"] == "running":
                runs[run_id] = reader.read(run_id, now)
        completed = [run_id for run_id in run_ids if runs[run_id]["status"] in TERMINAL_STATUSES]
        running = [run_id for run_id in run_ids if run_id not in completed]
        met = bool(completed) if mode == "any" else not running
        now = time.monotonic()
        if met or now >= deadline:
            return {
                "ok": met, "mode": mode, "timed_out": not met, "elapsed_sec": round(now - started, 2),
                "completed_run_ids": completed, "running_run_ids": running,
                "runs": {
                    run_id: {"status": run["status"], **({"reason": run["wait_reason"]} if "wait_reason" in run else {})}
                    for run_id, run in runs.items()
                },
            }, 0 if met else 124
        interval = reader.poll_delay(poll_interval)
        time.sleep(min(interval, deadline - now, threading.TIMEOUT_MAX))
        now = time.monotonic()


def _worktree_base(worktree: dict[str, Any] | None) -> str | None:
    if isinstance(worktree, dict):
        for key in ("base_repo", "repo_root"):
            value = worktree.get(key)
            if isinstance(value, str) and "\0" not in value and os.path.isabs(value):
                return value
    return None


def _configured_git_checkout(gitdir: Path) -> Path:
    config = configparser.RawConfigParser(strict=False, allow_no_value=True)
    try:
        with (gitdir / "config").open("rb") as stream:
            config.read_string(os.fsdecode(stream.read()))
        for section in config.sections():
            if section.lower() == "core" and (worktree := config.get(section, "worktree", fallback=None)):
                if worktree.startswith('"'):
                    worktree = json.loads(worktree)
                return (gitdir / worktree).resolve()
    except (configparser.Error, OSError, RuntimeError, ValueError):
        pass
    return gitdir


def _common_checkout(root: Path) -> Path:
    """Resolve a linked worktree to its main checkout using Git's pointer files."""
    marker = root / ".git"
    if marker.is_dir():
        return root
    try:
        with marker.open("rb") as stream:
            pointer = os.fsdecode(stream.read(4096)).rstrip("\r\n")
        target = pointer.removeprefix("gitdir:").removeprefix(" ")
        if not pointer.startswith("gitdir:") or not target:
            return root
        gitdir = (root / target).resolve()
        try:
            with (gitdir / "commondir").open("rb") as stream:
                common = os.fsdecode(stream.read(4096)).rstrip("\r\n")
        except FileNotFoundError:
            common = ""
        common_dir = (gitdir / common).resolve()
        if common and common_dir.name == ".git":
            return common_dir.parent
        return _configured_git_checkout(common_dir)
    except (OSError, RuntimeError, ValueError):
        pass
    return root


def _canonical_project_path(path: str, *, search_git: bool = True) -> str:
    base = Path(path)
    try:
        base = base.resolve()
        root = find_git_root_fast(base) if search_git and base.is_dir() else None
        if root is not None:
            base = _common_checkout(root)
    except (OSError, RuntimeError, ValueError):
        pass
    return str(base)


def resolve_project_identity(
    cwd: str | Path | None,
    worktree: dict[str, Any] | None = None,
    *,
    allow_git: bool = True,
) -> tuple[str | None, str | None]:
    """Return (project_name, project_path) from the worktree base, Git markers, or cwd."""
    raw = _worktree_base(worktree) or (str(cwd) if cwd is not None else "")
    if not raw.strip():
        return None, None
    path = _canonical_project_path(raw, search_git=allow_git)
    return Path(path).name or path, path


_TRANSCRIPT_PATH = Path(".system_generated") / "logs" / "transcript.jsonl"
_TRANSCRIPT_HEADER_BYTES = 16 * 1024
_CONVERSATION_ID_RE = re.compile(r"[A-Za-z0-9_-]+")
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.DOTALL)
_WORKSPACE_LINE_RE = re.compile(
    r"^[ \t]*(?:\[agy-fast startup snapshot\][ \t]*)?(?:workspace|cwd):[ \t]*(.+)$",
    re.IGNORECASE | re.MULTILINE,
)


def resolve_antigravity_brain(data_dir: Path) -> Path:
    """Locate the transcript store alongside plugin_data, or use the default store."""
    override = os.environ.get("ANTIGRAVITY_BRAIN_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    if data_dir.parent.name == "plugin_data":
        sibling = data_dir.parent.parent / "brain"
        if sibling.is_dir():
            return sibling
    return Path.home() / ".gemini" / "antigravity" / "brain"


def _transcript_header(path: Path) -> Iterator[dict[str, Any]]:
    try:
        with path.open("rb", buffering=0) as transcript:
            header = transcript.read(_TRANSCRIPT_HEADER_BYTES)
    except OSError:
        return
    for line in header.splitlines():
        try:
            step = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(step, dict):
            yield step


def _transcript_title(steps: Iterable[dict[str, Any]]) -> str | None:
    for step in steps:
        if step.get("type") == "USER_INPUT":
            content = step.get("content")
            if not isinstance(content, str):
                return None
            request = _USER_REQUEST_RE.search(content)
            if request:
                content = request.group(1)
                lines = content.splitlines()
                for index, line in enumerate(lines):
                    stripped = line.strip()
                    if stripped and not stripped.startswith("Attached context:"):
                        content = "\n".join(lines[index:])
                        break
            title = " ".join(content.split())
            if len(title) > 48:
                return title[:47].rstrip() + "…"
            return title or None
    return None


def read_antigravity_conversation_title(brain: Path, conversation_id: str) -> str | None:
    """Read the first user request in a conversation's transcript header."""
    if not _CONVERSATION_ID_RE.fullmatch(conversation_id):
        return None
    path = brain / conversation_id / _TRANSCRIPT_PATH
    return _transcript_title(_transcript_header(path))


def find_recent_antigravity_conversation(
    brain: Path, project_path: str | None, cwd: Path
) -> tuple[str, str | None] | None:
    """Return the only recent transcript whose system context matches the workspace."""
    workspace_paths = {cwd}
    if project_path:
        workspace_paths.add(Path(project_path))
    paths = {os.path.normcase(str(path)) for path in workspace_paths}
    uris = {path.as_uri() for path in workspace_paths if path.is_absolute()}
    cutoff = time.time() - 120
    match = None
    try:
        for folder in brain.iterdir():
            if not _CONVERSATION_ID_RE.fullmatch(folder.name):
                continue
            transcript = folder / _TRANSCRIPT_PATH
            try:
                if transcript.stat().st_mtime < cutoff:
                    continue
            except (FileNotFoundError, NotADirectoryError):
                continue
            steps = list(_transcript_header(transcript))
            for step in steps:
                content = step.get("content")
                if step.get("type") != "SYSTEM_MESSAGE" or not isinstance(content, str):
                    continue
                workspaces = (line.strip() for line in _WORKSPACE_LINE_RE.findall(content))
                if any(os.path.normcase(path) in paths or path in uris for path in workspaces):
                    if match is not None:
                        return None
                    match = (folder.name, _transcript_title(steps))
                    break
    except OSError:
        return None
    return match


def _call_antigravity_conversation_api(
    method: str,
    payload: dict[str, Any],
    *,
    timeout: float = 2.0,
) -> dict[str, Any] | None:
    """Best-effort call to Antigravity's local ConversationService over Connect HTTP+JSON."""
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    if not csrf or not ls_addr:
        return None
    url = f"http://{ls_addr}/product.v1.ConversationService/{method}"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
        method="POST",
    )
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def extract_conversation_info(conv: dict[str, Any]) -> dict[str, Any]:
    """Normalize a ConversationService Conversation object into compact metadata."""
    cid = str(conv.get("id") or "").strip() or None
    meta = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}
    ann = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
    st = conv.get("state") if isinstance(conv.get("state"), dict) else {}
    raw_title = ann.get("title") or st.get("summary") or ""
    title = str(raw_title).strip() or None
    project_id = str(meta.get("projectId") or "").strip() or None
    run_state = str(st.get("runState") or "").strip() or None
    update_time = str(st.get("updateTime") or "").strip() or None
    return {
        "conversation_id": cid,
        "conversation_title": title,
        "project_id": project_id,
        "run_state": run_state,
        "update_time": update_time,
    }


def fetch_antigravity_conversation(
    conversation_id: str,
    *,
    timeout: float = 2.0,
) -> dict[str, Any] | None:
    """Fetch a single Antigravity conversation's title and projectId via ConversationService."""
    cid = conversation_id.strip()
    if not cid:
        return None
    data = _call_antigravity_conversation_api(
        "GetConversation", {"conversationId": cid}, timeout=timeout
    )
    if not isinstance(data, dict) or not data.get("id"):
        return None
    return extract_conversation_info(data)


def list_antigravity_conversations(
    *,
    page_size: int = 20,
    timeout: float = 2.0,
) -> list[dict[str, Any]]:
    """List recent interactive Antigravity conversations via ConversationService."""
    data = _call_antigravity_conversation_api(
        "ListConversations",
        {"pageSize": page_size, "includeArchived": False},
        timeout=timeout,
    )
    if not isinstance(data, dict):
        return []
    raw_list = data.get("conversations")
    if not isinstance(raw_list, list):
        return []
    return [extract_conversation_info(c) for c in raw_list if isinstance(c, dict)]


class PanelStateSyncer:
    """Best-effort atomic sync of live CLI run progress into the MCP panel runs directory."""

    def __init__(self, runs_dir: Path, meta: dict[str, Any]) -> None:
        self.run_id = str(meta["run_id"])
        self.state_path = runs_dir / self.run_id / "state.json"
        self.summary_path = runs_dir / self.run_id / "summary.json"
        self.cancel_marker = self.state_path.parent / ".cancelled"
        self.started_at = float(meta.get("started_at") or time.time())
        self.events: list[dict[str, Any]] = []
        self.seq = 0
        self.state: dict[str, Any] = {
            "run_id": self.run_id,
            "source": "cli",
            "wrapper_pid": os.getpid(),
            "pid": None,
            "ok": False,
            "status": "running",
            "cwd": meta.get("cwd"),
            "project_name": meta.get("project_name"),
            "project_path": meta.get("project_path"),
            "project_id": meta.get("project_id"),
            "conversation_id": meta.get("conversation_id"),
            "conversation_title": meta.get("conversation_title"),
            "mode": meta.get("mode"),
            "config_mode": meta.get("config_mode"),
            "model": meta.get("model"),
            "effort": meta.get("effort"),
            "prompt_preview": str(meta.get("prompt") or "")[:180],
            "started_at": self.started_at,
            "finished_at": None,
            "elapsed_sec": 0.0,
            "duration_sec": None,
            "exit_code": None,
            "session_id": None,
            "resume_session_id": meta.get("resume_session_id"),
            "resumed": meta.get("resumed", False),
            "fork_from_session_id": meta.get("fork_from_session_id"),
            "tokens_used": None,
            "usage": None,
            "changed_files": [],
            "worktree": meta.get("worktree"),
            "result": None,
            "error": None,
            "log_file": meta.get("log_file"),
            "output_file": meta.get("output_file"),
        }
        if meta.get("config_note"):
            self.state["config_note"] = meta["config_note"]

    def write(self) -> None:
        try:
            if self.state.get("status") == "running" and self.cancel_marker.is_file():
                return
            if self.state["duration_sec"] is None:
                self.state["elapsed_sec"] = round(max(0.0, time.time() - self.started_at), 2)
            payload = {
                **self.state,
                "events": self.events,
                "seq": self.seq,
            }
            atomic_write_json(self.summary_path, self.state, indent=None)
            atomic_write_json(self.state_path, payload, indent=None)
        except OSError:
            pass

    def append_event(self, payload: dict[str, Any]) -> None:
        self.seq += 1
        payload["seq"] = self.seq
        payload.setdefault("ts", round(max(0.0, time.time() - self.started_at), 2))
        self.events.append(payload)

    def was_cancelled_externally(self) -> bool:
        try:
            data_dir = self.state_path.parent.parent.parent
            checked = run_snapshot_paths(data_dir, self.run_id)
            if checked is None:
                return False
            if ".cancelled" in checked[1]:
                return True
            data = read_run_snapshot(data_dir, self.run_id, with_events=True)
            return data is not None and data["status"] == "cancelled"
        except (OSError, ValueError):
            return False


def emit_progress(quiet: bool, message: str) -> None:
    """Print a live progress line to stderr unless `--quiet` is enabled."""
    if not quiet:
        print(f"[codex] {message}", file=sys.stderr, flush=True)


def sanitize_command_for_meta(cmd: list[str], has_prompt: bool) -> list[str]:
    """Redact potential secret `-c` values and prompt text before storing/printing metadata."""
    redacted: list[str] = []
    i = 0
    last_idx = len(cmd) - 1 if has_prompt else len(cmd)
    while i < last_idx:
        tok = cmd[i]
        if tok == "-c" and i + 1 < last_idx:
            arg = cmd[i + 1]
            key = arg.split("=", 1)[0]
            key_part = key.rsplit(".", 1)[-1].strip('"')
            if key == "shell_environment_policy.set" or (
                SENSITIVE_KEY_PATTERN.search(key_part) and key_part != "tool_output_token_limit"
            ):
                redacted.extend(["-c", f'{key}="<redacted>"'])
            else:
                redacted.extend(["-c", arg])
            i += 2
            continue
        redacted.append(tok)
        i += 1
    if has_prompt:
        redacted.append("<prompt>")
    return redacted


def check_resume_add_dir(exec_command: tuple[str, ...], cwd: Path) -> None:
    """Check the parent exec option in resume's actual argument order."""
    try:
        probe = subprocess.run(
            [*exec_command, "--add-dir", str(cwd), "resume", "--help"],
            cwd=str(cwd),
            env=build_exec_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Could not check Codex resume support for --add-dir: {exc}") from exc
    if probe.returncode != 0:
        raise ValueError(
            "This Codex CLI does not accept --add-dir with exec resume. "
            "Upgrade Codex or start a new run with the extra directories."
        )


def inherited_mcp_disable_overrides(codex_home: Path) -> list[str]:
    """Disable inherited servers while respecting worker-specific server definitions."""
    base, base_error = load_toml_file(codex_home / "config.toml")
    worker, worker_error = load_toml_file(codex_home / "worker.config.toml")
    inherited = base.get("mcp_servers", {})
    worker_servers = worker.get("mcp_servers", {})
    if base_error or worker_error or not isinstance(inherited, dict) or not isinstance(worker_servers, dict):
        return []

    overrides = []
    for name, server in inherited.items():
        # Codex splits CLI override paths on dots, including dots in quoted keys.
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name) or not isinstance(server, dict):
            continue
        transports = server.keys() & {"command", "url"}
        if len(transports) != 1:
            continue
        transport = server[next(iter(transports))]
        if not isinstance(transport, str) or not transport.strip():
            continue
        worker_server = worker_servers.get(name)
        if isinstance(worker_server, dict) and worker_server.keys() & {"enabled", "command", "url"}:
            continue
        overrides.append(f"mcp_servers.{name}.enabled=false")
    return overrides


def append_codex_flags(
    cmd: list[str],
    args: argparse.Namespace,
    cwd: Path,
    output_file: Path,
    *,
    config_mode: str,
    codex_home: Path,
    sandbox: str,
    allow_ephemeral: bool,
    allow_schema: bool,
    allow_extra_dirs: bool,
    allow_search: bool,
    allow_json: bool,
    check_git: bool,
    resume: bool = False,
) -> dict[str, Any]:
    """Append Codex CLI flags consistently across `exec`, `resume`, `fork`, and `review`."""
    isolated_meta: dict[str, Any] = {}
    worker_profile_path = codex_home / "worker.config.toml"
    extra_dirs = getattr(args, "add_dir", None) or []
    if extra_dirs:
        if sandbox != "workspace-write" or not allow_extra_dirs:
            raise ValueError("Extra writable directories require a workspace-write task.")
        if resume:
            check_resume_add_dir(tuple(cmd), cwd)

    if config_mode == "isolated":
        cmd.append("--ignore-user-config")
        overrides, isolated_meta = collect_isolated_overrides(
            codex_home,
            sandbox=sandbox,
            cli_model=args.model,
            cli_effort=args.effort,
        )
        for key, val in overrides:
            cmd.extend(["-c", f"{key}={to_toml_literal(val)}"])
    elif config_mode == "profile":
        if worker_profile_path.is_file():
            cmd.extend(["-p", "worker"])
        for override in inherited_mcp_disable_overrides(codex_home):
            cmd.extend(["-c", override])
        if args.model:
            cmd.extend(["-m", args.model])
        if args.effort:
            cmd.extend(["-c", f'model_reasoning_effort="{args.effort}"'])
    else:  # inherit
        if args.model:
            cmd.extend(["-m", args.model])
        if args.effort:
            cmd.extend(["-c", f'model_reasoning_effort="{args.effort}"'])

    if config_mode != "isolated":
        cmd.extend(["-c", 'approval_policy="never"'])
    cmd.extend(["-s", sandbox])
    if allow_search and args.search:
        try:
            exec_idx = cmd.index("exec")
            cmd.insert(exec_idx, "--search")
        except ValueError:
            cmd.append("--search")
    cmd.extend(["-C", str(cwd)])
    for extra_dir in extra_dirs:
        cmd.extend(["--add-dir", str(extra_dir)])
    if check_git and find_git_root_fast(cwd) is None:
        cmd.append("--skip-git-repo-check")
    if allow_ephemeral and not args.persist:
        cmd.append("--ephemeral")
    if allow_schema and not args.raw and DEFAULT_SCHEMA.is_file():
        cmd.extend(["--output-schema", str(DEFAULT_SCHEMA)])
    if allow_json:
        cmd.append("--json")
    cmd.extend(["-o", str(output_file)])
    return isolated_meta


def feed_codex_prompt(proc: subprocess.Popen[str], prompt: str) -> threading.Thread:
    """Send the prompt without blocking the caller's stdout reader."""
    stdin = proc.stdin
    assert stdin is not None

    def write_prompt() -> None:
        try:
            with stdin:
                stdin.buffer.write(prompt.encode("utf-8"))
        except OSError as exc:
            # Windows can report EINVAL if the child closed its end of the pipe.
            if not isinstance(exc, BrokenPipeError) and exc.errno != errno.EINVAL:
                raise

    writer = threading.Thread(target=write_prompt, daemon=True)
    writer.start()
    return writer


def windows_sandbox_guidance(codex_home: Path) -> str:
    log_path = codex_home / ".sandbox" / "sandbox.log"
    return (
        f"Check the [windows] sandbox setting for CODEX_HOME={codex_home}. "
        "Run codex doctor from the same Windows account and environment as Antigravity. "
        f"Inspect {log_path} if present."
    )


def windows_write_diagnostic(log_text: str, *, sandbox: str) -> str | None:
    if os.name == "nt" and sandbox == "workspace-write" and re.search(
        r"access (?:is )?denied|permission denied|unauthorizedaccess|read.only file system"
        r"|(?:os|win32) error 5\b|sandbox (?:setup|initialization) failed",
        log_text,
        re.IGNORECASE,
    ):
        return windows_sandbox_guidance(get_codex_home())
    return None


def run_codex(
    cmd: list[str],
    log_file: Path,
    output_file: Path,
    timeout: int | None,
    *,
    quiet: bool,
    fallback_model: str | None = None,
    panel_meta: dict[str, Any] | None = None,
    cwd: Path | None = None,
    stdin_prompt: str | None = None,
    sandbox: str = "read-only",
    resume_session_id: str | None = None,
    resumed: bool = False,
    fork_from_session_id: str | None = None,
    codex_argv_prefix: list[str] | None = None,
) -> dict[str, object]:
    """Execute Codex CLI via Popen, stream milestones to stderr, and capture structured telemetry."""
    env = build_exec_env()
    codex_home = usage_codex_home({"codex_home": env.get("CODEX_HOME")}, get_codex_home())
    start = time.monotonic()
    started_at = time.time()
    rollouts = usage_rollouts(codex_home, get_shared_runs_dir().parent)
    baseline_id = resume_session_id or fork_from_session_id
    baseline = rollouts.baseline(baseline_id, started_at) if baseline_id else None
    timed_out = False
    log_lines: list[str] = []

    syncer = PanelStateSyncer(get_shared_runs_dir(), panel_meta) if panel_meta is not None else None
    ephemeral = "--ephemeral" in cmd
    if syncer is not None:
        syncer.state.update(
            codex_home=str(codex_home), ephemeral=ephemeral, usage_baseline=baseline,
            resume_session_id=resume_session_id, resumed=resumed, fork_from_session_id=fork_from_session_id,
        )
    effective_cwd = cwd or (Path(str(panel_meta["cwd"])) if panel_meta and panel_meta.get("cwd") else None)

    session_id: str | None = None
    last_agent_message = ""
    changed_files: list[str] = []
    stream_usage = UsageStream()
    stream_error = None

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if stdin_prompt is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        cwd=str(effective_cwd) if effective_cwd is not None else None,
        env=env,
        start_new_session=(os.name != "nt"),
    )
    if syncer is not None:
        syncer.state["pid"] = proc.pid
        syncer.write()

    timeout_lock = threading.Lock()
    last_activity_at = time.monotonic()
    stop_watchdog = threading.Event()
    is_json_stream = "--json" in cmd

    def touch_activity() -> None:
        nonlocal last_activity_at
        with timeout_lock:
            last_activity_at = time.monotonic()
        if syncer is not None:
            syncer.state["last_activity_at"] = time.time()

    watchdog_thread: threading.Thread | None = None
    if timeout and timeout > 0:
        def _watchdog() -> None:
            nonlocal timed_out
            while not stop_watchdog.is_set():
                with timeout_lock:
                    remaining = (last_activity_at + timeout) - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    emit_progress(
                        quiet,
                        f"idle timeout after {timeout}s since last command/event; terminating process",
                    )
                    terminate_process_group(proc)
                    if not stop_watchdog.wait(5.0) and proc.poll() is None:
                        kill_process_group(proc)
                    return
                stop_watchdog.wait(min(remaining, 1.0))

        watchdog_thread = threading.Thread(target=_watchdog, daemon=True)
        watchdog_thread.start()

    prompt_writer = feed_codex_prompt(proc, stdin_prompt) if stdin_prompt is not None else None
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            log_lines.append(raw_line)
            stripped = raw_line.strip()
            if not stripped:
                continue

            if not is_json_stream:
                touch_activity()

            if stripped.startswith("{"):
                try:
                    event = json.loads(stripped)
                except json.JSONDecodeError:
                    event = None
                if isinstance(event, dict):
                    etype = event.get("type")
                    observed_usage = stream_usage.observe(event)
                    active = etype in PROGRESS_EVENTS or observed_usage
                    if active:
                        touch_activity()
                    if observed_usage and syncer is not None:
                        syncer.state.update(stream_usage.fields())
                        syncer.write()
                    if active:
                        if is_reconnect_error(stream_error):
                            stream_error = None
                            if syncer is not None:
                                syncer.state["error"] = None
                                syncer.write()
                    if etype == "thread.started":
                        tid = event.get("thread_id")
                        if isinstance(tid, str) and tid:
                            session_id = tid
                            emit_progress(quiet, f"session={tid}")
                            if syncer is not None:
                                syncer.state["session_id"] = tid
                                syncer.append_event({"kind": "session", "session_id": tid})
                                syncer.write()
                    elif etype in ("item.started", "item.completed"):
                        item = event.get("item") or {}
                        item_id = str(item.get("id") or "")
                        itype = str(item.get("type") or "")
                        if itype == "command_execution":
                            raw_cmd = str(item.get("command") or "")
                            cmd_txt = truncate_text(raw_cmd, 100)
                            if etype == "item.started":
                                emit_progress(quiet, f"run: {cmd_txt}")
                            else:
                                emit_progress(quiet, f"done (exit={item.get('exit_code')}): {cmd_txt}")
                            if syncer is not None:
                                syncer.append_event(
                                    {
                                        "kind": "command",
                                        "item_id": item_id,
                                        "command": raw_cmd,
                                        "display_command": strip_shell_wrapper(raw_cmd),
                                        "status": str(item.get("status") or ""),
                                        "exit_code": item.get("exit_code"),
                                        "output": str(item.get("aggregated_output") or "")[:12000],
                                    }
                                )
                                syncer.write()
                        elif itype == "file_change":
                            if etype == "item.completed":
                                emit_progress(quiet, itype)
                            changes = item.get("changes") or []
                            norm_changes = [
                                {
                                    "path": str(c.get("path") or ""),
                                    "kind": str(c.get("kind") or "modify"),
                                }
                                for c in changes
                                if isinstance(c, dict)
                            ]
                            merge_unique_paths(
                                changed_files,
                                [
                                    normalize_workspace_path(nc["path"], effective_cwd)
                                    for nc in norm_changes
                                ],
                            )
                            if syncer is not None:
                                syncer.state["changed_files"] = list(changed_files)
                                syncer.append_event(
                                    {
                                        "kind": "file_change",
                                        "item_id": item_id,
                                        "status": str(item.get("status") or ""),
                                        "changes": norm_changes,
                                    }
                                )
                                syncer.write()
                        elif itype == "agent_message" and etype == "item.completed":
                            txt = item.get("text")
                            if isinstance(txt, str):
                                last_agent_message = txt
                                if syncer is not None and txt.strip() and not is_structured_handoff_text(txt):
                                    syncer.append_event(
                                        {
                                            "kind": "commentary",
                                            "item_id": item_id,
                                            "text": txt.strip(),
                                        }
                                    )
                                    syncer.write()
                        elif etype == "item.completed" and itype:
                            emit_progress(quiet, itype)
                    elif etype == "turn.completed":
                        emit_progress(quiet, "turn done")
                        if syncer is not None:
                            syncer.append_event({"kind": "turn_done"})
                            syncer.write()
                    elif etype in ("error", "turn.failed"):
                        err_obj = event.get("error")
                        msg = (
                            event.get("message")
                            or (err_obj.get("message") if isinstance(err_obj, dict) else None)
                            or stripped
                        )
                        emit_progress(quiet, f"error: {truncate_text(str(msg), 160)}")
                        if not is_reconnect_error(msg) or not stream_error:
                            stream_error = str(msg)
                        if syncer is not None:
                            syncer.state["error"] = stream_error
                            syncer.append_event(reconnect_notice(str(msg)))
                            syncer.write()
                    continue

            if is_reconnect_error(stripped):
                stream_error = stream_error or stripped
                if syncer is not None:
                    syncer.state["error"] = stream_error
                    syncer.append_event(reconnect_notice(stripped))
                    syncer.write()
            elif "ERROR" in stripped or "fatal" in stripped.lower():
                emit_progress(quiet, truncate_text(stripped, 160))
                if syncer is not None:
                    syncer.append_event({"kind": "log", "text": stripped})
                    syncer.write()
            elif not is_json_stream and is_reconnect_error(stream_error):
                stream_error = None
                if syncer is not None:
                    syncer.state["error"] = None
                    syncer.write()

        if timed_out and proc.poll() is None:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                kill_process_group(proc)
                proc.wait()
        else:
            proc.wait()
    finally:
        stop_watchdog.set()
        if proc.stdout is not None:
            proc.stdout.close()
        if watchdog_thread is not None:
            watchdog_thread.join(timeout=2.0)
        if prompt_writer is not None:
            prompt_writer.join(timeout=2.0)

    if timed_out:
        log_lines.append(
            f"\n[codex_run] Timed out after {timeout}s of inactivity (since last command/event)\n"
        )

    exit_code = 124 if timed_out else (proc.returncode if proc.returncode is not None else 1)
    duration_sec = round(time.monotonic() - start, 2)
    combined_log = "".join(log_lines)
    log_file.write_text(combined_log, encoding="utf-8")
    diagnostic = windows_write_diagnostic(combined_log, sandbox=sandbox)
    if exit_code == 2:
        stream_error, diagnostic = codex_cli_parse_error(combined_log, codex_argv_prefix or cmd[:1], env)
    if diagnostic:
        emit_progress(quiet, diagnostic)
        if syncer is not None:
            syncer.append_event({"kind": "log", "text": diagnostic})
            syncer.state["diagnostic"] = diagnostic

    raw_output = output_file.read_text(encoding="utf-8").strip() if output_file.is_file() else ""
    if not raw_output and last_agent_message:
        raw_output = last_agent_message.strip()

    parsed_result: object = raw_output
    if raw_output:
        try:
            parsed_result = json.loads(raw_output)
        except json.JSONDecodeError:
            parsed_result = raw_output

    if isinstance(parsed_result, dict) and isinstance(parsed_result.get("changed_files"), list):
        merge_unique_paths(
            changed_files,
            [
                normalize_workspace_path(str(p), effective_cwd)
                for p in parsed_result["changed_files"]
                if isinstance(p, str)
            ],
        )

    fallback = parse_telemetry(combined_log)
    resolved_session = session_id or fallback["session_id"]
    resolved_model = fallback["model"] or fallback_model
    finished_at = time.time()
    cancelled = syncer is not None and syncer.was_cancelled_externally()
    final_status = "cancelled" if cancelled else ("done" if exit_code == 0 and not timed_out else "error")
    usage = run_usage_updates({
        "run_id": syncer.run_id if syncer is not None else None,
        "started_at": syncer.started_at if syncer is not None else started_at,
        "finished_at": finished_at,
        "status": final_status,
        "exit_code": exit_code,
        "session_id": resolved_session,
        "codex_home": str(codex_home),
        "ephemeral": ephemeral,
        "resume_session_id": resume_session_id,
        "resumed": resumed,
        "fork_from_session_id": fork_from_session_id,
        "usage_cumulative_total": fallback["tokens_used"],
        "usage_baseline": baseline,
        **stream_usage.fields(),
    }, syncer.state_path.parent.parent.parent if syncer is not None else None)
    usage = {"tokens_used": None, **usage}

    error = stream_error
    if cancelled:
        error = "Cancelled by user."
    elif final_status == "done":
        if is_reconnect_error(error):
            error = None
    elif not error or is_reconnect_error(error):
        error = (
            f"Timed out after {timeout}s of inactivity (since last command/event)"
            if timed_out else f"codex exited with code {exit_code}"
        )
    if syncer is not None:
        syncer.state.update(
            {
                "pid": None,
                "ok": final_status == "done",
                "status": final_status,
                "model": resolved_model,
                "finished_at": finished_at,
                "duration_sec": duration_sec,
                "elapsed_sec": duration_sec,
                "exit_code": exit_code,
                "session_id": resolved_session,
                **usage,
                "changed_files": list(changed_files),
                "result": parsed_result,
                "error": error,
            }
        )
        syncer.write()
        append_usage_ledger(
            syncer.state_path.parent.parent.parent,
            build_usage_record(syncer.state, source="cli"),
        )

    summary: dict[str, object] = {
        "ok": exit_code == 0 and not timed_out,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_sec": duration_sec,
        "model": resolved_model,
        "session_id": resolved_session,
        **{key: usage[key] for key in ("tokens_used", "usage", "usage_accounting") if key in usage},
        "changed_files": list(changed_files),
        "result": parsed_result,
        "output_file": str(output_file),
        "log_file": str(log_file),
    }
    if diagnostic:
        summary["diagnostic"] = diagnostic
    if error:
        summary["error"] = error
    return summary


def normalize_usage(raw: object) -> dict[str, int] | None:
    if not isinstance(raw, dict) or not any(field in raw for field in USAGE_FIELDS):
        return None
    try:
        usage = {field: int(raw.get(field) or 0) for field in USAGE_FIELDS}
    except (ValueError, TypeError, OverflowError):
        return None
    return usage if all(value >= 0 for value in usage.values()) else None


def _token_total(usage: dict[str, int]) -> int:
    return usage["input_tokens"] + usage["output_tokens"]


def _sum_usage(entries: Iterable[dict[str, int]]) -> dict[str, int]:
    totals = dict.fromkeys(USAGE_FIELDS, 0)
    for usage in entries:
        for field in USAGE_FIELDS:
            totals[field] += usage[field]
    return totals


def _rollout_timestamp(raw: object) -> float | None:
    if isinstance(raw, str):
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return parsed.timestamp() if parsed.tzinfo is not None else None
        except (ValueError, OverflowError, OSError):
            pass
    return None


class UsageResponse(NamedTuple):
    response_id: str
    timestamp: float
    usage: dict[str, int]


class TurnResponse(NamedTuple):
    turn_id: str | None
    response: UsageResponse
    cumulative: dict[str, int] | None


class RolloutUsage(NamedTuple):
    created_at: float | None
    parent_id: str | None
    parent_offset: int | None
    turns: dict[str, float]
    responses: list[TurnResponse]
    cumulative: list[tuple[float, int, dict[str, int], str | None]]


class UsageStream:
    """Retain the usage telemetry emitted by this invocation, including ephemeral runs."""

    def __init__(self) -> None:
        self.turn_ids: set[str] = set()
        self.responses: dict[str, UsageResponse] = {}
        self.snapshots: list[tuple[float, dict[str, int]]] = []

    def observe(self, event: dict[str, Any]) -> bool:
        payload = event.get("payload")
        data = payload if isinstance(payload, dict) else event
        kind = data.get("type") or event.get("type")
        turn_id = data.get("turn_id")
        if kind in ("turn.started", "turn.completed", "turn.failed", "task_started") and isinstance(turn_id, str):
            self.turn_ids.add(turn_id)
        response = data.get("response") if kind == "response.completed" else data
        if not isinstance(response, dict):
            return False
        if kind in ("token_usage_record", "response.completed"):
            response_id = response.get("response_id") or response.get("id")
            raw_usage = response.get("usage")
            if kind == "response.completed" and isinstance(raw_usage, dict):
                input_details = raw_usage.get("input_tokens_details")
                output_details = raw_usage.get("output_tokens_details")
                raw_usage = {
                    "cached_input_tokens": input_details.get("cached_tokens") if isinstance(input_details, dict) else None,
                    "reasoning_output_tokens": output_details.get("reasoning_tokens") if isinstance(output_details, dict) else None,
                    **raw_usage,
                }
            usage = normalize_usage(raw_usage)
            if not isinstance(response_id, str) or not response_id or usage is None:
                return False
            timestamp = _rollout_timestamp(event.get("timestamp")) or time.time()
            self.responses.setdefault(response_id, UsageResponse(response_id, timestamp, usage))
            if (cumulative := normalize_usage(response.get("thread_token_usage"))) is not None:
                self.snapshots.append((timestamp, cumulative))
            if isinstance(turn_id, str):
                self.turn_ids.add(turn_id)
            return True
        if kind == "token_count":
            info = data.get("info")
            usage = normalize_usage(info.get("total_token_usage")) if isinstance(info, dict) else None
        elif kind in ("turn.completed", "turn.failed"):
            usage = normalize_usage(data.get("usage"))
        else:
            return kind in ("turn.started", "task_started") and isinstance(turn_id, str)
        if usage is None:
            return False
        timestamp = _rollout_timestamp(event.get("timestamp")) or time.time()
        self.snapshots.append((timestamp, usage))
        return True

    def fields(self) -> dict[str, Any]:
        return {
            "usage_turn_ids": sorted(self.turn_ids),
            "usage_stream_responses": [list(item) for item in self.responses.values()],
            "usage_stream_snapshots": [list(item) for item in self.snapshots],
            "usage_cumulative": self.snapshots[-1][1] if self.snapshots else None,
        }


def _prefix_boundary_digest(stream: BinaryIO, offset: int) -> str | None:
    """Sample up to 4 KiB from each end of the committed prefix."""
    first = min(offset, 4096)
    tail = max(first, offset - 4096)
    digest = hashlib.sha256()
    for start, end in ((0, first), (tail, offset)):
        stream.seek(start)
        remaining = end - start
        while remaining:
            block = stream.read1(remaining)
            if not block:
                return None
            digest.update(block)
            remaining -= len(block)
    return digest.hexdigest()


@lru_cache(maxsize=192)
def _read_usage_rollout(
    path: Path, stamp: tuple[int, ...], session_id: str, boundary: str | None = None,
) -> RolloutUsage | None:
    """Read a fixed prefix so appends during a scan are picked up next time."""
    with path.open("rb") as stream:
        result, _, _ = _scan_usage_rollout(stream, stamp[2], session_id)
    return result


class _UsageSnapshotStopped(Exception):
    """Unwind a stopped refresh without publishing partial state."""


def _check_usage_snapshot_stop(stop: threading.Event | None) -> None:
    if stop is not None and stop.is_set():
        raise _UsageSnapshotStopped


def _scan_usage_rollout(
    stream: BinaryIO, size: int, session_id: str, offset: int = 0, prefix: RolloutUsage | None = None,
    *, stop: threading.Event | None = None,
) -> tuple[RolloutUsage | None, RolloutUsage | None, int]:
    turns = dict(prefix.turns) if prefix else {}
    responses = list(prefix.responses) if prefix else []
    cumulative = list(prefix.cumulative) if prefix else []
    created_at = prefix.created_at if prefix else None
    parent_id = prefix.parent_id if prefix else None
    parent_offset = prefix.parent_offset if prefix else None
    provisional = None
    committed = offset
    stream.seek(offset)
    while offset < size:
        _check_usage_snapshot_stop(stop)
        line = stream.readline(size - offset)
        if not line:
            break
        offset += len(line)
        if line.endswith(b"\n"):
            committed = offset
        else:
            provisional = RolloutUsage(
                created_at, parent_id, parent_offset, dict(turns), list(responses), list(cumulative)
            )
        if not any(kind in line for kind in (
            b'"session_meta"', b'"task_started"', b'"token_usage_record"', b'"token_count"',
        )):
            continue
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(event, dict) or not isinstance(payload := event.get("payload"), dict):
            continue
        timestamp = _rollout_timestamp(event.get("timestamp"))
        if timestamp is None:
            continue
        kind = event.get("type")
        usage = None
        turn_id = payload.get("turn_id")
        turn_id = turn_id if isinstance(turn_id, str) else None
        if kind == "session_meta":
            if (payload.get("id") or payload.get("session_id")) != session_id:
                return None, None, 0
            created_at = _rollout_timestamp(payload.get("timestamp")) or timestamp
            history = payload.get("history_base")
            history = history if isinstance(history, dict) else {}
            parent = payload.get("forked_from_id") or history.get("thread_id")
            parent_id = parent if isinstance(parent, str) else None
            end_offset = history.get("end_byte_offset")
            parent_offset = end_offset if type(end_offset) is int and end_offset > 0 else None
        elif kind == "token_usage_record":
            owner = payload.get("thread_id") or payload.get("session_id")
            if owner != session_id:
                continue
            response_id = payload.get("response_id")
            response_usage = normalize_usage(payload.get("usage"))
            if isinstance(response_id, str) and response_id and response_usage is not None:
                responses.append(TurnResponse(
                    turn_id,
                    UsageResponse(response_id, timestamp, response_usage),
                    normalize_usage(payload.get("turn_token_usage")),
                ))
            usage = normalize_usage(payload.get("thread_token_usage"))
        elif kind == "event_msg":
            if payload.get("type") == "task_started" and isinstance(payload.get("turn_id"), str):
                turns.setdefault(payload["turn_id"], timestamp)
            if payload.get("type") == "token_count" and isinstance(info := payload.get("info"), dict):
                usage = normalize_usage(info.get("total_token_usage"))
        if usage is not None:
            cumulative.append((timestamp, offset, usage, turn_id))
    if created_at is None:
        return None, None, 0
    result = RolloutUsage(created_at, parent_id, parent_offset, turns, responses, cumulative)
    checkpoint = provisional or result
    return result, checkpoint if checkpoint.created_at is not None else None, committed


def _decode_rollout(raw: list[Any]) -> RolloutUsage:
    created, parent, parent_offset, turns, responses, cumulative = raw
    return RolloutUsage(
        created, parent, parent_offset, turns,
        [TurnResponse(turn, UsageResponse(*response), sample) for turn, response, sample in responses],
        cumulative,
    )


def _file_fingerprint(stat: os.stat_result) -> list[int]:
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def _fingerprint(path: Path) -> list[int] | None:
    try:
        return _file_fingerprint(path.stat())
    except OSError:
        return None


def _same_or_grown(before: list[int] | None, after: list[int] | None) -> bool:
    return bool(before and after and (before == after or (before[:2] == after[:2] and before[2] < after[2])))


def _rollout_index_stamp(directory: Path) -> int:
    try:
        return directory.stat().st_mtime_ns
    except OSError:
        return 0


@lru_cache(maxsize=24)
def _usage_rollout_index(
    home: Path, stamp: tuple[int, ...], epoch: int
) -> dict[str, list[Path]]:
    return _scan_usage_rollout_index(home)


def _iter_usage_rollout_files(directory: Path, stop: threading.Event | None) -> Iterator[Path]:
    if stop is None:
        yield from directory.rglob("rollout-*.jsonl")
        return
    for root, _, files in os.walk(directory):
        _check_usage_snapshot_stop(stop)
        for name in files:
            _check_usage_snapshot_stop(stop)
            path = Path(root) / name
            if path.match("rollout-*.jsonl"):
                yield path


def _scan_usage_rollout_index(home: Path, stop: threading.Event | None = None) -> dict[str, list[Path]]:
    paths: dict[str, list[Path]] = {}
    for directory in ("sessions", "archived_sessions"):
        for path in _iter_usage_rollout_files(home / directory, stop):
            match = re.fullmatch(r"rollout-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-(.+)", path.stem)
            if match:
                paths.setdefault(match[1], []).append(path)
    return paths


def _usage_delta(current: dict[str, int], previous: dict[str, int]) -> dict[str, int]:
    return {field: current[field] - previous[field] for field in USAGE_FIELDS}


def _snapshot_deltas(
    baseline: dict[str, int], snapshots: Iterable[tuple[float, dict[str, int]]]
) -> list[tuple[float, dict[str, int]]] | None:
    steps = []
    for timestamp, cumulative in snapshots:
        delta = _usage_delta(cumulative, baseline)
        if any(value < 0 for value in delta.values()):
            return None
        if any(delta.values()):
            steps.append((timestamp, delta))
        baseline = cumulative
    return steps


def _missing_usage_steps(
    steps: list[tuple[float, dict[str, int]]], responses: Iterable[UsageResponse],
    missing: dict[str, int],
) -> list[tuple[float, dict[str, int]]]:
    """Use snapshot days for missing tokens where the per-day counters can be reconciled."""
    by_day: dict[date, tuple[float, dict[str, int]]] = {}
    for timestamp, usage in steps:
        day = datetime.fromtimestamp(timestamp).date()
        previous = by_day.get(day)
        by_day[day] = (timestamp, _sum_usage((previous[1], usage)) if previous else usage)
    for response in responses:
        day = datetime.fromtimestamp(response.timestamp).date()
        if day not in by_day:
            return [(steps[-1][0], missing)]
        timestamp, usage = by_day[day]
        by_day[day] = (timestamp, _usage_delta(usage, response.usage))
    if any(value < 0 for _, usage in by_day.values() for value in usage.values()):
        return [(steps[-1][0], missing)]
    return [(timestamp, usage) for timestamp, usage in by_day.values() if any(usage.values())]


class UsageRollouts:
    """Attribute response usage to the Codex invocation that produced it."""

    def __init__(
        self, codex_home: Path, cache: dict[str, Any] | None = None, *, stop: threading.Event | None = None,
    ):
        self.codex_home = codex_home
        self.paths: dict[str, list[Path]] | None = None
        self.cache = cache
        self.cached_home = cache.setdefault(str(codex_home), {"sessions": {}}) if cache is not None else None
        self.entries = self.cached_home["sessions"] if self.cached_home is not None else None
        self.loaded: dict[str, RolloutUsage | None] = {}
        self.stop = stop

    def _paths_for(self, session_id: str) -> list[Path]:
        if self.paths is not None:
            return self.paths.get(session_id, [])
        sessions = self.codex_home / "sessions"
        archived = self.codex_home / "archived_sessions"
        if self.cached_home is None:
            today = datetime.now().date()
            recent = [sessions / day.strftime("%Y/%m/%d") for day in (today, today - timedelta(days=1))]
            stamp = tuple(map(_rollout_index_stamp, (sessions, archived, *recent)))
            self.paths = _usage_rollout_index(self.codex_home, stamp, int(time.monotonic() / 2))
        else:
            index = self.cached_home.get("index", {})
            directories = index.get("directories")
            index_current = bool(directories)
            for path, stamp in (directories or {}).items():
                _check_usage_snapshot_stop(self.stop)
                if _fingerprint(Path(path)) != stamp:
                    index_current = False
                    break
            if index_current:
                self.paths = {sid: list(map(Path, paths)) for sid, paths in index["paths"].items()}
            else:
                directories = {}
                for root in (sessions, archived):
                    directories[str(root)] = _fingerprint(root)
                    for path, dirs, _ in os.walk(root):
                        _check_usage_snapshot_stop(self.stop)
                        for child in dirs:
                            directory = Path(path) / child
                            if not directory.is_symlink():
                                directories[str(directory)] = _fingerprint(directory)
                stamp = tuple(value[3] if value else 0 for value in directories.values())
                self.paths = (
                    _usage_rollout_index(self.codex_home, stamp, int(time.monotonic() / 2))
                    if self.stop is None else _scan_usage_rollout_index(self.codex_home, self.stop)
                )
                self.cached_home["index"] = {
                    "directories": directories,
                    "paths": {sid: list(map(str, paths)) for sid, paths in self.paths.items()},
                }
        return self.paths.get(session_id, [])

    def get(self, session_id: object) -> RolloutUsage | None:
        _check_usage_snapshot_stop(self.stop)
        if not isinstance(session_id, str) or not session_id:
            return None
        if self.entries is None:
            for path in self._paths_for(session_id):
                try:
                    stamp = _file_fingerprint(path.stat())
                    boundary = None
                    if os.name == "nt":
                        with path.open("rb") as stream:
                            boundary = _prefix_boundary_digest(stream, stamp[2])
                    rollout = _read_usage_rollout(path, tuple(stamp), session_id, boundary)
                except OSError:
                    continue
                if rollout is not None:
                    return rollout
            return None

        if session_id in self.loaded:
            return self.loaded[session_id]
        saved = self.entries.get(session_id, {})
        result = None
        # Keep the same candidate ordering as the full parser, including after archive moves.
        for path in self._paths_for(session_id):
            _check_usage_snapshot_stop(self.stop)
            try:
                with path.open("rb") as stream:
                    stamp = _file_fingerprint(os.fstat(stream.fileno()))
                    previous = saved.get("fingerprint")
                    moved = bool(previous and saved.get("path") != str(path) and previous[:4] == stamp[:4])
                    offset, prefix, boundary = 0, None, None
                    if moved or _same_or_grown(previous, stamp):
                        old_offset = saved["offset"]
                        boundary = _prefix_boundary_digest(stream, old_offset)
                        if boundary is not None and boundary == saved.get("boundary"):
                            offset, prefix = old_offset, _decode_rollout(saved["usage"])
                    if prefix is not None and stamp[2] == offset:
                        result, checkpoint, committed = prefix, prefix, offset
                    else:
                        result, checkpoint, committed = _scan_usage_rollout(
                            stream, stamp[2], session_id, offset, prefix, stop=self.stop,
                        )
                    if checkpoint is not None and (prefix is None or committed != offset):
                        boundary = _prefix_boundary_digest(stream, committed)
            except OSError:
                continue
            if result is not None:
                if checkpoint is not None and boundary is not None:
                    self.entries[session_id] = dict(
                        path=str(path), fingerprint=stamp, offset=committed, boundary=boundary,
                        usage=saved["usage"] if prefix is not None and committed == offset else checkpoint,
                    )
                else:
                    self.entries.pop(session_id, None)
                break
        else:
            self.entries.pop(session_id, None)
        self.loaded[session_id] = result
        return result

    def baseline(self, session_id: object, before: float) -> dict[str, int] | None:
        rollout = self.get(session_id)
        if rollout:
            return next((
                usage for timestamp, _, usage, _ in reversed(rollout.cumulative) if timestamp < before
            ), None)
        return None

    def account(
        self, run: dict[str, Any], *, next_start: float = float("inf"),
        other_turns: frozenset[str] = frozenset(), overlapping: bool = False,
    ) -> dict[str, Any]:
        start = _parse_record_timestamp(run)
        if start is None:
            return {}
        finished = run.get("finished_at")
        end = finished if isinstance(finished, (int, float)) else float("inf")
        approximate_end = run.get("status") in ("error", "cancelled") and run.get("exit_code") is None
        session_id = run.get("session_id") or run.get("resume_session_id")
        rollout = None if run.get("ephemeral") else self.get(session_id)
        if rollout is None and run.get("usage_accounting_version") == USAGE_ACCOUNTING_VERSION:
            if run.get("usage_accounting") in VERIFIED_USAGE or run.get("usage_accounting") == "partial":
                return {}
        parent_id = (rollout.parent_id if rollout else None) or run.get("fork_from_session_id")
        resumed = bool(run.get("resumed") or run.get("resume_session_id"))
        baseline = normalize_usage(run.get("usage_baseline"))
        samples: list[tuple[float, dict[str, int]]] = []
        response_ids: set[str] = set()
        responses: dict[str, UsageResponse] = {}
        turn_samples: dict[str, list[tuple[float, dict[str, int]]]] = {}
        scoped_turns: set[str] = set()

        if rollout:
            explicit_turns = set(run.get("usage_turn_ids") or ())
            scoped_turns = explicit_turns or {
                turn for turn, timestamp in rollout.turns.items()
                if turn not in other_turns and start <= timestamp < next_start and timestamp <= end
            }
            # Ignore historical IDs even when a replay gives them newer timestamps.
            response_ids.update(r.response_id for _, r, _ in rollout.responses if r.timestamp < start)
            lineage = {session_id}
            parent = self.get(parent_id)
            ancestor_id, ancestor = parent_id, parent
            while ancestor is not None and ancestor_id not in lineage:
                _check_usage_snapshot_stop(self.stop)
                lineage.add(ancestor_id)
                response_ids.update(r.response_id for _, r, _ in ancestor.responses)
                ancestor_id = ancestor.parent_id
                ancestor = self.get(ancestor_id)
            for turn_id, response, turn_cumulative in rollout.responses:
                _check_usage_snapshot_stop(self.stop)
                owned = turn_id in scoped_turns if turn_id in rollout.turns or explicit_turns else (
                    response.timestamp < next_start and turn_id not in other_turns
                )
                if not owned or response.timestamp < start:
                    continue
                if response.timestamp > end and not (approximate_end and turn_id in scoped_turns):
                    continue
                if response.response_id in response_ids:
                    continue
                response_ids.add(response.response_id)
                responses[response.response_id] = response
                if turn_id and turn_cumulative is not None:
                    turn_samples.setdefault(turn_id, []).append((response.timestamp, turn_cumulative))

            prior = [usage for timestamp, _, usage, _ in rollout.cumulative if timestamp < start]
            samples = [
                (timestamp, usage) for timestamp, _, usage, turn_id in rollout.cumulative
                if start <= timestamp <= end and timestamp < next_start and (
                    turn_id is None or turn_id in scoped_turns or turn_id not in rollout.turns
                )
            ]
            resumed = resumed or bool(prior) or (
                rollout.created_at is not None and rollout.created_at < start
            ) or any(timestamp < start for timestamp in rollout.turns.values())
            if prior:
                baseline = prior[-1]
            elif parent and not resumed:
                forked_at = rollout.created_at or start
                baseline = next((
                    usage for timestamp, offset, usage, _ in reversed(parent.cumulative)
                    if timestamp <= forked_at and (rollout.parent_offset is None or offset <= rollout.parent_offset)
                ), baseline)

        for entry in run.get("usage_stream_responses") or ():
            _check_usage_snapshot_stop(self.stop)
            response_id, timestamp, usage = entry
            if response_id not in response_ids:
                responses.setdefault(response_id, UsageResponse(response_id, timestamp, usage))
        if baseline is None and not (resumed or parent_id):
            baseline = dict.fromkeys(USAGE_FIELDS, 0)

        raw_cumulative = normalize_usage(run.get("usage_cumulative"))
        raw_total = run.get("usage_cumulative_total")
        if not rollout and not responses and not run.get("usage_stream_snapshots"):
            if run.get("usage_accounting") in VERIFIED_USAGE:
                return {}
        if not rollout and not responses and "usage_cumulative" not in run:
            # Leave unlinked historical rows intact. A known continuation cannot use its
            # unbaselined raw total as incremental usage.
            if not run.get("usage_accounting") and (resumed or parent_id):
                return {"usage": None, "tokens_used": None, "usage_accounting": "unavailable"}
            return {}

        for timestamp, cumulative in run.get("usage_stream_snapshots") or ():
            _check_usage_snapshot_stop(self.stop)
            # A rollout supplies the canonical sample timestamps. A later stream sample may
            # extend that prefix when the rollout omits a final usage event.
            if not samples or (
                timestamp >= samples[-1][0] and
                all(cumulative[field] >= samples[-1][1][field] for field in USAGE_FIELDS)
            ):
                samples.append((timestamp, cumulative))
        if raw_cumulative is None and not samples and not run.get("usage_accounting"):
            raw_cumulative = normalize_usage(run.get("usage"))
        if raw_cumulative is not None and (
            not samples or (raw_cumulative != samples[-1][1] and all(
                raw_cumulative[field] >= samples[-1][1][field] for field in USAGE_FIELDS
            ))
        ):
            timestamp = finished or (samples[-1][0] if samples else start)
            samples.append((timestamp, raw_cumulative))

        steps = None
        if baseline is not None and samples and not overlapping:
            steps = _snapshot_deltas(baseline, samples)
        if steps is None and scoped_turns and scoped_turns == turn_samples.keys():
            # Thread totals mix parallel turns. Independently cumulative per-turn counters
            # can still establish each owned turn's delta without using the thread counter.
            by_turn = [_snapshot_deltas(dict.fromkeys(USAGE_FIELDS, 0), series)
                       for series in turn_samples.values()]
            if all(series is not None for series in by_turn):
                steps = sorted((step for series in by_turn for step in (series or ())), key=lambda step: step[0])

        if run.get("usage_accounting") in VERIFIED_USAGE and not responses and not steps:
            return {}
        updates: dict[str, Any] = {
            "usage_accounting_version": USAGE_ACCOUNTING_VERSION,
            "usage_cumulative": samples[-1][1] if samples else raw_cumulative,
        }
        if responses or steps is not None:
            detailed = _sum_usage(response.usage for response in responses.values())
            remainder: list[tuple[float, dict[str, int]]] = []
            method = "responses" if responses else "cumulative_delta"
            if steps:
                missing = _usage_delta(_sum_usage(delta for _, delta in steps), detailed)
                if all(value >= 0 for value in missing.values()) and any(missing.values()):
                    remainder = _missing_usage_steps(steps, responses.values(), missing)
                    method = "cumulative_delta"
                elif _token_total(missing) > 0:
                    method = "partial"
            if overlapping and steps is None and responses:
                method = "partial"
            usage = _sum_usage((detailed, *(delta for _, delta in remainder)))
            unattributed = 0
            if baseline is not None and not overlapping and type(raw_total) is int:
                unattributed = max(0, raw_total - _token_total(baseline) - _token_total(usage))
                if unattributed:
                    method = "partial"
            return {
                **updates, "usage": usage, "tokens_used": _token_total(usage) + unattributed,
                "usage_accounting": method,
                "usage_responses": [list(item) for item in responses.values()],
                "usage_steps": [list(item) for item in remainder],
                "usage_unattributed": unattributed,
            }
        if baseline is not None and not overlapping and type(raw_total) is int and raw_total >= _token_total(baseline):
            return {
                **updates, "usage": None, "tokens_used": raw_total - _token_total(baseline),
                "usage_accounting": "unattributed",
            }
        if raw_cumulative is not None or samples or type(raw_total) is int:
            return {**updates, "usage": None, "tokens_used": None, "usage_accounting": "unavailable"}
        return {}


def _project_path_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _usage_project_metadata(summary: dict[str, Any], cache: dict[str, str]) -> dict[str, Any]:
    stored = summary.get("project_path")
    # A canonicalized cwd stays an inference when its ledger row is read back.
    candidates = (
        (_worktree_base(summary.get("worktree")), False),
        (stored, summary.get("project_inferred") is True),
        (summary.get("cwd"), True),
    )
    for raw, inferred in candidates:
        if not isinstance(raw, str) or "\0" in raw or not os.path.isabs(raw):
            continue
        if raw not in cache:
            cache[raw] = _canonical_project_path(raw)
        path = cache[raw]
        name = summary.get("project_name")
        if not (isinstance(name, str) and name.strip() and isinstance(stored, str)
                and _project_path_key(stored) == _project_path_key(path)):
            basename = Path(path).name
            name = basename if basename.strip() else path
        return {"project_path": path, "project_name": name, "project_inferred": inferred}
    return {}


def _project_key(record: dict[str, Any]) -> str:
    path = record.get("project_path")
    return _project_path_key(path) if path else UNKNOWN_PROJECT


def _has_explicit_usage_project(record: dict[str, Any]) -> bool:
    return bool(record.get("project_path")) and record.get("project_inferred") is not True


def _merge_usage_project(
    row: dict[str, Any], preferred: dict[str, Any], fallback: dict[str, Any],
) -> dict[str, Any]:
    project = preferred
    if not preferred.get("project_path") or (
        _has_explicit_usage_project(fallback) and not _has_explicit_usage_project(preferred)
    ):
        project = fallback
    if project.get("project_path"):
        row.update(project_path=project["project_path"], project_name=project["project_name"],
                   project_inferred=project.get("project_inferred") is True)
    return row


def build_usage_record(
    summary: dict[str, Any], *, source: str, project_cache: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build a normalized usage ledger entry from a run summary or persisted state dict."""
    raw_model = summary.get("model")
    model_name = str(raw_model).strip() if isinstance(raw_model, str) and raw_model.strip() else "unknown"
    duration = summary.get("duration_sec")
    if duration is None:
        duration = summary.get("elapsed_sec")
    tokens_used = summary.get("tokens_used")
    return {
        **_usage_project_metadata(summary, project_cache if project_cache is not None else {}),
        **{
            key: summary[key]
            for key in (
                "session_id", "resume_session_id", "fork_from_session_id", "resumed", "exit_code",
                "codex_home", "ephemeral", "usage_repaired", "usage_accounting",
                "usage_accounting_version", "usage_baseline", "usage_cumulative", "usage_cumulative_total",
                "usage_responses", "usage_steps", "usage_turn_ids", "usage_stream_responses",
                "usage_stream_snapshots", "usage_unattributed",
            )
            if key in summary
        },
        "run_id": str(summary.get("run_id") or ""),
        "source": str(summary.get("source") or source),
        "model": model_name,
        "effort": summary.get("effort"),
        "mode": summary.get("mode"),
        "status": str(summary.get("status") or "unknown"),
        "started_at": summary.get("started_at"),
        "finished_at": summary.get("finished_at"),
        "duration_sec": duration,
        "tokens_used": (
            tokens_used
            if isinstance(tokens_used, int) and not isinstance(tokens_used, bool)
            else None
        ),
        "usage": normalize_usage(summary.get("usage")),
    }


def _usage_ledger_lock(data_dir: Path, *, blocking: bool = True) -> Any:
    return _usage_file_lock(data_dir, ".usage_ledger.lock", blocking=blocking)


@contextmanager
def _usage_file_lock(data_dir: Path, name: str, *, blocking: bool = True) -> Iterator[bool]:
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / name).open("a+b") as lock:
        if sys.platform == "win32":
            import msvcrt

            lock.seek(0)
            try:
                mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
                msvcrt.locking(lock.fileno(), mode, 1)
            except OSError as exc:
                if blocking or exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                yield False
                return
            try:
                yield True
            finally:
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            mode = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
            try:
                fcntl.flock(lock, mode)
            except OSError as exc:
                if blocking or exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                yield False
                return
            yield True


def _usage_ledger_line(record: dict[str, Any]) -> bytes:
    return (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def _read_ledger_row(line: bytes) -> dict[str, Any] | None:
    try:
        raw = json.loads(line)
    except (ValueError, UnicodeError):
        return None
    return raw if isinstance(raw, dict) and isinstance(raw.get("run_id"), str) and raw["run_id"] else None


def _prefer_ledger_row(current: dict[str, Any], candidate: dict[str, Any]) -> bool:
    current_repaired = current.get("status") in TERMINAL_STATUSES and current.get("usage_repaired")
    candidate_repaired = candidate.get("status") in TERMINAL_STATUSES and candidate.get("usage_repaired")
    return not current_repaired or bool(candidate_repaired)


def merge_legacy_usage_ledger(source: Path, target: Path) -> None:
    """Merge quiescent legacy history while holding the destination usage locks."""
    legacy_path = source / USAGE_LEDGER_FILENAME
    if not legacy_path.is_file():
        return
    target_path = target / USAGE_LEDGER_FILENAME
    existing = target_path.read_bytes() if target_path.exists() else b""
    rows: dict[str, dict[str, Any]] = {}
    unparsed = []
    project_cache: dict[str, str] = {}
    # Replay legacy first so the destination wins ties, including between repaired rows.
    for index, ledger in enumerate((legacy_path.read_bytes(), existing)):
        for line in ledger.splitlines():
            candidate = _read_ledger_row(line)
            if candidate is None:
                if index == 1:
                    unparsed.append(line + b"\n")
                continue
            run_id = candidate["run_id"]
            prior = rows.get(run_id, {})
            winner, other = (candidate, prior) if _prefer_ledger_row(prior, candidate) else (prior, candidate)
            rows[run_id] = _merge_usage_project(
                dict(winner), _usage_project_metadata(winner, project_cache),
                _usage_project_metadata(other, project_cache),
            )
    merged = b"".join([*unparsed, *(_usage_ledger_line(row) for row in rows.values())])
    if merged != existing or not target_path.exists():
        _replace_usage_ledger(target / ".usage_ledger.generation", uuid.uuid4().hex.encode("ascii"),
                              sync_directory=True)
        _replace_usage_ledger(target_path, merged, sync_directory=True)
    if (source / ".usage_ledger.append").is_file() or (target / ".usage_ledger.append").is_file():
        _mark_ledger_append(target, _file_fingerprint(target_path.stat()))


def _ledger_append_stamp(data_dir: Path) -> dict[str, Any]:
    try:
        stamp = json.loads((data_dir / ".usage_ledger.append").read_bytes())
        return stamp if isinstance(stamp, dict) else {}
    except (OSError, ValueError, UnicodeError, RecursionError):
        return {}


def _mark_ledger_append(data_dir: Path, stamp: list[int], epoch: str | None = None) -> str:
    epoch = epoch or uuid.uuid4().hex
    atomic_write_json(data_dir / ".usage_ledger.append", {"fingerprint": stamp, "epoch": epoch}, durable=True)
    return epoch


def append_usage_ledger(data_dir: Path, record: dict[str, Any]) -> bool:
    """Append a compact record without racing the ledger's atomic replacement."""
    if not record.get("run_id"):
        return False
    try:
        with _usage_ledger_lock(data_dir), (data_dir / USAGE_LEDGER_FILENAME).open("a+b", buffering=0) as ledger:
            size = ledger.seek(0, os.SEEK_END)
            before = _file_fingerprint(os.fstat(ledger.fileno()))
            witness = _ledger_append_stamp(data_dir)
            track_append = bool(witness) or (data_dir / USAGE_SNAPSHOT_FILENAME).exists()
            payload = _usage_ledger_line(record)
            if size:
                ledger.seek(-1, os.SEEK_END)
                if ledger.read(1) != b"\n":
                    payload = b"\n" + payload
            try:
                if ledger.write(payload) != len(payload):
                    raise OSError("Incomplete write to the usage ledger")
                os.fsync(ledger.fileno())
                if not size:
                    _fsync_directory(data_dir)
            except OSError:
                ledger.truncate(size)
                raise
            if track_append:
                try:
                    epoch = witness.get("epoch") if witness.get("fingerprint") == before else None
                    _mark_ledger_append(data_dir, _file_fingerprint(os.fstat(ledger.fileno())), epoch)
                except OSError:
                    # A missing witness causes a full ledger replay. The row is already durable.
                    pass
    except OSError:
        return False
    return True


def _fsync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError as exc:
        if exc.errno in (errno.EINVAL, errno.ENOTSUP, errno.EACCES):
            return
        raise
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EBADF):
            raise
    finally:
        os.close(fd)


@contextmanager
def _stage_usage_write(target: Path, content: bytes) -> Iterator[Path]:
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=f".{target.name}-", delete=False) as stream:
            tmp_path = Path(stream.name)
            if stream.write(content) != len(content):
                raise OSError(f"Incomplete write to {target.name}")
            stream.flush()
            os.fsync(stream.fileno())
        yield tmp_path
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _publish_usage_file(staged: Path, target: Path, *, sync_directory: bool = False) -> None:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        try:
            move = ctypes.windll.kernel32.MoveFileExW
        except (AttributeError, OSError):
            pass
        else:
            move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
            move.restype = wintypes.BOOL
            replace_existing, write_through = 0x1, 0x8
            if not move(str(staged), str(target), replace_existing | write_through):
                raise ctypes.WinError()
            return
    os.replace(staged, target)
    if sync_directory:
        _fsync_directory(target.parent)


def _replace_usage_ledger(target: Path, content: bytes, *, sync_directory: bool = False) -> None:
    with _stage_usage_write(target, content) as staged:
        _publish_usage_file(staged, target, sync_directory=sync_directory)


def _parse_record_timestamp(record: dict[str, Any]) -> float | None:
    for key in ("started_at", "finished_at"):
        val = record.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            return float(val)
    run_id = str(record.get("run_id") or "")
    if len(run_id) >= 15:
        try:
            dt = datetime.strptime(run_id[:15], "%Y%m%d-%H%M%S")
            return dt.astimezone().timestamp()
        except ValueError:
            pass
    return None


def _aggregate_usage_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    if records and "bucket_counts" in records[0]:
        return _aggregate_usage_buckets(records)
    runs = 0
    done_runs = 0
    error_runs = 0
    cancelled_runs = 0
    running_runs = 0
    duration_sec = 0.0
    input_tokens = 0
    cached_input_tokens = 0
    output_tokens = 0
    reasoning_output_tokens = 0
    unattributed_tokens = 0
    unverified_runs = 0

    for rec in records:
        if rec.get("count_run", True):
            runs += 1
            if rec.get("usage_accounting") not in VERIFIED_USAGE:
                unverified_runs += 1
        status = str(rec.get("status") or "")
        if status == "done":
            done_runs += 1
        elif status == "error":
            error_runs += 1
        elif status == "cancelled":
            cancelled_runs += 1
        elif status == "running":
            running_runs += 1

        dur = rec.get("duration_sec")
        if isinstance(dur, (int, float)) and not isinstance(dur, bool):
            duration_sec += float(dur)

        usage = rec.get("usage")
        unattributed_tokens += rec.get("usage_unattributed") or 0
        if isinstance(usage, dict):
            in_t = int(usage.get("input_tokens") or 0)
            c_t = int(usage.get("cached_input_tokens") or 0)
            out_t = int(usage.get("output_tokens") or 0)
            r_t = int(usage.get("reasoning_output_tokens") or 0)
            input_tokens += in_t
            cached_input_tokens += c_t
            output_tokens += out_t
            reasoning_output_tokens += r_t
        else:
            tok = rec.get("tokens_used")
            if isinstance(tok, int) and not isinstance(tok, bool):
                unattributed_tokens += tok

    counts = {
        "runs": runs, "done_runs": done_runs, "error_runs": error_runs, "cancelled_runs": cancelled_runs,
        "running_runs": running_runs, "input_tokens": input_tokens, "cached_input_tokens": cached_input_tokens,
        "output_tokens": output_tokens, "reasoning_output_tokens": reasoning_output_tokens,
        "unattributed_tokens": unattributed_tokens, "unverified_runs": unverified_runs,
    }
    return _usage_totals(counts, duration_sec)


USAGE_COUNT_FIELDS = (
    "runs", "done_runs", "error_runs", "cancelled_runs", "running_runs", "input_tokens",
    "cached_input_tokens", "output_tokens", "reasoning_output_tokens", "unattributed_tokens", "unverified_runs",
)


def _usage_totals(counts: dict[str, int], duration_sec: float) -> dict[str, Any]:
    input_tokens = counts["input_tokens"]
    cached = counts["cached_input_tokens"]
    output_tokens = counts["output_tokens"]
    return {
        "runs": counts["runs"],
        "done_runs": counts["done_runs"],
        "error_runs": counts["error_runs"],
        "cancelled_runs": counts["cancelled_runs"],
        "running_runs": counts["running_runs"],
        "duration_sec": round(duration_sec, 2),
        "input_tokens": input_tokens,
        "cached_input_tokens": cached,
        "uncached_input_tokens": max(0, input_tokens - cached),
        "output_tokens": output_tokens,
        "reasoning_output_tokens": counts["reasoning_output_tokens"],
        "total_tokens": input_tokens + output_tokens,
        "unattributed_tokens": counts["unattributed_tokens"],
        "unverified_runs": counts["unverified_runs"],
        "cache_hit_rate": round((cached / input_tokens) * 100, 2) if input_tokens > 0 else None,
    }


def _aggregate_usage_buckets(records: list[dict[str, Any]]) -> dict[str, Any]:
    counts = dict.fromkeys(USAGE_COUNT_FIELDS, 0)
    durations = []
    for rec in records:
        for key, count in rec["bucket_counts"].items():
            counts[key] += count
        durations.extend(rec["ordered_durations"])
    # Reproduce the full path's floating-point accumulation order, even on Python
    # versions where sum() uses a different floating-point algorithm.
    duration = 0.0
    for _, value in sorted(durations):
        duration += value
    return _usage_totals(counts, duration)


def _usage_disk_manifest(data_dir: Path, *, stop: threading.Event | None = None) -> dict[str, list[Any]]:
    entries = {}
    try:
        for child in (data_dir / "runs").iterdir():
            _check_usage_snapshot_stop(stop)
            try:
                checked = run_snapshot_paths(data_dir, child.name)
            except (OSError, ValueError):
                continue
            if checked is None:
                continue
            for name in ("summary.json", "state.json"):
                target = checked[1].get(name)
                if target is None:
                    continue
                try:
                    info = target.lstat()
                except OSError:
                    continue
                if S_ISREG(info.st_mode):
                    entries[child.name] = [name, _file_fingerprint(info)]
                    break
    except OSError:
        pass
    return entries


def _usage_disk_records(
    data_dir: Path, manifest: dict[str, list[Any]], previous: dict[str, Any],
    *, stop: threading.Event | None = None,
) -> dict[str, Any]:
    entries = {}
    project_cache: dict[str, str] = {}
    for run_id, (name, stamp) in manifest.items():
        _check_usage_snapshot_stop(stop)
        old = previous.get(run_id, {})
        state_path = data_dir / "runs" / run_id / "state.json"
        if (old.get("name") == name and old.get("fingerprint") == stamp
                and ("project_state_fingerprint" not in old
                     or old["project_state_fingerprint"] == _fingerprint(state_path))):
            entries[run_id] = old
            continue
        try:
            checked = run_snapshot_paths(data_dir, run_id)
            path = checked[1].get(name) if checked else None
            if path is None:
                continue
            with path.open("r", encoding="utf-8") as stream:
                raw = json.load(stream)
                actual = _file_fingerprint(os.fstat(stream.fileno()))
        except (OSError, ValueError, UnicodeError, RecursionError):
            continue
        if isinstance(raw, dict):
            raw.setdefault("run_id", run_id)
            summary = build_usage_record(raw, source=str(raw.get("source") or "mcp"), project_cache=project_cache)
            summary.update({
                key: raw[key] for key in ("pid", "server_pid", "wrapper_pid", "project_id", "cwd")
                if key in raw
            })
            entry = dict(name=name, fingerprint=actual, summary=summary)
            if name == "summary.json" and not _has_explicit_usage_project(summary):
                _check_usage_snapshot_stop(stop)
                state = checked[1].get("state.json")
                entry["project_state_fingerprint"] = _fingerprint(state_path)
                if state is not None:
                    try:
                        with state.open("r", encoding="utf-8") as stream:
                            raw_state = json.load(stream)
                            entry["project_state_fingerprint"] = _file_fingerprint(os.fstat(stream.fileno()))
                    except (OSError, ValueError, RecursionError):
                        pass
                    else:
                        if isinstance(raw_state, dict):
                            _merge_usage_project(summary, summary, _usage_project_metadata(raw_state, project_cache))
            entries[run_id] = entry
    return entries


def _merge_usage_sources(
    ledger: dict[str, dict[str, Any]], disk: dict[str, Any], live_records: list[dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    by_run_id = {rid: dict(row) for rid, row in ledger.items()}
    for entry in disk.values():
        raw = entry["summary"]
        rec = dict(raw)
        for field in ("pid", "server_pid", "wrapper_pid", "project_id", "cwd"):
            rec.pop(field, None)
        existing = by_run_id.get(rec["run_id"], {})
        if existing.get("status") in TERMINAL_STATUSES:
            # Older ledger rows omit session IDs needed to find their rollouts.
            rec.update(existing)
        by_run_id[rec["run_id"]] = _merge_usage_project(rec, raw, existing)
    project_cache: dict[str, str] = {}
    for raw in live_records or ():
        if not isinstance(raw, dict) or not raw.get("run_id"):
            continue
        rec = build_usage_record(raw, source=str(raw.get("source") or "mcp"), project_cache=project_cache)
        saved = by_run_id.get(rec["run_id"], {})
        if saved.get("status") in TERMINAL_STATUSES and (
            saved.get("usage_repaired")
            or (saved.get("usage_accounting_version") == USAGE_ACCOUNTING_VERSION
                and rec.get("usage_accounting_version") != USAGE_ACCOUNTING_VERSION)
        ):
            merged = {**rec, **saved}
        else:
            merged = {**saved, **rec}
        by_run_id[rec["run_id"]] = _merge_usage_project(merged, rec, saved)
    return by_run_id


def _ledger_generation(data_dir: Path) -> str | None:
    try:
        return (data_dir / ".usage_ledger.generation").read_text(encoding="ascii")
    except (OSError, UnicodeError):
        return None


def _usage_ledger_view(
    data_dir: Path, previous: dict[str, Any], *, stop: threading.Event | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    path = data_dir / USAGE_LEDGER_FILENAME
    generation = _ledger_generation(data_dir)
    offset = 0
    rows = {}
    pending = None
    append_epoch = None
    boundary = None
    project_cache: dict[str, str] = {}
    stamp = _fingerprint(path)
    if stamp is not None:
        try:
            with path.open("rb") as stream:
                stamp = _file_fingerprint(os.fstat(stream.fileno()))
                witness = _ledger_append_stamp(data_dir) if previous else {}
                if witness.get("fingerprint") == stamp:
                    append_epoch = witness.get("epoch")
                if previous.get("generation") == generation and (
                    previous.get("fingerprint") == stamp
                    or (append_epoch is not None and previous.get("append_epoch") == append_epoch
                        and _same_or_grown(previous.get("fingerprint"), stamp))
                ):
                    old_offset = previous["offset"]
                    boundary = _prefix_boundary_digest(stream, old_offset)
                    if boundary is not None and boundary == previous.get("boundary"):
                        offset = old_offset
                        rows = dict(previous["rows"])
                    else:
                        boundary = None
                start = offset
                stream.seek(offset)
                end = stamp[2]
                while offset < end:
                    _check_usage_snapshot_stop(stop)
                    line = stream.readline(end - offset)
                    if not line:
                        break
                    raw = _read_ledger_row(line)
                    row = None
                    if raw is not None:
                        prior = rows.get(raw["run_id"], {})
                        candidate = build_usage_record(
                            raw, source=str(raw.get("source") or "mcp"), project_cache=project_cache,
                        )
                        winner = candidate if _prefer_ledger_row(prior, raw) else dict(prior)
                        row = _merge_usage_project(winner, candidate, prior)
                    if not line.endswith(b"\n"):
                        pending = row
                        break
                    offset += len(line)
                    if row is not None:
                        rows[row["run_id"]] = row
                if start != offset or boundary is None:
                    boundary = _prefix_boundary_digest(stream, offset)
        except OSError:
            stamp, offset, rows, pending, boundary = None, 0, {}, None, None
    committed = dict(generation=generation, fingerprint=stamp, offset=offset,
                     rows=rows, append_epoch=append_epoch, boundary=boundary)
    return committed, {**rows, pending["run_id"]: pending} if pending is not None else rows


def _load_usage_records(
    data_dir: Path, live_records: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    _, ledger = _usage_ledger_view(data_dir, {})
    disk = _usage_disk_records(data_dir, _usage_disk_manifest(data_dir), {})
    return ledger, _merge_usage_sources(ledger, disk, live_records)


def usage_codex_home(run: dict[str, Any], default: Path) -> Path:
    path = run.get("codex_home")
    return Path(path).expanduser().absolute() if isinstance(path, str) and path else default


def _has_final_usage(run: dict[str, Any]) -> bool:
    status = run.get("status")
    closed = status == "done" or (
        status in TERMINAL_STATUSES and type(run.get("exit_code")) is int and run.get("finished_at")
    )
    return bool(
        closed and run.get("usage_accounting_version") == USAGE_ACCOUNTING_VERSION
        and run.get("usage_accounting") in VERIFIED_USAGE
    )


def _reconcile_usage_records(
    records: dict[str, dict[str, Any]], rollouts: UsageRollouts, *,
    repair: bool = False, only_run_id: str | None = None,
) -> None:
    homes = {rollouts.codex_home: rollouts}
    groups: dict[tuple[Path, str], list[tuple[float, str, dict[str, Any]]]] = {}
    for run_id, run in records.items():
        _check_usage_snapshot_stop(rollouts.stop)
        home = usage_codex_home(run, rollouts.codex_home)
        session_id = run.get("session_id") or run.get("resume_session_id") or run_id
        groups.setdefault((home, session_id), []).append((_parse_record_timestamp(run) or 0, run_id, run))
    for (home, _), items in groups.items():
        if only_run_id is not None and all(run_id != only_run_id for _, run_id, _ in items):
            continue
        items.sort(key=lambda item: (item[0], item[1]))
        starts = [start for start, _, _ in items]
        for start, run_id, run in items:
            _check_usage_snapshot_stop(rollouts.stop)
            if only_run_id is not None and run_id != only_run_id:
                continue
            if not repair and _has_final_usage(run):
                continue
            end = run.get("finished_at") or float("inf")
            other_turns: set[str] = set()
            overlapping = False
            for peer_start, peer_id, peer in items:
                _check_usage_snapshot_stop(rollouts.stop)
                if peer_id == run_id:
                    continue
                other_turns.update(peer.get("usage_turn_ids") or ())
                if peer_start < end and start < (peer.get("finished_at") or float("inf")):
                    overlapping = True
            after = bisect_right(starts, start)
            next_start = starts[after] if after < len(starts) else float("inf")
            if home not in homes:
                homes[home] = UsageRollouts(home, rollouts.cache, stop=rollouts.stop)
            run.update(homes[home].account(
                run, next_start=next_start, other_turns=frozenset(other_turns), overlapping=overlapping,
            ))


def run_usage_updates(run: dict[str, Any], data_dir: Path | None = None) -> dict[str, Any]:
    default = get_codex_home()
    snapshot = load_usage_snapshot(data_dir or get_shared_runs_dir().parent)
    cache = _copy_rollout_cache(snapshot) if snapshot else None
    if data_dir is None or not run.get("run_id"):
        return UsageRollouts(usage_codex_home(run, default), cache).account(run)
    if snapshot:
        _, ledger = _usage_ledger_view(data_dir, snapshot["ledger"])
        disk = _usage_disk_records(data_dir, _usage_disk_manifest(data_dir), snapshot["disk"])
        records = _merge_usage_sources(ledger, disk, None)
    else:
        _, records = _load_usage_records(data_dir)
    run_id = run["run_id"]
    records[run_id] = dict(run)
    _reconcile_usage_records(records, UsageRollouts(default, cache), only_run_id=run_id)
    return {key: value for key, value in records[run_id].items() if key not in run or value != run[key]}


def _dated_usage_records(
    records: Iterable[dict[str, Any]], response_owners: dict[str, str] | None = None,
) -> Iterator[tuple[date | None, dict[str, Any]]]:
    """Place usage by response day and count each run once, on its start day."""
    seen: set[str] = set()
    for run in sorted(records, key=lambda rec: _parse_record_timestamp(rec) or 0):
        project_key = _project_key(run)
        started = _parse_record_timestamp(run)
        run_day = datetime.fromtimestamp(started).date() if started is not None else None
        responses = run.get("usage_responses")
        steps = run.get("usage_steps")
        if not isinstance(responses, list) and not isinstance(steps, list):
            yield run_day, {**run, "project_key": project_key}
            continue
        by_day: dict[date, list[dict[str, int]]] = {}
        for item in responses or ():
            if not isinstance(item, (list, tuple)) or len(item) != 3:
                continue
            response_id, timestamp, raw_usage = item
            if not isinstance(response_id, str) or response_id in seen:
                continue
            if response_owners is not None and response_owners.get(response_id) != run["run_id"]:
                continue
            if not isinstance(timestamp, (int, float)) or (usage := normalize_usage(raw_usage)) is None:
                continue
            try:
                day = datetime.fromtimestamp(timestamp).date()
            except (OverflowError, OSError, ValueError):
                continue
            seen.add(response_id)
            by_day.setdefault(day, []).append(usage)
        for timestamp, raw_usage in steps or ():
            if (usage := normalize_usage(raw_usage)) is not None:
                day = datetime.fromtimestamp(timestamp).date()
                by_day.setdefault(day, []).append(usage)
        remainder = run.get("usage_unattributed") or 0
        remainder_day = datetime.fromtimestamp(run["finished_at"]).date() if remainder and run.get("finished_at") else run_day
        yield run_day, {
            **run, "project_key": project_key, "usage": _sum_usage(by_day.pop(run_day, [])),
            "usage_unattributed": remainder if remainder_day == run_day else 0,
        }
        if remainder_day != run_day and remainder_day is not None:
            by_day.setdefault(remainder_day, [])
        for day, usages in by_day.items():
            yield day, {
                "model": run["model"], "project_key": project_key, "count_run": False, "usage": _sum_usage(usages),
                "usage_unattributed": remainder if day == remainder_day else 0,
            }


def repair_usage(data_dir: Path, *, codex_home: Path | None = None) -> dict[str, int]:
    """Atomically rewrite corrected terminal rows and refresh their persisted summaries."""
    with _usage_file_lock(data_dir, ".usage_snapshot.lock"), _usage_ledger_lock(data_dir):
        if (data_dir / USAGE_SNAPSHOT_FILENAME).exists():
            # Publish invalidation before either the ledger or the run files can change.
            _replace_usage_ledger(data_dir / ".usage_ledger.generation", uuid.uuid4().hex.encode("ascii"),
                                  sync_directory=True)
        return _repair_usage_locked(data_dir, codex_home)


def _repair_usage_locked(data_dir: Path, codex_home: Path | None) -> dict[str, int]:
    ledger, records = _load_usage_records(data_dir)
    _reconcile_usage_records(records, UsageRollouts(codex_home or get_codex_home()), repair=True)
    result = {"ledger_rows_updated": 0, "run_files_updated": 0, "unverified_runs": 0}
    terminal = {key: rec for key, rec in records.items() if rec.get("status") in TERMINAL_STATUSES}
    corrections = {}
    for run_id, rec in terminal.items():
        if rec.get("usage_accounting") not in VERIFIED_USAGE:
            result["unverified_runs"] += 1
        if (
            rec.get("usage_accounting") in VERIFIED_USAGE | {"partial"}
            and rec.get("usage_accounting_version") == USAGE_ACCOUNTING_VERSION and ledger.get(run_id) != rec
        ):
            corrections[run_id] = {**rec, "usage_repaired": True}
    if corrections:
        path = data_dir / USAGE_LEDGER_FILENAME
        previous = path.read_bytes() if path.exists() else b""
        lines = previous.splitlines(keepends=True)
        latest = {}
        for index, line in enumerate(lines):
            if (raw := _read_ledger_row(line)) is not None:
                existing = latest.get(raw["run_id"])
                if existing is None or _prefer_ledger_row(existing[1], raw):
                    latest[raw["run_id"]] = (index, raw)
        for run_id, corrected in corrections.items():
            if entry := latest.get(run_id):
                index, raw = entry
                lines[index] = _usage_ledger_line({**raw, **corrected})
            else:
                if lines and not lines[-1].endswith(b"\n"):
                    lines[-1] += b"\n"
                lines.append(_usage_ledger_line(corrected))
            terminal[run_id] = corrected
            result["ledger_rows_updated"] += 1
        if result["ledger_rows_updated"]:
            backup = path.with_suffix(".jsonl.bak")
            if previous and not backup.exists():
                _replace_usage_ledger(backup, previous)
            _replace_usage_ledger(path, b"".join(lines))
    for run_id, rec in terminal.items():
        try:
            checked = run_snapshot_paths(data_dir, run_id)
        except (OSError, ValueError):
            continue
        if checked is None:
            continue
        for name in ("summary.json", "state.json"):
            target = checked[1].get(name)
            if target is None:
                continue
            try:
                original = json.loads(target.read_text(encoding="utf-8"))
            except (FileNotFoundError, json.JSONDecodeError):
                continue
            if not isinstance(original, dict) or original.get("status") != rec["status"]:
                continue
            updated = dict(original)
            if rec.get("usage_accounting") in VERIFIED_USAGE | {"partial"}:
                for key in (
                    "usage", "tokens_used", "usage_accounting", "usage_accounting_version",
                    "usage_cumulative", "usage_responses", "usage_steps", "usage_repaired", "usage_unattributed",
                ):
                    if key in rec:
                        updated[key] = rec[key]
            if rec["status"] == "done" and is_reconnect_error(updated.get("error")):
                updated["error"] = None
            if updated != original:
                atomic_write_json(target, updated, durable=True)
                result["run_files_updated"] += 1
    return result


def _timezone_identity() -> dict[str, Any]:
    # Local dates depend on historical rules, not only on today's UTC offset.
    tz_key = os.environ.get("TZ")
    if tz_key:
        zone = Path(tz_key.lstrip(":"))
        if not zone.is_absolute():
            zone = Path(os.environ.get("TZDIR") or "/usr/share/zoneinfo") / zone
    else:
        zone = Path("/etc/localtime")
    samples = []
    for year in (1970, 2000, 2020, 2030, 2050):
        for month in (1, 4, 7, 10):
            local = datetime(year, month, 15, 12).astimezone()
            samples.append([local.tzname(), local.utcoffset().total_seconds()])
    return dict(tz_key=tz_key, rules=_fingerprint(zone), samples=samples)


def _snapshot_bytes(value: dict[str, Any]) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _valid_snapshot_buckets(buckets: dict[str, Any], projects: dict[str, Any], order: list[Any]) -> bool:
    if any(not isinstance(run_id, str) for run_id in order):
        return False
    run_ids = set(order)
    if len(run_ids) != len(order):
        return False
    for key, project in projects.items():
        if not isinstance(project, list) or len(project) != 2:
            return False
        name, path = project
        if not isinstance(name, str) or not name.strip():
            return False
        if key == UNKNOWN_PROJECT:
            if path is not None:
                return False
        elif not isinstance(path, str) or "\0" in path or not os.path.isabs(path) or _project_path_key(path) != key:
            return False
    required_counts = set(USAGE_COUNT_FIELDS)
    used_projects: set[str] = set()
    for day, models in buckets.items():
        if (day and date.fromisoformat(day).isoformat() != day) or not isinstance(models, dict) or not models:
            return False
        for model, buckets_by_project in models.items():
            if not model.strip() or not isinstance(buckets_by_project, dict) or not buckets_by_project:
                return False
            for key, bucket in buckets_by_project.items():
                if key not in projects or not isinstance(bucket, dict):
                    return False
                used_projects.add(key)
                if type(bucket.get("row_count")) is not int or bucket["row_count"] <= 0:
                    return False
                counts, durations = bucket.get("counts"), bucket.get("durations")
                if (
                    not isinstance(counts, dict) or counts.keys() != required_counts
                    or any(type(count) is not int for count in counts.values())
                    or not isinstance(durations, dict)
                    or any(
                        run_id not in run_ids or type(duration) not in (int, float) or not math.isfinite(duration)
                        for run_id, duration in durations.items()
                    )
                ):
                    return False
    return used_projects == projects.keys()


@lru_cache(maxsize=4)
def _read_usage_snapshot(path: Path, stamp: tuple[int, ...]) -> dict[str, Any] | None:
    try:
        snapshot = json.loads(path.read_bytes())
        checksum = snapshot.pop("checksum")
        if checksum != hashlib.sha256(_snapshot_bytes(snapshot)).hexdigest():
            return None
        if (
            snapshot["snapshot_version"] != USAGE_SNAPSHOT_VERSION
            or snapshot.get("project_attribution_version") != USAGE_PROJECT_ATTRIBUTION_VERSION
            or snapshot["accounting_version"] != USAGE_ACCOUNTING_VERSION
            or snapshot["parser_version"] != USAGE_ROLLOUT_PARSER_VERSION
            or snapshot["data_dir"] != str(path.parent)
            or type(snapshot["created_at_utc"]) not in (int, float)
            or not math.isfinite(snapshot["created_at_utc"])
            or not all(isinstance(snapshot[key], dict) for key in ("ledger", "disk", "rollouts", "buckets", "projects"))
            or "generation" not in snapshot["ledger"]
            or not all(isinstance(snapshot[key], list) for key in ("order", "mutable_run_ids"))
            or not _valid_snapshot_buckets(snapshot["buckets"], snapshot["projects"], snapshot["order"])
        ):
            return None
        return snapshot
    except (OSError, ValueError, UnicodeError, TypeError, AttributeError, KeyError, RecursionError, OverflowError):
        return None


def load_usage_snapshot(data_dir: Path, *, require_current_timezone: bool = False) -> dict[str, Any] | None:
    path = data_dir.resolve() / USAGE_SNAPSHOT_FILENAME
    stamp = _fingerprint(path)
    snapshot = _read_usage_snapshot(path, tuple(stamp)) if stamp else None
    if (
        snapshot
        and snapshot["ledger"]["generation"] == _ledger_generation(path.parent)
        and (not require_current_timezone or snapshot.get("timezone") == _timezone_identity())
    ):
        return snapshot
    return None


def _copy_rollout_cache(snapshot: dict[str, Any]) -> dict[str, Any]:
    return {home: {**entry, "sessions": dict(entry["sessions"])} for home, entry in snapshot["rollouts"].items()}


def usage_rollouts(codex_home: Path, data_dir: Path) -> UsageRollouts:
    snapshot = load_usage_snapshot(data_dir)
    return UsageRollouts(codex_home, _copy_rollout_cache(snapshot) if snapshot else None)


def _response_candidates(run: dict[str, Any]) -> set[str]:
    responses = run.get("usage_responses")
    if not isinstance(responses, list) and not isinstance(run.get("usage_steps"), list):
        return set()
    ids = set()
    for item in responses or ():
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            continue
        response_id, timestamp, usage = item
        if not isinstance(response_id, str) or not isinstance(timestamp, (int, float)) or normalize_usage(usage) is None:
            continue
        try:
            datetime.fromtimestamp(timestamp)
        except (ValueError, OverflowError, OSError):
            continue
        ids.add(response_id)
    return ids


def _usage_projects(records: Iterable[dict[str, Any]]) -> dict[str, list[str | None]]:
    projects: dict[str, list[str | None]] = {}
    for record in records:
        key = _project_key(record)
        if key == UNKNOWN_PROJECT:
            projects[key] = ["Unknown project", None]
        else:
            identity = [record["project_name"], record["project_path"]]
            if key not in projects or identity < projects[key]:
                projects[key] = identity
    return projects


def _dated_usage_view(
    records: dict[str, Any], previous: dict[str, Any], timezone_matches: bool,
    default_home: Path, *, stop: threading.Event | None = None,
) -> dict[str, Any]:
    old_records = previous.get("runs_by_id", {}) if timezone_matches else {}
    candidates = dict(previous.get("response_candidates", {})) if old_records else {}
    owners = dict(previous.get("response_owners", {})) if old_records else {}
    dated = dict(previous.get("dated", {})) if old_records else {}
    order = sorted(records, key=lambda rid: _parse_record_timestamp(records[rid]) or 0)
    rank = {run_id: index for index, run_id in enumerate(order)}
    dirty = {rid for rid, rec in records.items() if old_records.get(rid) != rec}
    removed = old_records.keys() - records.keys()
    touched: dict[str, set[str]] = {}
    for rid in dirty | removed:
        _check_usage_snapshot_stop(stop)
        old_ids = _response_candidates(old_records.get(rid, {}))
        new_ids = _response_candidates(records.get(rid, {}))
        for response_id in old_ids ^ new_ids:
            related = touched.setdefault(response_id, set(candidates.get(response_id, ())))
            if response_id in new_ids:
                related.add(rid)
            else:
                related.discard(rid)
        for response_id in old_ids & new_ids:
            touched.setdefault(response_id, set(candidates.get(response_id, ())))

    # A source reordering can break start-time ties without changing any record.
    old_order = previous.get("order", ()) if old_records else ()
    if [rid for rid in old_order if rid in rank] != [rid for rid in order if rid in old_records]:
        for response_id, related in candidates.items():
            if len(related) > 1:
                touched.setdefault(response_id, set(related))
    for response_id, related in touched.items():
        _check_usage_snapshot_stop(stop)
        old_owner = owners.get(response_id)
        if related:
            candidates[response_id] = sorted(related, key=rank.__getitem__)
            new_owner = candidates[response_id][0]
            owners[response_id] = new_owner
        else:
            candidates.pop(response_id, None)
            owners.pop(response_id, None)
            new_owner = None
        if old_owner != new_owner:
            dirty.update(rid for rid in (old_owner, new_owner) if rid in records)

    buckets = {
        day: {model: dict(projects) for model, projects in models.items()}
        for day, models in previous.get("buckets", {}).items()
    } if old_records else {}
    touched_buckets: dict[tuple[str, str, str], dict[str, Any]] = {}

    def apply_row(run_id: str, day: str | None, row: dict[str, Any], sign: int) -> None:
        day_key, model = day or "", row["model"]
        project = row["project_key"]
        key = day_key, model, project
        if key not in touched_buckets:
            current = buckets.get(day_key, {}).get(model, {}).get(project)
            touched_buckets[key] = {
                "row_count": current["row_count"] if current else 0,
                "counts": dict(current["counts"]) if current else dict.fromkeys(USAGE_COUNT_FIELDS, 0),
                "durations": dict(current["durations"]) if current else {},
            }
        bucket = touched_buckets[key]
        totals = _aggregate_usage_records([row])
        bucket["row_count"] += sign
        for field in USAGE_COUNT_FIELDS:
            bucket["counts"][field] += sign * totals[field]
        duration = row.get("duration_sec")
        if sign < 0:
            bucket["durations"].pop(run_id, None)
        elif isinstance(duration, (int, float)) and not isinstance(duration, bool):
            bucket["durations"][run_id] = float(duration)

    for rid in removed | dirty:
        _check_usage_snapshot_stop(stop)
        for day, row in dated.pop(rid, ()):
            apply_row(rid, day, row, -1)
    for rid in dirty:
        _check_usage_snapshot_stop(stop)
        dated[rid] = []
        for day, row in _dated_usage_records([records[rid]], owners):
            compact = {
                key: row[key] for key in (
                    "model", "project_key", "status", "count_run", "usage_accounting", "duration_sec",
                    "usage", "tokens_used", "usage_unattributed",
                ) if key in row
            }
            day_key = day.isoformat() if day is not None else None
            dated[rid].append([day_key, compact])
            apply_row(rid, day_key, compact, 1)
    for (day, model, project), bucket in touched_buckets.items():
        _check_usage_snapshot_stop(stop)
        if bucket["row_count"]:
            buckets.setdefault(day, {}).setdefault(model, {})[project] = bucket
        elif model in buckets.get(day, {}):
            buckets[day][model].pop(project, None)
            if not buckets[day][model]:
                del buckets[day][model]
            if not buckets[day]:
                del buckets[day]
    return dict(runs_by_id=records, order=order, response_candidates=candidates,
                response_owners=owners, dated=dated, buckets=buckets, projects=_usage_projects(records.values()),
                default_codex_home=str(default_home))


def _iter_dated_view(view: dict[str, Any]) -> Iterator[tuple[date | None, dict[str, Any]]]:
    rank = {rid: i for i, rid in enumerate(view["order"])}
    for day, models in view["buckets"].items():
        local_day = date.fromisoformat(day) if day else None
        for model, projects in models.items():
            for project, bucket in projects.items():
                yield local_day, {
                    "model": model, "project_key": project, "bucket_counts": bucket["counts"],
                    "ordered_durations": [(rank[rid], duration) for rid, duration in bucket["durations"].items()],
                }


def _incremental_usage_view(
    previous: dict[str, Any], default_home: Path,
    ledger: dict[str, Any], disk: dict[str, Any], live_records: list[dict[str, Any]] | None = None,
    *, checkpoint: bool = False, stop: threading.Event | None = None,
) -> dict[str, Any]:
    _check_usage_snapshot_stop(stop)
    timezone = _timezone_identity()
    records = _merge_usage_sources(ledger, disk, live_records)
    mutable = {
        rid for rid, row in records.items()
        if not _has_final_usage(row) or not _has_final_usage(ledger.get(rid, {}))
        or row["status"] != ledger[rid]["status"]
        or (rid in disk and disk[rid]["summary"].get("status") != row["status"])
    }
    cache = _copy_rollout_cache(previous) if previous else {}
    rollouts = UsageRollouts(default_home, cache, stop=stop)
    _reconcile_usage_records(records, rollouts)
    if checkpoint:
        # Verified rows normally skip rollout reads. Capture their session baselines
        # once so a subsequent resume or fork can seek past the checkpoint.
        homes = {default_home: rollouts}
        for record in records.values():
            _check_usage_snapshot_stop(stop)
            if record.get("ephemeral"):
                continue
            home = usage_codex_home(record, default_home)
            if home not in homes:
                homes[home] = UsageRollouts(home, cache, stop=stop)
            reader = homes[home]
            for session in (record.get("session_id") or record.get("resume_session_id"),
                            record.get("fork_from_session_id")):
                seen = set()
                while session and session not in seen:
                    seen.add(session)
                    parsed = reader.get(session)
                    session = parsed.parent_id if parsed else None

    view = _dated_usage_view(records, previous, timezone == previous.get("timezone"), default_home, stop=stop)
    view.update(timezone=timezone, mutable_run_ids=sorted(mutable), rollouts=cache,
                codex_homes=sorted(set(cache) | {str(default_home)}))
    return view


def refresh_usage_snapshot(
    data_dir: Path, *, rebuild: bool = False, codex_home: Path | None = None,
    stop: threading.Event | None = None,
) -> bool:
    """Publish one validated checkpoint. Return whether the file was replaced."""
    try:
        for _ in range(3):
            written = _refresh_usage_snapshot(data_dir.resolve(), rebuild, codex_home, stop)
            if written is not None:
                return written
    except _UsageSnapshotStopped:
        return False
    if stop is not None:
        return False
    raise OSError("Usage sources changed during snapshot publication. Retry the snapshot.")


def _refresh_usage_snapshot(
    data_dir: Path, rebuild: bool, codex_home: Path | None, stop: threading.Event | None,
) -> bool | None:
    _check_usage_snapshot_stop(stop)
    blocking = stop is None
    with _usage_file_lock(data_dir, ".usage_snapshot.lock", blocking=blocking) as acquired:
        if not acquired:
            return False
        _check_usage_snapshot_stop(stop)
        previous = {} if rebuild else (load_usage_snapshot(data_dir) or {})
        with _usage_ledger_lock(data_dir, blocking=blocking) as acquired:
            if not acquired:
                return False
            _check_usage_snapshot_stop(stop)
            ledger_state, ledger = _usage_ledger_view(data_dir, previous.get("ledger", {}), stop=stop)
            _check_usage_snapshot_stop(stop)
            if ledger_state["fingerprint"] is not None and ledger_state["append_epoch"] is None:
                witness = _ledger_append_stamp(data_dir)
                if witness.get("fingerprint") == ledger_state["fingerprint"] and witness.get("epoch"):
                    ledger_state["append_epoch"] = witness["epoch"]
                else:
                    ledger_state["append_epoch"] = _mark_ledger_append(data_dir, ledger_state["fingerprint"])
            manifest = _usage_disk_manifest(data_dir, stop=stop)
        disk = _usage_disk_records(data_dir, manifest, previous.get("disk", {}), stop=stop)
        snapshot = _incremental_usage_view(
            previous, codex_home or get_codex_home(), ledger, disk, checkpoint=True, stop=stop,
        )
        _check_usage_snapshot_stop(stop)
        snapshot.update(
            snapshot_version=USAGE_SNAPSHOT_VERSION, project_attribution_version=USAGE_PROJECT_ATTRIBUTION_VERSION,
            accounting_version=USAGE_ACCOUNTING_VERSION,
            parser_version=USAGE_ROLLOUT_PARSER_VERSION, data_dir=str(data_dir), ledger=ledger_state, disk=disk,
        )
        if not rebuild and snapshot == {k: v for k, v in previous.items() if k != "created_at_utc"}:
            return False
        snapshot["created_at_utc"] = time.time()
        checksum = hashlib.sha256(_snapshot_bytes(snapshot)).hexdigest()
        content = _snapshot_bytes({**snapshot, "checksum": checksum})
        target = data_dir / USAGE_SNAPSHOT_FILENAME
        _check_usage_snapshot_stop(stop)
        with _stage_usage_write(target, content) as staged, _usage_ledger_lock(data_dir, blocking=blocking) as acquired:
            if not acquired:
                return False
            _check_usage_snapshot_stop(stop)
            if _ledger_generation(data_dir) != ledger_state["generation"]:
                return None
            ledger_path = data_dir / USAGE_LEDGER_FILENAME
            current = _fingerprint(ledger_path)
            saved = ledger_state["fingerprint"]
            if current != saved:
                witness = _ledger_append_stamp(data_dir)
                if (not _same_or_grown(saved, current) or witness.get("fingerprint") != current
                        or witness.get("epoch") != ledger_state["append_epoch"]):
                    return None
            if ledger_state["offset"]:
                try:
                    with ledger_path.open("rb") as stream:
                        if _prefix_boundary_digest(stream, ledger_state["offset"]) != ledger_state["boundary"]:
                            return None
                except OSError:
                    return None
            mutable = set(snapshot["mutable_run_ids"])
            for rid, entry in disk.items():
                _check_usage_snapshot_stop(stop)
                if entry["summary"]["run_id"] in mutable:
                    continue
                path = data_dir / "runs" / rid / entry["name"]
                if _fingerprint(path) != entry["fingerprint"]:
                    return None
                if ("project_state_fingerprint" in entry
                        and _fingerprint(path.with_name("state.json")) != entry["project_state_fingerprint"]):
                    return None
            _check_usage_snapshot_stop(stop)
            _publish_usage_file(staged, target, sync_directory=True)
        return True


def collect_usage_stats(
    data_dir: Path,
    *,
    period: str = "all",
    model_filter: str | None = None,
    project_filter: str | None = None,
    live_records: list[dict[str, Any]] | None = None,
    codex_home: Path | None = None,
    use_snapshot: bool = True,
    mode: str | None = None,
) -> dict[str, Any]:
    """Read cached aggregates or reconcile current usage. Explicit modes include source metadata."""
    if period not in ("all", "today", "7d", "30d"):
        raise ValueError("'period' must be one of: all, today, 7d, 30d.")
    if mode not in (None, "full", "snapshot"):
        raise ValueError("'mode' must be one of: full, snapshot.")
    normalized_filter = (
        model_filter.strip()
        if isinstance(model_filter, str) and model_filter.strip()
        else None
    )
    project_filter = _normalize_project_filter(project_filter)
    if mode == "snapshot":
        snapshot = load_usage_snapshot(data_dir, require_current_timezone=True)
        miss = {
            "period": period, "model_filter": normalized_filter, "project_filter": project_filter,
            "source": "snapshot_miss",
            "snapshot_available": False, "is_stale": True,
        }
        if snapshot is None:
            return miss
        stats = _render_usage_stats(
            data_dir, period, normalized_filter, project_filter, snapshot["projects"], _iter_dated_view(snapshot),
        )
        return {
            **stats, "source": "snapshot", "snapshot_available": True, "is_stale": True,
            "snapshot_created_at": snapshot["created_at_utc"],
        }

    default_home = codex_home or get_codex_home()
    snapshot = load_usage_snapshot(data_dir) if use_snapshot else None
    compatible = False
    if snapshot:
        _, ledger = _usage_ledger_view(data_dir, snapshot["ledger"])
        disk = _usage_disk_records(data_dir, _usage_disk_manifest(data_dir), snapshot["disk"])
        view = _incremental_usage_view(snapshot, default_home, ledger, disk, live_records)
        dated_records = _iter_dated_view(view)
        projects = view["projects"]
        compatible = view["timezone"] == snapshot.get("timezone")
    else:
        _, by_run_id = _load_usage_records(data_dir, live_records)
        _reconcile_usage_records(by_run_id, UsageRollouts(default_home))
        dated_records = _dated_usage_records(by_run_id.values())
        projects = _usage_projects(by_run_id.values())

    stats = _render_usage_stats(data_dir, period, normalized_filter, project_filter, projects, dated_records)
    if mode == "full":
        stats.update(source="full", is_stale=False, snapshot_available=compatible)
        if compatible and snapshot is not None:
            stats["snapshot_created_at"] = snapshot["created_at_utc"]
    return stats


def _normalize_project_filter(project: str | None) -> str | None:
    if project is None:
        return None
    if not isinstance(project, str) or not project.strip() or "\0" in project:
        raise ValueError("'project' must be a non-blank string or null.")
    return _project_path_key(project) if os.path.isabs(project) else project


def _project_aliases(name: str, path: str | None) -> set[str]:
    basename = os.path.basename(path) if path else ""
    return {name, basename} if basename else {name}


def _project_catalog(projects: dict[str, list[str | None]]) -> dict[str, dict[str, Any]]:
    alias_counts: dict[str, int] = {}
    for name, path in projects.values():
        for alias in _project_aliases(name, path):
            alias_counts[alias] = alias_counts.get(alias, 0) + 1
    catalog = {}
    for key, (name, path) in projects.items():
        ambiguous = any(alias_counts[alias] > 1 for alias in _project_aliases(name, path))
        label = f"{name} — {path}" if path is not None and ambiguous else name
        catalog[key] = dict(project_key=key, project_name=name, project_path=path, display_name=label,
                            runs=0, total_tokens=0)
    return dict(sorted(catalog.items(), key=lambda item: (item[1]["display_name"].casefold(), item[0])))


def _resolve_project_filter(project: str | None, catalog: dict[str, dict[str, Any]]) -> str | None:
    if project is None or project == UNKNOWN_PROJECT or os.path.isabs(project):
        return project
    bare = os.path.basename(project) == project
    matches = [
        key for key, row in catalog.items()
        if project == row["display_name"] or (
            bare and project in _project_aliases(row["project_name"], row["project_path"])
        )
    ]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous project name {project!r}; pass the full project path key.")
    if not matches:
        if not bare:
            raise ValueError("Use the full project path key or a unique project name.")
        raise ValueError(f"Unknown project name {project!r}; pass the full project path key.")
    return matches[0]


def _render_usage_stats(
    data_dir: Path, period: str, normalized_filter: str | None, project_filter: str | None,
    projects: dict[str, list[str | None]],
    dated_records: Iterable[tuple[date | None, dict[str, Any]]],
) -> dict[str, Any]:
    now_local = datetime.now().astimezone()
    today = now_local.date()
    heatmap_start = today - timedelta(weeks=12, days=today.weekday())
    cutoffs = {
        "all": None,
        "today": today,
        "7d": today - timedelta(days=6),
        "30d": today - timedelta(days=29),
    }
    cutoff = cutoffs[period]
    catalog = _project_catalog(projects)
    project_filter = _resolve_project_filter(project_filter, catalog)

    today_records: list[dict[str, Any]] = []
    period_records: list[dict[str, Any]] = []
    model_groups: dict[str, list[dict[str, Any]]] = {}
    project_groups: dict[str, list[dict[str, Any]]] = {}
    day_groups: dict[str, list[dict[str, Any]]] = {}
    heatmap_groups: dict[date, list[dict[str, Any]]] = {}
    for day, rec in dated_records:
        key = rec["project_key"]
        project = catalog[key]
        counts = rec.get("bucket_counts")
        if counts is None:
            counts = rec.get("usage") or {}
            project["runs"] += bool(rec.get("count_run", True))
        else:
            project["runs"] += counts["runs"]
        project["total_tokens"] += counts.get("input_tokens", 0) + counts.get("output_tokens", 0)
        if project_filter is not None and key != project_filter:
            continue
        model = str(rec.get("model") or "unknown").strip()
        if normalized_filter is not None and model.lower() != normalized_filter.lower():
            continue
        if day is not None and heatmap_start <= day <= today:
            heatmap_groups.setdefault(day, []).append(rec)
        if day == today:
            today_records.append(rec)
        if cutoff is not None and (day is None or not cutoff <= day <= today):
            continue
        period_records.append(rec)
        model_groups.setdefault(model, []).append(rec)
        project_groups.setdefault(key, []).append(rec)
        day_key = day.isoformat() if day is not None else "unknown"
        day_groups.setdefault(day_key, []).append(rec)

    by_model = [
        {"model": model_name, **_aggregate_usage_records(recs)}
        for model_name, recs in model_groups.items()
    ]
    by_model.sort(key=lambda item: (-int(item["total_tokens"]), -int(item["runs"]), str(item["model"])))

    by_project = [
        {**catalog[key], **_aggregate_usage_records(recs)}
        for key, recs in project_groups.items()
    ]
    by_project.sort(key=lambda item: (-item["total_tokens"], -item["runs"], item["project_key"]))

    by_day = [
        {"date": day_str, **_aggregate_usage_records(recs)}
        for day_str, recs in day_groups.items()
    ]
    by_day.sort(key=lambda item: str(item["date"]), reverse=True)
    by_day = by_day[:30]

    days: list[dict[str, Any]] = []
    for offset in range((today - heatmap_start).days + 1):
        day = heatmap_start + timedelta(days=offset)
        usage = _aggregate_usage_records(heatmap_groups.get(day, []))
        days.append({
            "date": day.isoformat(),
            "weekday": day.weekday(),
            "runs": usage["runs"],
            "total_tokens": usage["total_tokens"],
            "unattributed_tokens": usage["unattributed_tokens"],
            "cached_input_tokens": usage["cached_input_tokens"],
            "cache_hit_rate": usage["cache_hit_rate"],
            "level": 0,
        })

    def chart_total(day: dict[str, Any]) -> int:
        return day["total_tokens"] + day["unattributed_tokens"]

    max_tokens = max(map(chart_total, days))
    peak = max_tokens or max(day["runs"] for day in days)
    active_days = 0
    for day_row in days:
        if day_row["runs"] or chart_total(day_row):
            active_days += 1
            # Compare to the quartile boundaries without rounding the ratio.
            amount = 4 * (chart_total(day_row) if max_tokens else day_row["runs"])
            day_row["level"] = 1 + sum(amount > quartile * peak for quartile in (1, 2, 3))

    return {
        "period": period,
        "model_filter": normalized_filter,
        "project_filter": project_filter,
        "data_dir": str(data_dir),
        "totals": _aggregate_usage_records(period_records),
        "today": _aggregate_usage_records(today_records),
        "by_model": by_model,
        "by_project": by_project,
        "projects": list(catalog.values()),
        "by_day": by_day,
        "heatmap": {
            "days": days,
            "max_tokens": max_tokens,
            "active_days": active_days,
            "total_days": len(days),
        },
    }


def _fmt_tok_compact(n: int) -> str:
    sign = "-" if n < 0 else ""
    a = abs(int(n))
    if a < 1_000:
        return f"{sign}{a}"
    units = ("K", "M", "B", "T")
    idx = 0
    val = a / 1_000.0
    while val >= 999.95 and idx < len(units) - 1:
        val /= 1_000.0
        idx += 1
    decimals = 1 if val >= 100 else 2
    text = f"{val:.{decimals}f}".rstrip("0").rstrip(".")
    return f"{sign}{text}{units[idx]}"


def format_usage_report(stats: dict[str, Any]) -> str:
    """Format aggregated usage stats as a concise Markdown summary and table."""
    totals = stats.get("totals") or {}
    today = stats.get("today") or {}
    period = stats.get("period", "all")
    model_filter = stats.get("model_filter")
    project_filter = stats.get("project_filter")

    def project_text(value: str) -> str:
        return escape(" ".join(value.splitlines())).replace("|", "&#124;").replace("`", "&#96;")

    header = f"### Codex Usage ({period})"
    if model_filter:
        header += f" — model: `{model_filter}`"
    if project_filter is not None:
        label = next(
            (row["display_name"] for row in stats.get("projects", ()) if row["project_key"] == project_filter),
            "Unknown project" if project_filter == UNKNOWN_PROJECT else project_filter,
        )
        header += f" — project: {project_text(label)}"

    hit_str = (
        f"{totals['cache_hit_rate']}%"
        if totals.get("cache_hit_rate") is not None
        else "N/A"
    )
    today_hit = (
        f"{today['cache_hit_rate']}%"
        if today.get("cache_hit_rate") is not None
        else "N/A"
    )

    lines = [
        header,
        (
            f"- **Period Total**: {totals.get('runs', 0)} runs "
            f"(done={totals.get('done_runs', 0)}, error={totals.get('error_runs', 0)}, "
            f"cancelled={totals.get('cancelled_runs', 0)}) | "
            f"**Total**: `{_fmt_tok_compact(int(totals.get('total_tokens', 0)))}` "
            f"({int(totals.get('total_tokens', 0)):,}) | "
            f"in=`{_fmt_tok_compact(int(totals.get('input_tokens', 0)))}` "
            f"(cached=`{_fmt_tok_compact(int(totals.get('cached_input_tokens', 0)))}`, hit={hit_str}) | "
            f"out=`{_fmt_tok_compact(int(totals.get('output_tokens', 0)))}` "
            f"(reasoning=`{_fmt_tok_compact(int(totals.get('reasoning_output_tokens', 0)))}`)"
        ),
        (
            f"- **Today**: {today.get('runs', 0)} runs | "
            f"`{_fmt_tok_compact(int(today.get('total_tokens', 0)))}` "
            f"({int(today.get('total_tokens', 0)):,}) | cache hit={today_hit}"
        ),
    ]
    if totals.get("unverified_runs"):
        lines.append(f"- Runs without verified input/output usage: {totals['unverified_runs']}")
    if totals.get("unattributed_tokens"):
        lines.append(f"- Legacy tokens without an input/output split: {totals['unattributed_tokens']:,}")

    heatmap = stats.get("heatmap") or {}
    heatmap_days = heatmap.get("days") or []
    if heatmap_days:
        strip = "".join("·░▒▓█"[day["level"]] for day in heatmap_days[-14:])
        active_days = heatmap["active_days"]
        peak_summary = "none"
        if active_days:
            if heatmap["max_tokens"]:
                peak_day = max(
                    heatmap_days, key=lambda day: day["total_tokens"] + day.get("unattributed_tokens", 0)
                )
                peak_summary = f"{peak_day['date']} ({_fmt_tok_compact(int(heatmap['max_tokens']))} tok)"
            else:
                peak_day = max(heatmap_days, key=lambda day: day["runs"])
                peak_summary = f"{peak_day['date']} ({peak_day['runs']:,} runs)"
        lines.append(
            f"- **Last 14 days** `{strip}` | {active_days}/{heatmap['total_days']} active days "
            f"| peak day {peak_summary}"
        )

    by_project = stats.get("by_project") or []
    if by_project and (project_filter is None or len(stats.get("projects", ())) > 1):
        lines.extend(["", "**By Project**", "", "| Project | Runs | Total |", "| :--- | ---: | ---: |"])
        for row in by_project:
            tokens = row["total_tokens"] + row["unattributed_tokens"]
            lines.append(f"| {project_text(row['display_name'])} | {row['runs']:,} | {_fmt_tok_compact(tokens)} |")

    by_model = stats.get("by_model") or []
    if by_model:
        lines.extend(
            [
                "",
                "| Model | Runs | Total | Input | Cached (Hit%) | Output | Reasoning |",
                "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for row in by_model:
            r_hit = (
                f"{row['cache_hit_rate']}%"
                if row.get("cache_hit_rate") is not None
                else "N/A"
            )
            lines.append(
                f"| `{row['model']}` | {row['runs']} | "
                f"{_fmt_tok_compact(int(row['total_tokens']))} | "
                f"{_fmt_tok_compact(int(row['input_tokens']))} | "
                f"{_fmt_tok_compact(int(row['cached_input_tokens']))} ({r_hit}) | "
                f"{_fmt_tok_compact(int(row['output_tokens']))} | "
                f"{_fmt_tok_compact(int(row['reasoning_output_tokens']))} |"
            )

    by_day = stats.get("by_day") or []
    if by_day:
        lines.extend(["", "**Recent Days**:"])
        for day_row in by_day[:7]:
            d_hit = (
                f"{day_row['cache_hit_rate']}%"
                if day_row.get("cache_hit_rate") is not None
                else "N/A"
            )
            lines.append(
                f"- `{day_row['date']}`: {day_row['runs']} runs, "
                f"`{_fmt_tok_compact(int(day_row['total_tokens']))}` "
                f"(cached={_fmt_tok_compact(int(day_row['cached_input_tokens']))}, hit={d_hit})"
            )

    return "\n".join(lines)


def _parse_github_repo_slug(remote_url: str | None) -> str | None:
    if not remote_url:
        return None
    m = re.search(
        r"github\.com[:/]([A-Za-z0-9._-]+/[A-Za-z0-9._-]+?)(?:\.git)?/?$",
        remote_url.strip(),
    )
    return m.group(1) if m else None


def load_install_meta(base_dir: Path | None = None) -> dict[str, Any]:
    """Load install_meta.json from installed plugin/skill dir, or inspect Git repo directly."""
    candidates: list[Path] = []
    if base_dir is not None:
        candidates.append(base_dir / "install_meta.json")
    candidates.extend([SKILL_DIR / "install_meta.json", SCRIPT_DIR.parent / "install_meta.json"])

    for cand in candidates:
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass

    if is_git_repo(SCRIPT_DIR):
        try:
            root = get_git_root(SCRIPT_DIR)
            commit_res = run_git(root, ["rev-parse", "HEAD"], timeout=5)
            short_res = run_git(root, ["rev-parse", "--short", "HEAD"], timeout=5)
            branch_res = run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=5)
            remote_res = run_git(root, ["remote", "get-url", "origin"], timeout=5)
            commit = commit_res.stdout.strip() if commit_res.returncode == 0 else None
            short_commit = short_res.stdout.strip() if short_res.returncode == 0 else None
            branch = branch_res.stdout.strip() if branch_res.returncode == 0 else DEFAULT_UPDATE_BRANCH
            if not branch or branch == "HEAD":
                branch = DEFAULT_UPDATE_BRANCH
            remote_url = remote_res.stdout.strip() if remote_res.returncode == 0 else None
            return {
                "repo": _parse_github_repo_slug(remote_url) or DEFAULT_UPDATE_REPO,
                "remote_url": remote_url,
                "branch": branch,
                "commit": commit or None,
                "short_commit": short_commit or None,
                "source_repo_dir": str(root),
            }
        except Exception:
            pass

    return {
        "repo": DEFAULT_UPDATE_REPO,
        "branch": DEFAULT_UPDATE_BRANCH,
    }


def _github_api_get_json(url: str, timeout: int = 5) -> dict[str, Any]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": PLUGIN_NAME,
    }
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Unexpected GitHub API JSON response.")
        return data


def _fetch_github_latest_commit(
    repo: str, branch: str, local_commit: str | None
) -> dict[str, Any]:
    url = f"https://api.github.com/repos/{repo}/commits/{branch}"
    data = _github_api_get_json(url, timeout=5)
    remote_commit = str(data.get("sha") or "").strip()
    if not remote_commit:
        raise ValueError("GitHub API returned empty commit SHA.")
    commit_obj = data.get("commit") if isinstance(data.get("commit"), dict) else {}
    raw_msg = str(commit_obj.get("message") or "").splitlines()
    latest_msg = raw_msg[0].strip() if raw_msg else ""
    committer = commit_obj.get("committer") if isinstance(commit_obj.get("committer"), dict) else {}
    author = commit_obj.get("author") if isinstance(commit_obj.get("author"), dict) else {}
    latest_date = str(committer.get("date") or author.get("date") or "")

    result: dict[str, Any] = {
        "remote_commit": remote_commit,
        "remote_short_commit": remote_commit[:7],
        "latest_commit_message": latest_msg or None,
        "latest_commit_date": latest_date or None,
        "commits_behind": None,
        "compare_status": None,
        "recent_commits": [],
        "compare_url": str(data.get("html_url") or f"https://github.com/{repo}"),
        "method": "github_api",
    }

    if local_commit and not remote_commit.startswith(local_commit) and not local_commit.startswith(remote_commit):
        try:
            cmp_url = f"https://api.github.com/repos/{repo}/compare/{local_commit}...{branch}"
            cmp_data = _github_api_get_json(cmp_url, timeout=5)
            ahead_by = cmp_data.get("ahead_by")
            if isinstance(ahead_by, int):
                result["commits_behind"] = ahead_by
            if isinstance(cmp_data.get("status"), str):
                result["compare_status"] = cmp_data["status"]
            if isinstance(cmp_data.get("html_url"), str) and cmp_data["html_url"]:
                result["compare_url"] = cmp_data["html_url"]
            raw_commits = cmp_data.get("commits")
            if isinstance(raw_commits, list):
                recent: list[dict[str, str]] = []
                for entry in reversed(raw_commits[-5:]):
                    if not isinstance(entry, dict):
                        continue
                    c_sha = str(entry.get("sha") or "")[:7]
                    c_obj = entry.get("commit") if isinstance(entry.get("commit"), dict) else {}
                    c_msg_lines = str(c_obj.get("message") or "").splitlines()
                    c_msg = c_msg_lines[0].strip() if c_msg_lines else ""
                    c_committer = (
                        c_obj.get("committer") if isinstance(c_obj.get("committer"), dict) else {}
                    )
                    c_date = str(c_committer.get("date") or "")
                    if c_sha:
                        recent.append({"sha": c_sha, "message": c_msg, "date": c_date})
                result["recent_commits"] = recent
        except Exception:
            pass

    return result


def _fetch_git_ls_remote_commit(remote_url: str, branch: str) -> dict[str, Any]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    proc = subprocess.run(
        ["git", "ls-remote", "--heads", remote_url, branch],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=8,
        env=env,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"git ls-remote failed: {detail}")
    for line in proc.stdout.splitlines():
        parts = line.split()
        if parts and re.fullmatch(r"[0-9a-fA-F]{40}", parts[0]):
            sha = parts[0]
            return {
                "remote_commit": sha,
                "remote_short_commit": sha[:7],
                "latest_commit_message": None,
                "latest_commit_date": None,
                "commits_behind": None,
                "recent_commits": [],
                "compare_url": None,
                "method": "git_ls_remote",
            }
    raise RuntimeError(f"Branch '{branch}' not found at {remote_url}")


def _can_auto_update_repo(source_repo_dir: str | None) -> bool:
    if not source_repo_dir:
        return False
    p = Path(source_repo_dir)
    if not (p.is_dir() and (p / "install.py").is_file() and os.access(p, os.W_OK)):
        return False
    git_dir = p / ".git"
    if git_dir.exists() and not os.access(git_dir, os.W_OK):
        return False
    return is_git_repo(p)


def _is_valid_github_repo_slug(repo: str | None) -> bool:
    return bool(repo and re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", repo.strip()))


def _resolve_update_mode(
    source_repo_dir: str | None, repo: str | None, branch: str | None
) -> str | None:
    if _can_auto_update_repo(source_repo_dir):
        return "git"
    if _is_valid_github_repo_slug(repo) and isinstance(branch, str) and branch.strip():
        return "github_archive"
    return None


def _build_update_command(
    update_mode: str | None, source_repo_dir: str | None
) -> str | None:
    if update_mode == "git" and source_repo_dir:
        return f"cd {shlex.quote(source_repo_dir)} && git pull --ff-only && python3 install.py"
    if update_mode == "github_archive":
        return f"python3 {shlex.quote(str(Path(__file__).resolve()))} update"
    return None


def _installed_update_repo(meta: dict[str, Any]) -> str:
    repo = meta.get("repo")
    if not isinstance(repo, str) or not repo.strip() or repo.strip().casefold() == LEGACY_UPDATE_REPO.casefold():
        return DEFAULT_UPDATE_REPO
    return repo.strip()


def check_github_update(
    data_dir: Path,
    *,
    force: bool = False,
    repo: str | None = None,
    branch: str | None = None,
    install_base_dir: Path | None = None,
) -> dict[str, Any]:
    """Check GitHub (or git ls-remote fallback) for newer commits with 6h caching."""
    meta = load_install_meta(install_base_dir)
    target_repo = (
        (repo or os.environ.get("CODEX_WORKER_UPDATE_REPO") or _installed_update_repo(meta))
        .strip()
    )
    target_branch = (
        (
            branch
            or os.environ.get("CODEX_WORKER_UPDATE_BRANCH")
            or meta.get("branch")
            or DEFAULT_UPDATE_BRANCH
        )
        .strip()
    )
    local_commit = meta.get("commit") if isinstance(meta.get("commit"), str) else None
    local_short = (
        meta.get("short_commit")
        if isinstance(meta.get("short_commit"), str)
        else (local_commit[:7] if local_commit else None)
    )
    source_repo_dir = (
        str(meta["source_repo_dir"])
        if isinstance(meta.get("source_repo_dir"), str) and meta["source_repo_dir"]
        else None
    )
    update_mode = _resolve_update_mode(source_repo_dir, target_repo, target_branch)
    can_auto = update_mode is not None
    update_cmd = _build_update_command(update_mode, source_repo_dir)

    cache_path = data_dir / UPDATE_CACHE_FILENAME
    if not force and cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if (
                isinstance(cached, dict)
                and cached.get("ok") is True
                and cached.get("repo") == target_repo
                and cached.get("branch") == target_branch
                and cached.get("local_commit") == local_commit
                and isinstance(cached.get("checked_at"), (int, float))
                and (time.time() - float(cached["checked_at"])) < UPDATE_CACHE_TTL_SEC
            ):
                cached["cached"] = True
                cached["can_auto_update"] = can_auto
                cached["update_mode"] = update_mode
                cached["source_repo_dir"] = source_repo_dir
                cached["update_command"] = update_cmd
                return cached
        except Exception:
            pass

    remote_info: dict[str, Any] | None = None
    api_err: str | None = None
    try:
        remote_info = _fetch_github_latest_commit(target_repo, target_branch, local_commit)
    except Exception as exc:
        api_err = str(exc)

    if remote_info is None:
        fallback_remote = (
            str(meta["remote_url"])
            if isinstance(meta.get("remote_url"), str) and meta["remote_url"]
            else f"git@github.com:{target_repo}.git"
        )
        try:
            remote_info = _fetch_git_ls_remote_commit(fallback_remote, target_branch)
        except Exception as ls_exc:
            return {
                "ok": False,
                "update_available": False,
                "repo": target_repo,
                "branch": target_branch,
                "local_commit": local_commit,
                "local_short_commit": local_short,
                "remote_commit": None,
                "remote_short_commit": None,
                "commits_behind": None,
                "latest_commit_message": None,
                "latest_commit_date": None,
                "recent_commits": [],
                "compare_url": f"https://github.com/{target_repo}",
                "source_repo_dir": source_repo_dir,
                "can_auto_update": can_auto,
                "update_mode": update_mode,
                "update_command": update_cmd,
                "method": None,
                "checked_at": time.time(),
                "cached": False,
                "error": f"GitHub API failed ({api_err}); git ls-remote failed ({ls_exc})",
            }

    remote_commit = str(remote_info["remote_commit"])
    remote_short = str(remote_info["remote_short_commit"])
    commits_behind = remote_info.get("commits_behind")
    compare_status = remote_info.get("compare_status")
    same_or_ahead = bool(
        commits_behind == 0 and compare_status in ("identical", "behind")
    )
    update_available = bool(
        local_commit
        and remote_commit
        and not remote_commit.startswith(local_commit)
        and not local_commit.startswith(remote_commit)
        and not same_or_ahead
    )
    compare_url = remote_info.get("compare_url")
    if not compare_url:
        if update_available and local_short:
            compare_url = f"https://github.com/{target_repo}/compare/{local_short}...{remote_short}"
        else:
            compare_url = f"https://github.com/{target_repo}"

    result = {
        "ok": True,
        "update_available": update_available,
        "repo": target_repo,
        "branch": target_branch,
        "local_commit": local_commit,
        "local_short_commit": local_short,
        "remote_commit": remote_commit,
        "remote_short_commit": remote_short,
        "commits_behind": commits_behind,
        "latest_commit_message": remote_info.get("latest_commit_message"),
        "latest_commit_date": remote_info.get("latest_commit_date"),
        "recent_commits": remote_info.get("recent_commits") or [],
        "compare_url": compare_url,
        "source_repo_dir": source_repo_dir,
        "can_auto_update": can_auto,
        "update_mode": update_mode,
        "update_command": update_cmd,
        "method": remote_info.get("method"),
        "checked_at": time.time(),
        "cached": False,
        "error": None,
    }
    try:
        atomic_write_json(cache_path, result, indent=None)
    except OSError:
        pass
    return result


def _download_github_archive(
    repo: str, ref: str, branch: str, dest_path: Path, timeout: int = 30
) -> None:
    headers = {"User-Agent": PLUGIN_NAME}
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    urls = [
        f"https://api.github.com/repos/{repo}/tarball/{ref}",
        f"https://github.com/{repo}/archive/refs/heads/{branch}.tar.gz",
    ]
    last_exc: Exception | None = None
    for url in urls:
        req_headers = dict(headers)
        if "api.github.com" in url:
            req_headers["Accept"] = "application/vnd.github+json"
        req = urllib.request.Request(url, headers=req_headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                with dest_path.open("wb") as fh:
                    shutil.copyfileobj(resp, fh)
            if dest_path.stat().st_size > 0:
                return
        except Exception as exc:
            last_exc = exc
    raise RuntimeError(f"Failed to download GitHub archive for {repo}@{branch}: {last_exc}")


def _safe_extract_tar_gz(archive_path: Path, dest_dir: Path) -> tuple[Path, str | None]:
    """Safely extract a GitHub .tar.gz archive and return (source_root, pax_commit_sha)."""
    import tarfile

    dest_resolved = dest_dir.resolve()
    pax_commit: str | None = None
    with tarfile.open(archive_path, "r:gz") as tf:
        raw_comment = tf.pax_headers.get("comment") if isinstance(tf.pax_headers, dict) else None
        if isinstance(raw_comment, str) and re.fullmatch(r"[0-9a-fA-F]{40}", raw_comment.strip()):
            pax_commit = raw_comment.strip()
        members = tf.getmembers()
        for member in members:
            if member.issym() or member.islnk() or member.isdev():
                raise ValueError(f"Refusing unsafe archive member: {member.name}")
            member_path = (dest_resolved / member.name).resolve()
            if member_path != dest_resolved and dest_resolved not in member_path.parents:
                raise ValueError(f"Archive path traversal detected: {member.name}")
        for member in members:
            tf.extract(member, path=dest_resolved)

    roots = [child for child in dest_resolved.iterdir() if child.is_dir() and (child / "install.py").is_file()]
    if len(roots) == 1:
        return roots[0], pax_commit
    if (dest_resolved / "install.py").is_file():
        return dest_resolved, pax_commit
    raise RuntimeError("Downloaded archive does not contain install.py.")


def _infer_install_args(
    meta: dict[str, Any], install_base_dir: Path | None, *,
    data_dir: Path | None = None, skip_reload: bool = False, force_reload: bool = False,
) -> list[str]:
    args: list[str] = []
    plugins_dir = meta.get("plugins_dir")
    skills_dir = meta.get("skills_dir")

    if not plugins_dir and install_base_dir is not None and install_base_dir.name in (PLUGIN_NAME, LEGACY_PLUGIN_NAME):
        plugins_dir = str(install_base_dir.parent)
    if not skills_dir and install_base_dir is not None and install_base_dir.name == "codex-worker":
        skills_dir = str(install_base_dir.parent)

    if isinstance(plugins_dir, str) and plugins_dir.strip():
        args.extend(["--plugins-dir", plugins_dir.strip()])
    if isinstance(skills_dir, str) and skills_dir.strip():
        args.extend(["--skills-dir", skills_dir.strip()])
    if plugins_dir and "skills_dir" in meta and not skills_dir:
        args.append("--plugin-only")
    if skills_dir and "plugins_dir" in meta and not plugins_dir:
        args.append("--skill-only")
    if data_dir is not None:
        args.extend(["--data-dir", str(data_dir.resolve())])
    if skip_reload:
        args.append("--skip-reload")
    if force_reload:
        args.append("--force-reload")
    return args


def _update_install_result(
    proc: subprocess.CompletedProcess[str], data_dir: Path, install_base_dir: Path | None,
) -> dict[str, Any]:
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        result = {"ok": False, "error": f"install.py failed: {detail}"}
        if proc.returncode == LEGACY_CUTOVER_DEFERRED:
            result.update(reload_deferred=True, reload_message=detail)
        return result
    # A legacy invocation may be reading the retained backup; leave its cache alone.
    if (install_base_dir is None or install_base_dir.name != LEGACY_PLUGIN_NAME) and (
        data_dir.resolve() != get_default_plugin_data_dir(LEGACY_PLUGIN_NAME).resolve()
    ):
        try:
            (data_dir / UPDATE_CACHE_FILENAME).unlink(missing_ok=True)
        except OSError:
            pass
    return {"ok": True}


def _apply_github_archive_update(
    data_dir: Path,
    meta: dict[str, Any],
    *,
    target_repo: str,
    target_branch: str,
    install_base_dir: Path | None = None,
    skip_reload: bool = False,
    force_reload: bool = False,
) -> dict[str, Any]:
    """Download latest tarball from GitHub and run install.py without needing a local Git repo."""
    if not _is_valid_github_repo_slug(target_repo):
        return {"ok": False, "error": f"Invalid GitHub repository slug: {target_repo}"}

    before_full = meta.get("commit") if isinstance(meta.get("commit"), str) else None
    before_commit = (
        meta.get("short_commit")
        if isinstance(meta.get("short_commit"), str)
        else (before_full[:7] if before_full else None)
    )

    remote_full: str | None = None
    try:
        latest = _fetch_github_latest_commit(target_repo, target_branch, before_full)
        remote_full = str(latest.get("remote_commit") or "").strip() or None
    except Exception:
        remote_full = None

    tmp_dir = Path(tempfile.mkdtemp(prefix="codex-worker-update-"))
    try:
        archive_path = tmp_dir / "repo.tar.gz"
        ref = remote_full or target_branch
        _download_github_archive(target_repo, ref, target_branch, archive_path, timeout=30)
        extracted_root, pax_commit = _safe_extract_tar_gz(archive_path, tmp_dir / "src")
        after_full = remote_full or pax_commit
        after_commit = after_full[:7] if after_full else None

        install_cmd = [
            sys.executable,
            str(extracted_root / "install.py"),
            "--skip-doctor",
            *_infer_install_args(meta, install_base_dir, data_dir=data_dir,
                                 skip_reload=skip_reload, force_reload=force_reload),
        ]

        env = os.environ.copy()
        env["CODEX_WORKER_DATA_DIR"] = str(data_dir.resolve())
        env["CODEX_WORKER_INSTALL_REPO"] = target_repo
        env["CODEX_WORKER_INSTALL_BRANCH"] = target_branch
        env["CODEX_WORKER_INSTALL_SOURCE_DIR"] = ""
        env["CODEX_WORKER_INSTALL_METHOD"] = "github_archive"
        if after_full:
            env["CODEX_WORKER_INSTALL_COMMIT"] = after_full

        inst_proc = subprocess.run(
            install_cmd,
            cwd=str(extracted_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            env=env,
        )
        result = _update_install_result(inst_proc, data_dir, install_base_dir)
        if not result["ok"]:
            return result
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    updated = bool(after_commit and before_commit != after_commit)
    if before_commit and after_commit and before_commit != after_commit:
        msg = f"Updated {before_commit} -> {after_commit} from GitHub and reinstalled plugin."
    elif after_commit and not before_commit:
        msg = f"Synced to {after_commit} from GitHub and reinstalled plugin."
    else:
        msg = f"Already at {after_commit or 'latest'}; reinstalled plugin from GitHub."
    return {
        "ok": True,
        "updated": updated,
        "method": "github_archive",
        "before_commit": before_commit,
        "after_commit": after_commit,
        "after_full_commit": after_full,
        "source_repo_dir": None,
        "message": msg,
    }


def apply_local_update(
    data_dir: Path,
    *,
    install_base_dir: Path | None = None,
    skip_reload: bool = False,
    force_reload: bool = False,
) -> dict[str, Any]:
    """Pull fast-forward updates from local Git repo when writable, else download from GitHub."""
    if install_base_dir is None and (SCRIPT_DIR.parent / "install_meta.json").is_file():
        install_base_dir = SCRIPT_DIR.parent
    meta = load_install_meta(install_base_dir)
    target_repo = (
        (os.environ.get("CODEX_WORKER_UPDATE_REPO") or _installed_update_repo(meta))
        .strip()
    )
    target_branch = (
        (
            os.environ.get("CODEX_WORKER_UPDATE_BRANCH")
            or meta.get("branch")
            or DEFAULT_UPDATE_BRANCH
        )
        .strip()
        or DEFAULT_UPDATE_BRANCH
    )

    source_raw = meta.get("source_repo_dir")
    if not isinstance(source_raw, str) or not source_raw.strip() or not _can_auto_update_repo(source_raw):
        return _apply_github_archive_update(
            data_dir,
            meta,
            target_repo=target_repo,
            target_branch=target_branch,
            install_base_dir=install_base_dir,
            skip_reload=skip_reload,
            force_reload=force_reload,
        )

    source_repo = Path(source_raw)
    st_res = run_git(source_repo, ["status", "--porcelain"], timeout=5)
    if st_res.returncode != 0:
        return {"ok": False, "error": f"git status failed: {st_res.stderr.strip()}"}
    if st_res.stdout.strip():
        return {
            "ok": False,
            "error": "Local repository has uncommitted changes; commit or stash them before updating.",
        }

    branch = target_branch
    before_res = run_git(source_repo, ["rev-parse", "--short", "HEAD"], timeout=5)
    before_commit = before_res.stdout.strip() if before_res.returncode == 0 else None

    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    pull_proc = subprocess.run(
        ["git", "-C", str(source_repo), "pull", "--ff-only", "origin", branch],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        env=env,
    )
    if pull_proc.returncode != 0:
        detail = (pull_proc.stderr or pull_proc.stdout).strip() or f"exit {pull_proc.returncode}"
        return {"ok": False, "error": f"git pull --ff-only failed: {detail}"}

    after_short_res = run_git(source_repo, ["rev-parse", "--short", "HEAD"], timeout=5)
    after_full_res = run_git(source_repo, ["rev-parse", "HEAD"], timeout=5)
    after_commit = after_short_res.stdout.strip() if after_short_res.returncode == 0 else None
    after_full = after_full_res.stdout.strip() if after_full_res.returncode == 0 else None

    install_cmd = [
        sys.executable,
        str(source_repo / "install.py"),
        "--skip-doctor",
        *_infer_install_args(meta, install_base_dir, data_dir=data_dir,
                             skip_reload=skip_reload, force_reload=force_reload),
    ]
    install_env = {**os.environ, "CODEX_WORKER_DATA_DIR": str(data_dir.resolve())}
    inst_proc = subprocess.run(
        install_cmd,
        cwd=str(source_repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        env=install_env,
    )
    result = _update_install_result(inst_proc, data_dir, install_base_dir)
    if not result["ok"]:
        return result

    updated = bool(before_commit and after_commit and before_commit != after_commit)
    msg = (
        f"Updated {before_commit} -> {after_commit} and reinstalled plugin."
        if updated
        else f"Already at {after_commit or 'latest'}; reinstalled plugin."
    )
    return {
        "ok": True,
        "updated": updated,
        "method": "git",
        "before_commit": before_commit,
        "after_commit": after_commit,
        "after_full_commit": after_full,
        "source_repo_dir": str(source_repo),
        "message": msg,
    }


def format_update_report(info: dict[str, Any]) -> str:
    """Format GitHub update check info as concise Markdown."""
    if not info.get("ok"):
        return f"### agy-codex-worker Update Check Failed\n- Error: `{info.get('error')}`"

    repo = info.get("repo") or DEFAULT_UPDATE_REPO
    branch = info.get("branch") or DEFAULT_UPDATE_BRANCH
    local_s = info.get("local_short_commit") or "unknown"
    remote_s = info.get("remote_short_commit") or "unknown"
    behind = info.get("commits_behind")

    if info.get("update_available"):
        behind_note = f" ({behind} commits behind)" if isinstance(behind, int) else ""
        status_line = f"**Update available**{behind_note}: `{local_s}` → `{remote_s}`"
    elif not info.get("local_commit"):
        status_line = f"**Local version unknown** (remote latest on `{repo}@{branch}`: `{remote_s}`)"
    else:
        status_line = f"**Up to date** on `{repo}@{branch}` (`{local_s}`)"

    lines = [
        f"### agy-codex-worker Update Check (`{repo}@{branch}`)",
        f"- {status_line}",
    ]
    if info.get("latest_commit_message"):
        lines.append(f"- Latest commit: `{remote_s}` — {info['latest_commit_message']}")
    recent = info.get("recent_commits") or []
    if recent:
        lines.append("- Recent commits:")
        for c in recent:
            lines.append(f"  - `{c.get('sha')}` {c.get('message')}")
    if info.get("compare_url"):
        lines.append(f"- Compare: {info['compare_url']}")
    if (info.get("update_available") or not info.get("local_commit")) and info.get("update_command"):
        lines.append(f"- Update command: `{info['update_command']}`")
    return "\n".join(lines)


def run_doctor() -> int:
    """Validate local prerequisites (Python, codex CLI, auth, configs, schema, git)."""
    codex_home = get_codex_home()
    env = build_exec_env()
    checks: dict[str, dict[str, Any]] = {}
    all_required_ok = True

    # 1. Python & TOML backend
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    checks["python"] = {
        "ok": sys.version_info >= (3, 10),
        "required": True,
        "version": py_ver,
        "tomllib_available": tomllib is not None,
        "toml_backend": "tomllib" if tomllib is not None else "tomli" if tomli is not None else "bundled",
    }
    if not checks["python"]["ok"]:
        all_required_ok = False

    # 2. codex binary + version
    command: list[str] | None = None
    try:
        codex_bin = find_codex_bin()
        command = codex_command(codex_bin)
        ver_str = codex_cli_version(command, env)
        checks["codex_bin"] = {
            "ok": ver_str is not None,
            "required": True,
            "path": codex_bin,
            "command": command,
            "version": ver_str,
        }
        if ver_str is None:
            checks["codex_bin"]["error"] = "Could not read the version from codex --version."
    except Exception as exc:
        checks["codex_bin"] = {
            "ok": False,
            "required": True,
            "error": str(exc),
        }
    if not checks["codex_bin"]["ok"]:
        all_required_ok = False
    if command and checks["codex_bin"]["ok"]:
        fork_supported = probe_codex_exec_fork(command, env)
        checks["codex_exec_fork"] = {"ok": fork_supported, "required": False}
        if not fork_supported:
            failure = CodexForkUnsupported(codex_cli_description(command, env))
            checks["codex_exec_fork"]["warning"] = f"{failure} {failure.diagnostic}"

    # 3. auth.json
    auth_file = codex_home / "auth.json"
    auth_ok = auth_file.is_file() and auth_file.stat().st_size > 0
    checks["auth"] = {
        "ok": auth_ok,
        "required": True,
        "path": str(auth_file),
        "hint": None if auth_ok else "Run 'codex login' to authenticate.",
    }
    if not auth_ok:
        all_required_ok = False

    # 4. config.toml & worker.config.toml + whitelisted summary
    base_cfg_path = codex_home / "config.toml"
    worker_cfg_path = codex_home / "worker.config.toml"
    whitelist_summary: dict[str, Any] = {}
    whitelist_err: str | None = None
    try:
        _, whitelist_summary = collect_isolated_overrides(codex_home)
    except (RuntimeError, OSError, ValueError) as exc:
        whitelist_err = str(exc)

    config_ok = whitelist_err is None
    checks["config"] = {
        "ok": config_ok,
        "required": True,
        "codex_home": str(codex_home),
        "config_toml_exists": base_cfg_path.is_file(),
        "worker_config_exists": worker_cfg_path.is_file(),
        "whitelisted_summary": whitelist_summary,
        "error": whitelist_err,
    }
    if not config_ok:
        all_required_ok = False
    if worker_cfg_path.is_file():
        profile_error = "Could not validate the worker profile because the Codex CLI is unavailable."
        if command and checks["codex_bin"]["ok"]:
            try:
                profile_check = _run_codex_check(command, ("-p", "worker", "mcp", "list"), env)
                profile_error = (
                    None if profile_check.returncode == 0
                    else (profile_check.stderr or profile_check.stdout).strip()
                    or f"codex -p worker mcp list exited with code {profile_check.returncode}."
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                profile_error = str(exc)
        checks["worker_profile"] = {
            "ok": profile_error is None,
            "required": True,
            "path": str(worker_cfg_path),
            "error": profile_error,
        }
        if profile_error is not None:
            all_required_ok = False

    # 5. handoff_schema.json
    schema_ok = False
    schema_err: str | None = None
    if DEFAULT_SCHEMA.is_file():
        try:
            json.loads(DEFAULT_SCHEMA.read_text(encoding="utf-8"))
            schema_ok = True
        except Exception as exc:
            schema_err = str(exc)
    else:
        schema_err = "Schema file missing"
    checks["schema"] = {
        "ok": schema_ok,
        "required": True,
        "path": str(DEFAULT_SCHEMA),
        "error": schema_err,
    }
    if not schema_ok:
        all_required_ok = False

    # 6. git (informational, required for --worktree)
    git_bin = shutil.which("git", path=env.get("PATH"))
    git_ok = False
    git_ver: str | None = None
    if git_bin:
        try:
            gp = subprocess.run(
                [git_bin, "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            git_ok = gp.returncode == 0
            git_ver = gp.stdout.strip()
        except Exception:
            git_ok = False
    checks["git"] = {
        "ok": git_ok,
        "required": False,
        "path": git_bin,
        "version": git_ver,
    }

    report = {
        "ok": all_required_ok,
        "recommended_config_mode": "isolated",
        "checks": checks,
    }
    if os.name == "nt":
        report["windows_sandbox_guidance"] = windows_sandbox_guidance(codex_home)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if all_required_ok else 1


def add_shared_options(parser: argparse.ArgumentParser, default_mode: str = "write") -> None:
    """Register CLI flags shared by `exec`, `resume`, `fork`, and `review`."""
    parser.add_argument("-C", "--cwd", help="Working directory for Codex (default: current directory).")
    parser.add_argument(
        "--mode",
        choices=["write", "read-only"],
        default=default_mode,
        help=f"Sandbox mode (default: {default_mode}).",
    )
    parser.add_argument(
        "--config-mode",
        choices=["isolated", "profile", "inherit"],
        default="isolated",
        help="Config isolation mode: isolated (whitelist via --ignore-user-config, default), profile (-p worker), or inherit.",
    )
    parser.add_argument("-m", "--model", default=None, help="Override Codex model.")
    parser.add_argument(
        "--effort",
        choices=["low", "medium", "high", "xhigh"],
        default=None,
        help="Override model_reasoning_effort.",
    )
    parser.add_argument(
        "--persist", action="store_true", help="Keep session on disk (disable --ephemeral)."
    )
    parser.add_argument(
        "--add-dir", action="append", default=[], help="Extra directory for write tasks (repeatable)."
    )
    parser.add_argument(
        "--raw", action="store_true", help="Disable JSON output schema; return raw text."
    )
    parser.add_argument("--search", action="store_true", help="Enable live web search.")
    parser.add_argument(
        "--no-worker-profile",
        action="store_true",
        help="Deprecated alias for `--config-mode inherit`.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress live stderr progress milestones.",
    )
    parser.add_argument(
        "--no-panel-sync",
        action="store_true",
        help="Do not sync live run progress to the agy-codex-worker MCP panel runs directory.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=1200,
        help="Inactivity timeout in seconds counted from the latest command/event start (default: 1200).",
    )
    parser.add_argument(
        "--log-dir", help="Directory for run logs and outputs (default: codex-worker-runs in system temp)."
    )


def main() -> int:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Orchestrate OpenAI Codex CLI cleanly.")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    p_exec = subparsers.add_parser("exec", help="Run a new non-interactive Codex task.")
    add_shared_options(p_exec, default_mode="write")
    p_exec.add_argument(
        "--worktree",
        nargs="?",
        const="",
        default=None,
        metavar="NAME",
        help="Run inside a newly created isolated Git worktree (optionally named NAME).",
    )
    p_exec.add_argument("--prompt", default=None, help="Task prompt.")
    p_exec.add_argument("--prompt-file", default=None, help="File containing the task prompt.")

    p_resume = subparsers.add_parser("resume", help="Resume an existing Codex session.")
    add_shared_options(p_resume, default_mode="write")
    p_resume.add_argument(
        "session_id", nargs="?", default=None, help="Session ID to resume (or pass --last)."
    )
    p_resume.add_argument("--last", action="store_true", help="Resume the most recent session.")
    p_resume.add_argument("--prompt", default=None, help="Follow-up instructions.")
    p_resume.add_argument(
        "--prompt-file", default=None, help="File containing follow-up instructions."
    )

    p_fork = subparsers.add_parser(
        "fork", help="Fork an existing Codex session into a new independent session."
    )
    add_shared_options(p_fork, default_mode="write")
    p_fork.add_argument(
        "--worktree",
        nargs="?",
        const="",
        default=None,
        metavar="NAME",
        help="Run the forked session inside a newly created isolated Git worktree (optionally named NAME).",
    )
    p_fork.add_argument("session_id", help="Base session ID to fork from.")
    p_fork.add_argument("--prompt", default=None, help="Task instructions for the forked branch.")
    p_fork.add_argument(
        "--prompt-file", default=None, help="File containing task instructions."
    )

    p_review = subparsers.add_parser("review", help="Run a read-only code review.")
    add_shared_options(p_review, default_mode="read-only")
    p_review.add_argument("--base", default=None, help="Review changes against a base branch.")
    p_review.add_argument("--commit", default=None, help="Review a specific commit SHA.")
    p_review.add_argument(
        "--uncommitted", action="store_true", help="Review staged, unstaged, and untracked changes."
    )
    p_review.add_argument("--prompt", default=None, help="Custom review instructions.")
    p_review.add_argument(
        "--prompt-file", default=None, help="File containing custom review instructions."
    )

    subparsers.add_parser("doctor", help="Check local Codex CLI, auth, config, and schema health.")

    p_stats = subparsers.add_parser("stats", help="Show aggregated Codex token usage by project and model.")
    p_stats.add_argument(
        "--period",
        choices=["all", "today", "7d", "30d"],
        default="all",
        help="Aggregation time window (default: all).",
    )
    p_stats.add_argument("--model", default=None, help="Filter stats to a specific model name.")
    p_stats.add_argument("--project", help="Filter by project path key, unique project name, or 'unknown'.")
    p_stats.add_argument(
        "--data-dir",
        default=None,
        help="Override plugin data directory containing runs/ and usage_ledger.jsonl.",
    )
    p_stats.add_argument(
        "--table",
        action="store_true",
        help="Print a Markdown summary table instead of JSON.",
    )
    p_stats.add_argument(
        "--repair",
        action="store_true",
        help="Persist corrections from retained rollouts before printing statistics.",
    )

    snapshots = p_stats.add_mutually_exclusive_group()
    snapshots.add_argument("--snapshot", action="store_true", help="Refresh the durable usage snapshot.")
    snapshots.add_argument("--rebuild-snapshot", action="store_true", help="Rebuild the snapshot from source data.")

    p_check_upd = subparsers.add_parser(
        "check-update", help="Check GitHub for newer commits of agy-codex-worker."
    )
    p_check_upd.add_argument(
        "--force", action="store_true", help="Bypass the 6-hour local update check cache."
    )
    p_check_upd.add_argument("--repo", default=None, help="Override GitHub owner/repo.")
    p_check_upd.add_argument("--branch", default=None, help="Override GitHub branch.")
    p_check_upd.add_argument("--data-dir", default=None, help="Override plugin data directory.")
    p_check_upd.add_argument(
        "--table", action="store_true", help="Print a Markdown summary instead of JSON."
    )

    p_upd = subparsers.add_parser(
        "update", help="Pull fast-forward updates from origin and reinstall locally."
    )
    p_upd.add_argument("--data-dir", default=None, help="Override plugin data directory.")
    p_upd.add_argument(
        "--skip-reload",
        action="store_true",
        help="Skip refreshing the running Antigravity MCP server.",
    )

    p_wait = subparsers.add_parser("wait", help="Wait for persisted workers without invoking Codex.")
    p_wait.add_argument("--run-id", action="append", required=True, help="Run ID; repeat to wait on multiple workers.")
    p_wait.add_argument("--mode", choices=("any", "all"), default="any")
    p_wait.add_argument("--timeout", type=_positive_seconds, default=900.0, help="Wait budget in seconds (default: 900).")
    p_wait.add_argument("--poll-interval", type=_positive_seconds, default=1.0, help="Poll interval in seconds (default: 1).")
    p_wait.add_argument("--data-dir", help="Override the shared data directory containing runs/.")

    args = parser.parse_args()
    if args.subcommand == "wait":
        try:
            run_ids = validate_run_ids(args.run_id)
            data_dir = Path(args.data_dir).expanduser() if args.data_dir else get_shared_runs_dir().parent
            result, exit_code = wait_for_runs(data_dir, run_ids, args.mode, args.timeout, args.poll_interval)
        except ValueError as exc:
            result, exit_code = {"ok": False, "error": str(exc)}, 2
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return exit_code
    if args.subcommand == "doctor":
        return run_doctor()
    if args.subcommand == "stats":
        data_dir = (
            Path(args.data_dir).expanduser()
            if args.data_dir
            else get_shared_runs_dir().parent
        )
        try:
            project = _normalize_project_filter(args.project)
        except ValueError as exc:
            p_stats.error(str(exc))
        if args.repair:
            print(json.dumps(repair_usage(data_dir), ensure_ascii=False), file=sys.stderr)
        if args.repair or args.snapshot or args.rebuild_snapshot:
            refresh_usage_snapshot(data_dir, rebuild=args.repair or args.rebuild_snapshot)
        try:
            stats = collect_usage_stats(data_dir, period=args.period, model_filter=args.model, project_filter=project)
        except ValueError as exc:
            p_stats.error(str(exc))
        if args.table:
            print(format_usage_report(stats))
        else:
            print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0
    if args.subcommand == "check-update":
        data_dir = (
            Path(args.data_dir).expanduser()
            if args.data_dir
            else get_shared_runs_dir().parent
        )
        info = check_github_update(
            data_dir, force=args.force, repo=args.repo, branch=args.branch
        )
        if args.table:
            print(format_update_report(info))
        else:
            print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0 if info.get("ok") else 1
    if args.subcommand == "update":
        data_dir = (
            Path(args.data_dir).expanduser()
            if args.data_dir
            else get_shared_runs_dir().parent
        )
        res = apply_local_update(data_dir, skip_reload=args.skip_reload)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    try:
        if args.subcommand == "fork" or (
            args.subcommand == "resume" and (args.session_id is not None or not args.last)
        ):
            args.session_id = validate_session_id(args.session_id, "session_id")
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    command = codex_command(find_codex_bin())
    if args.subcommand == "fork":
        try:
            require_codex_exec_fork(command, build_exec_env())
        except CodexForkUnsupported as exc:
            failure = {"ok": False, "error": str(exc), "diagnostic": exc.diagnostic}
            print(json.dumps(failure, ensure_ascii=False, indent=2))
            return 1
    codex_home = get_codex_home()
    initial_cwd = resolve_directory(
        args.cwd if args.cwd is not None else str(Path.cwd()), label="Working directory"
    )
    args.add_dir = [resolve_directory(path, label="--add-dir") for path in args.add_dir]
    run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    log_root = Path(args.log_dir).expanduser() if args.log_dir else temp_root("codex-worker-runs")
    run_dir = log_root.resolve() / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    log_file = run_dir / "codex.log"
    output_file = run_dir / (
        "output.txt" if args.raw or args.subcommand == "review" else "output.json"
    )

    effective_config_mode = resolve_config_mode(args.config_mode, args.no_worker_profile)
    worktree_info: dict[str, str] | None = None
    cwd = initial_cwd
    if args.subcommand in ("exec", "fork") and args.worktree is not None:
        worktree_info = create_isolated_worktree(
            initial_cwd, args.worktree if args.worktree else None, run_id
        )
        cwd = Path(worktree_info["path"])
        emit_progress(
            args.quiet,
            f"worktree={worktree_info['path']} (branch={worktree_info['branch']})",
        )

    cmd = [*command, "exec"]
    read_only = args.mode == "read-only" or args.subcommand == "review"
    sandbox = "read-only" if read_only else "workspace-write"
    has_prompt = False
    prompt_text = ""
    isolated_meta: dict[str, Any] = {}

    try:
        if args.subcommand == "exec":
            prompt_text = read_prompt(args.prompt, args.prompt_file)
            isolated_meta = append_codex_flags(
                cmd,
                args,
                cwd,
                output_file,
                config_mode=effective_config_mode,
                codex_home=codex_home,
                sandbox=sandbox,
                allow_ephemeral=True,
                allow_schema=True,
                allow_extra_dirs=True,
                allow_search=True,
                allow_json=True,
                check_git=True,
            )
            cmd.append(prompt_text)
            has_prompt = True
        elif args.subcommand == "resume":
            prompt_text = read_prompt(args.prompt, args.prompt_file)
            isolated_meta = append_codex_flags(
                cmd,
                args,
                cwd,
                output_file,
                config_mode=effective_config_mode,
                codex_home=codex_home,
                sandbox=sandbox,
                allow_ephemeral=False,
                allow_schema=True,
                allow_extra_dirs=True,
                allow_search=False,
                allow_json=True,
                check_git=True,
                resume=True,
            )
            cmd.append("resume")
            if args.last:
                cmd.append("--last")
            else:
                cmd.append(args.session_id)
            cmd.append(prompt_text)
            has_prompt = True
        elif args.subcommand == "fork":
            prompt_text = read_prompt(args.prompt, args.prompt_file)
            isolated_meta = append_codex_flags(
                cmd,
                args,
                cwd,
                output_file,
                config_mode=effective_config_mode,
                codex_home=codex_home,
                sandbox=sandbox,
                allow_ephemeral=False,
                allow_schema=True,
                allow_extra_dirs=True,
                allow_search=False,
                allow_json=True,
                check_git=True,
            )
            cmd.extend(["fork", args.session_id, prompt_text])
            has_prompt = True
        elif args.subcommand == "review":
            isolated_meta = append_codex_flags(
                cmd,
                args,
                cwd,
                output_file,
                config_mode=effective_config_mode,
                codex_home=codex_home,
                sandbox=sandbox,
                allow_ephemeral=True,
                allow_schema=False,
                allow_extra_dirs=False,
                allow_search=False,
                allow_json=False,
                check_git=False,
            )
            cmd.append("review")
            if args.uncommitted:
                cmd.append("--uncommitted")
            if args.base:
                cmd.extend(["--base", args.base])
            if args.commit:
                cmd.extend(["--commit", args.commit])
            if args.prompt or args.prompt_file:
                prompt_text = read_prompt(args.prompt, args.prompt_file)
                cmd.append(prompt_text)
                has_prompt = True
        else:
            raise ValueError(f"Unsupported subcommand: {args.subcommand}")

        fallback_model = (
            args.model
            or (isolated_meta.get("model") if isinstance(isolated_meta.get("model"), str) else None)
        )
        fallback_effort = (
            args.effort
            or (
                isolated_meta.get("model_reasoning_effort")
                if isinstance(isolated_meta.get("model_reasoning_effort"), str)
                else None
            )
        )
        panel_meta: dict[str, Any] | None = None
        if args.subcommand in ("exec", "resume", "fork") and not args.no_panel_sync:
            project_name, project_path = resolve_project_identity(initial_cwd, worktree_info)
            env_conv_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip() or None
            env_proj_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip() or None
            conv_title: str | None = None
            if env_conv_id:
                conv_info = fetch_antigravity_conversation(env_conv_id)
                if conv_info:
                    conv_title = conv_info.get("conversation_title")
                    if not env_proj_id:
                        env_proj_id = conv_info.get("project_id")
            panel_meta = {
                "run_id": run_id,
                "cwd": str(cwd),
                "project_name": project_name,
                "project_path": project_path,
                "project_id": env_proj_id,
                "conversation_id": env_conv_id,
                "conversation_title": conv_title,
                "mode": args.mode,
                "config_mode": effective_config_mode,
                "model": fallback_model,
                "effort": fallback_effort,
                "prompt": prompt_text,
                "resume_session_id": args.session_id if args.subcommand == "resume" else None,
                "resumed": args.subcommand == "resume",
                "fork_from_session_id": args.session_id if args.subcommand == "fork" else None,
                "worktree": worktree_info,
                "started_at": time.time(),
                "log_file": str(log_file),
                "output_file": str(output_file),
            }
    except Exception:
        cleanup_isolated_worktree(worktree_info)
        raise

    stdin_prompt = prompt_text if has_prompt and os.name == "nt" else None
    if stdin_prompt is not None:
        cmd[-1] = "-"
    summary = run_codex(
        cmd,
        log_file,
        output_file,
        args.timeout,
        quiet=args.quiet,
        fallback_model=fallback_model,
        panel_meta=panel_meta,
        cwd=cwd,
        stdin_prompt=stdin_prompt,
        sandbox=sandbox,
        resume_session_id=args.session_id if args.subcommand == "resume" else None,
        resumed=args.subcommand == "resume",
        fork_from_session_id=args.session_id if args.subcommand == "fork" else None,
        codex_argv_prefix=command,
    )
    summary["config_mode"] = effective_config_mode
    if args.subcommand == "fork":
        summary["fork_from_session_id"] = args.session_id
    if worktree_info is not None:
        summary["worktree"] = worktree_info
    summary["command"] = sanitize_command_for_meta(cmd, has_prompt)

    (run_dir / "meta.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["ok"] else 1


# Bundled from CPython 3.12.2 tomllib, with its modules combined, the unused
# binary-file API removed, EOF coordinates, and TOML 1.1 inline tables.
# SPDX-License-Identifier: MIT
# Copyright (c) 2021 Taneli Hukkinen
# Licensed to PSF under a Contributor Agreement.
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
@lru_cache(maxsize=1)
def _bundled_toml_loader() -> Callable[[str], dict[str, Any]]:
    """Initialize the bundled parser only when neither TOML module is available."""
    import string
    from datetime import time, timezone, tzinfo
    from types import MappingProxyType

    ParseFloat = Callable[[str], Any]
    Key = tuple[str, ...]
    Pos = int

    # E.g.
    # - 00:32:00.999999
    # - 00:32:00
    _TIME_RE_STR = r"([01][0-9]|2[0-3]):([0-5][0-9]):([0-5][0-9])(?:\.([0-9]{1,6})[0-9]*)?"

    RE_NUMBER = re.compile(
        r"""
    0
    (?:
        x[0-9A-Fa-f](?:_?[0-9A-Fa-f])*   # hex
        |
        b[01](?:_?[01])*                 # bin
        |
        o[0-7](?:_?[0-7])*               # oct
    )
    |
    [+-]?(?:0|[1-9](?:_?[0-9])*)         # dec, integer part
    (?P<floatpart>
        (?:\.[0-9](?:_?[0-9])*)?         # optional fractional part
        (?:[eE][+-]?[0-9](?:_?[0-9])*)?  # optional exponent part
    )
    """,
        flags=re.VERBOSE,
    )
    RE_LOCALTIME = re.compile(_TIME_RE_STR)
    RE_DATETIME = re.compile(
        rf"""
    ([0-9]{{4}})-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])  # date, e.g. 1988-10-27
    (?:
        [Tt ]
        {_TIME_RE_STR}
        (?:([Zz])|([+-])([01][0-9]|2[0-3]):([0-5][0-9]))?  # optional time offset
    )?
    """,
        flags=re.VERBOSE,
    )


    def match_to_datetime(match: re.Match) -> datetime | date:
        """Convert a `RE_DATETIME` match to `datetime.datetime` or `datetime.date`.

        Raises ValueError if the match does not correspond to a valid date
        or datetime.
        """
        (
            year_str,
            month_str,
            day_str,
            hour_str,
            minute_str,
            sec_str,
            micros_str,
            zulu_time,
            offset_sign_str,
            offset_hour_str,
            offset_minute_str,
        ) = match.groups()
        year, month, day = int(year_str), int(month_str), int(day_str)
        if hour_str is None:
            return date(year, month, day)
        hour, minute, sec = int(hour_str), int(minute_str), int(sec_str)
        micros = int(micros_str.ljust(6, "0")) if micros_str else 0
        if offset_sign_str:
            tz: tzinfo | None = cached_tz(
                offset_hour_str, offset_minute_str, offset_sign_str
            )
        elif zulu_time:
            tz = timezone.utc
        else:  # local date-time
            tz = None
        return datetime(year, month, day, hour, minute, sec, micros, tzinfo=tz)


    @lru_cache(maxsize=None)
    def cached_tz(hour_str: str, minute_str: str, sign_str: str) -> timezone:
        sign = 1 if sign_str == "+" else -1
        return timezone(
            timedelta(
                hours=sign * int(hour_str),
                minutes=sign * int(minute_str),
            )
        )


    def match_to_localtime(match: re.Match) -> time:
        hour_str, minute_str, sec_str, micros_str = match.groups()
        micros = int(micros_str.ljust(6, "0")) if micros_str else 0
        return time(int(hour_str), int(minute_str), int(sec_str), micros)


    def match_to_number(match: re.Match, parse_float: ParseFloat) -> Any:
        if match.group("floatpart"):
            return parse_float(match.group())
        return int(match.group(), 0)


    ASCII_CTRL = frozenset(chr(i) for i in range(32)) | frozenset(chr(127))

    # Neither of these sets include quotation mark or backslash. They are
    # currently handled as separate cases in the parser functions.
    ILLEGAL_BASIC_STR_CHARS = ASCII_CTRL - frozenset("\t")
    ILLEGAL_MULTILINE_BASIC_STR_CHARS = ASCII_CTRL - frozenset("\t\n")

    ILLEGAL_LITERAL_STR_CHARS = ILLEGAL_BASIC_STR_CHARS
    ILLEGAL_MULTILINE_LITERAL_STR_CHARS = ILLEGAL_MULTILINE_BASIC_STR_CHARS

    ILLEGAL_COMMENT_CHARS = ILLEGAL_BASIC_STR_CHARS

    TOML_WS = frozenset(" \t")
    TOML_WS_AND_NEWLINE = TOML_WS | frozenset("\n")
    BARE_KEY_CHARS = frozenset(string.ascii_letters + string.digits + "-_")
    KEY_INITIAL_CHARS = BARE_KEY_CHARS | frozenset("\"'")
    HEXDIGIT_CHARS = frozenset(string.hexdigits)

    BASIC_STR_ESCAPE_REPLACEMENTS = MappingProxyType(
        {
            "\\b": "\u0008",  # backspace
            "\\t": "\u0009",  # tab
            "\\n": "\u000A",  # linefeed
            "\\f": "\u000C",  # form feed
            "\\r": "\u000D",  # carriage return
            '\\"': "\u0022",  # quote
            "\\\\": "\u005C",  # backslash
        }
    )


    class TOMLDecodeError(ValueError):
        """An error raised if a document is not valid TOML."""


    def loads(s: str, /, *, parse_float: ParseFloat = float) -> dict[str, Any]:  # noqa: C901
        """Parse TOML from a string."""

        # The spec allows converting "\r\n" to "\n", even in string
        # literals. Let's do so to simplify parsing.
        src = s.replace("\r\n", "\n")
        pos = 0
        out = Output(NestedDict(), Flags())
        header: Key = ()
        parse_float = make_safe_parse_float(parse_float)

        # Parse one statement at a time
        # (typically means one line in TOML source)
        while True:
            # 1. Skip line leading whitespace
            pos = skip_chars(src, pos, TOML_WS)

            # 2. Parse rules. Expect one of the following:
            #    - end of file
            #    - end of line
            #    - comment
            #    - key/value pair
            #    - append dict to list (and move to its namespace)
            #    - create dict (and move to its namespace)
            # Skip trailing whitespace when applicable.
            try:
                char = src[pos]
            except IndexError:
                break
            if char == "\n":
                pos += 1
                continue
            if char in KEY_INITIAL_CHARS:
                pos = key_value_rule(src, pos, out, header, parse_float)
                pos = skip_chars(src, pos, TOML_WS)
            elif char == "[":
                try:
                    second_char: str | None = src[pos + 1]
                except IndexError:
                    second_char = None
                out.flags.finalize_pending()
                if second_char == "[":
                    pos, header = create_list_rule(src, pos, out)
                else:
                    pos, header = create_dict_rule(src, pos, out)
                pos = skip_chars(src, pos, TOML_WS)
            elif char != "#":
                raise suffixed_err(src, pos, "Invalid statement")

            # 3. Skip comment
            pos = skip_comment(src, pos)

            # 4. Expect end of line or end of file
            try:
                char = src[pos]
            except IndexError:
                break
            if char != "\n":
                raise suffixed_err(
                    src, pos, "Expected newline or end of document after a statement"
                )
            pos += 1

        return out.data.dict


    class Flags:
        """Flags that map to parsed keys/namespaces."""

        # Marks an immutable namespace (inline array or inline table).
        FROZEN = 0
        # Marks a nest that has been explicitly created and can no longer
        # be opened using the "[table]" syntax.
        EXPLICIT_NEST = 1

        def __init__(self) -> None:
            self._flags: dict[str, dict] = {}
            self._pending_flags: set[tuple[Key, int]] = set()

        def add_pending(self, key: Key, flag: int) -> None:
            self._pending_flags.add((key, flag))

        def finalize_pending(self) -> None:
            for key, flag in self._pending_flags:
                self.set(key, flag, recursive=False)
            self._pending_flags.clear()

        def unset_all(self, key: Key) -> None:
            cont = self._flags
            for k in key[:-1]:
                if k not in cont:
                    return
                cont = cont[k]["nested"]
            cont.pop(key[-1], None)

        def set(self, key: Key, flag: int, *, recursive: bool) -> None:  # noqa: A003
            cont = self._flags
            key_parent, key_stem = key[:-1], key[-1]
            for k in key_parent:
                if k not in cont:
                    cont[k] = {"flags": set(), "recursive_flags": set(), "nested": {}}
                cont = cont[k]["nested"]
            if key_stem not in cont:
                cont[key_stem] = {"flags": set(), "recursive_flags": set(), "nested": {}}
            cont[key_stem]["recursive_flags" if recursive else "flags"].add(flag)

        def is_(self, key: Key, flag: int) -> bool:
            if not key:
                return False  # document root has no flags
            cont = self._flags
            for k in key[:-1]:
                if k not in cont:
                    return False
                inner_cont = cont[k]
                if flag in inner_cont["recursive_flags"]:
                    return True
                cont = inner_cont["nested"]
            key_stem = key[-1]
            if key_stem in cont:
                cont = cont[key_stem]
                return flag in cont["flags"] or flag in cont["recursive_flags"]
            return False


    class NestedDict:
        def __init__(self) -> None:
            # The parsed content of the TOML document
            self.dict: dict[str, Any] = {}

        def get_or_create_nest(
            self,
            key: Key,
            *,
            access_lists: bool = True,
        ) -> dict:
            cont: Any = self.dict
            for k in key:
                if k not in cont:
                    cont[k] = {}
                cont = cont[k]
                if access_lists and isinstance(cont, list):
                    cont = cont[-1]
                if not isinstance(cont, dict):
                    raise KeyError("There is no nest behind this key")
            return cont

        def append_nest_to_list(self, key: Key) -> None:
            cont = self.get_or_create_nest(key[:-1])
            last_key = key[-1]
            if last_key in cont:
                list_ = cont[last_key]
                if not isinstance(list_, list):
                    raise KeyError("An object other than list found behind this key")
                list_.append({})
            else:
                cont[last_key] = [{}]


    class Output(NamedTuple):
        data: NestedDict
        flags: Flags


    def skip_chars(src: str, pos: Pos, chars: Iterable[str]) -> Pos:
        try:
            while src[pos] in chars:
                pos += 1
        except IndexError:
            pass
        return pos


    def skip_until(
        src: str,
        pos: Pos,
        expect: str,
        *,
        error_on: frozenset[str],
        error_on_eof: bool,
    ) -> Pos:
        try:
            new_pos = src.index(expect, pos)
        except ValueError:
            new_pos = len(src)
            if error_on_eof:
                raise suffixed_err(src, new_pos, f"Expected {expect!r}") from None

        if not error_on.isdisjoint(src[pos:new_pos]):
            while src[pos] not in error_on:
                pos += 1
            raise suffixed_err(src, pos, f"Found invalid character {src[pos]!r}")
        return new_pos


    def skip_comment(src: str, pos: Pos) -> Pos:
        try:
            char: str | None = src[pos]
        except IndexError:
            char = None
        if char == "#":
            return skip_until(
                src, pos + 1, "\n", error_on=ILLEGAL_COMMENT_CHARS, error_on_eof=False
            )
        return pos


    def skip_comments_and_ws(src: str, pos: Pos) -> Pos:
        while True:
            pos_before_skip = pos
            pos = skip_chars(src, pos, TOML_WS_AND_NEWLINE)
            pos = skip_comment(src, pos)
            if pos == pos_before_skip:
                return pos


    def create_dict_rule(src: str, pos: Pos, out: Output) -> tuple[Pos, Key]:
        pos += 1  # Skip "["
        pos = skip_chars(src, pos, TOML_WS)
        pos, key = parse_key(src, pos)

        if out.flags.is_(key, Flags.EXPLICIT_NEST) or out.flags.is_(key, Flags.FROZEN):
            raise suffixed_err(src, pos, f"Cannot declare {key} twice")
        out.flags.set(key, Flags.EXPLICIT_NEST, recursive=False)
        try:
            out.data.get_or_create_nest(key)
        except KeyError:
            raise suffixed_err(src, pos, "Cannot overwrite a value") from None

        if not src.startswith("]", pos):
            raise suffixed_err(src, pos, "Expected ']' at the end of a table declaration")
        return pos + 1, key


    def create_list_rule(src: str, pos: Pos, out: Output) -> tuple[Pos, Key]:
        pos += 2  # Skip "[["
        pos = skip_chars(src, pos, TOML_WS)
        pos, key = parse_key(src, pos)

        if out.flags.is_(key, Flags.FROZEN):
            raise suffixed_err(src, pos, f"Cannot mutate immutable namespace {key}")
        # Free the namespace now that it points to another empty list item...
        out.flags.unset_all(key)
        # ...but this key precisely is still prohibited from table declaration
        out.flags.set(key, Flags.EXPLICIT_NEST, recursive=False)
        try:
            out.data.append_nest_to_list(key)
        except KeyError:
            raise suffixed_err(src, pos, "Cannot overwrite a value") from None

        if not src.startswith("]]", pos):
            raise suffixed_err(src, pos, "Expected ']]' at the end of an array declaration")
        return pos + 2, key


    def key_value_rule(
        src: str, pos: Pos, out: Output, header: Key, parse_float: ParseFloat
    ) -> Pos:
        pos, key, value = parse_key_value_pair(src, pos, parse_float)
        key_parent, key_stem = key[:-1], key[-1]
        abs_key_parent = header + key_parent

        relative_path_cont_keys = (header + key[:i] for i in range(1, len(key)))
        for cont_key in relative_path_cont_keys:
            # Check that dotted key syntax does not redefine an existing table
            if out.flags.is_(cont_key, Flags.EXPLICIT_NEST):
                raise suffixed_err(src, pos, f"Cannot redefine namespace {cont_key}")
            # Containers in the relative path can't be opened with the table syntax or
            # dotted key/value syntax in following table sections.
            out.flags.add_pending(cont_key, Flags.EXPLICIT_NEST)

        if out.flags.is_(abs_key_parent, Flags.FROZEN):
            raise suffixed_err(
                src, pos, f"Cannot mutate immutable namespace {abs_key_parent}"
            )

        try:
            nest = out.data.get_or_create_nest(abs_key_parent)
        except KeyError:
            raise suffixed_err(src, pos, "Cannot overwrite a value") from None
        if key_stem in nest:
            raise suffixed_err(src, pos, "Cannot overwrite a value")
        # Mark inline table and array namespaces recursively immutable
        if isinstance(value, (dict, list)):
            out.flags.set(header + key, Flags.FROZEN, recursive=True)
        nest[key_stem] = value
        return pos


    def parse_key_value_pair(
        src: str, pos: Pos, parse_float: ParseFloat
    ) -> tuple[Pos, Key, Any]:
        pos, key = parse_key(src, pos)
        try:
            char: str | None = src[pos]
        except IndexError:
            char = None
        if char != "=":
            raise suffixed_err(src, pos, "Expected '=' after a key in a key/value pair")
        pos += 1
        pos = skip_chars(src, pos, TOML_WS)
        pos, value = parse_value(src, pos, parse_float)
        return pos, key, value


    def parse_key(src: str, pos: Pos) -> tuple[Pos, Key]:
        pos, key_part = parse_key_part(src, pos)
        key: Key = (key_part,)
        pos = skip_chars(src, pos, TOML_WS)
        while True:
            try:
                char: str | None = src[pos]
            except IndexError:
                char = None
            if char != ".":
                return pos, key
            pos += 1
            pos = skip_chars(src, pos, TOML_WS)
            pos, key_part = parse_key_part(src, pos)
            key += (key_part,)
            pos = skip_chars(src, pos, TOML_WS)


    def parse_key_part(src: str, pos: Pos) -> tuple[Pos, str]:
        try:
            char: str | None = src[pos]
        except IndexError:
            char = None
        if char in BARE_KEY_CHARS:
            start_pos = pos
            pos = skip_chars(src, pos, BARE_KEY_CHARS)
            return pos, src[start_pos:pos]
        if char == "'":
            return parse_literal_str(src, pos)
        if char == '"':
            return parse_one_line_basic_str(src, pos)
        raise suffixed_err(src, pos, "Invalid initial character for a key part")


    def parse_one_line_basic_str(src: str, pos: Pos) -> tuple[Pos, str]:
        pos += 1
        return parse_basic_str(src, pos, multiline=False)


    def parse_array(src: str, pos: Pos, parse_float: ParseFloat) -> tuple[Pos, list]:
        pos += 1
        array: list = []

        pos = skip_comments_and_ws(src, pos)
        if src.startswith("]", pos):
            return pos + 1, array
        while True:
            pos, val = parse_value(src, pos, parse_float)
            array.append(val)
            pos = skip_comments_and_ws(src, pos)

            c = src[pos : pos + 1]
            if c == "]":
                return pos + 1, array
            if c != ",":
                raise suffixed_err(src, pos, "Unclosed array")
            pos += 1

            pos = skip_comments_and_ws(src, pos)
            if src.startswith("]", pos):
                return pos + 1, array


    def parse_inline_table(src: str, pos: Pos, parse_float: ParseFloat) -> tuple[Pos, dict]:
        pos += 1
        nested_dict = NestedDict()
        flags = Flags()

        pos = skip_comments_and_ws(src, pos)
        if src.startswith("}", pos):
            return pos + 1, nested_dict.dict
        while True:
            pos, key, value = parse_key_value_pair(src, pos, parse_float)
            key_parent, key_stem = key[:-1], key[-1]
            if flags.is_(key, Flags.FROZEN):
                raise suffixed_err(src, pos, f"Cannot mutate immutable namespace {key}")
            try:
                nest = nested_dict.get_or_create_nest(key_parent, access_lists=False)
            except KeyError:
                raise suffixed_err(src, pos, "Cannot overwrite a value") from None
            if key_stem in nest:
                raise suffixed_err(src, pos, f"Duplicate inline table key {key_stem!r}")
            nest[key_stem] = value
            pos = skip_comments_and_ws(src, pos)
            c = src[pos : pos + 1]
            if c == "}":
                return pos + 1, nested_dict.dict
            if c != ",":
                raise suffixed_err(src, pos, "Unclosed inline table")
            if isinstance(value, (dict, list)):
                flags.set(key, Flags.FROZEN, recursive=True)
            pos = skip_comments_and_ws(src, pos + 1)
            if src.startswith("}", pos):
                return pos + 1, nested_dict.dict


    def parse_basic_str_escape(
        src: str, pos: Pos, *, multiline: bool = False
    ) -> tuple[Pos, str]:
        escape_id = src[pos : pos + 2]
        pos += 2
        if multiline and escape_id in {"\\ ", "\\\t", "\\\n"}:
            # Skip whitespace until next non-whitespace character or end of
            # the doc. Error if non-whitespace is found before newline.
            if escape_id != "\\\n":
                pos = skip_chars(src, pos, TOML_WS)
                try:
                    char = src[pos]
                except IndexError:
                    return pos, ""
                if char != "\n":
                    raise suffixed_err(src, pos, "Unescaped '\\' in a string")
                pos += 1
            pos = skip_chars(src, pos, TOML_WS_AND_NEWLINE)
            return pos, ""
        if escape_id == "\\u":
            return parse_hex_char(src, pos, 4)
        if escape_id == "\\U":
            return parse_hex_char(src, pos, 8)
        try:
            return pos, BASIC_STR_ESCAPE_REPLACEMENTS[escape_id]
        except KeyError:
            raise suffixed_err(src, pos, "Unescaped '\\' in a string") from None


    def parse_basic_str_escape_multiline(src: str, pos: Pos) -> tuple[Pos, str]:
        return parse_basic_str_escape(src, pos, multiline=True)


    def parse_hex_char(src: str, pos: Pos, hex_len: int) -> tuple[Pos, str]:
        hex_str = src[pos : pos + hex_len]
        if len(hex_str) != hex_len or not HEXDIGIT_CHARS.issuperset(hex_str):
            raise suffixed_err(src, pos, "Invalid hex value")
        pos += hex_len
        hex_int = int(hex_str, 16)
        if not is_unicode_scalar_value(hex_int):
            raise suffixed_err(src, pos, "Escaped character is not a Unicode scalar value")
        return pos, chr(hex_int)


    def parse_literal_str(src: str, pos: Pos) -> tuple[Pos, str]:
        pos += 1  # Skip starting apostrophe
        start_pos = pos
        pos = skip_until(
            src, pos, "'", error_on=ILLEGAL_LITERAL_STR_CHARS, error_on_eof=True
        )
        return pos + 1, src[start_pos:pos]  # Skip ending apostrophe


    def parse_multiline_str(src: str, pos: Pos, *, literal: bool) -> tuple[Pos, str]:
        pos += 3
        if src.startswith("\n", pos):
            pos += 1

        if literal:
            delim = "'"
            end_pos = skip_until(
                src,
                pos,
                "'''",
                error_on=ILLEGAL_MULTILINE_LITERAL_STR_CHARS,
                error_on_eof=True,
            )
            result = src[pos:end_pos]
            pos = end_pos + 3
        else:
            delim = '"'
            pos, result = parse_basic_str(src, pos, multiline=True)

        # Add at maximum two extra apostrophes/quotes if the end sequence
        # is 4 or 5 chars long instead of just 3.
        if not src.startswith(delim, pos):
            return pos, result
        pos += 1
        if not src.startswith(delim, pos):
            return pos, result + delim
        pos += 1
        return pos, result + (delim * 2)


    def parse_basic_str(src: str, pos: Pos, *, multiline: bool) -> tuple[Pos, str]:
        if multiline:
            error_on = ILLEGAL_MULTILINE_BASIC_STR_CHARS
            parse_escapes = parse_basic_str_escape_multiline
        else:
            error_on = ILLEGAL_BASIC_STR_CHARS
            parse_escapes = parse_basic_str_escape
        result = ""
        start_pos = pos
        while True:
            try:
                char = src[pos]
            except IndexError:
                raise suffixed_err(src, pos, "Unterminated string") from None
            if char == '"':
                if not multiline:
                    return pos + 1, result + src[start_pos:pos]
                if src.startswith('"""', pos):
                    return pos + 3, result + src[start_pos:pos]
                pos += 1
                continue
            if char == "\\":
                result += src[start_pos:pos]
                pos, parsed_escape = parse_escapes(src, pos)
                result += parsed_escape
                start_pos = pos
                continue
            if char in error_on:
                raise suffixed_err(src, pos, f"Illegal character {char!r}")
            pos += 1


    def parse_value(  # noqa: C901
        src: str, pos: Pos, parse_float: ParseFloat
    ) -> tuple[Pos, Any]:
        try:
            char: str | None = src[pos]
        except IndexError:
            char = None

        # IMPORTANT: order conditions based on speed of checking and likelihood

        # Basic strings
        if char == '"':
            if src.startswith('"""', pos):
                return parse_multiline_str(src, pos, literal=False)
            return parse_one_line_basic_str(src, pos)

        # Literal strings
        if char == "'":
            if src.startswith("'''", pos):
                return parse_multiline_str(src, pos, literal=True)
            return parse_literal_str(src, pos)

        # Booleans
        if char == "t":
            if src.startswith("true", pos):
                return pos + 4, True
        if char == "f":
            if src.startswith("false", pos):
                return pos + 5, False

        # Arrays
        if char == "[":
            return parse_array(src, pos, parse_float)

        # Inline tables
        if char == "{":
            return parse_inline_table(src, pos, parse_float)

        # Dates and times
        datetime_match = RE_DATETIME.match(src, pos)
        if datetime_match:
            try:
                datetime_obj = match_to_datetime(datetime_match)
            except ValueError as e:
                raise suffixed_err(src, pos, "Invalid date or datetime") from e
            return datetime_match.end(), datetime_obj
        localtime_match = RE_LOCALTIME.match(src, pos)
        if localtime_match:
            return localtime_match.end(), match_to_localtime(localtime_match)

        # Integers and "normal" floats.
        # The regex will greedily match any type starting with a decimal
        # char, so needs to be located after handling of dates and times.
        number_match = RE_NUMBER.match(src, pos)
        if number_match:
            return number_match.end(), match_to_number(number_match, parse_float)

        # Special floats
        first_three = src[pos : pos + 3]
        if first_three in {"inf", "nan"}:
            return pos + 3, parse_float(first_three)
        first_four = src[pos : pos + 4]
        if first_four in {"-inf", "+inf", "-nan", "+nan"}:
            return pos + 4, parse_float(first_four)

        raise suffixed_err(src, pos, "Invalid value")


    def suffixed_err(src: str, pos: Pos, msg: str) -> TOMLDecodeError:
        """Return a `TOMLDecodeError` where error message is suffixed with
        coordinates in source."""

        def coord_repr(src: str, pos: Pos) -> str:
            line = src.count("\n", 0, pos) + 1
            if line == 1:
                column = pos + 1
            else:
                column = pos - src.rindex("\n", 0, pos)
            return f"line {line}, column {column}"

        return TOMLDecodeError(f"{msg} (at {coord_repr(src, pos)})")


    def is_unicode_scalar_value(codepoint: int) -> bool:
        return (0 <= codepoint <= 55295) or (57344 <= codepoint <= 1114111)


    def make_safe_parse_float(parse_float: ParseFloat) -> ParseFloat:
        """A decorator to make `parse_float` safe.

        `parse_float` must not return dicts or lists, because these types
        would be mixed with parsed TOML tables and arrays, thus confusing
        the parser. The returned decorated callable raises `ValueError`
        instead of returning illegal types.
        """
        # The default `float` callable never returns illegal types. Optimize it.
        if parse_float is float:  # type: ignore[comparison-overlap]
            return float

        def safe_parse_float(float_str: str) -> Any:
            float_value = parse_float(float_str)
            if isinstance(float_value, (dict, list)):
                raise ValueError("parse_float must not return dicts or lists")
            return float_value

        return safe_parse_float

    return loads


if __name__ == "__main__":
    raise SystemExit(main())
