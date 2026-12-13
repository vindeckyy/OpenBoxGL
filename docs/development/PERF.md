# Performance

Measured by `scripts/perf_bench.py` against a synthetic library served by the real server (loopback, gzip enabled). Reference machine: this workstation.

## 3.0 release: 50k on Rust (`openbox-server`, 2026-11-19)

Machine: Linux 7.3.0 x86_64, AMD Ryzen 5 4600H, 16 GiB RAM, `rustc 1.99.1`. The Rust side is `target/release/openbox-server` (standalone binary, zero Python runtime); the Python side is the same machine's CPython 3.14.8 `web_app.py`. Command: `OPENBOX_SERVER_BIN=target/release/openbox-server python3 -B scripts/perf_bench.py --sizes 10000,20000,50000 --runs 3 --no-gate --memory`. This is three measured passes, not a soak (ADR 0116).

| Metric (p95) | Rust 3.0 | Python 3.0 (same machine) | Budget (ADR 0098) |
|---|---:|---:|---|
| Favorite mutation p95 | **560.4 ms** | 2950.6 ms | write p95 ≤ 1500 ms: met |
| Bulk mutation p95 | **345.9 ms** | 2903.3 ms | write p95 ≤ 1500 ms: met |
| Server RSS after warm-up | 633.8 MB | 1094.8 MB | |
| Server RSS after the benchmark | **468.8 MB** | 1281.9 MB | 1500 MB: met (31.3% of budget) |

Read-path highlights at 50,000 games: Explorer facets p95 21.1 ms (142.1x faster than Python), delta search p95 0.5 ms (82.6x), media p95 0.4 ms (5,867x), and paginated library p95 1.5 ms (8.27x).

The 10k/20k blocking gates on the same run: 10k write p95 110.6 ms (gate 500 ms), picker p95 14.6 ms (gate 200 ms), constellation p95 13.8 ms (gate 1500 ms), end RSS 113.4 MB; 20k write p95 220.7 ms (gate 1000 ms), picker p95 27.1 ms, constellation p95 19.6 ms, end RSS 204.1 MB. The formal scale graduates to 50,000 games on this backend (ADR 0116).

## 3.0 candidate: 50k on this machine (2026-11-13)

Machine: Apple M4, macOS 27.2 (arm64), Python 3.15.2, 16 GiB. Working tree based on `e63e3b2`. Command: `python3 -B scripts/perf_bench.py --sizes 50000 --runs 3 --no-gate --memory --out build/perf-3.0-50k.json`. This is three measured passes, not a soak. The artifact is under `build/` and is not committed.

| Metric | Result | Budget (ADR 0098 / ADR 0108) |
|---|---:|---|
| Favorite mutation p95 | 1174.2 ms | write p95 ≤ 1500 ms: met |
| Bulk mutation p95 | 1319.5 ms | write p95 ≤ 1500 ms: met |
| Server RSS after warm-up | 1190.0 MB | |
| Server RSS after the benchmark | **2163.3 MB** | 1500 MB: **missed** |

The write budget is met. The RSS budget is not. The formal scale stays 20,000 games, and 3.0.0 is not tagged on this run (superseded by the Rust run above; formal scale 50,000 per ADR 0116). `scripts/perf_bench.py` was not retuned. The same process also ran the script's built-in write-path checks: 10k write p95 219.3 ms (gate 500 ms) and 20k write p95 470.0 ms (gate 1000 ms), both inside the code gates on this host.

The October M4 write numbers and the November Ryzen RSS number remain the split-host evidence that allowed the attempt. They are not this result.

## 2.1 verification: 10k / 20k / 50k memory (2026-11-01)

Machine: Linux 7.3.0-9-generic, AMD Ryzen 5 4600H (6 cores / 12 threads, about 85% scaling), Python 3.14.8, 15 GiB RAM. Commands:
`python3 -B scripts/perf_bench.py --sizes 10000,20000 --runs 5 --out build/perf-2.1.json` and
`python3 -B scripts/perf_bench.py --sizes 50000 --runs 3 --no-gate --memory --out build/perf-2.1-50k.json`.
Times are p95 milliseconds.

