"""Administrator-only reconciliation requests and paginated preview/results."""
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from . import queue
from .api import admin, context
from .catalog import audit
from .database import transaction
from .models import AuditLog, GenerationJob, uid
from .woocommerce_export import connection_status
from .woocommerce_reconciliation import DRAFT_IMAGES, KIND, read_page, result_view

router = APIRouter(prefix="/reconciliation")
ACTIVE = ("queued","processing","cancelling")


class Approval(BaseModel):
    confirm: bool
    all: bool = False
    publications: bool = False
    keys: list[str] = Field(default_factory=list,max_length=500)


class DraftImages(BaseModel):
    sku: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")


def scoped(value):
    status = connection_status()
    if status["error"] or not status["store"]:
        raise HTTPException(503, status["error"] or "Configura el origen de WooCommerce.")
    return select(GenerationJob).where(GenerationJob.tenant_id==value["platform_tenant"],
        GenerationJob.kind==KIND,GenerationJob.payload["store"].as_string()==status["store"])


def describe(job):
    return {"id":job.id,"status":job.status,"progress":job.progress,"message":job.message,
            "store":job.payload.get("store"),"mode":"apply" if job.payload.get("preview") else "preview",
            "counts":job.payload.get("counts",{}),"sync_images":job.payload.get("sync_images",False),
            "field_products":job.payload.get("field_products",0),"sync_fields":job.payload.get("sync_fields",False),
            "image_counts":job.payload.get("image_counts",{}),"pages":job.payload.get("pages",0),
            "draft_sku":job.payload.get("draft_sku"),
            "finished_at":job.finished_at}


def find(db,value,job_id):
    job = db.scalar(scoped(value).where(GenerationJob.id==job_id))
    if not job:
        raise HTTPException(404,"No se encontró esta sincronización.")
    return job


def enqueue(value,preview=None,approval=None,sync_images=True,retry_sku="",sync_fields=False,*,draft_sku=""):
    admin(value)
    status = connection_status()
    if not status["configured"]:
        raise HTTPException(503,status["error"] or "Configura la conexión de WooCommerce.")
    tenant,origin = value["platform_tenant"],status["store"]
    with transaction() as db:
        queue.request_lock(db,"woocommerce",origin+":reconcile")
        if db.scalar(select(GenerationJob.id).where(GenerationJob.kind=="woocommerce_export",
                GenerationJob.status.in_(["processing","cancelling"]),
                GenerationJob.payload["store_url"].as_string()==origin).limit(1)):
            raise HTTPException(409,"Espera a que termine la publicación en WooCommerce.")
        active = db.scalar(select(GenerationJob).where(GenerationJob.kind==KIND,
            GenerationJob.payload["store"].as_string()==origin,GenerationJob.status.in_(ACTIVE)).limit(1))
        if active:
            if active.tenant_id==tenant and not preview and not active.payload.get("preview") and active.payload.get("sync_images")==sync_images and active.payload.get("retry_sku","")==retry_sku and active.payload.get("sync_fields",False)==sync_fields and active.payload.get("draft_sku","")==draft_sku:
                return describe(active)
            raise HTTPException(409,"Ya hay una sincronización en curso para esta tienda.")
        # Older workers reject this direction before reading or writing the store.
        payload = {"store":origin,"direction":DRAFT_IMAGES if draft_sku else "app_to_store",
                   "sync_images":sync_images,"retry_sku":retry_sku,"sync_fields":sync_fields,"draft_sku":draft_sku}
        if preview:
            source = find(db,value,preview)
            direction = source.payload.get("direction")
            if direction not in {"app_to_store",DRAFT_IMAGES} or source.status!="completed" or source.payload.get("preview"):
                raise HTTPException(409,"Se requiere una vista previa terminada.")
            if not approval.confirm or sum((approval.all,approval.publications,bool(approval.keys)))!=1:
                raise HTTPException(422,"Confirma la selección o todos los cambios elegibles.")
            if direction==DRAFT_IMAGES and (len(approval.keys)!=1 or source.payload.get("counts")!={"image_product":1}):
                raise HTTPException(422,"Selecciona únicamente el borrador revisado.")
            payload.update(direction=direction,draft_sku=source.payload.get("draft_sku",""))
            payload.update(sync_fields=source.payload.get("sync_fields",False),sync_images=source.payload.get("sync_images",False),retry_sku=source.payload.get("retry_sku",""),preview=preview,pages=source.payload["pages"],all=approval.all,publications=approval.publications,keys=sorted(set(approval.keys)))
            previous = db.scalar(scoped(value).where(GenerationJob.payload["preview"].as_string()==preview)
                                 .order_by(GenerationJob.created_at.desc()).limit(1))
            if previous:
                if all(previous.payload.get(k,False)==payload[k] for k in ("all","publications","keys")):
                    return describe(previous)
                raise HTTPException(409,"Esta vista previa ya se utilizó. Genera otra.")
        if not queue.available(db):
            raise HTTPException(503,"El worker no está disponible.")
        if value.get("creds") and (payload["sync_images"] or (preview and source.payload.get("counts",{}).get("missing"))):
            from .accounts import persist
            persist(db,tenant,value["email"],value)
        job = GenerationJob(tenant_id=tenant,actor=value["email"],kind=KIND,provider="woocommerce",
                            request_key=uid(),payload=payload,message="En cola para conciliar el catálogo")
        db.add(job)
        queue.dispatch(db,job)
        audit(db,tenant,value["email"],"woocommerce.reconcile.queued",
              after={"job":job.id,"preview":preview,"selection":payload.get("keys"),"all":payload.get("all")})
        return describe(job)


