#!/usr/bin/env python3
"""Cross-platform installer for agy-codex-worker (Antigravity plugin, MCP server, and skills).

Installs by default:
1. The standalone `codex-worker` Antigravity skill into `$ANTIGRAVITY_SKILLS_DIR/codex-worker`.
2. The `agy-codex-worker` plugin into `$ANTIGRAVITY_PLUGINS_DIR/agy-codex-worker`
   (including `mcp_server.py`, `codex_run.py`, `handoff_schema.json`, `app.html`,
   `skills/codex-worker-mcp`, and `skills/codex-orchestrator`).
3. The lightweight `worker.config.toml` into `$CODEX_HOME/worker.config.toml` (unless present).
4. Runs `codex_run.py doctor` at the end unless `--skip-doctor` is passed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import runpy
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from codecs import BOM_UTF8
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterator

PLUGIN_NAME = "agy-codex-worker"
LEGACY_PLUGIN_NAME = "codex-in-anti"
MCP_SERVER_NAME = f"{PLUGIN_NAME}_codex_worker"
OWN_REPOS = {"laymanbrian/agy-codex-worker", "laymanbrian/codex-worker"}

_LEGACY_MCP_HEADER = re.compile(r"\[\s*mcp_servers\s*\.\s*(computer-use|node_repl)\s*\]")
_TOML_QUOTED_TEXT = re.compile(
    r'(?P<multiline>"""(?:\\[\s\S]|"(?!"")|[^"\\])*"{3,5}|'
    r"'''(?:'(?!'')|[^'])*'{3,5})"
    r"""|"(?:\\[^\r\n]|[^"\\\r\n])*"|'[^'\r\n]*'|#[^\r\n]*"""
)


@lru_cache(maxsize=1)
def _worker_helpers() -> dict[str, Any]:
    script = Path(__file__).resolve().parent / "plugin" / PLUGIN_NAME / "server" / "codex_run.py"
    return runpy.run_path(str(script))


def _worker_toml_parser() -> Callable[[bytes], dict[str, Any]]:
    return _worker_helpers()["parse_toml"]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Install the agy-codex-worker MCP App, standalone skill, and Codex worker profile."
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing ~/.codex/worker.config.toml if present.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--skill-only",
        action="store_true",
        help="Install only the standalone CLI skill (skip the MCP App plugin).",
    )
    mode_group.add_argument(
        "--plugin-only",
        action="store_true",
        help="Install only the Antigravity MCP App plugin (skip the standalone CLI skill).",
    )
    parser.add_argument(
        "--skills-dir",
        default=None,
        help="Override target Antigravity skills directory (default: ~/.gemini/config/skills).",
    )
    parser.add_argument(
        "--plugins-dir",
        default=None,
        help="Override target Antigravity plugins directory (default: ~/.gemini/config/plugins).",
    )
    parser.add_argument("--data-dir", help="Override the MCP runtime data directory checked before reload.")
    parser.add_argument(
        "--codex-home",
        default=None,
        help="Override target Codex home directory (default: ~/.codex).",
    )
    parser.add_argument(
        "--skip-doctor",
        action="store_true",
        help="Skip running `codex_run.py doctor` after installation.",
    )
    parser.add_argument(
        "--skip-reload",
        action="store_true",
        help="Skip notifying a running Antigravity Language Server to refresh the MCP server.",
    )
    parser.add_argument(
        "--force-reload",
        action="store_true",
        help="Refresh the MCP server even if a worker is active. Does not override --skip-reload.",
    )
    return parser.parse_args()


def make_executable(path: Path) -> None:
    if os.name != "nt" and path.is_file():
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _configure_utf8_stdio() -> None:
    """Force UTF-8 on stdio streams (prevents CP936/GBK garbling on Windows)."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def detect_codex_bin(fallback_bin: str | None = None) -> str | None:
    """Locate the `codex` executable from CODEX_BIN, PATH, or standard install dirs."""
    pinned = os.environ.get("CODEX_BIN")
    if pinned and Path(pinned).expanduser().is_file():
        return str(Path(pinned).expanduser().absolute())

    candidates = [Path(fallback_bin).expanduser()] if fallback_bin else []
    names = ("codex.exe", "codex.cmd", "codex") if os.name == "nt" else ("codex",)
    for name in names:
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))

    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        localappdata = os.environ.get("LOCALAPPDATA")
        userprofile = os.environ.get("USERPROFILE")
        if appdata:
            candidates.extend([Path(appdata) / "npm" / "codex.cmd", Path(appdata) / "npm" / "codex.exe"])
        if localappdata:
            candidates.append(Path(localappdata) / "Programs" / "codex" / "codex.exe")
        if userprofile:
            candidates.extend(
                [
                    Path(userprofile) / "scoop" / "shims" / "codex.cmd",
                    Path(userprofile) / "scoop" / "shims" / "codex.exe",
                ]
            )
        candidates.extend([Path.home() / ".local" / "bin" / "codex.exe", Path.home() / ".local" / "bin" / "codex.cmd"])
        candidates.sort(key=lambda path: path.suffix.lower() != ".exe")
    else:
        candidates.extend((
            Path("/opt/homebrew/bin/codex"),
            Path("/usr/local/bin/codex"),
            Path.home() / ".local" / "bin" / "codex",
        ))
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate.absolute())
    return None


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _mcp_servers(path: Path) -> list[dict[str, Any]]:
    servers = _read_json_object(path).get("mcpServers")
    if not isinstance(servers, dict):
        return []
    return [servers[name] for name in ("codex_worker", MCP_SERVER_NAME, f"{LEGACY_PLUGIN_NAME}_codex_worker")
            if isinstance(servers.get(name), dict)]


def _load_existing_mcp_env(mcp_config_path: Path) -> dict[str, str]:
    """Read existing codex_worker env from installed mcp_config.json to preserve user pins."""
    for server in _mcp_servers(mcp_config_path):
        if isinstance(env := server.get("env"), dict):
            return {k: str(v) for k, v in env.items() if v is not None}
    return {}


def _installed_mcp_command(plugin_dir: Path) -> str | None:
    for name in ("mcp_config.json", "mcp.json", "plugin.json"):
        for server in _mcp_servers(plugin_dir / name):
            if isinstance(command := server.get("command"), str) and command.strip():
                pin = Path(command).expanduser()
                if pin.is_absolute() and pin.is_file():
                    return str(pin)
    return None


def _configured_data_arg(plugin_dir: Path) -> str | None:
    """Read the installed server's data-dir argument, preferring a custom value over the template."""
    default_arg = None
    for name in ("mcp_config.json", "mcp.json", "plugin.json"):
        for server in _mcp_servers(plugin_dir / name):
            args = server.get("args")
            if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                continue
            for index in range(len(args) - 1, -1, -1):
                arg = args[index]
                if arg.startswith("--data-dir="):
                    value = arg.partition("=")[2]
                elif arg == "--data-dir" and index + 1 < len(args):
                    value = args[index + 1]
                else:
                    continue
                if value and not value.startswith("--"):
                    if value != "${PLUGIN_DATA}":
                        return value
                    default_arg = value
                    break
    return default_arg


