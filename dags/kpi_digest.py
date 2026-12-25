"""Daily KPI digest for the business, with a z-score anomaly flag.

Compares the latest day in the marts with the 28 days before it, stores the
numbers in ops.kpi_digest and posts a short summary to DIGEST_WEBHOOK_URL
(Slack-compatible) when it is set. Anomalies are flagged, not failed: a strange
sales day is something to look at, not a broken pipeline.
"""

import os

from airflow import DAG
from airflow.operators.python import PythonOperator

from callbacks import post_text
from common import DEFAULT_ARGS, MARTS, START
from pipeline import kpi, ops


def compute():
    with ops.connect() as conn:
        ops.ensure(conn)
        as_of, results = kpi.build(conn)
        kpi.store(conn, as_of, results)
    return kpi.message(as_of, results)


def send(ti):
    text = ti.xcom_pull(task_ids="compute_kpis")
    print(text)
    if not post_text(os.getenv("DIGEST_WEBHOOK_URL"), text):
        print("DIGEST_WEBHOOK_URL is not set or unreachable; digest only logged.")


with DAG(
    "web_analytics_kpi_digest",
    description="KPI digest with anomaly flags after each mart publish",
    start_date=START,
    schedule=MARTS,
    catchup=False,
    max_active_runs=1,
    default_args=DEFAULT_ARGS,
    tags=["reporting", "business"],
    doc_md=__doc__,
) as dag:
    metrics = PythonOperator(task_id="compute_kpis", python_callable=compute)
    notify = PythonOperator(task_id="send_digest", python_callable=send)
    metrics >> notify
