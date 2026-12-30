#!/usr/bin/env python3
# This software may be used and distributed according to the terms of the
# GNU General Public License version 2.

"""Measure Git and Sapling/EdenFS on the same Chromium snapshot on Linux."""

import argparse
import hashlib
import json
import os
import platform
import resource
import shutil
import subprocess
import tempfile
import time
import urllib.request
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from itertools import zip_longest
from pathlib import Path

from report import render
from transfer import measure

UPSTREAM = "https://github.com/chromium/chromium.git"
FORK = "https://github.com/genevievehelsel/chromium.git"
BASE = "34b49351fd0dcfb9c648a8c75bed833ffb25d465"
BUILD = "6d99440702f52e0a4bc0a443c010df327f7c6d16"
PROFILE_BLOB = "522af35c5fc79548c80ea455e11aa4781f97118d"
DEPS_BLOB = "ef60d93564fdf7dc1cb29b143b6c103c5c91bb3c"
CLIENTS = ("git", "eden")
TRANSFER_CASES = ("git-partial-variants", "eden-transfers", "full-clones")
CASES = (
    "depth",
    "full",
    "paths",
    "cone",
    "history",
    "switch",
    "bootstrap",
    "build",
    "status-changes",
    "status-ignores",
    *TRANSFER_CASES,
)
TUNED = """[blobcache]
cache-size = "134217728"
[treecache]
bypass-glob-and-prefetch = false
[thrift]
prefetch-blob-batch-size = "1024"
[fuse]
busy-poll = "0us"
"""


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def timed(call, *args, **kwargs):
    start = time.perf_counter_ns()
    result = call(*args, **kwargs)
    return (time.perf_counter_ns() - start) / 1e6, result


def run(cwd, *args, stdin=None):
    proc = subprocess.run(
        args, cwd=cwd, input=stdin, text=True, capture_output=True, check=False
    )
    if proc.returncode:
        raise RuntimeError(
            f"{args} failed in {cwd}\n{proc.stdout[-500:]}\n{proc.stderr[-1500:]}"
        )
    return proc.stdout.strip()


def disk(*dirs):
    # A single invocation counts hard links only once. Never walk the FUSE tree.
    return int(run(dirs[0], "du", "-csB1", *dirs).splitlines()[-1].split()[0])


def manifest(filename, oid):
    url = f"https://raw.githubusercontent.com/genevievehelsel/chromium/{BUILD}"
    with urllib.request.urlopen(
        f"{url}/tools/linux/edenfs/{filename}", timeout=60
    ) as response:
        data = response.read().decode()
    check(
        run(None, "git", "hash-object", "--stdin", stdin=data) == oid,
        f"Unexpected manifest content for {filename}",
    )
    return data.splitlines()


def cone_dirs(paths):
    # Selecting a child already includes the files in its parents.
    parents = {Path(p).parent for p in paths if "/" in p}
    return sorted(map(str, parents.difference(a for p in parents for a in p.parents)))


def lines(items):
    return "".join(f"{item}\n" for item in items)


def patterns(paths):
    # Both Git's non-cone rules and EdenFS glob patterns need literal names.
    return lines("".join("\\" + c if c in "\\[*?" else c for c in p) for p in paths)


def inventory(repo, revision, selected):
    wanted = set(selected)
    tree = run(repo, "git", "--no-lazy-fetch", "ls-tree", "-rz", revision)
    result = {}
    for entry in tree.rstrip("\0").split("\0"):
        meta, name = entry.split("\t", 1)
        if name in wanted:
            _, kind, oid = meta.split()
            check(kind == "blob", f"Unexpected gitlink {name}")
            result[name] = oid
    return result


def local(repo, ids):
    # A normal cat-file may itself download missing objects.
    query = sorted(set(ids))
    result = run(
        repo,
        "git",
        "--no-lazy-fetch",
        "cat-file",
        "--batch-check=%(objecttype)",
        stdin=lines(query),
    )
    return sum(line == "blob" for line in result.splitlines())


def offline(repo):
    return {
        name: bool(local(repo, [f"{BASE}{name}"]))
        for name in (":README.md", "~1000:DEPS")
    }


def fetch_trees(repo, url):
    # History tests fetch commits, then just the tree for the chosen snapshot.
    commit = run(repo, "git", "--no-lazy-fetch", "cat-file", "commit", BASE)
    tree = commit.splitlines()[0].split()[1]
    run(
        repo,
        "git",
        "-c",
        "fetch.negotiationAlgorithm=noop",
        "fetch",
        "--no-tags",
        "--no-write-fetch-head",
        "--filter=blob:none",
        url,
        tree,
    )


def sparse_checkout(src, paths, cone):
    if cone:
        flags = ["--cone", "--sparse-index"]
        rules = lines(cone_dirs(paths))
    else:
        flags = ["--no-cone", "--no-sparse-index"]
        rules = patterns("/" + path for path in paths)
    run(src, "git", "sparse-checkout", "set", *flags, "--stdin", stdin=rules)
    run(src, "git", "checkout", "--quiet", "--detach", BASE)


def history_checkout(root, row, source, mode):
    """Keep the measured partial clone's first switch out of later trials."""
    src = root / "src"
    if mode == "partial" and source:
        src.mkdir()
        run(root, "cp", "-a", "--reflink=auto", source, src / ".git")
        run(src, "git", "--no-lazy-fetch", "checkout-index", "--all", "--index")
        return

    flags = []
    if mode == "partial":
        flags = ["--filter=blob:none", f"--revision={BASE}"]
    elif mode == "single-branch":
        flags = ["--single-branch", "--branch", "main"]
    if source:
        flags.append("--shared")
    row["fetch"], _ = timed(
        run, root, "git", "clone", "-n", *flags, source or UPSTREAM, "src"
    )
    row["checkout"], _ = timed(run, src, "git", "checkout", "--quiet", "--detach", BASE)


