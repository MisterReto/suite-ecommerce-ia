"""Capture -> real save and queue -> real worker, with synthetic Drive/Sheet/store."""
from copy import deepcopy
from pathlib import Path
import time

import pytest
import requests

from catalog_capture import prepare_capture_updates
from inventory_schema import MASTER_COLUMNS
from catalog_platform import capture_bridge, worker
from catalog_platform.database import transaction
from catalog_platform.models import GenerationJob
from test_catalog_platform import setup, ORIGIN, studio
from test_woocommerce_api import publication
from test_woocommerce_colab import store

BASE = "/api/woocommerce/capture/"
INVENTORY = {"manage_stock": True, "stock_quantity": 37, "stock_status": "instock", "backorders": "notify"}


def assert_sheet_quantity(record, expected):
    updates = prepare_capture_updates([], record)
    row = next(update["values"][0] for update in updates
               if len(update["values"][0]) == 21 and update["values"][0][MASTER_COLUMNS.index("sku")] == record["sku"])
    assert row[MASTER_COLUMNS.index("Existencias")] == expected


def assert_no_inventory_updates(calls):
    for call in calls:
        if call["method"] in ("PUT", "PATCH"):
            assert INVENTORY.keys().isdisjoint(call["body"]), call


@pytest.fixture
def capture(publication, monkeypatch):
    client, value, remote = publication
    rows = []
    paths = [Path("/tmp") / (value["file_namespace"] + suffix) for suffix in ("_ref.jpg", "_approved.jpg")]
    for path in paths:
        path.write_bytes(b"controlled-image")
    front, approved = [studio.asset(value, path) for path in paths]
    value["capture_revision"] = "capture1"
    value["studio_draft"] = dict(revision="capture1", front_id=front, context="", references=[str(paths[0])],
        product=studio.Product(sku="S1", name="Ramen", price=35, category="Alimentos", subcategory="Sopa",
                               short_description="Resumen", description="Descripción").model_dump(),
        images={"1_hd": {"id": approved, "approved": True}})
    adapter = studio.runtime.captura
    adapter.stage_image(value, "S1", "1_hd", str(paths[1]), "capture1")
    monkeypatch.setattr(adapter, "snapshot", lambda v: (None, "sheet", rows))
    monkeypatch.setitem(adapter.backend, "_preparar_estructura", lambda *a: ("root", "gallery", "sheet", None))
    monkeypatch.setitem(adapter.backend, "_subir_imagen_drive", lambda service, folder, name, path: "id-" + name)
    monkeypatch.setitem(adapter.backend, "_agregar_fila_google_sheet", lambda v, s, record: rows.append(record))
    monkeypatch.setattr(capture_bridge, "mirror", lambda v, current: None)

    class Download:
        def __init__(self, stream, request):
            stream.write(b"controlled-image")

        def next_chunk(self):
            return None, True

    monkeypatch.setattr("googleapiclient.http.MediaIoBaseDownload", Download)
    try:
        yield client, value, remote, rows
    finally:
        for path in paths:
            path.unlink(missing_ok=True)


def review(client, status=200):
    response = client.post(BASE + "preview", json={"revision": "capture1", "sku": "S1"}, headers=ORIGIN)
    assert response.status_code == status, response.text
    return response.json()


def save(client, token, **approval):
    response = client.post("/api/save", json={"confirm": True, "woo_token": token, **approval}, headers=ORIGIN)
    assert response.status_code == 202, response.text
    for _ in range(200):
        result = client.get("/api/jobs/" + response.json()["job"]["id"]).json()
        if result["job"]["status"] in ("failed", "completed"):
            assert result["job"]["status"] == "completed", result["job"]
            assert result["draft"]["saved"]
            return result["draft"]["woo"]
        time.sleep(.02)
    pytest.fail("Timed out waiting for local save")


def run(client, job_id):
    path = "/api/woocommerce/jobs/" + job_id
    assert not client.get(path).json()["job"]["product_url"]
    worker.execute_job(job_id)
    return client.get(path).json()["job"]


