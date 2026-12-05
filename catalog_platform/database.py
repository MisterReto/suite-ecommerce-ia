"""Transactional PostgreSQL and post-commit delivery; no implicit data migrations."""
# Transacciones PostgreSQL y publicación de IDs de trabajos después del commit.
# Guía: docs/CODE_GUIDE.md; funciones y objetos: docs/FUNCTION_INDEX.md.

from contextlib import contextmanager
from functools import lru_cache
import os
from sqlalchemy import create_engine, event, exc
from sqlalchemy.orm import Session


# Indica si existe una dirección de base de datos configurada.
def configured():
    return bool(os.getenv("DATABASE_URL"))


# Reutiliza un pool pequeño y rechaza conexiones heredadas por fork; SQLite queda reservado a
# pruebas.
@lru_cache(maxsize=2)
def engine_for(url):
    if url.startswith(("postgres://", "postgresql://")):
        url = "postgresql+psycopg://" + url.split("://", 1)[1]
    if not url.startswith("postgresql+psycopg://") and os.getenv("APP_ENV") != "test":
        raise RuntimeError(
            "El catálogo operativo requiere PostgreSQL. SQLite solo se permite en pruebas."
        )
    options = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        options["connect_args"] = {"check_same_thread": False}
    else:
        options.update(
            pool_size=3,
            pool_use_lifo=True,
            max_overflow=2,
            pool_timeout=15,
            connect_args={"connect_timeout": 10},
        )
    engine = create_engine(url, **options)

    # Registra el PID propietario de cada conexión SQL nueva.
    @event.listens_for(engine, "connect")
    def mark_process(connection, record):
        record.info["pid"] = os.getpid()

    # Obliga al proceso hijo RQ a abrir su propio socket SQL en lugar de usar el del
    # supervisor.
    @event.listens_for(engine, "checkout")
    def require_own_connection(connection, record, proxy):
        # RQ forks jobs. A child must open its own socket, leaving the parent's
        # connection and psycopg prepared statements untouched.
        if record.info.get("pid") != os.getpid():
            record.dbapi_connection = proxy.dbapi_connection = None
            raise exc.DisconnectionError("Conexión SQL heredada; abrir una propia.")

    return engine


# Confirma o revierte la operación completa; despierta al worker y entrega IDs a Redis solo
# después del commit.
@contextmanager
def transaction():
    url = os.getenv("DATABASE_URL", "")
    if not url:
        raise RuntimeError("Configura DATABASE_URL para activar el catálogo maestro.")
    with Session(engine_for(url), expire_on_commit=False) as db:
        with db.begin():
            yield db
        # Explicitly requested deliveries occur only after SQL committed. SQL is
        # the outbox: a Redis outage cannot erase an accepted job.
        ids = db.info.get("dispatch_ids", ())
        if ids:
            from .worker_wakeup import notify
            from .redis_broker import publish_committed

            publish_committed(ids)
            # If delivery failed, the SQL outbox can still be recovered on wake.
            notify()