def _configured_data_env(plugin_dir: Path) -> str | None:
    return _load_existing_mcp_env(plugin_dir / "mcp_config.json").get("CODEX_WORKER_DATA_DIR") or None


def _configured_data_dir(plugin_dir: Path) -> str | None:
    # The server parses --data-dir before using the worker's environment default.
    return _configured_data_arg(plugin_dir) or _configured_data_env(plugin_dir)


def _runtime_data_dir(
    plugin_dir: Path, configured: str | None, override: str | None, *, host_default: bool = False,
) -> Path:
    helpers = _worker_helpers()
    default = helpers["get_default_plugin_data_dir"](plugin_dir.name)
    shared = helpers["get_shared_runs_dir"]().parent
    plugin_data = default if host_default else Path(
        os.environ.get("PLUGIN_DATA") or os.environ.get("CODEX_WORKER_DATA_DIR") or default,
    ).expanduser()
    value = override or configured
    if value is None:
        return (default if host_default else shared).resolve()
    expanded = value.replace("${PLUGIN_DATA}", str(plugin_data)).replace("${PLUGIN_ROOT}", str(plugin_dir.resolve()))
    return Path(expanded).expanduser().resolve()


def _configured_runtime_dirs(plugin_dir: Path) -> set[Path]:
    return {
        _runtime_data_dir(plugin_dir, value, None, host_default=host)
        for value in (_configured_data_arg(plugin_dir), _configured_data_env(plugin_dir)) if value
        for host in (False, True)
    }


def build_mcp_config(
    template_cfg: dict,
    codex_bin: str | None,
    *,
    existing_env: dict[str, str] | None = None,
    existing_command: str | None = None,
    codex_home: Path | None = None,
    node_exe: str | None = None,
) -> dict:
    """Populate MCP server command and environment for non-login Antigravity launches."""
    cfg = json.loads(json.dumps(template_cfg))
    server_cfg = cfg.get("mcpServers", {}).get("codex_worker")
    if not isinstance(server_cfg, dict):
        return cfg

    # Preserve a usable interpreter pin, or use the Python running this installer.
    server_cfg["command"] = existing_command or sys.executable or ("python" if os.name == "nt" else "python3")

    env_block = {**(server_cfg.get("env") or {}), **(existing_env or {})}
    # Force UTF-8 across all platforms (crucial on Windows CP936/GBK default code pages).
    env_block["PYTHONUTF8"] = "1"
    env_block["PYTHONIOENCODING"] = "utf-8"
    if codex_home is not None:
        env_block["CODEX_HOME"] = str(codex_home)
    elif existing_env and existing_env.get("CODEX_HOME"):
        env_block["CODEX_HOME"] = existing_env["CODEX_HOME"]

    effective_codex_bin = codex_bin
    if not effective_codex_bin and existing_env:
        prev_bin = existing_env.get("CODEX_BIN")
        if prev_bin and Path(prev_bin).is_file():
            effective_codex_bin = prev_bin

    if os.name == "nt":
        if effective_codex_bin:
            env_block["CODEX_BIN"] = effective_codex_bin
        installed_node = node_exe or (existing_env or {}).get("CODEX_WORKER_NODE_EXE")
        if installed_node:
            env_block["CODEX_WORKER_NODE_EXE"] = installed_node
    else:
        interpreter = Path(server_cfg["command"])
        py_bin_dir = str(interpreter.resolve().parent) if interpreter.is_absolute() else None
        codex_bin_dir = str(Path(effective_codex_bin).parent) if effective_codex_bin else None
        std_dirs = {"/usr/bin", "/bin", "/usr/sbin", "/sbin"}

        needs_path = bool(
            (codex_bin_dir and codex_bin_dir not in std_dirs)
            or (py_bin_dir and py_bin_dir not in std_dirs)
        )
        if effective_codex_bin and (needs_path or env_block.get("CODEX_BIN")):
            env_block["CODEX_BIN"] = effective_codex_bin
        if needs_path and not env_block.get("PATH"):
            path_entries: list[str] = []
            for p in (
                codex_bin_dir,
                py_bin_dir,
                str(Path.home() / ".local" / "bin"),
                "/usr/local/sbin",
                "/usr/local/bin",
                "/usr/sbin",
                "/usr/bin",
                "/sbin",
                "/bin",
            ):
                if p and p not in path_entries:
                    path_entries.append(p)
            env_block["PATH"] = os.pathsep.join(path_entries)

    server_cfg["env"] = env_block
    return cfg


