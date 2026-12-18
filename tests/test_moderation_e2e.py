"""E2E-тест модерации: человек подал объявление -> карточка в группе модерации ->
approve/reject -> публикация в канал -> логи в журнал -> sold/expire.
Запуск: python tests/test_moderation_e2e.py
"""
import json
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace

_TMP = tempfile.mkdtemp(prefix="doska-mod-e2e-")
os.environ["DATA_DIR"] = _TMP
os.environ["DB_PATH"] = os.path.join(_TMP, "data.db")
os.environ["OWNER_ID"] = "111"
os.environ["CHANNEL_ID"] = "@test_channel"
os.environ["MODERATION_CHAT_ID"] = "-100999999"
os.environ["LOG_CHANNEL_ID"] = "@test_log"
os.environ["DOSKA_SKIP_DATA_MIGRATION"] = "1"
os.environ["AD_INTERVAL"] = "0"
os.environ.pop("BOT_TOKEN", None)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import importlib  # noqa: E402
import bot  # noqa: E402
# env этого файла выставлен выше — перезагружаем модуль, чтобы его
# конфиг победил, даже если bot уже импортировал другой тест
bot = importlib.reload(bot)

_ENV = {
    "DATA_DIR": _TMP, "DB_PATH": os.path.join(_TMP, "data.db"),
    "OWNER_ID": "111", "CHANNEL_ID": "@test_channel",
    "MODERATION_CHAT_ID": "-100999999", "LOG_CHANNEL_ID": "@test_log",
    "DOSKA_SKIP_DATA_MIGRATION": "1", "AD_INTERVAL": "0",
    "BOT_TOKEN": None,
}

def _fresh_bot():
    """См. test_core._fresh_bot — env применяем заново перед каждым классом."""
    for k, v in _ENV.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    global bot
    bot = importlib.reload(bot)



class StubBot:
    """Записывает все вызовы — сеть не нужна."""

    def __init__(self):
        self.calls = []
        self._mid = 100

    def _msg(self, chat_id, **kw):
        self._mid += 1
        self.calls.append(("msg", chat_id, kw))
        return SimpleNamespace(message_id=self._mid, chat=SimpleNamespace(id=-100 if str(chat_id).startswith("-") else 555))

    async def send_message(self, chat_id, text=None, **kw):
        return self._msg(chat_id, text=text, **kw)

    async def send_photo(self, chat_id, photo=None, caption=None, **kw):
        return self._msg(chat_id, photo=photo, caption=caption, **kw)

    async def send_media_group(self, chat_id, media=None, **kw):
        return [self._msg(chat_id, media=media, **kw)]

    async def delete_message(self, chat_id, message_id):
        self.calls.append(("del", chat_id, message_id))
        return True

    async def edit_message_text(self, chat_id, text=None, **kw):
        return self._msg(chat_id, text=text, **kw)

    async def get_chat(self, uid):
        return SimpleNamespace(username="moderator", first_name="", last_name="")


