"""A received patch snapshot may be complete while its ancestry is not."""
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from legion import coordgit, integrator


def git(repo, *args, data=None):
    return subprocess.run(["git", "-C", str(repo), *args], input=data,
                          capture_output=True, check=True).stdout.strip()


def commit_file(repo, filename):
    (repo / filename).write_text(filename, encoding="utf-8")
    git(repo, "add", filename)
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.test",
        "commit", "-m", filename)
    return git(repo, "rev-parse", "HEAD").decode()


class HistoryRecoveryTest(unittest.TestCase):
    @unittest.skipUnless(integrator.git_at_least(2, 38), "requires git merge-tree --write-tree")
    def test_merge_recovers_missing_patch_parent(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            upstream = root / "upstream"
            upstream.mkdir()
            git(upstream, "init", "-q")
            commit_file(upstream, "base")
            clone = root / "clone"
            git(root, "clone", "-q", str(upstream), str(clone))
            head = commit_file(clone, "head")
            parent = commit_file(upstream, "parent")
            # The raw commit has a known tree but an unavailable parent, as with a partial pack.
            tree = git(clone, "rev-parse", "HEAD~1^{tree}").decode()
            raw = (f"tree {tree}\nparent {parent}\nauthor Test <test@example.test> 1 +0000\n"
                   "committer Test <test@example.test> 1 +0000\n\npatch\n").encode()
            received = git(clone, "hash-object", "-w", "-t", "commit", "--stdin", data=raw).decode()
            self.assertTrue(coordgit.complete(clone, received))
            self.assertFalse(coordgit.has_commit(clone, parent))
            requested = []

            def fetch(repo, sha, ref, wait):
                requested.append(sha)
                git(repo, "fetch", "-q", str(upstream), sha)
                return True

            with patch.dict(os.environ, {"LEGION_OLD_MERGE": ""}):
                with patch.object(coordgit, "fetch_commit", return_value=False) as unavailable:
                    with self.assertRaisesRegex(coordgit.GitError, parent):
                        integrator.merge_tree(clone, head, received)
                    unavailable.assert_called_once_with(clone, parent, None, 3)
                with patch.object(coordgit, "fetch_commit", fetch):
                    merged = integrator.merge_tree(clone, head, received)
            self.assertEqual(requested, [parent])
            self.assertEqual(git(clone, "ls-tree", "--name-only", merged).splitlines(), [b"base", b"head"])
