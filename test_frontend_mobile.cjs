/* Browser smoke test with synthetic API data; never calls a live integration.
 * Requires Playwright (or CODEX_PRIMARY_RUNTIME_NODE_MODULES) and a Next build.
 */
const assert = require("node:assert/strict");
const path = require("node:path");
const fs = require("node:fs");
const { spawn } = require("node:child_process");
const { chromium } = require(process.env.CODEX_PRIMARY_RUNTIME_NODE_MODULES
  ? path.join(process.env.CODEX_PRIMARY_RUNTIME_NODE_MODULES, "playwright") : "playwright");

const product = { id: "test-product", sku: "TEST-INTEGRATION-MOBILE", barcode: "1234567890123",
  name: "Producto de prueba móvil", brand: "Glico", category: "Dulces", subcategory: "Chocolate",
  short_description: "Referencia de prueba", long_description: "Ficha sintética de pruebas",
  tags: [], attributes: {Tamaño:"85 g",Sabor:"Chocolate"}, product_type: "simple", parent_id: null, price: 35, cost: 20,
  stock: 10, status: "pending", version: 1 };
const asset = { id: "test-asset", image_id: "test-image", product_id: product.id, job_id: "test-job",
  provider: "gemini", model: "gemini-3.1-flash-image", sku: product.sku, product_name: product.name,
  slot: "1_hd", estimated_correction_usd: .067, status: "completed", history: [], metadata_json: {} };