def git_checkout(root, case, row, paths, source, mode=None):
    src = root / "src"
    if case in ("full", "switch") or (case == "build" and mode):
        history_checkout(root, row, source, mode)
        if case == "build":
            # Fetch only the build helper delta from the pinned Chromium fork.
            run(src, "git", "remote", "set-url", "origin", FORK)
            flags = ["--filter=blob:none"] if mode == "partial" else []
            run(
                src,
                "git",
                "fetch",
                "--no-tags",
                "--no-recurse-submodules",
                f"--negotiation-tip={BASE}",
                *flags,
                "origin",
                BUILD,
            )
            run(src, "git", "switch", "--quiet", "--detach", BUILD)
    elif case in ("depth", "build"):
        url, rev = (FORK, BUILD) if case == "build" else (UPSTREAM, BASE)
        row["clone"], _ = timed(
            run, root, "git", "clone", "--depth=1", f"--revision={rev}", url, "src"
        )
    else:
        filter_flags = (
            ["--filter=tree:0"]
            if case == "history"
            else ["--depth=1", "--filter=blob:none"]
        )
        row["fetch"], _ = timed(
            run,
            root,
            "git",
            "clone",
            "-n",
            *filter_flags,
            f"--revision={BASE}",
            UPSTREAM,
            "src",
        )
        if case == "history":
            row["trees"], _ = timed(fetch_trees, src, UPSTREAM)
        row["checkout"], _ = timed(sparse_checkout, src, paths, case == "cone")
    row["bytes"] = disk(src)
    if case == "full" and mode == "partial":
        # Save before the direct jump downloads historical blobs. Do not
        # include the copy in the checkout time or size.
        run(root, "cp", "-a", "--reflink=auto", src / ".git", root / "seed.git")
    check(
        run(src, "git", "rev-parse", "HEAD") == (BUILD if case == "build" else BASE),
        "Git revision mismatch",
    )


def eden_checkout(root, case, row, stack, history_build=False, seed=None):
    backing = root / "backing"
    store = backing / ".sl/store/git"
    home = root / "home"
    home.mkdir()
    os.environ.update(
        EDENFSCTL_CONFIG_DIR=str(root / "state"), EDENFSCTL_HOME_DIR=str(home)
    )
    url, rev = (FORK, BUILD) if case == "build" else (UPSTREAM, BASE)
    tuned = case in ("paths", "cone", "history", "build")
    (home / ".edenrc").write_text(TUNED if tuned else "")
    if seed:
        run(root, "cp", "-a", "--reflink=auto", seed, backing)
    elif case == "eden-transfers":
        row["transfer"] = sapling_transfer(root, store, depth_one=False)
        row["fetch"] = row["transfer"]["wall_ms"]
        row["backing_bytes"] = disk(backing)
    elif case in ("full", "switch"):
        row["fetch"], _ = timed(
            run,
            root,
            "sl",
            "clone",
            "--git",
            "-U",
            "--config",
            "git.shallow=true",
            url,
            "backing",
        )
    else:
        run(root, "sl", "init", "--git", "backing")
        run(root, "sl", "-R", "backing", "config", "--local", "paths.default", url)
        if case == "build":
            # Keep any Sapling file cache private to this fresh backing store.
            run(
                root,
                "sl",
                "-R",
                "backing",
                "config",
                "--local",
                "remotefilelog.cachepath",
                root / "hgcache",
            )
        option = "git.filter=tree:0" if case == "history" else "git.depth=1"
        if history_build:
            option = "git.filter=blob:none"
        # Request only the pinned commit, without adding the moving main tip.
        row["fetch"], _ = timed(
            run,
            root,
            "sl",
            "-R",
            "backing",
            "pull",
            "--config",
            "git.shallow=true",
            "--config",
            option,
            "--config",
            "remotenames.selectivepulldefault=master",
            "-r",
            rev,
        )
        if case == "history":
            row["trees"], _ = timed(fetch_trees, store, url)
    run(store, "git", "config", "gc.autoPackLimit", "8192")

    def stop():
        if (root / "state/pid").is_file():
            run(root, "edenfsctl", "stop")

    stack.callback(stop)
    row["checkout"], _ = timed(
        run,
        root,
        "edenfsctl",
        "--home-dir",
        home,
        "clone",
        "--rev",
        rev,
        "backing",
        "src",
    )
    check((root / "state/pid").is_file(), "Expected a private EdenFS daemon")
    row["bytes"] = disk(backing, root / "state")
    check(
        run(root / "src", "sl", "log", "-r", ".", "-T", "{node}") == rev,
        "EdenFS revision mismatch",
    )
    return store


def prefetch(src, paths):
    filename = src.parent / "patterns.txt"
    filename.write_text(patterns(paths))
    return timed(run, src, "edenfsctl", "prefetch", "--pattern-file", filename)[0]


def selection(case, git, eden, store, paths, data):
    entries = (
        run(git, "git", "ls-files", "--stage", "-t", "-z").rstrip("\0").split("\0")
    )
    # Cone mode also exposes gitlinks. They have no blob in the parent tree.
    visible = sorted(
        item.split("\t", 1)[1]
        for item in entries
        if item.startswith("H ") and not item.startswith("H 160000 ")
    )
    if case == "cone":
        check(
            len(visible) == 59357 and set(paths) <= set(visible),
            "Unexpected cone selection",
        )
        data["directories"] = len(cone_dirs(paths))
    else:
        check(visible == paths, "Sparse checkout differs from the requested paths")
    objects = inventory(git, BASE, visible)
    count = len(set(objects.values()))
    check(
        len(objects) == len(visible) and count == (55217 if case == "cone" else 8839),
        "Unexpected profile contents",
    )
    data.update(paths=len(visible), blobs=count)
    check(local(git, objects.values()) == count, "Incomplete Git checkout")
    data["eden"]["already_local"] = local(store, objects.values())
    check(data["eden"]["already_local"] < count, "Profile was already populated")
    data["eden"]["prefetch"] = prefetch(eden, visible)
    check(local(store, objects.values()) == count, "Incomplete EdenFS prefetch")


def clock(src):
    msg = json.dumps(["clock", str(src), {"sync_timeout": 120000}])
    result = json.loads(run(src, "watchman", "-j", stdin=msg + "\n"))
    check("clock" in result, str(result))


def watch(src, client, stack):
    (src / ".watchmanconfig").write_text('{"ignore_dirs":["out"]}\n')
    if client == "git":
        with (src / ".git/info/exclude").open("a") as ignore:
            ignore.write("\n/.watchmanconfig\n")
        hook = src / ".git/hooks/fsmonitor-watchman.sample"
        check(os.access(hook, os.X_OK), f"Missing executable hook {hook}")
        run(src, "git", "config", "core.fsmonitor", hook)
        run(src, "git", "config", "core.untrackedCache", "true")
    else:
        ignore = src.parent / "watchman.ignore"
        ignore.write_text(".watchmanconfig\n")
        run(src, "sl", "config", "--local", "ui.ignore.watchman", ignore)
    ms, response = timed(run, src, "watchman", "watch-project", src)
    result = json.loads(response)
    check(result.get("watch") == str(src), f"Expected an independent watch: {result}")
    stack.callback(run, src.parent, "watchman", "watch-del", src)
    expected = "inotify" if client == "git" else "eden"
    check(result.get("watcher") == expected, f"Expected {expected}: {result}")
    return ms + timed(clock, src)[0]


PROBE = "chromium-benchmark-untracked"


