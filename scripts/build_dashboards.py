"""Generate the Grafana dashboards in observability/dashboards/.

Hand-editing Grafana JSON does not scale past a few panels, so the dashboards
are described here in Python and written out as provisioned JSON:

    python -m scripts.build_dashboards          # rewrite the JSON files
    python -m scripts.build_dashboards --check  # fail if the JSON is stale (CI)

Business dashboards read the Platinum marts (plus a few Gold facts) from the
Warehouse datasource. Platform dashboards read the Airflow metadata database,
the ops schema, Postgres statistics, Prometheus and Loki.
"""

import argparse
import json
from pathlib import Path
import sys

OUT = Path(__file__).resolve().parents[1] / "observability" / "dashboards"

WAREHOUSE = {"type": "postgres", "uid": "warehouse"}
AIRFLOW = {"type": "postgres", "uid": "airflow"}
PROMETHEUS = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}

P = "${schema}_platinum"
G = "${schema}_gold"
GRAIN = "date_trunc('$grain', {col})::timestamp"
HISTORY = {"from": "2012-03-19T00:00:00Z", "to": "2015-03-20T00:00:00Z"}
RECENT = {"from": "now-7d", "to": "now"}

GREEN, YELLOW, ORANGE, RED, BLUE = "green", "yellow", "orange", "red", "blue"


# --------------------------------------------------------------------------
# Panel builders
# --------------------------------------------------------------------------


class Layout:
    """Places panels left to right on a 24-column grid, wrapping rows."""

    def __init__(self):
        self.x = self.y = self.row_h = 0
        self.panels = []

    def add(self, panel, w, h):
        if self.x + w > 24:
            self.x, self.y, self.row_h = 0, self.y + self.row_h, 0
        panel["id"] = len(self.panels) + 1
        panel["gridPos"] = {"x": self.x, "y": self.y, "w": w, "h": h}
        self.x += w
        self.row_h = max(self.row_h, h)
        self.panels.append(panel)

    def row(self, title):
        if self.x:
            self.x, self.y, self.row_h = 0, self.y + self.row_h, 0
        self.panels.append(
            {
                "id": len(self.panels) + 1,
                "type": "row",
                "title": title,
                "collapsed": False,
                "panels": [],
                "gridPos": {"x": 0, "y": self.y, "w": 24, "h": 1},
            }
        )
        self.y += 1


def sql_target(sql, fmt="table", ref="A"):
    return {
        "refId": ref,
        "rawQuery": True,
        "editorMode": "code",
        "format": fmt,
        "rawSql": " ".join(sql.split()),
    }


def overrides_for(units=None, colors=None, extra=None):
    result = []
    for name, unit in (units or {}).items():
        result.append(
            {
                "matcher": {"id": "byName", "options": name},
                "properties": [{"id": "unit", "value": unit}],
            }
        )
    for name, color in (colors or {}).items():
        result.append(
            {
                "matcher": {"id": "byName", "options": name},
                "properties": [
                    {"id": "color", "value": {"mode": "fixed", "fixedColor": color}}
                ],
            }
        )
    return result + (extra or [])


def thresholds(*steps):
    """thresholds(RED, (0.9, YELLOW), (0.99, GREEN))"""
    first, *rest = steps
    return {
        "mode": "absolute",
        "steps": [{"color": first, "value": None}]
        + [{"color": color, "value": value} for value, color in rest],
    }


def stat(
    title,
    sql,
    unit="short",
    ds=WAREHOUSE,
    fmt="table",
    calc="lastNotNull",
    steps=None,
    decimals=None,
    description=None,
    color=BLUE,
):
    defaults = {"unit": unit, "color": {"mode": "fixed", "fixedColor": color}}
    if steps:
        defaults["color"] = {"mode": "thresholds"}
        defaults["thresholds"] = steps
    if decimals is not None:
        defaults["decimals"] = decimals
    return {
        "type": "stat",
        "title": title,
        "description": description or "",
        "datasource": ds,
        "targets": [sql_target(sql, fmt) if ds is not PROMETHEUS else prom(sql)],
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {
            "reduceOptions": {"calcs": [calc], "fields": "", "values": False},
            "graphMode": "area" if fmt == "time_series" else "none",
            "colorMode": "value",
            "textMode": "value",
            "justifyMode": "center",
        },
    }


def timeseries(
    title,
    targets,
    unit="short",
    ds=WAREHOUSE,
    stack=False,
    bars=False,
    units=None,
    colors=None,
    right_axis=None,
    percent=False,
    description=None,
    points=False,
    legend="bottom",
):
    custom = {
        "drawStyle": "bars" if bars else ("points" if points else "line"),
        "lineWidth": 2,
        "fillOpacity": 80 if bars else (35 if stack else 10),
        "gradientMode": "opacity",
        "showPoints": "never" if not points else "always",
        "pointSize": 6,
        "spanNulls": True,
        "stacking": {"mode": "percent" if percent else ("normal" if stack else "none")},
        "axisSoftMin": 0,
    }
    extra = []
    for name in right_axis or {}:
        extra.append(
            {
                "matcher": {"id": "byName", "options": name},
                "properties": [
                    {"id": "custom.axisPlacement", "value": "right"},
                    {"id": "unit", "value": right_axis[name]},
                    {"id": "custom.drawStyle", "value": "line"},
                    {"id": "custom.fillOpacity", "value": 0},
                    {"id": "custom.stacking", "value": {"mode": "none"}},
                ],
            }
        )
    return {
        "type": "timeseries",
        "title": title,
        "description": description or "",
        "datasource": ds,
        "targets": targets,
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "custom": custom,
                "color": {"mode": "palette-classic"},
            },
            "overrides": overrides_for(units, colors, extra),
        },
        "options": {
            "legend": {
                "displayMode": "table" if legend == "right" else "list",
                "placement": legend,
                "calcs": ["sum"] if legend == "right" else [],
            },
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
    }


def table(
    title,
    sql,
    units=None,
    ds=WAREHOUSE,
    cell_colors=None,
    gauges=None,
    description=None,
    sort=None,
    widths=None,
    mappings=None,
):
    """gauges: {column: max or None}; mappings: {column: {value: color}}."""
    extra = []
    for name, steps in (cell_colors or {}).items():
        extra.append(
            {
                "matcher": {"id": "byName", "options": name},
                "properties": [
                    {
                        "id": "custom.cellOptions",
                        "value": {"type": "color-background", "mode": "gradient"},
                    },
                    {"id": "color", "value": {"mode": "thresholds"}},
                    {"id": "thresholds", "value": steps},
                ],
            }
        )
    for name, maximum in (gauges or {}).items():
        properties = [
            {"id": "custom.cellOptions", "value": {"type": "gauge", "mode": "basic"}},
            {"id": "min", "value": 0},
            {"id": "color", "value": {"mode": "continuous-BlYlRd"}},
        ]
        if maximum is not None:
            properties.append({"id": "max", "value": maximum})
        extra.append(
            {"matcher": {"id": "byName", "options": name}, "properties": properties}
        )
    for name, colors in (mappings or {}).items():
        options = {
            value: {"color": color, "text": value} for value, color in colors.items()
        }
        extra.append(
            {
                "matcher": {"id": "byName", "options": name},
                "properties": [
                    {"id": "custom.cellOptions", "value": {"type": "color-background"}},
                    {
                        "id": "mappings",
                        "value": [{"type": "value", "options": options}],
                    },
                ],
            }
        )
    for name, width in (widths or {}).items():
        extra.append(
            {
                "matcher": {"id": "byName", "options": name},
                "properties": [{"id": "custom.width", "value": width}],
            }
        )
    options = {"showHeader": True, "cellHeight": "sm", "footer": {"show": False}}
    if sort:
        options["sortBy"] = [{"displayName": sort[0], "desc": sort[1]}]
    return {
        "type": "table",
        "title": title,
        "description": description or "",
        "datasource": ds,
        "targets": [sql_target(sql)],
        "fieldConfig": {
            "defaults": {"custom": {"align": "auto", "filterable": False}},
            "overrides": overrides_for(units, extra=extra),
        },
        "options": options,
    }


