"""Build the dbt medallion layer by layer once a new landing load is published.

A dbt source freshness check runs first. Each layer is its own Cosmos task
group (one task per model, tests after the group), so a failure points at the
layer and model that broke. The snapshot runs between silver and gold because
dim_product_history reads it.
"""

from datetime import timedelta

from airflow import DAG
from airflow.operators.bash import BashOperator
from airflow.operators.empty import EmptyOperator
from cosmos import (
    DbtTaskGroup,
    ExecutionConfig,
    ProfileConfig,
    ProjectConfig,
    RenderConfig,
)
from cosmos.constants import LoadMode, TestBehavior

from common import DBT, DEFAULT_ARGS, LANDING, MARTS, PROJECT, START, dbt_command

PROFILE = ProfileConfig(
    profile_name="analytics_engineering",
    target_name="prod",
    profiles_yml_filepath=PROJECT / "profiles.yml",
)

LAYERS = [
    ("bronze", "tag:bronze"),
    ("silver", "tag:silver"),
    ("snapshot", "resource_type:snapshot"),
    ("gold", "tag:gold"),
    ("platinum", "tag:platinum"),
]


# Written by `dbt parse` in the Dockerfile; see the comment there.
MANIFEST = PROJECT / "manifest" / "manifest.json"


def layer(group_id: str, selector: str) -> DbtTaskGroup:
    return DbtTaskGroup(
        group_id=group_id,
        project_config=ProjectConfig(dbt_project_path=PROJECT, manifest_path=MANIFEST),
        profile_config=PROFILE,
        execution_config=ExecutionConfig(dbt_executable_path=DBT),
        render_config=RenderConfig(
            dbt_executable_path=DBT,
            load_method=LoadMode.DBT_MANIFEST,
            select=[selector],
            test_behavior=TestBehavior.AFTER_ALL,
            # Scheduling uses the explicit LANDING/MARTS datasets in common.py;
            # one dataset per model would only clutter the Datasets view.
            emit_datasets=False,
        ),
    )


with DAG(
    "web_analytics_transform",
    description="dbt medallion build: bronze, silver, snapshot, gold, platinum",
    start_date=START,
    schedule=[LANDING],
    catchup=False,
    max_active_runs=1,
    default_args=DEFAULT_ARGS,
    dagrun_timeout=timedelta(hours=3),
    tags=["dbt", "medallion"],
    doc_md=__doc__,
) as dag:
    # Stale sources alert (failure callback) but do not block the build: a
    # manual rebuild on old data is still a valid rebuild. On the normal path
    # this DAG only starts right after a landing publish, so it passes.
    freshness = BashOperator(
        task_id="source_freshness",
        bash_command=dbt_command("source freshness"),
        cwd=str(PROJECT),
        retries=0,
    )
    checked = EmptyOperator(task_id="freshness_checked", trigger_rule="all_done")
    freshness >> checked
    previous = checked
    for group_id, selector in LAYERS:
        group = layer(group_id, selector)
        previous >> group
        previous = group
    published = EmptyOperator(task_id="marts_published", outlets=MARTS)
    previous >> published
