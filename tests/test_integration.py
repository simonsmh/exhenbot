import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from exhenbot import __main__ as bot
from exhenbot.exhentai_client import GalleryEntry, GalleryInfo
from exhenbot.storage import (
    Gallery,
    Task,
    db_close,
    db_init,
    delete_task,
    get_all_tasks,
    get_sent_gallery_ids,
    upsert_task,
)


class GalleryIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await db_init(os.environ.get("EXHENBOT_TEST_DB_URL", "sqlite://:memory:"))
        self.addAsyncCleanup(db_close)
        # These tests run against a dedicated, disposable database.
        await Gallery.all().delete()
        await Task.all().delete()

    async def test_scheduled_scan_skips_sent_entries_and_stops_at_end(self):
        entries = [
            GalleryEntry(gid, f"https://e-hentai.org/g/{gid}/token", f"Gallery {gid}", [])
            for gid in range(1, 4)
        ]
        for entry, chat_ids in zip(entries, ([7], None, [8]), strict=True):
            await Gallery.create(
                gid=entry.gid,
                url=entry.url,
                title=entry.title,
                tags={},
                telegraph_url=f"https://telegra.ph/{entry.gid}",
                chat_ids=chat_ids,
            )
        await Task.create(chat_id=7, query_depth=3)

        with (
            patch.object(bot.client, "reset_gp") as reset,
            patch.object(bot.client, "get_gallery_info") as details,
            patch.object(bot.client, "search_galleries", return_value=(entries, None)) as search,
        ):
            telegram = AsyncMock()
            await bot.job_process(SimpleNamespace(bot=telegram))
            self.assertEqual(telegram.send_message.await_count, 2)
            self.assertEqual(
                [call.kwargs["text"].splitlines()[0] for call in telegram.send_message.await_args_list],
                ["[Gallery 2](https://telegra.ph/2)", "[Gallery 3](https://telegra.ph/3)"],
            )
            search.assert_awaited_once()
            reset.assert_not_awaited()
            details.assert_not_awaited()

        self.assertEqual(await get_sent_gallery_ids([1, 2, 3, 99], 7), {1, 2, 3})
        self.assertEqual(await get_sent_gallery_ids([1, 2, 3], 8), {3})
        self.assertEqual(await get_sent_gallery_ids([], 7), set())

    async def test_concurrent_parse_creates_one_page_and_refresh_replaces_it(self):
        url = "https://e-hentai.org/g/42/token"
        info = GalleryInfo(42, url, "Gallery", ["artist:test"])

        with (
            patch.object(bot.client, "get_gallery_info", return_value=info) as details,
            patch.object(bot.client, "fetch_mpv_info"),
            patch.object(bot, "resolve_image_urls", return_value=["https://images.test/1.jpg"]),
            patch.object(bot.ehtag, "load_database"),
            patch.object(bot.ehtag, "batch_translate_tags", return_value={"Artist": ["Test"]}),
            patch.object(bot.telegraph, "create_telegraph_page",
                         side_effect=["https://telegra.ph/first", "https://telegra.ph/second"]) as page,
        ):
            galleries = await asyncio.gather(
                bot.parse_url(url, chat_id=7),
                bot.parse_url(url, chat_id=8),
            )
            self.assertEqual([gallery.telegraph_url for gallery in galleries],
                             ["https://telegra.ph/first"] * 2)
            page.assert_awaited_once()
            details.assert_awaited_once_with(url)
            self.assertEqual(set((await Gallery.get(gid=42)).chat_ids), {7, 8})
            self.assertIsNone(await bot.parse_url(url, chat_id=7, send_if_exists=False))

            refreshed = await bot.parse_url(url, force_update=True)
            self.assertEqual(refreshed.telegraph_url, "https://telegra.ph/second")
            self.assertEqual(refreshed.tags, {"Artist": ["Test"]})
            self.assertEqual(set(refreshed.chat_ids), {7, 8})
            self.assertEqual(page.await_count, 2)

    async def test_task_can_be_updated_and_deleted(self):
        chat_id = -1001234567890
        await upsert_task(chat_id, "original", 100, 3, "Author", "https://author.test", 1)
        await upsert_task(chat_id, "updated", 200, 4, "Author", "https://author.test", 2)

        tasks = await get_all_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(
            (tasks[0].chat_id, tasks[0].search, tasks[0].catogories, tasks[0].star, tasks[0].query_depth),
            (chat_id, "updated", 200, 4, 2),
        )

        await delete_task(chat_id)
        self.assertEqual(await get_all_tasks(), [])
