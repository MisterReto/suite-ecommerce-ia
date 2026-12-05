"""RQ delivery/priority tests use isolated Redis emulation; providers remain controlled."""
import importlib
import os
import threading
from concurrent.futures import ThreadPoolExecutor
import pytest
import requests
from unittest.mock import Mock

import fakeredis
from rq import SimpleWorker
from rq.serializers import JSONSerializer
from rq.timeouts import TimerDeathPenalty
from sqlalchemy import select

from catalog_platform import redis_broker, worker, worker_wakeup
from catalog_platform.database import transaction
from catalog_platform.models import GenerationJob, uid
from test_woocommerce_api import publication, preview, submit
from test_catalog_platform import setup
from test_woocommerce_colab import store

PUBLISH_ONE = redis_broker.publish_one


class ControlledWorker(SimpleWorker):
    death_penalty_class = TimerDeathPenalty


def test_rq_delivers_only_id_and_consumes_publication_once(publication, monkeypatch):
    client, value, (calls, products, *_) = publication
    connection = fakeredis.FakeRedis(version=(7, 0))
    monkeypatch.setattr(redis_broker, "connection", lambda: connection)
    monkeypatch.setattr(redis_broker, "QUEUE_NAME", "test-images-" + uid())
    monkeypatch.setattr(redis_broker, "PUBLICATION_QUEUE_NAME", "test-publication-" + uid())
    # Restore the real outbox delivery implementation, replaced by the HTTP-only fixture.
    from catalog_platform import redis_broker as broker
    monkeypatch.setattr(broker, "connection", lambda: connection)
    monkeypatch.setattr(broker, "QUEUE_NAME", "test-images-" + uid())
    monkeypatch.setattr(broker, "PUBLICATION_QUEUE_NAME", "test-publication-" + uid())
    monkeypatch.setattr(broker, "publish_one", PUBLISH_ONE)
    result = submit(client, preview(client))
    assert result.status_code == 202, result.text
    job_id = result.json()["job"]["id"]
    publication_queue = broker.rq_queue("woocommerce_export")
    assert publication_queue.count == 1 and broker.rq_queue().count == 0
    assert list(publication_queue.jobs[0].args) == [job_id]
    assert "test-read-write-secret" not in publication_queue.jobs[0].data.decode()
    wake = Mock(side_effect=requests.Timeout)
    monkeypatch.setattr(worker_wakeup.requests, "get", wake)
    monkeypatch.setattr(worker_wakeup, "WAKE_DELAYS", (0, 0, 0))
    worker_wakeup._wake()
    assert wake.call_count == 3
    assert publication_queue.job_ids == ["rincon-" + job_id]
    assert all(call["method"] == "GET" for call in calls)
    ControlledWorker([broker.rq_queue(), publication_queue], connection=connection,
                     serializer=JSONSerializer).work(burst=True, logging_level="WARNING")
    assert set(products) == {"S1"}
    with transaction() as db:
        assert db.get(GenerationJob, job_id).status == "completed"
    writes = [call for call in calls if call["method"] != "GET"]
    worker_wakeup._wake()
    worker.execute_job(job_id)
    assert len(products) == 1
    assert writes and [call for call in calls if call["method"] != "GET"] == writes


def test_worker_queue_order_preserves_image_priority(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://test-only.invalid")
    from catalog_platform import rq_settings
    importlib.reload(rq_settings)
    assert rq_settings.QUEUES == [redis_broker.QUEUE_NAME, redis_broker.PUBLICATION_QUEUE_NAME]

def test_no_checked_out_connection_during_store_http(publication, monkeypatch):
    from catalog_platform.database import engine_for
    client, _, (_, products, *_) = publication
    job_id = submit(client, preview(client)).json()["job"]["id"]
    engine = engine_for(os.environ["DATABASE_URL"])
    request = requests.Session.request
    counts = []

    def observe(*args, **kwargs):
        counts.append(engine.pool.checkedout())
        return request(*args, **kwargs)

    monkeypatch.setattr(requests.Session, "request", observe)
    worker.execute_job(job_id)
    assert set(products) == {"S1"}
    assert counts and max(counts) == 0


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="Requires concurrent PostgreSQL claims")
def test_family_and_variant_have_one_active_claim_across_workers(publication):
    from catalog_platform import queue
    client, _, (_, products, variations, _) = publication
    from test_catalog_platform import ORIGIN
    ids = []
    for kind, sku in [("family", "FAMILIA"), ("variant", "V1")]:
        review = client.post("/api/woocommerce/preview", headers=ORIGIN, json={
            "selection": {"kind": kind, "sku": sku},
            "options": {"images": False, "allow_published_family": True}})
        ids.append(submit(client, review.json()).json()["job"]["id"])
    barrier = threading.Barrier(2)
    def claim(job_id):
        barrier.wait(timeout=5)
        return queue.claim(job_id, job_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(claim, ids))
    assert sum(bool(claimed) for claimed in claims) == 1
    holder = next(claimed for claimed in claims if claimed)
    waiting = next(job_id for job_id in ids if job_id != holder["id"])
    # Simulate abrupt worker loss after claim, before the first remote write.
    with transaction() as db:
        db.get(GenerationJob, holder["id"]).lease_until = 0
    redis_broker.reconcile()
    for job_id in (holder["id"], waiting):
        worker.execute_job(job_id)
        worker.execute_job(job_id)
    assert len(products) == 1 and set(variations) == {"V1", "V2"}
    with transaction() as db:
        assert all(db.get(GenerationJob, job_id).status == "completed" for job_id in ids)