| Gate key | 10k | 20k | Gate / note |
|---|---:|---:|---|
| library | 36.6 | 71.3 | read path |
| library_gzip | 2.2 | 3.2 | read path |
| favorite_mutation | 431.5 | 889.4 | favorite gate at 20k is 4000 ms: met |
| filtered_query | 14.0 | 13.5 | read path |
| facet | 253.9 | 530.7 | UI-thread facet gate at 20k is 2000 ms: met |
| picker_score | 33.7 | 66.3 | 200 ms gate: met |
| constellation_build | 283.2 | 218.7 | 1500 ms gate: met |
| write (`10k_write` / `20k_write`) | 580.8 | 918.8 | **10k write missed its 500 ms gate on this host; 20k is inside the 1000 ms gate** |

The 10k write result is a host measurement, not a comparison: these numbers are from a Linux
Ryzen 5 4600H, while the 2.0 baseline table above was measured on an Apple M4. The same code
path is unchanged in 2.1. The fixed gate still fails on this host, so the release comparison
must be run on the reference machine before the 2.1 tag; the server-level 20k write remains
inside its 1000 ms budget. The code gate is `GATES_20K["20k_write_ms_p95"]` = 1000 ms. The
facet gate at 20k is a different 2000 ms budget.

### 50k memory

| Metric | Value |
|---|---:|
| Server RSS after warm-up | 1057.4 MB |
| Server RSS after the benchmark | **1194.8 MB** |
| ADR 0098 budget | 1500 MB: met |
| Formal scale | still 20,000 games; 50k remains exploratory |

Memory at 50k is now measured on this host. The end-of-run RSS is 1.17 GiB, below the
1.5 GB budget. This closes the memory half of the ADR 0098 evidence; the formal scale does
not change in 2.1 and the storage decision remains a 3.0 decision.

## 2.0 program baseline: 1.19.1 and the 2.0 snapshot (2026-10-29)

Machine: Apple M4, macOS 27.2 (arm64), Python 3.12.15 from `.venv-dev`, loopback. The 1.19.1 side is the `release/1.19` worktree at `b3c4cec`; the 2.0 side is a copy of the working tree taken for this run. Command: `python3 -B scripts/perf_bench.py --sizes 10000,20000 --runs 5 --no-gate` (p95 milliseconds). Raw JSON is under `/tmp/openbox-2.0` and is not committed.

| Gate key | 10k 1.19.1 | 10k 2.0 | Δ | 20k 1.19.1 | 20k 2.0 | Δ |
|---|---:|---:|---:|---:|---:|---:|
| library | 7.9 | 7.8 | -1.3% | 15.4 | 16.6 | +7.8% |
| library_gzip | 0.7 | 0.7 | +0.0% | 0.9 | 0.9 | +0.0% |
| favorite_mutation | 175.7 | 184.6 | +5.1% | 370.4 | 368.7 | -0.5% |
| filtered_query | 4.8 | 5.1 | +6.2% | 4.9 | 5.1 | +4.1% |
| facet | 159.7 | 162.3 | +1.6% | 353.7 | 352.1 | -0.5% |
| write (`10k_write` / `20k_write`) | 186.1 | 185.2 | -0.5% | 369.5 | 371.0 | +0.4% |
| picker_score | 10.4 | 10.4 | +0.0% | 22.1 | 21.6 | -2.3% |
| constellation_build | 89.4 | 88.6 | -0.9% | 94.9 | 95.0 | +0.1% |

The largest gate change is +7.8% (20k `library`), inside the 10% limit. This snapshot predates the final 2.0 changes; W7-04 re-runs the comparison on the release candidate.

Packaging baseline (1.19.1, `scripts/build_macos_app.sh` in the release worktree, exit 0): `OpenBox-macos.zip` is 44,292,946 bytes with sha256 `2d2479a6179fbc3c9d6ad9d94e32db9a90b6de3784f81de0cd3c628681d6c6a1`; SBOM `OpenBox-1.19.1-macos-sbom.json`. The bundle is ad-hoc signed.

Full gate on the baseline (`scripts/check_tests.py` in the release worktree): 223 test files pass, total coverage 86.0% (floor 83), web_app 74.0% (floor 58), token hygiene clean.

## 2.0 exploratory: 50k (W7-01, 2026-10-29)

Same machine and 2.0 snapshot, `--sizes 50000 --runs 3 --no-gate`, p95 milliseconds:

