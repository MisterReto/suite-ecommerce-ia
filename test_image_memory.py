"""Real file/ASGI/concurrency tests; no network or paid image generation."""
import asyncio
from functools import partial
import io
from pathlib import Path
import stat
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import httpx
import pytest
from fastapi import HTTPException
from PIL import Image

from catalog_platform import image_delivery
from catalog_platform.image_delivery import drive_image, temporary_image
from product_capture import ProductCapture
from test_catalog_platform import setup, create, reference


def deliver(response, failure=None, headers=()):
    messages = []
    async def send(message):
        if failure and message["type"] == "http.response.body":
            raise failure
        messages.append(message)
    async def receive():
        await asyncio.Event().wait()
    asyncio.run(response({"type": "http", "method": "GET", "headers": headers,
        "asgi": {"spec_version": "2.4"},
        "extensions": {"http.response.pathsend": {}}}, receive, send))
    return messages


@pytest.mark.parametrize("failure", [None, OSError("disconnected"), asyncio.CancelledError()])
def test_temporary_response_removes_private_file_even_when_send_fails(failure):
    payload = b"x" * 200000
    response = temporary_image(lambda path: Path(path).write_bytes(payload), download=True)
    path = Path(response.path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-disposition"] == "attachment; filename=imagen-rincon"
    if failure:
        with pytest.raises(type(failure)):
            deliver(response, failure)
    else:
        messages = deliver(response)
        assert b"".join(m.get("body", b"") for m in messages) == payload
        assert max(len(m.get("body", b"")) for m in messages) <= 65536
    assert not path.exists()


def test_asgi_disconnect_cleans_up():
    response = temporary_image(lambda p: Path(p).write_bytes(b"x" * 200000))
    async def send(message):
        await asyncio.sleep(0)
    async def receive():
        return {"type": "http.disconnect"}
    asyncio.run(response({"type": "http", "method": "GET", "headers": [],
                          "asgi": {"spec_version": "2.0"}}, receive, send))
    assert not Path(response.path).exists()


def test_failed_download_removes_partial_file():
    paths = []
    def write(path):
        paths.append(Path(path))
        Path(path).write_bytes(b"partial")
        raise ValueError("forbidden")
    with pytest.raises(ValueError):
        temporary_image(write)
    assert paths and not paths[0].exists()


def test_ranges_cleanup_and_distinct_paths():
    a = temporary_image(lambda p: Path(p).write_bytes(b"abcdef"))
    b = temporary_image(lambda p: Path(p).write_bytes(b"ghijkl"))
    assert a.path != b.path
    messages = deliver(a, headers=[(b"range", b"bytes=1-3")])
    assert messages[0]["status"] == 206
    assert b"".join(m.get("body", b"") for m in messages) == b"bcd"
    deliver(b)
    assert not Path(a.path).exists() and not Path(b.path).exists()


def drive_source(monkeypatch, handler):
    monkeypatch.setattr(image_delivery, "AsyncClient",
                        partial(httpx.AsyncClient, transport=httpx.MockTransport(handler)))
    return Mock(side_effect=lambda: SimpleNamespace(
        image_request=lambda file_id, refresh=False: (
            f"https://drive.example.test/{file_id}", {"X-Test-Refresh": str(refresh)}, {}),
        close=Mock(),
    ))


@pytest.mark.parametrize("requested,status,body", [
    ((), 200, b"0123456789" * 20000),
    (((b"range", b"bytes=1-3"),), 206, b"123"),
    (((b"range", b"bytes=1-3"), (b"if-range", b'"old"')), 200, b"0123456789" * 20000),
])
def test_drive_response_headers_and_range(monkeypatch, requested, status, body):
    payload = b"0123456789" * 20000
    origin_headers = {"Content-Length": str(len(payload)), "ETag": '"fresh"',
                      "Last-Modified": "Thu, 03 Dec 2026 12:00:00 GMT"}
    factory = drive_source(monkeypatch, lambda _: httpx.Response(
        200, headers=origin_headers, stream=httpx.ByteStream(payload)))
    create_path = Mock(wraps=image_delivery.temporary_path)
    monkeypatch.setattr(image_delivery, "temporary_path", create_path)
    paths = set(Path("/tmp").glob("rincon_image_*"))
    response = drive_image(factory, "image", media_type="image/png", download=True)
    messages = deliver(response, headers=requested)
    headers = dict(messages[0]["headers"])
    assert messages[0]["status"] == status
    assert headers[b"content-type"] == b"image/png"
    assert headers[b"content-length"] == str(len(body)).encode()
    assert headers[b"cache-control"] == b"no-store"
    assert headers[b"content-disposition"] == b"attachment; filename=imagen-rincon"
    assert headers[b"accept-ranges"] == b"bytes"
    assert headers[b"etag"] == b'"fresh"'
    assert headers[b"last-modified"] == b"Thu, 03 Dec 2026 12:00:00 GMT"
    assert b"".join(m.get("body", b"") for m in messages) == body
    assert max(len(m.get("body", b"")) for m in messages) <= 65536
    assert create_path.call_count == bool(requested)
    assert set(Path("/tmp").glob("rincon_image_*")) == paths


@pytest.mark.parametrize("stall", ["upstream", "downstream"])
def test_download_slots_cover_upstream_and_slow_clients(monkeypatch, stall):
    async def scenario():
        reached = [asyncio.Event() for _ in range(4)]
        disconnected = [asyncio.Event() for _ in range(4)]
        closed = set()

        class Source(httpx.AsyncByteStream):
            def __init__(self, idx):
                self.idx = idx

            async def __aiter__(self):
                if stall == "upstream" and self.idx < 2:
                    reached[self.idx].set()
                    await asyncio.Event().wait()
                yield b"x" * 65536

            async def aclose(self):
                closed.add(self.idx)

        factory = drive_source(monkeypatch, lambda request: httpx.Response(
            200, headers={"Content-Length": "65536"}, stream=Source(int(request.url.path[1:]))))

        async def fetch(idx):
            async def receive():
                await disconnected[idx].wait()
                return {"type": "http.disconnect"}

            async def send(message):
                if message.get("body"):
                    reached[idx].set()
                    if stall == "downstream" and idx < 2:
                        await asyncio.Event().wait()

            response = drive_image(factory, str(idx), media_type="image/jpeg")
            await response({"type": "http", "method": "GET", "headers": [],
                            "asgi": {"spec_version": "2.4"}}, receive, send)

        async with asyncio.timeout(5):
            first, second = [asyncio.create_task(fetch(idx)) for idx in range(2)]
            await asyncio.gather(reached[0].wait(), reached[1].wait())
            waiting = asyncio.create_task(fetch(2))
            await asyncio.sleep(0)
            assert factory.call_count == 2
            disconnected[2].set()
            await waiting
            assert factory.call_count == 2
            third = asyncio.create_task(fetch(3))
            disconnected[0].set()
            await first
            await third
            assert reached[3].is_set()
            assert closed == {0, 3}
            disconnected[1].set()
            await second
            assert closed == {0, 1, 3}
            assert factory.call_count == 3

    asyncio.run(scenario())


@pytest.mark.parametrize("fmt,orientation", [("JPEG", 1), ("JPEG", 6), ("PNG", 1)])
def test_preview_uses_bounded_disk_download_preserving_orientation(monkeypatch, fmt, orientation):
    import product_capture
    raw = io.BytesIO()
    with Image.new("RGB", (2400, 1600), "red") as source:
        exif = Image.Exif(); exif[274] = orientation
        source.save(raw, fmt, exif=exif)
    class Download:
        def __init__(self, stream, request, chunksize):
            assert chunksize == 512 * 1024
            assert not isinstance(stream, io.BytesIO)
            self.stream = stream
        def next_chunk(self):
            self.stream.write(raw.getvalue())
            return None, True
    monkeypatch.setattr(product_capture, "MediaIoBaseDownload", Download)
    capture = ProductCapture({"_buscar_archivo": lambda *a: "image"})
    service = SimpleNamespace(files=lambda: SimpleNamespace(get_media=lambda **kw: None))
    with capture._drive_picture(service, "authorized-folder", "image.jpg") as result:
        assert result.mode == "RGB"
        assert result.size == ((800, 1200) if orientation == 6 else (1200, 800))
        assert result.getpixel((0, 0))[0] > 240


def test_drive_download_retains_ownership_check(monkeypatch):
    from drive_service import DriveService
    sdk = Mock()
    drive = DriveService(sdk, "authorized")
    drive.owns = lambda _: False
    transport = Mock()
    monkeypatch.setattr(image_delivery, "AsyncClient", transport)
    with pytest.raises(HTTPException) as denied:
        deliver(drive_image(lambda: drive, "foreign", media_type="image/jpeg"))
    assert denied.value.status_code == 404
    sdk.close.assert_called_once()
    sdk.files.assert_not_called()
    transport.assert_not_called()


def test_download_refuses_oversized_drive_response(monkeypatch):
    stream = MagicMock(spec=httpx.AsyncByteStream)
    factory = drive_source(monkeypatch, lambda _: httpx.Response(
        200, headers={"Content-Length": "12000001"}, stream=stream))
    with pytest.raises(HTTPException) as rejected:
        deliver(drive_image(factory, "image", media_type="image/jpeg"))
    assert rejected.value.status_code == 502
    stream.__aiter__.assert_not_called()


def test_download_refreshes_expired_media_authorization_once(monkeypatch):
    def origin(request):
        if request.headers["X-Test-Refresh"] == "False":
            return httpx.Response(401)
        return httpx.Response(200, headers={"Content-Length": "5"},
                              stream=httpx.ByteStream(b"image"))
    factory = drive_source(monkeypatch, origin)
    messages = deliver(drive_image(factory, "image", media_type="image/jpeg"))
    assert factory.call_count == 2
    assert messages[0]["status"] == 200
    assert b"".join(m.get("body", b"") for m in messages) == b"image"


def test_failed_drive_folder_validation_closes_the_owned_client():
    from unittest.mock import Mock
    from drive_service import DriveService
    sdk = SimpleNamespace(close=Mock())
    value = {"email": "editor@example.test"}
    runtime = SimpleNamespace(_get_drive_service=Mock(return_value=DriveService(sdk)),
                              _preparar_estructura=Mock(side_effect=ValueError("wrong root")))
    with pytest.raises(ValueError, match="wrong root"):
        DriveService.for_session(runtime, value)
    sdk.close.assert_called_once()


@pytest.mark.parametrize("email,role", [("admin@example.test", "admin"),
                                      ("editor@example.test", "editor")])
def test_authorized_accounts_download_exact_bytes_with_session_doubles(setup, monkeypatch, email, role):
    """Simulated sessions only; does not claim live OAuth/Drive verification."""
    import json
    client, value, drive = setup
    monkeypatch.setenv("APP_ROLE_MAP", json.dumps({email: role}))
    value["email"] = email
    product = create(client)
    item = reference(client, product)
    response = client.get(f"/api/platform/images/{item['id']}?download=true")
    assert response.status_code == 200, response.text
    assert response.content == drive.files[item["drive_file_id"]]
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-disposition"].startswith("attachment;")
    value["platform_tenant"] = "another-tenant"
    value["carpeta_raiz_id_manual"] = "another-tenant"
    assert client.get(f"/api/platform/images/{item['id']}").status_code == 404


def test_match_endpoint_closes_image_and_deletes_response_file(setup, monkeypatch):
    import studio_api
    client, _, _ = setup
    monkeypatch.setattr(studio_api.runtime.captura, "snapshot", lambda v:
                        (None, "sheet", [{"sku": "SKU", "imagenes": "SKU.jpg"}]))
    monkeypatch.setattr(studio_api.runtime, "_preparar_estructura", lambda *a:
                        ("root", "images", "sheet", None))
    image = Image.new("RGB", (120, 80), "red")
    monkeypatch.setattr(studio_api.runtime.captura, "_drive_picture", lambda *a: image)
    before = set(Path("/tmp").glob("rincon_image_*"))
    response = client.get("/api/matches/SKU/image")
    assert response.status_code == 200
    with Image.open(io.BytesIO(response.content)) as preview:
        assert preview.size == (120, 80) and preview.format == "JPEG"
    with pytest.raises(ValueError):
        image.getpixel((0, 0))
    assert set(Path("/tmp").glob("rincon_image_*")) == before