def bargauge(
    title,
    sql,
    unit="short",
    ds=WAREHOUSE,
    orientation="horizontal",
    description=None,
    color_mode="continuous-GrYlRd",
    maximum=None,
):
    defaults = {"unit": unit, "color": {"mode": color_mode}, "min": 0}
    if maximum is not None:
        defaults["max"] = maximum
    return {
        "type": "bargauge",
        "title": title,
        "description": description or "",
        "datasource": ds,
        "targets": [sql_target(sql)],
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {
            "orientation": orientation,
            "displayMode": "gradient",
            "showUnfilled": True,
            "valueMode": "color",
            "namePlacement": "top" if orientation == "horizontal" else "auto",
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": True},
        },
    }


def barchart(
    title,
    sql,
    unit="short",
    ds=WAREHOUSE,
    stack=False,
    horizontal=False,
    units=None,
    colors=None,
    description=None,
    x_field=None,
):
    return {
        "type": "barchart",
        "title": title,
        "description": description or "",
        "datasource": ds,
        "targets": [sql_target(sql)],
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "color": {"mode": "palette-classic"},
                "custom": {"fillOpacity": 80, "gradientMode": "hue", "lineWidth": 1},
            },
            "overrides": overrides_for(units, colors),
        },
        "options": {
            "orientation": "horizontal" if horizontal else "vertical",
            "stacking": "normal" if stack else "none",
            "showValue": "auto",
            "groupWidth": 0.7,
            "barWidth": 0.9,
            "xTickLabelRotation": 0,
            "xField": x_field,
            "legend": {"displayMode": "list", "placement": "bottom"},
            "tooltip": {"mode": "multi"},
        },
    }


def pie(title, sql, unit="short", ds=WAREHOUSE, description=None):
    return {
        "type": "piechart",
        "title": title,
        "description": description or "",
        "datasource": ds,
        "targets": [sql_target(sql)],
        "fieldConfig": {
            "defaults": {"unit": unit, "color": {"mode": "palette-classic"}},
            "overrides": [],
        },
        "options": {
            "pieType": "donut",
            "displayLabels": ["percent"],
            "legend": {
                "displayMode": "table",
                "placement": "bottom",
                "values": ["value", "percent"],
            },
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": True},
            "tooltip": {"mode": "single"},
        },
    }


def gauge(
    title,
    sql,
    unit="percentunit",
    ds=WAREHOUSE,
    steps=None,
    maximum=1,
    description=None,
):
    return {
        "type": "gauge",
        "title": title,
        "description": description or "",
        "datasource": ds,
        "targets": [sql_target(sql)],
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "min": 0,
                "max": maximum,
                "color": {"mode": "thresholds"},
                "thresholds": steps or thresholds(GREEN, (0.7, YELLOW), (0.9, RED)),
            },
            "overrides": [],
        },
        "options": {
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "showThresholdMarkers": True,
        },
    }


def text(title, content):
    return {
        "type": "text",
        "title": title,
        "options": {"mode": "markdown", "content": content},
    }


def prom(expr, legend=None, ref="A"):
    target = {"refId": ref, "expr": expr, "datasource": PROMETHEUS}
    if legend:
        target["legendFormat"] = legend
    return target


def logs(title, expr):
    return {
        "type": "logs",
        "title": title,
        "datasource": LOKI,
        "targets": [{"refId": "A", "expr": expr, "datasource": LOKI}],
        "options": {
            "showTime": True,
            "wrapLogMessage": True,
            "sortOrder": "Descending",
            "enableLogDetails": True,
        },
    }


# --------------------------------------------------------------------------
# Variables
# --------------------------------------------------------------------------


def schema_var():
    return {
        "name": "schema",
        "label": "dbt schema",
        "type": "constant",
        "query": "analytics",
        "hide": 2,
    }


def grain_var(default="month"):
    options = [
        {"text": g, "value": g, "selected": g == default}
        for g in ("day", "week", "month", "quarter")
    ]
    return {
        "name": "grain",
        "label": "Grain",
        "type": "custom",
        "query": "day,week,month,quarter",
        "current": {"text": default, "value": default},
        "options": options,
    }


def query_var(name, label, sql, ds=WAREHOUSE):
    return {
        "name": name,
        "label": label,
        "type": "query",
        "datasource": ds,
        "query": " ".join(sql.split()),
        "refresh": 1,
        "multi": True,
        "includeAll": True,
        "current": {"text": ["All"], "value": ["$__all"]},
        "sort": 1,
    }


CHANNEL_VAR = query_var(
    "channel",
    "Channel",
    f"select distinct coalesce(nullif(utm_source, ''), '(none)') || ' / ' || "
    f"coalesce(nullif(utm_campaign, ''), '(none)') from {G}.dim_channel",
)
DEVICE_VAR = query_var("device", "Device", f"select device_type from {G}.dim_device")
PRODUCT_VAR = query_var(
    "product",
    "Product",
    f"select product_name as __text, product_id as __value from {G}.dim_product order by product_id",
)
CHANNEL_LABEL = (
    "coalesce(nullif(c.utm_source, ''), '(none)') || ' / ' || "
    "coalesce(nullif(c.utm_campaign, ''), '(none)')"
)


def dashboard(
    uid,
    title,
    description,
    layout,
    tags,
    time=HISTORY,
    variables=(),
    refresh=None,
    links=True,
):
    data = {
        "uid": uid,
        "title": title,
        "description": description,
        "tags": tags,
        "schemaVersion": 40,
        "editable": True,
        "graphTooltip": 1,
        "time": time,
        "timepicker": {},
        "templating": {"list": [schema_var(), *variables]},
        "panels": layout.panels,
        "links": (
            [
                {
                    "type": "dashboards",
                    "tags": [tags[0]],
                    "asDropdown": True,
                    "title": f"{tags[0].title()} dashboards",
                    "includeVars": False,
                    "keepTime": True,
                }
            ]
            if links
            else []
        ),
    }
    if refresh:
        data["refresh"] = refresh
    return data


# --------------------------------------------------------------------------
# Business dashboards
# --------------------------------------------------------------------------


