'''
Record statistics for the TPC-H database.

Usage:
    python main.py --name [run_name]
    OR
    python main.py --sf [sfs] --queries [queries] --trials [trials] --name [run_name]

Example:
    Runs all 22 queries (default) for sf 3 and 10 (default), 3 times each (default).
    python main.py --name baseline

    Runs queries 1, 2, 3 for sf 1, 3, 10, 3 times each, into runs/my_run/.
    python main.py --sf 1 3 10 --queries 1 2 3 --trials 3 --name my_run

Output layout (per run):
    runs/{name}/
        metadata.json           run config + machine info
        trials.csv              one row per (sf, query, trial)
        profiles_summary.csv    one row per (sf, query), parsed from raw profile
        operators.csv           one row per operator instance, parsed from raw profile
        profiles_raw/           untouched DuckDB profile JSON, one per (sf, query)
'''

import argparse
import datetime
import json
import os
import platform
import re
import socket
import sys
import time
from dataclasses import dataclass

import duckdb
import pandas as pd
import psutil

SF_CHOICES = [1, 3, 10, 30, 100, 300, 1000, 3000]
QUERY_CHOICES = list(range(1, 23))


@dataclass
class Trial:
    sf: int
    query: int
    trial: int
    timestamp: str = ""
    duration: float = 0
    row_count: int = 0


def set_db(sf: int) -> duckdb.DuckDBPyConnection:
    '''Select the database for the given sf, generating data if missing.'''
    print(f"Switching to sf{sf} database...")

    db_path = f"databases/tpch_sf{sf}.db"
    exists = os.path.exists(db_path)

    db = duckdb.connect(db_path)
    db.execute("INSTALL tpch;")
    db.execute("LOAD tpch;")

    if not exists:
        print(f"Generating TPC-H data for SF={sf}...")
        db.execute(f"CALL dbgen(sf={sf});")

    return db


def run_query(db: duckdb.DuckDBPyConnection, sf: int, query: int, trial: int) -> Trial:
    '''Run query for the given trial. Profiling must be disabled by caller.'''
    print(f"Running query {query}, trial {trial}...")

    timestamp = datetime.datetime.now().isoformat(timespec="seconds")
    start_time = time.perf_counter()
    rows = db.execute(f"PRAGMA tpch({query});").fetchall()
    duration = time.perf_counter() - start_time

    print(f"Query {query} took {duration} seconds")
    return Trial(sf=sf, query=query, trial=trial,
                 timestamp=timestamp, duration=duration, row_count=len(rows))


def run_warmup(db: duckdb.DuckDBPyConnection, query: int) -> None:
    '''First run discards JIT/cache effects. fetchall() forces execution (PRAGMA tpch is lazy).'''
    db.execute(f"PRAGMA tpch({query});").fetchall()


def capture_profile(db: duckdb.DuckDBPyConnection, raw_dir: str, sf: int, query: int) -> str:
    '''Run query once with detailed profiling. Re-disables profiling on exit, even on failure.'''
    profile = f"{raw_dir}/{sf}_{query}.json"
    db.execute("PRAGMA enable_profiling = 'json';")
    db.execute("PRAGMA profiling_mode = 'detailed';")
    db.execute(f"PRAGMA profiling_output = '{profile}';")
    try:
        db.execute(f"PRAGMA tpch({query});").fetchall()
    finally:
        db.execute("PRAGMA disable_profiling;")
    return profile


def save_trials(results: list[Trial], run_dir: str) -> None:
    pd.DataFrame(results).to_csv(f"{run_dir}/trials.csv", index=False)


def write_metadata(args: argparse.Namespace, run_dir: str) -> None:
    '''Snapshot machine + run config alongside the CSVs.'''
    meta = {
        "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
        "hostname": socket.gethostname(),
        "os": f"{platform.system()} {platform.release()}",
        "cpu": platform.processor() or platform.machine(),
        "cpu_count": os.cpu_count(),
        "ram_gb": round(psutil.virtual_memory().total / 1e9, 2),
        "duckdb": duckdb.__version__,
        "args": vars(args),
    }
    with open(f"{run_dir}/metadata.json", "w") as f:
        json.dump(meta, f, indent=2)