| Operation | 50k p95 | Budget (ADR 0098) |
|---|---:|---|
| favorite mutation (full save) | 927.8 | write p95 ≤ 1500 ms: met |
| bulk mutation | 1087.4 | write p95 ≤ 1500 ms: met |
| library | 31.2 | not gated |
| library_gzip | 1.4 | not gated |
| facet | 955.2 | not gated |
| constellation_build | 112.5 | not gated |
| picker_score | 61.0 | not gated |
| import_apply | 2424.0 | not gated |
| archive_inspection | 3380.5 | not gated |

Memory was not measured in this run, so the 1.5 GB budget in ADR 0098 is unverified at 50k. The 50k figures are exploratory: the formal promise stays at 20,000 games.

## SQLite feasibility spike (W0-04, 2026-10-29)

Harness: `/tmp/openbox-2.0/sqlite-spike/spike.py` (throwaway, not committed), run against the 1.19.1 production `JsonStateStore`, single process, p95 milliseconds.

| Games | JSON full single-field update | SQLite full-state commit | JSON full-state digest |
|---|---:|---:|---:|
| 10,000 | 75.1 | 17.6 | 10.5 |
| 50,000 | 415.9 | 89.0 | 52.5 |

The spike's single-row SQLite commit (0.1 ms) is not a fair cost: it writes a two-key stub body. The full-state commit is the fair comparison. Neither store uses `F_FULLFSYNC` on macOS (SQLite's `fullfsync` pragma is off by default), so both durability costs are understated by the same mechanism. See ADR 0088.

## 1.15.0 measurements (2026-09-29, release tree)

Five-run strict local sampling on the 1.15.0 tree passed all performance gates
(`python3 -B scripts/perf_bench.py --sizes 10000,20000 --runs 5`, p95 milliseconds). The
1.15 polish is client-side (CSS, dialogs, toasts, grid attributes), so the server numbers
are expected to sit within run-to-run noise of the pre-polish run below, and they do.

| Library size | Full library | Gzip | Favorite write | Write path | Picker | Constellation | Facet |
|---|---:|---:|---:|---:|---:|---:|---:|
| 10,000 games | 37.6 ms | 16.8 ms | 211.2 ms | 166.6 ms | 44.4 ms | 279.7 ms | 485.2 ms |
| 20,000 games | 73.9 ms | 4.2 ms | 388.6 ms | 440.0 ms | 98.2 ms | 303.5 ms | 1219.1 ms |

`facet` is still the binding constraint: 1219 ms against a 2000 ms budget at 20k (1.6x
headroom), and it is still counted on the UI thread. The search-worker facet move stays
deferred; it is only worth building if a long-task probe shows animation jank during a facet
recompute. Frame time is still not measured. Browser timings (first render, long tasks and the search
shift) are in the 1.16.1 section below. The JSON artifact keeps `"cold_start_ms": null` with
`"cold_start_measured": false`: an earlier revision emitted a hardcoded 242.0 there, which read
as a measurement in the artifact and in any run-over-run comparison. The 242 ms figure below is
therefore historical context, not a current result.

## 1.16.1 browser and layout measurements (2026-10-08)

Headless Chrome 155 (chrome-headless-shell) on one Linux machine, through `scripts/perf_browser.cjs`. The
search measure types a query that matches nothing, 800 ms after the first cover appears, and records the layout
shift from that search. Reproduce with `PUPPETEER_EXECUTABLE_PATH=<chrome> python3 -B scripts/perf_bench.py
--sizes 10000 --browser --runs 3 --no-gate` (puppeteer under `scripts/node_modules`). `perf_bench.py --browser`
measures the largest library the run generated for the read benchmark.

Search layout shift, per run (the first run is cold):

| Library | Filter chip row | Runs |
|---|---|---|
| 1,000 games | `flex: 1 1 auto` (1.16.0) | 0.0994, 0.0994, 0.0994, 0.0994 |
| 1,000 games | one line, fixed height (1.16.1, ADR 0070) | 0, 0, 0, 0 |
| 10,000 games | `flex: 1 1 auto` (1.16.0) | 0.0994, 0, 0, 0 |
| 10,000 games | one line, fixed height (1.16.1, ADR 0070) | 0, 0, 0, 0 |

