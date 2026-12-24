"""Capture -> real save and queue -> real worker, with synthetic Drive/Sheet/store."""
from copy import deepcopy
from pathlib import Path
import time

import pytest
import requests

from catalog_platform import capture_bridge, worker
from catalog_platform.database import transaction
from catalog_platform.models import GenerationJob
from test_catalog_platform import setup, ORIGIN, studio
from test_woocommerce_api import publication
from test_woocommerce_colab import store

BASE = "/api/woocommerce/capture/"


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


def save(client, token):
    response = client.post("/api/save", json={"confirm": True, "woo_token": token}, headers=ORIGIN)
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
                              permalink="https://elrincondeasia.com/product/ramen/")
    result = review(client)
    assert (result["status"], result["name"], result["sku"], result["price"], result["store"]) == (
        status, "Ramen", "S1", "35.00", "https://elrincondeasia.com")
    assert not rows and all(c["method"] == "GET" for c in calls)
    publication = save(client, result["token"])
    assert publication["job_id"], publication
    assert len(rows) == 1 and all(c["method"] == "GET" for c in calls)
    with transaction() as db:
        payload = db.get(GenerationJob, publication["job_id"]).payload
        assert [i["id"] for i in payload["source"]["ARCHIVOS"]] == ["id-S1_1_hd.jpg"]
        assert "referencia" not in str(payload)
    job = run(client, publication["job_id"])
    assert job["status"] == "completed", job
    assert job["product_url"].startswith("https://elrincondeasia.com/")
    if status != "new":
        assert job["product_url"].endswith("/product/ramen/") and products["S1"]["id"] == 33
    product = products["S1"]
    assert product["status"] == "publish" and product["regular_price"] == "35.00"
    assert product["stock_quantity"] == 0 and product["manage_stock"]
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
    result = review(client)
    assert result["status"] == "draft"
    body = {"confirm": True, "token": result["token"]}
    retry = client.post(BASE + "retry", json=body, headers=ORIGIN)
    assert retry.status_code == 202, retry.text
    job_id = retry.json()["job"]["id"]
    assert client.post(BASE + "retry", json=body, headers=ORIGIN).json()["job"]["id"] == job_id
    completed = run(client, job_id)
    assert completed["status"] == "completed", completed
    assert len(rows) == len(products) == 1 and products["S1"]["status"] == "publish"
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


@pytest.mark.parametrize("existing", [False, True])
def test_only_one_variant_on_published_parent(capture, monkeypatch, existing):
    client, value, (calls, products, variants, _), rows = capture
    current = value["studio_draft"]
    current["product"].update(kind="Variable", parent_sku="RAMFULL", parent_name="Ramen",
                              attribute="Sabor", attribute_value="Chile")
    current["cover_token"] = "cover"
    value["family_covers"] = {"cover": dict(mode="Crear nuevo padre", title="Ramen", sku="S1",
        parent="RAMFULL", revision="capture1", path=current["references"][0])}
    products["RAMFULL"] = dict(id=12, sku="RAMFULL", type="variable", status="publish",
        attributes=[dict(name="Sabor", variation=True, options=["Limón", "Chile"] if existing else ["Limón"]),
                    dict(name="Marca", variation=False, options=["Original"])])
    if existing:
        variants["S1"] = dict(id=133, sku="S1", parent_id=12, status="draft",
                              attributes=[{"name": "Sabor", "option": "Chile"}])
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
    job = run(client, save(client, result["token"])["job_id"])
    assert job["status"] == "completed", job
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
