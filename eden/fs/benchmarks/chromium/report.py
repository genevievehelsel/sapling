# This software may be used and distributed according to the terms of the
# GNU General Public License version 2.

"""Render benchmark JSON without needing a checkout or a running daemon."""

import math
from statistics import median


def p95(samples):
    return sorted(samples)[math.ceil(len(samples) * 0.95) - 1]


def seconds(ms):
    return f"{ms / 1000:.2f} s"


def size(n):
    return f"{n / 2**30:.2f} GiB" if n >= 2**30 else f"{n / 2**20:.2f} MiB"


def table(columns, rows):
    return "\n".join(
        [
            "| " + " | ".join(columns) + " |",
            "|---|" + "---:|" * (len(columns) - 1),
            *("| " + " | ".join(map(str, row)) + " |" for row in rows),
        ]
    )


def available(row):
    return (
        ", ".join(path.lstrip(":") for path, ok in row.get("offline", {}).items() if ok)
        or "Neither"
    )


def checkout(data, pair):
    if data["case"] in ("depth", "full", "bootstrap"):
        return table(
            ["Client", "Checkout", "Disk", "Offline probes"],
            [
                (
                    name,
                    seconds(sum(r.get(k, 0) for k in ("fetch", "checkout", "clone"))),
                    size(r["bytes"]),
                    available(r),
                )
                for name, r in pair
            ],
        )
    times = []
    for name, r in pair:
        fetch = r["fetch"] + r.get("trees", 0)
        total = fetch + r["checkout"] + r.get("prefetch", 0)
        times.append(
            (
                name,
                seconds(total),
                seconds(fetch),
                seconds(r["checkout"]),
                seconds(r["prefetch"]) if "prefetch" in r else "Included",
            )
        )
    return table(
        ["Client", "Total", "Metadata", "Checkout or mount", "Prefetch"], times
    )


TITLES = {
    "depth": "Clone at depth one",
    "full": "Clone with history",
    "paths": "Selected paths at depth one",
    "cone": "Selected directories at depth one",
    "history": "Selected paths with history",
    "switch": "Switch commits",
    "bootstrap": "Git bootstrap from the Google mirror",
    "build": "First build of base_unittests",
    "git-partial-variants": "Partial Git clones",
    "eden-transfers": "EdenFS backing clone downloads",
    "full-clones": "Full Git clones of the live main branch",
    "status-changes": "Status with tracked edits",
    "status-ignores": "EdenFS status with and without local ignore files",
}


def transfer_table(samples):
    return table(
        ["Phase", "Received bytes", "Git display", "Git rate", "Receive time"],
        [
            (
                label,
                f"{s['total_bytes']:,}" if "total_bytes" in s else "Unrecorded",
                s["git_size"],
                f"{s['git_mib_per_s']:.2f} MiB/s",
                seconds(s["receive_ms"]) if "receive_ms" in s else "Unrecorded",
            )
            for label, s in samples
        ],
    )


def partial_report(data):
    variants = [
        ("All branches", data["all-branches"]),
        ("One commit", data["depth-one"]),
    ]
    rows = []
    phases = []
    for label, row in variants:
        rows.append(
            [
                label,
                seconds(row["clone"]["wall_ms"]),
                size(row["metadata_bytes"]),
                seconds(row["checkout"]["wall_ms"]),
                seconds(row["total_ms"]),
                size(row["bytes"]),
            ]
        )
        phases.extend(
            [
                (label + " / metadata", row["clone"]),
                (label + " / checkout", row["checkout"]),
            ]
        )
    full = data["all-branches"]
    return [
        table(
            ["History", "Metadata", "Metadata disk", "Checkout", "Total", "Total disk"],
            rows,
        ),
        (
            f"Git fetched {full['remote_branches']:,} branches and {full['tags']:,} tags. "
            f"{full['matching_remote_tips']:,} of {full['advertised_branches']:,} advertised tips matched. "
            f"The clone contains {full['commits']:,} commits, including "
            f"{full['pinned_commits']:,} reachable from the pinned revision."
        ),
        (
            "The metadata-only phase leaves the working tree empty. "
            f"Both checkouts materialized {full['current_files']:,} files and symlinks "
            f"representing {full['current_blobs']:,} distinct blobs."
        ),
        transfer_table(phases),
    ]


