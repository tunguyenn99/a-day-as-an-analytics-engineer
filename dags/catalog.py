"""Refresh dbt docs, measure documentation coverage and sync OpenMetadata.

Coverage is tracked over time in ops.catalog_coverage. The OpenMetadata sync is
skipped unless OPENMETADATA_HOST/OPENMETADATA_JWT are set and the ingestion SDK
is installed (METADATA_BIN); the CD workflow does the same sync on deploy.
"""

import os
import shutil

from airflow import DAG
from airflow.operators.bash import BashOperator
from airflow.operators.python import PythonOperator, ShortCircuitOperator

from common import DEFAULT_ARGS, MARTS, PROJECT, START, dbt_command
from pipeline import catalog, ops


def record_coverage():
    rows = catalog.load(PROJECT / "target")
    with ops.connect() as conn:
        ops.ensure(conn)
        catalog.store(conn, rows)
    for row in rows:
        print(row)


def openmetadata_configured():
    binary = os.getenv("METADATA_BIN", "metadata")
    ready = all(os.getenv(v) for v in ("OPENMETADATA_HOST", "OPENMETADATA_JWT"))
    if not ready or shutil.which(binary) is None:
        print("OpenMetadata is not configured here; skipping the sync.")
        return False
    return True


with DAG(
    "web_analytics_catalog",
    description="dbt docs, documentation coverage and OpenMetadata sync",
    start_date=START,
    schedule=MARTS,
    catchup=False,
    max_active_runs=1,
    default_args=DEFAULT_ARGS,
    tags=["catalog", "governance"],
    doc_md=__doc__,
) as dag:
    docs = BashOperator(
        task_id="dbt_docs_generate",
        bash_command=dbt_command("docs generate"),
        cwd=str(PROJECT),
    )
    coverage = PythonOperator(
        task_id="record_doc_coverage", python_callable=record_coverage
    )
    configured = ShortCircuitOperator(
        task_id="openmetadata_configured",
        python_callable=openmetadata_configured,
        ignore_downstream_trigger_rules=False,
    )
    sync = BashOperator(
        task_id="openmetadata_sync",
        bash_command="python -m scripts.metadata_ingest --mode full --state unused",
        cwd=str(PROJECT.parent),
    )
    docs >> coverage
    docs >> configured >> sync
