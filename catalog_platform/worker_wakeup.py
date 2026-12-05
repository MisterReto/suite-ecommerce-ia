"""Wake a free Render web worker for actual queued work; never keep it alive."""
# Aviso de arranque al worker gratuito mediante su health público, sin credenciales.
# Guía: docs/CODE_GUIDE.md; funciones y objetos: docs/FUNCTION_INDEX.md.

import logging
import os
import re
import threading
import time
from urllib.parse import urlsplit
import requests

log = logging.getLogger("rincon.worker-wakeup")
_lock = threading.Lock()
_pending = False
_last_attempt = float("-inf")
# Cover Render's cold-start window with short, separate requests.
WAKE_DELAYS = (0, 5, 10, 20, 30)
WAKE_TIMEOUT = (2, 5)


# Valida el origen HTTPS onrender.com del worker antes de construir la URL de salud.
def health_url():
    origin = os.getenv("IMAGE_WORKER_ORIGIN", "").rstrip("/")
    if not origin:
        return None
    value = urlsplit(origin)
    if (
        value.scheme != "https"
        or not re.fullmatch(r"[a-z0-9][a-z0-9-]*\.onrender\.com", value.netloc)
        or value.path or value.query or value.fragment
    ):
        raise RuntimeError("IMAGE_WORKER_ORIGIN debe ser el origen HTTPS onrender.com del worker.")
    return origin + "/service-health"


# Indica si hay un worker gratuito configurado que pueda recibir el aviso de arranque.
def configured():
    try:
        return bool(health_url()) and os.getenv("GENERATION_QUEUE_BACKEND") == "rq"
    except (ValueError, RuntimeError):
        return False


# Agrupa avisos concurrentes de trabajos confirmados en un hilo de arranque.
def notify():
    """Coalesce cold starts in a daemon; accepted HTTP requests do not wait."""
    global _pending, _last_attempt
    if not configured():
        return False
    with _lock:
        if _pending or time.monotonic() - _last_attempt < 30:
            return False
        _pending = True
        _last_attempt = time.monotonic()
    try:
        threading.Thread(target=_wake, name="image-worker-wakeup", daemon=True).start()
    except RuntimeError:
        with _lock:
            _pending = False
        log.warning("Wake pendiente; el trabajo permanece guardado en SQL.")
        return False
    return True


def confirmed_ready(response):
    if response.status_code != 200:
        return False
    if (response.headers.get("Content-Type", "").split(";", 1)[0] != "application/json"
            or response.headers.get("Transfer-Encoding")):
        return False
    try:
        if not 0 < int(response.headers.get("Content-Length", 0)) <= 512:
            return False
        health = response.json()
    except ValueError:
        return False
    return (isinstance(health, dict) and health.get("ok") is True
            and health.get("role") == "image-worker" and health.get("backend") == "rq")


# Los reintentos consultan solo la salud; los IDs ya están en Redis o en la bandeja SQL.
def _wake():
    global _pending
    try:
        # Retry public GETs during a cold start, never the queued operation itself.
        url = health_url()
        if not url:
            return
        for delay in WAKE_DELAYS:
            if delay:
                time.sleep(delay)
            try:
                with requests.get(url, timeout=WAKE_TIMEOUT, allow_redirects=False, stream=True) as response:
                    if confirmed_ready(response):
                        return
                    if response.status_code not in {200, 429, 500, 502, 503, 504}:
                        break
            except requests.RequestException:
                pass
        log.warning("Worker pendiente de arranque; el trabajo permanece en SQL.")
    except (requests.RequestException, ValueError, RuntimeError):
        log.warning("No se pudo despertar el worker; el trabajo permanece en SQL.")
    finally:
        with _lock:
            _pending = False
