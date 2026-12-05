"""Free Render cold starts and empty-schema safety; no live provider or spend."""

from concurrent.futures import ThreadPoolExecutor
import base64
from pathlib import Path
import os
import signal
import subprocess
import sys
import threading
import time
from unittest.mock import Mock
import pytest
import requests
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import inspect, select, text
from sqlalchemy.engine import make_url
from catalog_platform import queue, redis_broker, redis_worker, worker_wakeup, worker_web
from catalog_platform.database import engine_for, transaction
from catalog_platform.initialize import initialize_empty_database
from catalog_platform.models import Base, GenerationJob, WorkerHeartbeat, uid
from test_catalog_platform import setup, create, reference, fake_provider, ORIGIN
from test_stabilization import redis_mode, consume


def test_render_generated_standard_base64_key_is_valid_fernet(monkeypatch):
    from catalog_platform.security import seal, unseal
    key = base64.b64encode(bytes([251, 255]) * 16).decode()
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", key)
    assert unseal(seal({"provider": "test"})) == {"provider": "test"}


def test_render_frontend_callback_is_derived_without_changing_explicit_callback(monkeypatch):
    from catalog_platform.render_config import configure_redirect
    monkeypatch.delenv("GOOGLE_REDIRECT_URI", raising=False)
    monkeypatch.setenv("GOOGLE_REDIRECT_BASE", "https://rincon-frontend.onrender.com/")
    configure_redirect()
    assert os.environ["GOOGLE_REDIRECT_URI"] == "https://rincon-frontend.onrender.com/auth/callback"
    monkeypatch.setenv("GOOGLE_REDIRECT_URI", "https://previous.example/auth/callback")
    configure_redirect()
    assert os.environ["GOOGLE_REDIRECT_URI"] == "https://previous.example/auth/callback"


def test_render_callback_never_uses_untrusted_origin(monkeypatch):
    from catalog_platform.render_config import configure_redirect
    monkeypatch.delenv("GOOGLE_REDIRECT_URI", raising=False)
    monkeypatch.setenv("GOOGLE_REDIRECT_BASE", "https://rincon.onrender.com@evil.example")
    with pytest.raises(RuntimeError, match="origen HTTPS"):
        configure_redirect()
    assert not os.getenv("GOOGLE_REDIRECT_URI")


def test_worker_http_has_health_only_and_no_sensitive_values(monkeypatch):
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", "secret-key-do-not-expose")
    monkeypatch.setenv("DATABASE_URL", "secret-db-url-do-not-expose")
    ready = threading.Event()
    server = worker_web.health_server(ready, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    try:
        with requests.get(origin + "/service-health", timeout=3) as response:
            assert response.status_code == 503
        ready.set()
        with requests.get(origin + "/service-health", timeout=3) as response:
            assert response.status_code == 200
            assert response.json()["role"] == "image-worker"
            assert "secret" not in response.text
            assert response.headers["Cache-Control"] == "no-store"
        assert requests.get(origin + "/api/generate", timeout=3).status_code == 404
        assert requests.post(origin + "/service-health", json={"job_id": "arbitrary"}, timeout=3).status_code == 501
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=3)


def test_health_module_never_loads_the_image_runtime():
    code = "import sys; import catalog_platform.worker_web; assert 'studio_api' not in sys.modules; assert 'creative_pipeline' not in sys.modules; assert 'PIL' not in sys.modules"
    subprocess.run([sys.executable, "-c", code], check=True, timeout=10)


@pytest.mark.parametrize("origin", [
    "http://rincon-worker.onrender.com", "https://evil.example", "https://onrender.com",
    "https://rincon.onrender.com@evil.example", "https://user:password@rincon.onrender.com",
    "https://rincon.onrender.com:443", "https://rincon.onrender.com/path",
    "https://rincon.onrender.com?secret=yes", "https://rincon.onrender.com#fragment",
    "https://rincon.onrender.com\nevil.example",
])
def test_worker_wakeup_rejects_untrusted_origins(monkeypatch, origin):
    monkeypatch.setenv("IMAGE_WORKER_ORIGIN", origin)
    monkeypatch.setenv("GENERATION_QUEUE_BACKEND", "rq")
    assert not worker_wakeup.configured()


def test_worker_wakeup_does_not_send_secrets_or_follow_redirects(monkeypatch):
    monkeypatch.setenv("IMAGE_WORKER_ORIGIN", "https://rincon-worker.onrender.com/")
    response = Mock(status_code=302)
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=None)
    get = Mock(return_value=response)
    monkeypatch.setattr(worker_wakeup.requests, "get", get)
    worker_wakeup._wake()
    get.assert_called_once_with("https://rincon-worker.onrender.com/service-health",
                                timeout=(2, 5), allow_redirects=False, stream=True)