def status(src, client, dirty=False, modified=None):
    cmd = "git" if client == "git" else "sl"
    ms, output = timed(run, src, cmd, "status")
    if modified:
        # Validate the same plain status output that was timed. Use simple
        # ASCII paths so Git's quoting rules cannot change a filename.
        lines = output.splitlines()
        if client == "git":
            lines = [line for line in lines if line.startswith("\t")]
            prefix = "\tmodified:"
        else:
            prefix = "M "
        reported = {
            line[len(prefix) :].strip() for line in lines if line.startswith(prefix)
        }
        check(
            len(lines) == len(modified) and reported == modified,
            f"{cmd} status did not report exactly the edited files",
        )
    elif dirty:
        check(PROBE in output, f"{cmd} did not report the probe")
    elif client == "git":
        check("working tree clean" in output, output[:500])
    else:
        check(not output, output[:500])
    return ms


def edit_sets(paths, count):
    """Select neighboring C++ sources and one file per unrelated directory."""
    cluster = "third_party/blink/renderer/core/"
    siblings = defaultdict(list)
    spread = {}
    for path in sorted(paths):
        parent = path.rpartition("/")[0]
        if parent.startswith(cluster):
            if "/" not in parent.removeprefix(cluster):
                siblings[parent].append(path)
        elif parent:
            spread.setdefault(parent, path)

    # Fill the largest sibling directories first. For the other set, cycle
    # through top-level directories before taking another file from any one.
    nearby = sorted(siblings, key=lambda name: (-len(siblings[name]), name))
    clustered = [name for d in nearby for name in siblings[d]][:count]
    by_root = defaultdict(list)
    for name in spread.values():
        by_root[name.split("/", 1)[0]].append(name)
    scattered = [p for group in zip_longest(*by_root.values()) for p in group if p][
        :count
    ]
    check(len(clustered) == len(scattered) == count, "Not enough eligible C++ sources")
    return {"clustered": clustered, "spread": scattered}


EDIT = b"\n// Status benchmark edit\n"


@contextmanager
def edited_files(src, paths, sizes):
    # Only touch files in the new trial checkout. Keep writes, synchronization,
    # restoration and cleanliness checks outside the two status timers.
    edited = []
    try:
        for name in paths:
            path = src / name
            with path.open("r+b") as f:
                check(f.seek(0, os.SEEK_END) == sizes[name], f"Changed input: {name}")
                f.write(EDIT)
            edited.append(name)
        yield
    finally:
        for name in edited:
            with (src / name).open("r+b") as f:
                f.seek(sizes[name])
                check(f.read() == EDIT, f"Unexpected edit in {name}")
                f.truncate(sizes[name])


def edit_sample(src, client, paths, sizes):
    with edited_files(src, paths, sizes):
        sync_ms, _ = timed(clock, src)
        expected = set(paths)
        first = status(src, client, modified=expected)
        repeat = status(src, client, modified=expected)
    clock(src)
    status(src, client)
    return first, repeat, sync_ms


def edit_paths(git):
    tree = run(git, "git", "--no-lazy-fetch", "ls-tree", "-rz", BASE)
    eligible = (
        line.split("\t", 1)[1]
        for line in tree.split("\0")
        if line.startswith("100644 blob ")
        and line.endswith(".cc")
        and line.isascii()
        and '"' not in line
        and "\\" not in line
    )
    return edit_sets(eligible, 1000)


def changed_status(root, data, args):
    roots = {k: root / k / "src" for k in ("git", "partial", "eden")}
    for src in roots.values():
        src.parent.mkdir()
    git, partial, eden = roots.values()
    data["shared_full_objects"] = args.git_source is not None
    print("Preparing full Git and partial Git", flush=True)
    git_checkout(git.parent, "switch", data["git"], None, args.git_source)
    data["partial"] = {}
    git_checkout(partial.parent, "switch", data["partial"], None, None, "partial")
    _, older, probe = JUMPS[-1]
    check_transfer_store(partial / ".git", False)
    check(
        run(partial, "git", "config", "remote.origin.partialclonefilter")
        == "blob:none",
        "Expected a blobless partial clone",
    )
    check(local(git, [f"{older}:{probe}"]) == 1, "Full Git lacks history")
    check(
        local(partial, [f"{older}:{probe}"]) == 0,
        "Partial Git already has old contents",
    )
    sets = edit_paths(git)
    paths = sorted(sets["clustered"] + sets["spread"])
    print("Preparing EdenFS and verifying edit inputs", flush=True)
    with ExitStack() as stack:
        store = eden_checkout(eden.parent, "switch", data["eden"], stack)
        data["prefetch_ms"] = prefetch(eden, paths)
        ids = inventory(git, BASE, paths)
        check(
            local(store, ids.values()) == len(set(ids.values())), "Missing edit inputs"
        )
        sizes = {}
        for path in paths:
            check(
                all((src / path).resolve() == src / path for src in roots.values()),
                f"Expected regular file: {path}",
            )
            content = (git / path).read_bytes()
            check(
                all((src / path).read_bytes() == content for src in (partial, eden)),
                f"Different contents at {path}",
            )
            sizes[path] = len(content)
        clients = [("git", "git"), ("partial", "git"), ("eden", "eden")]
        for key, client in clients:
            src = roots[key]
            data[key]["watch"] = watch(src, client, stack)
            data[key]["first_clean"] = status(src, client)
            data[key]["clean"] = []
        data["paths"] = sets
        cases = [{"layout": layout, "files": n} for n in (10, 1000) for layout in sets]
        for case in cases:
            selected = sets[case["layout"]][: case["files"]]
            case["directories"] = len({p.rsplit("/", 1)[0] for p in selected})
            case["top_level"] = len({p.split("/", 1)[0] for p in selected})
            for key in roots:
                case[key] = {"after_edits": [], "repeat": [], "watch_sync": []}
        data["edits"] = cases
        for _ in range(2 * args.rounds):
            for key, client in clients:
                data[key]["clean"].append(status(roots[key], client))
            clients = clients[1:] + clients[:1]
        for i in range(2 * args.rounds):
            print(f"Edit cycle {i + 1} of {2 * args.rounds}", flush=True)
            for case in cases:
                selected = sets[case["layout"]][: case["files"]]
                for key, client in clients:
                    first, repeat, sync_ms = edit_sample(
                        roots[key], client, selected, sizes
                    )
                    case[key]["after_edits"].append(first)
                    case[key]["repeat"].append(repeat)
                    case[key]["watch_sync"].append(sync_ms)
                clients = clients[1:] + clients[:1]
            cases = cases[1:] + cases[:1]
        data["fuse"] = fuse_stats(
            eden.parent,
            json.loads(
                run(eden, "edenfsctl", "debug", "thrift", "--json", "getCounters")
            ),
        )


