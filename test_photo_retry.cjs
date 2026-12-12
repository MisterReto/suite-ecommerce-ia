/* Run after the standalone build for https://localhost:24443 with public and
 * .next/static copied into standalone. All writes go through Next to a local double. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const https = require("node:https");
const { spawn, execFileSync } = require("node:child_process");
const { setTimeout: sleep } = require("node:timers/promises");
const { chromium } = require(process.env.CODEX_PRIMARY_RUNTIME_NODE_MODULES
  ? path.join(process.env.CODEX_PRIMARY_RUNTIME_NODE_MODULES, "playwright") : "playwright");
const origin = "http://127.0.0.1:23005";
const upstream = "https://localhost:24443";
let photo;
const retrySeconds = 2;
const product = { id: "test", sku: "QA", name: "Foto QA", tags: [], attributes: {}, status: "pending", stock: 2 };
const reference = "/api/platform/products/test/reference";
const barcode = "/api/platform/barcode";
const uploads = [], steps = [], errors = [];
let busy = 0, failure, draft;

async function mock(req, res) {
  const p = new URL(req.url, upstream).pathname;
  const json = (data, status = 200, headers = {}) => {
    res.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store", ...headers });
    res.end(JSON.stringify(data));
  };
  if (p === "/service-health") return json({ ok: true, backend: "fastapi" });
  if (p === "/api/session") return json({ authenticated: true, email: "qa@example.test", folder: "QA", draft });
  if (p === "/api/platform/status") return json({ ready: true, configured: true, role: "admin" });
  if (p === "/api/platform/dashboard") return json({ stats: {}, activity: [] });
  if (p === "/api/platform/products") return json({ items: [product], total: 1 });
  if (p === "/api/platform/products/test") return json({ product, images: [], jobs: [], variants: [], movements: [] });
  if (p === "/api/catalog-taxonomy") return json({ categories: [], tags: [], subcategories: {} });
  if (p.startsWith("/api/files/")) {
    res.writeHead(200, { "Content-Type": "image/jpeg" });
    return res.end(photo);
  }
  if (req.method !== "POST") return json({ items: [] });
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  const body = Buffer.concat(chunks);
  assert.equal(req.headers.origin, origin);
  assert.match(req.headers.cookie, /session_id=qa/);
  if (p === "/api/uploads") {
    const file = await new Response(body, { headers: { "Content-Type": req.headers["content-type"] } }).formData();
    const image = file.get("image");
    assert.deepEqual(Buffer.from(await image.arrayBuffer()), photo);
    uploads.push({ name: image.name, time: Date.now() });
    if (failure === "stall") return;
    if (failure === "timeout") return json({ error: "Tiempo agotado" }, 504);
    if (failure === "rate") return json({ error: "Límite general" }, 429, { "Retry-After": "1" });
    if (busy > 0) {
      busy--;
      return json({ code: "upload_busy", error: "Ocupado" }, 429, { "Retry-After": String(retrySeconds) });
    }
    return json({ id: image.name, width: 80, height: 80 });
  }
  const input = JSON.parse(body);
  steps.push({ p, input });
  if (failure === "write") return json({ code: "upload_busy", error: "Error posterior" }, 429, { "Retry-After": "1" });
  if (p === "/api/capture") {
    draft = { ...input, product: { tags: "", uncertain_fields: [], attributes: {} }, images: {} };
    return json({ draft });
  }
  if (p === barcode) return json({ codes: ["0123456789012"] });
  assert.equal(p, reference);
  return json({ ok: true });
}

(async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "photo-retry-"));
  const key = path.join(dir, "key.pem"), cert = path.join(dir, "cert.pem");
  execFileSync("openssl", ["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key,
    "-out", cert, "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"], { stdio: "ignore" });
  const backend = https.createServer({ key: fs.readFileSync(key), cert: fs.readFileSync(cert) },
    (req, res) => mock(req, res).catch(e => { errors.push(e); res.writeHead(500); res.end(); }));
  let server, browser, page;
  try {
    const routes = require("./frontend/.next/routes-manifest.json").rewrites.beforeFiles;
    assert.ok(routes.some(r => r.destination === upstream + "/api/:path*"), "Build with local API only");
    await new Promise(resolve => backend.listen(24443, "127.0.0.1", resolve));
    server = spawn(process.execPath, ["frontend/.next/standalone/server.js"], {
      cwd: __dirname, stdio: "inherit", env: { ...process.env, PORT: "23005", HOSTNAME: "127.0.0.1", NODE_EXTRA_CA_CERTS: cert },
    });
    for (let i = 0; i < 60; ++i) {
      try { if ((await fetch(origin + "/service-health")).ok) break; } catch {}
      await sleep(100);
    }
    browser = await chromium.launch({ executablePath: process.env.TEST_CHROMIUM_PATH });
    const context = await browser.newContext({ viewport: { width: 390, height: 844 }, serviceWorkers: "block" });
    await context.addCookies([{ name: "session_id", value: "qa", url: origin }]);
    page = await context.newPage();
    page.setDefaultTimeout(12000);
    photo = process.env.TEST_PHOTO_JPEG ? fs.readFileSync(process.env.TEST_PHOTO_JPEG) :
      Buffer.from(await page.evaluate(() => {
        const canvas = document.createElement("canvas");
        canvas.width = 1600;
        canvas.height = 1200;
        const ctx = canvas.getContext("2d");
        ctx.fillStyle = "orange";
        ctx.fillRect(60, 50, 830, 900);
        return canvas.toDataURL("image/jpeg").split(",")[1];
      }), "base64");
    page.on("pageerror", e => errors.push(e));
    const select = (locator, name) => locator.setInputFiles({ name, mimeType: "image/jpeg", buffer: photo });
    const retry = page.getByRole("button", { name: "Reintentar subida" });
    async function check(locator, name, p, input, rejections = 1) {
      busy = rejections;
      const start = uploads.length, before = steps.length;
      await select(locator, name);
      for (let i = 0; i < rejections; ++i) {
        const waiting = page.getByRole("button", { name: "Espera para reintentar" });
        await waiting.waitFor();
        assert.ok(await waiting.isDisabled());
        assert.equal(await locator.evaluate(el => el.files.length), 0);
        await retry.waitFor();
        await sleep(100);
        assert.equal(uploads.length, start + i + 1);
        assert.equal(steps.length, before);
        const response = page.waitForResponse(r => r.url() === origin + (i + 1 === rejections ? p : "/api/uploads"));
        if (rejections > 1) await retry.evaluate(button => { button.click(); button.click(); });
        else await retry.click();
        await response;
        assert.ok(uploads.at(-1).time - uploads.at(-2).time >= retrySeconds * 1000);
      }
      await page.locator(".photo-retry").waitFor({ state: "hidden" });
      await sleep(250);
      assert.deepEqual(uploads.slice(start).map(u => u.name), Array(rejections + 1).fill(name));
      assert.deepEqual(steps.slice(before), [{ p, input }]);
      console.log(name, "one selection, retries", rejections, "one", p);
    }

    await page.goto(origin + "/#generate/capture");
    const front = page.getByLabel("Subir foto frente", { exact: true });
    await front.waitFor({ state: "attached" });
    await page.waitForFunction(() => !document.querySelector('[aria-label="Subir foto frente"]')?.disabled);
    await check(front, "front.jpg", "/api/capture", { front_id: "front.jpg", back_id: null, context: "" }, 2);
    await check(page.getByLabel("Tomar foto reverso"), "back.jpg", "/api/capture",
      { front_id: "front.jpg", back_id: "back.jpg", context: "" });
    await page.goto(origin + "/#products/catalog");
    await page.getByRole("button", { name: "Abrir producto Foto QA" }).click();
    const inputs = page.locator('input[hidden][type=file][capture=environment]');
    await check(inputs.nth(1), "reference.jpg", reference, { upload_id: "reference.jpg" });
    busy = 1;
    await select(inputs.nth(1), "abandoned.jpg");
    await page.getByRole("button", { name: "Descartar foto" }).waitFor();
    await page.getByRole("button", { name: "Volver al catálogo" }).click();
    await page.getByRole("button", { name: "Abrir producto Foto QA" }).click();
    await page.getByRole("button", { name: "Agregar foto original" }).waitFor();
    assert.equal(await page.locator(".photo-retry").count(), 0);
    await page.getByRole("button", { name: "Volver al catálogo" }).click();
    await check(inputs.first(), "code.jpg", barcode, { upload_id: "code.jpg" });
    assert.equal(await page.getByLabel("Buscar productos").inputValue(), "0123456789012");

    for (const [mode, message] of [["timeout", "Tiempo agotado"], ["rate", "Límite general"], ["write", "Error posterior"]]) {
      failure = mode;
      const start = uploads.length, before = steps.length;
      await select(inputs.first(), mode + ".jpg");
      await page.getByText(message, { exact: true }).waitFor();
      await sleep(1100);
      assert.equal(await page.locator(".photo-retry").count(), 0);
      assert.equal(uploads.length, start + 1);
      assert.equal(steps.length, before + Number(mode === "write"));
    }
    // Let the browser's actual AbortController fire without waiting 90 seconds.
    failure = "stall";
    const start = uploads.length, before = steps.length;
    await page.clock.install();
    await select(inputs.first(), "stalled.jpg");
    for (let n = 0; n < 100 && uploads.length === start; n++) await sleep(20);
    assert.equal(uploads.length, start + 1);
    await page.clock.fastForward(91_000);
    await page.getByText(/La conexión tardó demasiado/).waitFor();
    await page.clock.fastForward(5000);
    assert.equal(uploads.length, start + 1);
    assert.equal(steps.length, before);
    assert.equal(await page.locator(".photo-retry").count(), 0);
    assert.deepEqual(errors, []);
    console.log("Timeout, general 429 and downstream failure did not replay.");
  } catch (error) {
    console.error(errors, await page?.locator("body").innerText().catch(() => ""));
    throw error;
  } finally {
    await browser?.close();
    server?.kill();
    backend.closeAllConnections();
    backend.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
