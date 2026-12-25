"""Cross-model data quality checks that run after the marts are published.

dbt tests guard each model on its own. These checks compare models with each
other and with the landing load, which is where silent fan-outs and partial
loads show up. Each check returns (observed, expected) and passes when the two
are within `tolerance`. Results are written to ops.data_quality_results.
"""

from dataclasses import dataclass
import json

from pipeline import ops


@dataclass(frozen=True)
class Check:
    name: str
    description: str
    sql: str
    tolerance: float = 0.0
    severity: str = "fail"  # "warn" records the result without failing the DAG


CHECKS = [
    Check(
        "finance_gross_matches_orders",
        "Gross revenue in mart_finance_daily equals the sum over fct_orders.",
        """select (select coalesce(sum(gross_revenue_usd), 0) from {platinum}.mart_finance_daily),
                  (select coalesce(sum(gross_revenue_usd), 0) from {gold}.fct_orders)""",
        tolerance=0.01,
    ),
    Check(
        "finance_refunds_match_refund_facts",
        "Refunds in mart_finance_daily equal the sum over fct_refunds.",
        """select (select coalesce(sum(refund_amount_usd), 0) from {platinum}.mart_finance_daily),
                  (select coalesce(sum(refund_amount_usd), 0) from {gold}.fct_refunds)""",
        tolerance=0.01,
    ),
    Check(
        "product_net_matches_finance",
        "Net revenue by product adds up to net revenue by day.",
        """select (select coalesce(sum(net_revenue_usd), 0) from {platinum}.mart_product_daily),
                  (select coalesce(sum(net_revenue_usd), 0) from {platinum}.mart_finance_daily)""",
        tolerance=0.01,
    ),
    Check(
        "marketing_sessions_match_facts",
        "Sessions in mart_marketing_daily equal the rows in fct_sessions.",
        """select (select coalesce(sum(sessions), 0) from {platinum}.mart_marketing_daily),
                  (select count(*) from {gold}.fct_sessions)""",
    ),
    Check(
        "funnel_steps_never_increase",
        "No funnel row where a later step has more sessions than an earlier one.",
        """select count(*), 0 from {platinum}.mart_funnel_daily
           where not (sessions >= reached_products and reached_products >= reached_cart
                  and reached_cart >= reached_shipping and reached_shipping >= reached_billing
                  and reached_billing >= reached_thank_you)""",
    ),
    Check(
        "conversion_rate_in_range",
        "Session conversion rate stays within [0, 1].",
        """select count(*), 0 from {platinum}.mart_marketing_daily
           where session_conversion_rate < 0 or session_conversion_rate > 1""",
    ),
    Check(
        "finance_mart_covers_latest_event",
        "Days between the latest order/refund and the last day in mart_finance_daily.",
        """select greatest(0, greatest(
                    (select max(order_date) from {gold}.fct_orders),
                    (select max(refund_date) from {gold}.fct_refunds))
                  - (select max(date_day) from {platinum}.mart_finance_daily)), 0""",
    ),
    Check(
        "landing_matches_last_extraction",
        "Landing tables whose row count differs from the last ingestion_runs entry.",
        """with last_run as (
               select row_counts from landing_web_analytics.ingestion_runs
               order by published_at desc limit 1),
           actual(table_name, row_count) as (
               select 'website_sessions', count(*) from landing_web_analytics.website_sessions
               union all select 'website_pageviews', count(*) from landing_web_analytics.website_pageviews
               union all select 'orders', count(*) from landing_web_analytics.orders
               union all select 'order_items', count(*) from landing_web_analytics.order_items
               union all select 'order_item_refunds', count(*) from landing_web_analytics.order_item_refunds
               union all select 'products', count(*) from landing_web_analytics.products)
           select count(*) filter (
                      where a.row_count is distinct from (r.row_counts ->> a.table_name)::bigint), 0
           from actual a left join last_run r on true""",
    ),
    Check(
        "landing_no_row_drop",
        "Source tables that lost more than 1% of rows since the previous extraction.",
        """with runs as (
               select row_counts, row_number() over (order by published_at desc) as n
               from landing_web_analytics.ingestion_runs)
           select count(*), 0
           from runs cur
           join runs prev on prev.n = 2
           cross join lateral jsonb_each_text(cur.row_counts) as c(table_name, row_count)
           where cur.n = 1
             and c.row_count::bigint < 0.99 * (prev.row_counts ->> c.table_name)::bigint""",
        severity="warn",
    ),
]

BY_NAME = {check.name: check for check in CHECKS}


def evaluate(check: Check, observed, expected) -> str:
    if observed is None or expected is None:
        return check.severity
    if abs(float(observed) - float(expected)) <= check.tolerance:
        return "pass"
    return check.severity


def run_check(conn, check: Check, run_id: str) -> dict:
    query = check.sql.format(platinum=ops.schema("platinum"), gold=ops.schema("gold"))
    observed, expected = conn.execute(query).fetchone()
    status = evaluate(check, observed, expected)
    conn.execute(
        """insert into ops.data_quality_results
           (run_id, check_name, severity, status, observed, expected, detail)
           values (%s, %s, %s, %s, %s, %s, %s)
           on conflict (run_id, check_name) do update set
             status = excluded.status, observed = excluded.observed,
             expected = excluded.expected, checked_at = now()""",
        (
            run_id,
            check.name,
            check.severity,
            status,
            observed,
            expected,
            check.description,
        ),
    )
    result = {
        "check": check.name,
        "status": status,
        "observed": None if observed is None else float(observed),
        "expected": None if expected is None else float(expected),
    }
    print(json.dumps(result), flush=True)
    return result


def summary(conn, run_id: str) -> dict:
    rows = conn.execute(
        "select status, count(*) from ops.data_quality_results where run_id = %s group by 1",
        (run_id,),
    ).fetchall()
    return {status: count for status, count in rows}
