"""Restore capture parity using the existing Sheet writer and catalog models.

Sheets remains the operational source during migration. SQL mirrors parent and
child in one transaction; a failed mirror is repairable without writing Sheets
again. Draft files are temporary Drive assets, scoped to store and actor.
"""
# Puente entre captura/Sheets y catálogo SQL con recuperación de borrador y espejo por identidad.
# Guía: docs/CODE_GUIDE.md; funciones y objetos: docs/FUNCTION_INDEX.md.
from copy import deepcopy
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import uuid

from fastapi import HTTPException
from sqlalchemy import select, func
from catalog_capture import barcode_key, family_label, review_product, text
from catalog_capture import normalized, presentation
from .database import configured, transaction
from .models import Product, ProductImage, SyncEvent, AuditLog
from .accounts import account, put
from .security import member, unseal
from .catalog import save_product, audit
from .queue import request_lock
from inventory_schema import join_category_path


# Resuelve la carpeta seleccionada que limita el puente captura/SQL.
def root_for(value):
    return value.get("platform_tenant") or value.get("carpeta_raiz_id_manual") or os.getenv("GOOGLE_DRIVE_FOLDER_ID")


# Indica si el puente SQL está disponible para la sesión y carpeta actuales.
def active(value):
    return configured() and member(value.get("email", "")) and bool(root_for(value))


# Serializa el guardado compatible de captura para evitar duplicar una operación sobre
# Sheets.
@contextmanager
def sheet_write_guard(value):
    """Serialize fresh-read + Sheet append across API processes for this store."""
    if active(value):
        with transaction() as db:
            request_lock(db, root_for(value), "capture-sheet-writer")
            yield
    else:
        yield


# Normaliza el borrador de captura a una ficha que puede cotejarse en SQL.
def candidate(product):
    return dict(sku=product["sku"], nombre_producto=product["name"], Marca=product["brand"],
                gramaje=product["size"], codigo_barras=product["barcode"], sku_padre=product["parent_sku"],
                atributo_nombre=product["attribute"], atributo_valor=product["attribute_value"])


# Lee filas visibles del catálogo para coincidencias; excluye eliminadas.
def master_rows(value):
    if not active(value):
        return []
    with transaction() as db:
        records = list(db.scalars(select(Product).where(Product.tenant_id == root_for(value), Product.status != "deleted")))
        skus = {p.id: p.sku for p in records}
        pictures = {}
        for image in db.scalars(select(ProductImage).where(ProductImage.tenant_id == root_for(value))):
            pictures.setdefault(image.product_id, image.id)
        return [dict(sku=p.sku, tipo=p.product_type, sku_padre=skus.get(p.parent_id, ""),
                     nombre_producto=p.name, Marca=p.brand, gramaje=str(p.attributes.get("Tamaño", "")),
                     codigo_barras=p.barcode, precio=p.price, Existencias=p.stock,
                     categorias=join_category_path(p.category, p.subcategory),
                     descripcion_corta=p.short_description, descripcion_larga=p.long_description,
                     etiquetas=", ".join(p.tags), atributo_nombre=next(iter(p.attributes), ""),
                     atributo_valor=next(iter(p.attributes.values()), ""), attributes=p.attributes,
                     _source="PostgreSQL", product_id=p.id,
                     image_url="/api/platform/images/" + pictures[p.id] if p.id in pictures else "")
                for p in records]





# Coteja el borrador con el catálogo existente y sus identidades locales.
def check(value, product):
    from studio_api import runtime
    _, _, sheet_rows = runtime.captura.snapshot(value)
    rows = master_rows(value) + [dict(r, _source="Google Sheets") for r in sheet_rows]
    notes = ["Catálogo local y Google Sheets consultados."]
    result = review_product(rows, candidate(product))
    for row in rows:
        if not row.get("image_url") and text(row.get("imagenes")):
            from urllib.parse import quote
            row["image_url"] = "/api/matches/" + quote(text(row.get("sku")), safe="") + "/image"
        matches, differences = [], []
        for label, wanted, found in (("Marca", product["brand"], row.get("Marca")),
                                     ("Familia", family_label(product["name"]), family_label(row.get("nombre_producto"))),
                                     ("Presentación", product["size"], row.get("gramaje") or row.get("nombre_producto")),
                                     (product["attribute"], product["attribute_value"], row.get("atributo_valor"))):
            if not text(wanted) or not text(found):
                continue
            if (presentation(wanted) == presentation(found) if label == "Presentación" else normalized(wanted) == normalized(found)):
                matches.append(label)
            else:
                differences.append(f"{label}: {text(found)} / {wanted}")
        row["matching_attributes"], row["different_attributes"] = matches, differences
    result["sources"] = notes
    result["complete"] = not any("No se pudo" in n or "incompleta" in n for n in notes)
    return result


