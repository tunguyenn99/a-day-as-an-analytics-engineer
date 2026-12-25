"""Weekly warehouse housekeeping: vacuum, size history and ops retention.

Runs on Sunday night, outside the daily ingest window, so VACUUM does not
compete with the full extraction for locks or I/O.
"""

import os

from airflow import DAG
from airflow.operators.python import PythonOperator
import psycopg

from common import DEFAULT_ARGS, START
from pipeline import maintenance, ops

RETENTION_DAYS = int(os.getenv("OPS_RETENTION_DAYS", "180"))


def vacuum():
    with psycopg.connect("", autocommit=True) as conn:
        print(f"Vacuumed {maintenance.vacuum_analyze(conn)} tables")


def sizes():
    with ops.connect() as conn:
        ops.ensure(conn)
        print(f"Recorded {maintenance.record_sizes(conn)} table sizes")


def prune():
    with ops.connect() as conn:
        print(maintenance.prune(conn, RETENTION_DAYS))


with DAG(
    "warehouse_maintenance",
    description="VACUUM ANALYZE, table size history and ops retention",
    start_date=START,
    schedule="0 3 * * 0",
    catchup=False,
    max_active_runs=1,
    default_args=DEFAULT_ARGS,
    tags=["maintenance", "warehouse"],
    doc_md=__doc__,
) as dag:
    (
        PythonOperator(task_id="vacuum_analyze", python_callable=vacuum)
        >> PythonOperator(task_id="record_table_sizes", python_callable=sizes)
        >> PythonOperator(task_id="prune_ops_history", python_callable=prune)
    )