@pytest.mark.parametrize("status", ["new", "draft", "publish"])
def test_review_and_publish_exact_sku(capture, status):
    client, value, (calls, products, *_), rows = capture
    products["other"] = {"sku": "other", "name": "untouched", "id": 613}
    if status != "new":
        products["S1"] = dict(id=33, sku="S1", type="simple", status=status,
                              permalink="https://elrincondeasia.com/product/ramen/", **INVENTORY)
    result = review(client)
    assert (result["status"], result["name"], result["sku"], result["price"], result["store"]) == (
        status, "Ramen", "S1", "35.00", "https://elrincondeasia.com")
    assert not rows and all(c["method"] == "GET" for c in calls)
    expected = 0 if status == "new" else 37
    assert result["current_stock"] == (None if status == "new" else INVENTORY)
    assert result["stock"] == result["local_stock"] == expected
    assert not result["review_stock"]
    publication = save(client, result["token"])
    assert_sheet_quantity(rows[0], expected)
    assert publication["job_id"], publication
    assert len(rows) == 1 and all(c["method"] == "GET" for c in calls)
    with transaction() as db:
        payload = db.get(GenerationJob, publication["job_id"]).payload
        assert [i["id"] for i in payload["source"]["ARCHIVOS"]] == ["id-S1_1_hd.jpg"]
        assert "referencia" not in str(payload)
        assert payload["options"]["stock"] == (status == "new")
        assert payload["source"]["SIMPLES"]["S1"]["Existencias"] == expected
    job = run(client, publication["job_id"])
    assert job["status"] == "completed", job
    assert job["product_url"].startswith("https://elrincondeasia.com/")
    if status != "new":
        assert job["product_url"].endswith("/product/ramen/") and products["S1"]["id"] == 33
    product = products["S1"]
    assert product["status"] == "publish" and product["regular_price"] == "35.00"
    assert product["stock_quantity"] == expected and product["manage_stock"]
    assert_no_inventory_updates(calls)
    if status != "new":
        assert INVENTORY.items() <= product.items()
    assert product["images"] == [{"id": 33}] and product["categories"]
    assert product["description"] == "Descripción" and product["short_description"] == "Resumen"
    assert products["other"] == {"sku": "other", "name": "untouched", "id": 613}
    assert len([c for c in calls if c["method"] == "POST" and c["endpoint"] == "wc/v3/products"]) == (status == "new")
    again = client.post("/api/save", json={"confirm": True, "woo_token": result["token"]}, headers=ORIGIN)
    assert again.json()["draft"]["woo"] == publication and len(rows) == 1


def test_ambiguous_create_retry_without_second_save(capture, monkeypatch):
    client, _, (calls, products, *_), rows = capture
    job = save(client, review(client)["token"])
    request = requests.Session.request

    def lost(session, method, url, **kwargs):
        result = request(session, method, url, **kwargs)
        if method == "POST" and url.endswith("/products"):
            raise requests.Timeout("response lost")
        return result

    monkeypatch.setattr(requests.Session, "request", lost)
    failed = run(client, job["job_id"])
    assert failed["status"] == "failed" and failed["uncertain"] and not failed["product_url"], failed
    assert products["S1"]["status"] == "draft"
    products["S1"].update(INVENTORY)  # Another system received stock after the lost response.
    result = review(client)
    assert result["stock"] == 37 and result["local_stock"] == 0 and result["review_stock"]
    assert result["status"] == "draft"
    body = {"confirm": True, "token": result["token"]}
    assert client.post(BASE + "retry", json=body, headers=ORIGIN).status_code == 409
    body["stock_confirmed"] = True
    retry = client.post(BASE + "retry", json=body, headers=ORIGIN)
    assert retry.status_code == 202, retry.text
    job_id = retry.json()["job"]["id"]
    assert client.post(BASE + "retry", json=body, headers=ORIGIN).json()["job"]["id"] == job_id
    completed = run(client, job_id)
    assert completed["status"] == "completed", completed
    assert len(rows) == len(products) == 1 and products["S1"]["status"] == "publish"
    assert INVENTORY.items() <= products["S1"].items()
    assert_no_inventory_updates(calls)
    assert sum(c["method"] == "POST" and c["endpoint"] == "wc/v3/products" for c in calls) == 1


def test_rejects_unapproved_invalid_stale_duplicate_and_non_admin(capture):
    client, value, (calls, *_), rows = capture
    current = value["studio_draft"]
    current["images"]["1_hd"]["approved"] = False
    review(client, 422)
    current["images"]["1_hd"]["approved"] = True
    current["product"]["price"] = 0
    review(client, 422)
    current["product"]["price"] = 35
    token = review(client)["token"]
    current["product"]["price"] = 36
    assert client.post("/api/save", json={"confirm": True, "woo_token": token}, headers=ORIGIN).status_code == 409
    rows.append({"sku": "S1"})
    review(client, 422)
    value["email"] = "editor@example.test"
    review(client, 403)
    assert all(c["method"] == "GET" for c in calls)


def test_remote_change_after_confirmation_never_updates_other_id(capture):
    client, _, (calls, products, *_), rows = capture
    job = save(client, review(client)["token"])
    products["S1"] = dict(id=999, sku="S1", type="simple", status="draft")
    failed = run(client, job["job_id"])
    assert failed["status"] == "failed" and len(rows) == 1
    assert all(c["method"] == "GET" for c in calls)