def _parse_github_repo_slug(remote_url: str | None) -> str | None:
    if not isinstance(remote_url, str) or not remote_url:
        return None
    text = remote_url.strip()
    m = re.search(r"github\.com[:/]([A-Za-z0-9._-]+/[A-Za-z0-9._-]+?)(?:\.git)?/?$", text)
    return m.group(1) if m else None


def _is_our_legacy_plugin(plugin_dir: Path) -> bool:
    if not plugin_dir.is_dir() or plugin_dir.resolve() != plugin_dir:
        return False
    if _read_json_object(plugin_dir / "plugin.json").get("name") != LEGACY_PLUGIN_NAME:
        return False
    meta = _read_json_object(plugin_dir / "install_meta.json")
    repo = meta.get("repo") or _parse_github_repo_slug(meta.get("remote_url"))
    known_repo = isinstance(repo, str) and repo.strip().casefold() in OWN_REPOS
    if repo and not known_repo:
        return False
    server_dir = plugin_dir / "server"
    expected = server_dir / "mcp_server.py"
    if not expected.is_file() or expected.resolve() != expected:
        return False
    config = _read_json_object(plugin_dir / "mcp_config.json").get("mcpServers")
    server = config.get("codex_worker") if isinstance(config, dict) else None
    args = server.get("args") if isinstance(server, dict) else None
    if not isinstance(args, list) or not args or not isinstance(args[0], str):
        return False
    try:
        script = Path(args[0].replace("${PLUGIN_ROOT}", str(plugin_dir))).expanduser()
        matches_script = (plugin_dir / script).resolve() == expected
    except (OSError, ValueError, RuntimeError):
        return False
    if not matches_script:
        return False
    return known_repo or any(
        path.is_file() and path.resolve() == path
        for path in (server_dir / "codex_run.py", server_dir / "handoff_schema.json")
    )


class CutoverDeferred(RuntimeError):
    pass


def _check_cutover_runs(data_dirs: set[Path]) -> None:
    find_active_runs = _worker_helpers()["find_active_runs"]
    blockers = []
    for data_dir in sorted(data_dirs):
        try:
            active = find_active_runs(data_dir)
        except OSError as exc:
            blockers.append(f"{data_dir}: could not check run state ({exc})")
            continue
        if active:
            blockers.append(f"{data_dir}: {', '.join(active)}")
    if blockers:
        raise CutoverDeferred(
            "Legacy plugin migration deferred; active or unresolved runs in "
            f"{'; '.join(blockers)}. Retry once the runs finish or their state is resolved."
        )


def _relocate_paths(value: Any, source: Path, target: Path) -> Any:
    if isinstance(value, dict):
        return {key: _relocate_paths(item, source, target) for key, item in value.items()}
    if isinstance(value, list):
        return [_relocate_paths(item, source, target) for item in value]
    if isinstance(value, str) and "\0" not in value and os.path.isabs(value):
        relative = Path(os.path.normpath(value))
        if relative.is_relative_to(source):
            return str(target / relative.relative_to(source))
    return value


@dataclass
class StagedLegacyData:
    target: Path
    files: Path
    ledger_stamps: dict[Path, list[int] | None]


def _stage_legacy_data(
    source: Path, target: Path, staging: ExitStack, *, published_at: Path | None = None,
    mark_migrated: bool = False, temp_parent: Path | None = None,
) -> StagedLegacyData | None:
    """Prepare migration files without changing either data root."""
    if not source.is_dir() or source == target:
        return None
    helpers = _worker_helpers()
    source_runs, runs = source / "runs", target / "runs"
    if source_runs.resolve() != source_runs or runs.resolve() != runs:
        raise ValueError(f"Cannot migrate a linked runs directory: {source} -> {target}")
    if temp_parent is None:
        temp_parent = next(parent for parent in target.parents if parent.is_dir())
    temp = Path(staging.enter_context(tempfile.TemporaryDirectory(prefix=".agy-data-", dir=temp_parent)))
    incoming = temp / "incoming"
    incoming.mkdir()
    ledger = helpers["USAGE_LEDGER_FILENAME"]
    ledger_stamps = {
        root / name: helpers["_fingerprint"](root / name)
        for root in (source, target) for name in (ledger, ".usage_ledger.generation")
    }
    if source_runs.is_dir():
        staged_runs = incoming / "runs"
        staged_runs.mkdir()
        for run in sorted(source_runs.iterdir()):
            dest = runs / run.name
            if dest.exists() or dest.is_symlink() or not run.is_dir():
                continue
            if run.resolve() != run:
                raise ValueError(f"Cannot migrate linked run directory: {run}")
            staged = staged_runs / run.name
            shutil.copytree(run, staged, symlinks=True, ignore=shutil.ignore_patterns("*.lock"))
            for name in ("state.json", "summary.json"):
                path = staged / name
                if path.is_symlink():
                    raise ValueError(f"Cannot migrate linked run state: {run / name}")
                if path.is_file():
                    helpers["atomic_write_json"](
                        path, _relocate_paths(json.loads(path.read_bytes()), source, published_at or target), indent=None,
                    )

    if (source / ledger).is_file():
        for name in (ledger, ".usage_ledger.append"):
            if (target / name).is_file():
                shutil.copy2(target / name, incoming / name)
        helpers["merge_legacy_usage_ledger"](source, incoming)
    marker = helpers["LEGACY_MIGRATION_MARKER"]
    derived = {ledger, helpers["USAGE_SNAPSHOT_FILENAME"], ".usage_ledger.append", ".usage_ledger.generation", marker}
    for entry in sorted(source.iterdir()):
        dest = target / entry.name
        if (entry.name not in derived and entry.suffix != ".lock" and not entry.is_symlink()
                and entry.is_file() and not dest.exists() and not dest.is_symlink()):
            shutil.copy2(entry, incoming / entry.name)
    if mark_migrated:
        helpers["atomic_write_json"](incoming / marker, {"source": str(source)})
    return StagedLegacyData(target, incoming, ledger_stamps)