def executive():
    L = Layout()
    fin = f"from {P}.mart_finance_daily where $__timeFilter(date_day)"
    mkt = f"from {P}.mart_marketing_daily where $__timeFilter(session_date)"
    L.add(
        stat(
            "Net revenue",
            f"select {GRAIN.format(col='date_day')} as time, sum(net_revenue_usd) as value {fin} group by 1 order by 1",
            "currencyUSD",
            fmt="time_series",
            calc="sum",
            decimals=2,
            color=GREEN,
            description="Gross revenue minus refunds, by refund date.",
        ),
        4,
        5,
    )
    L.add(
        stat(
            "Orders",
            f"select {GRAIN.format(col='date_day')} as time, sum(orders) as value {fin} group by 1 order by 1",
            fmt="time_series",
            calc="sum",
            color=BLUE,
        ),
        4,
        5,
    )
    L.add(
        stat(
            "Sessions",
            f"select {GRAIN.format(col='session_date')} as time, sum(sessions) as value {mkt} group by 1 order by 1",
            fmt="time_series",
            calc="sum",
            color="purple",
        ),
        4,
        5,
    )
    L.add(
        stat(
            "Session conversion rate",
            f"select sum(converted_sessions)::numeric / nullif(sum(sessions), 0) {mkt}",
            "percentunit",
            decimals=2,
            steps=thresholds(RED, (0.05, YELLOW), (0.07, GREEN)),
            description="Sessions with at least one order / all sessions.",
        ),
        4,
        5,
    )
    L.add(
        stat(
            "Average order value",
            f"select sum(gross_revenue_usd) / nullif(sum(orders), 0) {fin}",
            "currencyUSD",
            decimals=2,
            color="orange",
        ),
        4,
        5,
    )
    L.add(
        stat(
            "Refund rate",
            f"select sum(refund_amount_usd) / nullif(sum(gross_revenue_usd), 0) {fin}",
            "percentunit",
            decimals=2,
            steps=thresholds(GREEN, (0.05, YELLOW), (0.08, RED)),
            description="Refunded USD / gross USD over the selected range.",
        ),
        4,
        5,
    )

    L.add(
        timeseries(
            "Revenue and refunds per $grain",
            [
                sql_target(
                    f"""select {GRAIN.format(col='date_day')} as time, sum(gross_revenue_usd) as "Gross",
            sum(net_revenue_usd) as "Net", sum(refund_amount_usd) as "Refunds"
            {fin} group by 1 order by 1""",
                    "time_series",
                )
            ],
            "currencyUSD",
            colors={"Gross": BLUE, "Net": GREEN, "Refunds": RED},
        ),
        16,
        9,
    )
    L.add(
        pie(
            "Net revenue by product",
            f"""select p.product_name as metric, sum(m.net_revenue_usd) as value
        from {P}.mart_product_daily m join {G}.dim_product p using (product_id)
        where $__timeFilter(m.sale_date) group by 1 order by 2 desc""",
            "currencyUSD",
        ),
        8,
        9,
    )

    L.add(
        timeseries(
            "Sessions and orders per $grain",
            [
                sql_target(
                    f"""select {GRAIN.format(col='session_date')} as time, sum(sessions) as "Sessions",
            sum(orders) as "Orders" {mkt} group by 1 order by 1""",
                    "time_series",
                )
            ],
            bars=True,
            right_axis={"Orders": "short"},
            colors={"Sessions": "purple", "Orders": "orange"},
        ),
        12,
        8,
    )
    L.add(
        timeseries(
            "Conversion rate and revenue per session",
            [
                sql_target(
                    f"""select {GRAIN.format(col='session_date')} as time,
            sum(converted_sessions)::numeric / nullif(sum(sessions), 0) as "Conversion rate",
            sum(gross_revenue_usd) / nullif(sum(sessions), 0) as "Revenue per session"
            {mkt} group by 1 order by 1""",
                    "time_series",
                )
            ],
            "percentunit",
            right_axis={"Revenue per session": "currencyUSD"},
            colors={"Conversion rate": GREEN, "Revenue per session": "orange"},
        ),
        12,
        8,
    )

    L.add(
        table(
            "Monthly scorecard",
            f"""
        with f as (select date_trunc('month', date_day)::date as month, sum(orders) orders,
                     sum(gross_revenue_usd) gross, sum(net_revenue_usd) net, sum(refund_amount_usd) refunds
                   {fin} group by 1),
             m as (select date_trunc('month', session_date)::date as month, sum(sessions) sessions,
                     sum(converted_sessions) converted {mkt} group by 1)
        select to_char(f.month, 'YYYY-MM') as "Month", m.sessions as "Sessions", f.orders as "Orders",
               m.converted::numeric / nullif(m.sessions, 0) as "Conversion",
               f.gross as "Gross", f.net as "Net", f.gross / nullif(f.orders, 0) as "AOV",
               f.refunds / nullif(f.gross, 0) as "Refund rate",
               f.net / nullif(lag(f.net) over (order by f.month), 0) - 1 as "Net MoM"
        from f left join m using (month) order by f.month desc""",
            units={
                "Conversion": "percentunit",
                "Gross": "currencyUSD",
                "Net": "currencyUSD",
                "AOV": "currencyUSD",
                "Refund rate": "percentunit",
                "Net MoM": "percentunit",
            },
            cell_colors={
                "Net MoM": thresholds(RED, (-0.05, YELLOW), (0.05, GREEN)),
                "Refund rate": thresholds(GREEN, (0.05, YELLOW), (0.08, RED)),
            },
        ),
        24,
        11,
    )
    return dashboard(
        "web-analytics",
        "Executive Overview",
        "Headline revenue, traffic and conversion for the Xóm Ecom web store.",
        L,
        ["business", "executive"],
        variables=[grain_var()],
    )


def marketing():
    L = Layout()
    base = f"""from {P}.mart_marketing_daily m join {G}.dim_channel c using (channel_key)
               join {G}.dim_device d using (device_key)
               where $__timeFilter(m.session_date) and {CHANNEL_LABEL} in ($channel) and d.device_type in ($device)"""
    L.add(stat("Sessions", f"select sum(m.sessions) {base}", color="purple"), 6, 4)
    L.add(stat("Orders", f"select sum(m.orders) {base}", color=BLUE), 6, 4)
    L.add(
        stat(
            "Conversion rate",
            f"select sum(m.converted_sessions)::numeric / nullif(sum(m.sessions), 0) {base}",
            "percentunit",
            decimals=2,
            steps=thresholds(RED, (0.05, YELLOW), (0.07, GREEN)),
        ),
        6,
        4,
    )
    L.add(
        stat(
            "Revenue per session",
            f"select sum(m.gross_revenue_usd) / nullif(sum(m.sessions), 0) {base}",
            "currencyUSD",
            decimals=2,
            color="orange",
        ),
        6,
        4,
    )

    L.add(
        timeseries(
            "Sessions by channel",
            [
                sql_target(
                    f"""select {GRAIN.format(col='m.session_date')} as time, {CHANNEL_LABEL} as metric, sum(m.sessions) as value
            {base} group by 1, 2 order by 1""",
                    "time_series",
                )
            ],
            stack=True,
            legend="right",
        ),
        24,
        9,
    )
    L.add(
        timeseries(
            "Conversion rate by channel",
            [
                sql_target(
                    f"""select {GRAIN.format(col='m.session_date')} as time, {CHANNEL_LABEL} as metric,
            sum(m.converted_sessions)::numeric / nullif(sum(m.sessions), 0) as value
            {base} group by 1, 2 having sum(m.sessions) >= 30 order by 1""",
                    "time_series",
                )
            ],
            "percentunit",
            description="Buckets with fewer than 30 sessions are hidden to avoid noisy spikes.",
        ),
        12,
        9,
    )
    L.add(
        timeseries(
            "Channel mix (share of sessions)",
            [
                sql_target(
                    f"""select {GRAIN.format(col='m.session_date')} as time, c.channel_group as metric, sum(m.sessions) as value
            {base} group by 1, 2 order by 1""",
                    "time_series",
                )
            ],
            "percentunit",
            stack=True,
            percent=True,
        ),
        12,
        9,
    )

    L.add(
        table(
            "Channel performance",
            f"""
        select coalesce(nullif(c.utm_source, ''), '(none)') as "Source",
               coalesce(nullif(c.utm_campaign, ''), '(none)') as "Campaign", c.channel_group as "Group",
               sum(m.sessions) as "Sessions", sum(m.sessions)::numeric / sum(sum(m.sessions)) over () as "Share",
               sum(m.orders) as "Orders",
               sum(m.converted_sessions)::numeric / nullif(sum(m.sessions), 0) as "CVR",
               sum(m.gross_revenue_usd) as "Revenue",
               sum(m.gross_revenue_usd) / nullif(sum(m.sessions), 0) as "Rev / session"
        {base} group by 1, 2, 3 order by "Sessions" desc""",
            units={
                "Share": "percentunit",
                "CVR": "percentunit",
                "Revenue": "currencyUSD",
                "Rev / session": "currencyUSD",
            },
            gauges={"Share": 1},
            cell_colors={"CVR": thresholds(RED, (0.05, YELLOW), (0.07, GREEN))},
        ),
        24,
        10,
    )
    L.add(
        barchart(
            "Desktop vs mobile",
            f"""
        select d.device_type as "Device", sum(m.converted_sessions)::numeric / nullif(sum(m.sessions), 0) as "Conversion rate",
               sum(m.gross_revenue_usd) / nullif(sum(m.sessions), 0) as "Revenue per session"
        {base} group by 1 order by 1""",
            units={
                "Conversion rate": "percentunit",
                "Revenue per session": "currencyUSD",
            },
            description="Mobile converts at roughly half the desktop rate, which is why paid search bids by device.",
        ),
        8,
        9,
    )

    L.add(
        timeseries(
            "Brand vs nonbrand paid search sessions",
            [
                sql_target(
                    f"""select {GRAIN.format(col='m.session_date')} as time, initcap(c.utm_campaign) as metric, sum(m.sessions) as value
            {base} and c.utm_campaign in ('brand', 'nonbrand') group by 1, 2 order by 1""",
                    "time_series",
                )
            ],
            bars=True,
            stack=True,
            description="Brand search grows when the store becomes known; nonbrand is bought traffic.",
        ),
        8,
        9,
    )
    L.add(
        timeseries(
            "Direct and organic sessions",
            [
                sql_target(
                    f"""select {GRAIN.format(col='m.session_date')} as time, c.channel_group as metric, sum(m.sessions) as value
            {base} and c.channel_group <> 'tagged_campaign' group by 1, 2 order by 1""",
                    "time_series",
                )
            ],
            description="Untagged referrals (organic search) and direct type-in traffic: sessions we do not pay for.",
        ),
        8,
        8,
    )
    return dashboard(
        "marketing-acquisition",
        "Marketing & Acquisition",
        "Traffic sources, channel mix, conversion and revenue per session by UTM source/campaign and device.",
        L,
        ["business", "marketing"],
        variables=[grain_var(), CHANNEL_VAR, DEVICE_VAR],
    )