# Guarda un borrador durable antes de una operación que deba recuperarse tras reinicio.
def checkpoint(value, current):
    if not configured() or not member(value.get("email", "")):
        return
    from studio_api import runtime, file_path
    from drive_service import DriveService
    drive = DriveService.for_session(runtime, value)
    root = root_for(value) or drive.root_id
    if root != drive.root_id:
        raise ValueError("La carpeta de la captura cambió. No se guardó el borrador en otra tienda.")
    value["carpeta_raiz_id_manual"] = root
    folder = None
    stored = current.setdefault("_persisted_files", {})

    def store_path(path):
        nonlocal folder
        checksum = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        if checksum not in stored:
            if folder is None:
                actor = hashlib.sha256(value["email"].casefold().encode()).hexdigest()[:24]
                folder = drive.working_folder("capturas_temporales", actor, current["revision"])
            stored[checksum] = drive.upload(path, checksum + ".jpg", folder,
                                          {"capture_revision": current["revision"]})["id"]
        return stored[checksum]

    state = {k: deepcopy(v) for k, v in current.items() if k not in
             {"references", "images", "front_id", "back_id", "cover_id", "cover_token", "_persisted_files"}}
    state["references"] = [store_path(path) for path in current["references"]]
    state["images"] = {}
    for slot, image in current["images"].items():
        item = {k: deepcopy(v) for k, v in image.items() if k not in {"id", "raw_id"}}
        for key in ("id", "raw_id"):
            if image.get(key):
                item[key] = store_path(file_path(value, image[key]))
        state["images"][slot] = item
    if current.get("cover_id"):
        cover = value.get("family_covers", {}).get(current.get("cover_token"), {})
        state["cover"] = {k: v for k, v in cover.items() if k != "path"}
        state["cover"].update(file_id=store_path(file_path(value, current["cover_id"])), token=current.get("cover_token"))
    with transaction() as db:
        put(db, root, value["email"], "capture_draft", state)


# Registra que una captura ya quedó guardada y su resultado no debe enviarse dos veces.
def mark_saved(db, value, current):
    """Update the durable save marker in the job transaction, without uploading files."""
    root, actor = root_for(value), value["email"]
    request_lock(db, root, "credential:" + actor.casefold() + ":capture_draft")
    record = account(db, root, actor, "capture_draft")
    if not record or record.status != "connected":
        return  # A cleared draft must not be revived by an older job.
    state = unseal(record.encrypted_credentials)
    if state.get("revision") != current["revision"]:
        return  # A completed save belongs only to its original product.
    for key in ("saved", "sync_status", "sync_error", "master_product_id", "woo_capture"):
        if key in current:
            state[key] = deepcopy(current[key])
        else:
            state.pop(key, None)
    state["save_phase"] = "saved"
    put(db, root, actor, "capture_draft", state)


# Restaura el borrador durable propio al recuperar la sesión.
def restore(value):
    if value.get("studio_draft") or not active(value):
        return
    with transaction() as db:
        record = account(db, root_for(value), value["email"], "capture_draft")
        if not record or record.status != "connected":
            return
        state = unseal(record.encrypted_credentials)
    from studio_api import runtime, asset
    from drive_service import DriveService
    from .worker import download_reference
    drive = DriveService.for_session(runtime, value)
    if drive.root_id != root_for(value):
        raise ValueError("No se puede recuperar un borrador de otra tienda.")
    current = deepcopy(state)
    stored = {}

    def local(key):
        path = f"/tmp/{value['file_namespace']}_draft_{hashlib.sha256(key.encode()).hexdigest()[:24]}.jpg"
        download_reference(drive, key, path)
        stored[hashlib.sha256(Path(path).read_bytes()).hexdigest()] = key
        return path

    current["references"] = [local(key) for key in state["references"]]
    current["front_id"] = asset(value, current["references"][0])
    current["back_id"] = asset(value, current["references"][1]) if len(current["references"]) > 1 else None
    for image in current["images"].values():
        for key in ("id", "raw_id"):
            if image.get(key):
                image[key] = asset(value, local(image[key]))
    if state.get("cover"):
        cover = dict(state["cover"])
        cover["path"] = local(cover.pop("file_id"))
        token = cover.pop("token")
        value.setdefault("family_covers", {})[token] = cover
        current.update(cover_id=asset(value, cover["path"]), cover_token=token)
    current["_persisted_files"] = stored
    value.update(studio_draft=current, capture_revision=current["revision"])
    for slot, image in current["images"].items():
        if current["product"].get("sku"):
            runtime.captura.stage_image(value, current["product"]["sku"], slot,
                                       value["studio_files"][image["id"]], current["revision"])


