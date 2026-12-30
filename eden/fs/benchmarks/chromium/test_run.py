# This software may be used and distributed according to the terms of the
# GNU General Public License version 2.

"""Local tests. No network, Chromium checkout, Watchman or EdenFS required."""

import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import report
import run
import transfer


class WorkloadTest(unittest.TestCase):
    def test_nested_ignore_candidates_exclude_root_and_deduplicate(self):
        names = run.ancestor_ignores(["src/a/file.cc", "src/a/other.cc", "src/b/x.cc"])
        self.assertEqual(
            names, {"src/.gitignore", "src/a/.gitignore", "src/b/.gitignore"}
        )

    def test_status_files_are_distinct_and_repeatable(self):
        parent = "third_party/blink/renderer/core"
        near = [f"{parent}/css/{i}.cc" for i in range(3)] + [f"{parent}/dom/z.cc"]
        far = ["a/one/a.cc", "a/one/b.cc", "a/two/c.cc", "b/d/e.cc", "c/e/f.cc"]
        sets = run.edit_sets(reversed(far + near), 4)
        self.assertEqual(sets["clustered"], near)
        self.assertEqual(sets["spread"], [far[0], far[3], far[4], far[2]])
        self.assertEqual(sets, run.edit_sets(near + far, 4))
        with self.assertRaisesRegex(RuntimeError, "Not enough"):
            run.edit_sets(near + far, 5)

    def test_real_tracked_edits_restored_after_both_samples(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(run, "clock"):
            paths = ["one/a.cc", "two/b.cc"]
            repo, _ = self.make_repo(Path(tmp), paths)
            times = run.edit_sample(repo, "git", paths, {p: len(p) for p in paths})
            self.assertEqual(len(times), 3)
            self.assertTrue(all(ms > 0 for ms in times))
            self.assertEqual(run.run(repo, "git", "status", "--porcelain"), "")
            for p in paths:
                self.assertEqual((repo / p).read_text(), p)

    def test_status_rejects_wrong_paths_and_restores_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(run, "clock"):
            root = Path(tmp)
            p = root / "tracked.cc"
            p.write_bytes(b"hello")
            with (
                patch.object(run, "run", return_value="M different.cc"),
                self.assertRaisesRegex(RuntimeError, "exactly"),
            ):
                run.edit_sample(root, "eden", [p.name], {p.name: 5})
            self.assertEqual(p.read_bytes(), b"hello")
            with patch.object(run, "run", return_value="M tracked.cc"):
                run.status(root, "eden", modified={p.name})
            with (
                patch.object(
                    run,
                    "run",
                    return_value="Changes:\n\tmodified:   tracked.cc\n\tunexpected",
                ),
                self.assertRaisesRegex(RuntimeError, "exactly"),
            ):
                run.status(root, "git", modified={p.name})

    @unittest.skipUnless(
        sys.platform == "linux", "requires GNU time and util-linux script"
    )
    def test_full_clone_repeats_use_independent_temporary_trees(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, head = self.make_repo(root, ["README.md", *map(str, range(1000))])
            out = root / "runs"
            out.mkdir()
            with (
                patch.object(run, "UPSTREAM", repo.as_uri()),
                redirect_stdout(StringIO()),
            ):
                rows = run.full_clones(out, 2)
            self.assertEqual([r["head"] for r in rows], [head, head])
            self.assertTrue(all(r["bytes"] >= r["git_bytes"] > 0 for r in rows))
            self.assertEqual(
                sorted(p.name for p in out.iterdir()), ["run-1.json", "run-2.json"]
            )

    @unittest.skipUnless(
        sys.platform == "linux", "requires GNU time and util-linux script"
    )
    def test_clone_only_variants(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            # A tiny pack can fit in Git's first read and omit rate counters.
            repo, older = self.make_repo(root, ["README.md", *map(str, range(1000))])
            run.run(repo, "git", "config", "uploadpack.allowFilter", "true")
            run.run(repo, "git", "branch", "other", older)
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
                "Update fixture",
            )
            rev = run.run(repo, "git", "rev-parse", "HEAD")
            with (
                patch.object(run, "BASE", rev),
                patch.object(run, "UPSTREAM", repo.as_uri()),
            ):
                both = run.partial_transfers(root / "both", False)
                one = run.partial_transfers(root / "one", True)
            self.assertEqual(both["matching_remote_tips"], 2)
            self.assertEqual(both["commits"], 2)
            self.assertEqual(one["commits"], 1)
            for result in (one, both):
                self.assertEqual(result["current_files"], 1001)
                self.assertEqual(
                    result["total_ms"],
                    result["clone"]["wall_ms"] + result["checkout"]["wall_ms"],
                )
                self.assertTrue(result["offline"][":README.md"])
                for phase in ("clone", "checkout"):
                    self.assertGreater(result[phase]["total_bytes"], 0)
                    self.assertGreater(result[phase]["git_mib_per_s"], 0)

    def make_repo(self, root, files):
        repo = root / "repo"
        run.run(root, "git", "init", "-q", "-b", "main", repo)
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

    def test_git_modes_fetch_old_content_at_different_times(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, older = self.make_repo(root, ["file"])
            run.run(repo, "git", "config", "uploadpack.allowFilter", "true")
            run.run(repo, "git", "branch", "unrelated")
            (repo / "file").write_text("new")
            run.run(
                repo,
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                "commit",
                "-qam",
                "Update fixture",
            )
            base = run.run(repo, "git", "rev-parse", "HEAD")
            # File transport exercises real Git filtering without a network.
            with (
                patch.object(run, "UPSTREAM", repo.as_uri()),
                patch.object(run, "BASE", base),
                patch.object(run, "JUMPS", [(1, older, "file")]),
                patch.object(run, "disk", return_value=0),
            ):
                for mode in ("partial", "single-branch"):
                    trial = root / mode
                    trial.mkdir()
                    row = {}
                    run.git_checkout(trial, "switch", row, None, None, mode)
                    src = trial / "src"
                    run.snapshot_probe(src, row)
                    self.assertEqual(row["commits"], 2)
                    refs = [] if mode == "partial" else ["refs/remotes/origin/main"]
                    self.assertEqual(row["remote_branches"], refs)
                    self.assertEqual(row["historical_missing"], int(mode == "partial"))
                    self.assertNotIn("unrelated", run.run(src, "git", "branch", "-r"))
                    self.assertEqual((src / "file").read_text(), "new")
                    run.move(src, "git", older)
                    self.assertEqual((src / "file").read_text(), "file")
                    run.snapshot_probe(src, row)
                    self.assertEqual(row["historical_missing"], 0)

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


class BuildTest(unittest.TestCase):
    def test_fresh_pairs_alternate_the_requested_order(self):
        args = SimpleNamespace(build_pairs=2, build_order="eden-first")
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(run, "benchmark", return_value={"sha256": "same"}) as bench,
            redirect_stdout(StringIO()),
        ):
            result = run.build_pairs(Path(tmp), args)
            self.assertEqual(len(result["pairs"]), 2)
            first, second = bench.call_args_list
            self.assertEqual(first.args[3], ("eden", "git"))
            self.assertEqual(second.args[3], ("git", "eden"))
            self.assertNotEqual(first.args[0], second.args[0])
            for call in (first, second):
                self.assertTrue((call.args[0] / "result.json").is_file())

    def test_cold_build_resets_before_each_client(self):
        events = []

        def compile_target(command, *, cwd, stdout, **kwargs):
            events.append(cwd.parent.name)
            stdout.write("local:5 remote:0 cache:0 skip:1\nFirst build: 3.45 seconds\n")
            output = cwd.parent / "products/Default"
            output.mkdir(parents=True)
            (output / "base_unittests").write_bytes(b"executable")
            (output / ".ninja_log").write_text("0\t1\t2\tpath\thash\n")

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                run, "restart_eden", side_effect=lambda src: events.append("restart")
            ),
            patch.object(run, "watch", return_value=1),
            patch.object(
                run, "drop_kernel_caches", side_effect=lambda: events.append("drop")
            ),
            patch.object(run.subprocess, "run", side_effect=compile_target),
            patch.object(run, "run", return_value="Suite.\n  Case"),
            redirect_stdout(StringIO()),
        ):
            for cold, order in [(True, ("eden", "git")), (False, ("git", "eden"))]:
                roots = {k: Path(tmp) / str(cold) / k / "src" for k in run.CLIENTS}
                for src in roots.values():
                    src.mkdir(parents=True)
                data = {k: {} for k in run.CLIENTS}
                run.builds(roots, "deps", data, order, cold, None)
                self.assertEqual(data["build_order"], list(order))
                self.assertEqual(data["cold_build"], cold)
        self.assertEqual(
            events, ["restart", "drop", "eden", "drop", "git", "git", "eden"]
        )

    def test_refuse_to_restart_an_unrelated_mount(self):
        with (
            patch.object(run, "run", return_value="/other/src") as command,
            self.assertRaisesRegex(RuntimeError, "only the trial mount"),
        ):
            run.restart_eden(Path("/trial/src"))
        command.assert_called_once_with(Path("/trial"), "edenfsctl", "list")

    def test_failed_kernel_reset_aborts_the_trial(self):
        with (
            patch.object(run.os, "sync") as sync,
            patch.object(Path, "read_text", return_value="Cached: 1024 kB\n"),
            patch.object(run, "run", side_effect=RuntimeError("denied")) as command,
            self.assertRaisesRegex(RuntimeError, "denied"),
        ):
            run.drop_kernel_caches()
        sync.assert_called_once_with()
        command.assert_called_once_with(
            None, "sudo", "/usr/sbin/sysctl", "-q", "-w", "vm.drop_caches=3"
        )