def test_worker_wakeup_is_async_and_coalesces_cold_starts(monkeypatch):
    monkeypatch.setenv("IMAGE_WORKER_ORIGIN", "https://rincon-worker.onrender.com")
    monkeypatch.setenv("GENERATION_QUEUE_BACKEND", "rq")
    monkeypatch.setattr(worker_wakeup, "_pending", False)
    monkeypatch.setattr(worker_wakeup, "_last_attempt", -60)
    thread = Mock()
    factory = Mock(return_value=thread)
    monkeypatch.setattr(worker_wakeup.threading, "Thread", factory)
    assert worker_wakeup.notify()
    assert not worker_wakeup.notify()
    thread.start.assert_called_once()
    assert factory.call_args.kwargs["daemon"] is True


def test_failed_wakeup_is_safe_and_can_be_retried(monkeypatch, caplog):
    monkeypatch.setenv("IMAGE_WORKER_ORIGIN", "https://rincon-worker.onrender.com")
    get = Mock(side_effect=requests.Timeout("secret-response"))
    monkeypatch.setattr(worker_wakeup.requests, "get", get)
    sleep = Mock()
    monkeypatch.setattr(worker_wakeup.time, "sleep", sleep)
    monkeypatch.setattr(worker_wakeup, "_pending", True)
    worker_wakeup._wake()
    assert not worker_wakeup._pending
    assert get.call_count == 5
    assert [call.args[0] for call in sleep.call_args_list] == [5, 10, 20, 30]
    assert "permanece en SQL" in caplog.text and "secret-response" not in caplog.text


def test_worker_wakeup_retries_readiness_until_cold_start_finishes(monkeypatch):
    monkeypatch.setenv("IMAGE_WORKER_ORIGIN", "https://rincon-worker.onrender.com")
    responses = []
    for status, mime, ok in ((503, "application/json", False), (200, "text/html", False),
                             (200, "application/json", True)):
        response = Mock(status_code=status, headers={"Content-Type": mime, "Content-Length": "72"})
        response.json.return_value = {"ok": ok, "role": "image-worker", "backend": "rq"}
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=None)
        responses.append(response)
    get = Mock(side_effect=[requests.Timeout(), *responses])
    monkeypatch.setattr(worker_wakeup.requests, "get", get)
    monkeypatch.setattr(worker_wakeup.time, "sleep", Mock())
    worker_wakeup._wake()
    assert get.call_count == 4
    responses[1].json.assert_not_called()
    assert all(call.kwargs == {"timeout": (2, 5), "allow_redirects": False, "stream": True}
               for call in get.call_args_list)
    assert not worker_wakeup._pending


def test_thread_start_failure_does_not_fail_an_accepted_sql_job(monkeypatch):
    monkeypatch.setenv("IMAGE_WORKER_ORIGIN", "https://rincon-worker.onrender.com")
    monkeypatch.setenv("GENERATION_QUEUE_BACKEND", "rq")
    monkeypatch.setattr(worker_wakeup, "_pending", False)
    monkeypatch.setattr(worker_wakeup, "_last_attempt", -60)
    thread = Mock()
    thread.start.side_effect = RuntimeError("thread limit")
    monkeypatch.setattr(worker_wakeup.threading, "Thread", Mock(return_value=thread))
    assert not worker_wakeup.notify()
    assert not worker_wakeup._pending


def test_rollback_never_wakes_worker_but_committed_job_does(setup, monkeypatch):
    _, value, _ = setup
    calls = Mock()
    monkeypatch.setattr(worker_wakeup, "notify", calls.notify)
    monkeypatch.setattr(redis_broker, "publish_committed", calls.publish)
    with pytest.raises(ValueError):
        with transaction() as db:
            job = GenerationJob(tenant_id=value["platform_tenant"], actor=value["email"], request_key=uid(), payload={})
            db.add(job); queue.dispatch(db, job)
            raise ValueError("rollback")
    assert calls.mock_calls == []
    with transaction() as db:
        job = GenerationJob(tenant_id=value["platform_tenant"], actor=value["email"], request_key=uid(), payload={})
        db.add(job); queue.dispatch(db, job); job_id = job.id
    assert [call[0] for call in calls.mock_calls] == ["publish", "notify"]
    calls.publish.assert_called_once_with({job_id})
    with transaction() as db:
        assert db.get(GenerationJob, job_id).status == "queued"


