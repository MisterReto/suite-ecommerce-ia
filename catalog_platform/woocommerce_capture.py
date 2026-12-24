"""One reviewed capture, using the existing WooCommerce exporter and job lease."""
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
import secrets
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from . import capture_bridge, queue
from .api import admin, context
from .database import transaction
from .models import GenerationJob
from .reconciliation_fields import price
from .woocommerce_export import Exporter, connection_status, fingerprint, publishable_image, safe_error, store_url
from .woocommerce_jobs import KIND, enqueue

router = APIRouter(prefix="/capture")
CHANGED = "La captura o la tienda cambió. Revisa la publicación otra vez."


def snapshot(value, current, record, parent, images):
    """Use the exact rows and gallery files of this write, never the global Sheet or folder."""
    from studio_api import file_path
    sku, family = record["sku"], record["sku_padre"]
    row = {k: v for k, v in record.items() if not k.startswith("_") and k != "imagenes"}
    files = []
    approved = {f"{sku}_{slot}.jpg": file_path(value, item["id"])
                for slot, item in current["images"].items() if item.get("approved")}
    for name, path in images:
        if approved.get(name) == path and publishable_image(name):
            files.append({"name": name, "size": Path(path).stat().st_size})
    if not files or len(files) != len(current["images"]):
        raise ValueError("Genera y aprueba las imágenes del producto antes de publicar.")
    source = {"SIMPLES": {}, "PADRES": {}, "VARIANTES": {}, "COMPLETA": {sku: row},
              "CSV_VARIANTES": {}, "ARCHIVOS": files, "MEDIA_SYNC": {}}
    if family:
        if not parent or parent["sku"] != family:
            raise ValueError("Verifica el SKU exacto del padre en tu inventario.")
        source["PADRES"][family] = {k: str(parent.get(k) or "") for k in
            ("sku", "nombre_producto", "Marca", "categorias", "descripcion_corta", "descripcion_larga")}
        source["VARIANTES"][sku] = row
    else:
        source["SIMPLES"][sku] = row
    return source


def lookup(engine, sku):
    # A case-insensitive match must never authorize a write to a different SKU.
    for status in ("any", "trash"):
        items = engine.ns["wc"]("GET", "products", params={"sku": sku, "status": status, "per_page": 100})
        if not items:
            continue
        if len(items) != 1 or items[0].get("sku") != sku or not items[0].get("id"):
            raise ValueError(f"Coincidencia ambigua para {sku}. Verifica el SKU exacto en WooCommerce.")
        if status == "trash":
            raise ValueError(f"El SKU {sku} está en la papelera de WooCommerce. Restáuralo antes de continuar.")
        return items[0]
    return None


def targets(engine, selection):
    sku = selection["sku"]
    family = engine.ns["VARIANTES"].get(sku, {}).get("sku_padre")
    product = lookup(engine, family or sku)
    if product and product.get("type") != ("variable" if family else "simple"):
        raise ValueError("El SKU ya existe con otro tipo de producto en WooCommerce.")
    item = product
    if family:
        item = engine.ns["buscar_variacion"](product["id"], sku) if product else None
        match = lookup(engine, sku)
        if (match and (not item or match["id"] != item["id"])) or (
                item and item.get("parent_id", product["id"]) != product["id"]):
            raise ValueError("El SKU de la variante pertenece a otro producto de WooCommerce.")
        if product:
            child = engine.ns["VARIANTES"][sku]
            axis, option = engine.ns["atributo_variante"](child)
            axes = [a for a in product.get("attributes", []) if a.get("variation")]
            if len(axes) > 1 or any(a["name"].casefold() != axis.casefold() for a in axes):
                raise ValueError("La familia de WooCommerce usa otro atributo de variación.")
            if item:
                engine.ns["atributo_para_hijo"](product, child)
                if not any(str(a.get("option")).casefold() == option.casefold()
                           for a in item.get("attributes", [])):
                    raise ValueError("El SKU de WooCommerce corresponde a otra opción de la familia.")
    for entry in (product, item):
        if entry and entry.get("status") not in ("draft", "publish"):
            raise ValueError(f"El SKU {entry['sku']} está en estado {entry.get('status')}. Revisa la tienda.")
    if item and item.get("sale_price"):
        sale = price(item["sale_price"])
        normal = engine.ns["precio"](engine.ns["COMPLETA"][sku]["precio"])
        if sale is None or Decimal(sale) >= Decimal(normal):
            raise ValueError("El precio invalidaría la oferta de WooCommerce. Revisa el precio primero.")
    return product, item


