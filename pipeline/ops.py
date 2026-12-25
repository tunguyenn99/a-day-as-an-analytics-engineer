"""The `ops` schema: run history that Grafana reads.

Every DAG that measures something (data quality, warehouse size, docs coverage,
KPI digest) appends one row per measurement here, so dashboards can show trends
instead of only the latest Airflow log.
"""

import os
import re

import psycopg

DDL = [
    "CREATE SCHEMA IF NOT EXISTS ops",
    """CREATE TABLE IF NOT EXISTS ops.data_quality_results (
        run_id text NOT NULL,
        check_name text NOT NULL,
        severity text NOT NULL CHECK (severity IN ('fail', 'warn')),
        status text NOT NULL CHECK (status IN ('pass', 'fail', 'warn')),
        observed numeric,
        expected numeric,
        detail text,
        checked_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (run_id, check_name))""",
    """CREATE TABLE IF NOT EXISTS ops.table_sizes (
        captured_at timestamptz NOT NULL,
        schema_name text NOT NULL,
        table_name text NOT NULL,
        total_bytes bigint NOT NULL,
        row_estimate bigint NOT NULL,
        PRIMARY KEY (captured_at, schema_name, table_name))""",
    """CREATE TABLE IF NOT EXISTS ops.catalog_coverage (
        captured_at timestamptz NOT NULL DEFAULT now(),
        resource_type text NOT NULL,
        total integer NOT NULL,
        documented integer NOT NULL,
        columns_total integer NOT NULL,
        columns_documented integer NOT NULL,
        tests integer NOT NULL,
        PRIMARY KEY (captured_at, resource_type))""",
    """CREATE TABLE IF NOT EXISTS ops.kpi_digest (
        captured_at timestamptz NOT NULL DEFAULT now(),
        as_of date NOT NULL,
        metric text NOT NULL,
        value numeric,
        baseline numeric,
        zscore numeric,
        is_anomaly boolean NOT NULL,
        PRIMARY KEY (captured_at, metric))""",
]

# Tables pruned by warehouse maintenance, with their timestamp column.
HISTORY = {
    "data_quality_results": "checked_at",
    "table_sizes": "captured_at",
    "catalog_coverage": "captured_at",
    "kpi_digest": "captured_at",
}


def connect():
    """Warehouse connection from the standard PG* environment variables."""
    return psycopg.connect("")


def ensure(conn) -> None:
    for statement in DDL:
        conn.execute(statement)


def schema(layer: str) -> str:
    """dbt schema for a medallion layer, e.g. analytics_platinum.

    The name is interpolated into SQL, so only plain identifiers are accepted.
    """
    name = f"{os.getenv('DBT_SCHEMA', 'analytics')}_{layer}"
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", name):
        raise ValueError(f"Invalid schema name {name!r}")
    return name
