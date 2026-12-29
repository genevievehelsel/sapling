# This software may be used and distributed according to the terms of the
# GNU General Public License version 2.

"""Local tests. No network, Chromium checkout, Watchman or EdenFS required."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import report
import run


class WorkloadTest(unittest.TestCase):
    def make_repo(self, root, files):
        repo = root / "repo"
        run.run(root, "git", "init", "-q", repo)
        for name in files:
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(name)
        run.run(repo, "git", "add", ".")
        run.run(
            repo,
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "Add fixture",
        )
        return repo, run.run(repo, "git", "rev-parse", "HEAD")

    def test_full_clone_uses_pinned_revision_after_branch_moves(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, base = self.make_repo(root, ["README.md"])
            (repo / "README.md").write_text("updated")
            run.run(
                repo,
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                "commit",
                "-qam",
                "Move branch",
            )
            with (
                patch.object(run, "UPSTREAM", str(repo)),
                patch.object(run, "BASE", base),
                patch.object(run, "disk", return_value=0),
            ):
                run.git_checkout(root, "full", {}, None, None)
                self.assertTrue(run.offline(root / "src")[":README.md"])
            self.assertEqual((root / "src/README.md").read_text(), "README.md")

    def test_cones_keep_only_leaf_directories(self):
        paths = ["root", "a/b", "a/c/d", "a/cc/e", "a/c/f", "ab/test"]
        self.assertEqual(run.cone_dirs(paths), ["a/c", "a/cc", "ab"])

    def test_literal_patterns(self):
        self.assertEqual(
            run.patterns(["a[1].txt", r"x\*?"]), "a\\[1].txt\nx\\\\\\*\\?\n"
        )

    def test_sparse_checkout_matches_literal_paths(self):
        # Exercise real Git with filenames that would otherwise be patterns.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src = root / "src"
            files = ["one", "d/a[1]", "d/a1", "unselected"]
            repo, rev = self.make_repo(root, files)
            run.run(root, "git", "clone", "-n", repo, src)
            with patch.object(run, "BASE", rev):
                run.sparse_checkout(src, files[:2], cone=False)
            self.assertEqual([f for f in files if (src / f).exists()], files[:2])
            ids = run.inventory(src, rev, files)
            self.assertEqual(sorted(ids), sorted(files))
            self.assertEqual(
                run.local(src, list(ids.values()) + ["0" * 40]), len(files)
            )

    def test_failed_prefetch_does_not_pass_verification(self):
        paths = [f"p{i}" for i in range(8839)]
        listing = "".join(f"H 100644 abcd 0\t{name}\0" for name in paths)
        listing += "H 160000 abcd 0\tlink\0"
        with (
            patch.object(run, "run", return_value=listing),
            patch.object(run, "inventory", return_value={p: p for p in paths}),
            patch.object(run, "local", side_effect=[8839, 0, 0]),
            patch.object(run, "prefetch", return_value=1),
            self.assertRaisesRegex(RuntimeError, "Incomplete EdenFS prefetch"),
        ):
            run.selection("paths", None, None, None, sorted(paths), {"eden": {}})


class ReportTest(unittest.TestCase):
    def test_clean_and_dirty_first_checks_are_separate_from_warm_samples(self):
        row = {
            "clone": 1234,
            "bytes": 2**30,
            "watch": 55,
            "clean_first": 500,
            "clean": [15, 25],
            "dirty_first": 125,
            "dirty": [30, 34],
        }
        result = report.render(
            [{"case": "full", "revision": "abc", "rounds": 1, "git": row, "eden": row}]
        )
        self.assertIn("| Git | 55.0 ms | 500.0 ms | 20.0 ms | 25.0 ms |", result)
        self.assertIn("| EdenFS | 125.0 ms | 32.0 ms | 34.0 ms |", result)

    def test_nearest_rank(self):
        self.assertEqual(report.p95(list(range(20, 0, -1))), 19)
        self.assertEqual(report.p95([2, 1]), 2)

    def test_total_includes_both_metadata_steps_and_prefetch(self):
        row = {"fetch": 2000, "trees": 500, "checkout": 300, "prefetch": 700}
        table = report.checkout({"case": "history"}, [("EdenFS", row)])
        self.assertIn("| EdenFS | 3.50 s | 2.50 s | 0.30 s | 0.70 s |", table)

    def test_switch_excludes_first_round_and_reads(self):
        samples = [
            {"round": 0, "switch": 1000, "read": 100, "present": False},
            {"round": 0, "switch": 900, "read": 200},
            {"round": 1, "switch": 2, "read": 10},
            {"round": 1, "switch": 4, "read": 20},
        ]
        change = {
            "distance": 1,
            "changed": 7,
            "active": False,
            "git": samples,
            "eden": samples,
        }
        row = {"switch": 5, "prefetch": 3, "read": 8}
        pair = {"git": row, "eden": row}
        data = {
            "switches": [change],
            "readback": {
                "older": pair,
                "return": pair,
                "common": 10,
                "changed": 2,
                "missing": 2,
            },
        }
        text = "\n".join(report.switch_tables(data))
        self.assertIn("| 3.0 ms | 4.0 ms | 1000.0 ms | 1100.0 ms |", text)
        self.assertIn("| 5.0 ms | 3.0 ms | 8.0 ms | 16.0 ms |", text)