def ancestor_ignores(paths):
    # The clean status can already read the repository's root ignore file.
    return {
        str(parent / ".gitignore")
        for name in paths
        for parent in Path(name).parents
        if parent != Path(".")
    }


def ignore_sample(root, seed, paths, sizes, ids, cached):
    # A visit to one edited directory must not warm another trial.
    trial = Path(tempfile.mkdtemp(dir=root))
    src = trial / "src"
    with ExitStack() as stack:
        store = eden_checkout(trial, "status-ignores", {}, stack, seed=seed)
        for name in paths:
            check(
                len((src / name).read_bytes()) == sizes[name], "Unexpected edit input"
            )
        watch(src, "eden", stack)
        status(src, "eden")
        with edited_files(src, paths, sizes):
            clock(src)
            expected = len(ids) if cached else 0
            before = local(store, ids)
            check(before == expected, "Unexpected .gitignore cache state before status")
            first = status(src, "eden", modified=set(paths))
            after = local(store, ids)
            repeat = status(src, "eden", modified=set(paths))
        clock(src)
        status(src, "eden")
    warnings = fuse_stats(trial, {}).get("ignore_read_warnings", 0)
    check(not src.is_mount(), "Trial mount still active")
    shutil.rmtree(trial)
    return {
        "first_ms": first,
        "repeat_ms": repeat,
        "local_before": before,
        "local_after": after,
        "ignore_read_warnings": warnings,
    }


def ignore_status(root, data, rounds):
    missing = root / "missing"
    cached = root / "cached"
    missing.mkdir()
    cached.mkdir()
    print("Preparing two EdenFS stores with identical edit inputs", flush=True)
    with ExitStack() as stack:
        store = eden_checkout(missing, "switch", {}, stack)
        sets = edit_paths(store)
        files = sorted(sets["clustered"] + sets["spread"])
        ignores = inventory(store, BASE, ancestor_ignores(files))
        prefetch(missing / "src", files + [".gitignore", ".gitmodules"])
        sizes = {p: len((missing / "src" / p).read_bytes()) for p in files}
        check(local(store, ignores.values()) == 0, "Nested ignore files already local")
    with ExitStack() as stack:
        store = eden_checkout(
            cached, "status-ignores", {}, stack, seed=missing / "backing"
        )
        prefetch(cached / "src", sorted(ignores))
        check(
            local(store, ignores.values()) == len(set(ignores.values())),
            "Failed to prefetch nested ignore files",
        )

    data["paths"] = sets
    cases = []
    for count in (10, 1000):
        for layout, paths in sets.items():
            names = sorted(ancestor_ignores(paths[:count]) & ignores.keys())
            check(names, "Expected nested ignore files")
            cases.append(
                {
                    "files": count,
                    "layout": layout,
                    "ignore_paths": names,
                    "ignore_blobs": len({ignores[p] for p in names}),
                    "missing": [],
                    "cached": [],
                }
            )
    data["ignores"] = cases
    for i in range(2 * rounds):
        print(f"Ignore cycle {i + 1} of {2 * rounds}", flush=True)
        for case in cases:
            paths = sets[case["layout"]][: case["files"]]
            ids = {ignores[p] for p in case["ignore_paths"]}
            for seed in (missing, cached) if i % 2 == 0 else (cached, missing):
                sample = ignore_sample(
                    root, seed / "backing", paths, sizes, ids, seed == cached
                )
                case[seed.name].append(sample)
                print(
                    f"{case['files']} {case['layout']} {seed.name}: "
                    f"{sample['first_ms']:.2f} ms, "
                    f"{sample['local_before']} to {sample['local_after']} local blobs",
                    flush=True,
                )
        cases = cases[1:] + cases[:1]