# Limpia el borrador recuperable de captura sin eliminar productos ni imágenes guardados.
def clear(value):
    if active(value):
        with transaction() as db:
            put(db, root_for(value), value["email"], "capture_draft", {}, "disconnected")
    value.pop("studio_draft", None)
    value.pop("product_images", None)
    value["family_covers"] = {}


# Recupera el resultado de un guardado ya confirmado para resolver una respuesta HTTP
# perdida.
def recover_saved(value, current):
    """Recover an accepted write, or clear its marker after a fresh missing-SKU read."""
    from studio_api import runtime
    value.pop("capture_snapshot", None)
    _, sheet, rows = runtime.captura.snapshot(value)
    wanted = candidate(current["product"])
    row = next((r for r in rows if text(r.get("sku")) == wanted["sku"]), None)
    fields = ("nombre_producto", "Marca", "sku_padre", "codigo_barras", "atributo_nombre", "atributo_valor")
    if not row:
        current.pop("save_phase", None)
        checkpoint(value, current)
        return False
    if any(text(row.get(k)) != text(wanted.get(k)) for k in fields if text(wanted.get(k))):
        raise ValueError("El SKU ya existe en Sheets con otros datos. Revisa ese registro antes de guardar.")
    current["saved"] = f"💾 {wanted['sku']} verificado en el inventario después de una interrupción.\nhttps://docs.google.com/spreadsheets/d/{sheet}/edit"
    current["save_phase"] = "saved"
    try:
        mirror(value, current)
    except Exception:
        pending(value, current)
    return True


# Deriva una identidad estable del evento de guardado para deduplicarlo.
def event_id(value, current):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, root_for(value) + ":" + value["email"] + ":" + current["revision"]))


