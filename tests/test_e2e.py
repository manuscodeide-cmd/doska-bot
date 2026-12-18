"""E2E-тест: полный путь объявления через WebApp + модерация + отзывы.
Запуск: python tests/test_e2e.py
"""
import hashlib
import asyncio
import hmac
import json
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from urllib.parse import urlencode

_TMP = tempfile.mkdtemp(prefix="doska-e2e-")
os.environ["DATA_DIR"] = _TMP
os.environ["DB_PATH"] = os.path.join(_TMP, "data.db")
os.environ["BOT_TOKEN"] = "999999:TEST_TOKEN_E2E"
os.environ["OWNER_ID"] = "111"
os.environ["CHANNEL_ID"] = ""
os.environ["MODERATION_CHAT_ID"] = "-100111"
os.environ["LOG_CHANNEL_ID"] = ""
os.environ["DOSKA_SKIP_DATA_MIGRATION"] = "1"
os.environ["AD_INTERVAL"] = "0"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import importlib  # noqa: E402
import bot  # noqa: E402
# env этого файла выставлен выше — перезагружаем модуль, чтобы его
# конфиг победил, даже если bot уже импортировал другой тест
bot = importlib.reload(bot)

_ENV = {
    "DATA_DIR": _TMP, "DB_PATH": os.path.join(_TMP, "data.db"),
    "BOT_TOKEN": "999999:TEST_TOKEN_E2E", "OWNER_ID": "111",
    "CHANNEL_ID": "", "MODERATION_CHAT_ID": "-100111", "LOG_CHANNEL_ID": "",
    "DOSKA_SKIP_DATA_MIGRATION": "1", "AD_INTERVAL": "0",
}

def _fresh_bot():
    """См. test_core._fresh_bot — env применяем заново перед каждым классом."""
    for k, v in _ENV.items():
        os.environ[k] = v
    global bot
    bot = importlib.reload(bot)

import webapp  # noqa: E402
from aiohttp import ClientSession, FormData  # noqa: E402

TOKEN = os.environ["BOT_TOKEN"]
PORT = 18777
BASE = f"http://127.0.0.1:{PORT}"


class StubBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, *a, **k):
        self.sent.append((a, k))
        return SimpleNamespace(message_id=1, chat=SimpleNamespace(id=-100111))

    async def send_photo(self, *a, **k):
        self.sent.append((a, k))
        return SimpleNamespace(message_id=1, chat=SimpleNamespace(id=-100111))

    async def send_media_group(self, *a, **k):
        return []

    async def delete_message(self, *a, **k):
        return True

    async def edit_message_text(self, *a, **k):
        return SimpleNamespace(message_id=1)


def init_data(uid, username="tester", name="Tester"):
    user = json.dumps({"id": uid, "username": username, "first_name": name},
                      separators=(",", ":"))
    pairs = {"auth_date": str(int(time.time())), "query_id": "e2e", "user": user}
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


def _jpeg():
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 30, 30)).save(buf, "JPEG")
    return buf.getvalue()


PHOTO = _jpeg()


def ad_form(photos=1, **kw):
    f = FormData()
    base = dict(kind="sell", category="Скины", subcategory="Обычные",
                title="Тестовое объявление", price="1000000",
                description="Очень хорошее состояние, всё работает",
                nick="Test_Player", tg="1")
    for k, v in {**base, **kw}.items():
        f.add_field(k, str(v))
    # без файлового поля aiohttp шлёт form как urlencoded — сервер ждёт multipart
    for i in range(photos):
        f.add_field("f", PHOTO, filename=f"p{i}.jpg", content_type="image/jpeg")
    return f


