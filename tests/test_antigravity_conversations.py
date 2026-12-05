"""Offline tests for Antigravity conversation metadata used by the MCP server."""

import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugin" / "agy-codex-worker" / "server"))

import install
import mcp_server

codex_run = mcp_server.codex_run


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.brain = self.root / "brain"
        self.brain.mkdir()
        self.data_dir = self.root / "plugin_data" / "agy-codex-worker"
        self.cwd = self.root / "workspace with spaces"
        self.cwd.mkdir()
        env = patch.dict(os.environ, {
            "ANTIGRAVITY_CSRF_TOKEN": "",
            "ANTIGRAVITY_LS_ADDRESS": "",
            "ANTIGRAVITY_BRAIN_DIR": "",
        })
        env.start()
        self.addCleanup(env.stop)
        self.manager = mcp_server.RunManager(self.data_dir)
        self.addCleanup(self.manager.shutdown)

    def write_transcript(self, cid, *rows):
        path = self.brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as transcript:
            for row in rows:
                transcript.write(json.dumps(row, ensure_ascii=False) + "\n" if isinstance(row, dict) else row)
        return path

    def title(self, cid):
        return codex_run.read_antigravity_conversation_title(self.brain, cid)

    def start_run(self, **params):
        with (
            patch.object(self.manager, "_get_codex_bin", return_value="codex"),
            patch.object(codex_run, "resolve_config_mode", return_value="isolated"),
            patch.object(codex_run, "append_codex_flags", return_value={}),
            patch.object(mcp_server.threading, "Thread"),
            patch.object(self.manager._conversation_pool, "submit") as submit,
        ):
            state = self.manager.start_run({"prompt": "Work", "cwd": str(self.cwd), **params})
            submit.assert_not_called()
            return state

    def test_resolves_brain_directory(self):
        self.assertEqual(codex_run.resolve_antigravity_brain(self.data_dir), self.brain)
        default = Path.home() / ".gemini" / "antigravity" / "brain"
        self.assertEqual(codex_run.resolve_antigravity_brain(self.root), default)
        with patch.dict(os.environ, {"ANTIGRAVITY_BRAIN_DIR": str(self.root)}):
            self.assertEqual(codex_run.resolve_antigravity_brain(self.data_dir), self.root)

    def test_first_user_request_in_chinese_and_english(self):
        self.write_transcript(
            "chinese",
            {"type": "SYSTEM_MESSAGE", "content": "<USER_REQUEST>Ignore</USER_REQUEST>"},
            {"type": "USER_INPUT", "content": "<USER_REQUEST>修复\n 会话标题</USER_REQUEST>额外信息"},
            {"type": "USER_INPUT", "content": "Later message"},
        )
        self.write_transcript(
            "english", {"type": "USER_INPUT", "content": "<USER_REQUEST>Fix\n\t  titles</USER_REQUEST>metadata"},
        )
        self.assertEqual(self.title("chinese"), "修复 会话标题")
        self.assertEqual(self.title("english"), "Fix titles")

    def test_leading_attached_context_is_skipped_when_prompt_remains(self):
        pill = "Attached context: @[MCP App: agy-codex-worker]"
        legacy_pill = "Attached context: @[MCP App: Codex Worker]"
        cases = [
            (f"\n{pill}\n\n  {legacy_pill}\n\n参考该意见进行论文修改", "参考该意见进行论文修改"),
            (f"\n{pill}\n", pill),
            ("Prompt\nAttached context: keep this", "Prompt Attached context: keep this"),
        ]
        for request, expected in cases:
            with self.subTest(request=request):
                self.write_transcript(
                    "attached", {"type": "USER_INPUT", "content": f"<USER_REQUEST>{request}</USER_REQUEST>"},
                )
                self.assertEqual(self.title("attached"), expected)

    def test_plain_content_and_truncation(self):
        self.write_transcript("plain", {"type": "USER_INPUT", "content": "a" * 46 + " more words"})
        self.assertEqual(self.title("plain"), "a" * 46 + "…")
        self.write_transcript("long-chinese", {"type": "USER_INPUT", "content": "中" * 100})
        self.assertEqual(self.title("long-chinese"), "中" * 47 + "…")

    def test_missing_corrupt_and_beyond_header(self):
        self.assertIsNone(self.title("missing"))
        self.assertIsNone(self.title("../other"))
        bad_path = self.write_transcript("corrupt")
        bad_path.write_bytes(b"\xff\n{broken json\n")
        self.assertIsNone(self.title("corrupt"))
        self.write_transcript(
            "later", (" " * (16 * 1024)) + "\n", {"type": "USER_INPUT", "content": "Beyond budget"}
        )
        self.assertIsNone(self.title("later"))

    def test_local_cache_positive_and_negative_ttl(self):
        manager = self.manager
        with (
            patch.object(mcp_server.time, "monotonic", return_value=10) as clock,
            patch.object(
                codex_run, "read_antigravity_conversation_title",
                wraps=codex_run.read_antigravity_conversation_title,
            ) as read,
        ):
            self.assertIsNone(manager._get_local_title("late"))
            self.write_transcript("late", {"type": "USER_INPUT", "content": "Available now"})
            self.assertIsNone(manager._get_local_title("late"))
            self.assertEqual(read.call_count, 1)
            clock.return_value += mcp_server.LOCAL_TITLE_MISS_TTL
            self.assertEqual(manager._get_local_title("late"), "Available now")
            self.assertEqual(manager._get_local_title("late"), "Available now")
            self.assertEqual(read.call_count, 2)

    def test_explicit_id_sets_title_and_explicit_title_takes_precedence(self):
        self.write_transcript("known", {"type": "USER_INPUT", "content": "Local title"})
        self.assertEqual(self.start_run(conversation_id="known").conversation_title, "Local title")
        self.assertEqual(
            self.start_run(conversation_id="known", conversation_title="Explicit").conversation_title,
            "Explicit",
        )

    def test_list_runs_backfills_missing_persisted_title(self):
        self.write_transcript("known", {"type": "USER_INPUT", "content": "Readable title"})
        path = self.manager.runs_dir / "saved" / "summary.json"
        path.parent.mkdir()
        path.write_text(json.dumps({
            "run_id": "saved", "status": "done", "cwd": str(self.cwd),
            "conversation_id": "known", "conversation_title": None,
        }), encoding="utf-8")
        self.assertEqual(self.manager.list_runs()[0]["conversation_title"], "Readable title")
        self.assertIsNone(json.loads(path.read_text(encoding="utf-8"))["conversation_title"])

    def test_only_unique_recent_workspace_match_binds(self):
        def snapshot(workspace):
            return {
                "type": "SYSTEM_MESSAGE",
                "content": "Injected by a SessionStart hook:\n"
                           f"[agy-fast startup snapshot] Workspace: {workspace}",
            }

        request = {"type": "USER_INPUT", "content": "Local conversation"}
        old = self.write_transcript("old", request, snapshot(self.cwd))
        past = time.time() - 130
        os.utime(old, (past, past))
        self.write_transcript("other", request, snapshot(f"{self.cwd}-other"))
        self.write_transcript("prompt-only", {
            "type": "USER_INPUT", "content": f"Workspace: {self.cwd}",
        })
        self.assertIsNone(self.start_run().conversation_id)

        self.write_transcript("first", request, snapshot(self.cwd))
        bound = self.start_run()
        self.assertEqual((bound.conversation_id, bound.conversation_title), ("first", "Local conversation"))
        self.write_transcript("second", request, snapshot(self.cwd.as_uri()))
        ambiguous = self.start_run()
        self.assertIsNone(ambiguous.conversation_id)
        self.assertIsNone(ambiguous.conversation_title)