def _lock_staged_data(changes: list[StagedLegacyData], stack: ExitStack, private_root: Path) -> None:
    helpers = _worker_helpers()
    for data in sorted(changes, key=lambda change: change.target):
        # Existing servers coordinate through these locks. Do not create lock
        # files or directories before the active-run check.
        if not data.target.is_relative_to(private_root):
            for name in (".usage_snapshot.lock", ".usage_ledger.lock"):
                if (data.target / name).is_file():
                    stack.enter_context(helpers["_usage_file_lock"](data.target, name))
        for path, stamp in data.ledger_stamps.items():
            if helpers["_fingerprint"](path) != stamp:
                raise CutoverDeferred(f"Usage history changed while staging migration ({path}); retry the install.")


@contextmanager
def _publish_legacy_data(data: StagedLegacyData) -> Iterator[None]:
    """Publish staged files and roll them back if any part of cutover fails."""
    helpers = _worker_helpers()
    target, incoming = data.target, data.files
    ledger = helpers["USAGE_LEDGER_FILENAME"]
    snapshot = helpers["USAGE_SNAPSHOT_FILENAME"]
    marker = helpers["LEGACY_MIGRATION_MARKER"]
    backup = incoming.with_name("backup")
    backup.mkdir()

    with ExitStack() as undo:
        def ensure_dir(path: Path) -> None:
            if not path.is_dir():
                ensure_dir(path.parent)
                path.mkdir()
                undo.callback(path.rmdir)

        def change_file(name: str, publish: Callable[[Path], Any]) -> None:
            dest = target / name
            if dest.exists() or dest.is_symlink():
                original = backup / name
                shutil.copy2(dest, original, follow_symlinks=False)
                undo.callback(original.replace, dest)
            else:
                undo.callback(dest.unlink, missing_ok=True)
            publish(dest)

        ensure_dir(target)
        staged_runs = incoming / "runs"
        if staged_runs.is_dir():
            runs = target / "runs"
            ensure_dir(runs)
            for staged in sorted(staged_runs.iterdir()):
                dest = runs / staged.name
                if not dest.exists() and not dest.is_symlink():
                    staged.rename(dest)
                    undo.callback(shutil.rmtree, dest)

        replacing = {ledger, ".usage_ledger.generation"}
        for staged in sorted(incoming.iterdir()):
            if staged.name in {"runs", ".usage_ledger.append", marker}:
                continue
            dest = target / staged.name
            if staged.name in replacing or not (dest.exists() or dest.is_symlink()):
                change_file(staged.name, staged.replace)
        if (incoming / ".usage_ledger.append").is_file():
            # Renames can change ctime, so witness the ledger in its final location.
            change_file(".usage_ledger.append", lambda _: helpers["_mark_ledger_append"](
                target, helpers["_file_fingerprint"]((target / ledger).stat()),
            ))
        if (target / snapshot).exists():
            change_file(snapshot, Path.unlink)
        if (incoming / marker).is_file():
            change_file(marker, (incoming / marker).replace)
        yield
        undo.pop_all()


@dataclass
class LegacyCutover:
    plugin: Path | None
    source_data: Path
    check_dirs: set[Path]
    configured_data_dir: str | None
    data_moves: dict[Path, Path]
    relocated_env: Path | None


def _plan_legacy_cutover(plugin_dir: Path, override: str | None) -> LegacyCutover | None:
    legacy = plugin_dir.with_name(LEGACY_PLUGIN_NAME)
    if legacy.exists() or legacy.is_symlink():
        if not _is_our_legacy_plugin(legacy):
            print(f"  -> Warning: Leaving unrelated or unrecognized plugin at {legacy}; its data was not migrated.")
            return None
    else:
        legacy = None

    helpers = _worker_helpers()
    default = helpers["get_default_plugin_data_dir"]
    source, target = default(LEGACY_PLUGIN_NAME).resolve(), default().resolve()
    marker = target / helpers["LEGACY_MIGRATION_MARKER"]
    if legacy is None and (source == target or not source.is_dir() or marker.is_file()):
        return None

    roots = {source, target}
    for value in (override, os.environ.get("CODEX_WORKER_DATA_DIR"), os.environ.get("PLUGIN_DATA")):
        if value:
            roots.add(_runtime_data_dir(plugin_dir, None, value))
    configured = _configured_data_dir(plugin_dir)
    roots.update(_configured_runtime_dirs(plugin_dir))
    moves = {source: target}
    relocated_env = None
    if legacy is not None:
        roots.update(_configured_runtime_dirs(legacy))

        def record_move(path: Path) -> tuple[Path, str]:
            if path.is_relative_to(source):
                relative = path.relative_to(source)
                destination = target / relative
                argument = "${PLUGIN_DATA}" if not relative.parts else f"${{PLUGIN_DATA}}/{relative.as_posix()}"
            elif path.is_relative_to(legacy):
                relative = path.relative_to(legacy)
                if not relative.parts:
                    raise ValueError(f"Move the custom run data outside the legacy plugin directory: {path}")
                destination = plugin_dir / relative
                argument = f"${{PLUGIN_ROOT}}/{relative.as_posix()}"
            else:
                return path, str(path)
            moves[path] = destination
            roots.add(destination.resolve())
            return destination, argument

        legacy_arg = _configured_data_dir(legacy)
        if legacy_arg and legacy_arg != "${PLUGIN_DATA}" and (
            not configured or configured == "${PLUGIN_DATA}" or configured == legacy_arg
        ):
            legacy_custom = _runtime_data_dir(legacy, legacy_arg, None, host_default=True)
            _, configured = record_move(legacy_custom)
        env_root = _configured_data_env(legacy)
        if env_root and not _configured_data_env(plugin_dir):
            env_path = _runtime_data_dir(legacy, env_root, None, host_default=True)
            destination, _ = record_move(env_path)
            if destination != env_path:
                relocated_env = destination
    return LegacyCutover(legacy, source, roots, configured, moves, relocated_env)