def engagement():
    L = Layout()
    funnel = f"""from {P}.mart_funnel_daily f join {G}.dim_device d using (device_key)
                 where $__timeFilter(f.session_date) and d.device_type in ($device)"""
    L.add(
        bargauge(
            "Ordered funnel",
            f"""
        select sum(sessions) as "Sessions", sum(reached_products) as "Products", sum(reached_cart) as "Cart",
               sum(reached_shipping) as "Shipping", sum(reached_billing) as "Billing",
               sum(reached_thank_you) as "Thank you" {funnel}""",
            description="Sessions that reached each step in order. A session that skips a step stops counting there.",
            color_mode="continuous-BlPu",
        ),
        12,
        10,
    )
    L.add(
        barchart(
            "Step-to-step conversion",
            f"""
        select step as "Step", rate as "Conversion" from (
          select 1 o, 'Landing → Products' step, sum(reached_products)::numeric / nullif(sum(sessions), 0) rate {funnel}
          union all select 2, 'Products → Cart', sum(reached_cart)::numeric / nullif(sum(reached_products), 0) {funnel}
          union all select 3, 'Cart → Shipping', sum(reached_shipping)::numeric / nullif(sum(reached_cart), 0) {funnel}
          union all select 4, 'Shipping → Billing', sum(reached_billing)::numeric / nullif(sum(reached_shipping), 0) {funnel}
          union all select 5, 'Billing → Thank you', sum(reached_thank_you)::numeric / nullif(sum(reached_billing), 0) {funnel}
        ) s order by o""",
            "percentunit",
            horizontal=True,
            description="The weakest step is where design work pays off first.",
        ),
        12,
        10,
    )

    L.add(
        timeseries(
            "Funnel conversion over time",
            [
                sql_target(
                    f"""select {GRAIN.format(col='f.session_date')} as time,
            sum(reached_products)::numeric / nullif(sum(sessions), 0) as "Clicked to products",
            sum(reached_cart)::numeric / nullif(sum(reached_products), 0) as "Products → cart",
            sum(reached_thank_you)::numeric / nullif(sum(reached_billing), 0) as "Billing → order",
            sum(reached_thank_you)::numeric / nullif(sum(sessions), 0) as "Session → order"
            {funnel} group by 1 order by 1""",
                    "time_series",
                )
            ],
            "percentunit",
        ),
        24,
        9,
    )

    pages = f"""from {P}.mart_landing_page_daily l join {G}.dim_page p using (page_key)
                join {G}.dim_device d using (device_key)
                where $__timeFilter(l.session_date) and d.device_type in ($device)"""
    L.add(
        table(
            "Landing pages",
            f"""
        select p.pageview_url as "Landing page", sum(l.sessions) as "Sessions",
               sum(l.bounced_sessions)::numeric / nullif(sum(l.sessions), 0) as "Bounce rate",
               sum(l.converted_sessions)::numeric / nullif(sum(l.sessions), 0) as "Conversion",
               to_char(min(l.session_date), 'YYYY-MM-DD') as "First seen",
               to_char(max(l.session_date), 'YYYY-MM-DD') as "Last seen"
        {pages} group by 1 order by 2 desc""",
            units={"Bounce rate": "percentunit", "Conversion": "percentunit"},
            cell_colors={
                "Bounce rate": thresholds(GREEN, (0.45, YELLOW), (0.6, RED)),
                "Conversion": thresholds(RED, (0.05, YELLOW), (0.07, GREEN)),
            },
            description="First/last seen show when a landing page test started and ended.",
        ),
        12,
        10,
    )
    L.add(
        timeseries(
            "Bounce rate by landing page",
            [
                sql_target(
                    f"""select {GRAIN.format(col='l.session_date')} as time, p.pageview_url as metric,
            sum(l.bounced_sessions)::numeric / nullif(sum(l.sessions), 0) as value
            {pages} group by 1, 2 having sum(l.sessions) >= 30 order by 1""",
                    "time_series",
                )
            ],
            "percentunit",
        ),
        12,
        10,
    )

    L.add(
        timeseries(
            "Sessions by landing page",
            [
                sql_target(
                    f"""select {GRAIN.format(col='l.session_date')} as time, p.pageview_url as metric, sum(l.sessions) as value
            {pages} group by 1, 2 order by 1""",
                    "time_series",
                )
            ],
            stack=True,
            bars=True,
        ),
        12,
        8,
    )
    L.add(
        timeseries(
            "Pages per session",
            [
                sql_target(
                    f"""select {GRAIN.format(col='v.pageview_date')} as time,
            count(*)::numeric / nullif(count(distinct v.website_session_id), 0) as "Pages per session"
            from {G}.fct_pageviews v where $__timeFilter(v.pageview_date) group by 1 order by 1""",
                    "time_series",
                )
            ],
            colors={"Pages per session": "purple"},
            description="From fct_pageviews (Gold); not filtered by device.",
        ),
        12,
        8,
    )
    return dashboard(
        "engagement-funnel",
        "Engagement & Funnel",
        "Ordered checkout funnel, landing page tests, bounce rate and browsing depth.",
        L,
        ["business", "engagement"],
        variables=[grain_var(), DEVICE_VAR],
    )


