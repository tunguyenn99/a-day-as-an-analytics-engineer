# Xóm Ecom Tracker: a day as an Analytics Engineer

[Tiếng Việt](README.md) | **English**

I built this project to answer a fairly concrete question: if someone hands you a raw web analytics source and asks you to "build the team a metrics system they can actually use", what does an Analytics Engineer do from morning to evening?

The data is the [Xóm Dataset web_analytics schema](https://dataset.xomdata.com/datasets/schema/web_analytics): about 1.7 million rows of sessions, pageviews, orders, refunds and products from an online teddy bear shop, 2012 to 2015. The source lives in SQL Server. I pull it into PostgreSQL (Supabase), model it with dbt in a medallion layout, orchestrate it with Airflow, monitor it with Grafana/Prometheus/Loki and register the metadata in OpenMetadata. Everything runs through CI/CD on GitHub Actions.

![Architecture](docs/images/architecture.png)

*Editable in Excalidraw: [architecture.excalidraw](docs/images/architecture.excalidraw). Regenerate with `python scripts/build_architecture_diagram.py`.*

## Try it locally

You need Docker Compose, Python 3.11 and [uv](https://docs.astral.sh/uv/). You don't need a SQL Server or Supabase account: the demo uses a small synthetic fixture and a local PostgreSQL.

```bash
make install    # create .venv and install dependencies
make demo       # start local Postgres, load the fixture, run dbt build
make validate   # black, sqlfluff, unit tests, dbt parse
```

The fixture is deliberately awkward: a session with several orders, an item refunded more than once, a funnel walked out of order. Those are exactly the places where metrics get double-counted or under-counted.

To run Airflow, Grafana and Prometheus as well:

```bash
make platform-local
```

Then open Airflow at http://localhost:8080 (the admin password is printed in the container log), Grafana at http://localhost:3000 (admin / `local-only-change-me`) and Prometheus at http://localhost:9090.

## The layers

| Layer | Contents | Why it is separate |
|---|---|---|
| Landing | 6 source tables + `ingestion_runs` | An as-is copy of the latest extraction. All six tables publish in **one** transaction, so you never see half old, half new data. |
| Bronze | 6 `brz_*` views | JSON payload, hash and extraction metadata. No interpretation yet. |
| Silver | 6 `slv_*` tables | Types cast, primary/foreign keys tested, empty strings normalised. Source datetimes stay as they are because the source never published a timezone. |
| Gold | 12 models by domain | Shared dimensions and atomic facts. Dashboard KPIs don't go into facts. |
| Platinum | 6 data marts | Each mart has an explicit grain for one business question and a model contract. Grafana reads straight from here. |

Gold is split by domain: Acquisition (`dim_channel`, `fct_sessions`), Engagement (`dim_page`, `fct_pageviews`), Commerce (`fct_orders`, `fct_order_items`), Finance (`fct_refunds`), Customer (`dim_customer`), Product (`dim_product`, `dim_product_history`) and Shared (`dim_date`, `dim_device`). The Platinum marts are `mart_marketing_daily`, `mart_funnel_daily`, `mart_landing_page_daily`, `mart_finance_daily`, `mart_product_daily` and `mart_customer_cohorts`. The reasoning behind each grain and metric is in [docs/domain-modeling.md](docs/domain-modeling.md).

![dbt docs overview](docs/images/dbt-overview.png)

![dbt lineage from landing to platinum](docs/images/dbt-lineage.png)

The source has no `updated_at`, so product name history is kept with a dbt `check` snapshot (SCD2). `dim_product` holds the current version, and `dim_product_history` holds the versions we have observed. Facts join on the stable `product_id`. I don't pretend that what we observe today applies to a 2012 order.

## Airflow: six DAGs chained by Datasets

At first there was a single DAG: extract, then run all of dbt. It worked, but it had three problems. Re-running the quality checks meant re-running the whole pipeline. A broken dashboard didn't tell you which step failed. And everything that happens "once the numbers exist" (checks, reporting, catalog sync) was lumped into the same block.

The pipeline is now six DAGs. They signal each other through [Airflow Datasets](https://airflow.apache.org/docs/apache-airflow/2.10.5/authoring-and-scheduling/datasets.html) instead of relying on fixed start times:

```mermaid
flowchart LR
    ingest["web_analytics_ingest<br/>daily 01:00"]
    transform["web_analytics_transform<br/>dbt layer by layer"]
    dq["web_analytics_data_quality"]
    cat["web_analytics_catalog"]
    kpi["web_analytics_kpi_digest"]
    maint["warehouse_maintenance<br/>Sunday 03:00"]
    ingest -- "landing.ingestion_runs" --> transform
    transform -- "6 Platinum marts" --> dq
    transform -- "6 Platinum marts" --> cat
    transform -- "6 Platinum marts" --> kpi
```

| DAG | What it does | Notes |
|---|---|---|
| `web_analytics_ingest` | Checks the source connection, runs the full extraction, then reconciles landing row counts with `ingestion_runs` | Only emits its dataset once the reconciliation passes |
| `web_analytics_transform` | `dbt source freshness`, then bronze → silver → snapshot → gold → platinum, each layer a Cosmos task group | 39 tasks; one task per model, so a failure points at the model |
| `web_analytics_data_quality` | 9 cross-model checks between marts, facts and landing, written to `ops.data_quality_results` | One task per check; the final gate fails if a blocking check failed |
| `web_analytics_catalog` | `dbt docs generate`, measures documentation coverage, syncs OpenMetadata when configured | The OpenMetadata step skips itself without host/token |
| `web_analytics_kpi_digest` | Compares the last complete day's KPIs with the 28 days before, flags \|z\| > 3, posts a summary to a webhook | Unusual days are flagged, not failed |
| `warehouse_maintenance` | `VACUUM ANALYZE`, table size history, prunes `ops` rows older than 180 days | Runs outside the ingest window |

![Airflow DAG list](docs/images/airflow-dags.png)

![web_analytics_transform graph](docs/images/airflow-transform.png)

![web_analytics_data_quality graph](docs/images/airflow-data-quality.png)

Three decisions here are worth explaining:

- **Freshness alerts, but doesn't block the build.** On the real data (loaded weeks ago), `source freshness` reported `ERROR STALE` and blocked all 38 tasks after it. On the normal path, transform only starts right after ingest publishes, so freshness always passes. It only fails when someone triggers a rebuild by hand on old data, and in that case I want an alert, not a blocked rebuild. The task still fails and still alerts, but the layers after it keep running.
- **Cosmos reads a prebuilt manifest instead of calling `dbt ls`.** With five task groups, parsing `transform.py` took 12 to 30 seconds on every pass, close to the 30-second `dagbag_import_timeout`. The Dockerfile now runs `dbt parse` at build time, and parsing takes about 0.6 seconds.
- **Each mart is its own dataset.** The three downstream DAGs wait until all six marts have been updated. I also turned off Cosmos's per-model datasets: they added about 30 datasets that nothing schedules on and made the Datasets view unreadable.

The DAG logic lives in the [pipeline/](pipeline/) package. It doesn't import Airflow, so it is unit-tested and can run by hand:

```bash
python -m pipeline quality      # run the 9 checks, write ops.data_quality_results
python -m pipeline kpi          # print the KPI digest
python -m pipeline coverage     # documentation coverage from dbt/target
python -m pipeline maintenance  # vacuum + record sizes + prune ops
```

CI runs `python -m pipeline quality` after `dbt build` too, so a change that makes a mart disagree with its facts is caught in the pull request.

When a task fails, `on_failure_callback` ([dags/callbacks.py](dags/callbacks.py)) always logs it. If `ALERT_WEBHOOK_URL` is set, it also posts a Slack-style message (Mattermost and Google Chat accept it too). The KPI digest goes to `DIGEST_WEBHOOK_URL`.

## Grafana: ten dashboards

The dashboards are generated by [scripts/build_dashboards.py](scripts/build_dashboards.py) rather than edited by hand. Grafana JSON runs to thousands of lines, and a few hand edits are enough for styles and queries to drift apart. CI runs `python -m scripts.build_dashboards --check` to make sure the JSON in the repo matches the generator.

| Folder | Dashboard | Question it answers |
|---|---|---|
| Business | Executive Overview | Revenue, orders, sessions, conversion, AOV, refund rate; monthly scorecard |
| Business | Marketing & Acquisition | Which channels bring traffic, which ones convert, desktop vs mobile, brand vs nonbrand |
| Business | Engagement & Funnel | Where checkout loses people, which landing pages bounce |
| Business | Product Performance | Revenue, margin, refund rate and cross-sell per product |
| Business | Customer & Cohorts | Retention by first-order cohort, cumulative LTV, new vs returning visitors |
| Business | Finance & P&L | Revenue, COGS, refunds, margin; a ±3σ band on daily net revenue |
| Platform | Pipeline Runs | DAG run history, durations, slowest tasks, recent failures (from the Airflow metadata DB) |
| Platform | Data Quality & Catalog | Latest check results, documentation coverage, landing load history, KPI digest |
| Platform | Warehouse Capacity | Size against the Supabase Free 500 MB quota, largest tables, dead tuples |
| Platform | Airflow Operations | Scheduler heartbeat, task failures, executor slots, DAG parse time, error logs from Loki |

The Business dashboards have variables for grain (day/week/month/quarter), and for channel, device or product where relevant. The default time range is 2012-03-19 to 2015-03-20, which matches the dataset.

![Executive Overview](docs/images/grafana-executive.png)

![Marketing & Acquisition](docs/images/grafana-marketing.png)

<details>
<summary>The other Business dashboards</summary>

![Engagement & Funnel](docs/images/grafana-engagement.png)

![Product Performance](docs/images/grafana-product.png)

![Customer & Cohorts](docs/images/grafana-customer.png)

![Finance & P&L](docs/images/grafana-finance.png)

</details>

![Data Quality & Catalog](docs/images/grafana-data-quality.png)

<details>
<summary>The other Platform dashboards and Prometheus</summary>

![Pipeline Runs](docs/images/grafana-pipelines.png)

![Warehouse Capacity](docs/images/grafana-capacity.png)

![Airflow Operations](docs/images/grafana-operations.png)

![Prometheus targets](docs/images/prometheus-targets.png)

![Prometheus alerts](docs/images/prometheus-alerts.png)

</details>

The real numbers have a few interesting things in them. The repeat purchase rate is only about 1.9%, and repeat orders stop entirely four months after the first order, so the retention table ends at M4. Mobile converts at about 3.1%, against 8.5% on desktop. Birthday Sugar Panda has the highest refund rate (6.0% of units), while Mr. Fuzzy, the first product, had one month where refunds jumped to about 14% in mid-2014.

All screenshots come from the local platform running on the real data. Re-capture them with `cd tools/docs && npm install && npm run screenshots`; the environment variables are listed at the top of [capture.cjs](tools/docs/capture.cjs).

Prometheus loads the rules in [observability/alerts.yml](observability/alerts.yml): exporter down, scheduler not heartbeating, DAG import errors, task failures, `web_analytics_transform` with no success in 26 hours, and a failed data quality run. Add Alertmanager to route alerts to chat or email.

## Data quality: dbt tests are not enough

dbt tests check each model on its own: not null, unique, key relationships, a funnel that never runs backwards, conversion within [0, 1], no overlapping SCD2 ranges. On top of that there are 3 unit tests for metric logic, source freshness (warn after 36 hours, error after 72), and model contracts on the 6 Platinum marts because Grafana reads them directly.

But many of the nastiest bugs sit *between* models: the mart adds up to one number, the facts add up to another. The data quality DAG checks exactly those places:

| Check | Blocks the DAG? |
|---|---|
| Gross revenue in `mart_finance_daily` equals the sum over `fct_orders` | Yes |
| Refunds in `mart_finance_daily` equal the sum over `fct_refunds` | Yes |
| Net revenue by product adds up to net revenue by day | Yes |
| Sessions in `mart_marketing_daily` equal the rows in `fct_sessions` | Yes |
| No funnel row where a later step has more sessions than an earlier one | Yes |
| Conversion rate within [0, 1] | Yes |
| `mart_finance_daily` covers the latest order or refund day | Yes |
| Landing row counts match the last extraction in `ingestion_runs` | Yes |
| No source table lost more than 1% of its rows since the previous extraction | No, warning only |

All nine pass on the real data. For example, USD 1,938,509.75 of gross revenue matches between mart and facts, and 472,871 sessions match between the marketing mart and `fct_sessions`.

The catalog DAG also surfaced a real gap: 100% of model and snapshot columns are documented, but only 13 of 34 source columns are (38%). The landing columns are documented as Postgres comments and not yet in `sources.yml`. The Data Quality dashboard shows this number so it doesn't get forgotten.

## OpenMetadata

CD pushes metadata to OpenMetadata in three steps ([scripts/metadata_ingest.py](scripts/metadata_ingest.py)):

1. **Bootstrap** ([scripts/openmetadata_bootstrap.py](scripts/openmetadata_bootstrap.py)): creates or updates the `analytics-engineering` team, 9 domains, the `WebAnalytics` glossary, the `Sensitivity` classification and the 6 Grafana dashboards. It is idempotent, so it can run any number of times.
2. **PostgreSQL metadata**: registers the landing and dbt schemas, with tables, views, DDL and comments. It always runs in full so new tables exist in the catalog before dbt is ingested.
3. **dbt**: table and column descriptions, owners, domains, tiers, glossary terms, the `Sensitivity.Confidential` tag on `user_id`, lineage all the way to the dashboards (through dbt exposures), raw and compiled SQL, and test results.

All declarations live in dbt: `meta.owner` and `meta.openmetadata.{domain, tier}` on models, `meta.openmetadata.{glossary, tags}` on columns. [test_metadata_ingest.py](tests/test_metadata_ingest.py) checks that every referenced name is created by the bootstrap. Each Business dashboard has an exposure in [dbt/models/exposures.yml](dbt/models/exposures.yml), so lineage reaches the dashboard that uses each mart.

I ran it end to end against a local OpenMetadata 2.0.7: 100% success, 0 warnings, 0 errors. Details are in [docs/validation.md](docs/validation.md#openmetadata-ingestion). Server setup and permissions are in [docs/governance.md](docs/governance.md).

![mart_finance_daily in OpenMetadata](docs/images/openmetadata-table.png)

![Lineage of mart_finance_daily](docs/images/openmetadata-lineage.png)

<details>
<summary>Glossary and domains</summary>

![WebAnalytics glossary](docs/images/openmetadata-glossary.png)

![Domains](docs/images/openmetadata-domains.png)

</details>

For the lineage view to show everything from landing to the dashboard, set the upstream depth to 4 or more in OpenMetadata's Settings → Lineage (the default is 2).

## CI/CD

**CI** runs on every pull request and every push to `main`. It starts a clean PostgreSQL and runs black, a check that the dashboards match the generator, sqlfluff, unit tests, a fixture load, `dbt parse/compile/build`, `source freshness`, `docs generate`, the 9 quality checks and the documentation coverage. A separate job validates the OpenMetadata ingestion config with the same SDK version that CD installs. CI never touches the real source.

**Automatic CD** runs after CI succeeds on `main` and checks out the exact commit CI tested. It downloads the production manifest as state, runs `dbt build --select state:modified+ --defer`, regenerates the full manifest and catalog, uploads versioned artifacts to S3, ingests metadata for the changed models, and only then updates `production/latest.json`.

**Manual CD** (Actions → CD → Run workflow) rebuilds everything and runs a full metadata ingestion. The first deployment must run this way to create a baseline; without one, the slim run fails because there is no state to compare against.

A few things to keep in mind when running it:

- Slim CD only catches *code* changes. New data still comes from the daily DAG.
- Don't let CD and the DAG write to the warehouse at the same time. A PostgreSQL transaction doesn't cover the whole dbt graph, so a CD that fails halfway may already have changed some tables even though the manifest wasn't promoted.
- A full build doesn't reset SCD2 history and doesn't drop old tables. Clean-ups go through a reviewed migration.

The GitHub `production` environment needs the secrets `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`, `PGPASSWORD`, `S3_ENDPOINT_URL`, `S3_BUCKET`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `OPENMETADATA_HOST`, `OPENMETADATA_JWT`. It also needs the variables `OPENMETADATA_VERSION` (must match the server exactly), `OPENMETADATA_SERVICE` (defaults to `supabase`) and `AWS_DEFAULT_REGION` (must match the Storage settings). The optional secrets `OPENMETADATA_PGUSER` and `OPENMETADATA_PGPASSWORD` give the catalog a read-only user. SQL Server credentials are only used by the Airflow runtime; CD doesn't need them.

## Loading the real data

The git-ignored `.env` holds two groups of variables. `MSSQL_*` is the Xóm Data source, with a SELECT-only account. `PG*`, `S3_*` and `AWS_*` are the Supabase warehouse and Storage. A template with empty credentials is in [.env.supabase.example](.env.supabase.example).

Don't `source .env` in a shell if a password contains special characters. Use the bundled loader instead: it reads each `KEY=value` line, never runs a shell and never prints secrets.

```bash
.venv/bin/python -m scripts.with_env .venv/bin/python -m ingestion.web_analytics
.venv/bin/python -m scripts.with_env .venv/bin/dbt build --project-dir dbt --profiles-dir dbt --target prod
```

The source has no `updated_at` or CDC, so every run is a full extraction with keyset pagination, in batches of at most 10,000 rows. `Decimal` values are kept as strings so no precision is lost. Once all six tables are in, a single transaction publishes landing and writes `ingestion_runs`. If anything fails, all of landing rolls back. An advisory lock stops two ingestions from overlapping. Raw gzip JSONL goes to S3 under the extraction ID, and `complete.json` is written only after the database commit.

There are two limits I haven't solved. First, S3 and Postgres don't share a transaction: if writing the marker fails after the commit, the run has to be retried. Second, the source is read at READ COMMITTED, one query at a time. The row count check catches some changes, but it doesn't guarantee a point-in-time snapshot while the source is being written.

A note on Supabase: in my environment the direct endpoint only returned IPv6 and failed with "network unreachable". Take the host/user/port from **Supabase → Connect → Session pooler**, then update `PGHOST`, `PGUSER`, `PGPORT` and `AIRFLOW_PGHOST`.

## Validation results and limits

- **Full extraction of the real data:** 1,735,068 rows from SQL Server into a local PostgreSQL.
- **Rebuild on the real data (26 Dec 2026):** `dbt build` PASS 213/213 (30 models, 1 snapshot, 179 data tests, 3 unit tests) in 26 seconds.
- **Airflow on the same data:** the ingest → transform → quality/catalog/KPI chain ran successfully. Transform takes 3 to 6 minutes, because Cosmos runs every model as its own task.
- **Python:** 29 unit tests pass.
- **Dashboards:** every SQL query of the 10 dashboards was run through the Grafana API, and every one returned data.

The limits I know about:

- **Storage:** the database measures about 986 MB, nearly twice the [Supabase Free 500 MB quota](https://supabase.com/docs/guides/platform/billing-on-supabase). Don't load the full dataset with the current materializations into the Free plan until storage is dealt with. The Warehouse Capacity dashboard shows this number.
- **Ingest in Airflow:** in the latest validation, the ingest DAG ran against the fixture in a separate database. I didn't re-extract the 1.7 million rows from SQL Server, so the real landing is still the earlier load. That's why the dashboard shows the last landing load as about 7 weeks old.
- **Environment scope:** the Airflow standalone and Docker Compose setup here is a development environment. Real Supabase and OpenMetadata deployments only count as done once credentials are in place and an end-to-end run has passed on them.
- **Dependencies:** versions are pinned so builds are reproducible. Review security updates before using this in production.

Details of each validation round are in [docs/validation.md](docs/validation.md).

![Validation report](docs/images/validation-report.png)

## Repository layout

```
ingestion/        SQL Server → landing extraction (one transaction)
dbt/              bronze → platinum models, snapshot, tests, exposures
pipeline/         DAG logic: quality, KPI, coverage, maintenance (no Airflow dependency)
dags/             the six Airflow DAGs + failure callback
observability/    Prometheus, Loki/Alloy, Grafana provisioning and dashboard JSON
scripts/          deploy, OpenMetadata, dashboard and diagram generators
tests/            unit tests
tools/docs/       Playwright script that takes the README screenshots
```

## Author

Built by [tunguyenn99](https://github.com/tunguyenn99).

- LinkedIn: [linkedin.com/in/tunguyenn99](https://www.linkedin.com/in/tunguyenn99/)
- Xóm Data community: [facebook.com/groups/xomdata](https://www.facebook.com/groups/xomdata). The dataset in this project comes from there as well.

If something looks wrong or you want to discuss a design decision, open an issue or reach out on LinkedIn.

License: [LICENSE](LICENSE).