def _install_cutover(
    repo_root: Path, plugin_dir: Path, cutover: LegacyCutover, *,
    skills_dir: Path | None, codex_home: Path | None,
    existing_env: dict[str, str], force_reload: bool,
) -> Path:
    plugins_dir = plugin_dir.parent
    plugins_dir.mkdir(parents=True, exist_ok=True)
    with ExitStack() as work:
        temp_dir = Path(work.enter_context(tempfile.TemporaryDirectory(prefix=".agy-install-", dir=plugins_dir.parent)))
        staged = temp_dir / PLUGIN_NAME
        if plugin_dir.is_dir():
            shutil.copytree(plugin_dir, staged, symlinks=True)
        if cutover.relocated_env is not None:
            existing_env = {**existing_env, "CODEX_WORKER_DATA_DIR": str(cutover.relocated_env)}
        install_plugin(
            repo_root, plugins_dir, skills_dir=skills_dir, codex_home=codex_home,
            destination=staged, configured_data_dir=cutover.configured_data_dir, existing_env=existing_env,
            existing_command=_installed_mcp_command(plugin_dir) or (
                _installed_mcp_command(cutover.plugin) if cutover.plugin is not None else None
            ),
        )
        if not force_reload:
            _check_cutover_runs(cutover.check_dirs)

        pending = []
        for source, target in cutover.data_moves.items():
            embedded = target.is_relative_to(plugin_dir)
            data = _stage_legacy_data(
                source, staged / target.relative_to(plugin_dir) if embedded else target, work,
                published_at=target if embedded else None, temp_parent=temp_dir if embedded else None,
                mark_migrated=source == cutover.source_data,
            )
            if data is not None:
                pending.append(data)
        _lock_staged_data(pending, work, staged)
        if not force_reload:
            _check_cutover_runs(cutover.check_dirs)
        with ExitStack() as publication:
            for data in pending:
                publication.enter_context(_publish_legacy_data(data))
            backup = _activate_cutover(staged, plugin_dir, cutover.plugin)
    if backup is not None:
        print(f"  -> Retired {LEGACY_PLUGIN_NAME}; plugin backup: {backup}")
    return plugin_dir / "server" / "codex_run.py"


def _activate_cutover(staged: Path, plugin_dir: Path, legacy_plugin: Path | None) -> Path | None:
    backup_parent = plugin_dir.parent.parent
    backup_path = None
    previous_dir = previous = None
    if plugin_dir.exists():
        previous_dir = Path(tempfile.mkdtemp(prefix=".agy-previous-", dir=backup_parent))
        previous = previous_dir / PLUGIN_NAME
        try:
            plugin_dir.rename(previous)
        except OSError:
            previous_dir.rmdir()
            raise
    try:
        staged.rename(plugin_dir)
        if legacy_plugin is not None:
            backup = Path(tempfile.mkdtemp(prefix=".codex-in-anti-backup-", dir=backup_parent))
            backup_path = backup / LEGACY_PLUGIN_NAME
            try:
                legacy_plugin.rename(backup_path)
            except OSError:
                backup.rmdir()
                raise
    except OSError as exc:
        try:
            if plugin_dir.exists():
                plugin_dir.rename(staged)
            if previous is not None:
                previous.rename(plugin_dir)
                previous_dir.rmdir()
        except OSError as rollback:
            recovery = f" Recover the previous plugin from {previous}." if previous and previous.exists() else ""
            raise RuntimeError(f"Plugin cutover failed ({exc}); rollback failed ({rollback}).{recovery}") from exc
        raise
    if previous_dir is not None:
        shutil.rmtree(previous_dir, ignore_errors=True)
    return backup_path


def _run_git_text(repo_root: Path, args: list[str]) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if proc.returncode == 0:
            val = proc.stdout.strip()
            return val or None
    except Exception:
        pass
    return None