@router.post("",status_code=202)
def preview(value=Depends(context), sync_images:bool=True, retry_sku:str="", sync_fields:bool=False):
    if len(retry_sku)>255:
        raise HTTPException(422,"SKU inválido.")
    return enqueue(value,sync_images=sync_images,retry_sku=retry_sku.strip(),sync_fields=sync_fields)


@router.post("/draft-images",status_code=202)
def preview_draft_images(data: DraftImages, value=Depends(context)):
    return enqueue(value,draft_sku=data.sku)


@router.get("")
def latest(value=Depends(context)):
    admin(value)
    with transaction() as db:
        job = db.scalar(scoped(value).order_by(GenerationJob.created_at.desc()).limit(1))
        last = db.scalar(scoped(value).with_only_columns(GenerationJob.finished_at).where(
            GenerationJob.status=="completed",GenerationJob.payload["preview"].as_string().is_not(None))
            .order_by(GenerationJob.finished_at.desc()).limit(1))
        return {"job":describe(job) if job else None,"last_sync":last}


@router.post("/{job_id}/apply",status_code=202)
def apply(job_id:str, data:Approval, value=Depends(context)):
    return enqueue(value,job_id,data)


@router.post("/{job_id}/cancel")
def cancel(job_id:str,value=Depends(context)):
    admin(value)
    with transaction() as db:
        job = db.scalar(scoped(value).where(GenerationJob.id==job_id).with_for_update())
        if not job:
            raise HTTPException(404,"Sincronización no disponible.")
        queue.request_cancel(job)
        return describe(job)


@router.get("/{job_id}")
def details(job_id:str,page:int=Query(0,ge=0,le=10000),value=Depends(context)):
    admin(value)
    with transaction() as db:
        job = find(db,value,job_id)
        summary = describe(job)
        if job.payload.get("preview"):
            if job.status in ACTIVE:
                return {**summary,"rows":[],"more":False}
            rows = db.execute(select(AuditLog.after,AuditLog.result).where(AuditLog.tenant_id==job.tenant_id,
                AuditLog.action=="woocommerce.reconcile.item",AuditLog.after["job"].as_string()==job_id)
                .order_by(AuditLog.created_at,AuditLog.id).offset(page*50).limit(51)).all()
            return {**summary,"rows":[{"sku":item["sku"],"category":item["category"],"remote":item.get("remote"),"detail":item.get("detail"),"outcome":outcome,"fields_updated":item.get("fields_updated",[]),"published":item.get("published"),"image_state":item.get("image_state")}
                                      for item,outcome in rows[:50]],"more":len(rows)>50}
    rows = []
    if summary["status"]=="completed" and page<summary["pages"]:
        try:
            rows = [result_view(row) for row in read_page(job_id,page)]
        except ValueError as exc:
            raise HTTPException(410,str(exc)) from None
    return {**summary,"rows":rows,"more":page+1<summary["pages"]}


@router.get("/{job_id}/image")
def preview_image(job_id:str, key:str, page:int=Query(ge=0,le=10000), position:int=Query(ge=0,lt=100), value=Depends(context)):
    from drive_service import DriveService
    from studio_api import runtime
    from .image_delivery import drive_image
    from .woocommerce_export import IMAGES_DEFAULT
    import mimetypes
    import os

    admin(value)
    with transaction() as db:
        job = find(db,value,job_id)
        if job.status!="completed" or job.payload.get("preview"):
            raise HTTPException(409,"Vista previa no disponible.")
    try:
        row = next(r for r in read_page(job_id,page) if r["key"]==key)
        image = row["app_images"][position]
    except (StopIteration,IndexError,KeyError,ValueError):
        raise HTTPException(404,"Imagen de vista previa no disponible.") from None
    root = os.getenv("WOOCOMMERCE_IMAGES_FOLDER_ID",IMAGES_DEFAULT)
    return drive_image(lambda:DriveService(runtime._get_drive_service(value),root), image["id"],
                       media_type=mimetypes.guess_type(image["name"])[0] or "image/jpeg")
