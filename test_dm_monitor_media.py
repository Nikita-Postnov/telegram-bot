import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer

import dm_monitor_media as media


class DMMonitorMediaTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = AsyncMock()
        self.bot.get_me.return_value = SimpleNamespace(id=12)
        self.bot.get_chat_member_count.return_value = 2
        self.bot.get_chat_member.return_value = SimpleNamespace(status="administrator")
        app = web.Application()
        app.router.add_post("/notify_dm_media", media.make_handler(
            self.bot, chat_id=-100123, topic_id=42, owner_id=17))
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.token = "a" * 48
        env = patch.dict(os.environ, {"NPCORE_DM_MEDIA_TOKEN": self.token})
        env.start()
        self.addCleanup(env.stop)

    def form(self, kind="photo", extra=None, payload=b"fake-photo"):
        data = FormData()
        data.add_field("name", "<Alice>")
        data.add_field("preview", "caption")
        data.add_field("kind", kind)
        data.add_field("file", payload, filename="photo.jpg",
                       content_type="application/octet-stream")
        if extra:
            data.add_field(*extra)
        return data

    async def post(self, data=None, token=None):
        return await self.client.post("/notify_dm_media",
            data=data if data is not None else self.form(),
            headers={"Authorization": "Bearer " + (self.token if token is None else token)})

    async def test_fixed_route_and_photo(self):
        response = await self.post()
        self.assertEqual(response.status, 200)
        options = self.bot.send_photo.call_args.kwargs
        self.assertEqual(options["chat_id"], -100123)
        self.assertEqual(options["message_thread_id"], 42)
        self.assertTrue(options["protect_content"])
        self.assertIn("<Alice>", options["caption"])
        self.assertEqual(options["photo"].getvalue(), b"fake-photo")

    async def test_unauthorized(self):
        self.assertEqual((await self.post(token="wrong")).status, 401)
        self.bot.send_photo.assert_not_awaited()

    async def test_disabled_without_secret(self):
        with patch.dict(os.environ, {"NPCORE_DM_MEDIA_TOKEN": ""}):
            self.assertEqual((await self.post()).status, 401)

    async def test_non_private_group(self):
        self.bot.get_chat_member_count.return_value = 3
        self.assertEqual((await self.post()).status, 403)
        self.bot.send_photo.assert_not_awaited()

    async def test_owner_not_member(self):
        self.bot.get_chat_member.return_value = SimpleNamespace(status="left")
        self.assertEqual((await self.post()).status, 403)

    async def test_unknown_destination(self):
        self.bot.get_chat_member_count.side_effect = RuntimeError("unavailable")
        self.assertEqual((await self.post()).status, 503)

    async def test_cannot_override_recipient(self):
        self.assertEqual((await self.post(self.form(extra=("chat_id", "999")))).status, 400)
        self.bot.send_photo.assert_not_awaited()

    async def test_empty_file(self):
        self.assertEqual((await self.post(self.form(payload=b""))).status, 400)

    async def test_oversize_file(self):
        with patch.object(media, "MAX_BYTES", 8):
            self.assertEqual((await self.post(self.form())).status, 400)

    async def test_unknown_kind(self):
        self.assertEqual((await self.post(self.form(kind="unknown"))).status, 400)

    async def test_document_for_sticker(self):
        self.assertEqual((await self.post(self.form(kind="sticker"))).status, 200)
        self.bot.send_document.assert_awaited_once()

    async def test_failure_does_not_send_elsewhere(self):
        self.bot.send_photo.side_effect = RuntimeError("secret data")
        response = await self.post()
        self.assertEqual(response.status, 502)
        self.assertEqual(await response.json(), {"ok": False, "error": "delivery_failed"})
        self.bot.send_message.assert_not_awaited()
        self.bot.send_document.assert_not_awaited()

    def test_caption_and_filename(self):
        self.assertEqual(media.safe_filename("../x.jpg"), "x.jpg")
        self.assertLessEqual(len(media.caption("name", "😀" * 3000).encode("utf-16-le")), 2048)
