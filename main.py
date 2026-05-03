'''
Record statistics for the TPC-H database.

Usage:
    python main.py  --suffix [suffix]
    OR
    python main.py --sf [sfs] --queries [queries] --trials [trials] --suffix [suffix]

Example:
    Runs all 22 queries (default) for sf 3 and 10 (default), 3 times each (default).
    python main.py --suffix "my_suffix"

    Runs queries 1, 2, 3 for sf 1, 3, 10, 3 times each, and saves the results to "my_suffix".
    python main.py --sf 1 3 10 --queries 1 2 3 --trials 3 --suffix "my_suffix"
'''

import argparse
import os
import duckdb
from dataclasses import dataclass
import time
import pandas as pd

SF_CHOICES = [1, 3, 10, 30, 100, 300, 1000, 3000]
QUERY_CHOICES = list(range(1, 23))


@dataclass
class Trial:
    suffix: str
    sf: int
    query: int
    trial: int
    duration: float = 0
    row_count: int = 0
    profile: str = None

def set_db(sf: int) -> duckdb.DuckDBPyConnection:
    '''
    Select the database for the given sf.
    If the database does not exist, generate the data.
    '''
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


def run_query(db: duckdb.DuckDBPyConnection, suffix: str, sf: int, query: int, trial: int) -> Trial:
    '''Run query for the given trial.'''
    print(f"Running query {query}, trial {trial}...")

    start_time = time.perf_counter()
    rows = db.execute(f"PRAGMA tpch({query});").fetchall()
    duration = time.perf_counter() - start_time

    print(f"Query {query} took {duration} seconds")

    return Trial(suffix=suffix, sf=sf, query=query, trial=trial, duration=duration, row_count=len(rows))

def run_trial(db: duckdb.DuckDBPyConnection, suffix: str, sf: int, query: int, trial: int) -> Trial:
    '''Run query for the given trial, and save the profile.'''
    profile = f"profiles/{suffix}/{sf}_{query}_{trial}.json"
    db.execute(f"PRAGMA profiling_output = '{profile}'")
    result = run_query(db, suffix, sf, query, trial)
    result.profile = profile
    return result

def run_warmup(db: duckdb.DuckDBPyConnection, query: int) -> None:
    '''Run query for the first time to warm up the database. First run is always an outlier, very slow.'''
    db.execute("PRAGMA disable_profiling;")
    db.execute(f"PRAGMA tpch({query});")
    db.execute("PRAGMA enable_profiling = 'json';")
    db.execute("PRAGMA profiling_mode = 'detailed';")

def benchmark_sf(sf: int, suffix: str, queries: list[int], trials: int) -> list[Trial]:
    '''Benchmark the selected queries for the given sf.'''
    results = []
    db = set_db(sf)
    for query in queries:
        run_warmup(db, query)
        for trial in range(trials):
            try: 
                results.append(run_trial(db, suffix, sf, query, trial))
            except Exception as e:
                print(f"Error running query {query}, trial {trial}: {e}")
    db.close()
    return results

def main(args: argparse.Namespace) -> None:
    '''Main function to run the benchmark.'''
    os.makedirs(f"databases", exist_ok=True)
    os.makedirs(f"profiles/{args.suffix}", exist_ok=True)
    os.makedirs(f"results", exist_ok=True)
    all_results = []

    for sf in args.sf:
        benchmark_results = benchmark_sf(sf, args.suffix, args.queries, args.trials)
        all_results.extend(benchmark_results)

    df = pd.DataFrame(all_results)
    df.to_csv(f"results/{args.suffix}.csv", index=False)
    print(f"Results saved to results/{args.suffix}.csv")


def parse_args() -> argparse.Namespace:
    '''Parse the command line arguments.'''
    p = argparse.ArgumentParser()
    p.add_argument("--sf", nargs="+", type=int, choices=SF_CHOICES, default=[3, 10])
    p.add_argument("--queries", nargs="+", type=int, choices=QUERY_CHOICES, default=QUERY_CHOICES)
    p.add_argument("--trials", type=int, default=3)
    p.add_argument("--suffix", required=True)

    args = p.parse_args() 
    args.sf = sorted(set(args.sf))
    args.queries = sorted(set(args.queries))
    return args

if __name__ == "__main__":
    args = parse_args()
    main(args)
