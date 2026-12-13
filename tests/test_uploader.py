import asyncio
import os
import unittest
from collections import Counter
from datetime import UTC, datetime
from email.utils import format_datetime
from unittest.mock import patch

import httpx

from exhenbot.config import load_settings
from exhenbot.uploader_client import FileUploader
from exhenbot.utils import retry_request


class UploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_provider_switches_apply_to_url_and_file_uploads(self):
        for catbox, imgbb, host in [
            ("false", "false", None),
            ("false", "true", "api.imgbb.com"),
            ("true", "false", "catbox.moe"),
        ]:
            with self.subTest(catbox=catbox, imgbb=imgbb), patch.dict(
                os.environ, CATBOX_ENABLED=catbox, IMGBB_ENABLED=imgbb
            ):
                settings = load_settings()
                uploader = FileUploader(
                    catbox_enabled=settings.catbox_enabled,
                    imgbb_enabled=settings.imgbb_enabled,
                    imgbb_api_key="test-only",
                    s3_config={"endpoint": "https://s3.test"},
                )
                await uploader.aclose()
                calls = []

                def respond(request):
                    calls.append((request.method, request.url.host))
                    if request.method == "GET":
                        return httpx.Response(200, content=b"image")
                    return httpx.Response(403)

                async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as uploader.client:
                    with patch.object(uploader, "_s3_file_upload", return_value="https://s3.test/file") as s3:
                        result = await uploader.upload_url("https://source.test/image")
                        self.assertEqual(result, "https://s3.test/file")
                        self.assertEqual(s3.await_args.args[0], b"image")
                posts = [("POST", host)] if host else []
                self.assertEqual(calls, posts + [("GET", "source.test")] + posts)

    def test_no_provider_configured(self):
        with self.assertRaisesRegex(ValueError, "S3_ENDPOINT"):
            FileUploader(catbox_enabled=False, imgbb_enabled=False, imgbb_api_key="test-only")

    async def test_rate_limited_uploads_share_cooldown_and_recover(self):
        uploader = FileUploader(semaphore_size=2, imgbb_api_key="test-only")
        await uploader.aclose()
        requests = Counter()
        catbox_status = 429

        async def respond(request):
            host = request.url.host
            requests[host] += 1
            await asyncio.sleep(0)
            if host == "catbox.moe":
                return httpx.Response(
                    catbox_status,
                    headers={"Retry-After": "60"},
                    text="https://cdn.test/catbox",
                )
            if host == "api.imgbb.com":
                return httpx.Response(
                    200, json={"success": True, "data": {"url": "https://cdn.test/imgbb"}}
                )
            self.assertEqual(request.method, "HEAD")
            return httpx.Response(200, headers={"Content-Length": "100"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as uploader.client:
            with patch("exhenbot.uploader_client.monotonic", return_value=100) as clock:
                results = await asyncio.wait_for(
                    asyncio.gather(*(uploader.upload_url(f"https://source.test/{i}") for i in range(8))),
                    timeout=3,
                )
                self.assertEqual(results, ["https://cdn.test/imgbb"] * 8)
                self.assertEqual(requests, {"catbox.moe": 2, "api.imgbb.com": 8, "cdn.test": 8})

                catbox_status = 200
                clock.return_value = 159
                self.assertEqual(await uploader.upload_url("https://source.test/next"),
                                 "https://cdn.test/imgbb")
                clock.return_value = 160
                self.assertEqual(await uploader.upload_url("https://source.test/next"),
                                 "https://cdn.test/catbox")
                self.assertEqual(requests["catbox.moe"], 3)

    async def test_both_limited_providers_fall_back_to_s3(self):
        uploader = FileUploader(imgbb_api_key="test-only", s3_config={"endpoint": "https://s3.test"})
        await uploader.aclose()
        requests = Counter()
        until = format_datetime(datetime.fromtimestamp(1_060, UTC), usegmt=True)

        def respond(request):
            host = request.url.host
            requests[host] += 1
            if host == "source.test":
                return httpx.Response(200, content=b"image", headers={"Content-Type": "image/jpeg"})
            return httpx.Response(429, headers={"Retry-After": until} if host == "catbox.moe" else {})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as uploader.client:
            with (
                patch("exhenbot.uploader_client.time", return_value=1_000),
                patch("exhenbot.uploader_client.monotonic", return_value=100),
                patch.object(uploader, "_s3_file_upload", return_value="https://s3.test/file") as s3,
            ):
                for _ in range(2):
                    self.assertEqual(await uploader.upload_url("https://source.test/image"),
                                     "https://s3.test/file")
                self.assertEqual(requests, {"catbox.moe": 1, "api.imgbb.com": 1, "source.test": 2})
                self.assertEqual(s3.await_count, 2)
                self.assertEqual(s3.await_args.args[:2], (b"image", "image/jpeg"))

    async def test_empty_upload_falls_back_to_local_file_upload(self):
        uploader = FileUploader()
        await uploader.aclose()
        methods = []

        def respond(request):
            methods.append((request.method, request.url.host))
            if request.url.host == "source.test":
                return httpx.Response(200, content=b"image", headers={"Content-Type": "image/jpeg"})
            if request.method == "POST":
                filename = "full" if b"fileupload" in request.content else "empty"
                return httpx.Response(200, text=f"https://cdn.test/{filename}")
            return httpx.Response(200, headers={
                "Content-Length": "0" if request.url.path == "/empty" else "5",
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as uploader.client:
            self.assertEqual(await uploader.upload_url("https://source.test/image"),
                             "https://cdn.test/full")
        self.assertEqual(methods, [
            ("POST", "catbox.moe"), ("HEAD", "cdn.test"), ("GET", "source.test"),
            ("POST", "catbox.moe"), ("HEAD", "cdn.test"),
        ])


class RetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_connection_error_and_server_error_are_retried(self):
        calls = 0

        def respond(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise httpx.ConnectError("offline", request=request)
            return httpx.Response(503 if calls == 2 else 200)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            reply = await retry_request(client, "GET", "https://service.test", backoff_factor=0)
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(calls, 3)

    async def test_terminal_status_is_not_retried(self):
        calls = []

        def respond(request):
            calls.append(request)
            return httpx.Response(403)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with self.assertRaises(httpx.HTTPStatusError):
                await retry_request(client, "GET", "https://service.test", backoff_factor=0)
        self.assertEqual(len(calls), 1)
