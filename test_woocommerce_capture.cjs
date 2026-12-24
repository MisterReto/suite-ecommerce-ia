// Run after the default frontend build. Chromium receives only local files and mocked responses.
const assert = require("node:assert/strict");
const path = require("node:path");
const { chromium } = require(process.env.CODEX_PRIMARY_RUNTIME_NODE_MODULES
  ? path.join(process.env.CODEX_PRIMARY_RUNTIME_NODE_MODULES, "playwright") : "playwright");
const root = path.resolve(__dirname, "frontend/out");
const origin = "http://127.0.0.1:23019";
async function exercise(browser, width, scenario) {
  const context = await browser.newContext({viewport: {width, height: 844}, hasTouch: width < 600,
    isMobile: width < 600, serviceWorkers: "block"});
  const page = await context.newPage();
  page.setDefaultTimeout(9000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  const draft = {revision: "r1", front_id: "ref", context: "",
    product: {sku: "000123", name: "Ramen de chile", brand: "Yum", size: "50 g", kind: "Simple",
      price: 38.5, category: "Sopa", subcategory: "", barcode: "000123", description: "Ramen",
      short_description: "Sopa", tags: "", parent_sku: "", parent_name: "", parent_mode: "Crear nuevo padre",
      attribute: "Sabor", attribute_value: "Chile", attributes: {}, uncertain_fields: []},
    images: {"1_hd": {id: "photo", approved: scenario !== "invalid", message: "", history: []}}};
  let saves = 0, retries = 0, polls = 0, reviews = 0;
  const url = "https://elrincondeasia.com/product/ramen/";
  await page.route("**/*", async route => {
    const req = route.request(), u = new URL(req.url()), p = u.pathname;
    if (u.origin !== origin) return route.abort();
    const body = () => req.postDataJSON();
    let json = {items: []};
    if (p === "/service-health") json = {ok: true, backend: "fastapi"};
    else if (!p.startsWith("/api/")) return route.fulfill({path: path.join(root, p === "/" ? "index.html" : p)});
    else if (p === "/api/session") json = {authenticated: true, email: "admin@example.test",
      gemini_configured: true, folder: "Tienda", draft};
    else if (p === "/api/platform/status") json = {ready: true, configured: true, worker_ready: true,
      role: scenario === "editor" ? "editor" : "admin"};
    else if (p === "/api/platform/dashboard") json = {stats: {}, activity: []};
    else if (p.includes("taxonomy")) json = {categories: [], subcategories: {}, brands: [], tags: []};
    else if (p.startsWith("/api/files/")) return route.fulfill({path: path.join(root, "logo.png")});
    else if (p === "/api/draft") json = {draft};
    else if (p === "/api/woocommerce/capture/preview") {
      assert.equal(body().sku, "000123");
      reviews++;
      json = {token: "x".repeat(64), name: draft.product.name, price: "38.50", sku: "000123",
        stock: 0, store: "https://elrincondeasia.com", status: saves ? "draft" : scenario === "existing" ? "publish" : "new"};
    } else if (p === "/api/save") {
      assert.equal(body().woo_token, "x".repeat(64));
      saves++;
      json = {job: {id: "save", status: "queued", label: "Guardando en Drive", progress: 0}};
    } else if (p === "/api/jobs/save") {
      draft.saved = "Guardado"; draft.woo = {job_id: "first"};
      json = {draft, job: {id: "save", status: "completed", label: "Guardando en Drive", progress: 100}};
    } else if (p === "/api/woocommerce/capture/retry") {
      retries++;
      assert.equal(body().confirm, true);
      draft.woo = {job_id: "second"};
      json = {job: {id: "second", status: "queued"}};
    } else if (p.startsWith("/api/woocommerce/jobs/")) {
      const id = p.split("/").pop();
      json = {job: {id, ...(polls++ === 0 ? {status: "processing"} :
        scenario === "retry" && !retries ? {status: "failed", message: "Tiempo agotado"} :
          {status: "completed", product_url: url})}};
    } else if (req.method() !== "GET") errors.push(p);
    return route.fulfill({json});
  });
  try {
    await page.goto(origin + "/#products/capture");
    const card = page.locator(".save-bar");
    const button = name => card.getByRole("button", {name, exact: true});
    const drive = button("Guardar producto en Drive"), woo = button("Guardar y publicar en WooCommerce");
    await drive.waitFor();
    if (scenario === "editor") { assert.equal(await woo.count(), 0); return; }
    await woo.waitFor();
    if (scenario === "invalid") { assert(await woo.isDisabled() && await drive.isDisabled()); return; }
    const a = await drive.boundingBox(), b = await woo.boundingBox();
    assert(a.width === b.width && b.y >= a.y + a.height && b.height >= 44);
    assert(await woo.locator("img").evaluate(i => i.complete && i.naturalWidth > 0));
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    if (process.env.WOO_SCREENSHOTS) await card.screenshot({path: process.env.WOO_SCREENSHOTS + "/card-" + width + ".png"});
    await woo.click();
    const dialog = page.getByRole("dialog");
    await dialog.waitFor();
    const text = await dialog.innerText();
    for (const expected of ["Ramen de chile", "000123", "$38.50 MXN", "https://elrincondeasia.com",
        scenario === "existing" ? "Publicado" : "Nuevo"]) assert(text.includes(expected), text);
    assert(await dialog.evaluate(e => e.scrollWidth <= e.clientWidth));
    await button("Cancelar").click();
    assert.equal(saves, 0);
    await woo.click();
    await dialog.getByRole("button", {name: scenario === "existing" ? "Actualizar publicación" : "Crear y publicar"})
      .evaluate(el => {el.click(); el.click();});
    await card.getByText("Guardando en Drive").waitFor();
    await card.getByText("Publicando en WooCommerce").waitFor();
    assert.equal(await card.getByRole("link").count(), 0);
    if (scenario === "retry") {
      await button("Reintentar publicación").click();
      await dialog.getByText("Borrador").waitFor();
      await button("Actualizar y publicar").click();
    }
    const link = card.getByRole("link", {name: /Producto publicado/});
    await link.waitFor();
    assert.equal(await link.getAttribute("href"), url);
    assert.equal(saves, 1);
    assert.equal(retries, Number(scenario === "retry"));
    assert.equal(reviews, 2 + retries);
    assert.deepEqual(errors, []);
    console.log(width, scenario, "passed");
  } catch (error) {
    console.error(width, errors, (await page.locator("body").innerText()).slice(-650));
    throw error;
  } finally { await context.close(); }
}
(async () => {
  const browser = await chromium.launch({executablePath: process.env.TEST_CHROMIUM_PATH, args: ["--no-sandbox"]});
  try {
    await Promise.all([[360, "retry"], [390, "new"], [1366, "existing"], [430, "invalid"], [1280, "editor"]]
      .map(([w, scenario]) => exercise(browser, w, scenario)));
  } finally { await browser.close(); }
})().catch(e => {console.error(e); process.exitCode = 1;});