def parse_profile(path: str) -> tuple[dict, list[dict]]:
    '''Extract summary + flat operator list from one DuckDB profile JSON.'''
    with open(path) as f:
        prof = json.load(f)

    ops: list[dict] = []

    def walk(node: dict, parent_id: int | None, depth: int) -> None:
        oid = len(ops)
        est = node.get("extra_info", {}).get("Estimated Cardinality")
        try:
            est = int(est) if est is not None else None
        except (TypeError, ValueError):
            est = None
        ops.append({
            "operator_id": oid,
            "parent_id": parent_id,
            "depth": depth,
            "operator_name": node.get("operator_name", ""),
            "time_s": node.get("operator_timing", 0),
            "cardinality_actual": node.get("operator_cardinality"),
            "cardinality_estimated": est,
        })
        for child in node.get("children", []):
            walk(child, oid, depth + 1)

    for child in prof.get("children", []):
        walk(child, None, 0)

    latency = prof.get("latency", 0) or 0
    cpu_time = prof.get("cpu_time", 0) or 0
    dom = max(ops, key=lambda o: o["time_s"], default=None)

    summary = {
        "latency_s": latency,
        "cpu_time_s": cpu_time,
        "peak_buffer_memory_bytes": prof.get("system_peak_buffer_memory", 0),
        "peak_temp_dir_bytes": prof.get("system_peak_temp_dir_size", 0),
        "bytes_read": prof.get("total_bytes_read", 0),
        "bytes_written": prof.get("total_bytes_written", 0),
        "rows_returned": prof.get("rows_returned", 0),
        "cumulative_rows_scanned": prof.get("cumulative_rows_scanned", 0),
        "cumulative_cardinality": prof.get("cumulative_cardinality", 0),
        "blocked_thread_time_s": prof.get("blocked_thread_time", 0),
        "total_memory_allocated_bytes": prof.get("total_memory_allocated", 0),
        "dominant_operator": dom["operator_name"] if dom else "",
        "dominant_operator_time_s": dom["time_s"] if dom else 0,
        "dominant_operator_pct": (dom["time_s"] / cpu_time) if dom and cpu_time else 0,
        "n_operators": len(ops),
        "max_depth": max((o["depth"] for o in ops), default=0),
    }
    return summary, ops


PROFILE_FNAME_RE = re.compile(r"^(\d+)_(\d+)\.json$")


def build_analysis(run_dir: str) -> None:
    '''Parse every raw profile in the run dir into summary + operator CSVs.'''
    raw_dir = f"{run_dir}/profiles_raw"
    cpu_count = os.cpu_count() or 1
    summary_rows: list[dict] = []
    operator_rows: list[dict] = []
    for fname in sorted(os.listdir(raw_dir)):
        m = PROFILE_FNAME_RE.match(fname)
        if not m:
            continue
        sf, query = int(m.group(1)), int(m.group(2))
        summary, ops = parse_profile(f"{raw_dir}/{fname}")
        eff = summary["cpu_time_s"] / (summary["latency_s"] * cpu_count) if summary["latency_s"] else 0
        summary_rows.append({"sf": sf, "query": query, **summary, "parallelism_efficiency": eff})
        for op in ops:
            operator_rows.append({"sf": sf, "query": query, **op})
    pd.DataFrame(summary_rows).to_csv(f"{run_dir}/profiles_summary.csv", index=False)
    pd.DataFrame(operator_rows).to_csv(f"{run_dir}/operators.csv", index=False)


def benchmark_sf(
    sf: int,
    run_dir: str,
    queries: list[int],
    trials: int,
    results: list[Trial],
) -> None:
    '''Benchmark queries for the given sf. Mutates `results`; saves trials.csv after each query.'''
    raw_dir = f"{run_dir}/profiles_raw"
    db = set_db(sf)
    try:
        db.execute("PRAGMA disable_profiling;")
        for query in queries:
            run_warmup(db, query)
            for trial in range(trials):
                try:
                    results.append(run_query(db, sf, query, trial))
                except Exception as e:
                    print(f"Error running query {query}, trial {trial}: {e}")
            try:
                capture_profile(db, raw_dir, sf, query)
            except Exception as e:
                print(f"Error capturing profile for query {query}: {e}")
            save_trials(results, run_dir)
    finally:
        db.close()


def main(args: argparse.Namespace) -> None:
    '''Main function to run the benchmark.'''
    run_dir = f"runs/{args.name}"
    if os.path.exists(run_dir):
        raise SystemExit(f"--name '{args.name}' already exists at {run_dir}; pick a different one")

    os.makedirs("databases", exist_ok=True)
    os.makedirs(f"{run_dir}/profiles_raw")

    write_metadata(args, run_dir)

    results: list[Trial] = []
    try:
        for sf in args.sf:
            benchmark_sf(sf, run_dir, args.queries, args.trials, results)
    finally:
        try:
            build_analysis(run_dir)
        except Exception as e:
            print(f"Error building analysis: {e}")
        print(f"Run saved to {run_dir}/")


def parse_args() -> argparse.Namespace:
    '''Parse the command line arguments.'''
    p = argparse.ArgumentParser()
    p.add_argument("--sf", nargs="+", type=int, choices=SF_CHOICES, default=[3, 10])
    p.add_argument("--queries", nargs="+", type=int, choices=QUERY_CHOICES, default=QUERY_CHOICES)
    p.add_argument("--trials", type=int, default=3)
    p.add_argument("--name", required=True, help="run name; output goes to runs/{name}/")

    args = p.parse_args()
    if "/" in args.name or "\\" in args.name:
        p.error("--name must not contain path separators")
    args.sf = sorted(set(args.sf))
    args.queries = sorted(set(args.queries))
    return args

if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "parse":
        if len(sys.argv) != 3:
            sys.exit("usage: python main.py parse runs/<name>")
        build_analysis(sys.argv[2])
    else:
        main(parse_args())
