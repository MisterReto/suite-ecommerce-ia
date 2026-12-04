import json
import sqlite3
import unittest
from types import SimpleNamespace

from catalog_platform.reconciliation_fields import ProductFields


class ProductFieldTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        for table in ("local_fields","remote_fields"):
            self.db.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY,data TEXT)")
        self.src = [20,"Larga","Corta","Alimentos","Dulces"]
        self.current = dict(id=5,sku="D1",type="simple",status="publish",regular_price="15",
                            sale_price="12",description="Anterior",short_description="",categories=[{"id":4,"name":"Dulces"}])
        self.row = dict(local=1,remote=5,sku="D1",remote_sku="d1",kind="simple",parent=0)
        self.puts = []
        self.fields = ProductFields(self.db,SimpleNamespace(ns={"wc":self.wc,"TERMINOS":{},
            "precio":lambda v:f"{v:.2f}","categorias":lambda path:[{"id":3}]}))
        for mid,parent,name in [(1,0,"Alimentos"),(2,0,"Otro"),(3,1,"Dulces"),(4,2,"Dulces")]:
            self.fields.add_term({"id":mid,"parent":parent,"name":name})

    def wc(self,method,path,params=None,data=None):
        self.assertEqual(path,"products/9/variations/5" if self.row["parent"] else "products/5")
        if method=="PUT":
            self.puts.append(data)
            self.current.update(data)
        return dict(self.current)

    def plan(self):
        self.db.execute("INSERT OR REPLACE INTO local_fields VALUES(1,?)",(json.dumps(self.src),))
        self.db.execute("INSERT OR REPLACE INTO remote_fields VALUES(5,?)",(json.dumps(self.current),))
        changes=self.fields.plan(self.row)
        self.row["field_changes"]=changes
        return changes

    def test_parent_hierarchy_verified_and_repeat_is_empty(self):
        self.row["kind"]=self.current["type"]="variable"
        self.assertEqual(set(self.plan()),{"description","short_description","categories"})
        self.assertEqual(self.fields.apply(self.row,lambda:None),"fields_updated")
        self.assertEqual(self.puts[0]["categories"],[{"id":3}])
        self.assertEqual(self.plan(),{})

    def test_variation_only_touches_own_fields(self):
        self.row.update(parent=9,kind="variation")
        self.current.update(type="variation",parent_id=9)
        self.assertEqual(set(self.plan()),{"description","regular_price"})
        self.current["parent_id"]=11
        self.assertEqual(self.fields.apply(self.row,lambda:None),"stale")
        self.assertFalse(self.puts)
        self.current["parent_id"]=9
        self.assertEqual(self.fields.apply(self.row,lambda:None),"fields_updated")
        self.assertEqual(self.plan(),{})

    def test_empty_data_identity_and_sale_protection(self):
        self.src=[10,"","","",""]
        self.assertEqual(self.plan(),{})
        self.assertIn("oferta",self.row["field_warning"])
        self.src[0]=22
        self.assertEqual(set(self.plan()),{"regular_price"})
        self.current["sale_price"]="25"
        self.assertEqual(self.fields.apply(self.row,lambda:None),"stale")
        self.row["remote_sku"]="different"
        self.assertEqual(self.plan(),{})
        self.assertFalse(self.puts)