def eden_transfer_report(data):
    samples = data["runs"]
    phases = [
        (f"Run {i} (`{row['transfer']['main'][:12]}`)", row["transfer"])
        for i, row in enumerate(samples, 1)
    ]
    times = [
        (row["fetch"], row["checkout"], row["total_ms"], row["bytes"])
        for row in samples
    ]
    rows = [[f"Run {i}", *values] for i, values in enumerate(times, 1)]
    rows.append(["Median", *(median(col) for col in zip(*times))])
    rate = median(s["git_mib_per_s"] for _, s in phases)
    received = median(s["total_bytes"] for _, s in phases)
    duration = median(s["receive_ms"] for _, s in phases)
    return [
        (
            f"Git reported a median rate of **{rate:.2f} MiB/s**. The median "
            f"pack size was **{size(received)}** and the median receive time "
            f"was **{seconds(duration)}**."
        ),
        transfer_table(phases),
        table(
            ["Trial", "Backing clone", "Mount", "Total", "Fresh disk"],
            [
                (label, seconds(fetch), seconds(mount), seconds(total), size(disk))
                for label, fetch, mount, total, disk in rows
            ],
        ),
        (
            "Each backing clone kept main's history with `blob:none`. The separate depth-one "
            "check verified one reachable commit with the same filter."
        ),
    ]


def full_clone_report(data):
    runs = data["runs"]
    rows = [
        [i, r["head"][:12], seconds(r["transfer"]["wall_ms"]), size(r["bytes"])]
        for i, r in enumerate(runs, 1)
    ]
    rows.append(
        [
            "Median",
            "",
            seconds(median(r["transfer"]["wall_ms"] for r in runs)),
            size(median(r["bytes"] for r in runs)),
        ]
    )
    return [
        table(["Run", "Main", "Clone and checkout", "Fresh disk"], rows),
        transfer_table([(f"Run {i}", r["transfer"]) for i, r in enumerate(runs, 1)]),
        "Each clone includes the default checkout. Receiving objects takes place inside the timer.",
    ]


def edited_status_report(data):
    labels = {"git": "Full Git", "partial": "Partial Git", "eden": "EdenFS"}

    def summary(samples):
        return f"{median(samples):.1f} / {p95(samples):.1f}"

    results = [
        (
            f"Median / p95 in milliseconds over {data['rounds'] * 2} cycles. "
            "Each cycle starts clean, appends a comment to tracked files, waits "
            "for Watchman and runs status twice. The first batch column shows "
            "the first observation included in the after-sync distribution. "
            "File edits and restoration are outside the timers. The Watchman "
            "barrier includes CLI startup and is timed separately."
        ),
        table(
            ["Clean checkout", "Median / p95 (ms)"],
            [(label, summary(data[key]["clean"])) for key, label in labels.items()],
        ),
    ]
    for case in data["edits"]:
        folders = case["directories"]
        areas = case["top_level"]
        results.append(
            f"### {case['files']:,} edits, {case['layout']} "
            f"({folders:,} parent {'directory' if folders == 1 else 'directories'}, "
            f"{areas} top-level {'directory' if areas == 1 else 'directories'})"
        )
        results.append(
            table(
                [
                    "Client",
                    "First batch (ms)",
                    "After sync (ms)",
                    "Repeat (ms)",
                    "Watchman sync alone (ms)",
                ],
                [
                    (
                        label,
                        f"{case[key]['after_edits'][0]:.1f}",
                        summary(case[key]["after_edits"]),
                        summary(case[key]["repeat"]),
                        summary(case[key]["watch_sync"]),
                    )
                    for key, label in labels.items()
                ],
            )
        )
    warnings = data.get("fuse", {}).get("ignore_read_warnings", 0)
    if warnings:
        results.append(
            f"The EdenFS daemon logged {warnings} ignore-file read warnings. "
            "Every status result still matched its expected paths."
        )
    return results