def identity(pair):
    return [[row["id"], row["status"]] if row else None for row in pair]


STOCK_CHANGED = "Las existencias de WooCommerce cambiaron. Revisa el inventario y confirma de nuevo."


def stock_state(item):
    """Only the exact SKU can supply local units. Parent stock is shared."""
    if item is None:
        return None
    return {key: item.get(key) for key in
            ("manage_stock", "stock_quantity", "stock_status", "backorders")}


def stock_plan(item, initial, retry):
    state = stock_state(item)
    if state is None:
        return {"current_stock": None, "stock": initial, "local_stock": initial,
                "review_stock": False}
    quantity = state["stock_quantity"]
    verified = (state["manage_stock"] is True and type(quantity) is int
                and 0 <= quantity <= 1000000)
    # A retry refers to the original local save. Never append or edit it again.
    local = initial if retry else (quantity if verified else None)
    return {"current_stock": state, "stock": quantity, "local_stock": local,
            "review_stock": not verified or local != quantity}


def reviewed_quantity(plan, confirmed, supplied):
    if plan["review_stock"] and confirmed is not True:
        raise ValueError("Confirma por separado la revisión de existencias.")
    if plan["local_stock"] is not None:
        if supplied is not None:
            raise ValueError("La publicación no permite sustituir las existencias verificadas.")
        return plan["local_stock"]
    if type(supplied) is not int or not 0 <= supplied <= 1000000:
        raise ValueError("Indica las existencias locales verificadas para este SKU.")
    return supplied


def check_stock(item, expected):
    if stock_state(item) != expected:
        raise ValueError(STOCK_CHANGED)


def apply_local_stock(record, publication, quantity):
    """Keep the Sheet row and the queued snapshot consistent, including after serialization."""
    sku = record["sku"]
    bucket = "VARIANTES" if record["sku_padre"] else "SIMPLES"
    for row in (record, publication["COMPLETA"][sku], publication[bucket][sku]):
        row["Existencias"] = quantity


def binding(value, current):
    return fingerprint({"revision": current["revision"], "product": current["product"],
                        "images": {k: [v["id"], v["approved"]] for k, v in current["images"].items()},
                        "cover": current.get("cover_token")}, {"actor": value["email"],
                        "tenant": value.get("platform_tenant")}, {})


class Review(BaseModel):
    revision: str = Field(min_length=1, max_length=128)
    sku: str = Field(min_length=1, max_length=80)


@router.post("/preview")
def preview(data: Review, request: Request, value=Depends(context)):
    from studio_api import capture_save_args, draft, idle, runtime
    admin(value)
    idle(value)
    current = draft(value)
    p = current["product"]
    if current["revision"] != data.revision or p["sku"] != data.sku:
        raise HTTPException(409, CHANGED)
    config = connection_status()
    if not config["configured"] or not config["images_configured"]:
        raise HTTPException(503, config["error"] or "Revisa la conexión de WooCommerce y WordPress.")
    saved = current.get("woo_capture") if current.get("saved") else None
    if current.get("saved") and (not saved or saved["store"] != store_url()):
        raise HTTPException(409, CHANGED)
    if not saved and current.get("save_phase") == "saving":
        with capture_bridge.sheet_write_guard(value):
            if capture_bridge.recover_saved(value, current):
                capture_bridge.checkpoint(value, current)
                raise HTTPException(409, "Se verificó el guardado en Drive. Actualiza la página para continuar.")
    key = binding(value, current)
    engine = None
    try:
        if saved:
            source = saved["source"]
        else:
            if not current["images"] or any(not i.get("approved") for i in current["images"].values()):
                raise ValueError("Genera y aprueba las imágenes del producto antes de publicar.")
            value.pop("capture_snapshot", None)
            args = capture_save_args(value, current, request)
            _, _, _, _, record, parent, images, _ = runtime.captura.prepare_save(*args)
            source = snapshot(value, current, record, parent, images)
        sku = p["sku"]
        selection = {"sku": sku, "kind": "variant" if source["VARIANTES"] else "simple"}
        engine = Exporter(source)
        row = source["COMPLETA"][sku]
        check = {}
        engine.ns["incluir_precio"](check, row)
        engine.ns["incluir_stock"](check, row, True)
        if source["VARIANTES"]:
            engine.ns["atributos_padre"]([row])
        product, item = targets(engine, selection)
        if saved and saved.get("existing_id") and (not item or item["id"] != saved["existing_id"]):
            raise ValueError("El SKU original cambió o ya no existe. Verifica el inventario antes de continuar.")
        plan = stock_plan(item, check["stock_quantity"], bool(saved))
        token = secrets.token_hex(32)
        value["woo_review"] = {"token": token, "expires": time.time() + 600, "binding": key,
            "source": source, "selection": selection, "store": store_url(), "retry": bool(saved), "plan": plan,
            "previous": saved.get("job_id") if saved else None, "targets": identity((product, item))}
        return {"token": token, "name": row["nombre_producto"], "sku": sku, "store": store_url(),
                "price": check["regular_price"], **plan,
                "status": item["status"] if item else "new", "parent_sku": row["sku_padre"],
                "parent_status": product["status"] if product and row["sku_padre"] else None}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, safe_error(exc)) from None
    finally:
        if engine:
            engine.close()


