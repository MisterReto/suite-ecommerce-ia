"""Bounded private image delivery."""
from contextlib import closing, contextmanager
from datetime import datetime
from email.utils import format_datetime
import logging
import os
from pathlib import Path
import resource
import tempfile
import threading
import time

import anyio
import httpx
from fastapi import HTTPException
from google.auth.exceptions import GoogleAuthError
from googleapiclient.errors import HttpError
from httpx import AsyncClient
from starlette.datastructures import Headers
from starlette.responses import FileResponse, Response

from drive_service import MAX_IMAGE_BYTES

DOWNLOAD_SLOTS = anyio.Semaphore(2)
DOWNLOAD_CHUNK = 64 * 1024
DOWNLOAD_WAIT_SECONDS = 120
DOWNLOAD_SECONDS = 60
PREVIEW_SLOTS = threading.BoundedSemaphore(1)
log = logging.getLogger("uvicorn.error")


def rss_bytes():
    try:
        return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        return None


@contextmanager
def memory_operation(operation):
    """Process RSS, not exclusive operation allocation; never log IDs or credentials."""
    started, before = time.monotonic(), rss_bytes()
    log.info("image_memory operation=%s phase=start rss_bytes=%s", operation, before)
    try:
        yield
    finally:
        log.info("image_memory operation=%s phase=end rss_bytes=%s process_peak_kib=%s elapsed_ms=%d",
                 operation, rss_bytes(), resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                 int((time.monotonic() - started) * 1000))


class TemporaryImageResponse(FileResponse):
    async def __call__(self, scope, receive, send):
        # pathsend may defer opening the file until after this call returns.
        scope = {**scope, "extensions": {k: v for k, v in scope.get("extensions", {}).items()
                                         if k != "http.response.pathsend"}}
        try:
            await super().__call__(scope, receive, send)
        finally:
            Path(self.path).unlink(missing_ok=True)


def temporary_path():
    fd, path = tempfile.mkstemp(prefix="rincon_image_", suffix=".jpg", dir="/tmp")
    os.close(fd)  # mkstemp creates a private 0600 file.
    return path


def image_headers(download):
    headers = {"Cache-Control": "no-store"}
    if download:
        headers["Content-Disposition"] = "attachment; filename=imagen-rincon"
    return headers


def temporary_image(writer, *, media_type="image/jpeg", download=False):
    path = temporary_path()
    try:
        writer(path)
        return TemporaryImageResponse(path, media_type=media_type, headers=image_headers(download))
    except BaseException:
        Path(path).unlink(missing_ok=True)
        raise