# Refleja filas identificadas del guardado en SQL conservando padres y variantes.
def mirror_records(value, current, rows, images=None):
    """Atomic parent + child + mapping; replay never changes quantities again."""
    from .imports import normalize
    images = images or {}
    sku, parent_sku = current["product"]["sku"], current["product"].get("parent_sku", "")
    selected = [r for r in rows if text(r.get("sku")) in {sku, parent_sku}]
    selected = [dict(r) for r in selected]
    for row in selected:
        if text(row.get("sku")) == sku:
            p = current["product"]
            # The Sheet's canonical axis is authoritative. Size/type remain
            # descriptive fields and must not become additional variation axes.
            row["attributes"] = {p["attribute"]: p["attribute_value"]} if p.get("attribute_value") else {}
    data, errors = normalize(selected)
    if errors or not any(r["sku"] == sku for r in data):
        raise ValueError("La captura está en Sheets pero no pudo validarse para el maestro. Revisa sus campos.")
    data.sort(key=lambda r: r["product_type"] != "variable")
    with transaction() as db:
        request_lock(db, root_for(value), "capture-save:" + sku.casefold())
        marker = db.get(SyncEvent, event_id(value, current))
        if marker and marker.status == "completed":
            return marker.product_id
        by_sku = {p.sku: p for p in db.scalars(select(Product).where(
            Product.tenant_id == root_for(value), Product.sku.in_([r["sku"] for r in data])))}
        if sku in by_sku:
            raise ValueError("El SKU ya está en el maestro. Revisa la ficha existente antes de reparar; no se sobrescribió.")
        for entry in data:
            entry = dict(entry)
            parent = entry.pop("parent_sku", "")
            filenames = entry.pop("images_legacy", "").split(",")
            if entry["product_type"] == "variable":
                # A comma can belong to one flavor ("Camarón, limón y habanero").
                # Rebuild options from child rows, never by splitting their text.
                entry["attributes"] = {k: list(dict.fromkeys(text(r.get("atributo_valor")) for r in rows
                    if text(r.get("sku_padre")) == entry["sku"]
                    and text(r.get("atributo_nombre")).casefold() == k.casefold()
                    and text(r.get("atributo_valor")))) or (v if isinstance(v, list) else [str(v)])
                    for k, v in entry["attributes"].items()}
            if parent:
                if parent not in by_sku:
                    raise ValueError("No se encontró el padre. El padre y la variación no se guardaron parcialmente en el maestro.")
                entry["parent_id"] = by_sku[parent].id
            previous = by_sku.get(entry["sku"])
            if previous:
                # Existing parents retain all IDs and catalog fields; only their
                # variation options are updated by this capture.
                for name, options in entry["attributes"].items():
                    old = previous.attributes.get(name, [])
                    old = old if isinstance(old, list) else [old]
                    entry["attributes"][name] = list(dict.fromkeys(old + options))
                entry = {"product_type": "variable", "attributes": entry["attributes"]}
            product = save_product(db, root_for(value), value["email"], entry,
                                   previous.id if previous else None,
                                   previous.version if previous else None, source="capture",
                                   event_id=current["revision"])
            by_sku[product.sku] = product
            for filename in filenames:
                filename = filename.strip()
                key = images.get(filename)
                if not key:
                    continue
                existing = db.scalar(select(ProductImage.id).where(ProductImage.product_id == product.id,
                                                                      ProductImage.drive_file_id == key))
                if not existing:
                    role = "reference" if "_referencia_" in filename else "cover" if "_portada_" in filename else "gallery"
                    db.add(ProductImage(tenant_id=root_for(value), product_id=product.id, drive_file_id=key,
                                        role=role, status="approved", metadata_json={"canonical_filename": filename, "source": "capture"}))
        product = by_sku[sku]
        if not marker:
            marker = SyncEvent(id=event_id(value, current), tenant_id=root_for(value),
                               source="sheets", destination="catalog", action="capture.mirror")
            db.add(marker)
        marker.product_id, marker.status, marker.message = product.id, "completed", "Captura y relaciones incorporadas al catálogo."
        audit(db, root_for(value), value["email"], "capture.mirrored", product.id,
              after={"revision": current["revision"], "sku": sku, "capture_size": current["product"].get("size", "")})
        return product.id


# Coordina el espejo del resultado de captura y registra su estado.
def mirror(value, current):
    if not active(value):
        current["sync_status"] = "sheets_only"
        return
    from studio_api import runtime
    value.pop("capture_snapshot", None)
    service, _, rows = runtime.captura.snapshot(value)
    _, folder, _, _ = runtime._preparar_estructura(service, value)
    wanted = {current["product"]["sku"], current["product"].get("parent_sku", "")}
    image_ids = {}
    for row in rows:
        if text(row.get("sku")) in wanted:
            for filename in text(row.get("imagenes")).split(","):
                filename = filename.strip()
                if filename:
                    key = runtime._buscar_archivo(service, filename, folder)
                    if key:
                        image_ids[filename] = key
    current["master_product_id"] = mirror_records(value, current, rows, image_ids)
    current["sync_status"] = "synced"
    current.pop("sync_error", None)


# Describe una reconciliación de guardado pendiente para revisión.
def pending(value, current):
    current["sync_status"] = "pending_repair"
    current["sync_error"] = "El producto quedó guardado en Sheets. Falta incorporarlo al catálogo maestro; reparar no repetirá el guardado en Sheets."
    if active(value):
        try:
            with transaction() as db:
                marker = db.get(SyncEvent, event_id(value, current))
                if not marker:
                    marker = SyncEvent(id=event_id(value, current), tenant_id=root_for(value),
                                       source="sheets", destination="catalog", action="capture.mirror")
                    db.add(marker)
                marker.status, marker.message = "pending_repair", current["sync_error"]
        except Exception:
            # The pre-write checkpoint remains 'saving'. After a database
            # recovery that state forces a Sheet read before another attempt.
            pass
