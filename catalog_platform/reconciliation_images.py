"""Ordered, content-addressed Drive galleries for the reconciliation worker."""
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit

import requests
from googleapiclient.http import MediaIoBaseDownload
from PIL import Image

from .woocommerce_export import IMAGES_DEFAULT, index_images
from .reconciliation_index import norm

MAX_BYTES = 20 * 1024 * 1024
CHUNK = 256 * 1024
DIGEST = re.compile(r"[0-9a-f]{64}")
FORMATS = {"image/jpeg": ("JPEG","jpg"), "image/png": ("PNG","png"), "image/webp": ("WEBP","webp")}


def gallery_ids(items):
    return [i["id"] for i in items]


def remote_gallery(item, variation):
    if variation and "image" in item:
        return [item["image"]] if item["image"] else []
    if not variation and isinstance(item.get("images"),list):
        return item["images"]
    raise ValueError("WooCommerce omitió la galería.")


class GallerySync:
    def __init__(self, engine, drive, db, check, cache=None):
        self.cache = cache
        self.ns, self.drive, self.db, self.check = engine.ns, drive, db, check
        self.files = defaultdict(list)
        root = os.getenv("WOOCOMMERCE_IMAGES_FOLDER_ID", IMAGES_DEFAULT)
        for f in index_images(drive, root):
            sku = re.fullmatch(r"(.+)_\d+(?:_(?:hd|uso|comercial))?\.\w+", f["name"], re.I)[1]
            self.files[norm(sku)].append(f)
        db.execute("CREATE TABLE media_hash(id INTEGER,src TEXT,digest TEXT,PRIMARY KEY(id,src))")
        db.execute("CREATE INDEX media_digest ON media_hash(digest)")
        self.public_http = requests.Session()

    def close(self):
        self.public_http.close()

    def source(self, sku, variation):
        # Newest wins for an exact filename. Reuse the publisher's numbered-slot priorities.
        ns = self.ns
        original = ns["ARCHIVOS"]
        ns["ARCHIVOS"] = sorted(self.files.get(norm(sku),()), key=lambda f:(f.get("modifiedTime",""),f["id"]), reverse=True)
        try:
            selected = ns["fotos_sku"](sku.strip())
        finally:
            ns["ARCHIVOS"] = original
        selected = selected[:1] if variation else selected
        if not selected or len(selected)>100:
            raise ValueError("La app no tiene una galería válida para este SKU.")
        for f in selected:
            if (f.get("mimeType") not in FORMATS or not DIGEST.fullmatch(f.get("sha256Checksum",""))
                    or not 0 < int(f.get("size") or 0) <= MAX_BYTES):
                raise ValueError("Imagen de Drive sin huella válida, vacía o mayor de 20 MB.")
        return selected

    def remote_digest(self, image):
        src, mid = image["src"], image["id"]
        u = urlsplit(src)
        if not isinstance(mid,int) or mid<=0 or u.scheme!="https" or u.netloc!=urlsplit(self.ns["URL"]).netloc:
            raise ValueError("No se pudo verificar el origen de la imagen de WooCommerce.")
        stored = self.db.execute("SELECT digest FROM media_hash WHERE id=? AND src=?",(mid,src)).fetchone()
        if stored:
            return stored[0]
        marker = re.fullmatch(r"rincon-([a-f0-9]{64})(?:-scaled)?\.(?:png|jpg|webp)",Path(u.path).name)
        if marker:
            digest = marker[1]
        else:
            # Legacy attachments have no content checksum in the WC API. Never send store credentials.
            if "/wp-content/uploads/" not in u.path or u.query or u.fragment:
                raise ValueError("Ruta de imagen existente sin verificar.")
            key = "rincon:wc-image-etag:"+hashlib.sha256(src.encode()).hexdigest()
            cached = self.cache.get(key) if self.cache is not None else None
            prior = json.loads(cached) if cached else {}
            headers = {**self.ns["HEADERS"],"Accept":"image/*"}
            if prior:
                headers["If-None-Match"] = prior["etag"]
            with self.public_http.get(src,headers=headers,stream=True,allow_redirects=False,timeout=(5,20)) as response:
                if response.status_code==304 and prior:
                    digest = prior["digest"]
                    self.db.execute("INSERT INTO media_hash VALUES(?,?,?)",(mid,src,digest))
                    return digest
                if response.status_code!=200 or not response.headers.get("Content-Type","").startswith("image/"):
                    raise ValueError("No se pudo leer la imagen actual de WooCommerce.")
                content = hashlib.sha256()
                size = 0
                for chunk in response.iter_content(CHUNK):
                    self.check()
                    size += len(chunk)
                    if size>MAX_BYTES:
                        raise ValueError("Imagen remota mayor de 20 MB.")
                    content.update(chunk)
                if not size:
                    raise ValueError("Imagen remota vacía.")
                digest = content.hexdigest()
                etag = response.headers.get("ETag")
                if self.cache is not None and etag and not etag.startswith("W/"):
                    self.cache.setex(key,86400,json.dumps({"etag":etag,"digest":digest}))
        self.db.execute("INSERT INTO media_hash VALUES(?,?,?)",(mid,src,digest))
        return digest

    def plan(self, row):
        variation = bool(row["parent"])
        if norm(row["sku"]) != row["remote_sku"]:
            raise ValueError("Revisa el SKU antes de sincronizar imágenes.")
        files = self.source(row["sku"],variation)
        current = json.loads(self.db.execute("SELECT images FROM galleries WHERE remote=?",(row["remote"],)).fetchone()[0])
        if not isinstance(current,list) or len(current)>100:
            raise ValueError("Galería remota incompleta o demasiado grande.")
        hashes = [self.remote_digest(img) for img in current]
        row["before_hashes"] = hashes
        row["before_images"] = current
        row["app_images"] = [{"id":f["id"],"name":f["name"],"hash":f["sha256Checksum"]} for f in files]
        return "identical" if hashes==[f["hash"] for f in row["app_images"]] else "update"

    def media_id(self, f):
        digest = f["sha256Checksum"]
        known = self.db.execute("SELECT id FROM media_hash WHERE digest=? LIMIT 1",(digest,)).fetchone()
        if known:
            return known[0]
        wp = self.ns["wordpress_session"]()
        endpoint = self.ns["WP_API"]+"/media"
        slug = "rincon-"+digest
        parse = self.ns["comprobar_respuesta"]
        # WordPress retains the slug if the worker dies after POST but before the product PUT.
        found = parse(wp.get(endpoint,params={"slug":slug,"_fields":"id,slug,media_type,source_url"},timeout=(8,30)), "Buscar imagen")
        if found:
            if len(found)!=1 or found[0].get("slug")!=slug or found[0].get("media_type")!="image":
                raise ValueError("Adjunto de WordPress ambiguo.")
            saved = found[0]
        else:
            with tempfile.TemporaryFile() as stream:
                req = self.drive.files().get_media(fileId=f["id"],supportsAllDrives=True)
                download = MediaIoBaseDownload(stream,req,chunksize=CHUNK)
                done = False
                while not done:
                    self.check()
                    _, done = download.next_chunk(num_retries=2)
                    if stream.tell()>MAX_BYTES:
                        raise ValueError("La imagen excede 20 MB.")
                stream.seek(0)
                if hashlib.file_digest(stream,"sha256").hexdigest()!=digest:
                    raise ValueError("La imagen cambió desde la vista previa.")
                stream.seek(0)
                with Image.open(stream) as img:
                    if img.format!=FORMATS[f["mimeType"]][0]:
                        raise ValueError("Formato de imagen inválido.")
                    img.verify()
                stream.seek(0)
                filename = slug+"."+FORMATS[f["mimeType"]][1]
                self.check()
                saved = parse(wp.post(endpoint,params={"slug":slug},data=stream,headers={"Content-Type":f["mimeType"],
                    "Content-Disposition":f'attachment; filename="{filename}"'},timeout=(8,120)), "Subir imagen")
        if type(saved.get("id"))!=int or saved["id"]<=0 or saved.get("slug")!=slug or saved.get("media_type")!="image":
            raise ValueError("WordPress no confirmó el adjunto.")
        self.db.execute("INSERT OR REPLACE INTO media_hash VALUES(?,?,?)",(saved["id"],saved["source_url"],digest))
        return saved["id"]

    def apply(self, row, guard, *, draft_only=False):
        variation = bool(row["parent"])
        expected_status = "draft" if draft_only else "publish"
        if draft_only and (variation or row["kind"]!="simple" or row["remote_status"]!="draft"):
            raise ValueError("La galería de borrador requiere un producto simple.")
        endpoint = (f"products/{row['parent']}/variations/" if variation else "products/")+str(row["remote"])
        wc = self.ns["wc"]
        field = "image" if variation else "images"
        def verify():
            item = wc("GET",endpoint,params={"context":"edit","_fields":"id,parent_id,sku,type,status,"+field})
            if (item.get("id")!=row["remote"] or norm(item.get("sku"))!=row["remote_sku"]
                    or item.get("parent_id",row["parent"])!=row["parent"]
                    or (not variation and item.get("type")!=row["kind"]) or item.get("status")!=expected_status
                    or (draft_only and item.get("sku")!=row["sku"])):
                raise ValueError("La identidad o el estado del producto cambió.")
            return gallery_ids(remote_gallery(item,variation))
        before = gallery_ids(row["before_images"])
        files = self.source(row["sku"],variation)
        if [f["sha256Checksum"] for f in files]!=[i["hash"] for i in row["app_images"]] or verify()!=before:
            return "stale"
        guard()
        ids = [self.media_id(f) for f in files]
        if verify()!=before:
            return "stale"
        refs = [{"id":mid} for mid in ids]
        guard()
        saved = wc("PUT",endpoint,data={field:refs[0] if variation else refs})
        if saved.get("id")!=row["remote"] or gallery_ids(remote_gallery(saved,variation))!=ids:
            raise ValueError("WooCommerce no confirmó el orden de las imágenes.")
        if draft_only and (saved.get("sku")!=row["sku"] or saved.get("status")!="draft"):
            raise ValueError("WooCommerce no confirmó el SKU exacto en borrador.")
        return "images_updated"