def stage_status_inputs(roots, deps):
    # Match the filesystem after the private build mounts go away. The mounted
    # trees have disappeared, leaving empty directories and generated files.
    check(run(deps, "git", "rev-parse", "HEAD") == BASE, "Incorrect DEPS checkout")
    external = manifest("dependencies.txt", DEPS_BLOB)
    for src in roots.values():
        (src / "out").mkdir()
        for name in external:
            dest = src / name
            source = deps / name
            check(
                source.exists()
                and source.resolve() == source
                and dest.resolve() == dest,
                f"Unexpected dependency path: {name}",
            )
            if source.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
                check(not any(dest.iterdir()), f"Nonempty dependency path: {name}")
            else:
                check(not dest.exists(), f"Refusing to replace {name}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, dest)
        clock(src)


def statuses(case, roots, data, rounds):
    for phase in ("clean", "dirty"):
        for client, src in roots.items():
            if phase == "dirty":
                (src / PROBE).touch(exist_ok=False)
                clock(src)
            row = data[client]
            row[phase] = []
            row[phase + "_first"] = status(src, client, phase == "dirty")
        if case == "cone":
            git = roots["git"]
            data["git"]["sparse_index"] = [
                status(git, "git") for _ in range(2 * rounds)
            ]
            # sparse-checkout writes to config.worktree, which overrides .git/config.
            index = git / ".git/index"
            data["git"]["sparse_bytes"] = index.stat().st_size
            run(git, "git", "config", "--worktree", "index.sparse", "false")
            data["git"]["convert"] = status(git, "git")
            data["git"]["full_bytes"] = index.stat().st_size
            check(
                data["git"]["full_bytes"] > data["git"]["sparse_bytes"],
                "The sparse index did not expand",
            )
        for i in range(2 * rounds):
            for client in reversed(CLIENTS) if i % 2 else CLIENTS:
                data[client][phase].append(
                    status(roots[client], client, phase == "dirty")
                )
        if case != "full":
            break
    if case == "full":
        for client, src in roots.items():
            (src / PROBE).unlink()
            clock(src)
            status(src, client)


# Each file changed in the given jump and is unique to that first-read test.
JUMPS = [
    (
        1,
        "94a921d8c491274c1ef381cc0eeaa311e9ef33a5",
        "chrome/browser/resources/settings/ai_page/agents_page.css",
    ),
    (
        100,
        "f0085e10be04ad6a392f9fced3ff0fedaf5c00ec",
        "ash/display/screen_ash_unittest.cc",
    ),
    (
        1000,
        "3ef357acf46b47b3204d4e369c5ea7c811c22c23",
        "ash/app_list/views/app_list_view_pixeltest.cc",
    ),
    (10000, "6aa6fccc8d9722da0ef6581a92c489e459ac4429", "agents/presubmit_support.py"),
]


def move(src, client, rev):
    if client == "git":
        command = ("git", "switch", "--quiet", "--detach", rev)
        identify = ("git", "rev-parse", "HEAD")
    else:
        command = ("sl", "goto", "--quiet", rev)
        identify = ("sl", "log", "-r", ".", "-T", "{node}")
    ms, _ = timed(run, src, *command)
    check(run(src, *identify) == rev, f"{client} did not reach {rev}")
    return ms


def read_files(src, paths):
    return [(src / path).read_bytes() for path in paths]


def readback(roots, store, older, current, previous):
    common = sorted(current.keys() & previous.keys())
    changed = [p for p in common if current[p] != previous[p]]
    ids = [previous[p] for p in changed]
    result = {
        "common": len(common),
        "changed": len(changed),
        "missing": len(set(ids)) - local(store, ids),
    }
    for rev, direction, order in [
        (older, "older", CLIENTS),
        (BASE, "return", CLIENTS[::-1]),
    ]:
        reference = None
        result[direction] = {}
        for client in order:
            src = roots[client]
            switch = move(src, client, rev)
            fetch = prefetch(src, common) if client == "eden" else 0
            ms, content = timed(read_files, src, common)
            if reference is not None:
                check(content == reference, "Working set bytes differ")
            reference = content
            result[direction][client] = {
                "switch": switch,
                "prefetch": fetch,
                "read": ms,
            }
            clock(src)
            if rev == BASE:
                status(src, client)
    check(local(store, ids) == len(set(ids)), "Missing changed blobs after read")
    return result


def snapshot_blobs(git, rev):
    output = run(
        git,
        "git",
        "--no-lazy-fetch",
        "ls-tree",
        "-r",
        "--format=%(objecttype) %(objectname)",
        rev,
    )
    return [line[5:] for line in output.splitlines() if line.startswith("blob ")]


def snapshot_probe(git, row):
    """Count the older snapshot's unique content without fetching it."""
    current = set(snapshot_blobs(git, BASE))
    older = set(snapshot_blobs(git, JUMPS[-1][1])) - current
    check(local(git, current) == len(current), "Incomplete current snapshot")
    row.update(
        commits=int(run(git, "git", "--no-lazy-fetch", "rev-list", "--count", BASE)),
        remote_branches=run(
            git, "git", "for-each-ref", "--format=%(refname)", "refs/remotes"
        ).splitlines(),
        tags=len(run(git, "git", "tag", "--list").splitlines()),
        current_blobs=len(current),
        historical_blobs=len(older),
        historical_missing=len(older) - local(git, older),
    )


def pack_bytes(git):
    return sum(p.stat().st_size for p in (git / ".git/objects/pack").glob("*.pack"))


def switches(roots, store, paths, rounds, data, *, direct=False):
    git, eden = roots.values()
    for client, src in roots.items():
        status(src, client)
    current = {} if direct else inventory(git, BASE, paths)
    check(len(current) == len(paths), "Missing working set at base")
    data["switches"] = []
    jumps = JUMPS[-1:] if direct else JUMPS + JUMPS[-1:]
    for index, (distance, older, path) in enumerate(jumps):
        active = index == len(JUMPS)
        if active:
            data["initial_prefetch"] = prefetch(eden, paths)
            check(
                read_files(git, paths) == read_files(eden, paths),
                "Initial read differs",
            )
        print(f"Switching to {older[:12]}, working set loaded: {active}", flush=True)
        check(
            run(git, "git", "rev-parse", f"{BASE}~{distance}") == older,
            "Unexpected first-parent history",
        )
        changes = run(
            git,
            "git",
            "--no-lazy-fetch",
            "diff",
            "--raw",
            "--no-abbrev",
            "--no-renames",
            BASE,
            older,
        )
        changed = [line.lstrip(":").split()[:4] for line in changes.splitlines()]
        changed = [entry for entry in changed if "160000" not in entry[:2]]
        destinations = {e[3] for e in changed if e[1] != "000000"}
        case = {
            "distance": distance,
            "changed": len(changed),
            "git_missing": len(destinations) - local(git, destinations),
            "older": older,
            "path": path,
            "active": active,
            "git": [],
            "eden": [],
        }
        data["switches"].append(case)
        # Reading a reference blob before timing would warm up partial Git.
        expected = {
            rev: run(git, "git", "--no-lazy-fetch", "rev-parse", f"{rev}:{path}")
            for rev in (older, BASE)
        }
        before = pack_bytes(git)
        for i in range(rounds + 1):
            reverse = (i + (1 if active else index)) % 2
            for client in reversed(CLIENTS) if reverse else CLIENTS:
                src = roots[client]
                for rev in (older, BASE):
                    ms = move(src, client, rev)
                    oid = expected[rev]
                    repo = git if client == "git" else store
                    present = bool(local(repo, [oid]))
                    delay, content = timed((src / path).read_bytes)
                    blob = hashlib.sha1(
                        f"blob {len(content)}\0".encode() + content
                    ).hexdigest()
                    check(
                        blob == oid and local(repo, [oid]) == 1,
                        f"Incorrect read at {rev}",
                    )
                    if client == "git" and i == 0 and rev == older:
                        case["git_pack_growth"] = pack_bytes(git) - before
                        check(
                            local(git, destinations) == len(destinations),
                            "Missing Git blobs after switching",
                        )
                    case[client].append(
                        {
                            "switch": ms,
                            "read": delay,
                            "present": present,
                            "revision": rev,
                            "round": i,
                        }
                    )
                    clock(src)
                # At the older revision, sl status downloads .gitmodules.
                # Check cleanliness only after returning to the starting point.
                status(src, client)
    if direct:
        return
    previous = inventory(git, older, paths)
    data["readback"] = readback(roots, store, older, current, previous)


def bootstrap(root, data):
    # Let depot_tools do the original source sync but stop at the root solution.
    # A missing deps_file falls back to Chromium's DEPS, hence the empty file.
    (root / "root-only.DEPS").touch()
    cache = root / "cache"
    url = "https://chromium.googlesource.com/chromium/src.git"
    solution = {"name": "src", "url": url, "deps_file": "../root-only.DEPS"}
    spec = f"solutions = [{solution!r}]\ncache_dir = {str(cache)!r}\ncache_mode = 'bootstrap'"
    run(root, "gclient", "config", "--spec", spec)
    trace = root / "trace.json"
    env = dict(
        os.environ, GIT_CACHE_PATH=str(cache), GIT_CACHE_BOOTSTRAP_CONCURRENCY="4"
    )
    with (root / "sync.log").open("w") as log:
        subprocess.run(
            [
                "gclient",
                "sync",
                "--nohooks",
                "-j",
                "6",
                "--revision",
                f"src@{BASE}",
                "--trace-file",
                trace,
            ],
            cwd=root,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=True,
        )
    events = json.loads(trace.read_text())["traceEvents"]
    durations = {e["name"]: e["dur"] / 1000 for e in events if e.get("ph") == "X"}
    src = root / "src"
    check(run(src, "git", "rev-parse", "HEAD") == BASE, "Wrong bootstrap revision")
    check(
        "gs://chromium-git-cache/" in (root / "sync.log").read_text(),
        "No Chromium cache download in sync.log",
    )
    data["git"]["offline"] = offline(src)
    data["git"].update(
        clone=durations["git: src"],
        mirror=durations["git._UpdateMirrorIfNotContains"],
        cache_bytes=disk(cache),
        bytes=disk(cache, src),
    )


def restart_eden(src):
    root = src.parent
    pid = root / "state/pid"
    check(run(root, "edenfsctl", "list") == str(src), "Expected only the trial mount")
    before = int(pid.read_text())
    run(root, "edenfsctl", "stop")
    run(root, "edenfsctl", "--home-dir", root / "home", "start")
    after = int(pid.read_text())
    check(
        before != after and run(root, "edenfsctl", "list") == str(src),
        "Trial EdenFS daemon did not restart",
    )
    check(
        run(src, "sl", "log", "-r", ".", "-T", "{node}") == BUILD,
        "Unexpected revision after restart",
    )
    return {"before": before, "after": after}


def drop_kernel_caches():
    def snapshot():
        return {
            line.split(":")[0]: int(line.split()[1])
            for line in Path("/proc/meminfo").read_text().splitlines()
            if line.startswith(("Cached:", "SReclaimable:"))
        }

    os.sync()
    before = snapshot()
    run(None, "sudo", "/usr/sbin/sysctl", "-q", "-w", "vm.drop_caches=3")
    return {"before": before, "after": snapshot()}


def builds(roots, deps, data, order, cold, stack):
    data["build_order"] = list(order)
    data["cold_build"] = cold
    reference = None
    for client in order:
        src = roots[client]
        if cold and client == "eden":
            print("Restarting the private EdenFS daemon", flush=True)
            data[client]["daemon_pid"] = restart_eden(src)
        data[client]["watch"] = watch(src, client, stack)
        if cold:
            print(f"Dropping host kernel caches before {client}", flush=True)
            data[client]["kernel_cache_kib"] = drop_kernel_caches()
        print(f"Building on {client}", flush=True)
        log = src.parent / "build.log"
        with log.open("w") as out:
            subprocess.run(
                ["tools/linux/edenfs/build_with_deps.sh", deps],
                cwd=src,
                env=dict(os.environ, JOBS="16"),
                stdout=out,
                stderr=subprocess.STDOUT,
                check=True,
            )
        # The helper times prefetch through linking, excluding dependency setup.
        output = log.read_text()
        check(" remote:0 cache:0 " in output, f"Check local build statistics in {log}")
        elapsed = next(
            line for line in output.splitlines() if line.startswith("First build: ")
        )
        data[client]["build"] = float(elapsed.split()[2]) * 1000
        outdir = src.parent / "products/Default"
        sha = hashlib.sha256((outdir / "base_unittests").read_bytes()).hexdigest()
        outputs = {
            tuple(row.split("\t")[3:5])
            for row in (outdir / ".ninja_log").read_text().splitlines()
            if not row.startswith("#")
        }
        listing = run(outdir, "./base_unittests", "--gtest_list_tests")
        names = [row.split("  #")[0] for row in listing.splitlines()]
        if reference is not None:
            check(
                reference == (sha, outputs, names), "Build outputs or test lists differ"
            )
        reference = sha, outputs, names
    data.update(
        sha256=sha,
        outputs=len(outputs),
        tests=sum(name.startswith("  ") for name in names),
    )


def fuse_stats(root, counts):
    keys = ("lookup", "getattr", "read", "open", "opendir")
    stats = {
        f"fuse.{name}_us.count": counts.get(f"fuse.{name}_us.count") for name in keys
    }
    stats["fuse.open_failure.sum"] = counts.get("fuse.open_failure.sum")
    log = root / "state/logs/edenfs.log"
    if log.is_file():
        with log.open(errors="replace") as lines:
            for line in lines:
                if "Speaking fuse protocol kernel=" in line and ", want=" in line:
                    stats["wanted"] = line.split(", want=")[-1].split()
                if "Mitigate kernel INVAL_ENTRY bug. Negative dentry TTL=0." in line:
                    stats["negative_ttl_mitigation"] = True
                if "error reading ignore file:" in line:
                    stats["ignore_read_warnings"] = (
                        stats.get("ignore_read_warnings", 0) + 1
                    )
    return stats


def check_transfer_store(store, depth_one):
    check(
        not os.environ.get("GIT_ALTERNATE_OBJECT_DIRECTORIES"),
        "Unexpected environment alternates",
    )
    check(not (store / "objects/info/alternates").exists(), "Unexpected shared objects")
    shallow = run(store, "git", "rev-parse", "--is-shallow-repository")
    check(shallow == str(depth_one).lower(), f"Unexpected history depth in {store}")


def partial_transfers(root, depth_one):
    root.mkdir()
    src = root / "src"
    store = src / ".git"
    flags = ["--depth=1", f"--revision={BASE}"] if depth_one else []
    advertised = {}
    if not depth_one:
        for line in run(root, "git", "ls-remote", "--heads", UPSTREAM).splitlines():
            tip, name = line.split()
            advertised[name.removeprefix("refs/heads/")] = tip
    clone = measure(
        root,
        store,
        "git",
        "clone",
        "--progress",
        "--filter=blob:none",
        "--no-checkout",
        *flags,
        UPSTREAM,
        "src",
    )
    metadata_bytes = disk(store)
    check_transfer_store(store, depth_one)
    check(
        run(src, "git", "config", "--get", "remote.origin.partialclonefilter")
        == "blob:none",
        "Git did not use the requested partial clone filter",
    )
    check(local(src, [f"{BASE}:README.md"]) == 0, "File content was already present")
    checkout = measure(src, store, "git", "checkout", "--progress", "--detach", BASE)
    total_bytes = disk(src)
    check(run(src, "git", "rev-parse", "HEAD") == BASE, "Git revision mismatch")
    branches = {}
    refs = run(
        src,
        "git",
        "for-each-ref",
        "--format=%(objectname) %(refname:strip=3) %(symref)",
        "refs/remotes/origin",
    )
    for line in refs.splitlines():
        parts = line.split()
        if len(parts) == 2:  # Exclude the symbolic origin/HEAD.
            branches[parts[1]] = parts[0]
    if not depth_one:
        check(
            run(src, "git", "config", "remote.origin.fetch")
            == "+refs/heads/*:refs/remotes/origin/*",
            "Expected the all-branches refspec",
        )
    commits = int(
        run(src, "git", "--no-lazy-fetch", "rev-list", "--count", "--all", "HEAD")
    )
    check(not depth_one or commits == 1, "Expected a single commit")
    blobs = snapshot_blobs(src, BASE)
    distinct = set(blobs)
    check(local(src, distinct) == len(distinct), "Missing current file contents")
    check(
        not run(src, "git", "--no-lazy-fetch", "status", "--porcelain"),
        "Dirty checkout",
    )
    return {
        "clone": clone,
        "checkout": checkout,
        "metadata_bytes": metadata_bytes,
        "bytes": total_bytes,
        "total_ms": clone["wall_ms"] + checkout["wall_ms"],
        "remote_branches": len(branches),
        "advertised_branches": len(advertised),
        "matching_remote_tips": sum(
            branches.get(k) == v for k, v in advertised.items()
        ),
        "tags": len(run(src, "git", "tag", "--list").splitlines()),
        "commits": commits,
        "pinned_commits": int(
            run(src, "git", "--no-lazy-fetch", "rev-list", "--count", BASE)
        ),
        "main": branches.get("main"),
        "current_files": len(blobs),
        "current_blobs": len(distinct),
        "offline": offline(src),
    }


def sapling_transfer(root, store, depth_one):
    flags = ["--config", "git.depth=1"] if depth_one else []
    sample = measure(
        root,
        store,
        "sl",
        "clone",
        "--git",
        "-U",
        "--config",
        "git.shallow=true",
        *flags,
        UPSTREAM,
        "backing",
    )
    check_transfer_store(store, depth_one)
    expected = {"--filter=blob:none"}
    if depth_one:
        expected.add("--depth=1")
    check(set(sample["fetch_flags"]) == expected, "Unexpected Sapling fetch flags")
    sample["main"] = run(store, "git", "rev-parse", "refs/remotes/remote/main")
    return sample


def eden_transfers(root, count):
    rows = []
    for i in range(1, count + 1):
        print(f"Backing clone {i} of {count}", flush=True)
        trial = root / f"run-{i}"
        trial.mkdir()
        row = {}
        with ExitStack() as stack:
            store = eden_checkout(trial, "eden-transfers", row, stack)
            row["offline"] = offline(store)
            _, older, path = JUMPS[-1]
            check(
                run(store, "git", "--no-lazy-fetch", "cat-file", "-t", older)
                == "commit",
                "Missing history in backing store",
            )
            row["older_blob_present"] = bool(local(store, [f"{older}:{path}"]))
            row["total_ms"] = row["fetch"] + row["checkout"]
        rows.append(row)
    # This separate flag check is excluded from the full-history medians.
    trial = root / "depth-check"
    trial.mkdir()
    store = trial / "backing/.sl/store/git"
    depth = sapling_transfer(trial, store, depth_one=True)
    check(
        run(store, "git", "--no-lazy-fetch", "rev-list", "--count", depth["main"])
        == "1",
        "Depth-one Sapling clone retained extra history",
    )
    check(
        local(store, [f"{depth['main']}:README.md"]) == 0, "Unexpected README contents"
    )
    return {"runs": rows, "depth_check": depth}


def full_clones(root, count):
    # Match a normal clone, including checkout of the live default branch.
    # Each run owns its temporary tree. Keep the samples between downloads.
    rows = []
    for i in range(1, count + 1):
        print(f"Full Git clone {i} of {count}", flush=True)
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            src = Path(tmp) / "src"
            sample = measure(
                tmp, src / ".git", "git", "clone", "--progress", UPSTREAM, "src"
            )
            check_transfer_store(src / ".git", False)
            check(
                run(src, "git", "config", "remote.origin.fetch")
                == "+refs/heads/*:refs/remotes/origin/*",
                "Expected all branches",
            )
            check(
                "remote.origin.partialclonefilter"
                not in run(src, "git", "config", "--name-only", "--list"),
                "Unexpected partial clone",
            )
            row = {
                "transfer": sample,
                "head": run(src, "git", "rev-parse", "HEAD"),
                "bytes": disk(src),
                "git_bytes": disk(src / ".git"),
                "tags": len(run(src, "git", "tag", "--list").splitlines()),
                "remote_branches": sum(
                    not line.endswith("/HEAD")
                    for line in run(
                        src,
                        "git",
                        "for-each-ref",
                        "--format=%(refname)",
                        "refs/remotes/origin",
                    ).splitlines()
                ),
            }
            check(
                not run(src, "git", "--no-lazy-fetch", "status", "--porcelain"),
                "Unexpected changes in full clone",
            )
            (root / f"run-{i}.json").write_text(json.dumps(row, indent=2) + "\n")
            rows.append(row)
    return rows


def benchmark(root, case, args, order=CLIENTS):
    mode = args.git_mode
    data = {
        "git_mode": mode,
        "started": datetime.now(UTC).isoformat(),
        "case": case,
        "revision": BUILD if case == "build" else BASE,
        "time_unit": "ms",
        "kernel": platform.release(),
        "git_version": run(root, "git", "--version"),
    }
    if case == "full-clones":
        del data["revision"]  # Each live clone records its own HEAD.
        data["runs"] = full_clones(root, args.transfer_runs)
        return data
    if case == "git-partial-variants":
        for name in ("all-branches", "depth-one"):
            print(f"Partial Git clone: {name}", flush=True)
            data[name] = partial_transfers(root / name, name == "depth-one")
        return data
    data["sapling_version"] = run(root, "sl", "--version")
    if case == "eden-transfers":
        data.update(eden_transfers(root, args.transfer_runs))
        return data
    data.update(rounds=args.rounds, git={}, eden={})
    data["watchman_version"] = run(root, "watchman", "--version")
    if case == "status-changes":
        changed_status(root, data, args)
        return data
    if case == "status-ignores":
        ignore_status(root, data, args.rounds)
        return data
    if case == "bootstrap":
        bootstrap(root, data)
        return data
    paths = (
        manifest("base_unittests.txt", PROFILE_BLOB)
        if case in ("paths", "cone", "history", "switch")
        else None
    )
    roots = {k: root / k / "src" for k in CLIENTS}
    for src in roots.values():
        src.parent.mkdir()
    git, eden = roots.values()
    with ExitStack() as stack:
        source = args.git_source if case == "switch" else None
        full = args.output.resolve() / "full.json"
        if (
            (case == "switch" or (case == "build" and mode))
            and not source
            and full.is_file()
        ):
            check(
                json.loads(full.read_text()).get("git_mode") == mode,
                "Use a separate results directory per Git mode",
            )
            source = (
                full.parent / "full/git" / ("seed.git" if mode == "partial" else "src")
            )
        print(f"{case}: preparing Git", flush=True)
        git_checkout(git.parent, case, data["git"], paths, source, mode)
        print(f"{case}: preparing EdenFS", flush=True)
        history_build = case == "build" and bool(mode)
        store = eden_checkout(eden.parent, case, data["eden"], stack, history_build)
        shallow = case in ("paths", "depth", "cone", "build") and not history_build
        for repo in (git, store):
            flag = run(repo, "git", "rev-parse", "--is-shallow-repository")
            check(flag == str(shallow).lower(), f"Unexpected history depth in {repo}")
        if case in ("paths", "cone", "history"):
            selection(case, git, eden, store, paths, data)
        if case in ("full", "depth"):
            data["git"]["offline"] = offline(git)
            data["eden"]["offline"] = offline(store)
            data["eden"]["du"] = json.loads(
                run(eden, "edenfsctl", "du", "--json", eden)
            )
        if case != "build":
            for client, src in roots.items():
                data[client]["watch"] = watch(src, client, stack)
        if case in ("paths", "cone", "history"):
            data["staged"] = bool(args.deps_src)
            if args.deps_src:
                stage_status_inputs(roots, args.deps_src)
        print(f"{case}: measuring Git and EdenFS", flush=True)
        if case == "switch":
            switches(roots, store, paths, args.rounds, data)
        elif case == "build":
            if mode:
                ids = inventory(
                    git,
                    BUILD,
                    (git / "tools/linux/edenfs/base_unittests.txt")
                    .read_text()
                    .splitlines(),
                )
                check(
                    len(set(ids.values())) == 8839 and local(git, ids.values()) == 8839,
                    "Git build checkout lacks profile blobs",
                )
                data["eden"]["local_before_build"] = local(store, ids.values())
                before = pack_bytes(git)
            builds(roots, args.deps_src, data, order, args.cold_build, stack)
            if mode:
                data["git"]["build_pack_growth"] = pack_bytes(git) - before
        else:
            statuses(case, roots, data, args.rounds)
            if case == "full" and mode:
                snapshot_probe(git, data["git"])
                switches(roots, store, [], 0, data, direct=True)
        counts = json.loads(
            run(eden, "edenfsctl", "debug", "thrift", "--json", "getCounters")
        )
        data["counters"] = {
            k: v
            for k, v in counts.items()
            if k.startswith("store.sapling.") and k.endswith(".sum")
        }
        data["fuse"] = fuse_stats(eden.parent, counts)
    return data


def build_pairs(root, args):
    first = CLIENTS if args.build_order == "git-first" else CLIENTS[::-1]
    pairs = []
    for i in range(args.build_pairs):
        order = first if i % 2 == 0 else first[::-1]
        trial = root
        if args.build_pairs > 1:
            trial = root / f"pair-{i + 1}"
            trial.mkdir()
        print(f"Build pair {i + 1}: {order[0]} then {order[1]}", flush=True)
        sample = benchmark(trial, "build", args, order)
        if args.build_pairs == 1:
            return sample
        (trial / "result.json").write_text(json.dumps(sample, indent=2) + "\n")
        if pairs:
            check(
                pairs[0]["sha256"] == sample["sha256"], "Binaries differ between pairs"
            )
        pairs.append(sample)
    return {
        "case": "build",
        "revision": BUILD,
        "git_mode": pairs[0].get("git_mode"),
        "pairs": pairs,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="directory for trials and results")
    parser.add_argument("cases", nargs="+", choices=(*CASES, "report"))
    parser.add_argument(
        "--transfer-runs",
        type=int,
        default=3,
        help="fresh downloads for eden-transfers or full-clones (default: 3)",
    )
    parser.add_argument(
        "--git-mode",
        choices=("partial", "single-branch"),
        help="full-history Git variant for full, switch and build",
    )
    parser.add_argument(
        "--rounds", type=int, default=10, help="round trips per distance"
    )
    parser.add_argument(
        "--build-order",
        choices=("git-first", "eden-first"),
        default="git-first",
        help="first pair's compilation order",
    )
    parser.add_argument(
        "--build-pairs",
        type=int,
        default=1,
        help="fresh build pairs with alternating order (default: 1)",
    )
    parser.add_argument(
        "--cold-build",
        action="store_true",
        help="restart the trial daemon and use sudo to drop host-wide kernel caches before each build",
    )
    parser.add_argument(
        "--git-source",
        type=Path,
        help="local full Git source for switch or status-changes",
    )
    parser.add_argument(
        "--deps-src",
        type=Path,
        help="synced src for builds and post-hook sparse status",
    )
    args = parser.parse_args()
    output = args.output.resolve()
    if args.rounds < 1:
        parser.error("rounds must be positive")
    if args.transfer_runs < 1:
        parser.error("transfer-runs must be positive")
    if args.git_mode and (
        args.git_source or set(args.cases) - {"full", "switch", "build", "report"}
    ):
        parser.error("--git-mode uses its own source for full, switch and build")
    if args.build_pairs < 1:
        parser.error("build-pairs must be positive")
    if args.cold_build and "build" not in args.cases:
        parser.error("--cold-build requires the build case")
    if "build" in args.cases and not args.deps_src:
        parser.error("build requires --deps-src and uses sudo systemd-run")
    if args.deps_src:
        args.deps_src = args.deps_src.resolve()
        if run(args.deps_src, "git", "rev-parse", "HEAD") != BASE:
            parser.error(f"--deps-src must be synced to {BASE}")
    if args.git_source:
        args.git_source = args.git_source.resolve()
    output.mkdir(parents=True, exist_ok=True)
    report = output / "report.md"
    if report.exists() and not report.read_text().startswith(
        "# Git and EdenFS on Chromium\n"
    ):
        parser.error("Use a dedicated results directory")
    os.environ.update(LC_ALL="C.UTF-8", DEPOT_TOOLS_UPDATE="0", DEPOT_TOOLS_METRICS="0")
    for case in args.cases:
        if case != "report":
            if case not in ("git-partial-variants", "full-clones"):
                _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
                if hard != resource.RLIM_INFINITY and hard < 131072:
                    parser.error("Increase the hard open-file limit to at least 131072")
                resource.setrlimit(resource.RLIMIT_NOFILE, (131072, hard))
            root = output / case
            if root.exists() or (output / f"{case}.json").exists():
                parser.error(f"Use a fresh directory for {case}")
            root.mkdir()
            data = (
                build_pairs(root, args)
                if case == "build"
                else benchmark(root, case, args)
            )
            with (output / f"{case}.json").open("x") as f:
                json.dump(data, f, indent=2)
                f.write("\n")
        result = [
            json.loads((output / f"{key}.json").read_text())
            for key in CASES
            if (output / f"{key}.json").exists()
        ]
        report.write_text(render(result))
        print(report, flush=True)


if __name__ == "__main__":
    main()