def collect_install_meta(
    repo_root: Path,
    *,
    plugins_dir: Path | None = None,
    skills_dir: Path | None = None,
) -> dict[str, object]:
    """Capture Git origin, branch, commit, and source path metadata at install time."""
    env_repo = (os.environ.get("CODEX_WORKER_INSTALL_REPO") or "").strip() or None
    env_branch = (os.environ.get("CODEX_WORKER_INSTALL_BRANCH") or "").strip() or None
    env_commit = (os.environ.get("CODEX_WORKER_INSTALL_COMMIT") or "").strip() or None
    env_method = (os.environ.get("CODEX_WORKER_INSTALL_METHOD") or "").strip() or None
    has_env_source = "CODEX_WORKER_INSTALL_SOURCE_DIR" in os.environ
    env_source = (os.environ.get("CODEX_WORKER_INSTALL_SOURCE_DIR") or "").strip() or None

    git_commit = _run_git_text(repo_root, ["rev-parse", "HEAD"])
    is_git = bool(git_commit)
    commit = env_commit or git_commit
    short_commit = (
        commit[:7]
        if env_commit
        else (_run_git_text(repo_root, ["rev-parse", "--short", "HEAD"]) or (commit[:7] if commit else None))
    )
    branch = env_branch or _run_git_text(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    if not branch or branch == "HEAD":
        branch = "main"
    commit_date = _run_git_text(repo_root, ["log", "-1", "--format=%cI"]) if is_git else None
    commit_message = _run_git_text(repo_root, ["log", "-1", "--format=%s"]) if is_git else None
    remote_url = _run_git_text(repo_root, ["remote", "get-url", "origin"]) if is_git else None
    repo_slug = env_repo or _parse_github_repo_slug(remote_url) or "LaymanBrian/agy-codex-worker"
    if has_env_source:
        source_repo_dir: str | None = env_source
    elif is_git:
        source_repo_dir = str(repo_root)
    else:
        source_repo_dir = None
    install_method = env_method or ("git" if is_git else "archive")
    return {
        "repo": repo_slug,
        "remote_url": remote_url,
        "branch": branch,
        "commit": commit,
        "short_commit": short_commit,
        "commit_date": commit_date,
        "commit_message": commit_message,
        "source_repo_dir": source_repo_dir,
        "install_method": install_method,
        "plugins_dir": str(plugins_dir) if plugins_dir is not None else None,
        "skills_dir": str(skills_dir) if skills_dir is not None else None,
        "installed_at": time.time(),
    }


def install_skill(
    repo_root: Path,
    skills_dir: Path,
    *,
    plugins_dir: Path | None = None,
) -> Path:
    target_skill_dir = skills_dir / "codex-worker"
    target_scripts_dir = target_skill_dir / "scripts"
    target_resources_dir = target_skill_dir / "resources"

    target_scripts_dir.mkdir(parents=True, exist_ok=True)
    target_resources_dir.mkdir(parents=True, exist_ok=True)

    src_skill = repo_root / "skill" / "codex-worker"
    shutil.copy2(src_skill / "SKILL.md", target_skill_dir / "SKILL.md")
    dest_script = target_scripts_dir / "codex_run.py"
    shutil.copy2(src_skill / "scripts" / "codex_run.py", dest_script)
    shutil.copy2(
        src_skill / "resources" / "handoff_schema.json",
        target_resources_dir / "handoff_schema.json",
    )
    (target_skill_dir / "install_meta.json").write_text(
        json.dumps(
            collect_install_meta(repo_root, plugins_dir=plugins_dir, skills_dir=skills_dir),
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    make_executable(dest_script)
    return dest_script


def install_plugin(
    repo_root: Path,
    plugins_dir: Path,
    *,
    skills_dir: Path | None = None,
    codex_home: Path | None = None,
    destination: Path | None = None,
    configured_data_dir: str | None = None,
    existing_env: dict[str, str] | None = None,
    existing_command: str | None = None,
) -> Path:
    src_plugin = repo_root / "plugin" / PLUGIN_NAME
    installed_plugin = plugins_dir / PLUGIN_NAME
    target_plugin = destination or installed_plugin
    if configured_data_dir is None:
        configured_data_dir = _configured_data_dir(installed_plugin)
    if existing_env is None:
        existing_env = _load_existing_mcp_env(installed_plugin / "mcp_config.json")
    if existing_command is None:
        existing_command = _installed_mcp_command(installed_plugin)

    target_assets = target_plugin / "assets"
    target_skills_root = target_plugin / "skills"
    target_server = target_plugin / "server"

    target_assets.mkdir(parents=True, exist_ok=True)
    target_skills_root.mkdir(parents=True, exist_ok=True)
    target_server.mkdir(parents=True, exist_ok=True)

    shutil.copy2(src_plugin / "plugin.json", target_plugin / "plugin.json")

    template_cfg = json.loads((src_plugin / "mcp_config.json").read_text(encoding="utf-8"))
    if configured_data_dir and configured_data_dir != "${PLUGIN_DATA}":
        server_args = template_cfg["mcpServers"]["codex_worker"]["args"]
        server_args[server_args.index("--data-dir") + 1] = configured_data_dir
    codex_bin = node_exe = None
    if destination:
        # A rename should not switch architectures or interpreters on the user.
        for value in (os.environ.get("CODEX_BIN"), existing_env.get("CODEX_BIN")):
            if value and (pin := Path(value).expanduser()).is_file():
                codex_bin = str(pin.absolute())
                break
        if os.name == "nt":
            node_exe = existing_env.get("CODEX_WORKER_NODE_EXE")
    if codex_bin is None:
        codex_bin = detect_codex_bin(fallback_bin=existing_env.get("CODEX_BIN"))
    if os.name == "nt" and not node_exe and codex_bin and Path(codex_bin).suffix.lower() in {".cmd", ".bat"}:
        resolve_command = runpy.run_path(str(src_plugin / "server" / "codex_run.py"))["codex_command"]
        try:
            launcher = resolve_command(codex_bin)
        except FileNotFoundError:
            # Keep the shim pin so doctor can diagnose it and retry after repair.
            launcher = []
        if len(launcher) == 2:
            node_exe = launcher[0]
    # Keep the shim pin stable across npm upgrades. The GUI may need the installer's Node path.
    mcp_cfg = build_mcp_config(
        template_cfg, codex_bin, existing_env=existing_env, existing_command=existing_command,
        codex_home=codex_home, node_exe=node_exe,
    )
    (target_plugin / "mcp_config.json").write_text(
        json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    shutil.copy2(src_plugin / "assets" / "logo.svg", target_assets / "logo.svg")
    app_html = src_plugin / "assets" / "app.html"
    if not app_html.is_file():
        raise FileNotFoundError(f"Missing prebuilt MCP App UI bundle at {app_html}.")
    shutil.copy2(app_html, target_assets / "app.html")

    src_skills_root = src_plugin / "skills"
    for skill_dir in sorted(src_skills_root.iterdir()):
        if skill_dir.is_dir():
            dest_dir = target_skills_root / skill_dir.name
            shutil.copytree(skill_dir, dest_dir, dirs_exist_ok=True)

    src_rules_root = src_plugin / "rules"
    if src_rules_root.is_dir():
        target_rules_root = target_plugin / "rules"
        target_rules_root.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src_rules_root, target_rules_root, dirs_exist_ok=True)

    dest_mcp_server = target_server / "mcp_server.py"
    dest_codex_run = target_server / "codex_run.py"
    shutil.copy2(src_plugin / "server" / "mcp_server.py", dest_mcp_server)
    shutil.copy2(src_plugin / "server" / "codex_run.py", dest_codex_run)
    shutil.copy2(src_plugin / "server" / "handoff_schema.json", target_server / "handoff_schema.json")
    (target_plugin / "install_meta.json").write_text(
        json.dumps(
            collect_install_meta(repo_root, plugins_dir=plugins_dir, skills_dir=skills_dir),
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    make_executable(dest_mcp_server)
    make_executable(dest_codex_run)
    return dest_codex_run


def refresh_antigravity_mcp(server_name: str = MCP_SERVER_NAME) -> bool:
    """Best-effort hot-reload of the running MCP server via Antigravity Language Server."""
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not csrf:
        return False

    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip() or "localhost:5387"
    url = f"http://{ls_addr}/exa.language_server_pb.LanguageServerService/RefreshMcpServers"
    body = json.dumps({"serverName": server_name}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "x-codeium-csrf-token": csrf,
        },
        method="POST",
    )
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=5) as resp:
            if 200 <= resp.status < 300:
                print(
                    f"  -> Reloaded MCP server '{server_name}' via Antigravity Language Server."
                )
                return True
            print(
                f"  -> Note: MCP reload returned HTTP {resp.status}; restart Antigravity if tools appear stale."
            )
            return False
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        print(
            f"  -> Note: Could not auto-reload MCP server '{server_name}' ({exc}); restart Antigravity if tools appear stale."
        )
        return False


def migrate_legacy_worker_mcp_stubs(profile: Path) -> list[str]:
    """Remove the old two-line MCP declarations while retaining user text and newlines."""
    target = profile.resolve()
    original = target.read_bytes()
    try:
        config = _worker_toml_parser()(original)
        text = original.decode("utf-8-sig")
    except (ValueError, RecursionError):
        # Leave malformed inputs available for doctor to report.
        return []

    # Mask multiline strings so embedded examples cannot look like actual TOML tables.
    visible = _TOML_QUOTED_TEXT.sub(
        lambda match: re.sub(r"[^\r\n]", " ", match[0]) if match["multiline"] else match[0],
        text,
    )
    lines = re.split(r"(?<=\n)", text)
    active = [line.partition("#")[0].strip() for line in visible.split("\n")]
    table_lines = [index for index, line in enumerate(active) if line.startswith("[")]
    servers = config.get("mcp_servers", {})
    if not isinstance(servers, dict):
        return []

    removed = []
    for start, end in zip(table_lines, [*table_lines[1:], len(active)]):
        match = _LEGACY_MCP_HEADER.fullmatch(active[start])
        if not match:
            continue
        name = match[1]
        server = servers.get(name)
        if not isinstance(server, dict) or server.keys() != {"enabled"} or server["enabled"] is not False:
            continue
        settings = [index for index in range(start + 1, end) if active[index]]
        if len(settings) != 1 or not re.fullmatch(r"enabled\s*=\s*false", active[settings[0]]):
            continue
        for index in (start, settings[0]):
            prefix, marker, comment = lines[index].partition("#")
            indent = prefix[:len(prefix) - len(prefix.lstrip(" \t"))]
            lines[index] = indent + marker + comment if marker else ""
        removed.append(name)

    if removed:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix="worker.config.", delete=False) as staged:
            staged_path = Path(staged.name)
        try:
            encoding = "utf-8-sig" if original.startswith(BOM_UTF8) else "utf-8"
            staged_path.write_bytes("".join(lines).encode(encoding))
            shutil.copymode(target, staged_path)
            if target.read_bytes() != original:
                raise RuntimeError(f"{profile} changed during migration. Run the installer again.")
            staged_path.replace(target)
        finally:
            staged_path.unlink(missing_ok=True)
    return removed


def main() -> int:
    _configure_utf8_stdio()
    args = parse_args()
    repo_root = Path(__file__).resolve().parent

    skills_dir = Path(
        args.skills_dir
        or os.environ.get("ANTIGRAVITY_SKILLS_DIR")
        or (Path.home() / ".gemini" / "config" / "skills")
    ).expanduser()
    plugins_dir = Path(
        args.plugins_dir
        or os.environ.get("ANTIGRAVITY_PLUGINS_DIR")
        or (Path.home() / ".gemini" / "config" / "plugins")
    ).expanduser()
    install_both = not args.skill_only and not args.plugin_only
    do_skill = install_both or args.skill_only
    do_plugin = install_both or args.plugin_only
    plugin_dir = plugins_dir.resolve() / PLUGIN_NAME
    cutover = None
    if do_plugin:
        try:
            cutover = _plan_legacy_cutover(plugin_dir, args.data_dir)
            if cutover and not args.force_reload:
                _check_cutover_runs(cutover.check_dirs)
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"  -> Cannot migrate to {PLUGIN_NAME}: {exc}", file=sys.stderr)
            return _worker_helpers()["LEGACY_CUTOVER_DEFERRED"] if isinstance(exc, CutoverDeferred) else 1

    existing_env: dict[str, str] = {}
    if do_plugin:
        if cutover and cutover.plugin is not None:
            existing_env = _load_existing_mcp_env(cutover.plugin / "mcp_config.json")
        existing_env.update(_load_existing_mcp_env(plugin_dir / "mcp_config.json"))
    configured_home = args.codex_home or os.environ.get("CODEX_HOME")
    configured_home = configured_home or existing_env.get("CODEX_HOME")
    codex_home = Path(configured_home or Path.home() / ".codex").expanduser().resolve()

    doctor_script: Path | None = None
    step = 1
    total_steps = (1 if do_skill else 0) + (1 if do_plugin else 0) + 1 + (0 if args.skip_doctor else 1)

    if do_plugin:
        configured_data_dir = _configured_data_dir(plugin_dir)
        print(
            f"[{step}/{total_steps}] Installing Antigravity MCP App plugin to {plugin_dir}"
        )
        plugin_home = codex_home if configured_home else None
        installed_skills = skills_dir.resolve() if do_skill else None
        if cutover:
            try:
                doctor_script = _install_cutover(
                    repo_root, plugin_dir, cutover, skills_dir=installed_skills, codex_home=plugin_home,
                    existing_env=existing_env, force_reload=args.force_reload,
                )
            except (OSError, ValueError, RuntimeError) as exc:
                print(f"  -> Cannot migrate to {PLUGIN_NAME}: {exc}", file=sys.stderr)
                return _worker_helpers()["LEGACY_CUTOVER_DEFERRED"] if isinstance(exc, CutoverDeferred) else 1
        else:
            doctor_script = install_plugin(
                repo_root, plugin_dir.parent, skills_dir=installed_skills, codex_home=plugin_home,
                existing_env=existing_env,
            )
        if not args.skip_reload and os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip():
            if args.force_reload:
                refresh_antigravity_mcp()
            else:
                try:
                    if cutover:
                        _check_cutover_runs(cutover.check_dirs)
                        active = []
                    else:
                        data_dirs = {_runtime_data_dir(
                            plugin_dir, configured_data_dir or _configured_data_dir(plugin_dir), args.data_dir,
                        )}
                        if not args.data_dir:
                            data_dirs.update(_configured_runtime_dirs(plugin_dir))
                        find_active = _worker_helpers()["find_active_runs"]
                        active = sorted({run_id for root in data_dirs for run_id in find_active(root)})
                except (OSError, RuntimeError, ValueError) as exc:
                    print(f"  -> Warning: MCP refresh deferred: cannot check active runs ({exc}).")
                else:
                    if active:
                        print(
                            f"  -> Warning: MCP refresh deferred; active or unresolved runs: {', '.join(active)}. "
                            "Refresh after the runs finish or their state is resolved; use --force-reload to override."
                        )
                    else:
                        refresh_antigravity_mcp()
        if cutover and cutover.plugin is not None and args.skip_reload:
            print(
                f"  -> {LEGACY_PLUGIN_NAME} was retired and {PLUGIN_NAME} was installed. Automatic refresh was skipped. "
                f"A refresh warning for {LEGACY_PLUGIN_NAME}_codex_worker from the old updater is expected. "
                f"If needed, activate {PLUGIN_NAME} in Plugins Manager by reloading it."
            )
        elif cutover:
            print(f"  -> If the new server is not listed yet, reload {PLUGIN_NAME} in Plugins Manager.")
        step += 1

    if do_skill:
        print(f"[{step}/{total_steps}] Installing standalone skill to {skills_dir / 'codex-worker'}")
        doctor_script = install_skill(
            repo_root, skills_dir.resolve(), plugins_dir=plugin_dir.parent if do_plugin else None,
        )
        step += 1

    target_profile = codex_home / "worker.config.toml"
    print(f"[{step}/{total_steps}] Installing Codex worker profile to {target_profile}")
    codex_home.mkdir(parents=True, exist_ok=True)
    if target_profile.is_file() and not args.force:
        removed = migrate_legacy_worker_mcp_stubs(target_profile)
        if removed:
            print(f"  -> Migrated {target_profile}. Removed legacy MCP stubs for {', '.join(removed)}.")
        else:
            print(f"  -> Skipped: {target_profile} already exists (re-run with --force to overwrite).")
    else:
        shutil.copy2(repo_root / "profiles" / "worker.config.toml", target_profile)
        print(f"  -> Installed {target_profile}")
    step += 1

    if args.skip_doctor or doctor_script is None:
        print("Done! (Skipped doctor check.)")
        return 0

    print(f"[{step}/{total_steps}] Running `codex_run.py doctor`")
    env = os.environ.copy()
    if do_plugin:
        plugin_env = _load_existing_mcp_env(plugin_dir / "mcp_config.json")
        for key in ("CODEX_BIN", "CODEX_WORKER_NODE_EXE"):
            if key in plugin_env:
                env[key] = plugin_env[key]
    env["CODEX_HOME"] = str(codex_home)
    proc = subprocess.run([sys.executable, str(doctor_script), "doctor"], env=env)
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
