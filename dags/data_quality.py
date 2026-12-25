"""Cross-model reconciliation after every mart publish.

One task per check so the grid view shows exactly which rule broke. Every
result, passing or not, lands in ops.data_quality_results for the Data Quality
dashboard. The final gate fails the run if any blocking check failed.
"""

from airflow import DAG
from airflow.exceptions import AirflowFailException
from airflow.operators.python import PythonOperator

from common import DEFAULT_ARGS, MARTS, START
from pipeline import ops, quality

RUN_ID = "{{ run_id }}"


def prepare():
    with ops.connect() as conn:
        ops.ensure(conn)


def check(name, run_id):
    with ops.connect() as conn:
        result = quality.run_check(conn, quality.BY_NAME[name], run_id)
    if result["status"] == "fail":
        raise AirflowFailException(f"{name} failed: {result}")


def gate(run_id):
    with ops.connect() as conn:
        counts = quality.summary(conn, run_id)
    print(f"Data quality summary: {counts}")
    missing = len(quality.CHECKS) - sum(counts.values())
    if counts.get("fail") or missing:
        raise AirflowFailException(
            f"{counts.get('fail', 0)} check(s) failed, {missing} not recorded"
        )


with DAG(
    "web_analytics_data_quality",
    description="Reconcile marts against facts and landing after each build",
    start_date=START,
    schedule=MARTS,
    catchup=False,
    max_active_runs=1,
    default_args={**DEFAULT_ARGS, "retries": 0},
    tags=["quality", "observability"],
    doc_md=__doc__,
) as dag:
    start = PythonOperator(task_id="prepare_ops_schema", python_callable=prepare)
    finish = PythonOperator(
        task_id="quality_gate",
        python_callable=gate,
        op_kwargs={"run_id": RUN_ID},
        trigger_rule="all_done",
    )
    for item in quality.CHECKS:
        task = PythonOperator(
            task_id=item.name,
            python_callable=check,
            op_kwargs={"name": item.name, "run_id": RUN_ID},
            doc_md=item.description,
        )
        start >> task >> finish