def product():
    L = Layout()
    base = f"""from {P}.mart_product_daily m join {G}.dim_product p using (product_id)
               where $__timeFilter(m.sale_date) and m.product_id::text in ($product)"""
    L.add(stat("Units sold", f"select sum(m.units_sold) {base}", color=BLUE), 6, 4)
    L.add(
        stat(
            "Net revenue",
            f"select sum(m.net_revenue_usd) {base}",
            "currencyUSD",
            decimals=2,
            color=GREEN,
        ),
        6,
        4,
    )
    L.add(
        stat(
            "Gross margin",
            f"select 1 - sum(m.cogs_usd) / nullif(sum(m.gross_revenue_usd), 0) {base}",
            "percentunit",
            decimals=1,
            steps=thresholds(RED, (0.5, YELLOW), (0.6, GREEN)),
            description="1 − COGS / gross revenue, before refunds.",
        ),
        6,
        4,
    )
    L.add(
        stat(
            "Unit refund rate",
            f"select sum(m.refunded_units)::numeric / nullif(sum(m.units_sold), 0) {base}",
            "percentunit",
            decimals=2,
            steps=thresholds(GREEN, (0.05, YELLOW), (0.1, RED)),
        ),
        6,
        4,
    )

    L.add(
        timeseries(
            "Net revenue by product",
            [
                sql_target(
                    f"""select {GRAIN.format(col='m.sale_date')} as time, p.product_name as metric, sum(m.net_revenue_usd) as value
            {base} group by 1, 2 order by 1""",
                    "time_series",
                )
            ],
            "currencyUSD",
            stack=True,
            legend="right",
        ),
        24,
        9,
    )
    L.add(
        timeseries(
            "Units sold by product",
            [
                sql_target(
                    f"""select {GRAIN.format(col='m.sale_date')} as time, p.product_name as metric, sum(m.units_sold) as value
            {base} group by 1, 2 order by 1""",
                    "time_series",
                )
            ],
            bars=True,
            stack=True,
        ),
        12,
        9,
    )
    L.add(
        timeseries(
            "Refund rate by product",
            [
                sql_target(
                    f"""select date_trunc('month', m.sale_date)::timestamp as time, p.product_name as metric,
            sum(m.refunded_units)::numeric / nullif(sum(m.units_sold), 0) as value
            {base} group by 1, 2 having sum(m.units_sold) >= 20 order by 1""",
                    "time_series",
                )
            ],
            "percentunit",
            description="Monthly, by sale date of the refunded unit. Spikes point at supplier quality problems.",
        ),
        12,
        9,
    )

    L.add(
        table(
            "Product scorecard",
            f"""
        select p.product_name as "Product", to_char(p.launched_at, 'YYYY-MM-DD') as "Launched", sum(m.units_sold) as "Units",
               sum(m.gross_revenue_usd) as "Gross", sum(m.cogs_usd) as "COGS",
               1 - sum(m.cogs_usd) / nullif(sum(m.gross_revenue_usd), 0) as "Margin",
               sum(m.refund_amount_usd) as "Refunds",
               sum(m.refunded_units)::numeric / nullif(sum(m.units_sold), 0) as "Refund rate",
               sum(m.net_revenue_usd) as "Net"
        {base} group by 1, 2 order by "Net" desc""",
            units={
                "Gross": "currencyUSD",
                "COGS": "currencyUSD",
                "Margin": "percentunit",
                "Refunds": "currencyUSD",
                "Refund rate": "percentunit",
                "Net": "currencyUSD",
            },
            cell_colors={"Refund rate": thresholds(GREEN, (0.05, YELLOW), (0.1, RED))},
        ),
        24,
        7,
    )
    L.add(
        table(
            "Cross-sell by primary product",
            f"""
        select p.product_name as "Primary product", count(*) as "Orders",
               avg(o.items_purchased) as "Items per order",
               count(*) filter (where o.items_purchased > 1)::numeric / count(*) as "Cross-sell rate"
        from {G}.fct_orders o join {G}.dim_product p on p.product_id = o.primary_product_id
        where $__timeFilter(o.order_date) and o.primary_product_id::text in ($product)
        group by 1 order by 2 desc""",
            units={"Items per order": "none", "Cross-sell rate": "percentunit"},
            gauges={"Cross-sell rate": 0.5},
            description="Share of orders where the customer added a second product at checkout.",
        ),
        12,
        8,
    )
    L.add(
        barchart(
            "Margin vs refund rate",
            f"""select p.product_name as "Product",
                   1 - sum(m.cogs_usd) / nullif(sum(m.gross_revenue_usd), 0) as "Gross margin",
                   sum(m.refunded_units)::numeric / nullif(sum(m.units_sold), 0) as "Unit refund rate"
            {base} group by p.product_id, 1 order by p.product_id""",
            "percentunit",
            horizontal=True,
            colors={"Gross margin": GREEN, "Unit refund rate": RED},
            description="The newer, cheaper products carry higher margins; Birthday Sugar Panda has the highest refund rate.",
        ),
        12,
        8,
    )
    return dashboard(
        "product-performance",
        "Product Performance",
        "Revenue, units, margin, refunds and cross-sell for each product.",
        L,
        ["business", "product"],
        variables=[grain_var(), PRODUCT_VAR],
    )


def customer():
    L = Layout()
    L.add(
        stat(
            "Customers",
            f"""select count(*) from {G}.dim_customer
        where lifetime_orders > 0 and $__timeFilter(first_order_at)""",
            color=BLUE,
            description="Users whose first order falls in the selected range.",
        ),
        6,
        4,
    )
    L.add(
        stat(
            "Repeat purchase rate",
            f"""select count(*) filter (where lifetime_orders > 1)::numeric / nullif(count(*), 0)
        from {G}.dim_customer where lifetime_orders > 0 and $__timeFilter(first_order_at)""",
            "percentunit",
            decimals=2,
            color="purple",
        ),
        6,
        4,
    )
    L.add(
        stat(
            "Repeat sessions",
            f"""select count(*) filter (where is_repeat_session = 1)::numeric / count(*)
        from {G}.fct_sessions where $__timeFilter(session_date)""",
            "percentunit",
            decimals=1,
            color="orange",
            description="Share of sessions from a returning visitor.",
        ),
        6,
        4,
    )
    L.add(
        stat(
            "Avg sessions before first order",
            f"""
        select avg(n) from (select c.user_id, count(s.*) n from {G}.dim_customer c
          join {G}.fct_sessions s on s.user_id = c.user_id and s.session_started_at <= c.first_order_at
          where c.lifetime_orders > 0 and $__timeFilter(c.first_order_at) group by 1) t""",
            "none",
            decimals=2,
            color=GREEN,
        ),
        6,
        4,
    )

    # Repeat orders in this dataset stop four months after the first order,
    # so M5+ columns would always be empty.
    horizon = range(0, 5)
    months = ", ".join(
        f"""max(purchasing_customers::numeric / nullif(cohort_customers, 0))
            filter (where months_since_first_order = {i}) as "M{i}\""""
        for i in horizon
    )
    L.add(
        table(
            "Retention by first-order cohort",
            f"""
        select to_char(cohort_month, 'YYYY-MM') as "Cohort", max(cohort_customers) as "Customers", {months}
        from {P}.mart_customer_cohorts where $__timeFilter(cohort_month)
        group by cohort_month order by cohort_month""",
            units={f"M{i}": "percentunit" for i in horizon},
            cell_colors={
                f"M{i}": thresholds(
                    "transparent",
                    (0.0005, "#c6dbef"),
                    (0.005, "#6baed6"),
                    (0.01, "#2171b5"),
                    (0.99, "#08306b"),
                )
                for i in horizon
                if i
            },
            description="Share of each cohort that ordered again N months after the first order. "
            "Repeat orders stop after month 4 in this dataset, so the table ends there.",
            widths={"Cohort": 90, "Customers": 100},
        ),
        24,
        12,
    )
    ltv = ", ".join(
        f"""max(cumulative_gross_ltv_usd) filter (where months_since_first_order = {i}) as "M{i}\""""
        for i in horizon
    )
    L.add(
        table(
            "Cumulative gross LTV per customer",
            f"""
        select to_char(cohort_month, 'YYYY-MM') as "Cohort", {ltv}
        from {P}.mart_customer_cohorts where $__timeFilter(cohort_month)
        group by cohort_month order by cohort_month""",
            units={f"M{i}": "currencyUSD" for i in horizon},
            cell_colors={
                f"M{i}": thresholds(
                    "transparent", (55, "#c7e9c0"), (58, "#74c476"), (62, "#238b45")
                )
                for i in horizon
            },
            description="Running gross revenue per cohort customer. M0 is close to the average order value.",
            widths={"Cohort": 90},
        ),
        12,
        10,
    )
    L.add(
        timeseries(
            "New vs returning sessions",
            [
                sql_target(
                    f"""select {GRAIN.format(col='session_date')} as time,
            count(*) filter (where is_repeat_session = 0) as "New", count(*) filter (where is_repeat_session = 1) as "Returning"
            from {G}.fct_sessions where $__timeFilter(session_date) group by 1 order by 1""",
                    "time_series",
                )
            ],
            stack=True,
            bars=True,
            colors={"New": BLUE, "Returning": "orange"},
        ),
        12,
        10,
    )
    L.add(
        timeseries(
            "New customers per month",
            [
                sql_target(
                    f"""select cohort_month::timestamp as time, max(cohort_customers) as "New customers"
            from {P}.mart_customer_cohorts where $__timeFilter(cohort_month) group by 1 order by 1""",
                    "time_series",
                )
            ],
            bars=True,
            colors={"New customers": GREEN},
        ),
        24,
        7,
    )
    return dashboard(
        "customer-cohorts",
        "Customer & Cohorts",
        "First-order cohorts, retention, cumulative LTV and returning visitors.",
        L,
        ["business", "customer"],
        variables=[grain_var()],
    )


