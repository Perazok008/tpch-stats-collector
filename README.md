# Benchmark Run Data Guide

I used AI to quickly make this temporary documentation and made a couple edits, hope it helps.

Every benchmark run produces one self-contained directory at `runs/<name>/`. This document describes what's inside, what it's good for, and how to work with it.

## Directory layout

```
runs/<name>/
├── metadata.json          # machine info + run config
├── trials.csv             # per-trial wall-clock timings
├── profiles_summary.csv   # per-(sf, query) summary metrics
├── operators.csv          # per-operator-instance details
└── profiles_raw/          # raw DuckDB profile JSONs
    ├── 1_1.json
    ├── 1_6.json
    └── ...
```

The first three CSVs are what you'll use for almost everything. The raw JSONs are kept for archival and for re-parsing if we add new metrics later.

---

## metadata.json

A snapshot of the machine and the command-line arguments the run was invoked with. One file per run.

**Contents:**
- `timestamp` — when the run started
- `hostname`, `os`, `cpu`, `cpu_count`, `ram_gb` — machine specs
- `duckdb` — DuckDB version
- `args` — the exact CLI arguments (`sf`, `queries`, `trials`, `name`)

**Why it matters.** When we run benchmarks on different machines, this is how we keep results comparable (or know when they aren't). The `cpu_count` is also used in the parallelism-efficiency calculation, so changing machines affects that metric.

**How to view.** Any text editor. Or in Python:
```python
import json
meta = json.load(open("runs/<name>/metadata.json"))
print(meta["cpu_count"], meta["ram_gb"])
```

---

## trials.csv

The headline timing data. **One row per (scale factor, query, trial)**.

| column      | type  | description |
|-------------|-------|-------------|
| `sf`        | int   | scale factor (1, 3, 10, 30) |
| `query`     | int   | TPC-H query number (1–22) |
| `trial`     | int   | trial index within this (sf, query) — 0..N-1 |
| `timestamp` | str   | ISO timestamp when this trial started |
| `duration`  | float | wall-clock execution time in seconds |
| `row_count` | int   | number of rows the query returned |

**Why it matters.** This is the file we cite for "how long does query X take." Multiple trials per (sf, query) lets us compute mean and standard deviation, which tells us whether observed differences are real or noise. The first run of every (sf, query) is a discarded warmup — it's not in this file.

**What to look for:**
- Mean duration per (sf, query) — the headline performance number
- Standard deviation — high variance means we should rerun or treat the result with caution
- `row_count` should be identical across the 5 trials of any given (sf, query). If it's not, something went wrong.

**How to view.**
- **Excel/Sheets:** open `trials.csv` directly. Use a pivot table with rows=`query`, columns=`sf`, values=`duration` (averaged) for the most useful view.
- **Python/pandas:**
  ```python
  import pandas as pd
  trials = pd.read_csv("runs/<name>/trials.csv")
  
  # mean duration per (sf, query)
  trials.groupby(["sf", "query"])["duration"].agg(["mean", "std"])
  
  # pivot: queries as rows, sfs as columns
  trials.groupby(["sf", "query"])["duration"].mean().unstack("sf")
  ```

---

## profiles_summary.csv

Per-query metrics extracted from the detailed DuckDB profile. **One row per (scale factor, query)** — not per trial. These come from one dedicated profile run per (sf, query); the timing trials run with profiling disabled to avoid overhead.

| column                         | description |
|--------------------------------|-------------|
| `sf`, `query`                  | identifiers |
| `latency_s`                    | profile-reported wall-clock time of the query (seconds) |
| `cpu_time_s`                   | total CPU time across all threads (seconds, can exceed latency × cpu_count÷100%) |
| `peak_buffer_memory_bytes`     | DuckDB buffer pool high-water mark — **session-level**, see notes below |
| `peak_temp_dir_bytes`          | peak spill-to-disk usage during this query |
| `bytes_read`, `bytes_written`  | disk I/O volume (will be 0 if everything was buffer-cached) |
| `rows_returned`                | result row count |
| `cumulative_rows_scanned`      | total rows read from base tables |
| `cumulative_cardinality`       | total rows produced across all operators |
| `blocked_thread_time_s`        | time threads spent waiting (lock contention, synchronization) |
| `total_memory_allocated_bytes` | total allocations during query |
| `dominant_operator`            | name of the operator with the largest CPU-time share |
| `dominant_operator_time_s`     | CPU-seconds spent in the dominant operator |
| `dominant_operator_pct`        | dominant operator's share of total CPU time (0–1) |
| `n_operators`                  | how many operators in the plan |
| `max_depth`                    | depth of the operator tree |
| `parallelism_efficiency`       | `cpu_time / (latency × cpu_count)` — how well the query used available cores (0–1) |

**Why it matters.** This is where we get the answers to "why is query X slow?" The dominant operator tells us where time goes. Parallelism efficiency tells us whether the query is using available cores. Bytes read tells us whether disk I/O matters at this scale.

**Important caveats:**
- `peak_buffer_memory_bytes` is a **session high-water mark**, not per-query peak. DuckDB's buffer pool grows monotonically across queries within a single connection. Interpret it as "how much memory pressure had built up by the time this query ran," not "how much memory this query needed."
- `cpu_time_s` and operator times are CPU-seconds summed across threads. Don't compare them directly to `latency_s` (which is wall-clock). Within a profile, comparing operator times to each other is valid (same units).

**What to look for:**
- Which queries are dominated by which operator type — distinguishes scan-bound from join-bound from aggregation-bound
- `parallelism_efficiency` outliers — queries below ~50% are not using cores well
- `bytes_read` becoming nonzero at higher SFs — signals when working set exceeds RAM
- Queries with very high `dominant_operator_pct` (>80%) are good optimization targets — fixing one operator fixes the query

**How to view.**
- **Excel/Sheets:** open directly, sort by any column. Sorting by `dominant_operator_pct` desc highlights the most concentrated bottlenecks.
- **Python/pandas:**
  ```python
  summary = pd.read_csv("runs/<name>/profiles_summary.csv")
  
  # dominant operator distribution at SF=10
  summary[summary.sf == 10]["dominant_operator"].value_counts()
  
  # join with trials for cross-checks
  trials_mean = trials.groupby(["sf", "query"])["duration"].mean().reset_index()
  combined = summary.merge(trials_mean, on=["sf", "query"])
  ```

---

## operators.csv

Flattened per-operator data from every profile. **One row per operator instance**. If a query has 9 operators in its plan, that query contributes 9 rows.

| column                  | description |
|-------------------------|-------------|
| `sf`, `query`           | identifiers |
| `operator_id`           | unique within (sf, query); 0 = root of the plan |
| `parent_id`             | the parent operator's `operator_id`; null for the root |
| `depth`                 | how deep in the operator tree (0 = root) |
| `operator_name`         | type of operator (`SEQ_SCAN`, `HASH_JOIN`, `HASH_GROUP_BY`, etc.) |
| `time_s`                | CPU time spent in this operator (seconds, summed across threads) |
| `cardinality_actual`    | rows that actually flowed through this operator |
| `cardinality_estimated` | rows the optimizer predicted would flow through |

**Why it matters.** This is the file for deep-dive analyses. "Which operators dominate Q9?" "Where does the optimizer mis-estimate cardinality?" "How do scan times scale across SFs?" All answered from here.

**What to look for:**
- Within a single (sf, query), sort by `time_s` desc to see where time goes
- Compare `cardinality_actual` vs `cardinality_estimated` — large gaps signal optimizer cost-model issues
- Group by `operator_name` to compute "average time per operator type" or "operator type distribution across queries"
- Filter to `operator_name == "SEQ_SCAN"` to study scan performance specifically

**How to view.**
- **Excel/Sheets:** the file can be large (88 queries × ~10 operators each ≈ 800–1500 rows). Use AutoFilter to narrow to a specific query.
- **Python/pandas:**
  ```python
  ops = pd.read_csv("runs/<name>/operators.csv")
  
  # everything about Q9 at SF=10
  ops[(ops.sf == 10) & (ops.query == 9)].sort_values("time_s", ascending=False)
  
  # time spent per operator type, across all queries at SF=10
  ops[ops.sf == 10].groupby("operator_name")["time_s"].sum().sort_values(ascending=False)
  
  # cardinality estimation errors
  ops["est_error_ratio"] = ops["cardinality_actual"] / ops["cardinality_estimated"]
  bad_estimates = ops[ops.est_error_ratio > 10]
  ```

---

## profiles_raw/

Untouched DuckDB profile JSONs, one per (sf, query). Filenames are `{sf}_{query}.json`.

**Why they're kept.** The CSVs are derived from these — if we ever want a metric we didn't extract initially (e.g., specific optimizer-stage timings, or a particular `extra_info` field), we can re-parse without re-running the benchmark. To re-parse:

```bash
python main.py parse runs/<name>
```

This regenerates `profiles_summary.csv` and `operators.csv` from the JSONs. The other files are untouched.

**Why you usually don't need to look here directly.** The JSONs contain a lot — full SQL text of each query, every optimizer-pass timing, full operator trees with all `extra_info` fields. The CSVs surface what we identified as useful upfront. If you find yourself wanting something not in the CSVs, look in a JSON to confirm it's available, then extend the parser.

**Quick peek at a single profile:**
```python
import json
prof = json.load(open("runs/<name>/profiles_raw/10_9.json"))
print(prof["query_name"])             # full SQL
print(prof["latency"])                # wall-clock seconds
print(list(prof.keys()))              # everything available
```

---

## Quick-start: the most useful one-liners

Drop these into a notebook for a fast first look at any run:

```python
import pandas as pd

run = "runs/<name>"
trials  = pd.read_csv(f"{run}/trials.csv")
summary = pd.read_csv(f"{run}/profiles_summary.csv")
ops     = pd.read_csv(f"{run}/operators.csv")

# headline: mean duration per (sf, query), pivoted
trials.groupby(["sf", "query"])["duration"].mean().unstack("sf").round(3)

# scaling factor SF=1 → SF=30 (linear would be 30×)
m = trials.groupby(["sf", "query"])["duration"].mean().unstack("sf")
(m[30] / m[1]).sort_values(ascending=False)

# dominant operator distribution at SF=10
summary[summary.sf == 10]["dominant_operator"].value_counts()

# top 5 most expensive operators at SF=10
ops[ops.sf == 10].nlargest(5, "time_s")[
    ["query", "operator_name", "time_s", "cardinality_actual"]
]
```

---

## Comparing runs

Each run is self-contained, so combining runs in analysis just means loading both and tagging:

```python
def load(name):
    base = f"runs/{name}"
    return (
        pd.read_csv(f"{base}/trials.csv").assign(run=name),
        pd.read_csv(f"{base}/profiles_summary.csv").assign(run=name),
    )

t_base, s_base = load("baseline_v3")
t_opt,  s_opt  = load("opt_clustered_lineitem")

trials_all  = pd.concat([t_base, t_opt])
summary_all = pd.concat([s_base, s_opt])

# baseline vs optimized, mean duration per query at SF=10
trials_all[trials_all.sf == 10] \
    .groupby(["run", "query"])["duration"].mean().unstack("run") \
    .assign(speedup=lambda df: df["baseline_v3"] / df["opt_clustered_lineitem"])
```

---

## Notes and gotchas

- **Always work with mean across trials**, not a single trial. Standard deviation of the mean is the noise floor for any speedup claim.
- **First run of every query is discarded** before the timing trials begin. This is the warmup. You won't see it in `trials.csv`.
- **Profile data comes from a separate, single profiling run per query**, so `profile_summary.latency_s` will not exactly match the mean of `trials.duration` for the same (sf, query) — profiling adds overhead. Use trials for timing claims, profiles for structural analysis.
- **The `parse` subcommand never re-runs queries.** It only re-reads the existing raw JSONs. Safe to run any time, including after the parser changes.
- **`trials.csv` is saved incrementally** — once per query, not at the end. If a run crashes, partial data is preserved.