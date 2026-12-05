"""Comparison safety and end-to-end preview/confirmation using synthetic catalogs."""
from collections import Counter
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from catalog_platform import reconciliation_api as api, woocommerce_reconciliation as rec
from catalog_platform.database import engine_for, transaction
from catalog_platform.models import AuditLog, Base, GenerationJob, IntegrationMapping, Product, uid
from catalog_platform.reconciliation_index import CatalogIndex
from catalog_platform.reconciliation_store import pages, snapshot
from test_woocommerce_colab import source, store


def product(i,sku,kind="simple",parent=0,status="publish"):
    return {"id":i,"sku":sku,"type":kind,"parent_id":parent,"status":status,"variations":[]}


def test_create_uses_existing_uploader_and_verifies_remote_id(tmp_path,monkeypatch,store):
    import os
    monkeypatch.setenv("DATABASE_URL","sqlite:///"+str(tmp_path/"publish.db"))
    monkeypatch.setenv("APP_ENV","test")
    monkeypatch.setenv("APP_ROLE_MAP",'{"admin@test.local":"admin"}')
    Base.metadata.create_all(engine_for(os.environ["DATABASE_URL"]))
    monkeypatch.setattr(rec.queue,"checkpoint",lambda *args,**kwargs:None)
    with transaction() as db:
        p=Product(tenant_id="shared",sku="S1",name="Ramen")
        db.add(p)
        db.flush()
        row={"sku":"S1","local":p.id,"version":p.version,"kind":"simple"}
    data=source()
    data["ARCHIVOS"]=[]
    engine=rec.Exporter(data,write=True)
    index=CatalogIndex(tmp_path/"index.db")
    index.db.execute("CREATE TABLE created(id INTEGER PRIMARY KEY)")
    job={"tenant_id":"shared","actor":"admin@test.local","id":"test","_owner":"worker"}
    try:
        assert rec.create_remote(engine,row,job,index.db)=="created",row
        assert row["remote"]==store[1]["S1"]["id"]
        assert store[1]["S1"]["status"]=="publish"
        assert rec.create_remote(engine,row,job,index.db)=="skipped"
        assert sum(c["method"]=="POST" and c["endpoint"]=="wc/v3/products" for c in store[0])==1
    finally:
        index.db.close()
        engine.close()