def ignore_report(data):
    results = [
        (
            f"Median / p95 in milliseconds over {data['rounds'] * 2} independent mounts per row. "
            "Edited source files were already local. The runner checked the nested "
            "ignore blobs before and after the first status with lazy fetching disabled. "
            "The last columns count trials with every blob local afterward and "
            "the total number of ignore-file read warnings."
        )
    ]
    for case in data["ignores"]:
        results.append(f"### {case['files']:,} edits, {case['layout']}")
        rows = []
        for key, label in (("missing", "Download needed"), ("cached", "Already local")):
            samples = case[key]
            first = [s["first_ms"] for s in samples]
            repeat = [s["repeat_ms"] for s in samples]
            rows.append(
                [
                    label,
                    len(case["ignore_paths"]),
                    f"{median(first):.1f} / {p95(first):.1f}",
                    f"{median(repeat):.1f} / {p95(repeat):.1f}",
                    sum(s["local_after"] == case["ignore_blobs"] for s in samples),
                    sum(s["ignore_read_warnings"] for s in samples),
                ]
            )
        results.append(
            table(
                [
                    "Nested `.gitignore`",
                    "Paths",
                    "First (ms)",
                    "Repeat (ms)",
                    "Complete",
                    "Warnings",
                ],
                rows,
            )
        )
    return results


def build_report(data):
    pairs = data.get("pairs", [data])
    rows = []
    for n, pair in enumerate(pairs, 1):
        order = pair.get("build_order")
        first = {"git": "Git", "eden": "EdenFS"}[order[0]] if order else "Unrecorded"
        git, eden = pair["git"]["build"], pair["eden"]["build"]
        rows.append(
            [n, first, seconds(git), seconds(eden), f"{(eden - git) / 1000:+.2f} s"]
        )
    ref = pairs[0]
    policy = (
        "Kernel caches were dropped before each build. The trial EdenFS daemon "
        "was restarted before each EdenFS build."
        if ref.get("cold_build")
        else "Kernel caches were retained. The second build may reuse shared dependency pages."
    )
    if len(pairs) % 2:
        policy += " The two clients did not run first equally often."
    return [
        f"One first build per client per pair. {policy}",
        table(["Pair", "First", "Git", "EdenFS", "EdenFS − Git"], rows),
        f"Verified {ref['outputs']:,} outputs and {ref['tests']:,} test names per pair.",
        f"Matching SHA-256 `{ref['sha256']}`",
    ]


def render(results):
    sections = ["# Git and EdenFS on Chromium"]
    for data in results:
        case = data["case"]
        sections.append(f"## {TITLES[case]}")
        if case != "full-clones":
            sections.append(f"Chromium `{data['revision']}`")
        if data.get("git_mode"):
            flags = (
                "--filter=blob:none"
                if data["git_mode"] == "partial"
                else "--single-branch --branch main"
            )
            sections.append(f"Git uses `{flags}`. Both clients keep commit history.")
        trial = data.get("pairs", [data])[0]
        if trial.get("git_version") and trial.get("kernel"):
            version = trial["git_version"].removeprefix("git version ")
            sections.append(f"Git `{version}` · Linux `{trial['kernel']}`")
        if case == "full-clones":
            sections.extend(full_clone_report(data))
            continue
        if case in ("git-partial-variants", "eden-transfers"):
            sections.extend(
                partial_report(data)
                if case == "git-partial-variants"
                else eden_transfer_report(data)
            )
            sections.append(
                "Git's receive time is part of the wall time. Rates cover "
                "compressed pack data during receipt, excluding protocol overhead."
            )
            continue
        if trial.get("fuse", {}).get("negative_ttl_mitigation"):
            sections.append(
                f"On Linux `{trial['kernel']}`, EdenFS disabled caching for missing names. "
                "Repeated attempts to find a missing header can require a new lookup each time."
            )
        if case == "status-changes":
            sections.extend(edited_status_report(data))
            continue
        if case == "status-ignores":
            sections.extend(ignore_report(data))
            continue
        if case == "switch":
            sections.append(
                f"Each median covers {2 * data['rounds']} switches, excluding the initial round trip."
            )
            sections.extend(switch_tables(data))
            continue
        if case == "build":
            sections.extend(build_report(data))
            continue
        pair = [("Git", data["git"]), ("EdenFS", data["eden"])]
        if "paths" in data:
            sections.append(
                f"{data['paths']:,} paths, {data['blobs']:,} distinct Git blobs."
            )
        sections.append(checkout(data, pair[:1] if case == "bootstrap" else pair))
        if case == "full" and "switches" in data:
            row = data["git"]
            jump = data["switches"][0]
            sections.append(
                f"### Direct first switch back {jump['distance']:,} commits"
            )
            sections.append(
                f"Git had {row['commits']:,} commits and {row['current_blobs']:,} distinct current blobs. "
                f"Of {row['historical_blobs']:,} blobs unique to the older snapshot, "
                f"{row['historical_missing']:,} were absent before the switch. "
                f"Git pack growth was {jump['git_pack_growth'] / 2**20:.2f} MiB."
            )
            rows = []
            for key, label in (("git", "Git"), ("eden", "EdenFS")):
                backward, forward = jump[key]
                rows.append(
                    [
                        label,
                        seconds(backward["switch"]),
                        f"{backward['read']:.3f} ms",
                        seconds(forward["switch"]),
                    ]
                )
            sections.append(
                table(["Client", "Switch back", "First read", "Return"], rows)
            )
        if case == "bootstrap":
            row = data["git"]
            sections.append(
                f"Mirror setup took {seconds(row['mirror'])}. "
                f"The cache accounts for {size(row['cache_bytes'])} of the total."
            )
            continue
        if "staged" in data:
            sections.append(
                "Status includes hook outputs and dependency directories."
                if data["staged"]
                else "Status uses a fresh checkout without hooks."
            )
        for phase in ("clean", "dirty"):
            if phase not in data["git"]:
                continue
            label = "clean" if phase == "clean" else "one untracked file"
            sections.append(f"### Status, {label} ({data['rounds'] * 2} warm checks)")
            if case == "cone":
                r = data["git"]
                sections.append(
                    f"Git median with sparse index {seconds(median(r['sparse_index']))}. "
                    f"Converting to a full index took {seconds(r['convert'])}. "
                    "Warm samples use the full index."
                )
            rows = []
            for name, row in pair:
                values = row[phase]
                stats = [row[phase + "_first"], median(values), p95(values)]
                if phase == "clean":
                    stats.insert(0, row["watch"])
                rows.append([name, *(f"{ms:.1f} ms" for ms in stats)])
            columns = ["Client"] + (["Watch"] if phase == "clean" else [])
            sections.append(table(columns + ["First", "Median", "p95"], rows))
    return "\n\n".join(sections) + "\n"