def confirmed(value, current, token, retry, *, stock_confirmed=False, local_stock=None):
    admin(value)
    review = value.get("woo_review")
    if (not review or "plan" not in review or review["expires"] < time.time() or review["token"] != token
            or review["binding"] != binding(value, current) or review["retry"] != retry
            or review["store"] != store_url()):
        raise HTTPException(409, CHANGED)
    try:
        quantity = reviewed_quantity(review["plan"], stock_confirmed, local_stock)
        if not retry:
            # Recheck before starting the Drive job, outside the Sheet lock.
            engine = Exporter(review["source"])
            try:
                pair = targets(engine, review["selection"])
                if identity(pair) != review["targets"]:
                    raise ValueError(CHANGED)
                check_stock(pair[1], review["plan"]["current_stock"])
            finally:
                engine.close()
    except ValueError as exc:
        raise HTTPException(409, safe_error(exc)) from None
    except Exception as exc:
        raise HTTPException(503, safe_error(exc)) from None
    return dict(review, local_stock=quantity)


def submit(value, current, review):
    admin(value)
    saved = current["woo_capture"]
    if (not current.get("saved") or review["binding"] != binding(value, current)
            or saved["store"] != review["store"] or saved["store"] != store_url()):
        raise HTTPException(409, CHANGED)
    previous = review["previous"]
    key = sha256(f"capture:{capture_bridge.event_id(value, current)}:{previous}".encode()).hexdigest()
    options = {"images": True, "stock": review["targets"][1] is None,
               "capture_stock": review["plan"]["current_stock"], "tags": False, "status": "publish",
               "allow_published_family": True, "capture_targets": review["targets"]}
    preview = {"selection": review["selection"], "source": saved["source"], "store_url": saved["store"],
               "token": fingerprint(saved["source"], review["selection"], options), "options": options}
    with transaction() as db:
        queue.request_lock(db, value["platform_tenant"], "capture-woo:" + key)
        if previous:
            old = db.scalar(select(GenerationJob).where(GenerationJob.id == previous,
                GenerationJob.tenant_id == value["platform_tenant"], GenerationJob.actor == value["email"],
                GenerationJob.kind == KIND))
            if not old or old.status not in ("failed", "cancelled"):
                raise HTTPException(409, "La publicación sigue activa o ya terminó.")
        job = enqueue(value, preview, key, db=db)
        pending = {**saved, "job_id": job["id"], "error": None}
        capture_bridge.mark_saved(db, value, {**current, "woo_capture": pending})
    current["woo_capture"] = pending
    return job


class Retry(BaseModel):
    token: str = Field(min_length=64, max_length=64)
    confirm: bool = False
    stock_confirmed: bool = Field(default=False, strict=True)