def finance():
    L = Layout()
    fin = f"from {P}.mart_finance_daily where $__timeFilter(date_day)"
    L.add(
        stat(
            "Gross revenue",
            f"select sum(gross_revenue_usd) {fin}",
            "currencyUSD",
            decimals=2,
            color=BLUE,
        ),
        5,
        4,
    )
    L.add(
        stat(
            "COGS",
            f"select sum(cogs_usd) {fin}",
            "currencyUSD",
            decimals=2,
            color="orange",
        ),
        5,
        4,
    )
    L.add(
        stat(
            "Refunds",
            f"select sum(refund_amount_usd) {fin}",
            "currencyUSD",
            decimals=2,
            color=RED,
        ),
        5,
        4,
    )
    L.add(
        stat(
            "Gross profit after refunds",
            f"select sum(gross_profit_after_refunds_usd) {fin}",
            "currencyUSD",
            decimals=2,
            color=GREEN,
        ),
        5,
        4,
    )
    L.add(
        stat(
            "Margin after refunds",
            f"select sum(gross_profit_after_refunds_usd) / nullif(sum(gross_revenue_usd), 0) {fin}",
            "percentunit",
            decimals=1,
            steps=thresholds(RED, (0.5, YELLOW), (0.58, GREEN)),
        ),
        4,
        4,
    )

    L.add(
        timeseries(
            "P&L per $grain",
            [
                sql_target(
                    f"""select {GRAIN.format(col='date_day')} as time, sum(gross_revenue_usd) as "Gross revenue",
            sum(cogs_usd) as "COGS", sum(refund_amount_usd) as "Refunds",
            sum(gross_profit_after_refunds_usd) as "Gross profit after refunds" {fin} group by 1 order by 1""",
                    "time_series",
                )
            ],
            "currencyUSD",
            colors={
                "Gross revenue": BLUE,
                "COGS": "orange",
                "Refunds": RED,
                "Gross profit after refunds": GREEN,
            },
        ),
        16,
        9,
    )
    L.add(
        timeseries(
            "Margin and refund rate",
            [
                sql_target(
                    f"""select {GRAIN.format(col='date_day')} as time,
            sum(gross_profit_after_refunds_usd) / nullif(sum(gross_revenue_usd), 0) as "Margin after refunds",
            sum(refund_amount_usd) / nullif(sum(gross_revenue_usd), 0) as "Refund rate"
            {fin} group by 1 order by 1""",
                    "time_series",
                )
            ],
            "percentunit",
            colors={"Margin after refunds": GREEN, "Refund rate": RED},
        ),
        8,
        9,
    )

    L.add(
        timeseries(
            "Revenue mix by product (net)",
            [
                sql_target(
                    f"""select {GRAIN.format(col='m.sale_date')} as time, p.product_name as metric, sum(m.net_revenue_usd) as value
            from {P}.mart_product_daily m join {G}.dim_product p using (product_id)
            where $__timeFilter(m.sale_date) group by 1, 2 order by 1""",
                    "time_series",
                )
            ],
            "percentunit",
            stack=True,
            percent=True,
        ),
        12,
        9,
    )
    L.add(
        timeseries(
            "Daily net revenue vs 28-day band (last 120 days)",
            [
                sql_target(
                    f"""with d as (select date_day, net_revenue_usd v,
                   avg(net_revenue_usd) over w as mean, stddev_samp(net_revenue_usd) over w as sd
                 from {P}.mart_finance_daily
                 window w as (order by date_day rows between 28 preceding and 1 preceding))
            select date_day::timestamp as time, v as "Net revenue", mean as "28-day mean",
                   greatest(mean - 3 * sd, 0) as "Lower (−3σ)", mean + 3 * sd as "Upper (+3σ)"
            from d where $__timeFilter(date_day) and date_day > $__timeTo()::date - 120 order by 1""",
                    "time_series",
                )
            ],
            "currencyUSD",
            colors={
                "Net revenue": BLUE,
                "28-day mean": "text",
                "Lower (−3σ)": "#ff780a",
                "Upper (+3σ)": "#ff780a",
            },
            description="Same rule as the KPI digest DAG: a day outside ±3σ of the previous 28 days is flagged.",
        ),
        12,
        9,
    )

    L.add(
        table(
            "Monthly P&L",
            f"""
        select to_char(date_trunc('month', date_day), 'YYYY-MM') as "Month", sum(orders) as "Orders",
               sum(gross_revenue_usd) as "Gross", sum(cogs_usd) as "COGS", sum(refund_amount_usd) as "Refunds",
               sum(net_revenue_usd) as "Net", sum(gross_profit_after_refunds_usd) as "Profit",
               sum(gross_profit_after_refunds_usd) / nullif(sum(gross_revenue_usd), 0) as "Margin"
        {fin} group by 1 order by 1 desc""",
            units={
                c: "currencyUSD" for c in ("Gross", "COGS", "Refunds", "Net", "Profit")
            }
            | {"Margin": "percentunit"},
            cell_colors={"Margin": thresholds(RED, (0.5, YELLOW), (0.58, GREEN))},
        ),
        24,
        10,
    )
    return dashboard(
        "finance-pnl",
        "Finance & P&L",
        "Gross revenue, COGS, refunds and margin, with an anomaly band on daily net revenue.",
        L,
        ["business", "finance"],
        variables=[grain_var()],
    )


# --------------------------------------------------------------------------
# Platform dashboards
# --------------------------------------------------------------------------

DAG_FILTER = "dag_id in ($dag)"
DAG_VAR = query_var(
    "dag", "DAG", "select dag_id from dag where not is_subdag order by 1", AIRFLOW
)


def pipelines():
    L = Layout()
    runs = f"from dag_run where $__timeFilter(start_date) and {DAG_FILTER}"
    L.add(stat("DAG runs", f"select count(*) {runs}", color=BLUE, ds=AIRFLOW), 6, 4)
    L.add(
        stat(
            "Success rate",
            f"""select count(*) filter (where state = 'success')::numeric
        / nullif(count(*) filter (where state in ('success', 'failed')), 0) {runs}""",
            "percentunit",
            decimals=1,
            steps=thresholds(RED, (0.9, YELLOW), (0.99, GREEN)),
            ds=AIRFLOW,
        ),
        6,
        4,
    )
    L.add(
        stat(
            "Failed runs",
            f"select count(*) filter (where state = 'failed') {runs}",
            steps=thresholds(GREEN, (1, RED)),
            ds=AIRFLOW,
        ),
        6,
        4,
    )
    L.add(
        stat(
            "Last transform duration",
            """select extract(epoch from end_date - start_date) from dag_run
        where dag_id = 'web_analytics_transform' and state = 'success' order by end_date desc limit 1""",
            "s",
            color="purple",
            ds=AIRFLOW,
            description="Wall-clock time of the latest successful dbt build.",
        ),
        6,
        4,
    )

    L.add(
        table(
            "DAG health",
            f"""
        select d.dag_id as "DAG", d.is_paused as "Paused",
               coalesce(d.timetable_description, '') as "Schedule",
               (select state from dag_run r where r.dag_id = d.dag_id order by start_date desc limit 1) as "Last state",
               (select max(start_date) from dag_run r where r.dag_id = d.dag_id) as "Last run",
               count(r.*) filter (where r.state = 'success') as "Success", count(r.*) filter (where r.state = 'failed') as "Failed",
               avg(extract(epoch from r.end_date - r.start_date)) filter (where r.state = 'success') as "Avg duration"
        from dag d left join dag_run r on r.dag_id = d.dag_id and $__timeFilter(r.start_date)
        where d.is_active and d.{DAG_FILTER} group by d.dag_id, d.is_paused, d.timetable_description order by 1""",
            ds=AIRFLOW,
            units={"Avg duration": "s", "Last run": "dateTimeFromNow"},
            cell_colors={"Failed": thresholds("transparent", (1, RED))},
            mappings={
                "Last state": {
                    "success": GREEN,
                    "failed": RED,
                    "running": BLUE,
                    "queued": YELLOW,
                }
            },
        ),
        24,
        8,
    )
    L.add(
        timeseries(
            "Run duration by DAG",
            [
                sql_target(
                    f"""select start_date as time, dag_id as metric, extract(epoch from end_date - start_date) as value
            {runs} and end_date is not null order by 1""",
                    "time_series",
                )
            ],
            "s",
            ds=AIRFLOW,
            points=True,
        ),
        12,
        9,
    )
    L.add(
        timeseries(
            "Task instances by state",
            [
                sql_target(
                    f"""select $__timeGroupAlias(start_date, '1h'), state as metric, count(*) as value
            from task_instance where $__timeFilter(start_date) and {DAG_FILTER} and state is not null
            group by 1, 2 order by 1""",
                    "time_series",
                )
            ],
            ds=AIRFLOW,
            bars=True,
            stack=True,
            colors={
                "success": GREEN,
                "failed": RED,
                "upstream_failed": ORANGE,
                "skipped": "#8e8e8e",
                "up_for_retry": YELLOW,
            },
        ),
        12,
        9,
    )

    L.add(
        table(
            "Slowest tasks",
            f"""
        select replace(dag_id, 'web_analytics_', '') as "DAG", task_id as "Task", count(*) as "Runs",
               avg(duration) as "Avg", max(duration) as "Max"
        from task_instance where $__timeFilter(start_date) and {DAG_FILTER} and state = 'success'
        group by 1, 2 order by 4 desc limit 15""",
            ds=AIRFLOW,
            units={"Avg": "s", "Max": "s"},
            gauges={"Avg": None},
        ),
        12,
        10,
    )
    L.add(
        table(
            "Recent failures and retries",
            f"""
        select to_char(start_date, 'MM-DD HH24:MI') as "Started", replace(dag_id, 'web_analytics_', '') as "DAG", task_id as "Task", state as "State", try_number as "Try",
               round(duration::numeric, 1) as "Seconds"
        from task_instance where $__timeFilter(start_date) and {DAG_FILTER}
          and state in ('failed', 'upstream_failed', 'up_for_retry')
        order by start_date desc limit 20""",
            ds=AIRFLOW,
            units={"Seconds": "s"},
        ),
        12,
        10,
    )
    return dashboard(
        "airflow-pipelines",
        "Pipeline Runs",
        "DAG run history, durations and failures from the Airflow metadata database.",
        L,
        ["platform", "airflow"],
        time=RECENT,
        variables=[DAG_VAR],
        refresh="1m",
    )