The shift came from the chip row, not from the grid emptying. Three chips wrapped to a 192 px row and pushed the
drop zone and Play Insights down by 145 px; the grid itself did not move. With the row one line tall, the drop zone
stays at 342 px and Play Insights at 423 px while the search adds chips. The earlier attribution to the chips' flex
basis was a partial reading and is superseded. The cold 10,000-game run shifted for the same reason, while the
panels were still settling.

First render and long tasks at 10,000 games (cold run, then warm runs): first render 16.3 s cold, then 0.7 to
2.2 s; 3 to 4 long tasks per load, about 490 to 640 ms, unchanged by this release.

Search typing at 20,000 games, CPU profile (`Profiler` domain, 200 µs sampling), queries `a`, `e`, `o`: the
top self-time functions were `loadInsights` (Play Insights re-rendering on refresh, about 55 ms in the `a` query),
the rendering "(program)" bucket (about 120 to 530 ms), and idle. Facet counting did not appear among the top
functions for any query. The worker move for facets was therefore not built: its condition in the plan was a long
task during a facet recompute, and the profile does not show one. The next candidate, if long tasks during search
become a problem, is Play Insights' refresh, not facets.

Gate: `search_cls_max < 0.1` (`BROWSER_CLS_GATE`). The filter-chip fix brings the measured value to 0 on every run,
so the gate now has room.

## 1.15 pre-polish measurements (2026-09-26)

Five-run strict local sampling on the 1.15 development worktree passed all sixteen 10k and
20k gates. Values below are p95 milliseconds from
`python3 -B scripts/perf_bench.py --sizes 10000,20000 --runs 5`; the generated
evidence is written by `--out` and the run is reproducible with the command
above. **These replace the 1.11.0 tables below, which are kept only as
history.**

| Library size | Full library | Gzip | Favorite write | Write path | Picker | Constellation |
|---|---:|---:|---:|---:|---:|---:|
| 10,000 games | 22.4 ms | 2.5 ms | 187.4 ms | 193.8 ms | 41.3 ms | 385.6 ms |
| 20,000 games | 78.8 ms | 3.5 ms | 504.2 ms | 434.3 ms | 85.7 ms | 404.7 ms |

Read paths are now an order of magnitude inside their budgets. The two
operations that matter are the ones still close to a line:

| Operation | 10k p95 | 20k p95 | 20k budget | Headroom |
|---|---:|---:|---:|---:|
| `facet_ms_p95` | 612.1 ms | 1395.5 ms | 2000 ms | **1.4x** |
| `20k_write_ms_p95` | — | 434.3 ms | 1000 ms | 2.3x |
| `picker_score_ms_p95` | 41.3 ms | 85.7 ms | 200 ms | 2.3x |

**`facet` is the binding constraint.** It is the only operation inside 2x of its
budget at 20k, and it is exactly the one still computed on the UI thread: 1.12
deferred "search-worker facet move" and `static/worker.search.js` still contains
no facet logic. Facet counting at 20k nearly doubles between 10k (612 ms) and 20k
(1395.5 ms), which is the superlinear shape you would expect from a single-threaded
pass. Moving that pass into the worker is the highest-value performance change
available and is why this row is called out rather than buried in the table.

Native host cold start (launch to server ready) measured **242 ms** on this run,
unchanged from 1.11.0.

## 1.16.0: Launch Audit

The Launch Audit (F1) runs the Launch Doctor over every game in a background job.
Its cost was dominated by subprocesses, not Python: the Doctor spawns
`flatpak info` and `flatpak info --show-permissions` per game, so an uncached
20,000-game audit is up to 40,000 spawns, over an hour at ~100 ms each.
`ProbeCache` in `pkg/parity/parity_launch_audit.py` caches the subprocess result
per argv (the permission *text*, never the per-ROM grant decision), and `which`
the same way.

| Operation | 10k p95 | 20k p95 | 20k budget | Flatpak spawns | `which` probes |
|---|---:|---:|---:|---:|---:|
| `launch_audit_ms_p95` | 1648 ms | 3321 ms | 10000 ms | 28 | 29 |

Measured in-process with the shipped 24 definitions (14 distinct Flatpak app
ids), five runs per size, deep mode off. The spawn and probe counts are the same
at 10k and 20k; that is the property that matters.

