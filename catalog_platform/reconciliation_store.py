"""Authenticated, bounded WooCommerce reads for a complete reconciliation snapshot."""
import json

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .reconciliation_index import norm
from .reconciliation_fields import READ_FIELDS as PRODUCT_FIELDS

PAGE = 50
LIMIT = 20000
FIELDS = "id,parent_id,sku,global_unique_id,status,type,variations"


def pages(engine, endpoint, check, fields=FIELDS):
    taxonomy = endpoint == "products/categories"
    expected = None
    last = 0
    page = 1
    while True:
        check()
        response = engine.ns["wc_session"].get(engine.ns["WC_API"] + "/" + endpoint,
            params={"context":"edit",**({} if taxonomy else {"status":"any"}),"per_page":PAGE,"page":page,"orderby":"id",
                    "order":"asc","_fields":fields}, timeout=(8,30))
        items = engine.ns["comprobar_respuesta"](response,endpoint)
        try:
            total = int(response.headers["X-WP-Total"])
            count = int(response.headers["X-WP-TotalPages"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("WooCommerce omitió los totales de paginación.") from None
        if (total < 0 or total > LIMIT or count != (total+PAGE-1)//PAGE
            or expected not in (None,total) or not isinstance(items,list)
            or len(items) != min(PAGE,max(0,total-(page-1)*PAGE))):
            raise ValueError("El catálogo cambió o la página está incompleta.")
        expected = total
        for item in items:
            if (not isinstance(item,dict) or type(item.get("id")) is not int
                or item["id"] <= last or (taxonomy and (type(item.get("parent")) is not int or not item.get("name")))
                or (not taxonomy and (not isinstance(item.get("sku"),str) or not item.get("status")))):
                raise ValueError("WooCommerce devolvió registros incompletos o repetidos.")
            last = item["id"]
            yield item
        if page >= count:
            return
        page += 1


def snapshot(engine, index, check, images=False, product_fields=None):
    engine.ns["wc_session"].mount("https://",HTTPAdapter(max_retries=Retry(
        total=3,backoff_factor=0.5,status_forcelist=[429,500,502,503,504],
        allowed_methods=["GET"],respect_retry_after_header=False)))
    fields = FIELDS + (",images,image" if images else "")
    if product_fields:
        fields += "," + ",".join(PRODUCT_FIELDS)
        index.db.execute("CREATE TABLE remote_fields(id INTEGER PRIMARY KEY,data TEXT)")
        if index.db.execute("SELECT 1 FROM local_fields WHERE json_extract(data,'$[3]') <> '' LIMIT 1").fetchone():
            for term in pages(engine,"products/categories",check,"id,name,parent"):
                product_fields.add_term(term)
    if images:
        index.db.execute("CREATE TABLE galleries(remote INTEGER PRIMARY KEY, images TEXT)")
    total = 0
    def add(item, kind, parent):
        nonlocal total
        total += 1
        if total > LIMIT or not kind or item.get("parent_id",parent) != parent:
            raise ValueError("La jerarquía o el tamaño del catálogo impide una comparación completa.")
        if product_fields:
            data = {k:item[k] for k in PRODUCT_FIELDS if k in item}
            index.db.execute("INSERT INTO remote_fields VALUES(?,?)",(item["id"],json.dumps(data)))
        if images:
            gallery = item.get("images")
            if parent and "image" in item:
                gallery = [item["image"]] if item["image"] else []
            compact = [{"id":i.get("id"),"src":i.get("src")} for i in gallery] if isinstance(gallery,list) and all(isinstance(i,dict) for i in gallery) else None
            index.db.execute("INSERT INTO galleries VALUES(?,?)",(item["id"],json.dumps(compact)))
        index.db.execute("INSERT INTO remote VALUES(?,?,?,?,?,?,?)",(item["id"],norm(item["sku"]),
            norm(item.get("global_unique_id")),kind,parent,item["status"],item["sku"]))
    for item in pages(engine,"products",check,fields):
        add(item,item.get("type"),0)
        if item["type"] == "variable":
            expected = item.get("variations")
            if not isinstance(expected,list) or len(expected)>LIMIT or len(set(expected))!=len(expected):
                raise ValueError("La familia no incluyó una lista completa de variantes.")
            children = set(expected)
            for child in pages(engine,f"products/{item['id']}/variations",check,fields):
                # Some Woo versions omit parent_id on the parent's nested endpoint.
                if child.get("parent_id",item["id"]) != item["id"]:
                    raise ValueError("Las variantes devueltas no corresponden a la familia.")
                children.discard(child["id"])
                add(child,"variation",item["id"])
            if children:
                raise ValueError("WooCommerce omitió variantes de una familia.")
    return total
