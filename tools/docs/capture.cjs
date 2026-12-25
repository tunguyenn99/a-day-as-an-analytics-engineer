// Re-capture the README evidence screenshots from a running local platform
// (`make platform-local`). Usage:
//   cd tools/docs && npm install && npm run screenshots
// Env: GRAFANA_USER/GRAFANA_PASSWORD (default admin / local-only-change-me),
//      AIRFLOW_USER/AIRFLOW_PASSWORD (Airflow is skipped when unset),
//      OPENMETADATA_USER/OPENMETADATA_PASSWORD (OpenMetadata is skipped when
//      unset; local server default admin@open-metadata.org / admin),
//      SECTIONS (comma list, default grafana,prometheus,airflow,openmetadata),
//      OUT_DIR (default docs/images), CHROME_PATH (use a system Chrome instead
//      of `npx playwright install chromium`).
// OpenMetadata lineage shows landing -> platinum only when the server's
// Settings -> Lineage upstream depth is >= 4 (default 2).
const path = require("path");
const { chromium } = require("playwright");

const OUT = process.env.OUT_DIR || path.resolve(__dirname, "../../docs/images");
const GRAFANA = process.env.GRAFANA_URL || "http://localhost:3000";
const PROMETHEUS = process.env.PROMETHEUS_URL || "http://localhost:9090";
const AIRFLOW = process.env.AIRFLOW_URL || "http://localhost:8080";
const OPENMETADATA = process.env.OPENMETADATA_URL || "http://localhost:8585";
const OM_TABLE = `${process.env.OPENMETADATA_SERVICE || "supabase"}.postgres.${
  process.env.DBT_SCHEMA || "analytics"
}_platinum.mart_finance_daily`;
const SECTIONS = new Set(
  (process.env.SECTIONS || "grafana,prometheus,airflow,openmetadata").split(","),
);
// Grafana dashboard UID -> screenshot name (grafana-<name>.png).
const DASHBOARDS = [
  ["web-analytics", "executive"],
  ["marketing-acquisition", "marketing"],
  ["engagement-funnel", "engagement"],
  ["product-performance", "product"],
  ["customer-cohorts", "customer"],
  ["finance-pnl", "finance"],
  ["airflow-pipelines", "pipelines"],
  ["data-quality", "data-quality"],
  ["warehouse-capacity", "capacity"],
  ["analytics-operations", "operations"],
];

async function shot(page, url, file, waitFor, before) {
  // "load", not "networkidle": the Loki logs panel streams continuously.
  await page.goto(url, { waitUntil: "load" });
  if (waitFor) await page.waitForSelector(waitFor, { timeout: 30000 });
  await page.waitForTimeout(4000); // let panels finish querying and rendering
  if (before) await before(page);
  await page.screenshot({ path: path.join(OUT, file), fullPage: true });
  console.log("saved", file);
}

async function omLogin(page) {
  await page.goto(`${OPENMETADATA}/signin`);
  await page.fill("#email", process.env.OPENMETADATA_USER);
  await page.fill("#password", process.env.OPENMETADATA_PASSWORD);
  await page.click("button[type=submit]");
  await page.waitForURL((u) => !u.pathname.startsWith("/signin"), { timeout: 30000 });
}

async function openmetadata(browser) {
  // 2x scale keeps the small lineage node labels readable.
  const context = await browser.newContext({
    viewport: { width: 1920, height: 1080 },
    deviceScaleFactor: 2,
  });
  const page = await context.newPage();
  await omLogin(page);

  const table = `${OPENMETADATA}/table/${OM_TABLE}`;
  await page.goto(`${table}/lineage`, { waitUntil: "load" });
  await page.waitForSelector("[data-testid=fit-screen]", { timeout: 30000 });
  await page.waitForTimeout(4000);
  await page.click("[data-testid=full-screen]");
  await page.click("[data-testid=toggle-mind-map]"); // hide the minimap overlay
  await page.waitForTimeout(1000);
  await page.click("[data-testid=fit-screen]"); // opens the view menu
  await page.getByText("Fit to screen", { exact: true }).click();
  await page.waitForTimeout(1500);
  const graph = await page.$("[data-testid=rf__wrapper]");
  const box = await graph.boundingBox();
  // Crop to the nodes: fit-to-screen centres a wide, shallow graph vertically.
  await page.screenshot({
    path: path.join(OUT, "openmetadata-lineage.png"),
    clip: { x: box.x, y: box.y + box.height * 0.28, width: box.width, height: box.height * 0.44 },
  });
  console.log("saved openmetadata-lineage.png");

  await context.close();
  const flat = await browser.newPage({ viewport: { width: 1920, height: 1080 } });
  await omLogin(flat);
  await shot(flat, `${table}/schema`, "openmetadata-table.png", "th");
  await shot(flat, `${OPENMETADATA}/glossary/WebAnalytics`, "openmetadata-glossary.png", "th");
  await shot(flat, `${OPENMETADATA}/domain`, "openmetadata-domains.png", "th");
}