def test_dormant_worker_accepts_exactly_one_job_then_consumes_once(redis_mode, monkeypatch):
    client, value, _ = redis_mode
    monkeypatch.setenv("IMAGE_WORKER_ORIGIN", "https://rincon-worker.onrender.com")
    notify = Mock()
    monkeypatch.setattr(worker_wakeup, "notify", notify)
    with transaction() as db:
        for beat in db.scalars(select(WorkerHeartbeat)):
            beat.updated = 0
    status = client.get("/api/platform/status").json()
    assert status["ready"] and status["worker_can_queue"] and not status["worker_ready"]
    notify.assert_not_called()  # A read of an idle catalog is not a keepalive.
    product = create(client); reference(client, product)
    maker, _ = fake_provider(monkeypatch)
    data = {"product_ids": [product["id"]], "slots": ["1_hd"]}
    quote = client.post("/api/platform/generation/estimate", json=data, headers=ORIGIN).json()
    data.update(confirm=True, request_key=uid(), estimate_token=quote["estimate_token"])
    first = client.post("/api/platform/generation/jobs", json=data, headers=ORIGIN)
    assert first.status_code == 202, first.text
    job_id = first.json()["jobs"][0]["id"]
    replay = client.post("/api/platform/generation/jobs", json=data, headers=ORIGIN)
    assert replay.json()["jobs"][0]["id"] == job_id
    assert maker.call_count == 0 and notify.called
    assert redis_broker.rq_queue().count == 1
    get = Mock(side_effect=requests.Timeout)
    monkeypatch.setattr(worker_wakeup.requests, "get", get)
    monkeypatch.setattr(worker_wakeup, "WAKE_DELAYS", (0, 0, 0))
    worker_wakeup._wake()
    assert get.call_count == 3 and maker.call_count == 0
    assert redis_broker.rq_queue().job_ids == ["rincon-" + job_id]
    consume()
    assert maker.call_count == 1
    consume()
    assert maker.call_count == 1


def test_unavailable_redis_and_worker_preserve_accepted_sql_job(setup, monkeypatch):
    client, value, _ = setup
    monkeypatch.setenv("GENERATION_QUEUE_BACKEND", "rq")
    monkeypatch.setenv("IMAGE_WORKER_ORIGIN", "https://rincon-worker.onrender.com")
    monkeypatch.setattr(redis_broker, "reachable", lambda: False)
    monkeypatch.setattr(redis_broker, "publish_one", Mock(side_effect=RedisConnectionError()))
    notify = Mock()
    monkeypatch.setattr(worker_wakeup, "notify", notify)
    product = create(client); reference(client, product)
    data = {"product_ids": [product["id"]], "slots": ["1_hd"]}
    quote = client.post("/api/platform/generation/estimate", json=data, headers=ORIGIN).json()
    data.update(confirm=True, request_key=uid(), estimate_token=quote["estimate_token"])
    result = client.post("/api/platform/generation/jobs", json=data, headers=ORIGIN)
    assert result.status_code == 202, result.text
    with transaction() as db:
        assert db.get(GenerationJob, result.json()["jobs"][0]["id"]).status == "queued"
    client.get("/api/platform/status")
    assert notify.call_count == 2  # Actual queued work permits a wake retry.
    client.cookies.clear(); notify.reset_mock()
    client.get("/api/platform/status")
    notify.assert_not_called()


@pytest.fixture
def empty_database(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("INITIALIZE_EMPTY_DATABASE", "true")
    postgres_url = os.getenv("TEST_DATABASE_URL")
    if not postgres_url:
        url = "sqlite:///" + str(tmp_path / "empty.db")
        monkeypatch.setenv("DATABASE_URL", url)
        yield engine_for(url)
        return
    # Only create/drop our own disposable schema, never existing test tables.
    schema = "rincon_empty_test_" + uid().replace("-", "")
    original = engine_for(postgres_url)
    with original.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    url = make_url(postgres_url).update_query_dict({"options": "-csearch_path=" + schema}).render_as_string(hide_password=False)
    monkeypatch.setenv("DATABASE_URL", url)
    engine = engine_for(url)
    try:
        yield engine
    finally:
        engine.dispose()
        with original.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


def test_empty_database_opt_in_and_idempotent_schema(empty_database, monkeypatch):
    monkeypatch.delenv("INITIALIZE_EMPTY_DATABASE")
    assert not initialize_empty_database()
    assert inspect(empty_database).get_table_names() == []
    monkeypatch.setenv("INITIALIZE_EMPTY_DATABASE", "true")
    assert initialize_empty_database()
    assert set(inspect(empty_database).get_table_names()) == set(Base.metadata.tables)
    assert not initialize_empty_database()


def test_existing_foreign_database_is_rejected_without_ddl(empty_database):
    with empty_database.begin() as connection:
        connection.execute(text("CREATE TABLE existing_inventory (sku VARCHAR(40))"))
        connection.execute(text("INSERT INTO existing_inventory VALUES ('KEEP-ME')"))
    with pytest.raises(RuntimeError, match="no está vacía"):
        initialize_empty_database()
    assert inspect(empty_database).get_table_names() == ["existing_inventory"]
    with empty_database.connect() as connection:
        assert connection.execute(text("SELECT sku FROM existing_inventory")).scalar() == "KEEP-ME"


def test_existing_incomplete_platform_schema_is_not_changed(empty_database):
    assert initialize_empty_database()
    with empty_database.begin() as connection:
        connection.execute(text("ALTER TABLE rincon_generation_jobs DROP COLUMN message"))
    with pytest.raises(RuntimeError, match="está incompleto"):
        initialize_empty_database()
    assert "message" not in {column["name"] for column in inspect(empty_database).get_columns("rincon_generation_jobs")}


def test_concurrent_postgres_empty_initialization_is_serialized(empty_database):
    if empty_database.dialect.name != "postgresql":
        pytest.skip("Concurrent DDL is verified on the dedicated CI PostgreSQL service")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: initialize_empty_database(), [1, 2]))
    assert sorted(results) == [False, True]
    assert set(inspect(empty_database).get_table_names()) == set(Base.metadata.tables)


