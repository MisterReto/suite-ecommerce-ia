"""Loopback-only catalog workload. Run source/load outside the API memory cgroup."""
import argparse
import asyncio
import io
import json
import os
import random
import re
import sys
import tempfile
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


API = "http://127.0.0.1:7860"
DRIVE = "http://127.0.0.1:7861"
ROOT = "benchmark-root"
EMAIL = "benchmark@example.test"
SESSION = "benchmark-cookie"


def source():
    from PIL import Image

    size = (1920, 1980)
    with Image.frombytes("RGB", size, random.Random(0).randbytes(3 * size[0] * size[1])) as image:
        with io.BytesIO() as stream:
            image.save(stream, "PNG", compress_level=0)
            image_bytes = stream.getvalue()

    class DriveHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            uri = urlsplit(self.path)
            if parse_qs(uri.query).get("alt") == ["media"]:
                requested = self.headers.get("Range")
                start, end = 0, len(image_bytes)
                if requested:
                    match = re.fullmatch(r"bytes=(\d+)-(\d+)", requested)
                    start, end = int(match[1]), min(int(match[2]) + 1, end)
                self.send_response(206 if requested else 200)
                if requested:
                    self.send_header("Content-Range", f"bytes {start}-{end - 1}/{len(image_bytes)}")
                self.send_header("Content-Type", "image/png")
                self.send_header("ETag", '"benchmark-png"')
                self.send_header("Last-Modified", "Thu, 03 Dec 2026 12:00:00 GMT")
                self.send_header("Content-Length", str(end - start))
                self.end_headers()
                try:
                    payload = memoryview(image_bytes)
                    for offset in range(start, end, 64 * 1024):
                        self.wfile.write(payload[offset:min(offset + 64 * 1024, end)])
                except (BrokenPipeError, ConnectionResetError):
                    pass
            else:
                body = json.dumps({"id": uri.path.split("/")[-1], "name": "sample.png",
                                   "parents": [ROOT], "size": str(len(image_bytes))}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, *_):
            pass

    print(json.dumps({"synthetic_png_bytes": len(image_bytes)}), flush=True)
    with ThreadingHTTPServer(("127.0.0.1", 7861), DriveHandler) as server:
        server.serve_forever()


def serve(repo):
    sys.path.insert(0, str(repo))
    os.chdir(repo)
    with tempfile.TemporaryDirectory() as temp:
        for key in ("RENDER_EXTERNAL_URL", "REDIS_URL", "IMAGE_WORKER_ORIGIN",
                    "GOOGLE_SERVICE_ACCOUNT_JSON", "GOOGLE_SHEET_ID", "GEMINI_API_KEY"):
            os.environ.pop(key, None)
        os.environ.update(
            APP_ENV="test", DATABASE_URL=f"sqlite:///{temp}/catalog.sqlite",
            APP_ROLE_MAP=json.dumps({EMAIL: "admin"}), GOOGLE_CLIENT_ID="benchmark",
            GOOGLE_CLIENT_SECRET="benchmark", GOOGLE_REDIRECT_URI=API + "/auth/callback",
            GENERATION_QUEUE_BACKEND="postgres", INITIALIZE_EMPTY_DATABASE="false",
            SUITE_SERVE_FRONTEND="false",
        )
        import httplib2
        import uvicorn
        from cryptography.fernet import Fernet
        from google.oauth2.credentials import Credentials
        from google_auth_httplib2 import AuthorizedHttp
        from googleapiclient.discovery import build
        from catalog_platform.database import engine_for, transaction
        from catalog_platform.models import Base, Product, ProductImage
        from drive_service import DriveService
        from service_entrypoint import fastapi_app
        from studio_api import runtime

        os.environ["CREDENTIAL_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
        Base.metadata.create_all(engine_for(os.environ["DATABASE_URL"]))
        with transaction() as db:
            for idx in range(100):
                product = Product(tenant_id=ROOT, sku=f"sample-{idx}", name=f"Sample {idx}",
                                  price=10, stock=5, long_description="Synthetic description." * 40)
                db.add(product)
                db.flush()
                db.add(ProductImage(id=f"image-{idx}", tenant_id=ROOT, product_id=product.id,
                                    drive_file_id=f"drive-{idx}", mime_type="image/png",
                                    status="approved"))
        runtime.SESSIONS[SESSION] = {"session_id": SESSION, "email": EMAIL,
                                     "platform_tenant": ROOT, "carpeta_raiz_id_manual": ROOT,
                                     "expires_at": time.time() + 600}

        def mock_drive(_value):
            transport = AuthorizedHttp(Credentials("benchmark"), http=httplib2.Http(proxy_info=None))
            return DriveService(build("drive", "v3", http=transport, cache_discovery=False,
                                      client_options={"api_endpoint": DRIVE}))

        runtime._get_drive_service = mock_drive
        runtime._preparar_estructura = lambda *_: (ROOT, None, None, None)
        uvicorn.run(fastapi_app, host="127.0.0.1", port=7860, access_log=False)


async def load(images, hold):
    import httpx

    counts = Counter()
    async with httpx.AsyncClient(base_url=API, cookies={"session_id": SESSION}, trust_env=False,
                                 limits=httpx.Limits(max_connections=images + 4), timeout=150) as client:
        for _ in range(200):
            try:
                if (await client.get("/service-health", timeout=2)).is_success:
                    break
            except httpx.TransportError:
                pass
            await asyncio.sleep(0.25)
        else:
            raise SystemExit("API did not start")

        async def download(idx):
            try:
                async with client.stream("GET", f"/api/platform/images/image-{idx}?download=true") as response:
                    if response.status_code != 200:
                        counts[f"image_http_{response.status_code}"] += 1
                        return
                    await asyncio.sleep(hold)
                    size = 0
                    async for chunk in response.aiter_raw():
                        size += len(chunk)
                    counts["image_ok" if size == int(response.headers["content-length"])
                           else "image_short"] += 1
            except httpx.TransportError as error:
                counts[f"image_{type(error).__name__}"] += 1

        async def catalog():
            for offset in (0, 50) * 5:
                try:
                    response = await client.get("/api/platform/products", params={"offset": offset, "limit": 50})
                    counts[f"catalog_http_{response.status_code}"] += 1
                except httpx.TransportError as error:
                    counts[f"catalog_{type(error).__name__}"] += 1
                await asyncio.sleep(0.4)

        started = time.monotonic()
        await asyncio.gather(*(download(idx) for idx in range(images)), catalog(), catalog())
        print(json.dumps({"images": images, "slow_read_seconds": hold,
                          "elapsed_seconds": round(time.monotonic() - started, 2), **counts}), flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("mode", choices=("source", "serve", "load"))
    cli.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    cli.add_argument("--images", type=int, default=40, choices=range(1, 101), metavar="1-100")
    cli.add_argument("--hold", type=float, default=4)
    args = cli.parse_args()
    if args.mode == "source":
        source()
    elif args.mode == "serve":
        serve(args.repo.resolve())
    else:
        asyncio.run(load(args.images, args.hold))
