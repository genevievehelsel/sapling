# This software may be used and distributed according to the terms of the
# GNU General Public License version 2.

"""Capture Git's receive phase independently of the command's wall time."""

import json
import os
import re
import shlex
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path


def receive_stats(events, output):
    # Git can also report progress for local packing and delta resolution.
    # Keep the byte counter from the receiving region of the same process.
    active = {}
    receives = []
    fetch_flags = []
    start = None
    fetch_one = None
    for event in events:
        if start is None and event["event"] == "start":
            start = event["time"]
        if event["event"] == "region_leave" and event.get("label") == "fetch-one":
            fetch_one = event["t_rel"] * 1000
        if event["event"] == "start" and "fetch" in event["argv"]:
            fetch_flags.extend(
                arg
                for arg in event["argv"]
                if arg.startswith(("--filter=", "--depth="))
            )
        if event.get("category") != "progress":
            continue
        sid = event["sid"]
        if event.get("label") == "Receiving objects":
            if event["event"] == "region_enter":
                active[sid] = {"started": event["time"]}
            elif event["event"] == "region_leave":
                sample = active.pop(sid)
                sample["receive_ms"] = event["t_rel"] * 1000
                receives.append(sample)
        elif sid in active and event.get("key") in ("total_bytes", "total_objects"):
            active[sid][event["key"]] = int(event["value"])

    if len(receives) != 1 or "total_bytes" not in receives[0]:
        raise RuntimeError(
            "Expected a single Git Trace2 receive phase with byte counts"
        )
    result = receives[0]
    if start:
        delta = datetime.fromisoformat(result["started"]) - datetime.fromisoformat(
            start
        )
        result["before_receive_ms"] = delta.total_seconds() * 1000
    if fetch_one is not None:
        result["fetch_one_ms"] = fetch_one
    for line in output.splitlines():
        match = re.fullmatch(
            r"Receiving objects:\s+100% \((\d+)/\d+\), (.+?) \| ([\d.]+) ([KMG]iB)/s, done\.",
            line.strip(),
        )
        if match and int(match[1]) == result["total_objects"]:
            scale = {"KiB": 1 / 1024, "MiB": 1, "GiB": 1024}
            result["git_size"] = match[2]
            result["git_mib_per_s"] = float(match[3]) * scale[match[4]]
            result["fetch_flags"] = fetch_flags
            return result
    raise RuntimeError("Missing Git receive rate for the traced pack")


def measure(cwd, store, *command):
    # The terminal enables progress for sl's child Git and lazy checkout
    # fetches. Time only the requested command, inside the terminal.
    packs = store / "objects/pack"
    existing = set(packs.glob("*.pack"))
    with tempfile.TemporaryDirectory() as scratch:
        trace = Path(scratch) / "trace.jsonl"
        elapsed = Path(scratch) / "seconds"
        cmd = ["/usr/bin/time", "-f", "%e", "-o", str(elapsed), *command]
        proc = subprocess.run(
            ["script", "-qefc", shlex.join(cmd), "/dev/null"],
            cwd=cwd,
            env=dict(
                os.environ,
                LC_ALL="C",
                TERM="dumb",
                GIT_TERMINAL_PROMPT="0",
                GIT_TRACE2_EVENT=str(trace),
                GIT_PROGRESS_DELAY="0",
            ),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )
        if proc.returncode:
            raise RuntimeError(f"Transfer failed in {cwd}\n{proc.stdout[-1000:]}")
        # Raw traces can include private paths and arguments. Save only metrics.
        with trace.open() as lines:
            stats = receive_stats(map(json.loads, lines), proc.stdout)
        stats["wall_ms"] = float(elapsed.read_text()) * 1000

    new = set(packs.glob("*.pack")) - existing
    stats["pack_bytes"] = max((p.stat().st_size for p in new), default=0)
    # Git's progress counter can finish one byte short of the final file.
    if abs(stats["pack_bytes"] - stats["total_bytes"]) > 1:
        raise RuntimeError(f"Trace2 byte count and stored pack disagree in {cwd}")
    return stats
