"""One Render worker. Browser-independent jobs reuse the frozen studio pipeline."""
# Ejecución de un trabajo reclamado: imágenes y guardado y limpieza temporal.
# Guía: docs/CODE_GUIDE.md; funciones y objetos: docs/FUNCTION_INDEX.md.

from copy import deepcopy
import hashlib
import logging
import os
from pathlib import Path
import secrets
import signal
import threading
import time
from PIL import Image
from sqlalchemy import select
from .database import transaction
from .models import ProductImage, GeneratedAsset, GenerationJob, uid
from .accounts import load, persist
from .catalog import audit, product_for
from .job_types import SUPPORTED_JOB_KINDS
from . import queue

log = logging.getLogger("rincon.worker")
STOP = threading.Event()
OWNER = secrets.token_urlsafe(24)


# Descarga una referencia autorizada a un temporal del trabajo, sin compartir fotos entre
# usuarios.
def download_reference(drive, file_id, path):
    if hasattr(drive, "download_to"):
        return drive.download_to(file_id, path)
    # Small provider doubles used by the existing regression suite.
    Path(path).write_bytes(drive.download(file_id))
    return path


# Calcula SHA-256 de un archivo para identificar el contenido de imagen.
def file_checksum(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(512 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# Resuelve el destino temporal de candidatos del job conservando los nombres establecidos.
def candidate_folder(drive, job_id):
    return drive.folder(job_id, drive.folder("imagenes_temporales"))


# Guarda el uso/coste registrado, incluso si una cancelación ya liberó el lease.
def record_usage(job_id, api_key, initial):
    from gemini_gateway import usage_for_key
    final = usage_for_key(api_key)
    delta = {key: max(0, final.get(key, 0) - initial.get(key, 0)) for key in final}
    with transaction() as db:
        job = db.get(GenerationJob, job_id)
        if job and (job.lease_owner == OWNER or job.status == "cancelled"):
            previous = job.payload.get("usage", {})
            job.payload = {**job.payload, "usage": {
                key: previous.get(key, 0) + count for key, count in delta.items()
            }}


# Genera slots con el pipeline aceptado y persiste cada resultado; checkpoint y in_flight
# protegen cancelación y llamadas pagadas.
def generation(job, value, drive):
    from studio_api import runtime, asset, file_path
    from image_generation_service import ImageGenerationService
    from creative_pipeline import load_style_examples, plan_key, CREATIVE_DIRECTION_VERSION

    service = ImageGenerationService()
    if job["model"] != service.provider.model:
        raise ValueError(
            "El modelo configurado cambió desde que se confirmó el trabajo. No se generó otra imagen."
        )
    payload = deepcopy(job["payload"])
    product = payload["product"]
    p = {
        "sku": product["sku"],
        "name": product["name"],
        "brand": product["brand"],
        "category": product["category"],
        "subcategory": product["subcategory"],
        "short_description": product["short_description"],
        "description": product["long_description"],
        "size": product.get("size", product.get("attributes", {}).get("Tamaño", "")),
    }
    references = []
    for index, file_id in enumerate(payload["references"]):
        path = f"/tmp/{value['file_namespace']}_reference_{index}.jpg"
        download_reference(drive, file_id, path)
        references.append(path)
    current = {"revision": uid(), "references": references, "product": p, "images": {}}
    value["capture_revision"] = current["revision"]

    def progress(count, message):
        queue.checkpoint(job["id"], OWNER, progress=count, message=message)

    if payload.get("previous_raw_id"):
        previous = f"/tmp/{value['file_namespace']}_previous.jpg"
        download_reference(drive, payload["previous_raw_id"], previous)
        slot = payload["slots"][0]
        current["images"][slot] = {
            "raw_id": asset(value, previous),
            "history": payload.get("history", []),
        }
    if any(slot != "1_hd" for slot in payload["slots"]):
        if (payload.get("brief") or {}).get("direction_version") == CREATIVE_DIRECTION_VERSION:
            paths, _ = load_style_examples(runtime, value)
            current.update(brief=payload["brief"], brief_key=plan_key(p, paths))
        payload["in_flight"] = {"operation": "creative_plan"}
        queue.checkpoint(job["id"], OWNER, payload=payload)
        plan, styles = service.plan(value, current, progress)
        payload.update(brief=plan, in_flight=None)
        queue.checkpoint(job["id"], OWNER, payload=payload)
    else:
        plan, styles = {}, []
    generated = candidate_folder(drive, job["id"])
    targets = [
        (slot, index)
        for slot in payload["slots"]
        for index in range(1, payload["quantity"] + 1)
    ]
    completed = list(payload.get("completed_keys", []))
    for slot, index in targets:
        marker = f"{slot}:{index}"
        if marker in completed:
            continue
        if STOP.is_set():
            # No new paid call after SIGTERM; lease recovery resumes safe checkpoints.
            queue.checkpoint(
                job["id"],
                OWNER,
                payload=payload,
                message="En pausa por despliegue; se retomará desde el checkpoint.",
            )
            return False
        payload["in_flight"] = {
            "slot": slot,
            "sample": index,
            "operation": "image_generation",
        }
        queue.checkpoint(
            job["id"],
            OWNER,
            payload=payload,
            progress=int(len(completed) * 100 / len(targets)),
            message=f"Generando {product['sku']} · {slot} · {index}",
        )
        prompt = (
            runtime.PROMPT_HD
            if slot == "1_hd"
            else plan["lifestyle" if slot == "2_uso" else "comercial"]
        )
        item = service.generate(
            value,
            current,
            slot,
            prompt,
            styles,
            feedback=[payload["feedback"]] if payload.get("feedback") else (),
            automatic_review=payload.get("automatic_review", False),
        )
        output = file_path(value, item["id"])
        raw = file_path(value, item["raw_id"])
        checksum = file_checksum(output)
        with Image.open(output) as picture:
            width, height = picture.size
        prefix = f"{product['sku']}_{slot}" + (f"_{index}" if index > 1 else "")
        branded = drive.upload(
            output,
            prefix + ".jpg",
            generated,
            {
                "job_id": job["id"],
                "slot": slot,
                "sample": str(index),
                "checksum": checksum,
            },
        )
        raw_file = drive.upload(
            raw, prefix + "_raw.jpg", generated, {"job_id": job["id"], "kind": "raw"}
        )
        with transaction() as db:
            image = ProductImage(
                tenant_id=job["tenant_id"],
                product_id=job["product_id"],
                drive_file_id=branded["id"],
                checksum=checksum,
                width=width,
                height=height,
                role={
                    "1_hd": "gallery",
                    "2_uso": "lifestyle",
                    "3_comercial": "commercial",
                }[slot],
                status="completed",
                metadata_json={
                    "provider": "gemini",
                    "model": job["model"],
                    "slot": slot,
                    "qa": item.get("qa"),
                    "filename": prefix + ".jpg",
                    "canonical_filename": f"{product['sku']}_{slot}.jpg",
                    "candidate_drive_file_id": branded["id"],
                },
            )
            db.add(image)
            db.flush()
            record = GeneratedAsset(
                tenant_id=job["tenant_id"],
                job_id=job["id"],
                product_id=job["product_id"],
                image_id=image.id,
                raw_drive_file_id=raw_file["id"],
                slot=slot,
                sample=index,
                model=job["model"],
                history=item["history"],
                metadata_json={
                    "checksum": checksum,
                    "width": width,
                    "height": height,
                    "mime_type": "image/jpeg",
                    "qa": item.get("qa"),
                    "brief": plan,
                },
            )
            db.add(record)
            audit(
                db,
                job["tenant_id"],
                job["actor"],
                "image.generated",
                job["product_id"],
                after={
                    "job_id": job["id"],
                    "image_id": image.id,
                    "slot": slot,
                    "checksum": checksum,
                },
            )
            completed.append(marker)
            payload["completed_keys"] = completed
            payload["in_flight"] = None
            # Asset + checkpoint commit together; never spends another image on recovery.
            locked = db.scalar(
                select(GenerationJob)
                .where(GenerationJob.id == job["id"])
                .with_for_update()
            )
            if locked.lease_owner != OWNER or locked.status not in {"processing", "cancelling"}:
                raise RuntimeError("Se perdió el lease antes de guardar el resultado.")
            locked.payload = deepcopy(payload)
            locked.progress = int(len(completed) * 100 / len(targets))
            locked.lease_until = time.time() + 300
        # Drive + SQL now own the results. Keep references/style only until job
        # end; do not retain every JPEG/raw in /tmp or the studio file registry.
        for key in (item["id"], item["raw_id"]):
            stored = value.get("studio_files", {}).pop(key, None)
            if stored:
                Path(stored).unlink(missing_ok=True)
        current["images"].pop(slot, None)
    return True


# Publica ficha y medios aprobados solo después de validar versiones, identidad remota y
# flags de escritura.


# Guarda un candidato aprobado en Drive mediante respaldo previo y versionado; conserva IDs e
# historial.
def save_asset(job, value, drive):
    with transaction() as db:
        record = db.scalar(select(GeneratedAsset).where(
            GeneratedAsset.id == job["payload"]["asset_id"],
            GeneratedAsset.tenant_id == job["tenant_id"]))
        if not record or record.status not in {"approved", "published"}:
            raise ValueError("La imagen ya no está aprobada; no se guardó.")
        product = product_for(db, job["tenant_id"], record.product_id)
        if product.version != job["payload"]["version"]:
            raise ValueError("La ficha cambió; revisa antes de guardar la imagen.")
        image = db.get(ProductImage, record.image_id)
        image_id, source, filename = image.id, image.drive_file_id, image.metadata_json["canonical_filename"]
    path = f"/tmp/{value['file_namespace']}_approved.jpg"
    download_reference(drive, source, path)
    payload = {**job["payload"], "in_flight": {"operation": "drive_save"}}
    queue.checkpoint(job["id"], OWNER, payload=payload)
    destination = drive.folder("imagenes_generadas")
    result = drive.save_approved(path, filename, destination, job["payload"]["asset_id"])
    with transaction() as db:
        image = db.get(ProductImage, image_id)
        image.drive_file_id = result["id"]
        image.metadata_json = {**image.metadata_json, "saved_to_generated": True,
                               "previous_candidate_id": source}
        audit(db, job["tenant_id"], job["actor"], "image.saved",
              job["product_id"], after={"image_id": image.id, "drive_file_id": result["id"], "filename": filename})
        db.get(GenerationJob, job["id"]).payload = {**payload, "in_flight": None}
    return True


# Despacha por kind con la conexión cifrada del actor; no trata JobCancelled como error de
# proveedor.
def process(job):
    if job["kind"] not in SUPPORTED_JOB_KINDS:
        raise ValueError("Este tipo de trabajo fue retirado. Se conservó su historial y no se ejecutó.")
    if job["kind"] == "wc_reconcile":
        from .woocommerce_reconciliation import process as reconcile
        return reconcile(job, OWNER)
    if job["kind"] == "loyverse_export":
        from .loyverse_jobs import process as export_loyverse
        return export_loyverse(job, OWNER)
    if job["kind"] == "woocommerce_export":
        from .woocommerce_jobs import process as export_woocommerce
        return export_woocommerce(job, OWNER)
    import studio_api
    from drive_service import DriveService

    runtime = studio_api.runtime
    with transaction() as db:
        value = load(db, job["tenant_id"], job["actor"])
    sid = secrets.token_urlsafe(32)
    value.update(
        session_id=sid,
        file_namespace=secrets.token_urlsafe(24),
        expires_at=time.time() + 8 * 3600,
        email=job["actor"],
        platform_tenant=job["tenant_id"],
    )
    runtime.SESSIONS[sid] = value
    from gemini_gateway import usage_for_key
    key = value.get("gemini_key")
    initial_usage = usage_for_key(key) if key else {}
    try:
        drive = DriveService.for_session(runtime, value)
        if drive.root_id != job["tenant_id"]:
            raise ValueError(
                "La carpeta de la conexión cambió; el trabajo quedó sin ejecutar."
            )
        if job["kind"] == "generation":
            done = generation(job, value, drive)
        elif job["kind"] == "studio_generation":
            from .studio_jobs import process_capture

            done = process_capture(job, value, drive, OWNER)
        elif job["kind"] == "asset_save":
            done = save_asset(job, value, drive)
        elif job["kind"] == "import":
            from .imports import execute_import

            done = execute_import(job, value, drive, OWNER)
        elif job["kind"] == "enrichment":
            from .enrichment import enrich

            done = enrich(job, OWNER, value, drive)
        else:
            raise ValueError("Tipo de trabajo no disponible.")
        with transaction() as db:
            persist(db, job["tenant_id"], job["actor"], value)
        return done
    except queue.JobCancelled:
        raise
    except Exception as exc:
        from app_security import public_error

        raise RuntimeError(
            public_error(ValueError(studio_api.error_message(exc, value)))
        ) from None
    finally:
        if key:
            try:
                record_usage(job["id"], key, initial_usage)
            except Exception:
                log.warning("No se pudo guardar el contador de consumo; comprobar el proveedor.")
        runtime._eliminar_sesion(sid)


# Reclama un ID SQL, renueva lease y ejecuta con checkpoints; cancelación y limpieza son
# independientes del cierre del navegador.
def execute_job(job_id):
    """RQ calls this bounded function with an ID, never a closure or secret."""
    job = queue.claim(OWNER, job_id)
    if not job:
        return {"executed": False}
    ended = threading.Event()
    def renew():
        while not ended.wait(60):
            try:
                queue.renew(job_id, OWNER)
            except Exception:
                # No next paid call can pass the ownership check after losing
                # the lease. Do not include raw DB errors in worker logs.
                log.warning("No se pudo renovar el lease del trabajo.")
                return
    keeper = threading.Thread(target=renew, daemon=True)
    keeper.start()
    try:
        queue.checkpoint(job_id, OWNER)
        if process(job):
            message = (("Carga terminada. Productos publicados en WooCommerce." if job["payload"].get("options", {}).get("status") == "publish"
                        else "Carga terminada. Productos nuevos en borrador.") if job["kind"] == "woocommerce_export"
                       else "Completado. Revisa el resultado antes de guardar.")
            if job["kind"] == "loyverse_export":
                message = "Carga Loyverse terminada. Inventario y precios existentes conservados."
            queue.finish(job_id, OWNER, True, message)
        return {"executed": True}
    except queue.JobCancelled:
        return {"executed": True, "cancelled": True}
    except Exception as exc:
        from app_security import public_error
        from studio_api import error_message

        queue.finish(job_id, OWNER, False, public_error(ValueError(error_message(exc, {}))))
        with transaction() as db:
            if db.get(GenerationJob, job_id).status == "cancelled":
                return {"executed": True, "cancelled": True}
            audit(db, job["tenant_id"], job["actor"], job["kind"] + ".failed",
                  job["product_id"], after={"job_id": job_id}, result="failed")
        log.warning("Trabajo falló: tipo=%s; detalles disponibles en el panel", job["kind"])
        return {"executed": True, "failed": True}
    finally:
        ended.set()
        keeper.join(timeout=2)
        try:
            import resource
            log.info("Worker: pico RSS=%s KiB", resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        except ImportError:
            pass


# Entrada compatible de worker; usa el supervisor RQ cuando está configurado y conserva el
# modo PostgreSQL anterior.
def main():
    if os.getenv("GENERATION_QUEUE_BACKEND", "postgres") == "rq":
        from .redis_worker import main as redis_main

        return redis_main()
    from .security import cipher

    cipher()
    for name in (
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "GOOGLE_REDIRECT_URI",
        "DATABASE_URL",
    ):
        if not os.getenv(name):
            raise RuntimeError("Falta " + name + "; no se inició el worker.")
    signal.signal(signal.SIGTERM, lambda *args: STOP.set())
    signal.signal(signal.SIGINT, lambda *args: STOP.set())
    logging.basicConfig(level=logging.INFO)

    def keeper():
        while not STOP.wait(15):
            try:
                queue.heartbeat(OWNER)
            except Exception:
                log.error(
                    "No se pudo renovar el heartbeat; se detienen nuevas adquisiciones."
                )
                STOP.set()

    queue.heartbeat(OWNER)
    thread = threading.Thread(target=keeper, daemon=True)
    thread.start()
    idle_delay = 2
    while not STOP.is_set():
        job = queue.claim(OWNER)
        if not job:
            STOP.wait(idle_delay)
            idle_delay = min(30, idle_delay * 2)
            continue
        idle_delay = 2
        try:
            queue.checkpoint(job["id"], OWNER)
            if process(job):
                queue.finish(
                    job["id"],
                    OWNER,
                    True,
                    "Completado. Revisa las imágenes antes de guardar.",
                )
        except queue.JobCancelled:
            continue
        except Exception as exc:
            # Never emit payloads, credentials, raw provider errors or URLs with auth.
            from studio_api import error_message

            message = error_message(exc, {})
            queue.finish(job["id"], OWNER, False, message)
            with transaction() as db:
                if db.get(GenerationJob, job["id"]).status == "cancelled":
                    continue
                audit(
                    db,
                    job["tenant_id"],
                    job["actor"],
                    job["kind"] + ".failed",
                    job["product_id"],
                    after={"job_id": job["id"]},
                    result="failed",
                )
            log.warning(
                "Trabajo falló: tipo=%s; detalles disponibles en el panel", job["kind"]
            )
    log.info("Worker detenido; checkpoints guardados.")


if __name__ == "__main__":
    main()
