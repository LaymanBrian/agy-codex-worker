"""Offline tests for Git marker detection and Codex flag selection."""

import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugin" / "agy-codex-worker" / "server"))

import codex_run


class GitRootFastTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.git_entry = self.root / ".git"
        self.nested = self.root / "src" / "nested"
        self.nested.mkdir(parents=True)

    def write_git_head(self):
        self.git_entry.mkdir()
        (self.git_entry / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    def test_repo_directory_from_root_and_nested_directory(self):
        self.write_git_head()
        self.assertEqual(codex_run.find_git_root_fast(self.root), self.root)
        self.assertEqual(codex_run.find_git_root_fast(self.nested), self.root)

    def test_worktree_or_submodule_git_file(self):
        self.git_entry.write_text("gitdir: ../main/.git/worktrees/test\n", encoding="utf-8")
        self.assertEqual(codex_run.find_git_root_fast(self.nested), self.root)

    def test_empty_git_directory_outside_repo(self):
        self.git_entry.mkdir()
        self.assertIsNone(codex_run.find_git_root_fast(self.nested))

    def test_empty_git_directory_inside_repo(self):
        self.write_git_head()
        (self.nested / ".git").mkdir()
        self.assertEqual(codex_run.find_git_root_fast(self.nested), self.root)

    def test_head_directory_does_not_mark_repo(self):
        (self.git_entry / "HEAD").mkdir(parents=True)
        self.assertIsNone(codex_run.find_git_root_fast(self.root))

    def test_empty_or_invalid_git_file(self):
        for content in (b"", b"\xff\ngitdir: ../main/.git\n"):
            with self.subTest(content=content):
                self.git_entry.write_bytes(content)
                self.assertIsNone(codex_run.find_git_root_fast(self.root))

    def test_empty_git_directory_adds_skip_flag(self):
        self.git_entry.mkdir()
        cmd = ["codex", "exec"]
        codex_run.append_codex_flags(
            cmd,
            Namespace(model=None, effort=None),
            self.root,
            self.root / "output",
            config_mode="inherit",
            codex_home=self.root / ".codex",
            sandbox="workspace-write",
            allow_ephemeral=False,
            allow_schema=False,
            allow_extra_dirs=False,
            allow_search=False,
            allow_json=False,
            check_git=True,
        )
        self.assertIn("--skip-git-repo-check", cmd)
