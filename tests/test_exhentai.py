import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from exhenbot.exhentai_client import EhTagConverter, ExHentaiClient


class ExHentaiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = ExHentaiClient(semaphore_size=1)
        await self.client.aclose()

    async def test_search_ignores_malformed_ids_and_passes_cursor(self):
        def respond(request):
            self.assertEqual(request.url.params["next"], "123")
            return httpx.Response(200, text="""
                <table>
                <tr><td class="glname"><a href="/g/bad/token">Invalid</a></td></tr>
                <tr><td class="glname"><a href="/g/42/token">
                    <div class="glink">Gallery</div>
                    <div class="gt" title="artist:test"></div>
                </a></td></tr>
                </table>
            """)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as self.client.client:
            entries, cursor = await self.client.search_galleries("test", next_gid=123)
        self.assertEqual(cursor, 42)
        self.assertEqual([(entry.gid, entry.title, entry.tags) for entry in entries],
                         [(42, "Gallery", ["artist:test"])])

    async def test_mpv_extracts_tokens_and_preserves_image_order(self):
        def respond(request):
            self.assertEqual(request.url.path, "/mpv/42/gallery-token")
            return httpx.Response(200, text="""
                <script>
                var pagecount = 2;
                var mpvkey = "mpvKey123";
                var imagelist = [
                    {"n": "first.jpg", "k": "image1", "t": "https://cdn.test/first"},
                    {"n": "second.jpg", "k": "image2"}
                ];
                </script>
            """)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as self.client.client:
            info = await self.client.fetch_mpv_info("https://e-hentai.org/g/42/gallery-token")
        self.assertEqual((info.gid, info.token, info.pagecount, info.mpvkey),
                         (42, "gallery-token", 2, "mpvKey123"))
        self.assertEqual(
            [(image.index, image.filename, image.imgkey, image.thumbnail) for image in info.images],
            [(1, "first.jpg", "image1", "https://cdn.test/first"), (2, "second.jpg", "image2", None)],
        )

    async def test_dispatch_retries_without_holding_the_only_permit(self):
        tokens = []

        def respond(request):
            if request.method == "POST":
                token = json.loads(request.content).get("s")
                tokens.append(token)
                return httpx.Response(200, json={"i": f"https://cdn.test/{token}", "s": "retry"})
            return httpx.Response(200 if request.url.path == "/retry" else 503)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as self.client.client:
            dispatch = await asyncio.wait_for(
                self.client.imagedispatch(42, 1, "image-key", "mpv-key"), timeout=2
            )
        self.assertEqual(dispatch.i, "https://cdn.test/retry")
        self.assertEqual(tokens, [None, "retry"])

    async def test_dispatch_exhausts_retries(self):
        attempts = []

        def respond(request):
            if request.method == "POST":
                attempts.append(request)
                return httpx.Response(200, json={"i": "https://cdn.test/unavailable", "s": "retry"})
            return httpx.Response(503)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as self.client.client:
            with self.assertRaises(httpx.HTTPStatusError):
                await asyncio.wait_for(
                    self.client.imagedispatch(42, 1, "image-key", "mpv-key"), timeout=2
                )
        self.assertEqual(len(attempts), 3)


class TagDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.converter = EhTagConverter(self.directory)
        self.addAsyncCleanup(self.converter.aclose)
        self.data = {"data": [{
            "namespace": "artist",
            "frontMatters": {"name": "Artist"},
            "data": {"some name": {"name": {"text": "Translated Name"}}},
        }]}

    def write_cache(self):
        root = Path(self.directory)
        (root / "sha").write_text("v1", encoding="utf-8")
        (root / "db.full.json").write_text(json.dumps(self.data), encoding="utf-8")

    async def test_concurrent_initialization_loads_disk_and_sha_once(self):
        self.write_cache()

        async def fetch_sha():
            await asyncio.sleep(0)
            return "v1"

        with (
            patch.object(self.converter, "_fetch_remote_sha", side_effect=fetch_sha) as sha,
            patch.object(self.converter, "_load_cached_db",
                         wraps=self.converter._load_cached_db) as cache,
            patch.object(self.converter, "_fetch_remote_db") as download,
        ):
            await asyncio.gather(*(self.converter.load_database() for _ in range(32)))
            sha.assert_awaited_once()
            cache.assert_called_once()
            download.assert_not_awaited()

        self.assertEqual(
            self.converter.batch_translate_tags(["artist:some_name", "artist:missing", "unknown:tag"]),
            {"Artist": ["Translated_Name", "missing"], "unknown": ["tag"]},
        )

    async def test_initialization_can_retry_and_fall_back_offline(self):
        with patch.object(self.converter, "_fetch_remote_sha", side_effect=OSError("offline")):
            with self.assertRaisesRegex(RuntimeError, "No cached data"):
                await self.converter.load_database()
            self.write_cache()
            await self.converter.load_database()
        self.assertEqual(self.converter.sha, "v1")
        self.assertEqual(self.converter.data, self.data)

    async def test_force_update_downloads_even_when_sha_is_unchanged(self):
        self.write_cache()
        with (
            patch.object(self.converter, "_fetch_remote_sha", return_value="v1"),
            patch.object(self.converter, "_fetch_remote_db", return_value={"data": []}) as download,
        ):
            await self.converter.load_database()
            await self.converter.load_database(force_update=True)
        download.assert_awaited_once()
        self.assertEqual(self.converter.data, {"data": []})
        self.assertEqual(json.loads(Path(self.directory, "db.full.json").read_text()), {"data": []})