def data_quality():
    L = Layout()
    last = (
        "(select run_id from ops.data_quality_results order by checked_at desc limit 1)"
    )
    L.add(
        stat(
            "Checks passing (last run)",
            f"""select count(*) filter (where status = 'pass')::numeric / nullif(count(*), 0)
        from ops.data_quality_results where run_id = {last}""",
            "percentunit",
            decimals=0,
            steps=thresholds(RED, (0.99, GREEN)),
        ),
        6,
        4,
    )
    L.add(
        stat(
            "Failed checks (last run)",
            f"select count(*) filter (where status = 'fail') from ops.data_quality_results where run_id = {last}",
            steps=thresholds(GREEN, (1, RED)),
        ),
        6,
        4,
    )
    L.add(
        stat(
            "Column documentation",
            """select sum(columns_documented)::numeric / nullif(sum(columns_total), 0)
        from ops.catalog_coverage where captured_at = (select max(captured_at) from ops.catalog_coverage)""",
            "percentunit",
            decimals=0,
            steps=thresholds(RED, (0.6, YELLOW), (0.9, GREEN)),
            description="Warehouse columns (from catalog.json) that have a description in dbt YAML.",
        ),
        6,
        4,
    )
    L.add(
        stat(
            "Last landing load",
            """select extract(epoch from now() - max(published_at))
        from landing_web_analytics.ingestion_runs""",
            "s",
            steps=thresholds(GREEN, (129600, YELLOW), (259200, RED)),
            description="Age of the newest published extraction. Matches the 36h/72h source freshness thresholds.",
        ),
        6,
        4,
    )

    L.add(
        table(
            "Latest check results",
            f"""
        select check_name as "Check", status as "Status", case severity when 'fail' then 'yes' else 'no' end as "Blocks DAG", observed as "Observed",
               expected as "Expected", detail as "What it checks", checked_at as "Checked"
        from ops.data_quality_results where run_id = {last} order by status <> 'pass' desc, check_name""",
            units={"Checked": "dateTimeFromNow"},
            widths={
                "Check": 260,
                "Status": 80,
                "Blocks DAG": 100,
                "Observed": 120,
                "Expected": 120,
            },
            mappings={"Status": {"pass": GREEN, "fail": RED, "warn": YELLOW}},
        ),
        24,
        10,
    )
    L.add(
        barchart(
            "Check results per run",
            """select to_char(min(checked_at), 'MM-DD HH24:MI') as "Run",
               count(*) filter (where status = 'pass') as pass, count(*) filter (where status = 'warn') as warn,
               count(*) filter (where status = 'fail') as fail
               from ops.data_quality_results where $__timeFilter(checked_at)
               group by run_id order by min(checked_at)""",
            stack=True,
            colors={"pass": GREEN, "fail": RED, "warn": YELLOW},
            description="One bar per quality run (Airflow run or manual CLI run).",
        ),
        12,
        8,
    )
    L.add(
        bargauge(
            "Documentation coverage by resource type",
            """select resource_type as metric, columns_documented::numeric / nullif(columns_total, 0) as value
               from ops.catalog_coverage where captured_at = (select max(captured_at) from ops.catalog_coverage)
               order by resource_type""",
            "percentunit",
            maximum=1,
            color_mode="continuous-RdYlGr",
            description="Share of warehouse columns with a dbt description. Sources lag because landing "
            "columns are documented as Postgres comments, not in sources.yml.",
        ),
        12,
        8,
    )
    L.add(
        table(
            "Landing loads",
            """
        select published_at as "Published", extraction_id as "Extraction",
               (row_counts ->> 'website_sessions')::bigint as "Sessions", (row_counts ->> 'website_pageviews')::bigint as "Pageviews",
               (row_counts ->> 'orders')::bigint as "Orders", (row_counts ->> 'order_items')::bigint as "Items",
               (row_counts ->> 'order_item_refunds')::bigint as "Refunds", archived as "Archived to S3"
        from landing_web_analytics.ingestion_runs order by published_at desc limit 20""",
        ),
        14,
        9,
    )
    L.add(
        table(
            "Latest KPI digest",
            """
        select metric as "Metric", to_char(as_of, 'YYYY-MM-DD') as "Day", round(value, 4) as "Value",
               round(baseline, 4) as "28-day avg",
               round(zscore, 2) as "z", is_anomaly as "Anomaly"
        from ops.kpi_digest where captured_at = (select max(captured_at) from ops.kpi_digest) order by metric""",
            cell_colors={
                "z": thresholds(
                    RED, (-3, YELLOW), (-2, "transparent"), (2, YELLOW), (3, RED)
                )
            },
        ),
        10,
        9,
    )
    return dashboard(
        "data-quality",
        "Data Quality & Catalog",
        "Reconciliation checks, documentation coverage, landing loads and the KPI digest, from the ops schema.",
        L,
        ["platform", "quality"],
        time={"from": "now-30d", "to": "now"},
    )


