"""Shared settings for the web analytics DAGs.

The DAGs are chained with Airflow Datasets instead of one large DAG:

    web_analytics_ingest      --LANDING-->  web_analytics_transform
    web_analytics_transform   --MARTS---->  web_analytics_data_quality
                                            web_analytics_catalog
                                            web_analytics_kpi_digest
    warehouse_maintenance     (weekly, independent)

Each DAG can be re-run or paused on its own, and the Datasets view in the
Airflow UI shows how they depend on each other.
"""

import os
from datetime import datetime, timedelta
from pathlib import Path

from airflow.datasets import Dataset

from callbacks import notify_failure

PROJECT = Path(os.getenv("DBT_PROJECT_DIR", "/opt/airflow/project/dbt"))
DBT = os.getenv("DBT_EXECUTABLE_PATH", "/opt/airflow/dbt-venv/bin/dbt")
DBT_ARGS = f"--project-dir {PROJECT} --profiles-dir {PROJECT} --target prod"

START = datetime(2026, 1, 1)

# AIP-60 URIs: postgres://host:port/database/schema/table. ingestion_runs is
# written last in the landing transaction, so it marks a complete publish.
WAREHOUSE = "postgres://warehouse:5432/postgres"
LANDING = Dataset(f"{WAREHOUSE}/landing_web_analytics/ingestion_runs")
MART_NAMES = [
    "mart_marketing_daily",
    "mart_funnel_daily",
    "mart_landing_page_daily",
    "mart_finance_daily",
    "mart_product_daily",
    "mart_customer_cohorts",
]
# Updated together by web_analytics_transform; consumers wait for all six.
MARTS = [Dataset(f"{WAREHOUSE}/analytics_platinum/{name}") for name in MART_NAMES]

DEFAULT_ARGS = {
    "owner": "analytics-engineering",
    "retries": 2,
    "retry_delay": timedelta(minutes=2),
    "on_failure_callback": notify_failure,
}


def dbt_command(command: str) -> str:
    """Shell command for a dbt CLI call against the production target."""
    return f"{DBT} {command} {DBT_ARGS}"