class ProxyTests(unittest.TestCase):
    def test_ls_calls_use_proxy_free_opener(self):
        cases = [
            (lambda: codex_run._call_antigravity_conversation_api("GetConversation", {}),
             "/product.v1.ConversationService/GetConversation", 2.0, {"id": "known"}),
            (install.refresh_antigravity_mcp,
             "/exa.language_server_pb.LanguageServerService/RefreshMcpServers", 5, True),
        ]
        for call, path, timeout, expected in cases:
            with (
                self.subTest(path=path),
                patch.dict(os.environ, {
                    "ANTIGRAVITY_CSRF_TOKEN": "test-token",
                    "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:5387",
                    "HTTP_PROXY": "http://proxy.invalid:8888",
                }),
                patch.object(codex_run.urllib.request, "build_opener") as build,
                patch.object(codex_run.urllib.request, "urlopen") as default_open,
                redirect_stdout(io.StringIO()),
            ):
                open_request = build.return_value.open
                response = open_request.return_value.__enter__.return_value
                response.status = 200
                response.read.return_value = b'{"id":"known"}'
                self.assertEqual(call(), expected)
                self.assertEqual(build.call_args.args[0].proxies, {})
                self.assertEqual(open_request.call_args.args[0].full_url, f"http://127.0.0.1:5387{path}")
                self.assertEqual(open_request.call_args.kwargs, {"timeout": timeout})
                default_open.assert_not_called()


if __name__ == "__main__":
    unittest.main()