**The enforced gate is the spawn count, not this wall clock.**
`tests/test_launch_audit.py` asserts at most two spawns per distinct app id
(<= 48 for 24 definitions), one `which` per binary name, and that the count does
not grow from a 14-game library to a 2,000-game one. That is deterministic, so it
holds on a loaded shared runner where a millisecond budget would flake. With the
cache removed the same test sees 4,000 spawns and fails. The millisecond budget
above is documented, not gated.

Deep mode (archive listing and BIOS hashing) is off by default because it is the
only part whose cost grows with file size rather than game count.

## 1.12.0 measurements

No dedicated measurement run was recorded for the 1.12.0 release. The
SQLite read model self-enables at 5,000+ games unless opted out (ADR 0047), so
large-library search defaults to the FTS path rather than the JSON path those
older tables measured. The 1.15 run above supersedes this section.

## Final 1.11.0 measurements (2026-09-12)

Five-run strict local sampling on the final 1.11.0 worktree passed the 10k and
20k performance gates. Values below are p95 milliseconds from
`python3 -B scripts/perf_bench.py --sizes 10000,20000 --runs 5`; the generated
evidence is in `build/perf.json`.

| Library size | Full library | Gzip | Favorite write | Write path | Picker | Constellation |
|---|---:|---:|---:|---:|---:|---:|
| 10,000 games | 63.4 ms | 4.4 ms | 311.0 ms | 262.3 ms | 67.5 ms | 778.8 ms |
| 20,000 games | 120.8 ms | 5.4 ms | 553.2 ms | 537.6 ms | 135.2 ms | 611.1 ms |

The constellation endpoint uses the cached read-only state view so graph
requests do not deep-copy the complete catalog. This reduced the 20k
constellation p95 from 2,138.5 ms in the pre-fix sample to 611.1 ms here.

## Release-candidate measurements (2026-09-08, v1.10.0)

Seven-run strict local sampling on the release-candidate tree recorded the
following p95 values. The sample is evidence for this workstation, not a claim
about every user's hardware; the blocking CI job applies its documented runner
multiplier.

| Library size | Full library | Gzip | Favorite write | Write path | Picker | Constellation |
|---|---:|---:|---:|---:|---:|---:|
| 10,000 games | 36.6 ms | 2.9 ms | 164.0 ms | 143.4 ms | 112.8 ms | 579.7 ms |
| 20,000 games | 68.9 ms | 5.3 ms | 344.7 ms | 291.9 ms | 76.1 ms | 936.4 ms |

The full JSON evidence was captured in `/tmp/openbox-perf-final.json` during the
release execution and is intentionally treated as a disposable measurement.
The formal release gates remain the thresholds below; 10k/20k remain the blocking
CI gates and the 50,000-game run is the release verification run (ADR 0116).

## Historical baseline (2026-08-20, v1.5.1 - dirty-field writes + cached projections)

| Library size | /api/library plain | /api/library gzip | /api/media | Favorite mutation (full save) |
|---|---|---|---|---|
| 1,000 games | 3.6ms (2.9MB) | 1.4ms (136KB) | 1.9ms | 32.1ms |
| 5,000 games | 14.3ms (14.5MB) | 1.9ms (667KB) | 1.5ms | 156.7ms |
| 10,000 games | ~28ms (29MB est) | ~3.8ms (1.3MB) | ~2.8ms | ~310ms |

- Native host cold start (launch to server ready): 242 ms; server files published 182 ms after spawn. The WebKitGTK window then loads the token-bearing URL, so the full handshake stays under the 2s target.
- Coverage gates enforced in `scripts/check_tests.py`: `COVERAGE_FLOOR=83.0` total, `WEB_APP_FLOOR=58.0`, changed-line `95%`, new runtime modules `85%`.
- JSON remains canonical; the optional SQLite projection is an indexed read path for larger libraries, but only 10k/20k scenarios are release-gated.

## 20,000-game gates (blocking CI job `perf-20k`)

| key (20k) | p95 max ms |
|---|---|
| `library_ms_p95` | 4000 |
| `library_gzip_ms_p95` | 2000 |
| `favorite_mutation_ms_p95` | 4000 |
| `filtered_query_ms_p95` | 2000 |
| `facet_ms_p95` | 2000 |
| `20k_write_ms_p95` | 1000 |
| `picker_score_ms_p95` | 200 |
| `constellation_build_ms_p95` | 1500 |