def test_rq_supervisor_backs_off_idle_sql_and_recovers(monkeypatch):
    from types import SimpleNamespace
    from redis.exceptions import ConnectionError
    from catalog_platform import redis_worker

    clock = [0]
    scans, beats = [], []
    stopped = Mock()
    stopped.is_set.side_effect = lambda: clock[0] >= 1800
    stopped.wait.side_effect = lambda delay: clock.__setitem__(0, clock[0] + delay)
    def reconcile():
        scans.append(clock[0])
        if len(scans) == 1:
            raise ConnectionError("isolated outage")
        return 0

    redis = Mock()
    redis.set.side_effect = lambda *args, **kwargs: beats.append(clock[0])
    monkeypatch.setattr(redis_worker, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(redis_broker, "reconcile", reconcile)
    monkeypatch.setattr(redis_broker, "connection", lambda: redis)
    monkeypatch.setattr(redis_worker, "consumer_ready", lambda _: True)
    pool, ready = Mock(), Mock()
    pool.poll.return_value = None
    redis_worker.supervise(pool, stopped, ready)
    ready.clear.assert_called_once()
    assert ready.set.called and scans[:3] == [0, 5, 15]
    assert max(b - a for a, b in zip(scans, scans[1:])) == 600
    assert max(b - a for a, b in zip(beats, beats[1:])) == 30


def test_rq_registration_health_and_job_recover_across_restart(redis_mode, monkeypatch):
    monkeypatch.setattr(redis_broker, "PUBLICATION_QUEUE_NAME", "rincon-test-wc-" + uid())
    image_queue, wc_queue = redis_broker.rq_queue(), redis_broker.rq_queue("woocommerce_export")
    ready = threading.Event()
    server = worker_web.health_server(ready, 0)
    http_thread = threading.Thread(target=server.serve_forever, daemon=True)
    http_thread.start()
    url = f"http://127.0.0.1:{server.server_port}/service-health"

    def probe(expected):
        with requests.get(url, timeout=3, stream=True) as response:
            assert worker_wakeup.confirmed_ready(response) is expected

    try:
        for target in (image_queue, wc_queue):
            probe(False)
            job = target.enqueue("operator.add", 19, 23)
            pool = subprocess.Popen(
                [str(Path(sys.executable).with_name("rq")), "worker-pool",
                 "--config", "catalog_platform.rq_settings", "--serializer", "json",
                 "--num-workers", "1", "--logging-level", "WARNING",
                 image_queue.name, wc_queue.name],
                start_new_session=True,
            )
            stopped = threading.Event()
            check = threading.Thread(target=redis_worker.supervise, args=(pool, stopped, ready), daemon=True)
            check.start()
            try:
                assert ready.wait(15)
                probe(True)
                deadline = time.monotonic() + 10
                while not job.is_finished and time.monotonic() < deadline:
                    time.sleep(0.1)
                assert job.return_value() == 42
                assert redis_worker.consumer_ready(pool)
            finally:
                stopped.set()
                check.join(timeout=5)
                ready.clear()
                if pool.poll() is None:
                    os.killpg(pool.pid, signal.SIGTERM)
                pool.wait(timeout=10)
            assert not redis_worker.consumer_ready(pool)
    finally:
        server.shutdown()
        server.server_close()
        http_thread.join(timeout=3)
        wc_queue.delete(delete_jobs=True)