class TransferTest(unittest.TestCase):
    def test_only_the_matching_receive_phase_is_counted(self):
        events = [
            {
                "event": "start",
                "time": "2026-01-01T00:00:00Z",
                "argv": [
                    "git",
                    "fetch",
                    "--filter=blob:none",
                    "--depth=1",
                    "private-path",
                ],
            },
            {
                "event": "region_enter",
                "label": "Receiving objects",
                "time": "2026-01-01T00:00:04Z",
            },
            {"event": "data", "key": "total_bytes", "value": "1048576"},
            {"event": "data", "key": "total_objects", "value": "25"},
            {"event": "data", "key": "total_bytes", "value": "999", "sid": "other"},
            {"event": "region_leave", "label": "Receiving objects", "t_rel": 2.0},
            {"event": "data", "key": "total_bytes", "value": "333"},
        ]
        for event in events[1:]:
            event.update(category="progress")
            event.setdefault("sid", "main")
        line = "Receiving objects: 100% (25/25), 1.00 MiB | 512.00 KiB/s, done."
        value = transfer.receive_stats(events, "Receiving objects: 1%\r" + line)
        self.assertEqual(value["receive_ms"], 2000)
        self.assertEqual(value["before_receive_ms"], 4000)
        self.assertEqual(value["git_mib_per_s"], 0.5)
        self.assertEqual(value["total_bytes"], 2**20)
        self.assertEqual(value["fetch_flags"], ["--filter=blob:none", "--depth=1"])
        self.assertNotIn("private-path", json.dumps(value))
        with self.assertRaisesRegex(RuntimeError, "Missing Git receive rate"):
            transfer.receive_stats(events, line.replace("25/25", "20/20"))
        with self.assertRaisesRegex(RuntimeError, "Trace2"):
            transfer.receive_stats([], line)