def make_ad(uid=5000, cat="Транспорт", sub="Эконом", title="Kia Rio", price="1000000",
            kind="sell", ttl=7 * 86400):
    """Объявление «как из формы»: то же, что INSERT в webapp.create."""
    now = int(time.time())
    ad_id = bot.q(
        """INSERT INTO ads (user_id, username, category, subcategory, title, price,
               description, photos, contact, game_phone, nick, status, created_at,
               expires_at, tuning, stage, wear, vehicle, kind, qty, unit_price)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (uid, bot.enc("tester"), cat, sub, bot.enc(title), bot.enc(price),
         bot.enc("Машина в идеале, все документы на месте"), bot.enc("[]"),
         bot.enc("@tester"), bot.enc("22-22-88"), bot.enc("Test_Player"),
         "pending", now, now + ttl, "", "", "", "", kind, 1, 0))
    return bot.get_ad(ad_id)


class TestModerationFlow(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        _fresh_bot()
        bot.init_db()
        bot.q("INSERT OR REPLACE INTO users (user_id, username_h, display_name, first_seen, last_seen) VALUES (?,?,?,?,?)",
              (5000, bot.uhash("tester"), "Tester", 0, 0))

    async def test_full_moderation_cycle(self):
        stub = StubBot()

        # 1. Пользователь подал объявление -> доставка в группу модерации
        ad = make_ad()
        await bot.deliver_to_moderation(stub, ad, "@tester")
        ad = bot.get_ad(ad["id"])
        self.assertTrue(json.loads(ad["moderation_msg_ids"] or "[]"), "нет id сообщений модерации")
        mod_msgs = [c for c in stub.calls if c[0] == "msg" and c[1] == bot.MODERATION_CHAT_ID]
        self.assertTrue(mod_msgs, "карточка не ушла в группу модерации")
        self.assertEqual(ad["status"], "pending")

        # 2. Модератор одобрил -> публикация в канал + уведомление автору + журнал
        ok, msg = await bot.approve_ad(stub, ad, 222)
        self.assertTrue(ok, msg)
        ad = bot.get_ad(ad["id"])
        self.assertEqual(ad["status"], "active")
        self.assertGreater(ad["expires_at"], int(time.time()))
        self.assertTrue(json.loads(ad["channel_msg_ids"] or "[]"), "нет публикации в канале")
        chan_msgs = [c for c in stub.calls if c[0] == "msg" and c[1] == bot.CHANNEL_ID]
        self.assertTrue(chan_msgs, "объявление не опубликовано в канал")
        user_msgs = [c for c in stub.calls if c[0] == "msg" and c[1] == 5000]
        self.assertTrue(user_msgs, "автор не получил уведомление")
        # журнал: в очереди должны быть записи (approve + NewAd не было — только approve)
        self.assertFalse(bot._log_q.empty(), "в журнал ничего не попало")

        # 3. Второе объявление -> отклонение с причиной
        ad2 = make_ad(title="Второе объявление")
        await bot.deliver_to_moderation(stub, ad2, "@tester")
        ad2 = bot.get_ad(ad2["id"])
        ok, msg = await bot.reject_ad(stub, ad2, 222, "дубликат")
        self.assertTrue(ok, msg)
        ad2 = bot.get_ad(ad2["id"])
        self.assertEqual(ad2["status"], "rejected")
        self.assertEqual(ad2["reject_reason"], "дубликат")
        # повторное решение по уже обработанному — отказ
        ok, msg = await bot.approve_ad(stub, bot.get_ad(ad2["id"]), 222)
        self.assertFalse(ok)

        # 4. Продажа активного -> статус sold + удаление из канала
        ok, _ = await bot.mark_sold_ad(stub, bot.get_ad(ad["id"]), 5000)
        self.assertTrue(ok)
        ad = bot.get_ad(ad["id"])
        self.assertEqual(ad["status"], "sold")
        self.assertTrue(any(c[0] == "del" and c[1] == bot.CHANNEL_ID for c in stub.calls),
                        "сообщение в канале не удалено при продаже")

        # 5. Истечение срока -> expire_ads снимает с канала и ставит expired
        ad3 = make_ad(title="Третье объявление", ttl=60)
        await bot.deliver_to_moderation(stub, ad3, "@tester")
        await bot.approve_ad(stub, bot.get_ad(ad3["id"]), 222)
        bot.q("UPDATE ads SET expires_at=? WHERE id=?", (int(time.time()) - 1, ad3["id"]))
        n = await bot.expire_ads(stub)
        self.assertGreaterEqual(n, 1)
        ad3 = bot.get_ad(ad3["id"])
        self.assertEqual(ad3["status"], "expired")
        self.assertTrue(any(c[0] == "del" and c[1] == bot.CHANNEL_ID for c in stub.calls[-5:]),
                        "истёкшее не удалено из канала")

        # 6. Проданное/истёкшее нельзя «продать» повторно и модератором
        ok, _ = await bot.mark_sold_ad(stub, ad3, 5000)
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main(verbosity=2)
