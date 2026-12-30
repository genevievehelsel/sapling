# Git and EdenFS on Chromium

Run the same Chromium workloads with Git and Sapling on Linux. Start with
`paths` to compare how long it takes to make the same 10,006 files available
offline. It also measures `git status` and `sl status` with Watchman.

## Quick start

Use a Linux x86-64 host with Python 3.11 or newer, GNU coreutils, Git with
`clone --revision` and `--no-lazy-fetch`, Watchman with the Eden watcher,
and a working EdenFS FUSE installation. Run as a regular user. Put `git`,
`sl`, `edenfsctl` and `watchman` on `PATH`. Git's executable
`fsmonitor-watchman.sample` hook and Perl are required. Set the hard open-file
limit to at least 131,072. For a custom install, export `EDENFS_PRIVHELPER_PATH`
before starting the harness.

From this directory, choose an unused location outside any checkout or
Watchman root, on native storage. The quick start needs network access and
about a gigabyte of space.

```sh
results="$HOME/chromium-trial"
python3 run.py "$results" paths
cat "$results/report.md"
```

Each case leaves its checkouts, raw samples in `<case>.json` and a combined
`report.md`. Timings in JSON are milliseconds and disk sizes are allocated
bytes. Run `python3 run.py "$results" report` to regenerate the Markdown
from the JSON files alone. Use a new directory to repeat a case.

## Pick a workload

| Case | What the harness measures |
|---|---|
| `depth` | Fresh depth-one clones, disk use and status |
| `full` | Clones with history, disk use, status when clean and with one untracked file |
| `paths` | Depth-one sparse Git and EdenFS prefetch by exact filename |
| `cone` | The same selection expanded to Git cone mode, including sparse and full index status |
| `history` | Exact paths with commit history, fetching commits and snapshot trees separately |
| `switch` | Four first-parent jumps, first reads, repeated switches and working-set readback |
| `bootstrap` | Git-only source checkout from Google's prepacked Chromium mirror |
| `build` | First local build of `base_unittests`, including EdenFS prefetch |
| `git-partial-variants` | Partial Git metadata and checkout separately, for all branches and for one commit |
| `eden-transfers` | Repeated Sapling backing downloads, EdenFS mounts and a depth-one flag check |
| `full-clones` | Repeated default Git clones, including checkout of live main |
| `status-changes` | Clean status and tracked edits in full Git, partial Git and EdenFS |
| `status-ignores` | First EdenFS status with nested ignore files missing or already local |

**Budget for the full suite.** A full Git clone alone used about 73 GiB
and took nearly an hour on the reference host. Allow several hours and
roughly 150 GiB for the original cases below, plus space for the dependency
checkout. The harness runs the requested cases sequentially and retains
kernel caches by default. Keep the machine idle during comparisons.