def switch_tables(data):
    sections = []
    for change in data["switches"]:
        suffix = " after loading the working set" if change["active"] else ""
        unit = "commit" if change["distance"] == 1 else "commits"
        sections.append(
            f"### {change['distance']:,} {unit}, {change['changed']:,} changed paths{suffix}"
        )
        if "git_missing" in change:
            sections.append(
                f"Git lacked {change['git_missing']:,} destination blobs before this jump. "
                f"Pack growth was {change['git_pack_growth'] / 2**20:.2f} MiB."
            )
        rows = []
        medians = {}
        for key, name in (("git", "Git"), ("eden", "EdenFS")):
            first = change[key][0]
            warm = [r["switch"] for r in change[key] if r["round"]]
            medians[key] = median(warm)
            stats = [
                medians[key],
                p95(warm),
                first["switch"],
                first["switch"] + first["read"],
            ]
            rows.append(
                [
                    name,
                    *(f"{s:.1f} ms" for s in stats),
                    f"{first['read']:.3f} ms",
                    "yes" if first["present"] else "no",
                ]
            )
        sections.append(
            f"Git median / EdenFS median = {medians['git'] / medians['eden']:.1f}×"
        )
        sections.append(
            table(
                [
                    "Client",
                    "Median",
                    "p95",
                    "First switch",
                    "First + read",
                    "First read",
                    "Already local",
                ],
                rows,
            )
        )
    read = data["readback"]
    sections.append(
        f"### Read {read['common']:,} common files, {read['changed']:,} changed"
    )
    sections.append(
        f"Before prefetch, {read['missing']:,} changed blobs were absent from the EdenFS store."
    )
    for direction, label in (("older", "Older"), ("return", "Return")):
        rows = []
        for key, name in (("git", "Git"), ("eden", "EdenFS")):
            r = read[direction][key]
            rows.append(
                [
                    name,
                    *(f"{r[k]:.1f} ms" for k in ("switch", "prefetch", "read")),
                    f"{sum(r.values()):.1f} ms",
                ]
            )
        sections.append(table([label, "Switch", "Prefetch", "Read", "Total"], rows))
    return sections
