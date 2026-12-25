"""Extract the web_analytics source into landing, then confirm what was published."""

from datetime import timedelta
import os
from pathlib import Path

from airflow import DAG
from airflow.exceptions import AirflowFailException
from airflow.operators.python import PythonOperator

from common import DEFAULT_ARGS, LANDING, START
from ingestion.web_analytics import ingest, source_connection
from pipeline import ops, quality

FIXTURE = os.getenv("INGESTION_MODE", "remote") == "fixture"


def check_source():
    """Fail fast with a clear error before opening a long extraction."""
    if FIXTURE:
        path = Path(__file__).resolve().parents[1] / "sample_data/web_analytics.json"
        if not path.exists():
            raise AirflowFailException(f"Fixture not found: {path}")
        return
    with source_connection() as conn, conn.cursor() as cursor:
        cursor.execute("SELECT 1 AS ok")
        cursor.fetchone()


def verify_landing(run_id):
    with ops.connect() as conn:
        ops.ensure(conn)
        result = quality.run_check(
            conn, quality.BY_NAME["landing_matches_last_extraction"], run_id
        )
    if result["status"] != "pass":
        raise AirflowFailException(f"Landing does not match the extraction: {result}")


with DAG(
    "web_analytics_ingest",
    description="Full extraction of SQL Server web_analytics into landing",
    start_date=START,
    schedule="0 1 * * *",
    catchup=False,
    max_active_runs=1,
    default_args=DEFAULT_ARGS,
    dagrun_timeout=timedelta(hours=2),
    tags=["ingestion", "landing"],
    doc_md=__doc__,
) as dag:
    source = PythonOperator(task_id="check_source", python_callable=check_source)
    extract = PythonOperator(
        task_id="extract_and_publish",
        python_callable=ingest,
        op_kwargs={
            "fixture": FIXTURE,
            "archive": os.getenv("INGESTION_ARCHIVE", "true").lower() == "true",
        },
    )
    verify = PythonOperator(
        task_id="verify_landing",
        python_callable=verify_landing,
        op_kwargs={"run_id": "ingest__{{ run_id }}"},
        outlets=[LANDING],
    )
    source >> extract >> verify