For `bootstrap` and `build`, install
[depot_tools and the Linux build prerequisites](https://github.com/chromium/chromium/blob/34b49351fd0dcfb9c648a8c75bed833ffb25d465/docs/linux/build_instructions.md).
For `build`, follow [Prepare dependencies once](https://github.com/genevievehelsel/chromium/blob/6d99440702f52e0a4bc0a443c010df327f7c6d16/tools/linux/edenfs/README.md#1-prepare-dependencies-once)
in a separate trusted checkout and export `DEPS_SRC` as the absolute path
to its `src`. Use simple paths without spaces. The build helper uses GNU
time and `sudo systemd-run` to mount dependency directories read-only
and put outputs on native storage. Compilation runs as your own user.
Only the explicitly selected `build` case invokes sudo.

```sh
python3 run.py "$HOME/chromium-suite" \
  full depth paths cone history switch bootstrap build --deps-src "$DEPS_SRC"
```

* For `paths`, `cone` and `history`, pass `--deps-src` to match the status
  workload after build preparation. After the checkout and prefetch timers
  stop, the harness copies the 12 generated files and creates the 193 empty
  dependency directories left after private mounts disappear. These paths
  can trigger expansion of Git's sparse index. Without this flag, status
  runs on fresh checkouts. The report distinguishes the two conditions.
* For `switch`, the harness creates an independent Git working tree. It
  borrows local objects from the same run's `full` case or a full clone
  supplied with `--git-source /path/to/src`. Keep that source in place.
  Without either source it downloads a full clone. EdenFS always uses a
  new backing store with history.
* Use `--rounds 1` for a short functional check. The default is ten round
  trips per distance and twenty warm status samples per condition.

## Measure status with tracked edits

```sh
python3 run.py "$HOME/chromium-edits" status-changes --git-source /path/to/full/src
```

The runner creates separate working trees at the pinned Chromium commit.
`--git-source` lets the full Git checkout borrow local objects. The source
working tree is never edited. Without it the runner downloads a full clone.
Partial Git keeps the pinned commit's ancestry using `--filter=blob:none`.
EdenFS keeps main's history and prefetches the selected files before timing.

* **Clustered.** Ten files in one directory, then 1,000 files in five
  sibling directories under `third_party/blink/renderer/core`.
* **Spread.** One file per directory. The ten-file sample spans ten
  top-level directories. The larger sample spans 41.

Every client starts with identical contents. Each batch appends the same
comment to existing, unstaged `.cc` files. After Watchman synchronizes,
the runner times a plain `git status` or `sl status` and immediately times
a second invocation with no further edits. Each timer includes process
startup, requests made by the command itself and capturing its output.
The runner checks the reported paths, removes only its appended bytes
and verifies clean status before repeating. It rotates client and layout
order. The default is 20 samples for each timing per client and layout.

The first check measures command latency once the edits are visible.
Running status immediately after a save can also involve waiting for the
watcher. The report lists the explicit Watchman synchronization time
separately, including the cost of starting its CLI. File writes and
resetting the working trees are outside the timers. See
`status-changes.json` for the selected paths and individual samples.

Check the first batch as well as the median and p95. The runner
prefetches the edited files, but the first visit to a directory can
also fetch a missing `.gitignore`. With 20 samples, nearest-rank p95
excludes the single slowest observation. The report flags ignore-file
read warnings found in the daemon log.

## Separate first-use ignore file downloads

```sh
python3 run.py "$HOME/chromium-ignores" status-ignores
```

This EdenFS-only case repeats the same edit layouts on fresh mounts.
It prepares two backing stores from the same full-history clone. Both
have the edited source contents and root `.gitignore` locally.
Use a short output path so the trial daemon's Unix socket path fits
within the Linux length limit.

* **Download needed** starts without the nested `.gitignore` blobs from
  the edited files' parent directories and ancestors.
* **Already local** starts with those blobs prefetched in the backing
  store. A new daemon still has to load the rules.

The runner alternates which condition runs first. It checks the required
objects with Git lazy fetching disabled just before the first status
and again before the repeat. The timers include any downloads initiated
by `sl status`. They exclude setup, edits, explicit Watchman synchronization
and object checks. The JSON records how many distinct ignore blobs were
local before and after the first call. The report counts complete trials
and ignore-file read warnings separately.

Use a filesystem with copy-on-write file cloning, such as Btrfs, to avoid
copying the entire backing store for every sample. The default is 20
independent mounts per row (160 total). Each temporary trial is removed
after its daemon stops. Use `--rounds 1` for two samples per row.
The full and partial Git working trees in `status-changes` already
contain the tracked ignore files.

## Repeat the default Git clone

```sh
python3 run.py "$HOME/chromium-clones" full-clones --transfer-runs 3
```

This times `git clone --progress` from GitHub with normal branch and tag
selection, full history and the default checkout. Each run records its own
main commit. The tip can move between runs. As with the transfer cases,
install GNU time and util-linux `script`. The timer includes receiving
objects, resolving deltas and writing the working tree. Cleanup and
allocated disk measurements run after the timer stops. The runner saves
each sample before removing its temporary clone to reclaim space for the
next download. Budget enough disk for a full clone at a time.

## Reproduce the download and partial checkout tables

Run these two cases in a fresh output directory. Allow roughly 40 GiB
for both with the default three backing clones. They use GNU time
(`/usr/bin/time`) and util-linux `script` on Linux. Neither requires
Watchman or Chromium build dependencies. The Git-only case also works
without Sapling or EdenFS.

```sh
results="$HOME/chromium-transfers"
python3 run.py "$results" git-partial-variants eden-transfers
cat "$results/report.md"
```

* **`git-partial-variants`** uses `--filter=blob:none --no-checkout` with
  Git's usual branch and tag selection, then repeats with `--depth=1`
  and the pinned revision. It measures metadata time and disk use before
  checkout. It then checks out the same revision in both clones and
  verifies that every current blob is local with lazy fetching disabled.
  This separates the time to obtain metadata from the time to make the
  whole working tree available offline. The earlier `--git-mode partial`
  fetches only the ancestry of the pinned commit.
* **`eden-transfers`** runs `sl clone --git -U --config git.shallow=true`
  three times in new directories and measures each private mount at the
  pinned commit. The runner verifies that each fetch used `blob:none`
  and retained history. A separate clone adds `--config git.depth=1` and
  verifies that Git received both flags and kept one reachable commit.
  The depth check is excluded from the medians. Use `--transfer-runs 1`
  for a shorter run. The status and switch option `--rounds` has no effect
  on these cases.

The JSON files are `git-partial-variants.json` and `eden-transfers.json`.
The transfer records pair Git's final `Receiving objects` rate in MiB/s
with the Trace2 byte count and elapsed receive time. The receive phase
is part of the command's wall time. It excludes protocol overhead and
local index files. Git can truncate the displayed GiB figure. The runner
checks the byte count against the new pack and discards temporary raw
traces, which may contain private paths. Each median uses its own column.

## Compare Git clones that keep history

Use a separate results directory for each Git mode. Both commands below
materialize all current files, measure status with Watchman and time a
direct jump back 10,000 commits. The `switch` case then starts in an
independent working tree and visits the four distances in increasing order.

```sh
python3 run.py "$HOME/chromium-partial" full switch --git-mode partial
python3 run.py "$HOME/chromium-main" full switch --git-mode single-branch
```

| Git mode | Initial checkout | Older revisions |
|---|---|---|
| Default `full` | Normal branch selection | File contents available locally |
| `partial` | `--filter=blob:none --revision=<pinned-commit>` | Full ancestry, missing blobs fetched on demand |
| `single-branch` | `--single-branch --branch main` | Full history of main including file contents |

The [revision pin](https://git-scm.com/docs/git-clone) leaves partial Git
on a detached HEAD. The partial case saves a copy of the fresh Git store
before any history probes can download older versions. The single-branch
case shares the local object store. Leave the `full` directory in place.
The runner checks for missing objects with lazy fetching disabled and
verifies file contents against their object IDs after switching. Pack
growth measures compressed files on disk, excluding network overhead.

EdenFS keeps the history of main and defers file contents in both cases.
For a different comparison that limits both clients to one commit, run
the `depth` case. That checkout cannot perform the historical jumps.

To include cold first builds with history, prepare `DEPS_SRC` as above.
Use the following commands **only on a dedicated test host** because
`--cold-build` drops caches for the whole machine.

```sh
python3 run.py "$HOME/chromium-partial" build --git-mode partial \
  --deps-src "$DEPS_SRC" --build-order eden-first --build-pairs 2 --cold-build
python3 run.py "$HOME/chromium-main" build --git-mode single-branch \
  --deps-src "$DEPS_SRC" --build-order eden-first --build-pairs 2 --cold-build
```

With either mode the runner fetches the pinned build helpers from the
Chromium fork and retains history on both clients. Without a mode the
build uses depth one. Run `full` first to avoid downloading Chromium
again for every Git working tree. Budget roughly 220 GiB for both
sequences together, plus the separate dependency checkout.

## Compare first builds in both orders

One build pair compiles `base_unittests` once per client. The default is
one pair, Git first. Both clients use the same compiler, sysroot and
third-party files. A second build can benefit from pages the first loaded.
For a comparison, use an even number of pairs. Each pair gets fresh
checkouts, EdenFS state, Sapling cache paths and output directories.
Allow about 15 GiB per pair in addition to the shared dependency checkout.

```sh
python3 run.py "$HOME/chromium-builds" build --deps-src "$DEPS_SRC" \
  --build-order eden-first --build-pairs 2
```

This runs EdenFS then Git, followed by Git then EdenFS. Use
`--build-order git-first` to reverse the sequence. `--rounds` only
controls status and switch samples. Multiple pairs save individual
`build/pair-N/result.json` files and a combined `build.json`.

**Use `--cold-build` only on a dedicated Linux test host.** This option
syncs writes and runs `sudo /usr/sbin/sysctl -q -w vm.drop_caches=3`
before calling each client's build helper. The [kernel cache reset](https://docs.kernel.org/admin-guide/sysctl/vm.html#drop-caches)
affects every process on the host. It releases clean page cache and
reclaimable directory entries and inodes. Active pages can remain resident.
The runner also stops and starts the private trial daemon before each
EdenFS build, verifies the process changed, then registers Watchman.
All these steps run outside the build timer.

```sh
python3 run.py "$HOME/chromium-cold" build --deps-src "$DEPS_SRC" \
  --build-order eden-first --build-pairs 2 --cold-build
```

The report records who went first and the time difference for each pair.
Positive differences mean EdenFS took longer. The JSON includes the daemon
process IDs and host-wide `Cached` and `SReclaimable` readings in KiB
around each reset. Treat a single pair as an observation. Matching
executables verify the work performed, and alternating order helps expose
timing bias. Neither establishes the size of the cache effect by itself.

## What to compare

- **Checkout.** Full Git fetches the advertised branches and checks out the
  pinned snapshot. Sapling includes its backing clone and mount. Newer
  commits can change the cost of a history fetch. The harness counts Git
  data and working files, or the EdenFS backing store and private state,
  with `du -csB1`. It also records `edenfsctl du --json`. Offline probes
  check the current README and the DEPS file 1,000 commits back with lazy
  fetching disabled.
- **Selection.** Totals add measured fetch, checkout or mount, and prefetch
  phases. The profile comes from the pinned Chromium fork. The harness
  checks its Git blob ID, excludes submodule pointers, verifies the selected
  blobs locally and records Sapling's EdenFS counters. Git cone mode expands
  the 1,456 directories to 59,357 files and symlinks.
- **Status and switches.** Checks alternate client order and use a new
  process for each sample. Watch registration includes synchronization.
  The initial round trip is excluded from switch medians and nearest-rank
  p95. The harness checks revisions, compares probe bytes with Git and
  records whether the blob was local before each read. The largest jump
  is repeated after reading the whole profile. A final round trip compares
  all common files byte for byte. Clean-state checks run after returning
  to the base because `sl status` can download the older `.gitmodules`.
- **Bootstrap.** The pinned source sync uses an empty Git cache and a
  root-only dependency specification. The report uses the `git: src`
  trace event. Cache and checkout hard links count once.
- **Build.** Both use the [same focused build](https://github.com/genevievehelsel/chromium/tree/6d99440702f52e0a4bc0a443c010df327f7c6d16/tools/linux/edenfs)
  with 16 jobs. Setup and hooks are outside the timer. The harness requires
  zero remote actions and zero action-cache hits. It checks
  the executable SHA-256, Ninja outputs and command hashes, and the listed
  test names. It does not run the unit tests.

## Reference environment and cleanup

### Kernel behavior

Check the `kernel` and `fuse` fields in the JSON. On Linux
`7.0.0-44-generic`, this [EdenFS revision](../../inodes/FuseDispatcherImpl.cpp)
forced the negative directory entry lifetime to zero. Repeated probes of
the same missing header can each cause a FUSE lookup. The kernel can
independently suppress repeated open requests when the mount negotiates
`NO_OPEN_SUPPORT`. Compare these settings before attributing differences
between machines to the checkout type.

For example, if a header exists only in the third include directory,
the compiler may first check two paths that do not exist. Separate compiler
processes can reuse a cached miss. With a zero-second negative entry lifetime,
each repeated miss can require the kernel to send a request to EdenFS and
wait for the reply. The lookup happens before a file can be opened.

To isolate this cost outside any timed builds, leave an EdenFS checkout
mounted and point `GIT_SRC` and `EDEN_SRC` at Chromium source roots.

```sh
cc -std=c11 -O2 lookup.c -o lookup
./lookup "$GIT_SRC/base" "$EDEN_SRC/base" > lookup.csv
```

The Linux probe holds the parent directories open, warms both names and
rotates through native and EdenFS `fstatat` calls on an existing and a
missing name. Divide each batch's elapsed nanoseconds by its probe count
and take the median across batches. This isolates repeated path checks.
It cannot tell you how much faster a particular build would be on a
different kernel.

### Reference setup

The reference host ran Ubuntu 26.04, Git 2.53.0, Watchman 20261226.174613.0
and [Sapling and EdenFS at 0cbfd268bda2](https://github.com/meta/sapling/tree/0cbfd268bda2c9389958c1b857d3771e56968552).
Follow the [Linux installation instructions](../../../../website/docs/edenfs/building.md)
at that revision. The reference depot_tools commit was
`f16280dcfa3b87960a46ddd57f019f0f6a66c683`. The runner disables automatic
depot_tools updates. Non-build cases use Chromium `34b49351fd0d`. The
build uses its descendant `6d99440702f5`, which adds the helpers and
profiles. Hardware, cache state, service load and transfer rates can all
change elapsed times.

Each EdenFS trial gets its own home and state. The runner removes its
Watchman registrations and stops its daemon on normal exit or an exception.
After an interruption, check for active mounts before removing any trial
directories. Keep the JSON and report files if you want to compare runs.

Run the offline tests with `python3 -B -m unittest` from this directory.