(async () => {
  const server = spawn(process.execPath, [".next/standalone/server.js"], {
    cwd: path.join(__dirname, "frontend"), env: { ...process.env, PORT: "23002", HOSTNAME: "127.0.0.1" },
    stdio: ["ignore", "pipe", "pipe"],
  });
  let diagnostics = "";
  server.stderr.on("data", chunk => { diagnostics = (diagnostics + chunk).slice(-3000); });
  let browser, releaseWave;
  try {
    for (let attempt = 0; attempt < 100; attempt++) {
      try { if ((await fetch("http://127.0.0.1:23002/")).ok) break; } catch {}
      if (server.exitCode !== null) throw new Error(diagnostics);
      await new Promise(resolve => setTimeout(resolve, 100));
    }
    browser = await chromium.launch({ headless: true,
      ...(process.env.TEST_CHROMIUM_PATH ? { executablePath: process.env.TEST_CHROMIUM_PATH } : {}),
      args: ["--no-sandbox", "--disable-dev-shm-usage"] });
    const context = await browser.newContext({ viewport: { width: 390, height: 844 }, serviceWorkers: "block" });
    const page = await context.newPage();
    await page.addInitScript(() => {
      // Match older Safari: AbortController exists, but AbortSignal.any does not.
      Object.defineProperty(AbortSignal, "any", { value: undefined, configurable: true, writable: true });
      const originalFetch = window.fetch.bind(window);
      window.fetch = (input, options) => {
        const url = new URL(typeof input === "string" ? input : input.url, location.href);
        if (url.pathname === "/api/platform/products" && url.searchParams.get("q") === "old") {
          options?.signal?.addEventListener("abort", () => { window.catalogOldRequestAborted = true; }, { once: true });
        }
        return originalFetch(input, options);
      };
    });
    const errors = []; page.on("pageerror", error => errors.push(error.message));
    const requests = [];
    const controls = [];
    const nativeWrites = [];
    const productEdits = [], wcReviews = [], draftRequests = [];
    const draftSku = "QA-SEC-BROWSER";
    const draftPreview = {id:"draft-review",status:"completed",mode:"preview",store:"https://example.test",
      draft_sku:draftSku,sync_images:true,counts:{image_product:1},rows:[{sku:draftSku,key:"draft-row",
        category:"image_product",image_state:"update",remote:18,remote_status:"draft"}]};
    const draftResult = {...draftPreview,id:"draft-result",mode:"apply",counts:{images_updated:1},
      rows:[{sku:draftSku,category:"image_product",remote:18,outcome:"images_updated"}]};
    let remaining = 2, batchSteps = 0;
    let catalogRemoved = false, retainMedia = false, flakyCatalog = true;
    let releaseOldSearch;
    const catalogReads = [], importWrites = [], catalogPhotos = [];
    let jobList = ["studio_generation", "generation", "enrichment"].map((kind, index) => ({
      id: "queued-"+index, kind, actor: "test@example.test", product_id: null,
      status: "queued", progress: 0, message: "En cola", created_at: "2026-10-10T05:57:00Z", payload: {},
    }));
    await page.route("**/service-health", route => route.fulfill({ json: { ok: true, backend: "fastapi" } }));
    await page.route("**/api/**", async route => {
      const request = route.request(); const pathname = new URL(request.url()).pathname;
      const reconciliation = "/api/woocommerce/reconciliation";
      if (pathname === reconciliation) {
        assert.equal(request.method(),"GET");
        return route.fulfill({json:{job:null,last_sync:null}});
      }
      if (pathname === reconciliation+"/draft-images" || pathname === reconciliation+"/draft-review/apply") {
        assert.equal(request.method(),"POST");
        draftRequests.push(request.postDataJSON());
        return route.fulfill({json:pathname.endsWith("/apply") ? draftResult : draftPreview});
      }
      if (pathname === reconciliation+"/draft-review" || pathname === reconciliation+"/draft-result") {
        return route.fulfill({json:pathname.endsWith("/draft-result") ? draftResult : draftPreview});
      }
      if (pathname.startsWith('/api/woocommerce/')) {
        const row = {kind:'variant',sku:'041789002960',name:'Maruchan Camarón, Limón y Habanero',
          brand:'Maruchan',category:'Ramen',price:'12',parent_sku:'041789xxxxxx',variants:0};
        if (pathname.endsWith('/connection')) return route.fulfill({json:{configured:true,images_configured:true,missing:[],media_missing:[],store:'https://example.test'}});
        if (pathname.endsWith('/catalog')) return route.fulfill({json:{rows:[row],total:1,brands:['Maruchan'],categories:['Ramen']}});
        if (pathname.endsWith('/preview')) {
          const body = request.postDataJSON(); wcReviews.push(body);
          return route.fulfill({json:{preview:{...row,parent_name:'Maruchan',items:[{...row,stock:'0',tags:'',
            attribute:['Sabor','Camarón, Limón y Habanero'],images:[{id:'final',name:'041789002960_1_hd.jpg'}]}],
            warnings:body.options.allow_published_family?[]:['La familia ya está publicada. Autoriza añadir variantes a familias publicadas para continuar.']},
            preview_token:'a'.repeat(64),store:'https://example.test'}});
        }
        assert.equal(request.method(),'GET','Review must not create WooCommerce jobs');
        return route.fulfill({json:{jobs:[]}});
      }
      if (pathname === '/api/platform/products/'+product.id && request.method()==='PUT') {
        const body = request.postDataJSON(); productEdits.push(body); Object.assign(product,body);
        return route.fulfill({json:{product,drive_saved:true}});
      }
      if (pathname.startsWith("/api/tools/")) {
        const operation = pathname.slice("/api/tools/".length);
        if (request.method() === "POST") nativeWrites.push({operation,body:request.postDataJSON()});
        if (operation === "inventory") return route.fulfill({json:{total:2,pending:1,
          movement_types:["Entrada","Ajuste"],summary:{products:1,units:10,retail_value:350,low_stock:0,out_of_stock:0},
          rows:[{sku:product.sku,nombre_producto:product.name,Marca:product.brand,categorias:"Dulces",Existencias:10,precio:35,counted:false,variable_parent:false},
            {sku:"123456xxxxxxx",nombre_producto:"Portada de prueba",Existencias:0,precio:0,counted:false,variable_parent:true}]}});
        if (operation === "history") return route.fulfill({json:{rows:nativeWrites.some(w=>w.operation==="movement") ? [
          {timestamp:"10:00",tipo:"Entrada",cantidad:2,stock_anterior:10,stock_nuevo:12,motivo:"Prueba de movimiento",referencia:"QA-MOV"}
        ] : []}});
        if (operation === "sync") return route.fulfill({json:{ok:true,
          message:"Se sincronizó 1 producto con el catálogo de la app. 1 producto no se pudo sincronizar. Revisa las advertencias por producto.",
          result:{updated:1,failed:1,product_ids:[product.id],warnings:[
            {sku:"123456xxxxxxx",name:"Portada de prueba",message:"Corrige estos campos: nombre (1–180 caracteres)."},
            {sku:product.sku,name:product.name,image:"imagen_"+"larga".repeat(40)+".jpg",message:"Hay varias imágenes con este nombre en imagenes_generadas. Se omitió esta imagen."}
          ]}}});
        if (operation === "media-preview") return route.fulfill({json:{summary:{ready:1},
          wordpress_configured:true,wordpress_write:true,woocommerce_write:true,
          rows:[{sku:product.sku,name:product.name,ready:true,wc_id:10,images:[{requested_filename:product.sku+"_1_hd.jpg",resolved_filename:product.sku+"_1_hd.jpg",resolution:"exact"}]}]}});
        if (operation === "batch-create") return route.fulfill({json:{batch_id:"test-native-batch"}});
        if (operation === "batch-status") return route.fulfill({json:{batch_id:"test-native-batch",processing:false,
          summary:{total:2,success:2-remaining,error:0,pending:remaining,running:0},rows:[]}});
        if (operation === "batch-step") {
          batchSteps++;
          await new Promise(resolve => { releaseWave = resolve; });
          remaining--;
          return route.fulfill({json:{done:false}});
        }
        return route.fulfill({json:{ok:true,message:"Guardado en prueba"}});
      }
      if (pathname === "/api/platform/products/"+product.id && request.method() === "DELETE") {
        controls.push({method:request.method(),path:pathname,body:request.postDataJSON()});
        catalogRemoved = true;
        return route.fulfill({json:{ok:true,product_id:product.id,drive:{sheet:{deleted:true},
          trashed_image_ids:retainMedia?[]:["test-image"],retained_image_ids:retainMedia?["protected-image"]:[],backup_id:"test-backup"}}});
      }
      if (pathname.endsWith("/cancel") && request.method() === "POST") {
        const body = request.postDataJSON();
        controls.push({method:request.method(),path:pathname,body});
        const ids = body.job_ids || [pathname.split("/").at(-2)];
        jobList = jobList.map(job => ids.includes(job.id) ? {...job,status:"cancelled",message:"Detenido"} : job);
        return route.fulfill({json:body.job_ids ? {jobs:jobList.filter(job => ids.includes(job.id))} : {job:jobList.find(job => job.id === ids[0])}});
      }
      if (pathname.endsWith("/regenerate")) {
        requests.push(request.postDataJSON());
        if (requests.length === 1) return route.abort("failed"); // response lost after acceptance
        return route.fulfill({ json: { job: { id: "accepted-once", status: "queued" } } });
      }
      if (pathname === "/api/platform/import/sheets") return route.fulfill({json:{preview_id:"import-test",rows:1,sample:[{sku:"QA-IMPORT",name:"Importación de prueba"}],errors:[],note:"Vista previa sin cambios"}});
      if (pathname === "/api/platform/import/commit") {
        importWrites.push(request.postDataJSON());
        if (importWrites.length === 1) return route.abort("failed");
        return route.fulfill({status:202,json:{ok:true}});
      }
      if (pathname === "/api/platform/export") return route.fulfill({
        headers:{"Content-Type":"text/csv","Content-Disposition":'attachment; filename="qa-catalogo.csv"'},
        body:"sku,name\nQA-IMPORT,Importación de prueba\n"
      });
      let json = { items: [] };
      if (pathname === "/api/catalog-taxonomy") json = {source:"drive",categories:["Dulces","Hogar"],
        subcategories:{Dulces:["Chocolate"],Hogar:["Vajilla"]},tags:["Japón"]};
      if (pathname === "/api/session") json = { authenticated: true, email: "test@example.test", gemini_configured: true,
        folder: "TEST-INTEGRATION", image_model: asset.model, estimated_image_usd: .067 };
      else if (pathname.endsWith("/status")) json = { ready: true, configured: true, worker_ready: false, worker_can_queue: true, role: "admin", message: "Prueba" };
      else if (pathname.endsWith("/dashboard")) json = { stats: { low_stock: 1, out_of_stock: 0, sync_errors: 0, pending_jobs: 0, pending_products: 1 }, activity: [], ecommerce: null };
      else if (pathname === "/api/platform/products") {
        const search = new URL(request.url()).searchParams;
        assert.equal(search.get("limit"), "24");
        const query = search.get("q");
        catalogReads.push(query);
        if (query === "old") {
          await new Promise(resolve => { releaseOldSearch = resolve; });
          return route.fulfill({json:{items:[{...product,name:"Resultado obsoleto"}],total:1}}).catch(()=>{});
        }
        if (query === "flaky" && flakyCatalog) {
          flakyCatalog = false;
          return route.fulfill({status:503,json:{detail:"Servidor iniciándose"}});
        }
        const items = query === "photos"
          ? Array.from({length:24},(_,index)=>({...product,id:`photo-card-${index}`,name:`Tarjeta ${index}`,image_id:`catalog-photo-${index}`}))
          : catalogRemoved || query === "no-match" ? [] : [product];
        json = {items,total:items.length};
      }
      else if (pathname === "/api/platform/products/" + product.id) json = { product, images: [], assets: [asset], jobs: [], variants: [], movements: [], sync_events: [] };
      else if (pathname.endsWith("/assets")) json = { items: [asset] };
      else if (pathname === "/api/platform/jobs") json = {items:jobList};
      else if (pathname.includes("/images/")) {
        if (pathname.includes("catalog-photo-")) catalogPhotos.push(pathname);
        return route.fulfill({ contentType: "image/png", body: fs.readFileSync(path.join(__dirname, "frontend/public/logo.png")) });
      }
      else if (pathname.endsWith("/taxonomy")) json = { categories: [], brands: [] };
      return route.fulfill({ json });
    });
    await page.goto("http://127.0.0.1:23002/", { waitUntil: "networkidle" });
    assert.equal(await page.evaluate(() => typeof AbortSignal.any), "undefined");
    const nav = page.getByRole("navigation", { name: "Navegación principal" });
    assert.equal(await nav.getByRole("link").count(), 5);
    for (const width of [360, 390, 430]) {
      await page.setViewportSize({ width, height: 844 });
      for (const name of ["Inicio", "Productos", "Generar", "Inventario", "Más"]) {
        await nav.getByRole("link", { name, exact: true }).click();
        await page.waitForTimeout(300);
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `Horizontal overflow: ${name}, ${width}px`);
      }
      const bounds = await nav.boundingBox();
      assert.ok(bounds.y > 660 && bounds.y + bounds.height <= 845, "Mobile navigation stays at the bottom");
    }
    await nav.getByRole("link", { name: "Productos", exact: true }).click();
    const search = page.getByRole("textbox",{name:"Buscar productos",exact:true});
    await search.fill("old");
    await page.waitForFunction(() => document.body.textContent.includes("Cargando productos…"));
    for (let i=0;i<100 && !releaseOldSearch;i++) await new Promise(r=>setTimeout(r,20));
    assert.ok(releaseOldSearch,"Slow request began before the new search");
    await search.fill("no-match");
    await page.getByRole("heading",{name:"No hay productos que coincidan"}).waitFor();
    assert.equal(await page.evaluate(() => window.catalogOldRequestAborted),true,"New searches must cancel the older fetch without AbortSignal.any");
    releaseOldSearch();
    assert.equal(await page.getByText("Resultado obsoleto").count(),0);
    assert.equal(catalogReads.filter(q=>q==="no-match").length,1);
    await search.fill("flaky");
    await page.getByText("No se pudo cargar el catálogo",{exact:true}).waitFor();
    await page.getByRole("button",{name:"Reintentar catálogo",exact:true}).click();
    await page.getByRole("button",{name:"Abrir producto "+product.name,exact:true}).waitFor();
    await search.fill("photos");
    await page.getByRole("img",{name:"Tarjeta 0",exact:true}).waitFor();
    const lastPhoto = page.getByRole("button",{name:"Abrir producto Tarjeta 23",exact:true});
    assert.equal(await lastPhoto.getByRole("img").count(),0,"Off-screen cards must not request Drive photos");
    assert.ok(catalogPhotos.every(url=>!url.endsWith("catalog-photo-23")));
    await lastPhoto.scrollIntoViewIfNeeded();
    await lastPhoto.getByRole("img",{name:"Tarjeta 23",exact:true}).waitFor();
    await search.scrollIntoViewIfNeeded();
    await search.fill("");
    const removeButton = page.getByRole("button", {name:"Eliminar "+product.name,exact:true});
    await removeButton.waitFor();
    assert.ok((await removeButton.boundingBox()).height >= 44, "Delete has a mobile touch target");
    await removeButton.click();
    const removeDialog = page.getByRole("dialog");
    await removeDialog.getByText(/las demás permanecerán en Drive y te avisaremos/).waitFor();
    await removeDialog.getByText(/Las imágenes compartidas y el historial se conservan/).waitFor();
    assert.equal(controls.length,0,"Opening confirmation performs no deletion");
    await removeDialog.getByRole("button", {name:"Cancelar",exact:true}).click();
    await page.getByRole("button",{name:"Abrir producto "+product.name,exact:true}).click();
    await page.getByRole("button",{name:"Actualizar solo imágenes del borrador en WooCommerce",exact:true}).click();
    const directDraft = page.getByRole("region",{name:"Galería de un borrador",exact:true});
    await directDraft.waitFor();
    assert.equal(await directDraft.getByLabel("SKU exacto del borrador",{exact:true}).inputValue(),product.sku);
    assert.equal(await directDraft.getByRole("button",{name:/Sincronizar catálogo/}).count(),0);
    assert.equal(draftRequests.length,0,"Opening the SKU shortcut creates no operation");
    await page.getByRole("link",{name:"Volver al catálogo",exact:true}).click();
    await page.getByRole("button",{name:"Abrir producto "+product.name,exact:true}).click();
    await page.getByRole("button", { name: "Editar", exact: true }).click();
    assert.ok(await page.getByRole("textbox").count() > 3, "Editable product form is available");
    const editForm = page.locator(".p-card").filter({has:page.getByRole("heading",{name:"Editar producto",exact:true})});
    await editForm.getByText(/Esta ficha tiene varios atributos antiguos/).waitFor();
    await editForm.getByLabel("Atributo de variación", {exact:true}).fill("Sabor");
    await editForm.getByLabel("Valor del atributo", {exact:true}).fill("Camarón, Limón y Habanero");
    assert.equal(await editForm.getByLabel("Valor del atributo", {exact:true}).inputValue(), "Camarón, Limón y Habanero");
    assert.equal(await editForm.getByPlaceholder('{"Tamaño":"41 g"}').count(), 0, "Attributes do not require editing JSON");
    try {
      await editForm.getByText("Opciones de Lista completa en tu Drive.",{exact:true}).waitFor();
    } catch (error) {
      console.error("Classification status: " + JSON.stringify(await page.locator(".classification-status").allTextContents()));
      fs.mkdirSync(path.join(__dirname,"test-results"),{recursive:true});
      await page.screenshot({path:path.join(__dirname,"test-results","classification-failure.png"),fullPage:true});
      throw error;
    }
    await editForm.getByLabel("Categoría",{exact:true}).selectOption("Hogar");
    assert.equal(await editForm.getByLabel("Subcategoría",{exact:true}).inputValue(),"");
    await editForm.getByLabel("Subcategoría",{exact:true}).selectOption("Vajilla");
    await editForm.getByRole("checkbox",{name:"Japón",exact:true}).check();
    assert.ok(await editForm.getByRole("checkbox",{name:"Japón",exact:true}).isChecked());
    await editForm.getByRole('button',{name:'Guardar',exact:true}).click();
    await page.getByText('Producto guardado en el catálogo maestro.',{exact:true}).waitFor();
    assert.deepEqual(productEdits[0].attributes,{Sabor:'Camarón, Limón y Habanero'});
    assert.equal(productEdits[0].sync_drive,true);
    await nav.getByRole("link", { name: "Generar", exact: true }).click();
    await page.getByRole("button", { name: "Revisar imágenes", exact: false }).click();
    await page.locator(".p-asset-card").first().click();
    await page.getByRole("button", { name: "Regenerar", exact: true }).click();
    await page.getByRole("button", { name: "Confirmar generación", exact: true }).click();
    await page.waitForTimeout(300);
    await page.getByRole("button", { name: "Confirmar generación", exact: true }).click();
    await page.waitForTimeout(300);
    assert.equal(requests.length, 2);
    assert.equal(requests[0].request_key, requests[1].request_key, "Lost-response retry reuses the same paid intent");
    await page.keyboard.press("Escape");
    await page.getByRole("button", {name:/^Trabajos/}).click();
    const stopButton = page.getByRole("button", {name:"Detener proceso",exact:true}).first();
    assert.ok((await stopButton.boundingBox()).height >= 44, "Stop has a mobile touch target");
    await stopButton.click();
    await page.getByRole("dialog").getByRole("button", {name:"Detener proceso",exact:true}).click();
    await page.getByText("Cancelado",{exact:true}).waitFor();
    assert.equal(controls.length,1);
    await page.getByRole("button", {name:"Detener todos (2)",exact:true}).click();
    await page.getByRole("dialog").getByRole("button", {name:"Detener todos",exact:true}).click();
    await page.waitForFunction(() => document.querySelectorAll(".p-badge.cancelled").length === 3);
    assert.equal(await page.getByRole("button", {name:"Detener proceso",exact:true}).count(),0);
    assert.deepEqual(controls[1].body.job_ids.sort(),["queued-1","queued-2"]);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),"Job controls fit mobile width");
    await nav.getByRole("link", {name:"Productos",exact:true}).click();
    await page.getByRole("button", {name:"Eliminar "+product.name,exact:true}).click();
    await page.getByRole("dialog").getByRole("button", {name:"Eliminar producto",exact:true}).click();
    await page.getByRole("heading", {name:"Tu catálogo empieza aquí",exact:true}).waitFor();
    assert.equal(controls[2].method,"DELETE");
    assert.deepEqual(controls[2].body,{confirm:true,version:product.version,delete_from_drive:true,retain_untrashable_images:true});
    await page.getByText("Producto eliminado de la app y Sheets. Una imagen se envió a la papelera de Drive.",{exact:true}).waitFor();
    catalogRemoved = false; retainMedia = true;
    await page.getByRole("button",{name:"Actualizar panel",exact:true}).click();
    await page.getByRole("button",{name:"Eliminar "+product.name,exact:true}).click();
    await page.getByRole("dialog").getByRole("button",{name:"Eliminar producto",exact:true}).click();
    await page.getByRole("heading",{name:"Tu catálogo empieza aquí",exact:true}).waitFor();
    await page.getByText("Producto eliminado de la app y Sheets. Se conservó una imagen en Drive porque Google no permite a tu cuenta enviarla a la papelera.",{exact:true}).waitFor();
    await page.evaluate(() => dispatchEvent(new Event("offline")));
    await page.getByText("Sin conexión", { exact: true }).waitFor();
    await page.evaluate(() => dispatchEvent(new Event("online")));
    await page.getByText("En línea", { exact: true }).waitFor();
    await page.setViewportSize({ width: 1280, height: 900 });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    const desktopNav = await nav.boundingBox();
    assert.ok(desktopNav.x < 10 && desktopNav.width < 250,"Desktop navigation uses the sidebar");
    await nav.getByRole("link",{name:"Más",exact:true}).click();
    assert.equal(await page.locator(".p-main .p-tabs").count(),0,"Section tools moved out of the content");
    assert.equal(await nav.getByRole("button",{name:"Revisar Drive y WordPress",exact:true}).count(),0);
    assert.equal(await nav.getByRole("button",{name:"Publicación masiva",exact:true}).count(),0);
    await nav.getByRole("button",{name:"Trabajos y logs",exact:true}).click();
    await page.getByRole("heading",{name:"Trabajos y logs",exact:true}).waitFor();
    fs.mkdirSync(path.join(__dirname,"test-results"),{recursive:true});
    await page.screenshot({path:path.join(__dirname,"test-results","navigation-desktop.png"),fullPage:true});
    await nav.getByRole("button",{name:"Importar / Exportar",exact:true}).click();
    await page.getByRole("button",{name:"Google Sheets existente",exact:true}).click();
    await page.getByText("Importación de prueba",{exact:true}).waitFor();
    assert.equal(importWrites.length,0,"Preview performs no import");
    const importConfirm = page.getByRole("button",{name:"Confirmar importación",exact:true});
    await importConfirm.click();
    await page.getByRole("dialog").getByRole("button",{name:"Respaldar e importar",exact:true}).click();
    await page.getByRole("dialog").getByRole("alert").filter({hasText:/conexión/i}).waitFor();
    await page.getByRole("dialog").getByRole("button",{name:"Respaldar e importar",exact:true}).click();
    await page.getByText("Importación respaldada y en cola.",{exact:true}).waitFor();
    assert.equal(importWrites.length,2);
    assert.equal(importWrites[0].request_key,importWrites[1].request_key,"Do not duplicate a submitted import on retry");
    const exportEvent = page.waitForEvent("download");
    await page.getByRole("link",{name:"Descargar CSV",exact:true}).click();
    assert.equal((await exportEvent).suggestedFilename(),"qa-catalogo.csv");
    await page.setViewportSize({width:390,height:844});
    await nav.getByRole("link",{name:"Inventario",exact:true}).click();
    await nav.getByRole("button",{name:"Conteo y movimientos",exact:true}).click();
    await page.getByRole("heading",{name:"Conteo y movimientos de Drive",exact:true}).waitFor();
    const movement = page.locator(".p-card").filter({has:page.getByRole("heading",{name:"Registrar movimiento",exact:true})});
    await movement.getByLabel("SKU",{exact:true}).fill(product.sku);
    await movement.getByLabel("Cantidad",{exact:true}).fill("2");
    await movement.getByLabel("Motivo",{exact:true}).fill("Prueba de movimiento");
    await movement.getByLabel("Referencia",{exact:true}).fill("QA-MOV");
    await movement.getByRole("button",{name:"Guardar movimiento en Drive",exact:true}).click();
    assert.ok(!nativeWrites.some(w=>w.operation==="movement"));
    await page.getByRole("dialog").getByRole("button",{name:"Guardar movimiento",exact:true}).click();
    await movement.getByRole("cell",{name:"QA-MOV",exact:true}).waitFor();
    assert.deepEqual(nativeWrites.find(w=>w.operation==="movement").body,{confirm:true,sku:product.sku,movement_type:"Entrada",quantity:2,reason:"Prueba de movimiento",reference:"QA-MOV"});
    const toolBounds = await nav.getByRole("button",{name:"Conteo y movimientos",exact:true}).boundingBox();
    assert.ok(toolBounds.y > 650 && toolBounds.height >= 44,"Tools have bottom mobile touch targets");
    await page.getByRole("button",{name:"Cargar inventario de Drive",exact:true}).click();
    const parentCount = page.getByRole("checkbox",{name:"Seleccionar conteo 123456xxxxxxx",exact:true});
    await parentCount.waitFor(); assert.ok(await parentCount.isDisabled(),"Parent has no physical stock");
    await page.getByRole("checkbox",{name:"Seleccionar conteo "+product.sku,exact:true}).check();
    await page.getByLabel("Conteo físico de "+product.sku,{exact:true}).fill("7");
    await page.getByRole("button",{name:"Guardar conteos seleccionados (1)",exact:true}).click();
    assert.equal(nativeWrites.filter(w=>w.operation==="counts").length,0,"Count confirmation opens without writing");
    await page.getByRole("dialog").getByRole("button",{name:"Guardar conteos",exact:true}).click();
    await page.getByText("Guardado en prueba",{exact:true}).waitFor();
    assert.deepEqual(nativeWrites.find(w=>w.operation==="counts"),{operation:"counts",body:{confirm:true,counts:[{sku:product.sku,stock:7}]}});
    await page.getByRole("button",{name:"Sincronizar catálogo de la app (2)",exact:true}).click();
    assert.equal(nativeWrites.filter(w=>w.operation==="sync").length,0,"Catalog sync opens confirmation before writing");
    await page.getByRole("dialog").getByRole("button",{name:"Sincronizar catálogo",exact:true}).click();
    await page.getByText(/Se sincronizó 1 producto/).waitFor();
    assert.equal(nativeWrites.find(w=>w.operation==="sync").operation,"sync");
    assert.deepEqual(nativeWrites.find(w=>w.operation==="sync").body,{confirm:true,skus:[product.sku,"123456xxxxxxx"]});
    const warnings = page.getByRole("status",{name:"Advertencias de sincronización"});
    await warnings.waitFor();
    assert.equal(await warnings.getByRole("listitem").count(),2);
    await warnings.getByText(/Corrige estos campos: nombre/).waitFor();
    await warnings.getByText(/Hay varias imágenes/).waitFor();
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),"Native inventory fits phone width");
    await page.screenshot({path:path.join(__dirname,"test-results","navigation-mobile.png"),fullPage:true});
    await nav.getByRole("link",{name:"Más",exact:true}).click();
    assert.equal(await nav.getByRole("button",{name:"Publicación masiva",exact:true}).count(),0);
    await nav.getByRole('button',{name:'Publicar en WooCommerce',exact:true}).click();
    await page.getByRole('button',{name:'Cargar catálogo para publicación manual',exact:true}).click();
    await page.getByRole('checkbox',{name:'Seleccionar Variante 041789002960',exact:true}).check();
    await page.getByRole('button',{name:'Revisar vista previa',exact:true}).click();
    const wcReview = page.getByRole('region',{name:'Vista previa de la carga'});
    await wcReview.getByText('Sabor: Camarón, Limón y Habanero',{exact:true}).waitFor();
    assert.ok(await wcReview.getByRole('button',{name:'Cargar selección',exact:true}).isDisabled());
    // Authorization invalidates and unmounts this review immediately.
    await wcReview.getByRole('checkbox',{name:/Autorizo añadir variantes a estas familias publicadas/}).click();
    await wcReview.waitFor({state:'hidden'});
    await page.getByRole('button',{name:'Revisar vista previa',exact:true}).click();
    await wcReview.getByText('Sabor: Camarón, Limón y Habanero',{exact:true}).waitFor();
    await wcReview.getByRole('checkbox',{name:/Confirmo cargar y publicar/}).check();
    assert.ok(await wcReview.getByRole('button',{name:'Cargar selección',exact:true}).isEnabled());
    assert.deepEqual(wcReviews.map(r=>r.options.allow_published_family),[false,true]);
    const sync = page.getByRole("region",{name:"Sincronización del catálogo",exact:true});
    await sync.getByLabel("SKU exacto del borrador",{exact:true}).fill(draftSku);
    await sync.getByRole("button",{name:"Revisar imágenes del borrador",exact:true}).click();
    await sync.getByRole("checkbox",{name:"Seleccionar "+draftSku,exact:true}).check();
    assert.equal(await sync.getByRole("checkbox",{name:/Seleccionar todos los cambios/}).count(),0);
    assert.equal(await sync.getByRole("button",{name:/Publicar todos los posibles/}).count(),0);
    await sync.getByRole("button",{name:"Revisar selección",exact:true}).click();
    const draftDialog = page.getByRole("dialog").filter({hasText:"Confirmar galería del borrador"});
    await draftDialog.getByText(/conservar el producto en borrador/).waitFor();
    await draftDialog.getByRole("button",{name:"Confirmar y aplicar",exact:true}).click();
    await sync.getByText("Imágenes actualizadas: 1",{exact:true}).waitFor();
    assert.deepEqual(draftRequests,[{sku:draftSku},{confirm:true,publications:false,all:false,keys:["draft-row"]}]);
    assert.ok(!nativeWrites.some(row => /media|product-sync|batch/.test(row.operation)), "No store writes");
    assert.deepEqual(errors, [], "No browser exceptions");
    console.log("Browser: 360/390/430px, sidebar/bottom tools, local counts and logs, removed integration controls, deletion/cancellation and paid idempotency passed.");
  } finally {
    // A failed assertion must release the synthetic in-flight wave before closing the browser.
    releaseWave?.();
    if (browser) await browser.close();
    server.kill("SIGTERM");
  }
})().catch(error => { console.error(error.message); process.exitCode = 1; });
