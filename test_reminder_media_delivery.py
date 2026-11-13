"""Проверка доставки вложений MiniApp в Telegram без сети и реальных данных."""
import asyncio
import json
import sqlite3
import time

import pytest

import _testkit as K


@pytest.fixture
def env(tmp_path):
    sandbox = K.BotEnv(tmp_path)
    yield sandbox
    sandbox.close()


def create(env, text="Напоминание с вложением", attachments=None, due=-30):
    with sqlite3.connect(env.sb.data / "reminders.db") as db:
        now = int(time.time())
        cursor = db.execute(
            "INSERT INTO reminders (chat_id,user_id,text,kind,next_run_utc_ts,"
            "enabled,created_at_utc_ts,source,attachments)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (K.O, K.O, text, "once", now + due, 1, now - 600,
             "tg", json.dumps(attachments or [], ensure_ascii=False)),
        )
        return cursor.lastrowid


def file(env, reminder_id, file_id, name, data):
    base = env.sb.data / "attachments" / ("rem_" + str(reminder_id))
    base.mkdir(parents=True, exist_ok=True)
    path = base / (file_id + "_" + name)
    path.write_bytes(data)
    return path


def cycle(env, monkeypatch):
    import bot_poller
    import reminder_media
    from config import PollerWake

    monkeypatch.setattr(reminder_media, "ATTACH_ROOT", env.sb.data / "attachments")

    async def halt(self, token, timeout):
        raise asyncio.CancelledError

    monkeypatch.setattr(PollerWake, "wait", halt)
    env.fb.sent.clear()
    with pytest.raises(asyncio.CancelledError):
        env.loop.run_until_complete(bot_poller.poller(env.app))
    return list(env.fb.sent)


def sent_of(sent, name):
    return [kw for operation, kw in sent if operation == name and kw.get("chat_id") == K.O]


def test_db_exposes_miniapp_attachments_to_poller(env):
    rid = create(env, attachments=[{"id": "a" * 12, "name": "a.pdf", "mime": "application/pdf"}])
    model = env.loop.run_until_complete(env.app.bot_data["db"].get_by_id(rid))
    assert json.loads(model.attachments)[0]["name"] == "a.pdf"


def test_single_photo_is_notification_with_buttons(env, monkeypatch):
    rid = create(env, text="Показать фотографию", attachments=[
        {"id": "a" * 12, "name": "image.png", "mime": "image/png"}
    ])
    file(env, rid, "a" * 12, "image.png", b"png-test")
    sent = cycle(env, monkeypatch)
    photos = sent_of(sent, "send_photo")
    assert len(photos) == 1
    assert photos[0]["caption"] == "Показать фотографию"
    assert f"dismiss:{rid}" in str(photos[0]["reply_markup"])
    assert not any(x.get("text") == "Показать фотографию" for x in sent_of(sent, "send_message"))
    with sqlite3.connect(env.sb.data / "reminders.db") as db:
        assert db.execute(
            "SELECT COUNT(*) FROM rem_msgs WHERE rem_id=?", (rid,)
        ).fetchone()[0] >= 1
    assert not sent_of(cycle(env, monkeypatch), "send_photo")


def test_pdf_file_arrives_with_original_name(env, monkeypatch):
    rid = create(env, attachments=[
        {"id": "b" * 12, "name": "счёт.pdf", "mime": "application/pdf"}
    ])
    file(env, rid, "b" * 12, "счёт.pdf", b"%PDF-test")
    sent = cycle(env, monkeypatch)
    docs = sent_of(sent, "send_document")
    assert len(docs) == 1
    assert docs[0]["filename"] == "счёт.pdf"
    assert docs[0]["caption"] == "Напоминание с вложением"
    assert f"dismiss:{rid}" in str(docs[0]["reply_markup"])


def test_multiple_attachments_are_sent_with_one_reminder_keyboard(env, monkeypatch):
    rid = create(env, text="Два файла", attachments=[
        {"id": "c" * 12, "name": "photo.jpg", "mime": "image/jpeg"},
        {"id": "d" * 12, "name": "report.pdf", "mime": "application/pdf"},
    ])
    file(env, rid, "c" * 12, "photo.jpg", b"jpg-test")
    file(env, rid, "d" * 12, "report.pdf", b"pdf-test")
    sent = cycle(env, monkeypatch)
    photo = sent_of(sent, "send_photo")
    doc = sent_of(sent, "send_document")
    assert len(photo) == len(doc) == 1
    assert photo[0]["caption"] == "Два файла"
    assert f"dismiss:{rid}" in str(photo[0]["reply_markup"])
    assert doc[0]["caption"] == "📎 report.pdf"
    assert doc[0].get("reply_markup") is None


def test_missing_file_falls_back_to_text_notification(env, monkeypatch):
    rid = create(env, text="Файл был удалён", attachments=[
        {"id": "e" * 12, "name": "lost.pdf", "mime": "application/pdf"}
    ])
    sent = cycle(env, monkeypatch)
    texts = [x for x in sent_of(sent, "send_message") if x.get("text") == "Файл был удалён"]
    assert len(texts) == 1
    assert f"dismiss:{rid}" in str(texts[0]["reply_markup"])


def test_invalid_filename_is_rejected_without_file_access(env, monkeypatch):
    rid = create(env, attachments=[
        {"id": "f" * 12, "name": "../secret.txt", "mime": "text/plain"},
    ])
    sent = cycle(env, monkeypatch)
    assert not sent_of(sent, "send_document")
    assert any(x.get("text") == "Напоминание с вложением" for x in sent_of(sent, "send_message"))


def test_long_text_remains_full_and_photo_arrives_separately(env, monkeypatch):
    text = "Напоминание " + ("продолжение " * 100)
    rid = create(env, text=text, attachments=[
        {"id": "1" * 12, "name": "photo.png", "mime": "image/png"}
    ])
    file(env, rid, "1" * 12, "photo.png", b"image")
    sent = cycle(env, monkeypatch)
    texts = [x for x in sent_of(sent, "send_message") if x.get("text") == text]
    assert len(texts) == 1
    assert f"dismiss:{rid}" in str(texts[0]["reply_markup"])
    photos = sent_of(sent, "send_photo")
    assert len(photos) == 1
    assert photos[0]["caption"] == "📎 photo.png"
