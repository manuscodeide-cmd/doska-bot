"""Mini App: API + раздача index.html. Вход через Telegram, регистрация не нужна."""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from urllib.parse import parse_qsl

from aiohttp import web

HERE = os.path.dirname(os.path.abspath(__file__))
NAME_RE = re.compile(r"^[0-9a-f]{32}(_t)?\.jpg$")
THUMB_PX = 1800
MAX_SIDE = 2560
# Dev-вход без Telegram удалён: авторизация только через initData бота.
CAR_DB_PATH = os.path.join(HERE, "car_db.js")
BIZ_DB_PATH = os.path.join(HERE, "biz_db.js")


def parse_price(text):
    """«5кк», «5 200 000 $», «1.5кк», «300к» -> число (для сортировки). Нет числа -> None."""
    t = (text or "").lower().replace("\u00a0", " ")
    m = re.search(r"(\d+(?:[ .,]\d+)*)\s*(млрд|ккк|kkk|млн|кк|kk|к|k|м|m)?(?![a-zа-я])", t)
    if not m:
        return None
    num, suf = m.group(1), m.group(2)
    mult = {"млрд": 1e9, "ккк": 1e9, "kkk": 1e9, "млн": 1e6, "кк": 1e6, "kk": 1e6, "м": 1e6, "m": 1e6, "к": 1e3, "k": 1e3}.get(suf, 1)
    try:
        v = float(num.replace(" ", "").replace(",", ".")) if suf else float(re.sub(r"[ .,]", "", num))
    except ValueError:
        return None
    return int(v * mult)


def make_thumb(src, dst):
    if os.path.exists(dst):
        return
    from PIL import Image, ImageOps
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.thumbnail((THUMB_PX, THUMB_PX))
        # уникальный tmp: миниатюру могут запросить одновременно несколько человек
        tmp = dst + "." + uuid.uuid4().hex + ".tmp"
        try:
            im.save(tmp, "JPEG", quality=90, optimize=True, progressive=True)
        except Exception:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise
    os.replace(tmp, dst)
    try:
        with open(dst + ".px", "w") as f:
            f.write(str(THUMB_PX))
    except OSError:
        pass


def save_photo(blob, dst):
    """Проверяет JPEG и пересохраняет в безопасном размере. True/False."""
    try:
        from PIL import Image, ImageOps
        import io
        Image.MAX_IMAGE_PIXELS = 30_000_000
        with Image.open(io.BytesIO(blob)) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            im.thumbnail((MAX_SIDE, MAX_SIDE))
            tmp = dst + "." + uuid.uuid4().hex + ".tmp"
            try:
                im.save(tmp, "JPEG", quality=92, optimize=True, progressive=True)
            except Exception:
                if os.path.exists(tmp):
                    os.remove(tmp)
                raise
        os.replace(tmp, dst)
        return True
    except Exception:
        if os.path.exists(dst):
            try:
                os.remove(dst)
            except OSError:
                pass
        return False


HITS = {}
BUG_LAST = {}


def verify(init_data: str, token: str, max_age=86400):
    pairs = dict(parse_qsl(init_data or "", keep_blank_values=True))
    got = pairs.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not got or not hmac.compare_digest(calc, got):
        return None
    try:
        if time.time() - int(pairs.get("auth_date", "0")) > max_age:
            return None
        return json.loads(pairs["user"])
    except (ValueError, KeyError):
        return None


