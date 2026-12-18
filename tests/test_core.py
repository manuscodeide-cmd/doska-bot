"""Smoke-тесты ядра: БД, валидация, роли, журнал.
Запуск: python tests/test_core.py  (или pytest tests/)
Использует временную БД — реальные данные не трогает.
"""
import os
import sys
import tempfile
import unittest

_TMP = tempfile.mkdtemp(prefix="doska-test-")
os.environ.setdefault("DATA_DIR", _TMP)
os.environ.setdefault("DB_PATH", os.path.join(_TMP, "data.db"))
os.environ["OWNER_ID"] = "111"
os.environ["DOSKA_SKIP_DATA_MIGRATION"] = "1"
os.environ["AD_INTERVAL"] = "0"
os.environ.pop("BOT_TOKEN", None)  # токен не нужен для unit-тестов

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import importlib  # noqa: E402
import bot  # noqa: E402
# env этого файла выставлен выше — перезагружаем модуль, чтобы его
# конфиг победил, даже если bot уже импортировал другой тест
bot = importlib.reload(bot)

_ENV = {
    "DATA_DIR": _TMP, "DB_PATH": os.path.join(_TMP, "data.db"),
    "OWNER_ID": "111", "DOSKA_SKIP_DATA_MIGRATION": "1", "AD_INTERVAL": "0",
    "BOT_TOKEN": None, "CHANNEL_ID": None, "MODERATION_CHAT_ID": None, "LOG_CHANNEL_ID": None,
}

def _fresh_bot():
    """Перевыставляет env этого файла и перезагружает bot — при discover
    все тестовые модули импортируются до запуска, поэтому env последнего
    импортёра «побеждал» для всех. Вызывается в setUpClass каждого класса."""
    for k, v in _ENV.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    global bot
    bot = importlib.reload(bot)



class TestDB(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _fresh_bot()
        bot.init_db()

    def test_tables_created(self):
        for t in ("ads", "users", "admins", "mods", "supporters", "reports",
                  "moderation_log", "categories", "pending_grants"):
            r = bot.q("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (t,), "one")
            self.assertIsNotNone(r, f"нет таблицы {t}")

    def test_enc_dec_roundtrip(self):
        s = "Продаю BMW M5 за 5кк"
        self.assertEqual(bot.dec(bot.enc(s)), s)
        self.assertEqual(bot.dec("not-a-fernet"), "")


class TestValidation(unittest.TestCase):
    def test_nick(self):
        ok = ["Name_Surname", "Ivan_Petrov", "Al_Bo", "Vlad_123", "Иван_Петров", "Name_12"]
        bad = ["Player1_X", "Name!", "A" * 17 + "_" + "B" * 17, "A_B", "Name Surname_X", "Name_", "_Name"]
        for n in ok:
            self.assertTrue(bot.NICK_RE.match(n), n)
        for n in bad:
            self.assertFalse(bot.NICK_RE.match(n), n)

    def test_junk(self):
        self.assertTrue(bot.has_junk("!!!!!!!!!!"))
        self.assertTrue(bot.has_junk("__________x"))
        self.assertFalse(bot.has_junk("Продам дом    недорого"))
        self.assertFalse(bot.has_junk("!!! купи !!!"))

    def test_cat_subs(self):
        self.assertIn("Эксклюзив", bot.CAT_SUBS["Транспорт"])
        self.assertIn("Казахстан", bot.CAT_SUBS["Номера"])
        self.assertEqual(bot.CAT_SUBS["Бизнесы"], [])
        for cat, subs in bot.CAT_SUBS.items():
            self.assertTrue(subs or cat == "Бизнесы")

    def test_price_digits_only(self):
        import webapp
        self.assertEqual(webapp.parse_price("5кк"), 5_000_000)
        self.assertEqual(webapp.parse_price("5 200 000"), 5200000)
        self.assertIsNone(webapp.parse_price("нет цены"))
        self.assertIsNone(webapp.parse_price(""))

    def test_cases_category(self):
        self.assertIn("Кейсы", bot.CATEGORIES)
        self.assertEqual(len(bot.CASES), 17)
        for name in ("Форсаж", "Тёмные дела", "Велесова ночь 1", "Велесова ночь 2",
                     "Оперской", "Новогодний", "Чёрное золото", "Охотничий",
                     "Египетская сила", "Рождественский экспресс", "Путь воина",
                     "Пиратский", "Проклятие Велеса", "Бандитский",
                     "Тихая роскошь", "Мандариновый кейс"):
            self.assertIn(name, bot.CAT_SUBS["Кейсы"])

    def test_price_label_format(self):
        for raw, want in (("1000", "1.000"), ("1000000", "1.000.000"),
                          ("10000000", "10.000.000"), ("100000000", "100.000.000")):
            self.assertIn(want, bot.price_label(raw), raw)

    def test_game_identity_unique(self):
        bot.init_db()
        uid1, uid2 = 9001, 9002
        bot.q("INSERT OR REPLACE INTO users (user_id, game_nick, game_id, first_seen, last_seen) VALUES (?,?,?,?,?)",
              (uid1, bot.enc("Player_One"), bot.enc("123456"), 0, 0))
        bot.sync_game_hashes()
        nick_h = bot.uhash("player_one")
        id_h = bot.uhash("123456")
        self.assertTrue(bot.game_nick_taken(nick_h, uid2))
        self.assertTrue(bot.game_id_taken(id_h, uid2))
        self.assertFalse(bot.game_nick_taken(nick_h, uid1))   # себе можно оставить свой ник
        self.assertFalse(bot.game_id_taken(id_h, uid1))
        bot.q("DELETE FROM users WHERE user_id IN (?,?)", (uid1, uid2))


class TestRoles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _fresh_bot()
        bot.init_db()

    def test_owner_absolute(self):
        self.assertTrue(bot.is_owner(111))           # OWNER_ID
        self.assertFalse(bot.is_owner(222))
        bot.q("INSERT OR IGNORE INTO admins (user_id, added_by, ts) VALUES (222,111,0)")
        self.assertTrue(bot.is_admin(222))
        self.assertFalse(bot.is_owner(222))          # админ ≠ владелец при заданном OWNER_ID

    def test_owner_cannot_be_removed(self):
        self.assertNotEqual(bot.set_admin("111", False, 111), "ok")
        self.assertTrue(bot.is_admin(111))

    def test_admin_grant_and_revoke(self):
        self.assertEqual(bot.set_admin("333", True, 111), "ok")
        self.assertTrue(bot.is_admin(333))
        self.assertEqual(bot.set_admin("333", False, 111), "ok")
        self.assertFalse(bot.is_admin(333))

    def test_support_role(self):
        bot.q("INSERT OR IGNORE INTO supporters (user_id) VALUES (444)")
        self.assertTrue(bot.is_support(444))
        self.assertFalse(bot.is_mod(444))            # поддержка ≠ модератор
        self.assertIn(444, bot.staff_ids())
        bot.q("DELETE FROM supporters WHERE user_id=444")

    def test_pending_grant_support(self):
        bot.queue_grant(bot.uhash("newbie_user"), "support", "", 111)
        bot.q("INSERT INTO users (user_id, username_h, first_seen, last_seen) VALUES (555,?,0,0)",
              (bot.uhash("newbie_user"),))
        bot.apply_pending_grants(555, "newbie_user")
        self.assertTrue(bot.is_support(555))


class TestLogQueue(unittest.TestCase):
    def test_log_event_never_raises(self):
        bot.log_event("// тестовое событие")
        # worker не запущен — событие просто лежит в очереди, исключений нет


if __name__ == "__main__":
    unittest.main(verbosity=2)