The 1000 ms figure is the dev-machine budget. The `perf-20k` job compares the
median of the write samples, not the p95. On GitHub-hosted runners the 20k
write budget is multiplied by 5 (`OPENBOX_PERF_CI_WRITE_MULT`, default 5).
Other gates, including the 10k write, stay on `OPENBOX_PERF_CI_MULT` (default
2.5). A single stalled fsync was failing the p95 while the median stayed around
600 ms, and a throttled hosted disk holds every 20k sample around 3.0-3.3 s,
over the old 2.5 s CI line and under the 5 s line.

CI command:

```bash
python3 -B scripts/perf_bench.py --sizes 10000,20000 --runs 5
```

Default local `--sizes` is `1000,5000,10000,20000`. Write-path benchmarks always include 10k and 20k.

## 10,000-game gates

| key (10k) | p95 max ms |
|---|---|
| `library_ms_p95` | 2000 |
| `library_gzip_ms_p95` | 1000 |
| `favorite_mutation_ms_p95` | 2000 |
| `filtered_query_ms_p95` | 1000 |
| `facet_ms_p95` | 1000 |
| `10k_write_ms_p95` | 500 |
| `picker_score_ms_p95` | 200 |
| `constellation_build_ms_p95` | 1500 |

## Historical baseline (2026-08-13, v1.0.0)

| Library size | /api/library plain | /api/library gzip | /api/media | Favorite mutation (full save) |
|---|---|---|---|---|
| 1,000 games | 3.6ms (2.9MB) | 1.4ms (136KB) | 1.9ms | 32.1ms |
| 5,000 games | 14.3ms (14.5MB) | 1.9ms (667KB) | 1.5ms | 156.7ms |

Previous 242 ms native host cold start and 182 ms server-files figures retained for reference.

## Historical baseline (2026-08-12)

| Library size | /api/library plain | /api/library gzip | /api/media | Favorite mutation (full save) |
|---|---|---|---|---|
| 1,000 games | 3.2ms (2.8MB) | - | 2.2ms | 29.8ms |
| 5,000 games | 13.7ms (13.8MB) | 1.9ms (638KB) | 1.3ms | 150.5ms |

Notes:

- Gzip is produced once per state change and cached, so the polled endpoint serves compressed bytes at plain-server speed with a 96% payload cut.
- The favorite mutation is the worst-case write: full JSON serialize + fsync + backup copy + snapshot rotation.

## Targets

- Product aspiration: `/api/library` at 10k games under 200ms plain and gzip under 50ms. The blocking CI thresholds are intentionally looser (`2000` ms and `1000` ms) to account for hosted-runner variance; passing CI is not the same as meeting this aspiration.
- State write at 10k games: under 500ms (currently ~150ms at 5k, superlinear).
- Cold start to UI ready: under 2s on the reference machine.

## Write-Path Benchmarks

| Operation | Target | Status |
|---|---|---|
| 10k favorite write | <500ms | measured |
| 20k favorite write | <1000ms | gated in CI |

## 1.7.1 Performance Architecture

- **Virtual Spacer-Window Grid**: `#grid` uses spacer-window virtualization (`IntersectionObserver`, `contain-intrinsic-size`, rAF coalescing) rendering only visible cards + overscan buffer, with full DOM a11y focus restoration. Scrolling cost is bounded by the visible window rather than the library size, which is what keeps the 20,000-game budget viable. Can be bypassed via `localStorage['openbox-virtual-grid'] = 'false'`. *(Frame time at that scale is not measured — see §1.7 above — so no FPS figure is claimed here.)*
- **Search Offloading**: Search indexing and query evaluation run off the main thread in `static/worker.search.js` using trigram index + acronym matching with synchronous fallback.
- **FacetCache**: LRU facet cache (capacity 64) with epoch bumping on state changes, preventing repeated facet recalculations on large libraries.
- **Write Coalescing**: `app/state_store.py` micro-batches writes within a 50ms window with single fsync, minimizing disk write amplification during bulk mutations.

## Gate

CI job `perf-20k` is blocking on pull requests and pushes to master.

## 1.7.2 SQLite Read Model

> Historical note: this section describes the original 1.7.2 opt-in behavior.
> Since 1.12.0 (ADR 0047) the read model self-enables at 5,000+ games unless
> opted out with `OPENBOX_ENABLE_SQLITE_READ=0`. Since 2.0 (ADR 0101) a read
> never rebuilds: a write queues a debounced rebuild on a background thread and
> a stale projection answers from the JSON path.

