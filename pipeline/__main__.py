"""Run the DAG steps by hand, outside Airflow.

    python -m pipeline quality            # all reconciliation checks
    python -m pipeline kpi                # KPI digest (printed, stored)
    python -m pipeline coverage [target]  # docs coverage from dbt artifacts
    python -m pipeline maintenance        # VACUUM ANALYZE + sizes + prune

Uses the same PG* environment variables as dbt and the ingestion.
"""

import argparse
from datetime import datetime, timezone
from pathlib import Path

import psycopg

from pipeline import catalog, kpi, maintenance, ops, quality


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pipeline")
    parser.add_argument("step", choices=["quality", "kpi", "coverage", "maintenance"])
    parser.add_argument("target", nargs="?", default="dbt/target")
    args = parser.parse_args(argv)

    if args.step == "maintenance":
        with psycopg.connect("", autocommit=True) as conn:
            maintenance.vacuum_analyze(conn)
    with ops.connect() as conn:
        ops.ensure(conn)
        if args.step == "quality":
            run_id = "manual__" + datetime.now(timezone.utc).isoformat()
            for check in quality.CHECKS:
                quality.run_check(conn, check, run_id)
            counts = quality.summary(conn, run_id)
            print(counts)
            return 1 if counts.get("fail") else 0
        if args.step == "kpi":
            as_of, results = kpi.build(conn)
            kpi.store(conn, as_of, results)
            print(kpi.message(as_of, results))
        elif args.step == "coverage":
            rows = catalog.load(Path(args.target))
            catalog.store(conn, rows)
            for row in rows:
                print(row)
        elif args.step == "maintenance":
            print(f"sizes recorded: {maintenance.record_sizes(conn)}")
            print(f"pruned: {maintenance.prune(conn, 180)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