@router.post("/retry", status_code=202)
def retry(data: Retry, value=Depends(context)):
    from studio_api import draft
    current = draft(value)
    review = confirmed(value, current, data.token, retry=True, stock_confirmed=data.stock_confirmed)
    if not data.confirm or not current.get("saved") or not current.get("woo_capture"):
        raise HTTPException(422, "Confirma la publicación del producto guardado.")
    return {"job": submit(value, current, review)}


def guard_creation(engine, product, item):
    """Refuse a newly discovered ID during the uploader’s own repeated lookups."""
    find_product = engine.ns["buscar_producto"]
    find_variation = engine.ns["buscar_variacion"]

    def checked(found, reviewed, sku):
        expected = reviewed["id"] if reviewed else next(
            (e["id"] for e in engine.events if e.get("sku") == sku and
             e["action"] in ("producto_creado", "familia_creada", "variante_creada")), None)
        if (found["id"] if found else None) != expected:
            raise ValueError(CHANGED)
        return found

    engine.ns["buscar_producto"] = lambda sku: checked(find_product(sku), product, sku)
    engine.ns["buscar_variacion"] = lambda parent, sku: checked(find_variation(parent, sku), item, sku)


def publish(engine, selection, options):
    """Called under the existing worker's per-store family reservation."""
    ns = engine.ns
    sku, kind = selection["sku"], selection["kind"]
    engine.preview(kind, sku, options)
    product, item = targets(engine, selection)
    if identity((product, item)) != options["capture_targets"]:
        raise ValueError("El SKU o su estado cambió en WooCommerce. Revisa la publicación otra vez.")
    check_stock(item, options.get("capture_stock"))
    row = ns["COMPLETA"][sku]
    if item:
        # The Colab uploader deliberately skips existing products. Only update a
        # reviewed ID and never replace parent metadata or sibling variations.
        if kind == "simple":
            fields = ns["datos_base"](row, "simple", False, False)
            changes = {k: fields[k] for k in ("name", "regular_price",
                        "description", "short_description", "categories") if fields.get(k) != "" and fields.get(k) != []}
            changes["images"] = ns["imagenes_woocommerce"](sku)
            path = f"products/{item['id']}"
        else:
            ns["atributo_para_hijo"](product, row)
            changes = {"description": row["descripcion_larga"],
                       "image": {"id": ns["subir_imagen"](ns["fotos_sku"](sku)[0])}}
            ns["incluir_precio"](changes, row)
            path = f"products/{product['id']}/variations/{item['id']}"
        # Media uploads can be slow. Check the identity again before the PUT.
        latest = targets(engine, selection)
        if identity(latest) != options["capture_targets"]:
            raise ValueError(CHANGED)
        check_stock(latest[1], options.get("capture_stock"))
        changes["status"] = "publish"
        if kind == "simple":
            changes["catalog_visibility"] = "visible"
        updated = ns["wc"]("PUT", path, data=changes)
        if updated.get("sku") != sku or updated.get("id") != item["id"] or updated.get("status") != "publish":
            raise ValueError("WooCommerce no confirmó la actualización del SKU.")
        ns["registrar"]("producto_actualizado", sku=sku, id=item["id"])
    # Reuse the original create-as-draft, parent options, media and publication
    # sequence. Existing variants are skipped by the uploader.
    if not item or kind == "variant":
        guard_creation(engine, product, item)
        # Even an older queued job must never enable stock writes for an existing SKU.
        engine.execute(kind, sku, dict(options, stock=item is None and options["stock"]))
    parent, published = targets(engine, selection)
    created_id = next((e["id"] for e in engine.events
                       if e["action"] in ("producto_creado", "variante_creada") and e["sku"] == sku), None)
    if (not parent or not published or parent.get("status") != "publish"
            or published.get("status") != "publish" or parent.get("catalog_visibility") == "hidden"
            or (product and product["id"] != parent["id"]) or published["id"] != (item["id"] if item else created_id)):
        raise ValueError("WooCommerce no confirmó la publicación del SKU.")
    for link in (published.get("permalink"), parent.get("permalink")):
        if link and link.startswith(store_url() + "/") and urlsplit(link).netloc == urlsplit(store_url()).netloc:
            return link
    return f"{store_url()}/?post_type=product&p={int(parent['id'])}"
