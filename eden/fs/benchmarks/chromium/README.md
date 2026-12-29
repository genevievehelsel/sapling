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

**Budget for the full suite.** A full Git clone alone used about 73 GiB
and took nearly an hour on the reference host. Allow several hours and
roughly 150 GiB for the combined trials, plus space for the dependency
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

The reference host ran Ubuntu 26.04, Git 2.53.0, Watchman 20261226.174613.0
and [Sapling and EdenFS at 0cbfd268bda2](https://github.com/meta/sapling/tree/0cbfd268bda2c9389958c1b857d3771e56968552).
Follow the [Linux installation instructions](../../../../website/docs/edenfs/building.md)
at that revision. The reference depot_tools commit was
`f16280dcfa3b87960a46ddd57f019f0f6a66c683`. The runner disables automatic
depot_tools updates. Non-build cases use Chromium `34b49351fd0d`. The
build uses its descendant `6d99440702f5`, which adds the helpers and
profiles. Hardware, cache state, service load and transfer rates can all
change elapsed times.

Each trial gets its own EdenFS home and state. The runner removes its
Watchman registrations and stops its daemon on normal exit or an exception.
After an interruption, check for active mounts before removing any trial
directories. Keep the JSON and report files if you want to compare runs.

Run the offline tests with `python3 -B -m unittest` from this directory.