class ReportTest(unittest.TestCase):
    def test_ignore_report_keeps_warnings_and_incomplete_samples(self):
        missing = {
            "first_ms": 820,
            "repeat_ms": 190,
            "local_after": 1,
            "ignore_read_warnings": 1,
        }
        cached = {
            "first_ms": 183,
            "repeat_ms": 181,
            "local_after": 2,
            "ignore_read_warnings": 0,
        }
        case = {
            "layout": "spread",
            "files": 10,
            "ignore_paths": ["a", "b"],
            "ignore_blobs": 2,
            "missing": [missing, cached],
            "cached": [cached, cached],
        }
        result = report.render(
            [
                {
                    "case": "status-ignores",
                    "revision": "abc",
                    "rounds": 1,
                    "ignores": [case],
                }
            ]
        )
        self.assertIn(
            "| Download needed | 2 | 501.5 / 820.0 | 185.5 / 190.0 | 1 | 1 |", result
        )
        self.assertIn(
            "| Already local | 2 | 183.0 / 183.0 | 181.0 / 181.0 | 2 | 0 |", result
        )

    def test_full_clone_report_uses_median_including_checkout(self):
        samples = [
            {
                "head": "abc",
                "bytes": 2**30,
                "transfer": {
                    "wall_ms": ms,
                    "receive_ms": 100,
                    "git_size": "1.00 MiB",
                    "total_bytes": 2**20,
                    "git_mib_per_s": 10,
                },
            }
            for ms in (8000, 3000, 2000)
        ]
        text = report.render([{"case": "full-clones", "runs": samples}])
        self.assertIn("| Median |  | 3.00 s | 1.00 GiB |", text)

    def test_changed_status_reports_clients_and_both_timings(self):
        clients = ("git", "partial", "eden")
        condition = {
            "files": 10,
            "directories": 1,
            "top_level": 1,
            "layout": "clustered",
        }
        data = {
            "case": "status-changes",
            "rounds": 1,
            "revision": "abc",
            "edits": [condition],
        }
        for key in clients:
            data[key] = {"clean": [5, 7]}
            condition[key] = {
                "after_edits": [1, 3],
                "repeat": [4, 6],
                "watch_sync": [1, 1],
            }
        result = report.render([data])
        for label in ("Full Git", "Partial Git", "EdenFS"):
            self.assertIn(
                f"| {label} | 1.0 | 2.0 / 3.0 | 5.0 / 6.0 | 1.0 / 1.0 |", result
            )
        data["fuse"] = {"ignore_read_warnings": 2}
        self.assertIn("2 ignore-file read warnings", report.render([data]))

    def test_backing_medians_exclude_depth_check_and_do_not_add_receive_time(self):
        rows = []
        for clone, mount, rate in [(5000, 2000, 3), (4000, 4000, 2), (8000, 1000, 1)]:
            transfer_data = {
                "git_mib_per_s": rate,
                "total_bytes": 2**30,
                "git_size": "1.00 GiB",
                "receive_ms": 1000,
                "main": "abc",
            }
            rows.append(
                {
                    "transfer": transfer_data,
                    "fetch": clone,
                    "checkout": mount,
                    "total_ms": clone + mount,
                    "bytes": 2**30,
                }
            )
        result = report.render(
            [
                {
                    "case": "eden-transfers",
                    "revision": "def",
                    "runs": rows,
                    "depth_check": {"wall_ms": 55},
                }
            ]
        )
        self.assertIn("2.00 MiB/s", result)
        self.assertIn("| Median | 5.00 s | 2.00 s | 8.00 s | 1.00 GiB |", result)

    def test_direct_jump_and_kernel_note(self):
        jump = [{"switch": 350, "read": 2}, {"switch": 100, "read": 1}]
        row = {
            "clone": 3000,
            "bytes": 200,
            "commits": 2,
            "current_blobs": 1,
            "historical_blobs": 1,
            "historical_missing": 1,
        }
        data = {
            "case": "full",
            "revision": "abc",
            "git_mode": "partial",
            "git": row,
            "eden": row,
            "kernel": "test",
            "git_version": "git version test-git",
            "switches": [
                {"distance": 10000, "git_pack_growth": 2**20, "git": jump, "eden": jump}
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "state/logs/edenfs.log"
            log.parent.mkdir(parents=True)
            log.write_text(
                "Speaking fuse protocol kernel=7.45, want=NO_OPEN_SUPPORT\n"
                "Mitigate kernel INVAL_ENTRY bug. Negative dentry TTL=0.\n"
            )
            data["fuse"] = run.fuse_stats(root, {"fuse.open_us.count": 1})
        self.assertEqual(data["fuse"]["wanted"], ["NO_OPEN_SUPPORT"])
        self.assertEqual(data["fuse"]["fuse.open_us.count"], 1)
        text = report.render([data])
        self.assertIn("disabled caching for missing names", text)
        self.assertIn("Git `test-git` · Linux `test`", text)
        self.assertIn("Direct first switch back 10,000 commits", text)
        self.assertIn("Git pack growth was 1.00 MiB", text)

    def test_build_order_cache_policy_and_legacy_report(self):
        sample = {
            "case": "build",
            "revision": "abc",
            "sha256": "sha",
            "outputs": 3,
            "tests": 4,
            "git": {"build": 2750},
            "eden": {"build": 3000},
        }
        legacy = report.render([sample])
        self.assertIn("Unrecorded", legacy)
        self.assertIn("retained", legacy)
        pairs = [
            dict(sample, cold_build=True, build_order=order)
            for order in (["eden", "git"], ["git", "eden"])
        ]
        text = report.render([{"case": "build", "revision": "abc", "pairs": pairs}])
        self.assertIn("| 1 | EdenFS | 2.75 s | 3.00 s | +0.25 s |", text)
        self.assertIn("| 2 | Git | 2.75 s | 3.00 s | +0.25 s |", text)
        self.assertIn("dropped before each build", text)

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