async def start(B, bot, port):
    """B — модуль bot.py (q, get_ad, enc, send_ad, ...)."""
    UPLOADS = B.UPLOADS_DIR
    try:
        os.makedirs(UPLOADS, exist_ok=True)
    except OSError:
        logging.warning("Не удалось создать папку фото %s", UPLOADS)
    B.q("CREATE TABLE IF NOT EXISTS favs (user_id INTEGER, ad_id INTEGER, PRIMARY KEY (user_id, ad_id))")
    B.q("CREATE TABLE IF NOT EXISTS views (user_id INTEGER, ad_id INTEGER, PRIMARY KEY (user_id, ad_id))")
    B.q("""CREATE TABLE IF NOT EXISTS contact_unlocks (
        ad_id INTEGER NOT NULL, user_id INTEGER NOT NULL, ts INTEGER NOT NULL,
        PRIMARY KEY (ad_id, user_id)
    )""")
    B.q("""CREATE TABLE IF NOT EXISTS reviews (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ad_id INTEGER NOT NULL,
        seller_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
        text TEXT DEFAULT '',
        ts INTEGER NOT NULL,
        UNIQUE (ad_id, user_id)
    )""")
    B.q("""CREATE TABLE IF NOT EXISTS fav_sellers (
        user_id INTEGER NOT NULL, seller_id INTEGER NOT NULL,
        notify INTEGER DEFAULT 1, ts INTEGER NOT NULL,
        PRIMARY KEY (user_id, seller_id)
    )""")
    B.q("CREATE INDEX IF NOT EXISTS idx_reviews_seller ON reviews(seller_id)")
    for col in ("vip_until INTEGER DEFAULT 0", "tears INTEGER DEFAULT 0"):
        try:
            B.q(f"ALTER TABLE ads ADD COLUMN {col}")
        except Exception:
            pass
    for col in ("game_nick TEXT DEFAULT ''", "game_id TEXT DEFAULT ''", "tg_link INTEGER DEFAULT 1"):
        try:
            B.q(f"ALTER TABLE users ADD COLUMN {col}")
        except Exception:
            pass
    try:
        B.q("ALTER TABLE reviews ADD COLUMN tips TEXT DEFAULT ''")
    except Exception:
        pass
    # Система варнов для штаба
    B.q("""CREATE TABLE IF NOT EXISTS user_warns (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        moderator_id INTEGER NOT NULL,
        reason TEXT DEFAULT '',
        ts INTEGER NOT NULL
    )""")
    B.q("CREATE INDEX IF NOT EXISTS idx_warns_user ON user_warns(user_id)")
    B.q("CREATE INDEX IF NOT EXISTS idx_warns_ts ON user_warns(ts)")

    @web.middleware
    async def guard(request, handler):
        resp = None
        if request.path.startswith("/api/"):
            user = verify(request.headers.get("X-Init-Data", ""), B.BOT_TOKEN)
            if not user:
                return web.json_response({"error": "Открой доску через бота в Telegram"}, status=401)
            uid = B.touch_user(user)
            B.grant_by_username(user)
            now = time.time()
            recent = [t for t in HITS.get(uid, []) if now - t < 10]
            if len(recent) >= 25:
                return web.json_response({"error": "Слишком часто, подожди пару секунд"}, status=429)
            HITS[uid] = recent + [now]
            if len(HITS) > 5000:
                HITS.clear()
            if not B.is_mod(uid) and B.is_banned(uid):
                return web.json_response({"error": "Доступ закрыт"}, status=403)
            request["user"] = user
        resp = await handler(request)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' 'unsafe-inline' https://telegram.org; style-src 'self' 'unsafe-inline'; font-src 'self'; "
            "img-src 'self' data: blob: https://t.me https://*.t.me; connect-src 'self'; object-src 'none'; base-uri 'none'; "
            "frame-ancestors https://web.telegram.org https://*.telegram.org https://telegram.org")
        resp.headers["Referrer-Policy"] = "no-referrer"
        if "Cache-Control" not in resp.headers:
            resp.headers["Cache-Control"] = "no-store"
        return resp

    AD_SQL = ("SELECT ads.*, (SELECT COUNT(*) FROM favs WHERE ad_id=ads.id) AS likes, "
              "(SELECT COUNT(*) FROM views WHERE ad_id=ads.id) AS views_n, "
              "(SELECT ROUND(AVG(rating), 1) FROM reviews WHERE seller_id=ads.user_id) AS rating, "
              "(SELECT COUNT(*) FROM reviews WHERE seller_id=ads.user_id) AS reviews_n, "
              "(SELECT display_name FROM users WHERE user_id=ads.user_id) AS seller_name FROM ads ")

    def card(ad, now):
        photos = [p.split("/")[-1] for p in json.loads(ad["photos"] or "[]") if str(p).startswith("f:")]
        exp = ad.get("expires_at") or 0
        status = ad["status"]
        if status == "active" and exp and exp <= now:
            status = "expired"
        return {
            "id": ad["id"], "category": ad["category"], "subcategory": ad.get("subcategory") or "",
            "title": ad["title"], "price": B.price_label(ad["price"]) or "Цена не указана",
            "price_num": parse_price(ad["price"]),
            "description": ad["description"], "photos": ["/u/" + p for p in photos],
            "thumbs": ["/u/" + p[:-4] + "_t.jpg?v=3" for p in photos],
            "vip": (ad.get("vip_until") or 0) > now, "vip_until": ad.get("vip_until") or 0,
            "tears": ad.get("tears") or 0, "ts": ad["created_at"],
            "status": status, "expires_at": exp, "likes": ad.get("likes") or 0, "views": ad.get("views_n") or 0,
            "rating": ad.get("rating"), "reviews_n": ad.get("reviews_n") or 0,
            "nick": ad.get("nick") or "", "seller_id": ad["user_id"],
            "seller_name": ad.get("seller_name") or f"Игрок {ad['user_id']}",
            "reject_reason": ad.get("reject_reason") or "",
            "tuning": ad.get("tuning") or "", "stage": ad.get("stage") or "", "wear": ad.get("wear") or "",
            "vehicle": ad.get("vehicle") or "",
        }

    async def index(request):
        return web.FileResponse(os.path.join(HERE, "index.html"))

    async def car_db(request):
        return web.FileResponse(CAR_DB_PATH)

    async def biz_db(request):
        return web.FileResponse(BIZ_DB_PATH)

    async def health(request):
        return web.json_response({"ok": True, "service": "doska"})

    async def photo(request):
        name = request.match_info["name"]
        if not NAME_RE.match(name):
            raise web.HTTPNotFound()
        path = os.path.join(UPLOADS, name)
        if name.endswith("_t.jpg"):
            src = os.path.join(UPLOADS, name.replace("_t.jpg", ".jpg"))
            if not os.path.exists(src):
                src = os.path.join(HERE, "uploads", name.replace("_t.jpg", ".jpg"))   # старые фото
            if not os.path.exists(src):
                raise web.HTTPNotFound()
            outdated = False
            if os.path.exists(path):
                try:
                    with open(path + ".px") as f:
                        outdated = f.read().strip() != str(THUMB_PX)
                except OSError:
                    outdated = True
            if not os.path.exists(path) or outdated:
                if outdated:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                # миниатюра создаётся при первом запросе и дальше берётся с диска
                try:
                    await asyncio.get_running_loop().run_in_executor(None, make_thumb, src, path)
                except Exception:
                    path = src
        elif not os.path.exists(path):
            path = os.path.join(HERE, "uploads", name)   # старые фото
        if not os.path.exists(path):
            raise web.HTTPNotFound()
        resp = web.FileResponse(path)
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    async def ads_list(request):
        now = int(time.time())
        uid = request["user"]["id"]
        rows = [B.unpack(r) for r in B.q(
            AD_SQL + "WHERE status='active' AND (expires_at=0 OR expires_at>?) "
                     "ORDER BY id DESC LIMIT 500", (now,), "all")]
        items = [card(a, now) for a in rows]
        # ТОП: выше тот, кто поднял позже (vip_until позже); админский ТОП на дни тоже учитывается
        items.sort(key=lambda a: (not a["vip"], -(a["vip_until"] if a["vip"] else 0), -a["id"]))
        hidden = [r["name"] for r in B.q("SELECT name FROM categories WHERE active=0", fetch="all")]
        return web.json_response({"items": items, "hidden": hidden})

    async def me(request):
        user = request["user"]
        uid = user["id"]
        now = int(time.time())
        mine = []
        for r in B.q(AD_SQL + "WHERE user_id=? ORDER BY id DESC LIMIT 50", (uid,), "all"):
            a = B.unpack(r)
            c = card(a, now)
            c["contact"] = a.get("contact") or ""
            c["game_phone"] = a.get("game_phone") or ""
            mine.append(c)
        role = B.role_name(uid)
        profile = B.public_profile(uid) or {}
        profile["username"] = user.get("username") or ""
        pending = B.q("SELECT COUNT(*) AS n FROM ads WHERE status='pending'", fetch="one")["n"] if role in ("admin", "owner") else 0
        return web.json_response({"id": uid, "role": role, "mine": mine, "favs": favs_of(uid),
                                  "fav_sellers": fav_sellers_of(uid), "profile": profile,
                                  "pending": pending, "promo_left": B.promote_wait(uid),
                                  "server": getattr(B, "SERVER_NAME", "")})

    async def profile_update(request):
        user = request["user"]
        uid = user["id"]
        try:
            d = await request.json()
        except Exception:
            return err("Ошибка")
        name = B.clean(d.get("name", ""))[:40] if "name" in d else None
        bio = B.clean(d.get("bio", ""))[:300] if "bio" in d else None
        if d.get("avatar") == "tg":
            url = str(user.get("photo_url") or "").strip()
            if not url.startswith("https://"):
                return err("В профиле Telegram нет фото")
            B.q("UPDATE users SET avatar_url=? WHERE user_id=?", (url, uid))
        if B.has_junk(name or "") or B.has_junk(bio or ""):
            return err("Убери мусорные символы и эмодзи")
        if name is not None and name and B.URL_RE.search(name):
            return err("Ссылки в имени запрещены")
        if bio is not None and bio and B.URL_RE.search(bio):
            return err("Ссылки в описании запрещены")
        if name is not None:
            if name:
                B.q("UPDATE users SET display_name=?, name_custom=1 WHERE user_id=?", (name, uid))
            else:
                B.q("UPDATE users SET name_custom=0 WHERE user_id=?", (uid,))
        if bio is not None:
            B.q("UPDATE users SET bio=? WHERE user_id=?", (B.enc(bio) if bio else "", uid))
        # Игровой профиль: ник Name_Username и номер/SIM-код 6–7 цифр. Пустое значение очищает поле.
        if "game_nick" in d:
            gn = B.clean(str(d.get("game_nick") or ""))[:33].strip()
            gn = gn.replace(" ", "_")
            if gn and (not B.NICK_RE.match(gn) or any(ch.isdigit() for ch in gn)):
                return err("Игровой ник: латиница, формат Name_Username")
            if gn and B.has_junk(gn):
                return err("Игровой ник: недопустимые символы")
            B.q("UPDATE users SET game_nick=? WHERE user_id=?", (B.enc(gn) if gn else "", uid))
        if "game_id" in d:
            gid = re.sub(r"[\s\-]", "", B.clean(str(d.get("game_id") or "")))[:10]
            if gid and not B.GAME_ID_RE.match(gid):
                return err("Игровой номер: 6–7 цифр, например 222-223 или 222-2223")
            B.q("UPDATE users SET game_id=? WHERE user_id=?", (B.enc(gid) if gid else "", uid))
        if "tg_link" in d:
            B.q("UPDATE users SET tg_link=? WHERE user_id=?", (1 if d.get("tg_link") else 0, uid))
        B.touch_user(user)
        return web.json_response({"ok": True, "profile": B.public_profile(uid)})

    async def user_profile(request):
        try:
            uid = int(request.match_info["uid"])
        except (ValueError, KeyError):
            return err("Пользователь не найден", 404)
        prof = B.public_profile(uid)
        if not prof:
            return err("Пользователь не найден", 404)
        return web.json_response(prof)

    def need(request, admin=False, owner=False, support=False):
        """admin — только админы/владелец; support — модераторы и поддержка;
        по умолчанию — весь staff (модераторы+)."""
        uid = request["user"]["id"]
        ok = ((B.is_owner(uid) or B.is_creator(uid)) if owner
              else (B.is_admin(uid) or B.is_dev(uid)) if admin
              else B.is_mod(uid) or (support and B.is_support(uid)))
        if not ok:
            raise web.HTTPForbidden(text=json.dumps({"error": "Нет доступа"}), content_type="application/json")
        return uid

    def err(msg, code=400):
        return web.json_response({"error": msg}, status=code)

    async def notify_mod(text):
        """Уведомление в группу модерации. Молча пропускаем, если чат не настроен."""
        if not B.MODERATION_CHAT_ID:
            return
        try:
            await bot.send_message(B.MODERATION_CHAT_ID, text)
        except Exception as e:
            logging.warning("Не удалось отправить уведомление в модерацию: %s", e)

    def favs_of(uid):
        return [r["ad_id"] for r in B.q("SELECT ad_id FROM favs WHERE user_id=?", (uid,), "all")]

    def fav_sellers_of(uid):
        return [{"id": r["seller_id"], "notify": bool(r["notify"])}
                for r in B.q("SELECT seller_id, notify FROM fav_sellers WHERE user_id=?", (uid,), "all")]

    async def seller_fav(request):
        """Подписка/отписка на продавца. {id, on?, notify?} -> {favs, notify}."""
        uid = request["user"]["id"]
        try:
            d = await request.json()
            sid = int(d["id"])
        except (ValueError, KeyError, TypeError):
            return err("Ошибка")
        if sid == uid:
            return err("Нельзя подписаться на себя")
        if not B.q("SELECT 1 FROM users WHERE user_id=?", (sid,), "one"):
            return err("Продавец не найден", 404)
        if "notify" in d and "on" not in d:
            B.q("UPDATE fav_sellers SET notify=? WHERE user_id=? AND seller_id=?",
                (1 if d.get("notify") else 0, uid, sid))
        elif d.get("on", True):
            notify = 1 if "notify" not in d else (1 if d.get("notify") else 0)
            B.q("""INSERT INTO fav_sellers (user_id, seller_id, notify, ts) VALUES (?,?,?,?)
                   ON CONFLICT(user_id,seller_id) DO UPDATE SET notify=excluded.notify""",
                (uid, sid, notify, int(time.time())))
        else:
            B.q("DELETE FROM fav_sellers WHERE user_id=? AND seller_id=?", (uid, sid))
        cur = B.q("SELECT notify FROM fav_sellers WHERE user_id=? AND seller_id=?", (uid, sid), "one")
        return web.json_response({"ok": True, "fav_sellers": fav_sellers_of(uid),
                                  "notify": bool(cur["notify"]) if cur else False})

    async def leaderboard(request):
        """kind=users — по XP и активности; kind=sellers — по продажам и отзывам."""
        kind = request.query.get("kind", "users")
        now = int(time.time())
        items = []
        if kind == "sellers":
            rows = B.q("""SELECT u.user_id, u.display_name, u.avatar_url, u.game_nick, u.game_id, u.xp, u.level,
                           (SELECT COUNT(*) FROM ads a WHERE a.user_id=u.user_id AND a.status='sold') AS sold,
                           (SELECT ROUND(AVG(r.rating),1) FROM reviews r WHERE r.seller_id=u.user_id) AS rating,
                           (SELECT COUNT(*) FROM reviews r WHERE r.seller_id=u.user_id) AS reviews,
                           (SELECT COUNT(*) FROM reviews r WHERE r.seller_id=u.user_id AND r.rating>=4) AS pos
                         FROM users u
                         WHERE (SELECT COUNT(*) FROM ads a WHERE a.user_id=u.user_id AND a.status='sold')>0
                            OR (SELECT COUNT(*) FROM reviews r WHERE r.seller_id=u.user_id)>0
                         ORDER BY sold DESC, rating DESC, reviews DESC, u.xp DESC LIMIT 100""", fetch="all")
            for i, r in enumerate(rows, 1):
                items.append({"place": i, "id": r["user_id"], "name": r["display_name"] or f"Игрок {r['user_id']}",
                              "avatar": r["avatar_url"] or "", "game_nick": B.dec(r["game_nick"]) if r["game_nick"] else "",
                              "game_id": B.dec(r["game_id"]) if r["game_id"] else "",
                              "sold": r["sold"] or 0, "rating": r["rating"], "reviews": r["reviews"] or 0,
                              "pos": r["pos"] or 0, "xp": r["xp"] or 0,
                              "level": B.level_info(r["xp"] or 0)["level"]})
        else:
            rows = B.q("""SELECT u.user_id, u.display_name, u.avatar_url, u.game_nick, u.game_id, u.xp, u.level,
                           (SELECT COUNT(*) FROM ads a WHERE a.user_id=u.user_id AND a.status='sold') AS sold,
                           (SELECT ROUND(AVG(r.rating),1) FROM reviews r WHERE r.seller_id=u.user_id) AS rating,
                           (SELECT COUNT(*) FROM reviews r WHERE r.seller_id=u.user_id) AS reviews
                         FROM users u WHERE u.xp>0 OR u.level>1
                         ORDER BY u.xp DESC, sold DESC, u.last_seen DESC LIMIT 100""", fetch="all")
            for i, r in enumerate(rows, 1):
                items.append({"place": i, "id": r["user_id"], "name": r["display_name"] or f"Игрок {r['user_id']}",
                              "avatar": r["avatar_url"] or "", "game_nick": B.dec(r["game_nick"]) if r["game_nick"] else "",
                              "game_id": B.dec(r["game_id"]) if r["game_id"] else "",
                              "sold": r["sold"] or 0, "rating": r["rating"], "reviews": r["reviews"] or 0,
                              "xp": r["xp"] or 0, "level": B.level_info(r["xp"] or 0)["level"]})
        me_row = next((x for x in items if x["id"] == request["user"]["id"]), None)
        return web.json_response({"items": items, "me": me_row["place"] if me_row else 0})

    async def fav(request):
        uid = request["user"]["id"]
        try:
            i = int((await request.json())["id"])
        except (ValueError, KeyError, TypeError):
            return err("Ошибка")
        if not B.q("SELECT 1 FROM ads WHERE id=?", (i,), "one"):
            return err("Объявление не найдено", 404)
        if B.q("DELETE FROM favs WHERE user_id=? AND ad_id=?", (uid, i), "rows") == 0:
            B.q("INSERT OR IGNORE INTO favs (user_id, ad_id) VALUES (?,?)", (uid, i))
        n = B.q("SELECT COUNT(*) AS n FROM favs WHERE ad_id=?", (i,), "one")["n"]
        return web.json_response({"favs": favs_of(uid), "likes": n})

    async def view(request):
        try:
            i = int((await request.json())["id"])
        except (ValueError, KeyError, TypeError):
            return err("Ошибка")
        if not B.q("SELECT 1 FROM ads WHERE id=?", (i,), "one"):
            return err("Объявление не найдено", 404)
        B.q("INSERT OR IGNORE INTO views (user_id, ad_id) VALUES (?,?)", (request["user"]["id"], i))
        return web.json_response({"ok": True})

    async def report(request):
        uid = request["user"]["id"]
        try:
            d = await request.json()
            ad = B.get_ad(int(d["id"]))
        except (ValueError, KeyError, TypeError):
            return err("Ошибка")
        reason = B.clean(d.get("reason", ""))[:200]
        if B.has_junk(reason):
            return err("Убери мусорные символы")
        if reason and B.URL_RE.search(reason):
            return err("Ссылки в жалобе запрещены")
        if not ad or ad["status"] != "active":
            return err("Объявление уже снято", 404)
        B.q("""INSERT INTO reports (ad_id, user_id, reason, status, created_at) VALUES (?,?,?,'open',?)
               ON CONFLICT(ad_id,user_id) DO UPDATE SET reason=excluded.reason,status='open',created_at=excluded.created_at""",
            (ad["id"], uid, reason, int(time.time())))
        n = B.q("SELECT COUNT(*) AS n FROM reports WHERE ad_id=? AND status='open'", (ad["id"],), "one")["n"]
        await notify_mod(
            "// <b>жалоба</b>\n━━━━━━━━━━━━━━━\n\n"
            f"<b>объявление #{ad['id']}</b>\n"
            f"{B.esc(ad['title'])}\n"
            f"{B.esc(ad['category'])} · {B.esc(ad['price'])}\n\n"
            f"автор: id {ad['user_id']}\n"
            f"жалобщик: id {uid}\n"
            f"причина: {B.esc(reason) or '—'}\n"
            f"открытых жалоб: {n}")
        if n >= 3 and B.q("UPDATE ads SET status='pending', channel_msg_ids='[]', moderation_msg_ids='[]', moderated_by=0, moderated_at=0 WHERE id=? AND status='active' AND (expires_at=0 OR expires_at>?)",
                          (ad["id"], int(time.time())), "rows"):
            await B.remove_from_channel(bot, ad)
            fresh = B.get_ad(ad["id"])
            who = f"@{fresh['username']}" if fresh.get("username") else "без @username"
            try:
                await B.deliver_to_moderation(bot, fresh, who)
            except Exception as e:
                logging.warning("Не удалось отправить объявление #%s в модерацию после жалоб: %s", ad["id"], e)
            B.log_moderation(ad["id"], 0, "auto_pending_reports", f"жалоб: {n}", 0)
        return web.json_response({"ok": True})

    async def bug_report(request):
        uid = request["user"]["id"]
        try:
            text = B.clean((await request.json()).get("text", ""))[:1000]
        except Exception:
            return err("Ошибка")
        if len(text) < 3:
            return err("Опиши баг чуть подробнее")
        if B.has_junk(text):
            return err("Убери мусорные символы")
        if B.URL_RE.search(text):
            return err("Ссылки в репорте запрещены")
        now = time.time()
        if now - BUG_LAST.get(uid, 0) < 60:
            return err("Подожди минуту перед следующим репортом", 429)
        BUG_LAST[uid] = now
        await notify_mod(
            "// <b>репорт о баге</b>\n━━━━━━━━━━━━━━━\n\n"
            f"от: id {uid}\n"
            f"{B.esc(text)}")
        return web.json_response({"ok": True})

    async def queue(request):
        need(request, True)   # Штаб — только для админов; модераторы решают в группе
        now = int(time.time())
        items = []
        for r in B.q(AD_SQL + "WHERE status='pending' ORDER BY id LIMIT 50", fetch="all"):
            a = B.unpack(r)
            c = card(a, now)
            c["author"] = f"{'@' + a['username'] if a['username'] else 'без ника'} (id {a['user_id']})"
            c["phone"] = a["contact"]
            c["game_phone"] = a.get("game_phone") or ""
            items.append(c)
        return web.json_response({"items": items, "readonly": True})

    async def staff_act(request):
        """Решения по объявлениям из штаба: одобрить / отклонить / бан автора."""
        uid = need(request)
        try:
            d = await request.json()
            ad = B.get_ad(int(d.get("id", 0)))
        except (ValueError, KeyError, TypeError):
            return err("Ошибка")
        action = d.get("action")
        reason = B.clean(d.get("reason", ""))[:200]

        if action == "ok":
            if not ad:
                return err("Объявление не найдено", 404)
            if ad["status"] != "pending":
                return err("Уже обработано другим модератором", 409)
            ok, msg = await B.approve_ad(bot, ad, uid)
            if not ok:
                return err(msg or "Не удалось одобрить", 409)
            await B.mod_log(bot, f"// <b>одобрено из штаба</b>\n\n#{ad['id']} «{B.esc(ad['title'])}» · кем: id {uid}")
            return web.json_response({"ok": True, "action": "approved"})

        if action == "no":
            if not ad:
                return err("Объявление не найдено", 404)
            if ad["status"] != "pending":
                return err("Уже обработано другим модератором", 409)
            ok, msg = await B.reject_ad(bot, ad, uid, reason or "Отклонено из штаба")
            if not ok:
                return err(msg or "Не удалось отклонить", 409)
            await B.mod_log(bot, f"// <b>отклонено из штаба</b>\n\n#{ad['id']} «{B.esc(ad['title'])}» · причина: {B.esc(reason) or '—'} · кем: id {uid}")
            return web.json_response({"ok": True, "action": "rejected", "reason": reason})

        if action == "ban":
            if not B.is_admin(uid):
                return err("Банить может только админ", 403)
            if not ad:
                return err("Объявление не найдено", 404)
            if B.is_mod(ad["user_id"]):
                return err("Нельзя банить модератора")
            removed = await B.do_ban(bot, ad["user_id"], 0, "бан из панели", uid)
            B.log_moderation(ad["id"], uid, "ban_author", "бан из панели", 0)
            return web.json_response({"ok": True, "removed": removed})

        return err("Неизвестное действие")

    async def admin_mod(request):
        need(request, True)
        try:
            d = await request.json()
            i = int(d["id"])
        except (ValueError, KeyError, TypeError):
            return err("Укажи числовой ID")
        if i <= 0:
            return err("Укажи числовой ID")
        if d.get("on"):
            B.q("INSERT OR IGNORE INTO mods (user_id) VALUES (?)", (i,))
        else:
            B.q("DELETE FROM mods WHERE user_id=?", (i,))
        return web.json_response({"ok": True})

    async def admin_privilege(request):
        need(request, True)
        try:
            d = await request.json()
            who = str(d["who"]).strip()
        except (ValueError, KeyError, TypeError):
            return err("Укажи @username или ID")
        priv = B.PRIV_ALIASES.get(str(d.get("priv", "")).strip().lower(), None)
        if priv is None:
            return err("Привилегия: ютубер, стример или «нет»")
        uid = B.resolve_uid(who)
        has_user = bool(uid and B.q("SELECT 1 FROM users WHERE user_id=?", (uid,), "one"))
        if not has_user:
            name = who.lstrip("@").lower()
            if re.match(r"^[A-Za-z0-9_]{5,32}$", name):
                B.queue_grant(B.uhash(name), "priv", priv, request["user"]["id"])
                return web.json_response({"ok": True, "pending": True})
            return err("Пользователь не найден — проверь @username")
        B.q("UPDATE users SET privilege=? WHERE user_id=?", (priv, uid))
        await B.mod_log(bot, f"// <b>привилегия</b>\n\nid {uid} → {priv or 'нет'} · кем: id {request['user']['id']}")
        return web.json_response({"ok": True})

    async def admin_role(request):
        uid = need(request, True)
        try:
            d = await request.json()
            who = str(d["who"]).strip()
        except (ValueError, KeyError, TypeError):
            return err("Укажи @username или ID")
        role = str(d.get("role", "")).strip().lower()
        if role not in ("admin", "mod", "support", "dev", "creator", "user"):
            return err("Роль: admin, mod, support, dev, creator или user")
        if not B.is_admin(uid):
            return err("Ролями управляют только админы")
        target = B.resolve_uid(who)
        if not target or target == uid:
            return err("Укажи другого пользователя")
        has_user = bool(B.q("SELECT 1 FROM users WHERE user_id=?", (target,), "one"))
        if not has_user and not str(who).lstrip("-").isdigit():
            name = str(who).lstrip("@").lower()
            if role == "admin" and B.is_owner(uid):
                B.queue_grant(B.uhash(name), "admin", "", uid)
                return web.json_response({"ok": True, "pending": True})
            if role == "mod" and B.is_admin(uid):
                B.queue_grant(B.uhash(name), "mod", "", uid)
                return web.json_response({"ok": True, "pending": True})
            if role == "support" and B.is_admin(uid):
                B.queue_grant(B.uhash(name), "support", "", uid)
                return web.json_response({"ok": True, "pending": True})
            if role == "dev" and B.is_admin(uid):
                B.queue_grant(B.uhash(name), "dev", "", uid)
                return web.json_response({"ok": True, "pending": True})
            if role == "creator" and B.is_owner(uid):
                B.queue_grant(B.uhash(name), "creator", "", uid)
                return web.json_response({"ok": True, "pending": True})
            return err("Пользователь не найден — проверь @username")
        if not has_user and role == "user":
            return err("Пользователь не найден — проверь @username")
        if role == "admin":
            if not B.is_owner(uid):
                return err("Админку выдаёт только владелец")
            res = B.set_admin(who, True, uid)
            return err(res) if res != "ok" else web.json_response({"ok": True})
        if role == "creator":
            if not B.is_owner(uid):
                return err("Создателя выдаёт только владелец")
            if B.is_owner(target):
                return err("Владельца понизить нельзя")
            B.q("INSERT OR IGNORE INTO creators (user_id, added_by, ts) VALUES (?,?,?)",
                (target, uid, int(time.time())))
            await B.mod_log(bot, f"// <b>права</b>\n\ncreator + id {target} · кем: id {uid}")
            return web.json_response({"ok": True})
        if role == "dev":
            if B.is_owner(target) or B.is_creator(target):
                return err("Старшему составу роль кодера не нужна")
            B.q("INSERT OR IGNORE INTO devs (user_id, added_by, ts) VALUES (?,?,?)",
                (target, uid, int(time.time())))
            await B.mod_log(bot, f"// <b>права</b>\n\ndev + id {target} · кем: id {uid}")
            return web.json_response({"ok": True})
        if B.is_owner(target):
            return err("Владельца снять нельзя")
        if role == "mod":
            if not B.is_admin(uid):
                return err("Недостаточно прав")
            B.q("INSERT OR IGNORE INTO mods (user_id) VALUES (?)", (target,))
            await B.mod_log(bot, f"// <b>права</b>\n\nmod + id {target} · кем: id {uid}")
            return web.json_response({"ok": True})
        if role == "support":
            if not B.is_admin(uid):
                return err("Недостаточно прав")
            if B.is_mod(target):
                return err("У сотрудника выше по роли поддержка не нужна")
            B.q("INSERT OR IGNORE INTO supporters (user_id) VALUES (?)", (target,))
            await B.mod_log(bot, f"// <b>права</b>\n\nsupport + id {target} · кем: id {uid}")
            return web.json_response({"ok": True})
        if B.is_admin(target) and not B.is_owner(uid):
            return err("Админа снимает только владелец")
        if B.is_creator(target):
            if not B.is_owner(uid):
                return err("Создателя снимает только владелец")
            B.q("DELETE FROM creators WHERE user_id=?", (target,))
        B.q("DELETE FROM devs WHERE user_id=?", (target,))
        B.q("DELETE FROM mods WHERE user_id=?", (target,))
        B.q("DELETE FROM supporters WHERE user_id=?", (target,))
        if B.is_admin(target):
            B.q("DELETE FROM admins WHERE user_id=?", (target,))
        await B.mod_log(bot, f"// <b>права</b>\n\nrole - id {target} (user) · кем: id {uid}")
        return web.json_response({"ok": True})

    async def owner_admin(request):
        uid = need(request, owner=True)
        try:
            d = await request.json()
            target = str(d["who"]).strip()
        except (ValueError, KeyError, TypeError):
            return err("Укажи @username или ID")
        res = B.set_admin(target, bool(d.get("on")), uid)
        if res != "ok":
            return err(res)
        return web.json_response({"ok": True})

    async def admin_vip(request):
        uid = need(request, True)
        try:
            d = await request.json()
            i, days = int(d["id"]), max(0, int(d.get("days") or 0))
        except (ValueError, KeyError, TypeError):
            return err("Укажи номер объявления и дни")
        until = int(time.time()) + days * 86400 if days > 0 else 0
        if not B.q("UPDATE ads SET vip_until=? WHERE id=? AND status='active' AND (expires_at=0 OR expires_at>?)",
                   (until, i, int(time.time())), "rows"):
            return err("Активное объявление не найдено", 404)
        await B.mod_log(bot, f"// <b>ТОП (админ)</b>\n\n#{i} · {days} дн · кем: id {uid}")
        return web.json_response({"ok": True})

    async def admin_overview(request):
        need(request, True)
        ads = {r["status"]: r["n"] for r in B.q("SELECT status, COUNT(*) AS n FROM ads GROUP BY status", fetch="all")}
        users = B.q("SELECT COUNT(*) AS total, SUM(banned=1) AS banned FROM users", fetch="one") or {}
        reports = B.q("SELECT COUNT(*) AS n FROM reports WHERE status='open'", fetch="one")["n"]
        review_reports = B.q("SELECT COUNT(*) AS n FROM review_reports WHERE status='open'", fetch="one")["n"]
        log = []
        for r in B.q("SELECT * FROM moderation_log ORDER BY id DESC LIMIT 20", fetch="all"):
            ad = B.get_ad(r["ad_id"])
            log.append({"ad_id": r["ad_id"], "title": ad["title"] if ad else "?", "actor": r["actor_id"],
                        "action": r["action"], "reason": r["reason"], "ts": r["ts"]})
        modchat_ok, modchat_lines = await B.moderation_diagnostic(bot)
        return web.json_response({
            "ads": ads, "users": {"total": users.get("total") or 0, "banned": users.get("banned") or 0},
            "reports": reports, "review_reports": review_reports,
            "moderation_chat": modchat_ok, "moderation_info": modchat_lines[-1] if modchat_lines else "",
            "modlog": log,
        })

    async def admin_users(request):
        need(request, True)
        needle = (request.query.get("q") or "").strip().lstrip("@")
        where, args = "1=1", []
        if needle:
            by_name = B.resolve_uid(needle) if not needle.lstrip("-").isdigit() else 0
            if needle.lstrip("-").isdigit():
                where, args = "u.user_id=?", [int(needle)]
            elif by_name:
                where, args = "(u.user_id=? OR u.display_name LIKE ?)", [by_name, f"%{needle[:40]}%"]
            else:
                where, args = "u.display_name LIKE ?", [f"%{needle[:40]}%"]
        rows = B.q(f"""SELECT u.user_id, u.display_name, u.xp, u.level, u.banned, u.ban_until, u.first_seen, u.privilege,
                       (SELECT COUNT(*) FROM ads a WHERE a.user_id=u.user_id) AS ads_total,
                       (SELECT COUNT(*) FROM ads a WHERE a.user_id=u.user_id AND a.status='active') AS ads_active,
                       (SELECT COUNT(*) FROM ads a WHERE a.user_id=u.user_id AND a.status='sold') AS ads_sold,
                       (SELECT COUNT(*) FROM reviews r WHERE r.seller_id=u.user_id) AS reviews,
                       (SELECT ROUND(AVG(r.rating),1) FROM reviews r WHERE r.seller_id=u.user_id) AS rating
                     FROM users u WHERE {where} ORDER BY u.last_seen DESC LIMIT 50""", args, "all")
        now = int(time.time())
        for r in rows:
            r["banned"] = bool(r["banned"] and (not r["ban_until"] or r["ban_until"] > now))
            r["role"] = B.role_name(r["user_id"])
        return web.json_response({"items": rows})

    async def admin_staff_online(request):
        need(request, True)
        now = int(time.time())
        ids = sorted(B.staff_ids())
        if not ids:
            return web.json_response({"items": [], "now": now})
        marks = ",".join("?" * len(ids))
        rows = B.q(f"""SELECT user_id, display_name, avatar_url, last_active, privilege
                      FROM users WHERE user_id IN ({marks}) AND last_active>=? ORDER BY last_active DESC""",
                   (*ids, now - 900), "all")
        items = []
        for r in rows:
            uid = r["user_id"]
            role = B.role_name(uid)
            items.append({"id": uid, "name": r.get("display_name") or f"Игрок {uid}",
                          "avatar": r.get("avatar_url") or "", "role": role,
                          "privilege": r.get("privilege") or "", "active": r.get("last_active") or 0})
        return web.json_response({"items": items, "now": now})

    async def admin_bans(request):
        need(request, True)
        now = int(time.time())
        rows = B.q("""SELECT user_id, display_name, ban_until, reason FROM users
                       WHERE banned=1 AND (ban_until=0 OR ban_until>?) ORDER BY last_seen DESC LIMIT 100""",
                  (now,), "all")
        for r in rows:
            r["reason"] = B.dec(r["reason"]) if r["reason"] else ""
        return web.json_response({"items": rows})

    async def admin_user_act(request):
        need(request, True)
        try:
            d = await request.json()
        except (ValueError, KeyError, TypeError):
            return err("Некорректный запрос")
        who = str(d.get("who") or "").strip()
        if who:
            uid = B.resolve_uid(who)
            if not uid:
                return err("Пользователь не найден — проверь @username или ID")
        else:
            try:
                uid = int(d["id"])
            except (ValueError, KeyError, TypeError):
                return err("Укажи ID пользователя")
        action = d.get("action")
        if action == "ban":
            if uid == request["user"]["id"]:
                return err("Нельзя забанить самого себя")
            if B.is_mod(uid):
                return err("Нельзя забанить сотрудника")
            hours = max(0, int(d.get("hours") or 0))
            reason = B.clean(d.get("reason", ""))[:200]
            removed = await B.do_ban(bot, uid, hours, reason, request["user"]["id"])
            await B.mod_log(bot, f"// <b>бан</b>\n\nid {uid} · {hours or 'навсегда'} ч · {B.esc(reason) or '—'} · кем: id {request['user']['id']}")
            return web.json_response({"ok": True, "removed": removed})
        if action == "unban":
            B.q("UPDATE users SET banned=0, ban_until=0 WHERE user_id=?", (uid,))
            if B.CHANNEL_ID:
                try:
                    await bot.unban_chat_member(B.CHANNEL_ID, uid, only_if_banned=True)
                except Exception:
                    pass
            u = B.q("SELECT display_name FROM users WHERE user_id=?", (uid,), "one") or {}
            who = await B.actor_name(bot, request["user"]["id"])
            await notify_mod("// <b>модерация</b>\n━━━━━━━━━━━━━━━\n\n"
                             "// <b>разбан</b>\n\n"
                             f"Игрок: {B.esc(u.get('display_name') or ('id ' + str(uid)))} (id {uid})\n"
                             f"выполнил: {B.esc(who)} · {B.fmt_msk()}")
            return web.json_response({"ok": True})
        return err("Неизвестное действие")

    async def admin_reports(request):
        need(request, support=True)   # жалобы — зона поддержки
        ads = []
        for r in B.q("SELECT * FROM reports WHERE status='open' ORDER BY created_at DESC LIMIT 50", fetch="all"):
            ad = B.get_ad(r["ad_id"])
            ads.append({"id": r["id"], "ad_id": r["ad_id"], "title": ad["title"] if ad else "?",
                        "status": ad["status"] if ad else "?", "user_id": r["user_id"],
                        "reason": r["reason"], "ts": r["created_at"]})
        reviews = []
        for r in B.q("""SELECT rr.id, rr.review_id, rr.user_id, rr.reason, rr.created_at,
                        rv.rating, rv.text, rv.ad_id, rv.seller_id
                      FROM review_reports rr JOIN reviews rv ON rv.id=rr.review_id
                      WHERE rr.status='open' ORDER BY rr.created_at DESC LIMIT 50""", fetch="all"):
            reviews.append({"id": r["id"], "review_id": r["review_id"], "ad_id": r["ad_id"],
                            "seller_id": r["seller_id"], "user_id": r["user_id"], "rating": r["rating"],
                            "text": B.dec(r["text"]), "reason": r["reason"], "ts": r["created_at"]})
        return web.json_response({"ads": ads, "reviews": reviews})

    async def admin_report_close(request):
        need(request, support=True)
        try:
            d = await request.json()
            kind, rid = d["kind"], int(d["id"])
        except (ValueError, KeyError, TypeError):
            return err("Ошибка")
        table = "reports" if kind == "ad" else "review_reports" if kind == "review" else None
        if not table:
            return err("Неизвестный тип")
        B.q(f"UPDATE {table} SET status='closed' WHERE id=?", (rid,))
        return web.json_response({"ok": True})

    async def admin_ad_remove(request):
        uid = need(request, True)
        try:
            d = await request.json()
            ad = B.get_ad(int(d.get("id", 0)))
        except (ValueError, KeyError, TypeError):
            return err("Ошибка")
        if not ad:
            return err("Объявление не найдено", 404)
        await B.remove_from_channel(bot, ad)
        await B.remove_moderation_message(bot, ad)
        B.q("UPDATE ads SET status='removed', moderated_by=?, moderated_at=? WHERE id=?",
            (uid, int(time.time()), ad["id"]))
        B.log_moderation(ad["id"], uid, "remove", B.clean(d.get("reason", ""))[:200], 0)
        who = await B.actor_name(bot, uid)
        await B.mod_log(bot, f"// <b>удалено</b> #{ad['id']} «{B.esc(ad['title'])}»\n"
                            f"Автор: {B.esc(B.ad_author(ad))} (id {ad['user_id']})\n"
                            f"Причина: {B.esc(B.clean(d.get('reason', ''))[:200]) or '—'}\n"
                            f"Выполнил: {B.esc(who)} (id {uid}) · {B.fmt_msk()}")
        try:
            await bot.send_message(ad["user_id"], f"Объявление «{B.esc(ad['title'])}» удалено администратором.")
        except Exception:
            pass
        return web.json_response({"ok": True})

    async def admin_review_delete(request):
        need(request, True)
        try:
            rid = int((await request.json())["id"])
        except (ValueError, KeyError, TypeError):
            return err("Ошибка")
        B.q("DELETE FROM review_reports WHERE review_id=?", (rid,))
        B.q("DELETE FROM reviews WHERE id=?", (rid,))
        return web.json_response({"ok": True})

    async def admin_modlog(request):
        need(request, True)
        return web.json_response({"items": B.q("SELECT * FROM moderation_log ORDER BY id DESC LIMIT 100", fetch="all")})

    async def admin_categories(request):
        need(request, True)
        rows = B.q("SELECT * FROM categories ORDER BY sort, name", fetch="all")
        custom = {r["name"]: r for r in rows}
        names = list(dict.fromkeys(B.CATEGORIES + [r["name"] for r in rows]))
        items = []
        for name in names:
            n = B.q("SELECT COUNT(*) AS n FROM ads WHERE category=?", (name,), "one")["n"]
            items.append({"name": name, "ads": n, "custom": name in custom,
                          "active": name in B.CATEGORIES or bool(custom.get(name, {}).get("active"))})
        return web.json_response({"items": items})

    async def admin_category(request):
        uid = need(request, True)
        try:
            d = await request.json()
            name, on = B.clean(d["name"])[:B.MAX_CATEGORY], bool(d.get("on"))
        except (ValueError, KeyError, TypeError):
            return err("Укажи категорию")
        if not 2 <= len(name) <= B.MAX_CATEGORY or B.URL_RE.search(name) or B.ACC_RE.search(name) or B.has_junk(name):
            return err("Категория: 2–40 символов, без ссылок")
        if name in B.CATEGORIES:
            return err("Базовую категорию нельзя выключить")
        if on:
            B.q("INSERT INTO categories (name, active, sort, created_by, ts) VALUES (?,1,999,?,?) "
                "ON CONFLICT(name) DO UPDATE SET active=1", (name, uid, int(time.time())))
        else:
            B.q("UPDATE categories SET active=0 WHERE name=?", (name,))
        await B.mod_log(bot, f"// <b>категория</b>\n\n«{B.esc(name)}» → {'вкл' if on else 'выкл'} · кем: id {uid}")
        return web.json_response({"ok": True})

    async def create(request):
        user = request["user"]
        uid = user["id"]
        if B.q("SELECT COUNT(*) AS n FROM ads WHERE user_id=? AND status IN ('pending','publishing')", (uid,), "one")["n"] >= B.MAX_PENDING:
            return web.json_response({"error": "У тебя уже есть объявления на проверке"}, status=400)
        if B.q("SELECT COUNT(*) AS n FROM ads WHERE user_id=? AND created_at>?", (uid, int(time.time()) - 86400), "one")["n"] >= B.MAX_PER_DAY:
            return web.json_response({"error": "Лимит на сегодня исчерпан"}, status=400)
        data, files, skipped = {}, [], 0
        reader = await request.multipart()
        async for part in reader:
            if part.name == "f" and len(files) < B.MAX_PHOTOS:
                blob = await part.read(decode=False)
                if blob[:2] == b"\xff\xd8" and len(blob) <= 5_000_000:
                    files.append(blob)
                else:
                    skipped += 1
            elif part.name in ("category", "subcategory", "tg", "title", "price", "description", "phone", "nick", "game_phone", "duration", "tuning", "stage", "wear", "vehicle"):
                data[part.name] = B.clean((await part.text())[:700])
        cat, title, price, desc, phone = (data.get(k, "") for k in ("category", "title", "price", "description", "phone"))
        price = re.sub(r"\s+", "", price)   # цена — только цифры, пробелы-разделители убираем
        nick, gphone = data.get("nick", ""), B.game_phone_digits(data.get("game_phone", ""))
        subcat = data.get("subcategory", "")[:B.MAX_CATEGORY]
        subs = B.CAT_SUBS.get(cat, [])
        tuning, stage, wear = (data.get(k, "")[:200] for k in ("tuning", "stage", "wear"))
        vehicle = data.get("vehicle", "")[:120]
        if cat != "Транспорт":
            tuning = stage = wear = vehicle = ""
        if not phone and user.get("username") and data.get("tg") != "0":
            phone = "@" + user["username"]   # связь через Telegram, привязана автоматически
        err = None
        if not 2 <= len(cat) <= B.MAX_CATEGORY or B.ACC_RE.search(cat) or B.ACC_RE.search(title):
            err = f"Категория: от 2 до {B.MAX_CATEGORY} символов. Аккаунты продавать нельзя"
        elif subs and subcat not in subs:
            err = "Выбери подкатегорию из списка"
        elif not subs and (len(subcat) > B.MAX_CATEGORY or B.URL_RE.search(subcat)):
            err = "Подкатегория указана неверно"
        elif not 3 <= len(title) <= 100:
            err = "Заголовок: от 3 до 100 символов"
        elif not re.fullmatch(r"\d{1,20}", price):
            err = "Цена: только цифры, например 5200000"
        elif not 10 <= len(desc) <= 400:
            err = "Описание: от 10 до 400 символов"
        elif phone and not B.CONTACT_RE.match(phone):
            err = "Контакт указан неверно"
        elif nick and (not B.NICK_RE.match(nick) or any(ch.isdigit() for ch in nick)):
            err = "Ник в игре: только английские буквы, формат Name_Surname"
        elif gphone and not B.GAME_PHONE_RE.match(gphone):
            err = "Номер в игре в формате 22-22-88"
        elif not (phone or nick or gphone):
            err = "Укажи ник или номер в игре, либо поставь @username в Telegram"
        elif any(B.has_junk(x) for x in (title, desc, vehicle, tuning, stage, wear, subcat)):
            err = "Убери мусорные символы и эмодзи из текста"
        elif skipped:
            err = "Не удалось принять фото: нужен JPEG до 5 МБ"
        elif any(B.URL_RE.search(x) for x in (cat, title, price, desc, vehicle)):
            err = "Ссылки в объявлении запрещены"
        if err:
            return web.json_response({"error": err}, status=400)
        # Антидубль: то же название+цена от этого пользователя за сутки не принимаем дважды.
        # title/price в базе зашифрованы — сравниваем после расшифровки по свежим объявлениям.
        tnorm = re.sub(r"\s+", " ", title.strip().lower())
        for r in B.q("""SELECT title, price FROM ads WHERE user_id=?
                        AND status IN ('pending','publishing','active') AND created_at>?""",
                     (uid, int(time.time()) - 86400), "all"):
            rt = B.dec(r["title"]) or r["title"] or ""
            rp = B.dec(r["price"]) or r["price"] or ""
            if (re.sub(r"\s+", " ", rt.strip().lower()) == tnorm and rp == price):
                return web.json_response({"error": "Такое объявление уже подано — отредактируй его вместо дубля"}, status=409)
        paths, saved = [], []
        try:
            for blob in files:
                name = uuid.uuid4().hex + ".jpg"
                if not save_photo(blob, os.path.join(UPLOADS, name)):
                    raise ValueError("bad photo")
                saved.append(name)
                paths.append("f:uploads/" + name)
        except Exception:
            for name in saved:
                try:
                    os.remove(os.path.join(UPLOADS, name))
                except OSError:
                    pass
            return web.json_response({"error": "Не удалось обработать фото: нужен корректный JPEG до 5 МБ"}, status=400)
        try:
            dur = int(data.get("duration", "0") or 0)
        except ValueError:
            dur = 0
        ttl = dur if dur in B.AD_TTL else B.DEFAULT_AD_TTL
        created = int(time.time())
        ad_id = B.q(
            """INSERT INTO ads (user_id, username, category, subcategory, title, price, description, photos, contact, game_phone, nick, status, created_at, expires_at, tuning, stage, wear, vehicle)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (uid, B.enc(user.get("username")), cat, subcat, B.enc(title), B.enc(price), B.enc(desc),
             B.enc(json.dumps(paths)), B.enc(phone), B.enc(B.fmt_game_phone(gphone)), B.enc(nick), "pending", created, created + ttl,
             tuning, stage, wear, vehicle))
        ad = B.get_ad(ad_id)
        who = f"@{user['username']}" if user.get("username") else "без @username"
        try:
            await B.deliver_to_moderation(bot, ad, who)
        except Exception as e:
            logging.error("Объявление #%s из Mini App не доставлено в модерацию: %s: %s", ad_id, type(e).__name__, e)
        await B.mod_log(bot, f"// <b>объявление</b>\n\n#{ad_id} «{B.esc(title)}» · {who} · {B.esc(price)}")
        return web.json_response({"ok": True, "id": ad_id})

    async def ad_update(request):
        user = request["user"]
        uid = user["id"]
        try:
            d = await request.json()
            ad = B.get_ad(int(d.get("id", 0)))
        except (ValueError, KeyError, TypeError):
            return err("Ошибка")
        if not ad or ad["user_id"] != uid:
            return err("Нет доступа", 403)
        if ad["status"] not in ("pending", "rejected", "active"):
            return err("Редактировать можно только объявления на проверке, отклонённые или активные")
        cat = B.clean(d.get("category", ""))[:B.MAX_CATEGORY]
        subcat = B.clean(d.get("subcategory", ""))[:B.MAX_CATEGORY]
        subs = B.CAT_SUBS.get(cat, [])
        price = re.sub(r"\s+", "", B.clean(d.get("price", "")))[:20]
        title = B.clean(d.get("title", ""))[:100]
        desc = B.clean(d.get("description", ""))[:400]
        phone = B.clean(d.get("contact") or d.get("phone") or "")[:100]
        nick = B.clean(d.get("nick", ""))[:33]
        gphone = B.game_phone_digits(d.get("game_phone", ""))
        tuning = B.clean(d.get("tuning", ""))[:200]
        stage = B.clean(d.get("stage", ""))[:200]
        wear = B.clean(d.get("wear", ""))[:200]
        vehicle = B.clean(d.get("vehicle", ""))[:120]
        if cat != "Транспорт":
            tuning = stage = wear = vehicle = ""
        if not phone and user.get("username") and d.get("tg") != "0":
            phone = "@" + user["username"]
        problem = None
        if not 2 <= len(cat) <= B.MAX_CATEGORY or B.ACC_RE.search(cat) or B.ACC_RE.search(title):
            problem = "Категория: от 2 до 40 символов. Аккаунты продавать нельзя"
        elif subs and subcat not in subs:
            problem = "Выбери подкатегорию из списка"
        elif not subs and (len(subcat) > B.MAX_CATEGORY or B.URL_RE.search(subcat)):
            problem = "Подкатегория указана неверно"
        elif not 3 <= len(title) <= 100:
            problem = "Заголовок: от 3 до 100 символов"
        elif not re.fullmatch(r"\d{1,20}", price):
            problem = "Цена: только цифры, например 5200000"
        elif not 10 <= len(desc) <= 400:
            problem = "Описание: от 10 до 400 символов"
        elif phone and not B.CONTACT_RE.match(phone):
            problem = "Контакт указан неверно"
        elif nick and (not B.NICK_RE.match(nick) or any(ch.isdigit() for ch in nick)):
            problem = "Ник в игре: только английские буквы, формат Name_Surname"
        elif gphone and not B.GAME_PHONE_RE.match(gphone):
            problem = "Номер в игре в формате 22-22-88"
        elif not (phone or nick or gphone):
            problem = "Укажи ник или номер в игре, либо контакт в Telegram"
        elif any(B.has_junk(x) for x in (title, desc, vehicle, tuning, stage, wear, subcat)):
            problem = "Убери мусорные символы и эмодзи из текста"
        elif any(B.URL_RE.search(x) for x in (cat, title, price, desc, vehicle)):
            problem = "Ссылки в объявлении запрещены"
        if problem:
            return web.json_response({"error": problem}, status=400)
        was_active = ad["status"] == "active"
        if was_active:
            await B.remove_from_channel(bot, ad)
        await B.remove_moderation_message(bot, ad)
        channel_ids = "[]" if was_active else (ad.get("channel_msg_ids") or "[]")
        B.q("""UPDATE ads SET username=?, category=?, subcategory=?, title=?, price=?, description=?, contact=?, game_phone=?, nick=?,
               status='pending', moderated_by=0, moderated_at=0, reject_reason='', moderation_msg_ids='[]',
               channel_msg_ids=?, vip_until=0, tuning=?, stage=?, wear=?, vehicle=? WHERE id=?""",
            (B.enc(user.get("username")), cat, subcat, B.enc(title), B.enc(price), B.enc(desc), B.enc(phone),
             B.enc(B.fmt_game_phone(gphone)), B.enc(nick), channel_ids,
             tuning, stage, wear, vehicle, ad["id"]))
        fresh = B.get_ad(ad["id"])
        who = f"@{user['username']}" if user.get("username") else f"id {uid}"
        sent = True
        try:
            await B.deliver_to_moderation(bot, fresh, who)
        except Exception as e:
            sent = False
            logging.error("Не удалось отправить обновлённое объявление #%s в модерацию: %s", ad["id"], e)
        return web.json_response({"ok": True, "id": ad["id"], "moderation_sent": sent})

    async def tear(request):
        uid = request["user"]["id"]
        try:
            ad = B.get_ad(int((await request.json())["id"]))
        except (ValueError, KeyError, TypeError):
            return web.json_response({"error": "Ошибка"}, status=400)
        if not ad or ad["status"] not in ("active", "sold"):
            return web.json_response({"error": "Объявление недоступно"}, status=404)
        had_unlock = B.q("SELECT 1 FROM contact_unlocks WHERE ad_id=? AND user_id=?", (ad["id"], uid), "one") is not None
        if ad["status"] == "sold" and not had_unlock:
            return web.json_response({"error": "Контакты доступны только покупателям, открывшим их до снятия"}, status=404)
        opened = 0 if ad["user_id"] == uid else B.q(
            "INSERT OR IGNORE INTO contact_unlocks (ad_id, user_id, ts) VALUES (?,?,?)",
            (ad["id"], uid, int(time.time())), "rows")
        if opened:
            B.q("UPDATE ads SET tears=COALESCE(tears,0)+1 WHERE id=?", (ad["id"],))
            B.award_xp(uid, f"contact:{ad['id']}:{uid}", 2, ad["title"])
        contact = ad["contact"] or ""
        return web.json_response({"phone": contact, "username": ad["username"] if contact.startswith("@") else "",
                                  "nick": ad.get("nick") or "", "game_phone": ad.get("game_phone") or ""})

    async def avatar_upload(request):
        """Загрузка своего фото профиля: квадрат 256px JPEG в uploads, avatar_url=/u/..."""
        uid = request["user"]["id"]
        reader = await request.multipart()
        field = await reader.next()
        if field is None or field.name != "f":
            return err("Нет файла")
        data = await field.read(decode=True)
        if not data or len(data) > 10_000_000:
            return err("Файл слишком большой (до 10 МБ)")
        try:
            import io
            from PIL import Image, ImageOps
            im = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
            im.thumbnail((1024, 1024))
            w, h = im.size
            s = min(w, h)
            im = im.crop(((w - s) // 2, (h - s) // 2, (w - s) // 2 + s, (h - s) // 2 + s)).resize((256, 256))
            name = uuid.uuid4().hex + ".jpg"
            im.convert("RGB").save(os.path.join(UPLOADS, name), "JPEG", quality=90)
        except Exception:
            return err("Не удалось прочитать фото — нужен JPG/PNG/WebP")
        B.q("UPDATE users SET avatar_url=? WHERE user_id=?", ("/u/" + name, uid))
        return web.json_response({"ok": True, "avatar": "/u/" + name})

    async def reviews_for(request):
        try:
            ad_id = int(request.query.get("ad_id", ""))
        except ValueError:
            return err("Укажи номер объявления")
        ad = B.get_ad(ad_id)
        if not ad or ad["status"] not in ("active", "sold"):
            return err("Объявление недоступно", 404)
        uid = request["user"]["id"]
        stat = B.q("SELECT ROUND(AVG(rating), 1) AS av, COUNT(*) AS n FROM reviews WHERE ad_id=?",
                   (ad_id,), "one")
        rows = B.q("""SELECT rv.id, rv.rating, rv.text, rv.tips, rv.ts, rv.user_id,
                            u.display_name, u.level
                      FROM reviews rv LEFT JOIN users u ON u.user_id=rv.user_id
                      WHERE rv.ad_id=? ORDER BY rv.ts DESC LIMIT 50""", (ad_id,), "all")
        unlocked = B.q("SELECT 1 FROM contact_unlocks WHERE ad_id=? AND user_id=?", (ad_id, uid), "one") is not None
        own = ad["user_id"] == uid
        already = B.q("SELECT 1 FROM reviews WHERE ad_id=? AND user_id=?", (ad_id, uid), "one") is not None
        return web.json_response({
            "rating": stat["av"], "count": stat["n"], "seller": B.public_profile(ad["user_id"]),
            "can": unlocked and not own and not already,
            "reason": ("Это твоё объявление" if own else
                       "Ты уже оставил отзыв" if already else
                       "" if unlocked else "Отзыв могут оставить покупатели, открывшие контакты"),
            "items": [{"id": r["id"], "rating": r["rating"], "text": B.dec(r["text"]),
                       "tips": B.dec(r["tips"] or ""), "ts": r["ts"],
                       "author": r["display_name"] or "Покупатель", "level": r["level"] or 1} for r in rows],
        })

    async def add_review(request):
        uid = request["user"]["id"]
        try:
            d = await request.json()
            ad_id, rating = int(d["id"]), int(d["rating"])
        except (ValueError, KeyError, TypeError):
            return err("Ошибка")
        if not 1 <= rating <= 5:
            return err("Оценка от 1 до 5")
        text = B.clean(d.get("text", ""))[:300]
        tips = B.clean(d.get("tips", ""))[:300]
        if B.has_junk(text) or B.has_junk(tips):
            return err("Убери мусорные символы")
        if (text and B.URL_RE.search(text)) or (tips and B.URL_RE.search(tips)):
            return err("Ссылки в отзыве запрещены")
        ad = B.get_ad(ad_id)
        if not ad or ad["status"] not in ("active", "sold"):
            return err("Объявление недоступно", 404)
        if ad["user_id"] == uid:
            return err("Своё объявление оценить нельзя")
        if not B.q("SELECT 1 FROM contact_unlocks WHERE ad_id=? AND user_id=?", (ad_id, uid), "one"):
            return err("Сначала открой контакты покупателя")
        written = B.q("""INSERT OR IGNORE INTO reviews (ad_id, seller_id, user_id, rating, text, tips, ts)
                         VALUES (?,?,?,?,?,?,?)""",
                      (ad_id, ad["user_id"], uid, rating, B.enc(text), B.enc(tips), int(time.time())), "rows")
        if not written:
            return err("Ты уже оставил отзыв", 409)
        rev = B.q("SELECT id FROM reviews WHERE ad_id=? AND user_id=?", (ad_id, uid), "one")
        if rev:
            B.award_xp(ad["user_id"], f"review_seller:{rev['id']}", 5, ad["title"])
            B.award_xp(uid, f"review_given:{rev['id']}", 2, ad["title"])
        note = f"Новый отзыв об объявлении #{ad_id}: {rating} / 5"
        if text:
            note += "\n" + B.esc(text)
        if tips:
            note += "\nВажно знать: " + B.esc(tips)
        try:
            await bot.send_message(ad["user_id"], note)
        except Exception:
            pass
        await B.mod_log(bot, f"// <b>отзыв</b>\n\n#{ad_id} · {rating}/5 · id {uid}")
        return web.json_response({"ok": True})

    async def review_report(request):
        uid = request["user"]["id"]
        try:
            d = await request.json()
            rid = int(d["id"])
        except (ValueError, KeyError, TypeError):
            return err("Ошибка")
        reason = B.clean(d.get("reason", ""))[:200]
        if B.has_junk(reason):
            return err("Убери мусорные символы")
        if reason and B.URL_RE.search(reason):
            return err("Ссылки в жалобе запрещены")
        rev = B.q("SELECT id, user_id, seller_id, rating, text FROM reviews WHERE id=?", (rid,), "one")
        if not rev or rev["user_id"] == uid:
            return err("Отзыв не найден", 404)
        B.q("""INSERT INTO review_reports (review_id, user_id, reason, status, created_at) VALUES (?,?,?,'open',?)
               ON CONFLICT(review_id,user_id) DO UPDATE SET reason=excluded.reason,status='open',created_at=excluded.created_at""",
            (rid, uid, reason, int(time.time())))
        await notify_mod(
            "// <b>жалоба</b>\n━━━━━━━━━━━━━━━\n\n"
            f"<b>отзыв #{rid}</b>\n"
            f"Оценка: {rev['rating']}/5\n{B.esc((rev['text'] or '')[:120])}\n\n"
            f"автор отзыва: id {rev['user_id']}\n"
            f"продавец: id {rev['seller_id']}\n"
            f"жалобщик: id {uid}\n"
            f"причина: {B.esc(reason) or '—'}")
        return web.json_response({"ok": True})

    async def promote(request):
        """Поднять своё объявление в ТОП. Кулдаун: 6 ч игрокам, 3 ч ютуберам/стримерам и staff."""
        uid = request["user"]["id"]
        try:
            ad = B.get_ad(int((await request.json())["id"]))
        except (ValueError, KeyError, TypeError):
            return err("Ошибка")
        if not ad or ad["user_id"] != uid:
            return err("Это не твоё объявление", 403)
        if ad["status"] != "active" or (ad.get("expires_at") or 0) <= int(time.time()):
            return err("Объявление не активно")
        wait = B.promote_wait(uid)
        if wait > 0:
            return err(f"Следующий подъём в ТОП через {wait // 3600} ч. {wait % 3600 // 60} мин.", 429)
        now = int(time.time())
        # self-продвижение живёт не дольше часа после установки — по нему считаем занятые места ТОП
        self_vip_max = now + B.PROMOTE_VIP_SECS + 300
        slots = B.q("SELECT COUNT(*) AS n FROM ads WHERE status='active' AND vip_until>? AND vip_until<=?",
                    (now, self_vip_max), "one")["n"]
        if slots >= B.PROMO_SLOTS:
            return err(f"Все {B.PROMO_SLOTS} места в ТОП заняты, попробуй позже", 429)
        # один ТОП на пользователя: снимаем self-ТОП с его других объявлений (админский не трогаем)
        B.q("UPDATE ads SET vip_until=0 WHERE user_id=? AND id!=? AND vip_until>? AND vip_until<=?",
            (uid, ad["id"], now, self_vip_max))
        B.q("UPDATE ads SET vip_until=? WHERE id=?", (now + B.PROMOTE_VIP_SECS, ad["id"]))
        B.q("UPDATE users SET last_promote=? WHERE user_id=?", (now, uid))
        await B.mod_log(bot, f"// <b>ТОП</b>\n\n#{ad['id']} «{B.esc(ad['title'])}» · id {uid}")
        return web.json_response({"ok": True, "promo_left": B.promote_wait(uid)})

    async def sold(request):
        try:
            ad = B.get_ad(int((await request.json())["id"]))
        except (ValueError, KeyError, TypeError):
            return web.json_response({"error": "Ошибка"}, status=400)
        if not ad or ad["user_id"] != request["user"]["id"]:
            return web.json_response({"error": "Нет доступа"}, status=403)
        ok, msg = await B.mark_sold_ad(bot, ad, request["user"]["id"])
        if not ok:
            return web.json_response({"error": msg or "Не удалось снять"}, status=409)
        return web.json_response({"ok": True})

    # ======================= УМНЫЙ ШТАБ: ДОПОЛНИТЕЛЬНЫЕ ЭНДПОИНТЫ =======================

    async def admin_warns(request):
        """Варны: GET список всех, POST выдать варн пользователю."""
        uid = need(request, True)
        if request.method == "GET":
            rows = B.q("""SELECT w.id, w.user_id, u.display_name, w.moderator_id, w.reason, w.ts
                          FROM user_warns w LEFT JOIN users u ON u.user_id=w.user_id
                          ORDER BY w.ts DESC LIMIT 100""", fetch="all")
            for r in rows:
                r["display_name"] = r["display_name"] or f"Игрок {r['user_id']}"
            return web.json_response({"items": rows})
        try:
            d = await request.json()
            target = int(d["user_id"])
            reason = B.clean(d.get("reason", ""))[:200]
        except (ValueError, KeyError, TypeError):
            return err("Укажи user_id и причину")
        if target == uid:
            return err("Нельзя выдать варн себе")
        if B.is_mod(target):
            return err("Нельзя варновать сотрудника")
        if not B.q("SELECT 1 FROM users WHERE user_id=?", (target,), "one"):
            return err("Пользователь не найден", 404)
        B.q("INSERT INTO user_warns (user_id, moderator_id, reason, ts) VALUES (?,?,?,?)",
            (target, uid, reason, int(time.time())))
        warns = B.q("SELECT COUNT(*) AS n FROM user_warns WHERE user_id=?", (target,), "one")["n"]
        # Автобан при 3 варнах
        if warns >= 3:
            removed = await B.do_ban(bot, target, 24, "3 варна — автоматический бан", uid)
            await B.mod_log(bot, f"// <b>варн+бан</b>\nid {target} · 3 варна → бан 24 ч · кем: id {uid}")
            return web.json_response({"ok": True, "warns": warns, "auto_ban": True, "removed": removed})
        await B.mod_log(bot, f"// <b>варн</b>\nid {target} · {warns}/3 · причина: {B.esc(reason) or '—'} · кем: id {uid}")
        return web.json_response({"ok": True, "warns": warns, "auto_ban": False})

    async def admin_warn_remove(request):
        """Снять варн пользователя по ID варна."""
        uid = need(request, True)
        try:
            d = await request.json()
            wid = int(d["id"])
        except (ValueError, KeyError, TypeError):
            return err("Укажи ID варна")
        row = B.q("SELECT user_id FROM user_warns WHERE id=?", (wid,), "one")
        if not row:
            return err("Варн не найден", 404)
        B.q("DELETE FROM user_warns WHERE id=?", (wid,))
        await B.mod_log(bot, f"// <b>снят варн</b>\nварн #{wid} · пользователь id {row['user_id']} · кем: id {uid}")
        return web.json_response({"ok": True})

    async def admin_user_history(request):
        """Полная история пользователя: объявления, репорты, варны."""
        uid = need(request, True)
        try:
            target = int(request.match_info["uid"])
        except (ValueError, KeyError):
            return err("Укажи числовой ID пользователя", 404)
        if not B.q("SELECT 1 FROM users WHERE user_id=?", (target,), "one"):
            return err("Пользователь не найден", 404)
        ads = []
        for r in B.q("""SELECT id, category, title, price, status, created_at, expires_at
                        FROM ads WHERE user_id=? ORDER BY id DESC LIMIT 30""", (target,), "all"):
            status = r["status"]
            if status == "active" and r["expires_at"] and r["expires_at"] <= int(time.time()):
                status = "expired"
            ads.append({"id": r["id"], "category": r["category"], "title": r["title"],
                        "price": B.price_label(r["price"]), "status": status})
        warns = []
        for r in B.q("""SELECT id, reason, ts FROM user_warns WHERE user_id=? ORDER BY ts DESC LIMIT 20""",
                     (target,), "all"):
            warns.append({"id": r["id"], "reason": r["reason"], "ts": r["ts"]})
        reports = []
        for r in B.q("""SELECT id, ad_id, reason, status, created_at FROM reports WHERE user_id=? ORDER BY created_at DESC LIMIT 20""",
                     (target,), "all"):
            reports.append({"id": r["id"], "ad_id": r["ad_id"], "reason": r["reason"],
                            "status": r["status"], "ts": r["created_at"]})
        return web.json_response({
            "id": target,
            "ads": ads, "warns": warns, "reports": reports,
            "warns_count": len(warns), "reports_count": len(reports), "ads_count": len(ads)
        })

    async def admin_ads_search(request):
        """Поиск объявлений для штаба с фильтрами."""
        need(request, True)
        q_param = (request.query.get("q") or "").strip()
        status = request.query.get("status", "")
        category = request.query.get("category", "")
        user_id = request.query.get("user_id", "")
        where, args = "1=1", []
        if q_param:
            where += " AND (title LIKE ? OR id = ?)"
            args += [f"%{q_param[:100]}%", int(q_param) if q_param.lstrip("-").isdigit() else 0]
        if status:
            where += " AND status=?"
            args.append(status)
        if category:
            where += " AND category=?"
            args.append(category)
        if user_id:
            where += " AND user_id=?"
            args.append(int(user_id))
        rows = B.q(f"""SELECT id, user_id, category, subcategory, title, price, status, created_at, expires_at
                       FROM ads WHERE {where} ORDER BY id DESC LIMIT 100""", args, "all")
        now = int(time.time())
        items = []
        for r in rows:
            st = r["status"]
            if st == "active" and r["expires_at"] and r["expires_at"] <= now:
                st = "expired"
            items.append({"id": r["id"], "user_id": r["user_id"], "category": r["category"],
                          "subcategory": r.get("subcategory") or "", "title": r["title"],
                          "price": B.price_label(r["price"]), "status": st})
        return web.json_response({"items": items})

    async def admin_ads_bulk(request):
        """Массовые действия с объявлениями: удалить, одобрить, отклонить, забанить автора."""
        uid = need(request, True)
        try:
            d = await request.json()
            action = d["action"]
            ids = d["ids"] if isinstance(d.get("ids"), list) else [int(d["id"])]
        except (ValueError, KeyError, TypeError):
            return err("Укажи action и список id")
        if action not in ("remove", "ban_author", "approve"):
            return err("Неизвестное действие")
        removed = 0
        banned = set()
        for ad_id in ids:
            ad = B.get_ad(int(ad_id))
            if not ad:
                continue
            if action == "remove":
                await B.remove_from_channel(bot, ad)
                await B.remove_moderation_message(bot, ad)
                B.q("UPDATE ads SET status='removed', moderated_by=?, moderated_at=? WHERE id=?",
                    (uid, int(time.time()), ad["id"]))
                removed += 1
            elif action == "ban_author":
                if ad["user_id"] not in banned:
                    removed2 = await B.do_ban(bot, ad["user_id"], 24, "Бан из штаба (массовое действие)", uid)
                    banned.add(ad["user_id"])
                    removed += removed2
            elif action == "approve":
                if ad["status"] == "pending":
                    ok, _ = await B.approve_ad(bot, ad, uid)
                    if ok:
                        removed += 1
        await B.mod_log(bot, f"// <b>штаб массовое действие</b>\nдействие: {action} · обработано: {removed} · кем: id {uid}")
        return web.json_response({"ok": True, "processed": removed})

    async def admin_stats(request):
        """Расширенная статистика для штаба."""
        need(request, True)
        now = int(time.time())
        day_ago = now - 86400
        week_ago = now - 7 * 86400
        stats = {
            "ads_total": B.q("SELECT COUNT(*) AS n FROM ads", fetch="one")["n"],
            "ads_active": B.q("SELECT COUNT(*) AS n FROM ads WHERE status='active' AND (expires_at=0 OR expires_at>?)", (now,), "one")["n"],
            "ads_pending": B.q("SELECT COUNT(*) AS n FROM ads WHERE status='pending'", fetch="one")["n"],
            "ads_today": B.q("SELECT COUNT(*) AS n FROM ads WHERE created_at>?", (day_ago,), "one")["n"],
            "ads_week": B.q("SELECT COUNT(*) AS n FROM ads WHERE created_at>?", (week_ago,), "one")["n"],
            "users_total": B.q("SELECT COUNT(*) AS n FROM users", fetch="one")["n"],
            "users_banned": B.q("SELECT COUNT(*) AS n FROM users WHERE banned=1", fetch="one")["n"],
            "reports_open": B.q("SELECT COUNT(*) AS n FROM reports WHERE status='open'", fetch="one")["n"],
            "warns_total": B.q("SELECT COUNT(*) AS n FROM user_warns", fetch="one")["n"],
            "warns_today": B.q("SELECT COUNT(*) AS n FROM user_warns WHERE ts>?", (day_ago,), "one")["n"],
        }
        # Топ категорий
        cats = []
        for r in B.q("""SELECT category, COUNT(*) AS n FROM ads GROUP BY category ORDER BY n DESC LIMIT 10""", fetch="all"):
            cats.append({"category": r["category"], "count": r["n"]})
        stats["top_categories"] = cats
        # Топ продавцов
        sellers = []
        for r in B.q("""SELECT user_id, COUNT(*) AS n FROM ads WHERE status='sold' GROUP BY user_id ORDER BY n DESC LIMIT 10""", fetch="all"):
            u = B.q("SELECT display_name FROM users WHERE user_id=?", (r["user_id"],), "one")
            sellers.append({"user_id": r["user_id"], "name": (u["display_name"] if u else f"Игрок {r['user_id']}"), "sold": r["n"]})
        stats["top_sellers"] = sellers
        return web.json_response(stats)

    async def admin_broadcast(request):
        """Рассылка сообщения всем пользователям (только для админов/владельца)."""
        uid = need(request, True)
        if not B.is_owner(uid) and not B.is_admin(uid):
            return err("Только админ может делать рассылку", 403)
        try:
            d = await request.json()
            text = B.clean(d.get("text", ""))[:1000]
        except Exception:
            return err("Ошибка")
        if not text:
            return err("Текст пуст")
        if B.URL_RE.search(text):
            return err("Ссылки в рассылке запрещены")
        users = B.q("SELECT user_id FROM users WHERE banned=0", fetch="all")
        sent = 0
        for r in users:
            try:
                await bot.send_message(r["user_id"], f"{BRAND}\n{DIV}\n\n// <b>сообщение от администрации</b>\n\n{text}")
                sent += 1
            except Exception:
                pass
        await B.mod_log(bot, f"// <b>рассылка</b>\nполучателей: {sent} · кем: id {uid}")
        return web.json_response({"ok": True, "sent": sent})

    # 5 фото x 5 МБ + служебные поля формы. 14 МБ отклоняли корректные альбомы.
    app = web.Application(client_max_size=B.MAX_PHOTOS * 5_000_000 + 1024 * 1024, middlewares=[guard])
    app.add_routes([
        web.get("/", index), web.get("/health", health), web.get("/car_db.js", car_db), web.get("/biz_db.js", biz_db), web.get("/u/{name}", photo), web.get("/api/ads", ads_list),
        web.get("/api/me", me), web.post("/api/profile", profile_update), web.post("/api/avatar", avatar_upload), web.get("/api/users/{uid}", user_profile),
        web.post("/api/ads", create), web.post("/api/ad/update", ad_update), web.post("/api/tear", tear), web.post("/api/promote", promote), web.post("/api/sold", sold),
        web.get("/api/reviews", reviews_for), web.post("/api/review", add_review), web.post("/api/review/report", review_report),
        web.post("/api/fav", fav), web.post("/api/view", view), web.post("/api/report", report), web.post("/api/bug", bug_report), web.get("/api/staff/queue", queue),
        web.post("/api/seller/fav", seller_fav), web.get("/api/leaderboard", leaderboard),
        web.post("/api/staff/act", staff_act), web.post("/api/admin/mod", admin_mod), web.post("/api/owner/admin", owner_admin),
        web.post("/api/admin/vip", admin_vip), web.get("/api/admin/overview", admin_overview), web.get("/api/admin/users", admin_users), web.get("/api/admin/staff_online", admin_staff_online),
        web.post("/api/admin/privilege", admin_privilege), web.post("/api/admin/role", admin_role),
        web.post("/api/admin/user", admin_user_act), web.get("/api/admin/bans", admin_bans), web.get("/api/admin/reports", admin_reports), web.post("/api/admin/report", admin_report_close),
        web.post("/api/admin/review/delete", admin_review_delete), web.post("/api/admin/ad/remove", admin_ad_remove),
        web.get("/api/admin/modlog", admin_modlog), web.get("/api/admin/categories", admin_categories), web.post("/api/admin/category", admin_category),
        # Умный штаб: варны, история, поиск, массовые действия, статистика, рассылка
        web.get("/api/admin/warns", admin_warns), web.post("/api/admin/warns", admin_warns),
        web.post("/api/admin/warn/remove", admin_warn_remove),
        web.get("/api/admin/user/{uid}/history", admin_user_history),
        web.get("/api/admin/ads/search", admin_ads_search),
        web.post("/api/admin/ads/bulk", admin_ads_bulk),
        web.get("/api/admin/stats", admin_stats),
        web.post("/api/admin/broadcast", admin_broadcast),
    ])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()

    async def cleanup_loop():
        # раз в час удаляем проданные объявления старше 15 дней вместе с фото
        while True:
            try:
                await asyncio.get_running_loop().run_in_executor(None, B.cleanup_old_sold)
            except Exception:
                logging.exception("cleanup_old_sold")
            await asyncio.sleep(3600)

    asyncio.create_task(cleanup_loop())
    return runner