- **Optional Acceleration**: `pkg/state/sqlite_readmodel.py` provides an alternative read path using stdlib `sqlite3`, self-enabling at 5,000+ games and opt-out with `OPENBOX_ENABLE_SQLITE_READ=0`.
- **FTS5 Search**: Full-text search via SQLite FTS5 virtual tables with automatic LIKE fallback for builds without FTS5 support.
- **Indexed Queries**: Filtered lookups on platform, genre, favorite, hidden, installed with limit/offset pagination via SQL WHERE clauses.
- **GROUP BY Facets**: Facet computation via SQL `GROUP BY` instead of in-memory iteration.
- **Signature-Based Rebuild**: `ensure_fresh(state, signature)` rebuilds only when the state signature changes, avoiding unnecessary rebuilds.
- **Background Rebuild**: Since 2.0 the rebuild runs on a debounced background thread, so no request waits for it; a stale projection answers `source: "json"` and the next read uses the projection.
- **Zero Impact When Off**: Opted out with `OPENBOX_ENABLE_SQLITE_READ=0`; all methods are no-ops returning empty results.
- **Parity Verification**: `query_parity_check()` verifies SQLite results match the JSON read path, and a mismatch drops the model back to the JSON path.

## 2.0.0: Facet counts off the UI thread

The library filter chips counted every game on the UI thread on each render. The
counts now come from the search worker (`static/worker.search.js`), which mirrors
`static/pure.js::facetCounts` so both paths produce the same numbers:

- Protocol: `{type: "facets", query, generation}` -> `{type: "facets", generation, counts}`.
- The generation number discards a reply that a newer request has superseded.
- While the worker computes, the chips keep the previous counts and dim.
- Without a worker the counts are computed on the UI thread, as before.

`tests/js/pure.test.mjs` and `tests/js/worker.facets.test.mjs` pin the two copies
against each other.

Measured in the browser smoke on the reference workstation (Apple M4, macOS 27.2) with
20,000 games in the library:

| Path | UI thread time |
|---|---:|
| Counting on the UI thread (what the chips did on every render) | 4.8 ms per render |
| Posting the platform values to the worker (once per library change) | 0.7 ms |

The counting no longer runs on the UI thread at all; what is left there is the copy of
the platform values, and only when the library changed. The smoke also asserts that the
worker and the UI thread count identically (`sameCounts`).

## 2.2.0: Feature read paths & 10k/20k scale

Measured via `python3 -B scripts/perf_bench.py --sizes 10000,20000 --runs 5 --browser --memory --out build/perf-2.2.json` on 2026-11-17 (Linux x86_64):

| Operation | 10,000 games median / p95 (ms) | 20,000 games median / p95 (ms) | Notes |
|---|---:|---:|---|
| `GET /api/v2/saves/vault/status` | 1.5 / 1.5 | 1.5 / 1.7 | `load_state_readonly()` |
| `GET /api/v2/ra/trail` | 1.3 / 1.4 | 1.3 / 1.5 | Offline cache / disabled gate |
| `GET /api/v2/deals` | 1.3 / 1.7 | 1.3 / 1.4 | Offline opt-in check |
| `GET /api/v2/capsules` | 1.2 / 1.2 | 1.0 / 1.1 | Strict server redaction |
| `GET /api/v2/itinerary` | 1.8 / 1.8 | 1.5 / 1.6 | Derived live projection |
| `GET /api/v2/insights/milestones` | 185.7 / 188.7 | 374.5 / 520.7 | Paginated `?limit=100` (30.5 KB) |
| `POST /api/v2/library/pick` | 41.5 / 42.1 | 81.4 / 83.1 | Gate: `< 200 ms` p95 |
| `GET /api/v2/library/constellation?limit=400` | 236.2 / 249.0 | 242.0 / 242.5 | Gate: `< 1500 ms` p95 |
| Write-path benchmark | 464.4 / 469.9 | 896.6 / 897.8 | Within 500 ms / 1000 ms gates |
| Browser 20k `search_cls_max` | — | 0.0486 | Gate: `<= 0.1` (`4562.0 ms` first-render median) |