@pytest.mark.parametrize("existing,inherited", [(False, False), (True, False), (True, True)])
def test_only_one_variant_on_published_parent(capture, monkeypatch, existing, inherited):
    client, value, (calls, products, variants, _), rows = capture
    current = value["studio_draft"]
    current["product"].update(kind="Variable", parent_sku="RAMFULL", parent_name="Ramen",
                              attribute="Sabor", attribute_value="Chile")
    current["cover_token"] = "cover"
    value["family_covers"] = {"cover": dict(mode="Crear nuevo padre", title="Ramen", sku="S1",
        parent="RAMFULL", revision="capture1", path=current["references"][0])}
    products["RAMFULL"] = dict(id=12, sku="RAMFULL", type="variable", status="publish", stock_quantity=81,
        attributes=[dict(name="Sabor", variation=True, options=["Limón", "Chile"] if existing else ["Limón"]),
                    dict(name="Marca", variation=False, options=["Original"])])
    if existing:
        variants["S1"] = dict(id=133, sku="S1", parent_id=12, status="draft",
                              attributes=[{"name": "Sabor", "option": "Chile"}], **INVENTORY)
        if inherited:
            variants["S1"].update(manage_stock="parent", stock_quantity=81)
    variants["V2"] = dict(id=99, sku="V2", parent_id=12, status="publish")
    sibling = deepcopy(variants["V2"])
    request = requests.Session.request

    def with_defaults(session, method, url, **kwargs):
        if method == "PUT" and url.endswith("/variations/133"):
            variants["S1"].update(kwargs["json"])
            response = request(session, method, url, **kwargs)
            response.json = lambda: deepcopy(variants["S1"])
            return response
        if method == "POST" and url.endswith("/variations"):
            kwargs["json"].update(status="publish", parent_id=12)
        return request(session, method, url, **kwargs)

    monkeypatch.setattr(requests.Session, "request", with_defaults)
    result = review(client)
    assert result["parent_status"] == "publish"
    assert result["review_stock"] == inherited
    approval = {"local_stock": 9, "stock_confirmed": True} if inherited else {}
    job = run(client, save(client, result["token"], **approval)["job_id"])
    assert job["status"] == "completed", job
    expected = 81 if inherited else 37 if existing else 0
    assert result["stock"] == variants["S1"]["stock_quantity"] == expected
    assert_sheet_quantity(rows[0], 9 if inherited else expected)
    if inherited:
        assert variants["S1"]["manage_stock"] == "parent"
    assert products["RAMFULL"]["stock_quantity"] == 81
    assert_no_inventory_updates(calls)
    assert variants["S1"]["image"] == {"id": 33}
    assert variants["S1"]["status"] == "publish" and variants["S1"]["regular_price"] == "35.00"
    assert products["RAMFULL"]["attributes"][1]["options"] == ["Original"]
    assert variants["V2"] == sibling and set(products) == {"RAMFULL"}
    assert products["RAMFULL"]["attributes"][0]["options"] == ["Limón", "Chile"]


def test_unavailable_queue_retries_from_restored_capture(capture, monkeypatch):
    from catalog_platform import queue
    client, value, (_, products, *_), rows = capture
    with monkeypatch.context() as patch:
        patch.setattr(queue, "available", lambda db: False)
        pending = save(client, review(client)["token"])
    assert not pending["job_id"] and pending["error"] and len(rows) == 1
    value.pop("studio_draft")
    restored = client.get("/api/draft").json()["draft"]
    assert restored["woo"] == pending and restored["saved"]
    token = review(client)["token"]
    response = client.post(BASE + "retry", json={"token": token, "confirm": True}, headers=ORIGIN)
    assert response.status_code == 202, response.text
    job_id = response.json()["job"]["id"]
    assert run(client, job_id)["status"] == "completed"
    assert len(products) == len(rows) == 1
    value.pop("studio_draft")
    assert client.get("/api/draft").json()["draft"]["woo"]["job_id"] == job_id


def test_no_success_when_store_does_not_publish(capture, monkeypatch):
    client, _, (_, products, *_), rows = capture
    request = requests.Session.request

    def ignore_status(session, method, url, **kwargs):
        if method == "PUT":
            kwargs["json"].pop("status", None)
        return request(session, method, url, **kwargs)

    monkeypatch.setattr(requests.Session, "request", ignore_status)
    job = run(client, save(client, review(client)["token"])["job_id"])
    assert job["status"] == "failed" and not job["product_url"]
    assert products["S1"]["status"] == "draft" and len(rows) == 1