def capacity():
    L = Layout()
    managed = "(n.nspname = 'landing_web_analytics' or n.nspname = 'ops' or n.nspname like '${schema}\\_%')"
    L.add(
        stat(
            "Database size",
            "select pg_database_size(current_database())",
            "bytes",
            color=BLUE,
        ),
        6,
        5,
    )
    L.add(
        gauge(
            "Share of Supabase Free quota",
            "select pg_database_size(current_database()) / (500 * 1024 * 1024.0)",
            "percentunit",
            maximum=2,
            steps=thresholds(GREEN, (0.8, YELLOW), (1, RED)),
            description="Supabase Free includes 500 MB of database storage.",
        ),
        6,
        5,
    )
    L.add(
        stat(
            "Cache hit ratio",
            """select sum(blks_hit)::numeric / nullif(sum(blks_hit) + sum(blks_read), 0)
        from pg_stat_database where datname = current_database()""",
            "percentunit",
            decimals=2,
            steps=thresholds(RED, (0.9, YELLOW), (0.99, GREEN)),
        ),
        6,
        5,
    )
    L.add(
        stat(
            "Dead tuples",
            """select sum(n_dead_tup) from pg_stat_user_tables""",
            steps=thresholds(GREEN, (100000, YELLOW), (1000000, RED)),
            description="Rows left behind by full reloads until VACUUM runs (warehouse_maintenance DAG).",
        ),
        6,
        5,
    )

    L.add(
        bargauge(
            "Size by schema",
            f"""select n.nspname as metric, sum(pg_total_relation_size(c.oid)) as value
        from pg_class c join pg_namespace n on n.oid = c.relnamespace
        where c.relkind in ('r', 'm', 'p') and {managed} group by 1 order by 2 desc""",
            "bytes",
            color_mode="continuous-BlPu",
        ),
        8,
        10,
    )
    L.add(
        table(
            "Largest tables",
            f"""select n.nspname as "Schema", c.relname as "Table",
        pg_total_relation_size(c.oid) as "Total", pg_indexes_size(c.oid) as "Indexes",
        greatest(c.reltuples, 0)::bigint as "Rows (est.)", s.n_dead_tup as "Dead rows", s.last_autovacuum as "Last autovacuum",
        s.last_vacuum as "Last vacuum"
        from pg_class c join pg_namespace n on n.oid = c.relnamespace
        left join pg_stat_user_tables s on s.relid = c.oid
        where c.relkind in ('r', 'm', 'p') and {managed} order by 3 desc limit 15""",
            units={
                "Total": "bytes",
                "Indexes": "bytes",
                "Last autovacuum": "dateTimeFromNow",
                "Last vacuum": "dateTimeFromNow",
            },
            gauges={"Total": None},
        ),
        16,
        10,
    )
    L.add(
        timeseries(
            "Size history by schema",
            [
                sql_target(
                    """select captured_at as time, schema_name as metric, sum(total_bytes) as value
           from ops.table_sizes where $__timeFilter(captured_at) group by 1, 2 order by 1""",
                    "time_series",
                )
            ],
            "bytes",
            stack=True,
            points=True,
            description="Weekly snapshots written by the warehouse_maintenance DAG.",
        ),
        12,
        9,
    )
    L.add(
        barchart(
            "Rows per layer",
            f"""select n.nspname as "Schema", sum(greatest(c.reltuples, 0))::bigint as "Rows"
        from pg_class c join pg_namespace n on n.oid = c.relnamespace
        where c.relkind in ('r', 'p') and {managed} group by 1 order by 2 desc""",
            horizontal=True,
            description="Bronze is views, so it holds no rows of its own.",
        ),
        12,
        9,
    )
    return dashboard(
        "warehouse-capacity",
        "Warehouse Capacity",
        "Database size against the Supabase Free quota, table sizes, dead tuples and growth over time.",
        L,
        ["platform", "warehouse"],
        time={"from": "now-90d", "to": "now"},
        refresh="5m",
    )


def operations():
    L = Layout()

    def pstat(
        title,
        expr,
        unit="short",
        steps=None,
        color=BLUE,
        description=None,
        mappings=None,
    ):
        return {
            "type": "stat",
            "title": title,
            "description": description or "",
            "datasource": PROMETHEUS,
            "targets": [prom(expr)],
            "fieldConfig": {
                "defaults": {
                    "unit": unit,
                    **(
                        {"color": {"mode": "thresholds"}, "thresholds": steps}
                        if steps
                        else {"color": {"mode": "fixed", "fixedColor": color}}
                    ),
                    "mappings": mappings or [],
                },
                "overrides": [],
            },
            "options": {
                "reduceOptions": {
                    "calcs": ["lastNotNull"],
                    "fields": "",
                    "values": False,
                },
                "graphMode": "area",
                "colorMode": "value",
                "textMode": "value",
            },
        }

    up = thresholds(RED, (1, GREEN))
    L.add(
        pstat(
            "Airflow exporter",
            'up{job="airflow"}',
            steps=up,
            mappings=[
                {
                    "type": "value",
                    "options": {"0": {"text": "DOWN"}, "1": {"text": "UP"}},
                }
            ],
        ),
        4,
        4,
    )
    L.add(
        pstat(
            "Heartbeats / min",
            "sum(rate(airflow_scheduler_heartbeat[5m])) * 60",
            steps=thresholds(RED, (1, GREEN)),
            description="Zero means the scheduler stopped; no DAG run will start.",
        ),
        4,
        4,
    )
    L.add(
        pstat(
            "DAG import errors",
            "airflow_dag_processing_import_errors",
            steps=thresholds(GREEN, (1, RED)),
        ),
        4,
        4,
    )
    L.add(
        pstat(
            "Task failures (24h)",
            "round(sum(increase(airflow_ti_failures[24h])))",
            steps=thresholds(GREEN, (1, RED)),
        ),
        4,
        4,
    )
    L.add(
        pstat(
            "DAG parse time",
            "airflow_dag_processing_total_parse_time",
            "s",
            color="purple",
        ),
        4,
        4,
    )
    L.add(
        pstat(
            "Firing alerts",
            'count(ALERTS{alertstate="firing"}) or vector(0)',
            steps=thresholds(GREEN, (1, RED)),
        ),
        4,
        4,
    )

    L.add(
        timeseries(
            "Task outcomes per hour",
            [
                prom("sum(increase(airflow_ti_successes[1h]))", "succeeded", "A"),
                prom("sum(increase(airflow_ti_failures[1h]))", "failed", "B"),
            ],
            ds=PROMETHEUS,
            bars=True,
            colors={"succeeded": GREEN, "failed": RED},
        ),
        12,
        8,
    )
    L.add(
        timeseries(
            "Executor slots",
            [
                prom("airflow_executor_running_tasks", "running", "A"),
                prom("airflow_executor_queued_tasks", "queued", "B"),
                prom("airflow_executor_open_slots", "open", "C"),
            ],
            ds=PROMETHEUS,
        ),
        12,
        8,
    )
    L.add(
        timeseries(
            "Scheduler loop duration",
            [
                prom("airflow_scheduler_scheduler_loop_duration", "{{quantile}}", "A"),
            ],
            "ms",
            ds=PROMETHEUS,
            description="Time per scheduler loop; it climbs when the metadata DB is slow.",
        ),
        12,
        8,
    )
    L.add(
        timeseries(
            "DAG file processing time",
            [
                prom(
                    'max by (file) (label_replace({__name__=~"airflow_dag_processing_last_duration_.+", '
                    '__name__!~".+_(count|sum)$"}, "file", "$1", "__name__", '
                    '"airflow_dag_processing_last_duration_(.+)"))',
                    "{{file}}",
                    "A",
                ),
            ],
            "s",
            description="Parse time per DAG file. transform.py stays fast because Cosmos reads a prebuilt manifest.",
            ds=PROMETHEUS,
        ),
        12,
        8,
    )

    L.add(
        logs(
            "Errors and exceptions",
            '{job="airflow"} |~ "(ERROR|CRITICAL) - |Traceback"',
        ),
        24,
        9,
    )
    L.add(logs("All Airflow logs", '{job="airflow"}'), 24, 10)
    return dashboard(
        "analytics-operations",
        "Airflow Operations",
        "Airflow health from StatsD metrics in Prometheus and task logs in Loki.",
        L,
        ["platform", "operations"],
        time={"from": "now-6h", "to": "now"},
        refresh="30s",
    )


DASHBOARDS = {
    "business/executive.json": executive,
    "business/marketing.json": marketing,
    "business/engagement.json": engagement,
    "business/product.json": product,
    "business/customer.json": customer,
    "business/finance.json": finance,
    "platform/pipelines.json": pipelines,
    "platform/data-quality.json": data_quality,
    "platform/capacity.json": capacity,
    "platform/operations.json": operations,
}


def render() -> dict[Path, str]:
    return {
        OUT / name: json.dumps(build(), indent=2, ensure_ascii=False) + "\n"
        for name, build in DASHBOARDS.items()
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--check", action="store_true", help="fail if files are out of date"
    )
    args = parser.parse_args(argv)
    files = render()
    if args.check:
        stale = [
            str(p.relative_to(OUT.parent.parent))
            for p, body in files.items()
            if not p.exists() or p.read_text() != body
        ]
        if stale:
            print(
                "Dashboards are out of date; run python -m scripts.build_dashboards:",
                *stale,
                sep="\n  ",
            )
            return 1
        return 0
    for path, body in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        print("wrote", path.relative_to(OUT.parent.parent))
    return 0


if __name__ == "__main__":
    sys.exit(main())
