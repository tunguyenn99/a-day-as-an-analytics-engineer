"""Weekly warehouse housekeeping.

Full extractions rewrite every landing table and dbt rebuilds every model, which
leaves dead tuples behind; VACUUM ANALYZE reclaims them and refreshes planner
statistics. Table sizes are recorded so the capacity dashboard can show growth
against the Supabase Free quota (500 MB).
"""

from pipeline import ops

LAYERS = ("bronze", "silver", "gold", "platinum", "history")


def managed_schemas() -> list[str]:
    return ["landing_web_analytics", "ops", *(ops.schema(layer) for layer in LAYERS)]


def tables(conn) -> list[tuple[str, str]]:
    return conn.execute(
        """select n.nspname, c.relname from pg_class c
           join pg_namespace n on n.oid = c.relnamespace
           where c.relkind in ('r', 'p') and n.nspname = any(%s)
           order by 1, 2""",
        (managed_schemas(),),
    ).fetchall()


def vacuum_analyze(conn) -> int:
    """Needs an autocommit connection: VACUUM cannot run inside a transaction."""
    count = 0
    for schema_name, table_name in tables(conn):
        conn.execute(f'VACUUM (ANALYZE) "{schema_name}"."{table_name}"')
        count += 1
    return count


def record_sizes(conn) -> int:
    (captured_at,) = conn.execute("select now()").fetchone()
    rows = conn.execute(
        """select n.nspname, c.relname, pg_total_relation_size(c.oid),
                  greatest(c.reltuples, 0)::bigint
           from pg_class c join pg_namespace n on n.oid = c.relnamespace
           where c.relkind in ('r', 'p', 'm') and n.nspname = any(%s)""",
        (managed_schemas(),),
    ).fetchall()
    for schema_name, table_name, total_bytes, row_estimate in rows:
        conn.execute(
            """insert into ops.table_sizes
               (captured_at, schema_name, table_name, total_bytes, row_estimate)
               values (%s, %s, %s, %s, %s)""",
            (captured_at, schema_name, table_name, total_bytes, row_estimate),
        )
    return len(rows)


def prune(conn, retention_days: int) -> dict:
    deleted = {}
    for table, column in ops.HISTORY.items():
        cursor = conn.execute(
            f"delete from ops.{table} where {column} < now() - make_interval(days => %s)",
            (retention_days,),
        )
        deleted[table] = cursor.rowcount
    return deleted
