"""Plan and verify narrow WooCommerce product edits using the validated SQL inventory."""
from decimal import Decimal, InvalidOperation
import json

from inventory_schema import join_category_path
from .reconciliation_index import norm

FIELDS = ("regular_price", "description", "short_description", "categories")
READ_FIELDS = (*FIELDS, "sale_price")


def price(value):
    try:
        amount = Decimal(str(value))
        return format(amount.quantize(Decimal("0.01")), "f") if amount.is_finite() else None
    except InvalidOperation:
        return None


def comparable(field, value):
    if field == "regular_price":
        return price(value)
    if field == "categories":
        return sorted(c["id"] for c in value)
    return value.strip().replace("\r\n", "\n")


class ProductFields:
    def __init__(self, db, engine):
        self.db, self.ns = db, engine.ns
        self.terms = {}
        self.names = {}

    def add_term(self, item):
        key = (item["parent"], norm(item["name"]))
        self.terms[key] = item["id"] if key not in self.terms else None
        self.names[item["id"]] = (item["parent"],item["name"])
        if self.terms[key] is not None:
            self.ns["TERMINOS"][("products/categories",item["name"].casefold(),item["parent"])] = item["id"]

    def category_path(self, category):
        mid, names, seen = category["id"], [], set()
        while mid in self.names and mid not in seen:
            seen.add(mid)
            mid, name = self.names[mid]
            names.append(name)
        return " > ".join(reversed(names)) or category.get("name","")

    def plan(self, row):
        if norm(row["sku"]) != row["remote_sku"] or not row["remote_sku"]:
            return {}
        record = self.db.execute("SELECT data FROM local_fields WHERE id=?", (row["local"],)).fetchone()
        current = json.loads(self.db.execute("SELECT data FROM remote_fields WHERE id=?", (row["remote"],)).fetchone()[0])
        amount, long_text, short_text, category, subcategory = json.loads(record[0])
        desired = {"description": long_text}
        if row["kind"] != "variable" and amount is not None and amount > 0:
            desired["regular_price"] = self.ns["precio"](amount)
        if not row["parent"]:
            desired["short_description"] = short_text
            if category:
                desired["categories"] = join_category_path(category, subcategory)
        changes = {}
        for field, target in desired.items():
            if not target or not target.strip() or field not in current:
                continue
            before = current[field]
            if field == "categories":
                parent = 0
                for name in target.split(">"):
                    key = (parent, norm(name))
                    if key not in self.terms:
                        parent = -1  # The approved path must be created on apply.
                        break
                    parent = self.terms[key]
                    if parent is None:
                        break
                if parent is None or not isinstance(before, list) or any(not isinstance(c,dict) or type(c.get("id")) is not int for c in before):
                    continue
                if comparable(field,before) == [parent]:
                    continue
                display = ", ".join(self.category_path(c) for c in before)
            else:
                if field == "regular_price" and current.get("sale_price"):
                    sale = price(current["sale_price"])
                    if sale is None or Decimal(sale) >= Decimal(target):
                        row["field_warning"] = "Precio normal omitido porque invalidaría el precio de oferta de WooCommerce."
                        continue
                if not isinstance(before,str) or comparable(field,before)==comparable(field,target):
                    continue
                display = before
            changes[field] = {"current":display,"target":target,"expected":comparable(field,before)}
        return changes

    def apply(self, row, guard):
        changes = row["field_changes"]
        endpoint = (f"products/{row['parent']}/variations/" if row["parent"] else "products/")+str(row["remote"])
        wc = self.ns["wc"]
        def unchanged():
            live = wc("GET",endpoint,params={"context":"edit","_fields":",".join(("id","sku","type","parent_id","status","sale_price",*changes))})
            if "regular_price" in changes and live.get("sale_price"):
                sale = price(live["sale_price"])
                if sale is None or Decimal(sale) >= Decimal(changes["regular_price"]["target"]):
                    return False
            return (live.get("id")==row["remote"] and norm(live.get("sku"))==row["remote_sku"]
                    and live.get("parent_id",row["parent"])==row["parent"]
                    and (row["parent"] or live.get("type")==row["kind"]) and live.get("status")=="publish"
                    and all(k in live and comparable(k,live[k])==v["expected"] for k,v in changes.items()))
        if not unchanged():
            return "stale"
        patch = {k:v["target"] for k,v in changes.items()}
        guard()
        if "categories" in patch:
            patch["categories"] = self.ns["categorias"](patch["categories"])
            if not patch["categories"] or not unchanged():
                return "stale"
            guard()
        result = wc("PUT",endpoint,data=patch,params={"context":"edit"})
        if (result.get("id") != row["remote"] or norm(result.get("sku")) != row["remote_sku"]
                or any(k not in result or comparable(k,result[k])!=comparable(k,v) for k,v in patch.items())):
            raise ValueError("WooCommerce no confirmó los datos. Actualiza la vista previa.")
        return "fields_updated"