class DriveImageResponse(Response):
    def __init__(self, drive_factory, file_id, *, media_type, download):
        super().__init__(media_type=media_type, headers=image_headers(download))
        self.drive_factory, self.file_id = drive_factory, file_id

    def prepare(self, refresh=False):
        # The SDK is only used for authorization and metadata. Close it before
        # opening the streaming connection, even if the client has left.
        with closing(self.drive_factory()) as drive:
            try:
                return drive.image_request(self.file_id, refresh=refresh)
            except PermissionError:
                raise HTTPException(404, "Imagen no disponible.") from None

    async def __call__(self, scope, receive, send):
        async def watch_disconnect(cancel_scope):
            while (await receive())["type"] != "http.disconnect":
                pass
            cancel_scope.cancel()

        started = False
        failure = None

        async def send_response(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(watch_disconnect, tasks.cancel_scope)
            try:
                with anyio.fail_after(DOWNLOAD_WAIT_SECONDS):
                    await DOWNLOAD_SLOTS.acquire()
                try:
                    with anyio.fail_after(DOWNLOAD_SECONDS), memory_operation("catalog_download"):
                        await self.transfer(scope, send_response)
                finally:
                    DOWNLOAD_SLOTS.release()
            except (TimeoutError, httpx.TimeoutException):
                failure = HTTPException(503, "La descarga tardó demasiado. Vuelve a intentarlo.",
                                        headers={"Retry-After": "3"})
            except (httpx.HTTPError, GoogleAuthError, ValueError):
                failure = HTTPException(502, "No se pudo descargar la imagen de Drive.")
            except HttpError as error:
                failure = (HTTPException(404, "Imagen no disponible.") if error.resp.status in {403, 404}
                           else HTTPException(502, "No se pudo descargar la imagen de Drive."))
            except Exception as error:
                failure = error
            finally:
                tasks.cancel_scope.cancel()
        if failure:
            if started and isinstance(failure, HTTPException):
                raise RuntimeError("La descarga de Drive se interrumpió.") from None
            raise failure

    async def transfer(self, scope, send):
        # A cancelled request waits for the current synchronous permission check
        # to close its SDK client before sharing the slot with another download.
        uri, auth_headers, info = await anyio.to_thread.run_sync(self.prepare)
        client = AsyncClient(timeout=httpx.Timeout(10, connect=5), follow_redirects=False)
        media = None
        try:
            request = client.build_request("GET", uri, headers=auth_headers)
            media = await client.send(request, stream=True)
            if media.status_code == 401:
                await media.aclose()
                uri, auth_headers, info = await anyio.to_thread.run_sync(self.prepare, True)
                request = client.build_request("GET", uri, headers=auth_headers)
                media = await client.send(request, stream=True)
            if media.status_code in {403, 404}:
                raise HTTPException(404, "Imagen no disponible.")
            media.raise_for_status()
            if media.status_code != 200 or media.headers.get("content-encoding", "identity") != "identity":
                raise ValueError("Respuesta de Drive inesperada.")
            length_header = media.headers.get("content-length") or info.get("size")
            length = int(length_header) if length_header is not None else None
            if length is not None and not 0 <= length <= MAX_IMAGE_BYTES:
                raise ValueError("La imagen supera 12 MB.")

            if etag := media.headers.get("etag") or info.get("md5Checksum"):
                self.headers["etag"] = etag if media.headers.get("etag") else f'"{etag}"'
            if modified := media.headers.get("last-modified"):
                self.headers["last-modified"] = modified
            elif modified := info.get("modifiedTime"):
                self.headers["last-modified"] = format_datetime(datetime.fromisoformat(modified), usegmt=True)
            self.headers["accept-ranges"] = "bytes"

            if length is None or "range" in Headers(scope=scope):
                # Preserve Starlette's single/multipart range and If-Range behavior.
                # Only these requests use a private file, under the same slot/size limit.
                await self.send_file(media, length, scope, send)
            else:
                self.headers["content-length"] = str(length)
                await send({"type": "http.response.start", "status": 200, "headers": self.raw_headers})
                if scope["method"] != "HEAD":
                    async for chunk in checked_chunks(media, length):
                        await send({"type": "http.response.body", "body": chunk, "more_body": True})
                await send({"type": "http.response.body", "body": b"", "more_body": False})
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    if media is not None:
                        await media.aclose()
                finally:
                    await client.aclose()

    async def send_file(self, media, length, scope, send):
        path = temporary_path()
        try:
            stream = await anyio.open_file(path, "wb")
            try:
                async for chunk in checked_chunks(media, length):
                    await stream.write(chunk)
            finally:
                with anyio.CancelScope(shield=True):
                    await stream.aclose()
            headers = {key: value for key, value in self.headers.items() if key != "content-length"}
            response = TemporaryImageResponse(path, headers=headers)
            # __call__ already watches the original receive channel.
            await response(scope, anyio.sleep_forever, send)
        finally:
            Path(path).unlink(missing_ok=True)


async def checked_chunks(media, expected):
    size = 0
    async for chunk in media.aiter_raw(DOWNLOAD_CHUNK):
        size += len(chunk)
        if size > (MAX_IMAGE_BYTES if expected is None else expected):
            raise ValueError("La imagen supera el tamaño permitido.")
        yield chunk
    if expected is not None and size != expected:
        raise ValueError("La descarga quedó incompleta.")


def drive_image(drive_factory, file_id, *, media_type, download=False):
    return DriveImageResponse(drive_factory, file_id, media_type=media_type, download=download)