(async () => {
  const browser = await chromium.launch({
    executablePath: process.env.CHROME_PATH || undefined,
  });
  if (SECTIONS.has("grafana")) {
    const auth = Buffer.from(
      `${process.env.GRAFANA_USER || "admin"}:${process.env.GRAFANA_PASSWORD || "local-only-change-me"}`,
    ).toString("base64");
    // Grafana only renders panels inside the viewport, so use a tall one and
    // crop to the panel grid afterwards.
    const grafana = await browser.newPage({ viewport: { width: 1600, height: 3200 } });
    await grafana.setExtraHTTPHeaders({ Authorization: `Basic ${auth}` });
    for (const [uid, file] of DASHBOARDS) {
      // Each dashboard keeps its own default time range (history for business,
      // recent for platform), so no time parameters are passed.
      await grafana.goto(`${GRAFANA}/d/${uid}?kiosk`, { waitUntil: "load" });
      await grafana.waitForSelector(".react-grid-layout", { timeout: 30000 });
      await grafana.waitForTimeout(8000);
      const bottom = await grafana.evaluate(() =>
        Math.max(...[...document.querySelectorAll(".react-grid-item")].map((e) => e.getBoundingClientRect().bottom)),
      );
      await grafana.screenshot({
        path: path.join(OUT, `grafana-${file}.png`),
        clip: { x: 0, y: 0, width: 1600, height: Math.ceil(bottom + 16) },
      });
      console.log("saved", `grafana-${file}.png`);
    }
  }

  if (SECTIONS.has("prometheus")) {
    const prom = await browser.newPage({ viewport: { width: 1600, height: 900 } });
    await shot(prom, `${PROMETHEUS}/targets`, "prometheus-targets.png");
    await shot(prom, `${PROMETHEUS}/alerts`, "prometheus-alerts.png");
  }

  if (!SECTIONS.has("airflow")) {
    // not requested
  } else if (process.env.AIRFLOW_USER && process.env.AIRFLOW_PASSWORD) {
    // 2x so the small node labels in graph views stay readable after cropping.
    const context = await browser.newContext({ viewport: { width: 1600, height: 1000 }, deviceScaleFactor: 2 });
    const airflow = await context.newPage();
    await airflow.goto(`${AIRFLOW}/login/`);
    await airflow.fill("#username", process.env.AIRFLOW_USER);
    await airflow.fill("#password", process.env.AIRFLOW_PASSWORD);
    await airflow.click("input[type=submit]");
    await airflow.waitForURL((u) => !u.pathname.startsWith("/login"));
    await shot(airflow, `${AIRFLOW}/home`, "airflow-dags.png", "table");

    const graph = async (url, file) => {
      await airflow.goto(url, { waitUntil: "load" });
      await airflow.waitForSelector(".react-flow__node", { timeout: 30000 });
      await airflow.waitForTimeout(3000);
      await airflow.locator(".react-flow").first().screenshot({ path: path.join(OUT, file) });
      console.log("saved", file);
    };
    await graph(`${AIRFLOW}/dags/web_analytics_transform/grid?tab=graph`, "airflow-transform.png");
    await graph(`${AIRFLOW}/dags/web_analytics_data_quality/grid?tab=graph`, "airflow-data-quality.png");
    await context.close();
  } else {
    console.log("skip airflow-*.png (set AIRFLOW_USER and AIRFLOW_PASSWORD)");
  }

  if (!SECTIONS.has("openmetadata")) {
    // not requested
  } else if (process.env.OPENMETADATA_USER && process.env.OPENMETADATA_PASSWORD) {
    await openmetadata(browser);
  } else {
    console.log("skip openmetadata-*.png (set OPENMETADATA_USER and OPENMETADATA_PASSWORD)");
  }
  await browser.close();
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