class Shop:
    def __init__(self,items,children=None):
        self.items=items
        self.children=children or {}
        self.writes=[]
        self.ns={"wc_session":self,"WC_API":"https://store.test/wp-json/wc/v3",
                 "comprobar_respuesta":lambda response,endpoint:response.data}

    def mount(self,*args):
        pass

    def close(self):
        pass

    def get(self,url,params,timeout):
        if "page" not in params:
            item=next(x for x in self.items if x["id"]==int(url.split("/")[-1]))
            return SimpleNamespace(data=item)
        rows=self.items if url.endswith("/products") else self.children[int(url.split("/")[-2])]
        page,size=params["page"],params["per_page"]
        return SimpleNamespace(data=rows[(page-1)*size:page*size],
            headers={"X-WP-Total":str(len(rows)),"X-WP-TotalPages":str((len(rows)+size-1)//size)})

    def put(self,url,json,timeout):
        item=next(x for x in self.items if x["id"]==int(url.split("/")[-1]))
        self.writes.append((item["sku"],dict(json)))
        item.update(json)
        return SimpleNamespace(data=item)


def test_families_orphans_duplicates_and_missing(tmp_path):
    index=CatalogIndex(tmp_path/"index.db")
    p=product(1,"F","variable")
    p["variations"]=[2]  # Nested endpoint also returns children omitted by the parent projection.
    shop=Shop([p,product(4,"D"),product(5," d "),product(6,"outside")],
              {1:[product(2,"V","variation",1),product(3,"bad","variation",1)]})
    del shop.children[1][0]["parent_id"]
    for row in [("f","f","","variable",None,"published",1,"F"),
                ("v","v","","variation","f","deleted",2,"V"),
                ("o","bad","","variation","absent","pending",1,"bad"),
                ("d","d","","simple",None,"published",1,"D"),
                ("m","missing","","simple",None,"pending",1,"Missing")]:
        index.db.execute("INSERT INTO local VALUES(?,?,?,?,?,?,?,?)",row)


    assert snapshot(shop,index,lambda:None)==6
    assert Counter(r["category"] for r in index.rows())=={
        "match":1,"remove":2,"orphan":1,"conflict":2,"missing":1}
    index.db.close()


@pytest.mark.parametrize("fault",["headers","short","repeat","auth","interruption"])
def test_invalid_pages_abort(fault):
    shop=Shop([product(i,str(i)) for i in range(1,305)])
    original=shop.get
    def get(url,params,timeout):
        response=original(url,params,timeout)
        if params["page"]==2:
            if fault=="headers": response.headers={}
            if fault=="short": response.data.pop()
            if fault=="repeat": response.data[0]=product(1,"1")
            if fault=="auth": raise ValueError("HTTP 401")
            if fault=="interruption": raise ConnectionError()
        return response
    shop.get=get
    with pytest.raises((ValueError,ConnectionError)):
        list(pages(shop,"products",lambda:None))
    assert not shop.writes


def test_deleted_products_are_proposed_even_without_creation_history(tmp_path):
    index=CatalogIndex(tmp_path/"owner.db")
    for pid in ("a","b"):
        index.db.execute("INSERT INTO local VALUES(?,?,?,?,?,?,?,?)",
            (pid,pid,"","simple",None,"deleted",2,pid))


    snapshot(Shop([product(1,"a"),product(2,"b")]),index,lambda:None)
    assert [r["category"] for r in index.rows()]==["remove","remove"]
    index.db.close()


def test_preview_apply_retry_and_admin_scope(tmp_path,monkeypatch):
    tenant="test-catalog"
    monkeypatch.setenv("GOOGLE_DRIVE_FOLDER_ID",tenant)
    admin={"platform_tenant":tenant,"email":"admin@test.local"}
    monkeypatch.setenv("DATABASE_URL","sqlite:///"+str(tmp_path/"db.sqlite"))
    monkeypatch.setenv("APP_ENV","test")
    monkeypatch.setenv("APP_ROLE_MAP",'{"admin@test.local":"admin","viewer@test.local":"viewer"}')
    monkeypatch.setenv("WC_URL","https://store.test")
    monkeypatch.setenv("WOOCOMMERCE_ALLOWED_HOSTS","store.test")
    monkeypatch.setenv("WC_CONSUMER_KEY","test-key")
    monkeypatch.setenv("WC_CONSUMER_SECRET","test-secret")
    import os
    Base.metadata.create_all(engine_for(os.environ["DATABASE_URL"]))
    index=CatalogIndex(tmp_path/"empty.db")
    with pytest.raises(ValueError,match="vacío"):
        rec.local_snapshot(index,tenant)
    index.db.close()
    monkeypatch.setattr(rec.queue,"available",lambda db:True)
    monkeypatch.setattr(rec.queue,"dispatch",lambda db,job:db.flush())
    shop=Shop([product(i,str(i),status="draft" if i==1 else "publish") for i in range(1,306)])
    monkeypatch.setattr(rec,"Exporter",lambda **kwargs:shop)
    cache={}
    monkeypatch.setattr(rec,"connection",lambda:SimpleNamespace(
        get=cache.get,setex=lambda key,ttl,value:cache.update({key:value})))
    now=datetime.now(timezone.utc)
    with transaction() as db:
        active=Product(tenant_id=tenant,sku="1",name="Actual",woocommerce_product_id=2)
        deleted=Product(tenant_id=tenant,sku="deleted_test",status="deleted",name="Baja",
                        created_at=now-timedelta(days=3))
        db.add_all([active,deleted])
        db.flush()
        db.add(IntegrationMapping(tenant_id=tenant,provider="woocommerce",entity_type="product",
                                  internal_product_id=active.id,external_id="3"))
        old_preview = GenerationJob(id=uid(),tenant_id=tenant,actor=admin["email"],request_key=uid(),
            kind=rec.KIND,status="completed",payload={"store":"https://rincon.creandotusite.com",
                "direction":"app_to_store","pages":0})
        db.add(old_preview)
        old_preview_id = old_preview.id
        db.add(AuditLog(tenant_id=tenant,actor=admin["email"],action="product.deleted",
                        product_id=deleted.id,before={"sku":"2"},created_at=now))
        db.add(GenerationJob(tenant_id=tenant,actor=admin["email"],request_key=uid(),kind="woocommerce_export",
            created_at=now-timedelta(days=1),status="completed",payload={"store_url":"https://store.test",
            "remote_effects":[{"method":"POST","endpoint":"/wp-json/wc/v3/products","sku":"2","id":2}]}))
    def run(job):
        claimed=rec.queue.claim("test",job["id"])
        assert rec.process(claimed,"test")
        rec.queue.finish(job["id"],"test",True,"Completado")
    with pytest.raises(HTTPException) as denied:
        api.preview({**admin,"email":"viewer@test.local"})
    assert denied.value.status_code==403
    assert api.latest(admin)["job"] is None
    with pytest.raises(HTTPException) as old:
        api.apply(old_preview_id,api.Approval(confirm=True,all=True),admin)
    assert old.value.status_code==404 and not shop.writes
    preview=api.preview(admin,sync_images=False)
    assert api.preview(admin,sync_images=False)["id"]==preview["id"]
    run(preview)
    scanned=api.details(preview["id"],0,admin)
    assert scanned["counts"]=={"publish":1,"remove":304}
    assert len(scanned["rows"])==50 and scanned["more"] and not shop.writes
    with pytest.raises(HTTPException):
        api.apply(preview["id"],api.Approval(confirm=False,all=True),admin)
    approved=api.Approval(confirm=True,keys=[r["key"] for r in scanned["rows"][:3]])
    applied=api.apply(preview["id"],approved,admin)
    run(applied)
    assert sorted(shop.writes,key=lambda x:x[0])==[("1",{"status":"publish"}),("2",{"status":"draft"}),("3",{"status":"draft"})]
    assert api.apply(preview["id"],approved,admin)["id"]==applied["id"]
    assert api.details(applied["id"],0,admin)["counts"]=={"published_remote":1,"drafted":2}
    assert api.latest(admin)["last_sync"]
    again=api.preview(admin,sync_images=False)
    run(again)
    assert api.details(again["id"],0,admin)["counts"]=={"match":1,"retired":2,"remove":302}
    with transaction() as db:
        assert db.scalar(select(Product.status).where(Product.sku=="1"))=="pending"
    with transaction() as db:
        db.add(Product(tenant_id=tenant,sku="sin-hoja",name="Sin hoja"))
    pub=api.preview(admin,sync_images=False)
    run(pub)
    writes=len(shop.writes)
    only=api.apply(pub["id"],api.Approval(confirm=True,publications=True),admin)
    run(only)
    assert api.details(only["id"],0,admin)["counts"]=={"skipped":1}
    assert len(shop.writes)==writes
    cancelled=api.preview(admin,sync_images=False)
    assert api.cancel(cancelled["id"],admin)["status"]=="cancelled"
    assert rec.queue.claim("test",cancelled["id"]) is None
    # Losing a lease during apply requires a fresh preview, including after some successful writes.
    with transaction() as db:
        lost=GenerationJob(tenant_id=tenant,actor=admin["email"],request_key=uid(),kind=rec.KIND,
            status="processing",lease_owner="gone",lease_until=1,payload={"preview":again["id"]})
        db.add(lost)
        db.flush()
        rec.queue.recover_expired(db,lost.id)
        assert lost.status=="failed" and lost.lease_owner is None


    # Default image review includes drafts and keeps apply bound to the reviewed SKU.
    import sys
    monkeypatch.setattr(rec,"account",lambda job:{})
    runtime = SimpleNamespace(_get_drive_service=lambda _:SimpleNamespace(close=lambda:None))
    monkeypatch.setitem(sys.modules,"studio_api",SimpleNamespace(runtime=runtime))
    class Galleries:
        def __init__(self,*args,**kwargs):
            pass
        def close(self):
            pass
        def plan(self,row):
            row.update(before_images=[],app_images=[{"name":"1_1.jpg","id":"drive","hash":"v1"}])
            return "update"
        def apply(self,row,guard):
            guard()
            assert row["remote"]==1
            return "images_updated"
    monkeypatch.setattr(rec,"GallerySync",Galleries)
    shop.items[0]["status"]="draft"
    targeted=api.preview(admin,retry_sku="1")
    run(targeted)
    reviewed=api.details(targeted["id"],0,admin)
    assert reviewed["counts"]=={"publish":1}
    assert reviewed["image_counts"]["product_update"]==1
    assert reviewed["rows"][0]["app_images"]==["1_1.jpg"]
    applied=api.apply(targeted["id"],api.Approval(confirm=True,keys=[reviewed["rows"][0]["key"]]),admin)
    run(applied)
    result=api.details(applied["id"],0,admin)
    assert result["counts"]=={"images_updated":1} and result["rows"][0]["published"]
    assert shop.items[0]["status"]=="publish"

    # Existing SKU: the ordinary confirmation route carries only reviewed data.
    shop.items[0].update(regular_price="9.99",sale_price="",description="Original",short_description="",categories=[])
    shop.ns.update(precio=lambda v:format(v,".2f"),TERMINOS={})
    def wc(method,path,data=None,params=None):
        assert path=="products/1"
        if method=="PUT":
            assert data=={"regular_price":"18.00","description":"Descripción nueva"}
            shop.writes.append(("1",dict(data)))
            shop.items[0].update(data)
        return shop.items[0].copy()
    shop.ns["wc"]=wc
    with transaction() as db:
        local=db.scalar(select(Product).where(Product.sku=="1"))
        local.price=18
        local.long_description="Descripción nueva"
    def field_preview():
        preview=api.preview(admin,sync_images=False,sync_fields=True,retry_sku="1")
        run(preview)
        return api.details(preview["id"],0,admin)
    reviewed=field_preview()
    assert reviewed["field_products"]==1 and reviewed["rows"][0]["category"]=="product_data"
    assert reviewed["rows"][0]["field_changes"]["regular_price"]=={"current":"9.99","target":"18.00"}
    shop.items[0]["description"]="Cambio externo"
    def apply_first(review):
        approved=api.apply(review["id"],api.Approval(confirm=True,keys=[review["rows"][0]["key"]]),admin)
        run(approved)
        return api.details(approved["id"],0,admin)
    assert apply_first(reviewed)["counts"]=={"stale":1}
    assert apply_first(field_preview())["counts"]=={"fields_updated":1}
    assert field_preview()["counts"]=={"match":1}


@pytest.mark.parametrize("variation", [False,True])
def test_regenerated_gallery_retry_and_no_unrelated_changes(tmp_path,monkeypatch,store,variation):
    import hashlib
    import io
    import json
    from PIL import Image
    from catalog_platform import reconciliation_images as images

    # Exact same Drive IDs/names on regeneration. Input order differs from gallery order.
    def png(color):
        buf = io.BytesIO()
        Image.new("RGB",(3,3),color).save(buf,format="PNG")
        return buf.getvalue()
    data = {"drive1":png("red"),"drive2":png("blue"),"other":png("green")}
    def metadata(fid,name):
        return {"id":fid,"name":name,"mimeType":"image/png","size":str(len(data[fid])),
                "sha256Checksum":hashlib.sha256(data[fid]).hexdigest()}
    files = [metadata("drive2","S1_2.png"),metadata("other","S12_1.png"),metadata("drive1","S1_1.png")]
    monkeypatch.setattr(images,"index_images",lambda *args:files)
    class Downloader:
        def __init__(self,stream,request,chunksize):
            self.stream,self.fid = stream,request
        def next_chunk(self,num_retries):
            self.stream.write(data[self.fid])
            return None,True
    monkeypatch.setattr(images,"MediaIoBaseDownload",Downloader)
    drive = SimpleNamespace(files=lambda:SimpleNamespace(get_media=lambda fileId,supportsAllDrives:fileId))
    engine = rec.Exporter(write=True)
    origin = engine.ns["URL"]
    attachments = {}
    uploads,puts = [],[]
    class WP:
        def get(self,url,params,timeout):
            return [x for x in attachments.values() if x["slug"]==params["slug"]]
        def post(self,url,params,data,headers,timeout):
            content_hash = hashlib.sha256(data.read()).hexdigest()
            slug = "rincon-"+content_hash
            assert slug==params["slug"]
            mid = len(attachments)+50
            attachments[mid]={"id":mid,"slug":slug,"media_type":"image","source_url":origin+"/wp-content/uploads/"+slug+".png"}
            uploads.append(mid)
            if len(uploads)==1:
                raise ConnectionError("Respuesta perdida después de crear el adjunto")
            return attachments[mid]
    engine.ns.update(wordpress_session=WP,comprobar_respuesta=lambda response,_:response)
    field = "image" if variation else "images"
    old = {"id":4,"src":origin+"/wp-content/uploads/rincon-"+"a"*64+".png"}
    kind,parent = ("variation",7) if variation else ("simple",0)
    endpoint = "products/7/variations/8" if variation else "products/8"
    item = {**product(8,"S1",kind,parent),field:old if variation else [old],"price":"20","attributes":[{"id":4}]}
    def wc(method,path,data=None,params=None):
        assert path==endpoint
        if method=="PUT":
            assert list(data)==[field]
            puts.append(data)
            ids = [data[field]] if variation else data[field]
            refs = [{"id":i["id"],"src":attachments[i["id"]]["source_url"]} for i in ids]
            item[field] = refs[0] if variation else refs
        return item.copy()
    engine.ns["wc"] = wc
    row = {"remote":8,"sku":"S1","remote_sku":"s1","parent":parent,"kind":kind}
    def worker(name):
        idx = CatalogIndex(tmp_path/name)
        idx.db.execute("CREATE TABLE galleries(remote INTEGER PRIMARY KEY,images TEXT)")
        idx.db.execute("INSERT INTO galleries VALUES(8,?)",(json.dumps(images.remote_gallery(item,variation)),))
        return images.GallerySync(engine,drive,idx.db,lambda:None)
    try:
        first = worker("preview")
        assert first.plan(row)=="update"
        assert not puts and not uploads
        with pytest.raises(ConnectionError):
            first.apply(row,lambda:None)
        assert not puts and item[field]==(old if variation else [old])
        first.db.close()
        second = worker("retry")
        assert second.plan(row)=="update"
        assert second.apply(row,lambda:None)=="images_updated"
        assert len(uploads)==(1 if variation else 2) and len(puts)==1
        assert [f["name"] for f in row["app_images"]]==(["S1_1.png"] if variation else ["S1_1.png","S1_2.png"])
        assert item["price"]=="20" and item["attributes"]==[{"id":4}]
        second.db.close()
        repeated = worker("again")
        assert repeated.plan(row)=="identical"
        repeated.db.close()
        data["drive1"]=png("yellow")
        files[-1]=metadata("drive1","S1_1.png")
        regenerated = worker("regen")
        assert regenerated.plan(row)=="update"
        assert regenerated.apply(row,lambda:None)=="images_updated"
        assert len(uploads)==(2 if variation else 3)
        regenerated.db.close()
        files.clear()
        missing = worker("empty")
        with pytest.raises(ValueError,match="galería válida"):
            missing.plan(row)
        assert len(puts)==2
        missing.db.close()
    finally:
        engine.close()


@pytest.mark.parametrize("status_change", [None, "before_apply", "before_put"])
def test_exact_draft_image_sync_preserves_status_and_other_products(tmp_path, monkeypatch, store, status_change):
    import hashlib
    import io
    import sys
    from PIL import Image

    from catalog_platform import reconciliation_images as images

    tenant = "draft-test-catalog"
    admin = {"platform_tenant": tenant, "email": "admin@example.test"}
    sku = "QA-SEC-LOCAL"
    origin = "https://elrincondeasia.com"
    monkeypatch.setenv("GOOGLE_DRIVE_FOLDER_ID", tenant)
    database_url = "sqlite:///" + str(tmp_path / "drafts.db")
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("APP_ROLE_MAP", '{"admin@example.test":"admin","editor@example.test":"editor"}')
    Base.metadata.create_all(engine_for(database_url))
    with transaction() as db:
        db.add_all([Product(tenant_id=tenant, sku=code, name=code) for code in (sku, "OTHER-SKU")])

    def picture(color):
        output = io.BytesIO()
        Image.new("RGB", (3, 3), color).save(output, "PNG")
        return output.getvalue()

    original, replacement = picture("red"), picture("blue")
    original_hash = hashlib.sha256(original).hexdigest()
    replacement_hash = hashlib.sha256(replacement).hexdigest()
    old_image = {"id": 15, "src": f"{origin}/wp-content/uploads/rincon-{original_hash}.png"}
    draft = {**product(18, sku, status="draft"), "images": [old_image], "catalog_visibility": "hidden"}
    other = {**product(19, "OTHER-SKU", status="draft"), "images": [], "catalog_visibility": "hidden"}
    shop = Shop([draft, other])
    media = []
    cache = {}
    monkeypatch.setattr(rec.queue, "available", lambda db: True)
    monkeypatch.setattr(rec.queue, "dispatch", lambda db, job: db.flush())
    monkeypatch.setattr(rec, "connection", lambda: SimpleNamespace(
        get=cache.get, setex=lambda key, ttl, value: cache.update({key: value})))
    monkeypatch.setattr(rec, "account", lambda job: {})
    drive = SimpleNamespace(close=lambda: None, files=lambda: SimpleNamespace(
        get_media=lambda fileId, supportsAllDrives: fileId))
    runtime = SimpleNamespace(_get_drive_service=lambda _: drive)
    monkeypatch.setitem(sys.modules, "studio_api", SimpleNamespace(runtime=runtime))
    monkeypatch.setattr(images, "index_images", lambda *_: [{
        "id": "replacement", "name": f"{sku}_1.png", "mimeType": "image/png",
        "size": str(len(replacement)), "sha256Checksum": replacement_hash,
    }])

    class Download:
        def __init__(self, stream, request, chunksize):
            assert request == "replacement"
            stream.write(replacement)

        def next_chunk(self, num_retries):
            return None, True

    monkeypatch.setattr(images, "MediaIoBaseDownload", Download)

    class WordPress:
        def get(self, url, params, timeout):
            return SimpleNamespace(data=media)

        def post(self, url, params, data, headers, timeout):
            slug = f"rincon-{replacement_hash}"
            assert params["slug"] == slug and data.read() == replacement
            item = {"id": 16, "slug": slug, "media_type": "image",
                    "source_url": f"{origin}/wp-content/uploads/{slug}.png"}
            media.append(item)
            if status_change == "before_put":
                draft["status"] = "publish"
            return SimpleNamespace(data=item)

    def woo(method, endpoint, data=None, params=None):
        assert endpoint == "products/18"
        if method == "PUT":
            assert data == {"images": [{"id": 16}]}
            assert draft["status"] == "draft"
            shop.writes.append((endpoint, data))
            draft["images"] = [{"id": 16, "src": media[0]["source_url"]}]
        return draft.copy()

    original_exporter = rec.Exporter

    def with_store(**kwargs):
        engine = original_exporter(**kwargs)
        engine.ns.update(shop.ns, wc=woo, wordpress_session=WordPress)
        return engine

    monkeypatch.setattr(rec, "Exporter", with_store)

    def run(job):
        claimed = rec.queue.claim("test", job["id"])
        assert rec.process(claimed, "test")
        rec.queue.finish(job["id"], "test", True, "Completado")

    with pytest.raises(HTTPException) as denied:
        api.preview_draft_images(api.DraftImages(sku=sku), {**admin, "email": "editor@example.test"})
    assert denied.value.status_code == 403
    preview = api.preview_draft_images(api.DraftImages(sku=sku), admin)
    run(preview)
    reviewed = api.details(preview["id"], 0, admin)
    assert reviewed["draft_sku"] == sku and reviewed["counts"] == {"image_product": 1}
    row, = reviewed["rows"]
    assert row["sku"] == sku and row["remote"] == 18 and row["remote_status"] == "draft"
    assert not shop.writes and not media
    for approval in (api.Approval(confirm=True, all=True), api.Approval(confirm=True, publications=True)):
        with pytest.raises(HTTPException) as rejected:
            api.apply(preview["id"], approval, admin)
        assert rejected.value.status_code == 422

    approved = api.apply(preview["id"], api.Approval(confirm=True, keys=[row["key"]]), admin)
    if status_change == "before_apply":
        draft["status"] = "publish"
    run(approved)
    result = api.details(approved["id"], 0, admin)
    assert shop.items[1] == {**product(19, "OTHER-SKU", status="draft"), "images": [], "catalog_visibility": "hidden"}
    if status_change:
        assert not shop.writes and draft["images"] == [old_image]
        assert result["counts"] == ({"stale": 1} if status_change == "before_apply" else {"image_failed": 1})
    else:
        assert shop.writes == [("products/18", {"images": [{"id": 16}]})]
        assert draft["id"] == 18 and draft["sku"] == sku and draft["status"] == "draft"
        assert draft["catalog_visibility"] == "hidden" and draft["images"][0]["src"].endswith(replacement_hash + ".png")
        assert result["counts"] == {"images_updated": 1}