def test_different_staged_file_and_trash_block_review(capture):
    client, value, (calls, products, *_), rows = capture
    products["S1"] = dict(sku="S1", type="simple", id=8, status="trash")
    assert "papelera" in review(client, 422)["detail"]
    products.clear()
    value["product_images"]["files"]["1_hd"] = value["studio_draft"]["references"][0]
    review(client, 422)
    assert not rows and all(c["method"] == "GET" for c in calls)


def test_stale_create_cannot_publish_an_unreviewed_draft(capture, monkeypatch):
    client, _, (calls, products, *_), rows = capture
    job = save(client, review(client)["token"])
    request = requests.Session.request

    def race(session, method, url, **kwargs):
        params = kwargs.get("params", {})
        if method == "GET" and params.get("status") == "trash":
            products["S1"] = dict(id=42, sku="S1", type="simple", status="draft")
        return request(session, method, url, **kwargs)

    monkeypatch.setattr(requests.Session, "request", race)
    failed = run(client, job["job_id"])
    assert failed["status"] == "failed" and len(rows) == 1
    assert all(c["method"] == "GET" for c in calls)
    assert products["S1"]["status"] == "draft"


@pytest.mark.parametrize("mode,quantity", [(False, None), (False, 45), (True, None), (True, -3)])
def test_unverified_quantity_requires_a_separate_local_count(capture, mode, quantity):
    client, _, (calls, products, *_), rows = capture
    product = products["S1"] = dict(sku="S1", id=37, type="simple", status="publish",
                                    manage_stock=mode, stock_quantity=quantity,
                                    stock_status="onbackorder", backorders="yes")
    before = {k: product[k] for k in INVENTORY}
    result = review(client)
    assert result["current_stock"] == before and result["review_stock"]
    assert result["local_stock"] is None
    body = {"confirm": True, "woo_token": result["token"]}
    for extra in ({}, {"stock_confirmed": True}, {"local_stock": 9}):
        assert client.post("/api/save", json={**body, **extra}, headers=ORIGIN).status_code == 409
    assert not rows
    job = save(client, result["token"], stock_confirmed=True, local_stock=9)
    assert run(client, job["job_id"])["status"] == "completed"
    assert_sheet_quantity(rows[0], 9)
    assert before.items() <= product.items()
    assert_no_inventory_updates(calls)


@pytest.mark.parametrize("change", [{"stock_quantity": 21}, {"manage_stock": False},
                                    {"stock_status": "outofstock"}, {"backorders": "no"}])
def test_stale_inventory_before_drive_requires_new_review(capture, change):
    client, _, (calls, products, *_), rows = capture
    products["S1"] = dict(id=16, sku="S1", type="simple", status="publish", **INVENTORY)
    token = review(client)["token"]
    products["S1"].update(change)
    result = client.post("/api/save", json={"confirm": True, "woo_token": token}, headers=ORIGIN)
    assert result.status_code == 409 and not rows
    assert all(c["method"] == "GET" for c in calls)


def test_queue_stock_drift_retries_only_after_separate_review(capture):
    client, _, (calls, products, *_), rows = capture
    products["S1"] = dict(id=16, sku="S1", type="simple", status="draft", **INVENTORY)
    pending = save(client, review(client)["token"])
    products["S1"]["stock_quantity"] = 34
    assert run(client, pending["job_id"])["status"] == "failed"
    assert all(c["method"] == "GET" for c in calls)
    result = review(client)
    assert result["stock"] == 34 and result["local_stock"] == 37 and result["review_stock"]
    body = {"confirm": True, "token": result["token"]}
    assert client.post(BASE + "retry", json=body, headers=ORIGIN).status_code == 409
    retry = client.post(BASE + "retry", json={**body, "stock_confirmed": True}, headers=ORIGIN)
    assert run(client, retry.json()["job"]["id"])["status"] == "completed"
    assert len(rows) == 1 and rows[0]["Existencias"] == 37
    assert products["S1"]["stock_quantity"] == 34
    assert_no_inventory_updates(calls)


def test_stock_drift_during_media_upload_prevents_put(capture, monkeypatch):
    client, _, (calls, products, *_), rows = capture
    products["S1"] = dict(id=16, sku="S1", type="simple", status="draft", **INVENTORY)
    pending = save(client, review(client)["token"])
    request = requests.Session.request

    def sale(session, method, url, **kwargs):
        response = request(session, method, url, **kwargs)
        if method == "POST" and url.endswith("/media"):
            products["S1"]["stock_quantity"] -= 1
        return response

    monkeypatch.setattr(requests.Session, "request", sale)
    assert run(client, pending["job_id"])["status"] == "failed"
    assert len(rows) == 1 and products["S1"]["stock_quantity"] == 36
    assert products["S1"]["status"] == "draft"
    assert not any(c["method"] == "PUT" for c in calls)
