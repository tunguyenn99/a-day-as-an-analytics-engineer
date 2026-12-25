# Xóm Ecom Tracker: một ngày làm Analytics Engineer

**Tiếng Việt** | [English](README.en.md)

Đây là project mình làm để trả lời một câu hỏi khá cụ thể: nếu được giao một nguồn dữ liệu web analytics thô và được yêu cầu "dựng cho team một hệ thống số liệu dùng được", thì một Analytics Engineer sẽ làm những gì từ sáng đến tối?

Dữ liệu là bộ [web_analytics của Xóm Dataset](https://dataset.xomdata.com/datasets/schema/web_analytics), gồm khoảng 1,7 triệu dòng session, pageview, đơn hàng, refund và sản phẩm của một cửa hàng gấu bông online từ 2012 đến 2015. Nguồn nằm trên SQL Server. Mình kéo nó về PostgreSQL (Supabase), mô hình hóa bằng dbt theo kiểu medallion, điều phối bằng Airflow, theo dõi bằng Grafana/Prometheus/Loki và đăng ký metadata lên OpenMetadata. Toàn bộ có CI/CD trên GitHub Actions.

![Kiến trúc tổng thể](docs/images/architecture.png)

*Sơ đồ chỉnh được bằng Excalidraw: [architecture.excalidraw](docs/images/architecture.excalidraw). Sinh lại bằng `python scripts/build_architecture_diagram.py`.*

## Chạy thử trên máy

Bạn cần Docker Compose, Python 3.11 và [uv](https://docs.astral.sh/uv/). Không cần tài khoản SQL Server hay Supabase: bản demo dùng một fixture tổng hợp nhỏ và một PostgreSQL chạy local.

```bash
make install    # tạo .venv và cài dependency
make demo       # bật Postgres local, nạp fixture, chạy dbt build
make validate   # black, sqlfluff, unit test, dbt parse
```

Fixture được cố ý làm "khó chịu": có session đặt nhiều đơn, có item bị refund nhiều lần, có funnel đi sai thứ tự. Đó đúng là những chỗ mà metric hay bị đếm trùng hoặc đếm thiếu.

Muốn xem cả Airflow, Grafana và Prometheus thì chạy:

```bash
make platform-local
```

Sau đó mở Airflow ở http://localhost:8080 (mật khẩu admin in trong log của container), Grafana ở http://localhost:3000 (admin / `local-only-change-me`) và Prometheus ở http://localhost:9090.

## Dữ liệu đi qua những tầng nào

| Tầng | Có gì | Vì sao tách riêng |
|---|---|---|
| Landing | 6 bảng nguồn + `ingestion_runs` | Bản copy nguyên trạng của lần extract gần nhất. Cả 6 bảng được publish trong **một** transaction, nên không bao giờ có trạng thái nửa cũ nửa mới. |
| Bronze | 6 view `brz_*` | Payload JSON, hash và metadata của lần extract. Chưa diễn giải gì. |
| Silver | 6 bảng `slv_*` | Ép kiểu, test khóa chính/khóa ngoại, chuẩn hóa chuỗi rỗng. Mình giữ nguyên datetime nguồn vì nguồn chưa công bố timezone. |
| Gold | 12 model theo domain | Dimension dùng chung và fact ở mức nguyên tử. Không nhét KPI dashboard vào fact. |
| Platinum | 6 data mart | Mỗi mart có grain rõ ràng cho một câu hỏi kinh doanh và có model contract. Grafana đọc thẳng từ đây. |

Gold chia theo domain: Acquisition (`dim_channel`, `fct_sessions`), Engagement (`dim_page`, `fct_pageviews`), Commerce (`fct_orders`, `fct_order_items`), Finance (`fct_refunds`), Customer (`dim_customer`), Product (`dim_product`, `dim_product_history`) và Shared (`dim_date`, `dim_device`). Các mart Platinum gồm `mart_marketing_daily`, `mart_funnel_daily`, `mart_landing_page_daily`, `mart_finance_daily`, `mart_product_daily` và `mart_customer_cohorts`. Lý do chọn grain và định nghĩa từng metric nằm trong [docs/domain-modeling.md](docs/domain-modeling.md).

![dbt docs: tổng quan](docs/images/dbt-overview.png)

![dbt lineage từ landing tới platinum](docs/images/dbt-lineage.png)

Nguồn không có `updated_at`, nên lịch sử tên sản phẩm được giữ bằng một dbt snapshot kiểu `check` (SCD2). `dim_product` là bản hiện tại, còn `dim_product_history` là các phiên bản quan sát được. Fact join theo `product_id` ổn định. Mình không gán lịch sử quan sát hôm nay ngược về một đơn hàng năm 2012.

## Airflow: 6 DAG nối nhau bằng Datasets

Lúc đầu project chỉ có một DAG: extract xong thì chạy hết dbt. Cách đó chạy được, nhưng có ba vấn đề. Muốn chạy lại phần kiểm tra chất lượng thì phải chạy lại cả pipeline. Một lỗi dashboard không biết nằm ở bước nào. Và những việc "sau khi có số liệu" như kiểm tra, báo cáo, đồng bộ catalog bị gộp vào cùng một khối.

Giờ pipeline được tách thành 6 DAG. Các DAG báo cho nhau qua [Airflow Datasets](https://airflow.apache.org/docs/apache-airflow/2.10.5/authoring-and-scheduling/datasets.html) thay vì dựa vào giờ chạy cố định:

```mermaid
flowchart LR
    ingest["web_analytics_ingest<br/>01:00 hằng ngày"]
    transform["web_analytics_transform<br/>dbt theo từng layer"]
    dq["web_analytics_data_quality"]
    cat["web_analytics_catalog"]
    kpi["web_analytics_kpi_digest"]
    maint["warehouse_maintenance<br/>Chủ nhật 03:00"]
    ingest -- "landing.ingestion_runs" --> transform
    transform -- "6 mart Platinum" --> dq
    transform -- "6 mart Platinum" --> cat
    transform -- "6 mart Platinum" --> kpi
```

| DAG | Làm gì | Ghi chú |
|---|---|---|
| `web_analytics_ingest` | Kiểm tra kết nối nguồn, extract toàn bộ, rồi đối chiếu số dòng landing với `ingestion_runs` | Chỉ phát dataset khi bước đối chiếu đạt |
| `web_analytics_transform` | `dbt source freshness`, rồi lần lượt bronze → silver → snapshot → gold → platinum, mỗi layer là một task group Cosmos | 39 task; mỗi model một task nên lỗi chỉ thẳng vào model |
| `web_analytics_data_quality` | 9 phép đối chiếu chéo giữa mart, fact và landing, ghi kết quả vào `ops.data_quality_results` | Một task cho mỗi check; cổng cuối fail nếu có check chặn bị fail |
| `web_analytics_catalog` | `dbt docs generate`, đo độ phủ tài liệu, đồng bộ OpenMetadata nếu đã cấu hình | Bước OpenMetadata tự skip khi thiếu host/token |
| `web_analytics_kpi_digest` | So KPI của ngày trọn vẹn gần nhất với 28 ngày trước đó, gắn cờ nếu \|z\| > 3, gửi bản tóm tắt qua webhook | Ngày bất thường chỉ bị gắn cờ, không làm fail pipeline |
| `warehouse_maintenance` | `VACUUM ANALYZE`, ghi lịch sử dung lượng bảng, dọn dữ liệu `ops` cũ hơn 180 ngày | Chạy ngoài khung giờ ingest |

![Danh sách DAG trong Airflow](docs/images/airflow-dags.png)

![Graph của web_analytics_transform](docs/images/airflow-transform.png)

![Graph của web_analytics_data_quality](docs/images/airflow-data-quality.png)

Có ba quyết định ở đây mình thấy đáng kể lại:

- **Freshness cảnh báo nhưng không chặn build.** Lúc chạy trên dữ liệu thật (nạp từ vài tuần trước), `source freshness` báo `ERROR STALE` và chặn cả 38 task phía sau. Trong luồng bình thường, transform chỉ chạy ngay sau khi ingest publish nên freshness luôn đạt. Nó chỉ fail khi có người trigger tay trên dữ liệu cũ, và lúc đó mình muốn được báo chứ không muốn bị chặn rebuild. Task này vẫn fail và vẫn gửi alert, nhưng các layer phía sau chạy tiếp.
- **Cosmos đọc manifest dựng sẵn thay vì gọi `dbt ls`.** Với 5 task group, mỗi lần Airflow parse file `transform.py` mất 12 đến 30 giây, sát ngưỡng `dagbag_import_timeout` (30 giây). Giờ Dockerfile chạy `dbt parse` lúc build image, và parse chỉ còn khoảng 0,6 giây.
- **Mỗi mart là một dataset riêng.** Ba DAG phía sau đợi đủ cả 6 mart được cập nhật mới chạy. Mình cũng tắt tính năng tự phát dataset theo từng model của Cosmos. Nó sinh thêm khoảng 30 dataset không dùng để lên lịch và làm màn hình Datasets rất rối.

Logic của các DAG nằm trong package [pipeline/](pipeline/), không import Airflow, nên test được bằng unittest và chạy tay được:

```bash
python -m pipeline quality      # chạy 9 check, ghi vào ops.data_quality_results
python -m pipeline kpi          # in bản KPI digest
python -m pipeline coverage     # độ phủ tài liệu từ dbt/target
python -m pipeline maintenance  # vacuum + ghi dung lượng + dọn ops
```

CI cũng chạy `python -m pipeline quality` sau `dbt build`, nên một thay đổi làm mart lệch với fact sẽ bị chặn ngay ở pull request.

Khi task lỗi, `on_failure_callback` ([dags/callbacks.py](dags/callbacks.py)) luôn ghi log. Nếu có đặt `ALERT_WEBHOOK_URL` thì nó gửi thêm tin nhắn kiểu Slack (Mattermost, Google Chat cũng nhận được). KPI digest gửi qua `DIGEST_WEBHOOK_URL`.

## Grafana: 10 dashboard

Dashboard được sinh bằng [scripts/build_dashboards.py](scripts/build_dashboards.py) chứ không sửa tay từng file JSON. Grafana JSON dài vài nghìn dòng, sửa tay vài lần là lệch style và lệch query. CI chạy `python -m scripts.build_dashboards --check` để chắc rằng JSON trong repo khớp với generator.

| Folder | Dashboard | Trả lời câu hỏi gì |
|---|---|---|
| Business | Executive Overview | Doanh thu, đơn, session, conversion, AOV, tỷ lệ refund; bảng scorecard theo tháng |
| Business | Marketing & Acquisition | Kênh nào mang traffic, kênh nào chuyển đổi, desktop và mobile khác nhau ra sao, brand và nonbrand |
| Business | Engagement & Funnel | Khách rơi ở bước nào của checkout, landing page nào bounce nhiều |
| Business | Product Performance | Doanh thu, margin, tỷ lệ refund và cross-sell của từng sản phẩm |
| Business | Customer & Cohorts | Retention theo cohort đơn đầu tiên, LTV cộng dồn, khách mới và khách quay lại |
| Business | Finance & P&L | Doanh thu, COGS, refund, margin; dải ±3σ cho doanh thu ròng theo ngày |
| Platform | Pipeline Runs | Lịch sử DAG run, thời gian chạy, task chậm nhất, lỗi gần đây (đọc từ metadata DB của Airflow) |
| Platform | Data Quality & Catalog | Kết quả check mới nhất, độ phủ tài liệu, lịch sử nạp landing, KPI digest |
| Platform | Warehouse Capacity | Dung lượng so với quota 500 MB của Supabase Free, bảng lớn nhất, dead tuple |
| Platform | Airflow Operations | Heartbeat scheduler, task fail, executor slot, thời gian parse DAG, log lỗi từ Loki |

Các dashboard Business có biến chọn grain (ngày/tuần/tháng/quý), kênh, thiết bị và sản phẩm tùy dashboard. Khoảng thời gian mặc định là 2012-03-19 đến 2015-03-20, khớp với dataset.

![Executive Overview](docs/images/grafana-executive.png)

![Marketing & Acquisition](docs/images/grafana-marketing.png)

<details>
<summary>Các dashboard Business còn lại</summary>

![Engagement & Funnel](docs/images/grafana-engagement.png)

![Product Performance](docs/images/grafana-product.png)

![Customer & Cohorts](docs/images/grafana-customer.png)

![Finance & P&L](docs/images/grafana-finance.png)

</details>

![Data Quality & Catalog](docs/images/grafana-data-quality.png)

<details>
<summary>Các dashboard Platform còn lại và Prometheus</summary>

![Pipeline Runs](docs/images/grafana-pipelines.png)

![Warehouse Capacity](docs/images/grafana-capacity.png)

![Airflow Operations](docs/images/grafana-operations.png)

![Prometheus targets](docs/images/prometheus-targets.png)

![Prometheus alerts](docs/images/prometheus-alerts.png)

</details>

Nhìn vào số liệu thật có vài điều thú vị. Tỷ lệ mua lại chỉ khoảng 1,9%, và đơn mua lại dừng hẳn sau tháng thứ 4 kể từ đơn đầu, nên bảng retention chỉ đi tới M4. Mobile chuyển đổi khoảng 3,1%, so với 8,5% của desktop. Birthday Sugar Panda có tỷ lệ refund cao nhất (6,0% số unit), còn Mr. Fuzzy, sản phẩm đầu tiên, từng có tháng refund vọt lên khoảng 14% vào giữa 2014.

Mọi ảnh trên được chụp từ platform local chạy trên dữ liệu thật. Chụp lại bằng `cd tools/docs && npm install && npm run screenshots`; các biến môi trường được ghi ở đầu [capture.cjs](tools/docs/capture.cjs).

Prometheus nạp các rule trong [observability/alerts.yml](observability/alerts.yml): exporter down, scheduler ngừng heartbeat, DAG import lỗi, task fail, `web_analytics_transform` không thành công trong 26 giờ, và DAG data quality fail. Muốn đẩy alert ra chat hoặc email thì thêm Alertmanager.

## Kiểm tra chất lượng: dbt test chưa đủ

dbt test kiểm từng model riêng lẻ: not null, unique, quan hệ khóa, funnel không đảo chiều, conversion nằm trong [0, 1], SCD2 không chồng lấn. Ngoài ra có 3 unit test cho logic metric, source freshness (cảnh báo sau 36 giờ, lỗi sau 72 giờ), và model contract cho 6 mart Platinum vì Grafana đọc trực tiếp chúng.

Nhưng nhiều lỗi khó chịu nhất lại nằm *giữa* các model: mart cộng ra một con số, fact cộng ra con số khác. DAG data quality kiểm đúng những chỗ đó:

| Check | Chặn DAG? |
|---|---|
| Doanh thu gộp trong `mart_finance_daily` bằng tổng của `fct_orders` | Có |
| Refund trong `mart_finance_daily` bằng tổng của `fct_refunds` | Có |
| Doanh thu ròng theo sản phẩm cộng lại bằng doanh thu ròng theo ngày | Có |
| Số session trong `mart_marketing_daily` bằng số dòng `fct_sessions` | Có |
| Không có dòng funnel nào mà bước sau nhiều hơn bước trước | Có |
| Conversion rate nằm trong [0, 1] | Có |
| `mart_finance_daily` phủ tới ngày có đơn hoặc refund mới nhất | Có |
| Số dòng landing khớp với lần extract cuối trong `ingestion_runs` | Có |
| Không bảng nguồn nào mất quá 1% số dòng so với lần extract trước | Không, chỉ cảnh báo |

Trên dữ liệu thật, cả 9 check đều đạt. Ví dụ: 1.938.509,75 USD doanh thu gộp khớp giữa mart và fact, 472.871 session khớp giữa marketing mart và `fct_sessions`.

DAG catalog cũng tìm ra một điểm yếu thật: 100% model và snapshot có mô tả cột, nhưng source mới có 13/34 cột (38%). Lý do là cột landing được mô tả bằng comment trong Postgres chứ chưa có trong `sources.yml`. Dashboard Data Quality hiện con số này để nó không bị quên.

## OpenMetadata

CD đẩy metadata lên OpenMetadata qua ba bước ([scripts/metadata_ingest.py](scripts/metadata_ingest.py)):

1. **Bootstrap** ([scripts/openmetadata_bootstrap.py](scripts/openmetadata_bootstrap.py)): tạo hoặc cập nhật team `analytics-engineering`, 9 domain, glossary `WebAnalytics`, classification `Sensitivity` và 6 dashboard Grafana. Bước này idempotent, chạy lại bao nhiêu lần cũng được.
2. **PostgreSQL metadata**: đăng ký schema landing và các schema dbt, kèm table, view, DDL và comment. Bước này luôn chạy full để bảng mới có trong catalog trước khi ingest dbt.
3. **dbt**: mô tả bảng và cột, owner, domain, tier, glossary term, tag `Sensitivity.Confidential` cho `user_id`, lineage tới tận dashboard (qua dbt exposure), SQL gốc và SQL đã compile, kết quả test.

Mọi khai báo đều nằm trong dbt: `meta.owner`, `meta.openmetadata.{domain, tier}` ở model, `meta.openmetadata.{glossary, tags}` ở cột. Test [test_metadata_ingest.py](tests/test_metadata_ingest.py) đảm bảo mọi tên được tham chiếu đều đã được bootstrap tạo. Mỗi dashboard Business có một exposure trong [dbt/models/exposures.yml](dbt/models/exposures.yml), nên lineage đi tới đúng dashboard đang dùng mart đó.

Mình đã chạy end-to-end với OpenMetadata 2.0.7 local: 100% thành công, 0 warning, 0 lỗi. Chi tiết ở [docs/validation.md](docs/validation.md#openmetadata-ingestion). Cách dựng server và phân quyền ở [docs/governance.md](docs/governance.md).

![Bảng mart_finance_daily trong OpenMetadata](docs/images/openmetadata-table.png)

![Lineage của mart_finance_daily](docs/images/openmetadata-lineage.png)

<details>
<summary>Glossary và domain</summary>

![Glossary WebAnalytics](docs/images/openmetadata-glossary.png)

![Domain](docs/images/openmetadata-domains.png)

</details>

Muốn ảnh lineage hiện đủ từ landing tới dashboard thì cần đặt upstream depth ≥ 4 trong Settings → Lineage của OpenMetadata (mặc định là 2).

## CI/CD

**CI** chạy trên mỗi pull request và mỗi lần push lên `main`. Nó dựng một PostgreSQL sạch, rồi chạy black, kiểm tra dashboard có khớp generator không, sqlfluff, unit test, nạp fixture, `dbt parse/compile/build`, `source freshness`, `docs generate`, 9 check chất lượng và đo độ phủ tài liệu. Một job riêng kiểm tra cấu hình ingestion OpenMetadata bằng đúng phiên bản SDK mà CD sẽ dùng. CI không bao giờ chạm vào nguồn thật.

**CD tự động** chạy sau khi CI trên `main` thành công, checkout đúng commit vừa qua CI. Nó tải manifest production làm state, chạy `dbt build --select state:modified+ --defer`, sinh lại toàn bộ manifest và catalog, upload artifact lên S3 theo phiên bản, ingest metadata cho các model vừa đổi, rồi mới cập nhật `production/latest.json`.

**CD chạy tay** (Actions → CD → Run workflow) build lại toàn bộ và ingest metadata đầy đủ. Lần deploy đầu tiên phải chạy cách này để có baseline, nếu không bản slim sẽ fail vì không có state để so.

Vài điều cần biết khi vận hành:

- Slim CD chỉ bắt thay đổi *code*. Dữ liệu mới vẫn đến từ DAG chạy hằng ngày.
- Tránh để CD và DAG cùng ghi vào warehouse một lúc. Transaction của PostgreSQL không bao trọn cả graph dbt, nên CD fail giữa chừng có thể đã đổi một số bảng dù chưa promote manifest.
- Build full không reset lịch sử SCD2 và không tự xóa bảng cũ. Dọn dẹp thì làm bằng migration có review.

GitHub environment `production` cần các secrets `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`, `PGPASSWORD`, `S3_ENDPOINT_URL`, `S3_BUCKET`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `OPENMETADATA_HOST`, `OPENMETADATA_JWT`. Nó cũng cần các variables `OPENMETADATA_VERSION` (phải khớp đúng phiên bản server), `OPENMETADATA_SERVICE` (mặc định `supabase`) và `AWS_DEFAULT_REGION` (khớp với cấu hình Storage). Hai secret tùy chọn `OPENMETADATA_PGUSER` và `OPENMETADATA_PGPASSWORD` cho phép catalog dùng một user chỉ đọc. Credentials SQL Server chỉ dùng ở runtime Airflow, CD không cần đến.

## Nạp dữ liệu thật

File `.env` (đã bị git-ignore) chứa hai nhóm biến. Nhóm `MSSQL_*` là nguồn Xóm Data, với tài khoản chỉ có quyền SELECT. Nhóm `PG*`, `S3_*` và `AWS_*` là warehouse Supabase và Storage. Mẫu để trống credentials nằm ở [.env.supabase.example](.env.supabase.example).

Đừng `source .env` bằng shell nếu mật khẩu có ký tự đặc biệt. Hãy dùng loader đi kèm, vì nó đọc từng dòng `KEY=value`, không chạy shell và không in secret:

```bash
.venv/bin/python -m scripts.with_env .venv/bin/python -m ingestion.web_analytics
.venv/bin/python -m scripts.with_env .venv/bin/dbt build --project-dir dbt --profiles-dir dbt --target prod
```

Nguồn không có `updated_at` hay CDC, nên mỗi lần chạy là một lần extract toàn bộ bằng keyset pagination, mỗi batch tối đa 10.000 dòng. Giá trị `Decimal` được giữ dưới dạng chuỗi để không mất độ chính xác. Khi đủ 6 bảng, một transaction duy nhất publish landing và ghi `ingestion_runs`. Nếu lỗi ở bất kỳ đâu, toàn bộ landing được rollback. Một advisory lock ngăn hai lần ingest chạy chồng nhau. Bản raw gzip JSONL được lưu lên S3 theo extraction ID, và file `complete.json` chỉ được ghi sau khi database commit.

Có hai giới hạn mình chưa giải quyết. Thứ nhất, S3 và Postgres không có transaction chung: nếu ghi marker lỗi sau khi commit thì phải chạy lại. Thứ hai, nguồn được đọc theo READ COMMITTED từng câu query. Bước so số dòng bắt được một số thay đổi, nhưng không đảm bảo snapshot tại một thời điểm nếu nguồn đang được ghi.

Một lưu ý cho Supabase: endpoint direct chỉ trả về IPv6 và báo network unreachable trong môi trường của mình. Hãy lấy host/user/port từ **Supabase → Connect → Session pooler**, rồi cập nhật `PGHOST`, `PGUSER`, `PGPORT` và `AIRFLOW_PGHOST`.

## Kết quả kiểm chứng và giới hạn

- **Full extract dữ liệu thật:** 1.735.068 dòng từ SQL Server vào PostgreSQL local.
- **Build lại trên dữ liệu thật (26/12/2026):** `dbt build` PASS 213/213 (30 model, 1 snapshot, 179 data test, 3 unit test) trong 26 giây.
- **Airflow trên cùng dữ liệu đó:** chuỗi ingest → transform → quality/catalog/KPI chạy thành công. Transform mất 3–6 phút, vì Cosmos chạy mỗi model thành một task riêng.
- **Python:** 29 unit test pass.
- **Dashboard:** mọi query SQL của 10 dashboard đều được chạy qua API của Grafana và đều trả về dữ liệu.

Các giới hạn mình biết:

- **Dung lượng:** database đo được khoảng 986 MB, gần gấp đôi [quota 500 MB của Supabase Free](https://supabase.com/docs/guides/platform/billing-on-supabase). Đừng nạp full dataset theo materialization hiện tại vào gói Free khi chưa xử lý dung lượng. Dashboard Warehouse Capacity hiện đúng con số này.
- **Ingest trong Airflow:** lần kiểm chứng gần nhất, DAG ingest chạy với fixture trên một database riêng. Mình không extract lại 1,7 triệu dòng từ SQL Server, nên landing thật vẫn là lần nạp cũ. Vì vậy dashboard báo "Last landing load" khoảng 7 tuần.
- **Phạm vi môi trường:** Airflow standalone và Docker Compose ở đây là môi trường phát triển. Supabase và OpenMetadata thật chỉ coi là xong khi đã có credentials và chạy kiểm chứng end-to-end trên đó.
- **Dependency:** các phiên bản được pin để tái lập được. Cần review security update trước khi dùng cho production.

Chi tiết từng lần kiểm chứng nằm ở [docs/validation.md](docs/validation.md).

![Báo cáo kiểm chứng](docs/images/validation-report.png)

## Cấu trúc repo

```
ingestion/        extract SQL Server → landing (một transaction)
dbt/              models bronze → platinum, snapshot, test, exposure
pipeline/         logic cho DAG: quality, KPI, coverage, maintenance (không phụ thuộc Airflow)
dags/             6 DAG Airflow + callback cảnh báo
observability/    Prometheus, Loki/Alloy, Grafana provisioning và dashboard JSON
scripts/          deploy, OpenMetadata, sinh dashboard và sơ đồ kiến trúc
tests/            unit test
tools/docs/       script Playwright chụp ảnh cho README
```

## Tác giả

Project do [tunguyenn99](https://github.com/tunguyenn99) thực hiện.

- LinkedIn: [linkedin.com/in/tunguyenn99](https://www.linkedin.com/in/tunguyenn99/)
- Cộng đồng Xóm Data: [facebook.com/groups/xomdata](https://www.facebook.com/groups/xomdata). Bộ dữ liệu trong project cũng đến từ đây.

Nếu bạn thấy chỗ nào sai, chưa hợp lý, hoặc muốn bàn thêm về một quyết định thiết kế, cứ mở issue hoặc nhắn mình qua LinkedIn.

Giấy phép: [LICENSE](LICENSE).