class TestE2E(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        _fresh_bot()
        bot.init_db()
        cls.stub = StubBot()

    async def asyncSetUp(self):
        if not hasattr(self, "sess"):
            self.runner = await webapp.start(bot, self.stub, PORT)
            self.sess = ClientSession()

    async def asyncTearDown(self):
        await self.sess.close()
        await self.runner.cleanup()

    def hdr(self, uid, username="tester"):
        return {"X-Init-Data": init_data(uid, username=username)}

    async def api(self, method, path, uid=5000, **kw):
        # Тестовые пользователи проходят ключевой доступ — гейт проверяется отдельно.
        bot.q("""INSERT INTO users(user_id,access,rules_accepted,first_seen,last_seen) VALUES(?,1,1,0,0)
                 ON CONFLICT(user_id) DO UPDATE SET access=1,rules_accepted=1""", (uid,))
        kw.setdefault("headers", self.hdr(uid))
        async with getattr(self.sess, method)(BASE + path, **kw) as r:
            try:
                data = await r.json()
            except Exception:
                data = None
            return r.status, data

    async def post_ad(self, uid=5000, expect=200, **kw):
        status, data = await self.api("post", "/api/ads", uid=uid, data=ad_form(**kw))
        self.assertEqual(status, expect, f"{kw}: {data}")
        return data

    async def approve(self, ad_id, actor=111):
        ok, msg = await bot.approve_ad(self.stub, bot.get_ad(ad_id), actor)
        self.assertTrue(ok, msg)

    async def test_deals_lifecycle_and_permissions(self):
        seller, buyer, other = 71001, 71002, 71003
        ad = await self.post_ad(uid=seller, title='Скин для сделки')
        aid = ad['id']
        await self.approve(aid)
        for uid in (buyer, other):
            code, data = await self.api('post','/api/offer',uid=uid,json={'id':aid,'amount':900000})
            self.assertEqual(code,200,data)
        oid = bot.q('SELECT id FROM offers WHERE ad_id=? AND buyer_id=?',(aid,buyer),'one')['id']
        other_oid = bot.q('SELECT id FROM offers WHERE ad_id=? AND buyer_id=?',(aid,other),'one')['id']
        attempts = await asyncio.gather(*(self.api('post','/api/offer/act',uid=seller,json={'id':oid,'action':'accept'}) for _ in range(2)))
        self.assertEqual([code for code,_ in attempts],[200,200]); did=attempts[0][1]['deal_id']
        self.assertEqual(attempts[1][1]['deal_id'],did)
        code, _ = await self.api('post','/api/offer/act',uid=seller,json={'id':other_oid,'action':'accept'})
        self.assertEqual(code,409)
        code, data = await self.api('get','/api/deals',uid=other)
        self.assertEqual(data['items'],[])
        code, _ = await self.api('get','/api/admin/deals',uid=buyer)
        self.assertEqual(code,403)
        code, data = await self.api('get','/api/admin/deals',uid=111)
        self.assertEqual(code,200); self.assertIn(did,[d['id'] for d in data['items']])
        async def change(uid, action, expected):
            code, data = await self.api('post','/api/deals/action',uid=uid,json={'id':did,'action':action})
            self.assertEqual(code,expected,data)
            return data
        await change(other,'handover',404)
        await change(buyer,'confirm',409)
        await change(buyer,'handover',409)
        code, _ = await self.api('post','/api/sold',uid=seller,json={'id':aid})
        self.assertEqual(code,409)
        await change(seller,'handover',200)
        await change(seller,'handover',200)
        await change(buyer,'cancel',409)
        result = await change(buyer,'confirm',200)
        await change(buyer,'confirm',200)
        self.assertEqual([x['status'] for x in result['deal']['history']],['agreed','handed_over','completed'])
        self.assertEqual(result['deal']['title'],'Скин для сделки')
        self.assertEqual(bot.get_ad(aid)['buyer_id'],buyer)
        self.assertEqual(bot.get_ad(aid)['status'],'sold')
        # A fresh server over the same temporary DB restores the actual history.
        await self.runner.cleanup(); self.runner = await webapp.start(bot,self.stub,PORT)
        code,data = await self.api('get','/api/deals',uid=buyer)
        self.assertEqual(code,200); self.assertEqual(data['items'][0]['status'],'completed')

    async def test_cancel_and_paginated_feed(self):
        seller,buyer=71101,71102
        ad=await self.post_ad(uid=seller,title='Скин отмена сделки')
        aid=ad['id']; await self.approve(aid)
        for _ in range(2):
            code,data=await self.api('post','/api/offer',uid=buyer,json={'id':aid,'at_price':True})
            self.assertEqual(code,200,data)
            oid=bot.q("SELECT id FROM offers WHERE ad_id=? AND status='new'",(aid,),'one')['id']
            code,data=await self.api('post','/api/offer/act',uid=seller,json={'id':oid,'action':'accept'})
            self.assertEqual(code,200,data); did=data['deal_id']
            for attempt in range(2):
                code,data=await self.api('post','/api/deals/action',uid=buyer,json={'id':did,'action':'cancel'})
                self.assertEqual(code,200,data)
                self.assertEqual(len(data['deal']['history']),2)
        self.assertEqual(bot.get_ad(aid)['status'],'active')
        await self.approve((await self.post_ad(uid=71103,title='Второй скин страницы'))['id'])
        code,p1=await self.api('get','/api/ads?limit=1',uid=buyer)
        self.assertEqual(code,200); self.assertIsNotNone(p1['next'])
        code,p2=await self.api('get',f"/api/ads?limit=1&before={p1['next']}",uid=buyer)
        self.assertEqual(code,200); self.assertNotEqual(p1['items'][0]['id'],p2['items'][0]['id'])

    async def test_access_key_and_rules_gate(self):
        uid=73001; other=73002; key='KPTESTONLY123456'
        bot.q('INSERT INTO access_keys(key) VALUES(?)',(webapp.access_key_hash(bot,key),))
        async def req(method,path,user,**kwargs):
            async with self.sess.request(method,BASE+path,headers=self.hdr(user),**kwargs) as r:
                return r.status,await r.json()
        code,_=await req('GET','/api/ads',uid); self.assertEqual(code,403)
        code,data=await req('POST','/api/key',uid,json={'key':key}); self.assertEqual(code,200); self.assertTrue(data['need_rules'])
        code,_=await req('POST','/api/key',uid,json={'key':key,'accept_rules':True}); self.assertEqual(code,200)
        code,_=await req('GET','/api/ads',uid); self.assertEqual(code,200)
        code,_=await req('POST','/api/key',other,json={'key':key,'accept_rules':True}); self.assertEqual(code,400)
        bot.q('UPDATE users SET access=1,rules_accepted=0 WHERE user_id=?',(other,))
        code,_=await req('POST','/api/theme',other,json={'theme':'dark'}); self.assertEqual(code,403)
        code,_=await req('POST','/api/rules',other,json={}); self.assertEqual(code,200)
        code,_=await req('POST','/api/theme',other,json={'theme':'dark'}); self.assertEqual(code,200)

    async def test_theme_and_malformed_requests(self):
        uid=72001
        for theme in ('light','dark','minimal','premium','mint','violet'):
            code, data = await self.api('post','/api/theme',uid=uid,json={'theme':theme})
            self.assertEqual(code,200,data)
            code, data = await self.api('get','/api/me',uid=uid)
            self.assertEqual(data['theme'],theme)
        code,_ = await self.api('post','/api/theme',uid=uid,json={'theme':'invalid'})
        self.assertEqual(code,400)
        code,_ = await self.api('post','/api/theme',uid=uid,json=['dark'])
        self.assertEqual(code,400)
        async with self.sess.get(BASE+'/api/me',headers={'X-Init-Data':init_data(uid)+'&auth_date=0'}) as r:
            self.assertEqual(r.status,401)
        async with self.sess.get(BASE+'/api/me') as r:
            self.assertEqual(r.status,401)

    async def test_full_flow_and_reviews(self):
        async with self.sess.get(BASE + "/health") as r:
            self.assertEqual(r.status, 200)

        # продавец подаёт объявление -> модерация -> активно
        d = await self.post_ad(uid=5000, title="Скин для теста отзывов")
        ad_id = d["id"]
        self.assertEqual(bot.get_ad(ad_id)["status"], "pending")
        await self.approve(ad_id)
        self.assertEqual(bot.get_ad(ad_id)["status"], "active")

        # лента
        status, feed = await self.api("get", "/api/ads", uid=5000)
        self.assertEqual(status, 200)
        self.assertIn(ad_id, {a["id"] for a in feed["items"]})

        # покупатель открывает контакты -> может оставить отзыв
        status, _ = await self.api("post", "/api/tear", uid=6000, json={"id": ad_id})
        self.assertEqual(status, 200)
        status, rv = await self.api("get", f"/api/reviews?ad_id={ad_id}", uid=6000)
        self.assertEqual(status, 200, rv)
        self.assertTrue(rv["can"], rv.get("reason"))

        # оставляет отзыв
        status, data = await self.api("post", "/api/review", uid=6000,
                                      json={"id": ad_id, "rating": 5,
                                            "text": "Всё отлично, быстро", "tips": "Отвечает сразу"})
        self.assertEqual(status, 200, data)
        # отзыв ушёл на модерацию: публично его ещё нет, повторно оставить нельзя
        status, rv = await self.api("get", f"/api/reviews?ad_id={ad_id}", uid=6000)
        self.assertEqual(rv["count"], 0)
        self.assertFalse(rv["can"])
        self.assertIn("проверке", rv["reason"])
        rid = bot.q("SELECT id FROM reviews WHERE ad_id=? AND user_id=?", (ad_id, 6000), "one")["id"]
        # модератор одобряет
        bot.q("UPDATE reviews SET status='active' WHERE id=?", (rid,))
        status, rv = await self.api("get", f"/api/reviews?ad_id={ad_id}", uid=6000)
        self.assertEqual(rv["count"], 1)
        self.assertEqual(rv["items"][0]["rating"], 5)
        self.assertEqual(rv["items"][0]["text"], "Всё отлично, быстро")

        # второй отзыв тому же — 409
        status, data = await self.api("post", "/api/review", uid=6000,
                                      json={"id": ad_id, "rating": 1, "text": "дубль"})
        self.assertEqual(status, 409)

        # продавец не может оценить своё
        status, data = await self.api("post", "/api/review", uid=5000,
                                      json={"id": ad_id, "rating": 5, "text": "сам себе"})
        self.assertEqual(status, 400)

        # без открытия контактов — нельзя
        status, data = await self.api("post", "/api/review", uid=7000,
                                      json={"id": ad_id, "rating": 5, "text": "не покупал"})
        self.assertEqual(status, 400)

        # жалоба на отзыв
        rid = rv["items"][0]["id"]
        status, data = await self.api("post", "/api/review/report", uid=7000,
                                      json={"id": rid, "reason": "фейк"})
        self.assertEqual(status, 200, data)
        # повторная жалоба на тот же отзыв в течение суток — 429
        status, data = await self.api("post", "/api/review/report", uid=7000,
                                      json={"id": rid, "reason": "снова"})
        self.assertEqual(status, 429)

        # «полезный отзыв»: отметка и счётчик
        status, data = await self.api("post", "/api/review/helpful", uid=8000, json={"id": rid})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["on"])
        self.assertEqual(data["helpful"], 1)
        status, rv3 = await self.api("get", f"/api/reviews?ad_id={ad_id}", uid=8000)
        it = next(x for x in rv3["items"] if x["id"] == rid)
        self.assertTrue(it["helped"])
        self.assertEqual(it["helpful"], 1)
        # повторное нажатие снимает отметку
        status, data = await self.api("post", "/api/review/helpful", uid=8000, json={"id": rid})
        self.assertFalse(data["on"])
        self.assertEqual(data["helpful"], 0)

        # отзывы уровня продавца: новое объявление того же продавца показывает старые отзывы
        d2 = await self.post_ad(uid=5000, title="Второй лот продавца")
        await self.approve(d2["id"])
        status, rv2 = await self.api("get", f"/api/reviews?ad_id={d2['id']}", uid=8000)
        self.assertEqual(status, 200, rv2)
        self.assertEqual(rv2["count"], 1)
        self.assertEqual(rv2["items"][0]["ad"], "Скин для теста отзывов")
        # на новом объявлении отзыв оставить нельзя без открытия контактов
        self.assertFalse(rv2["can"])

    async def test_edit_renew_sold_fav_view(self):
        d = await self.post_ad(uid=5000, title="Объявление на редактирование")
        ad_id = d["id"]
        await self.approve(ad_id)

        status, data = await self.api("post", "/api/ad/update", uid=5000,
                                      json={"id": ad_id, "kind": "sell", "category": "Скины",
                                            "subcategory": "Обычные", "title": "Скин обновлённый",
                                            "price": "1500000", "description": "Описание после правки объявления",
                                            "contact": "@tester", "nick": "Test_Player"})
        self.assertEqual(status, 200, data)
        self.assertEqual(bot.get_ad(ad_id)["status"], "pending")
        await self.approve(ad_id)
        self.assertEqual(bot.get_ad(ad_id)["title"], "Скин обновлённый")

        # «продлить»: имитируем истёкшее
        bot.q("UPDATE ads SET status='expired', expires_at=? WHERE id=?",
              (int(time.time()) - 10, ad_id))
        status, me = await self.api("get", "/api/me", uid=5000)
        item = next(a for a in me["mine"] if a["id"] == ad_id)
        self.assertEqual(item["status"], "expired")
        webapp.EDIT_LAST.clear()   # в тесте имитируем повторную подачу без паузы EDIT_GAP
        status, data = await self.api("post", "/api/ad/update", uid=5000,
                                      json={"id": ad_id, "kind": "sell", "category": "Скины",
                                            "subcategory": "Обычные", "title": "Скин обновлённый",
                                            "price": "1500000", "description": "Описание после правки объявления",
                                            "contact": "@tester", "nick": "Test_Player"})
        self.assertEqual(status, 200, data)
        await self.approve(ad_id)
        ad = bot.get_ad(ad_id)
        self.assertEqual(ad["status"], "active")
        self.assertGreater(ad["expires_at"], int(time.time()))

        status, _ = await self.api("post", "/api/view", uid=6000, json={"id": ad_id})
        self.assertEqual(status, 200)
        # профиль «поклонника» — в пуше должно быть имя из профиля, а не @username
        await self.api("post", "/api/profile", uid=6000,
                       json={"name": "Fan One", "bio": "", "game_nick": "Fan_Nick",
                             "game_id": "11-22-33", "tg_link": True})
        status, _ = await self.api("post", "/api/fav", uid=6000, json={"id": ad_id})
        self.assertEqual(status, 200)
        # автор получил пуш о первом лайке с именем и номером из профиля; без дублей
        fav_msgs = [s for s in self.stub.sent if s[0] and s[0][0] == 5000 and "избранном" in str(s)]
        self.assertTrue(fav_msgs, "нет уведомления автору о лайке")
        # в пуше — игровой ник и номер, реальное имя не светится
        self.assertTrue(any("Fan_Nick" in str(s) and "112233" in str(s) for s in fav_msgs),
                        "в пуше нет игрового ника/номера поклонника")
        self.assertFalse(any("Fan One" in str(s) for s in fav_msgs),
                         "в пуше засветилось реальное имя")
        self.assertEqual(bot.q("SELECT COUNT(*) AS n FROM fav_notified WHERE ad_id=? AND user_id=?",
                               (ad_id, 6000), "one")["n"], 1)
        status, _ = await self.api("post", "/api/fav", uid=6000, json={"id": ad_id})  # снять
        status, _ = await self.api("post", "/api/fav", uid=6000, json={"id": ad_id})  # снова
        self.assertEqual(bot.q("SELECT COUNT(*) AS n FROM fav_notified WHERE ad_id=? AND user_id=?",
                               (ad_id, 6000), "one")["n"], 1)
        status, feed = await self.api("get", "/api/ads", uid=6000)
        it = next(a for a in feed["items"] if a["id"] == ad_id)
        self.assertGreaterEqual(it["views"], 1)
        self.assertGreaterEqual(it["likes"], 1)

        status, data = await self.api("post", "/api/sold", uid=5000, json={"id": ad_id})
        self.assertEqual(status, 200, data)
        self.assertEqual(bot.get_ad(ad_id)["status"], "sold")

    async def test_validation_and_limits(self):
        for kw in (dict(nick="Nick_123"), dict(description="коротко"), dict(title="x" * 90)):
            status, data = await self.api("post", "/api/ads", uid=6100, data=ad_form(**kw))
            self.assertEqual(status, 400, f"{kw}: {data}")

        ids = []
        for i in range(4):
            d = await self.post_ad(uid=6100, title=f"Лимит тест {i}", price=str(100000 + i))
            ids.append(d["id"])
        # лимиты на количество объявлений сняты — 4-я подача тоже проходит
        for i in ids:
            await self.approve(i)
        # дубликат активного объявления -> 409
        status, data = await self.api("post", "/api/ads", uid=6100,
                                      data=ad_form(title="Лимит тест 0", price="100000"))
        self.assertEqual(status, 409)

    async def test_profile_uniqueness(self):
        status, data = await self.api("post", "/api/profile", uid=5000,
                                      json={"name": "Tester One", "bio": "Привет",
                                            "game_nick": "Unique_Nick", "game_id": "22-22-88",
                                            "tg_link": True})
        self.assertEqual(status, 200, data)
        status, data = await self.api("post", "/api/profile", uid=7999,
                                      json={"name": "Other", "bio": "", "game_nick": "unique_nick",
                                            "game_id": "", "tg_link": True})
        self.assertEqual(status, 400)
        self.assertIn("ник", data["error"].lower())
        status, data = await self.api("post", "/api/profile", uid=5000,
                                      json={"name": "Tester One", "bio": "Привет2",
                                            "game_nick": "Unique_Nick", "game_id": "22-22-88",
                                            "tg_link": True})
        self.assertEqual(status, 200, data)


if __name__ == "__main__":
    unittest.main(verbosity=2)
