import asyncio
import base64
import hashlib
import hmac
import html
import io
import json
import logging
import os
import queue
import random
import re
import signal
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timedelta, timezone

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ErrorEvent,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)
from aiogram.utils.media_group import MediaGroupBuilder
from cryptography.fernet import Fernet, InvalidToken

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("aiogram.event").setLevel(logging.WARNING)


def load_env_file(path):
    """Локальный запуск: подхватываем .env без дополнительных зависимостей."""
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


load_env_file(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

# ======================= НАСТРОЙКИ (переменные окружения) =======================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()


def _ids(name):
    return {int(x) for x in os.getenv(name, "").replace(" ", "").split(",") if x.lstrip("-").isdigit()}


ADMIN_IDS = _ids("ADMIN_IDS")          # главные админы (всё можно)
OWNER_IDS = _ids("OWNER_ID")           # владельцы из конфига: абсолютные права, не снимаются через бота
ADMIN_USERNAMES = {x.strip().lstrip("@").lower() for x in os.getenv("ADMIN_USERNAMES", "").split(",") if x.strip()}
ENV_MOD_IDS = _ids("MODERATOR_IDS")    # модераторы из настроек (ещё можно добавлять командой /addmod)
def _channel_id(raw: str):
    """Принимаем -100..., @username или ссылку t.me/username; пусто -> None."""
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw.lstrip("-").isdigit():
        return int(raw)
    m = re.match(r"^(?:https?://)?t\.me/([A-Za-z0-9_]{5,32})/?$", raw, re.I)
    if m:
        return "@" + m.group(1)
    return raw


def _chat_id(raw, name):
    """ID чата/канала для журнала и модерации. ID пользователя (положительное
    число) — это ЛИЧКА с ботом, а не чат: такие значения отклоняем,
    чтобы логи не утекали в личку вместо админ-группы."""
    v = _channel_id(raw)
    if isinstance(v, int) and v > 0:
        logging.warning("%s=%r — это ID пользователя, а не чата. "
                        "Уведомления в личку не отправляются.", name, raw)
        return None
    return v


CHANNEL_ID = _channel_id(os.getenv("CHANNEL_ID", ""))
# По умолчанию — группа проверки объявлений. Переопределяется MODERATION_CHAT_ID.
MODERATION_CHAT_ID = (_chat_id(os.getenv("MODERATION_CHAT_ID", ""), "MODERATION_CHAT_ID")
                      or _channel_id("@Ad_Kupi_Prodai"))
# Канал центрального лога: все важные события. Если не задан — дублируем в чат модерации.
LOG_CHANNEL_ID = _chat_id(os.getenv("LOG_CHANNEL_ID", ""), "LOG_CHANNEL_ID")
MAX_USERS = max(1, int(os.getenv("MAX_USERS", "500") or 500))  # потолок регистраций
HERE = os.path.dirname(os.path.abspath(__file__))


def _pick_data_dir():
    """Ищем первую папку, куда реально можно писать: env -> папка кода -> /data -> temp.
    На PaaS с read-only ФС /app без DATA_DIR приложение падало на старте."""
    candidates = [os.getenv("DATA_DIR"), os.getenv("RAILWAY_VOLUME_MOUNT_PATH"), HERE]
    if os.name == "posix":
        candidates.append("/data")   # стандартный путь постоянного диска на PaaS
    candidates.append(os.path.join(tempfile.gettempdir(), "doska-data"))
    for cand in candidates:
        if not cand:
            continue
        try:
            os.makedirs(cand, exist_ok=True)
            probe = os.path.join(cand, ".doska_probe")
            with open(probe, "w", encoding="utf-8") as f:
                f.write("ok")
            os.remove(probe)
            return cand
        except OSError:
            continue
    return HERE


# Папка для данных: на Railway это volume (RAILWAY_VOLUME_MOUNT_PATH), чтобы база, ключ и фото не пропадали при деплое
_want_dir = os.getenv("DATA_DIR") or os.getenv("RAILWAY_VOLUME_MOUNT_PATH")
DATA_DIR = _pick_data_dir()
if _want_dir and DATA_DIR != _want_dir:
    logging.warning("DATA_DIR=%s недоступен для записи, используется %s", _want_dir, DATA_DIR)
elif not _want_dir:
    logging.warning("DATA_DIR не задан: база и фото в %s. Для постоянного хранения укажи DATA_DIR в переменных.", DATA_DIR)
os.makedirs(DATA_DIR, exist_ok=True)
UPLOADS_DIR = os.path.join(DATA_DIR, "uploads")
try:
    os.makedirs(UPLOADS_DIR, exist_ok=True)
except OSError:
    logging.warning("Не удалось создать %s — фото объявлений не будут сохраняться", UPLOADS_DIR)
DB_PATH = os.getenv("DB_PATH") or os.path.join(DATA_DIR, "data.db")

# Одноразовый перенос данных из папки кода на постоянный диск (после подключения volume)
if DATA_DIR != HERE and not os.getenv("DOSKA_SKIP_DATA_MIGRATION"):
    for item in ("data.db", "secret.key"):
        src, dst = os.path.join(HERE, item), os.path.join(DATA_DIR, item)
        if os.path.exists(src) and not os.path.exists(dst):
            try:
                shutil.copy2(src, dst)
                logging.info("Перенесено %s → %s", item, dst)
            except OSError as e:
                logging.warning("Не удалось перенести %s: %s", item, e)
    src_up = os.path.join(HERE, "uploads")
    if os.path.isdir(src_up):
        try:
            os.makedirs(UPLOADS_DIR, exist_ok=True)
            for f in os.listdir(src_up):
                s, d = os.path.join(src_up, f), os.path.join(UPLOADS_DIR, f)
                if os.path.isfile(s) and not os.path.exists(d):
                    shutil.copy2(s, d)
            logging.info("Фото из %s перенесены в %s", src_up, UPLOADS_DIR)
        except OSError as e:
            logging.warning("Не удалось перенести фото: %s", e)
SERVER_NAME = os.getenv("SERVER_NAME", "Radmir RP, сервер 14")
BRAND = f"// <b>Купи-продай</b> · {html.escape(SERVER_NAME)}"
DIV = "━━━━━━━━━━━━━━━"
_pub = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
WEBAPP_URL = (os.getenv("WEBAPP_URL") or os.getenv("RENDER_EXTERNAL_URL") or (f"https://{_pub}" if _pub else "")).strip()   # публичный HTTPS-адрес Render
PORT = int(os.getenv("PORT", "8080"))

# Быстрые категории под Radmir RP; пользователь может написать свою — продавать можно что угодно
CATEGORIES = ["Транспорт", "Недвижимость", "Бизнесы", "Номера", "Аксессуары", "Скины", "Кейсы", "Прочее"]
MAX_CATEGORY = 40

# Кейсы Radmir RP — выбор только из этого списка, ничего не выдумываем.
CASES = ["Форсаж", "Тёмные дела", "Велесова ночь 1", "Велесова ночь 2", "Оперской",
         "Новогодний", "Чёрное золото", "Охотничий", "Египетская сила",
         "Рождественский экспресс", "Путь воина", "Пиратский",
         "Проклятие Велеса", "Бандитский", "Тихая роскошь", "Мандариновый кейс", "Ледокол"]

# Подкатегории-фильтры для каждой основной категории. Пустой список = свободный текст.
CAT_SUBS = {
    "Транспорт": ["Эконом", "Средний", "Премиум", "Грузовой", "Водный", "Воздушный",
                  "Мото-Вело", "Автодом", "Редкие", "Эксклюзив"],
    "Недвижимость": ["Дома", "Квартиры", "Гаражи", "Огороды", "Киоски"],
    "Бизнесы": [],
    "Номера": ["Беларусь", "Россия", "Украина", "Казахстан", "Кастомные"],
    "Аксессуары": ["Шапки и головные уборы",
                   "Сумки и рюкзаки", "Часы и украшения", "Автомобильные"],
    "Скины": ["Обычные", "Редкие", "Эксклюзивные"],
    "Кейсы": CASES,
    "Прочее": ["Кейсы", "Инструменты", "Для крафта", "Другое"],   # «Кейсы» оставлены для старых объявлений
}
# Старые классы из car_db -> новые подкатегории «Транспорта»
CAR_CLASS_MAP = {"Низкий класс": "Эконом", "Средний класс": "Средний",
                 "Премиум класс": "Премиум", "Грузовой класс": "Грузовой"}
ACC_RE = re.compile(r"аккаунт|account|\bакк(и|ы|ов)?\b", re.I)   # продажа аккаунтов запрещена

# ---------- техника «Википедии Радмира» (car_db.js) ----------
def load_car_db() -> dict:
    path = os.path.join(HERE, "car_db.js")
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        content = f.read().strip()
    if content.startswith("const CAR_DB="):
        content = content[len("const CAR_DB="):]
    if content.endswith(";"):
        content = content[:-1]
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        logging.warning("Не удалось распарсить car_db.js")
        return {}


CAR_DB = load_car_db()

# подкатегория транспорта -> классы техники из car_db.js
SUBCAT_CLASSES = {
    "Эконом": ["Низкий класс"],
    "Средний": ["Средний класс"],
    "Премиум": ["Премиум класс"],
    "Грузовой": ["Грузовой класс"],
}


def items_for_subcategory(category: str, subcategory: str) -> list[str]:
    """Предметы подгруппы из car_db.js (для транспорта). Остальные подгруппы — пусто (свой текст)."""
    if category != "Транспорт":
        return []
    if subcategory in SUBCAT_CLASSES:
        classes = SUBCAT_CLASSES[subcategory]
        return [key for key, v in CAR_DB.items() if v.get("c") in classes]
    if subcategory == "Мото-Вело":
        return [key for key, v in CAR_DB.items() if v.get("m") == 1 or v.get("c") == ""]
    return []
MAX_PHOTOS = 5
MAX_PENDING = 10**9  # лимит очереди фактически снят — модерация решает в группе
MAX_PER_DAY = 10**9  # дневной лимит снят — объявлений можно подавать сколько угодно
THROTTLE_SEC = 0.5   # антифлуд: минимум между действиями
START_COOLDOWN = 8.0     # сек между повторными /start (защита от спама кнопки старт)
AD_COOLDOWN = 4.0        # сек между созданиями объявлений (защита от спама подачи)
_start_last = {}         # uid -> monotonic time последнего /start
_ad_last = {}            # uid -> monotonic time последнего созданного объявления

# Сколько висит объявление в ленте — продавец выбирает при подаче
AD_DURATIONS = [("1 час", 3600), ("6 часов", 21600), ("1 день", 86400), ("3 дня", 259200),
                ("7 дней", 604800)]
AD_TTL = {sec for _, sec in AD_DURATIONS}
DEFAULT_AD_TTL = 7 * 86400
# Минимум между новыми объявлениями одного пользователя (антиспам подачи).
# 0 — выключено (по умолчанию): очередь модерации держат MAX_PENDING и MAX_PER_DAY.
# При необходимости вернуть паузу: env AD_INTERVAL=600.
AD_INTERVAL = int(os.getenv("AD_INTERVAL", "0"))

# Привилегии профиля: выдаются админом, видны в объявлении и профиле
PRIVILEGES = {"youtuber": "ютубер", "streamer": "стример"}
PRIV_ALIASES = {"ютубер": "youtuber", "youtuber": "youtuber", "стример": "streamer",
                "streamer": "streamer", "нет": "", "none": "", "-": "", "": "",
                # Галочка «за помощь проекту» — отдельный флаг, выдаёт только создатель/владелец
                "галочка": "verified", "verified": "verified", "verified0": "verified0", "помощник": "verified",
                "helper": "verified", "снять галочку": "verified0", "снять verified": "verified0"}

# Продвижение «Поднять в ТОП»: кулдаун на пользователя, в ТОПе объявление висит час
PROMOTE_BASE = 6 * 3600     # игроки — раз в 6 часов
PROMOTE_PRIV = 3 * 3600     # ютуберы/стримеры и staff — раз в 3 часа
PROMOTE_VIP_SECS = 3600     # сколько объявление висит в ТОП после подъёма
PROMO_SLOTS = 3             # одновременных мест в ТОП для self-продвижения

REASONS = {
    "off": "Не по Radmir RP",
    "dup": "Дубликат",
    "price": "Нереальная цена",
    "contact": "Нет контакта",
    "spam": "Спам / реклама",
    "bad": "Мошенничество / запрещёнка",
    "info": "Мало данных / нет фото",
    "nofoto": "Нет фото",
    "noprice": "Не указана цена",
    "wrongsub": "Не та подкатегория",
    "admin": "Нарушение правил доски",
    "other": "Другое",
}


# ======================= ШИФРОВАНИЕ =======================
def load_key() -> bytes:
    k = os.getenv("DB_KEY", "").strip()
    if k:
        return k.encode()
    path = os.getenv("KEY_PATH") or os.path.join(DATA_DIR, "secret.key")
    if os.path.exists(path):
        with open(path, "rb") as f:
            return f.read().strip()
    k = Fernet.generate_key()
    with open(path, "wb") as f:
        f.write(k)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    logging.warning("Создан ключ шифрования в файле %s. Лучше вынести его в переменную DB_KEY, "
                    "иначе при потере файла данные не расшифровать.", path)
    return k


KEY = load_key()
FERNET = Fernet(KEY)


def enc(s) -> str:
    return FERNET.encrypt(str(s or "").encode()).decode()


def dec(s) -> str:
    try:
        return FERNET.decrypt(str(s).encode()).decode()
    except (InvalidToken, ValueError, AttributeError):
        return ""


def uhash(username: str) -> str:
    return hmac.new(KEY, username.lower().lstrip("@").encode(), hashlib.sha256).hexdigest()


JUNK_TXT = ("null", "none", "undefined")


def pubtxt(s) -> str:
    """Публичное текстовое поле: отсекает мусор вида 'null'/'none' из старых записей."""
    s = (s or "").strip()
    return "" if s.lower() in JUNK_TXT else s


def sync_game_hashes():
    """Хэши игрового ника и номера для проверки уникальности.
    Значения в users зашифрованы, поэтому сравнивать их в SQL нельзя —
    храним отдельный детерминированный хэш и заполняем его для старых записей."""
    try:
        rows = q("SELECT user_id, game_nick, game_id FROM users WHERE game_nick_h='' OR game_id_h=''", fetch="all")
    except Exception:
        return
    for r in rows:
        gn = (dec(r.get("game_nick")) or "").strip().lower()
        gid = re.sub(r"\D", "", dec(r.get("game_id")) or "")
        q("UPDATE users SET game_nick_h=?, game_id_h=? WHERE user_id=?",
          (uhash(gn) if gn else "", uhash(gid) if gid else "", r["user_id"]))


def game_id_taken(gid_h: str, uid: int) -> bool:
    return bool(gid_h) and q("SELECT 1 FROM users WHERE game_id_h=? AND user_id<>?", (gid_h, uid), "one") is not None


def game_nick_taken(nick_h: str, uid: int) -> bool:
    return bool(nick_h) and q("SELECT 1 FROM users WHERE game_nick_h=? AND user_id<>?", (nick_h, uid), "one") is not None


# ======================= БАЗА ДАННЫХ =======================
# Одно постоянное соединение вместо connect/close на каждый запрос:
# при наплыве пользователей открытие файла БД на каждый чих — главный тормоз.
# WAL + synchronous=NORMAL выставляются один раз здесь, а не в init_db.
_DB = {"conn": None}
_DB_LOCK = __import__("threading").Lock()


def _db():
    with _DB_LOCK:
        # DB_PATH может меняться (тесты поднимают временную базу) —
        # при смене пути старое соединение закрываем и открываем новое.
        if _DB["conn"] is not None and _DB.get("path") != DB_PATH:
            try:
                _DB["conn"].close()
            except Exception:
                pass
            _DB["conn"] = None
        if _DB["conn"] is None:
            conn = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=15000")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("PRAGMA secure_delete=ON")
            _DB["conn"] = conn
            _DB["path"] = DB_PATH
        return _DB["conn"]


def q(sql, args=(), fetch=None):
    """Только параметризованные запросы. fetch: one / all / rows / None(lastrowid)."""
    conn = _db()
    with _DB_LOCK:
        cur = conn.execute(sql, args)
        conn.commit()
        if fetch == "one":
            r = cur.fetchone()
            return dict(r) if r else None
        if fetch == "all":
            return [dict(r) for r in cur.fetchall()]
        if fetch == "rows":
            return cur.rowcount
        return cur.lastrowid


def init_db():
    q("PRAGMA journal_mode=WAL")   # читатели не блокируют писателя — важно при наплыве
    q("PRAGMA synchronous=NORMAL") # WAL + NORMAL: быстрее, безопасность сохраняется
    q("PRAGMA secure_delete=ON")
    q("""CREATE TABLE IF NOT EXISTS ads (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        username TEXT, category TEXT, subcategory TEXT, title TEXT, price TEXT,
        description TEXT, photos TEXT, contact TEXT,
        status TEXT DEFAULT 'pending',
        channel_msg_ids TEXT DEFAULT '[]',
        moderated_by INTEGER,
        created_at INTEGER,
        tuning TEXT DEFAULT '',
        stage TEXT DEFAULT '',
        wear TEXT DEFAULT '',
        vehicle TEXT DEFAULT '',
        kind TEXT DEFAULT 'sell'
    )""")
    q("""CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        username_h TEXT DEFAULT '',
        banned INTEGER DEFAULT 0,
        ban_until INTEGER DEFAULT 0,
        reason TEXT DEFAULT '',
        first_seen INTEGER, last_seen INTEGER
    )""")
    q("CREATE TABLE IF NOT EXISTS mods (user_id INTEGER PRIMARY KEY)")
    q("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT DEFAULT '')")
    q("CREATE TABLE IF NOT EXISTS supporters (user_id INTEGER PRIMARY KEY)")
    q("CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY, added_by INTEGER, ts INTEGER)")
    q("CREATE TABLE IF NOT EXISTS creators (user_id INTEGER PRIMARY KEY, added_by INTEGER, ts INTEGER)")
    q("CREATE TABLE IF NOT EXISTS devs (user_id INTEGER PRIMARY KEY, added_by INTEGER, ts INTEGER)")
    q("CREATE TABLE IF NOT EXISTS admin_pending (username_h TEXT PRIMARY KEY)")
    try:
        q("ALTER TABLE admin_pending ADD COLUMN ts INTEGER DEFAULT 0")
    except Exception:
        pass
    q("""CREATE TABLE IF NOT EXISTS pending_grants (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username_h TEXT, kind TEXT, value TEXT DEFAULT '',
        added_by INTEGER DEFAULT 0, ts INTEGER DEFAULT 0)""")
    q("CREATE TABLE IF NOT EXISTS owner_bind (username TEXT PRIMARY KEY, user_id INTEGER NOT NULL)")
    # Preserve previously bound admins, but never grant new rights from a hard-coded nickname.
    ADMIN_IDS.update(r['user_id'] for r in q('SELECT user_id FROM owner_bind', fetch='all'))
    q("""CREATE TABLE IF NOT EXISTS moderation_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ad_id INTEGER NOT NULL,
        actor_id INTEGER NOT NULL,
        action TEXT NOT NULL,
        reason TEXT DEFAULT '',
        message_id INTEGER DEFAULT 0,
        ts INTEGER NOT NULL
    )""")
    q("CREATE INDEX IF NOT EXISTS idx_modlog_ad ON moderation_log(ad_id)")
    q("CREATE INDEX IF NOT EXISTS idx_ads_status ON ads(status, id)")
    q("CREATE INDEX IF NOT EXISTS idx_ads_user ON ads(user_id, id)")
    q("""CREATE TABLE IF NOT EXISTS xp_events (
        event_key TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        xp INTEGER NOT NULL,
        meta TEXT DEFAULT '',
        ts INTEGER NOT NULL
    )""")
    q("""CREATE TABLE IF NOT EXISTS categories (
        name TEXT PRIMARY KEY,
        active INTEGER DEFAULT 1,
        sort INTEGER DEFAULT 0,
        created_by INTEGER DEFAULT 0,
        ts INTEGER NOT NULL
    )""")
    # Контакты открываются один раз: это защита от накрутки и основа для отзывов.
    q("""CREATE TABLE IF NOT EXISTS contact_unlocks (
        ad_id INTEGER NOT NULL, user_id INTEGER NOT NULL, ts INTEGER NOT NULL,
        PRIMARY KEY (ad_id, user_id)
    )""")
    q("""CREATE TABLE IF NOT EXISTS reviews (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ad_id INTEGER NOT NULL,
        seller_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
        text TEXT DEFAULT '',
        ts INTEGER NOT NULL,
        status TEXT DEFAULT 'active',
        UNIQUE (ad_id, user_id)
    )""")
    q("CREATE INDEX IF NOT EXISTS idx_reviews_seller ON reviews(seller_id)")
    try:
        q("ALTER TABLE reviews ADD COLUMN status TEXT DEFAULT 'active'")
    except Exception:
        pass
    q("UPDATE reviews SET status='active' WHERE status IS NULL OR status=''")
    q("CREATE TABLE IF NOT EXISTS favs (user_id INTEGER, ad_id INTEGER, PRIMARY KEY (user_id, ad_id))")
    q("""CREATE TABLE IF NOT EXISTS fav_sellers (
        user_id INTEGER NOT NULL, seller_id INTEGER NOT NULL,
        notify INTEGER DEFAULT 1, ts INTEGER NOT NULL,
        PRIMARY KEY (user_id, seller_id)
    )""")
    q("CREATE TABLE IF NOT EXISTS views (user_id INTEGER, ad_id INTEGER, PRIMARY KEY (user_id, ad_id))")
    q("""CREATE TABLE IF NOT EXISTS search_subs (
        user_id INTEGER NOT NULL, q TEXT NOT NULL, ts INTEGER NOT NULL,
        PRIMARY KEY (user_id, q)
    )""")
    q("""CREATE TABLE IF NOT EXISTS activity (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL, ad_id INTEGER DEFAULT 0, actor INTEGER DEFAULT 0,
        title TEXT DEFAULT '', price TEXT DEFAULT '', ts INTEGER NOT NULL
    )""")
    q("CREATE INDEX IF NOT EXISTS idx_activity_ts ON activity(ts)")
    # Подписка на конкретный лот: пуш, когда цена снизилась после модерации
    q("""CREATE TABLE IF NOT EXISTS ad_watches (
        user_id INTEGER NOT NULL, ad_id INTEGER NOT NULL, ts INTEGER NOT NULL,
        PRIMARY KEY (user_id, ad_id)
    )""")
    # Торг: предложения покупателей по объявлению
    q("""CREATE TABLE IF NOT EXISTS offers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ad_id INTEGER NOT NULL, buyer_id INTEGER NOT NULL,
        amount INTEGER NOT NULL, status TEXT DEFAULT 'new',
        ts INTEGER NOT NULL, decided_ts INTEGER DEFAULT 0
    )""")
    q("CREATE INDEX IF NOT EXISTS idx_offers_ad ON offers(ad_id, status)")
    q("""CREATE TABLE IF NOT EXISTS reports (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ad_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        reason TEXT DEFAULT '',
        status TEXT DEFAULT 'open',
        created_at INTEGER NOT NULL,
        UNIQUE(ad_id, user_id)
    )""")
    q("""CREATE TABLE IF NOT EXISTS review_reports (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        review_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        reason TEXT DEFAULT '',
        status TEXT DEFAULT 'open',
        created_at INTEGER NOT NULL,
        UNIQUE(review_id, user_id)
    )""")
    rep = q("SELECT name FROM sqlite_master WHERE type='table' AND name='reports'", fetch="one")
    if rep:
        cols = {r["name"] for r in q("PRAGMA table_info(reports)", fetch="all")}
        if "id" not in cols:
            q("DROP TABLE IF EXISTS reports_old")
            q("ALTER TABLE reports RENAME TO reports_old")
            q("""CREATE TABLE reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ad_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                reason TEXT DEFAULT '',
                status TEXT DEFAULT 'open',
                created_at INTEGER NOT NULL,
                UNIQUE(ad_id, user_id)
            )""")
            try:
                q("INSERT INTO reports(ad_id,user_id,reason,status,created_at) SELECT ad_id,user_id,'','open',0 FROM reports_old")
            except Exception:
                logging.warning("Не удалось перенести старые жалобы")
            q("DROP TABLE reports_old")
    for r in q("SELECT user_id FROM owner_bind", fetch="all"):
        ADMIN_IDS.add(r["user_id"])
    # vip_until/tears раньше создавались только при запуске Mini App: без WEBAPP_URL
    # команда /vip падала с «no such column: vip_until».
    for col in ("game_phone TEXT", "nick TEXT", "subcategory TEXT DEFAULT ''", "tuning TEXT DEFAULT ''",
                "stage TEXT DEFAULT ''", "wear TEXT DEFAULT ''", "vehicle TEXT DEFAULT ''",
                "kind TEXT DEFAULT 'sell'",
                "vip_until INTEGER DEFAULT 0", "tears INTEGER DEFAULT 0",
                "moderation_msg_ids TEXT DEFAULT '[]'", "moderated_at INTEGER DEFAULT 0",
                "reject_reason TEXT DEFAULT ''", "buyer_id INTEGER DEFAULT 0", "expires_at INTEGER DEFAULT 0",
                "sold_at INTEGER DEFAULT 0", "qty INTEGER DEFAULT 1", "unit_price INTEGER DEFAULT 0",
                "exp_notified INTEGER DEFAULT 0",
                "verified INTEGER DEFAULT 0", "prev_price TEXT DEFAULT ''"):
        try:
            q(f"ALTER TABLE ads ADD COLUMN {col}")
        except Exception:
            pass
    q("CREATE INDEX IF NOT EXISTS idx_ads_feed ON ads(status, expires_at, id)")
    import deals
    deals.migrate(sys.modules[__name__])
    for col in ("display_name TEXT DEFAULT ''", "bio TEXT DEFAULT ''", "avatar_url TEXT DEFAULT ''",
                "xp INTEGER DEFAULT 0", "level INTEGER DEFAULT 1", "name_custom INTEGER DEFAULT 0",
                "last_active INTEGER DEFAULT 0", "privilege TEXT DEFAULT ''", "last_promote INTEGER DEFAULT 0",
                "game_nick TEXT DEFAULT ''", "game_id TEXT DEFAULT ''", "tg_link INTEGER DEFAULT 1",
                "game_nick_h TEXT DEFAULT ''", "game_id_h TEXT DEFAULT ''", "verified INTEGER DEFAULT 0",
                "badge TEXT DEFAULT ''", "coins INTEGER DEFAULT 0", "last_bonus INTEGER DEFAULT 0"):
        try:
            q(f"ALTER TABLE users ADD COLUMN {col}")
        except Exception:
            pass
    # Мусорные литералы «null»/«None», попавшие в базу раньше, показывать нельзя
    for col in ("display_name", "bio", "avatar_url"):
        try:
            q(f"UPDATE users SET {col}='' WHERE lower(trim(COALESCE({col},''))) IN ('null','none','undefined')")
        except Exception:
            pass
    sync_game_hashes()
    # Старые категории переливаем в новую структуру из 7 разделов
    CAT_MIGRATE = {
        "Машины": ("Транспорт", CAR_CLASS_MAP),
        "Дом": ("Недвижимость", {"": "Дома"}),
        "Квартира": ("Недвижимость", {"": "Квартиры"}),
        "Гараж": ("Недвижимость", {"": "Гаражи"}),
        "Огород": ("Недвижимость", {"": "Огороды"}),
        "Услуги": ("Прочее", {"": "Другое"}),
        "Симки": ("Прочее", {"": "Другое"}),
        "Недвижимость": ("Недвижимость", {"Дома": "Дома", "Квартиры": "Квартиры",
                                       "Гаражи": "Гаражи", "Огороды": "Огороды"}),
        "Гаражи": ("Недвижимость", {"": "Гаражи"}),
        "Дома": ("Недвижимость", {"": "Дома"}),
        "Гостиница": ("Бизнесы", {}),
        "Помещение": ("Бизнесы", {}),
        "Другое имущество": ("Прочее", {"": "Другое"}),
    }
    for old, (new_cat, sub_map) in CAT_MIGRATE.items():
        rows = q("SELECT id, subcategory FROM ads WHERE category=?", (old,), "all")
        for r in rows:
            sub = r.get("subcategory") or ""
            new_sub = sub_map.get(sub, "")
            if not new_sub and sub in CAT_SUBS.get(new_cat, []):
                new_sub = sub
            q("UPDATE ads SET category=?, subcategory=? WHERE id=?", (new_cat, new_sub, r["id"]))
    q("DELETE FROM categories WHERE name IN ('Недвижимость','Дома','Гаражи','Гостиница','Помещение','Другое имущество','Машины','Услуги','Симки','Дом','Квартира','Гараж','Огород')")
    try:
        os.chmod(DB_PATH, 0o600)
    except OSError:
        pass


ENC_FIELDS = ("username", "title", "price", "description", "photos", "contact", "game_phone", "nick")
# Текстовые колонки ads, которые могут прийти из БД как NULL — приводим к ''
TEXT_FIELDS = ("category", "subcategory", "tuning", "stage", "wear", "vehicle", "kind", "reject_reason")


def unpack(r):
    if r is None:
        return None
    r = dict(r)
    for f in ENC_FIELDS:
        r[f] = dec(r.get(f))
    for f in TEXT_FIELDS:
        if r.get(f) is None:
            r[f] = ""
    return r


def get_ad(ad_id):
    return unpack(q("SELECT * FROM ads WHERE id=?", (ad_id,), "one"))


# ======================= РОЛИ И БАНЫ =======================
_grant_cleanup_ts = 0


def grant_by_username(user):
    """Привязка прав по @username.
    Владелец (ADMIN_USERNAMES): при первом заходе его @username привязывается к числовому ID навсегда.
    Если ник потом возьмёт кто-то другой (с другим ID), прав он не получит.
    Админ, которого назначил владелец по @username: привязывается к ID при первом заходе."""
    name = ((getattr(user, "username", None) if not isinstance(user, dict) else user.get("username")) or "").lower()
    uid = user["id"] if isinstance(user, dict) else user.id
    if not name:
        return
    if name in ADMIN_USERNAMES:
        bound = q("SELECT user_id FROM owner_bind WHERE username=?", (name,), "one")
        if bound is None:
            q("INSERT OR IGNORE INTO owner_bind (username, user_id) VALUES (?,?)", (name, uid))
            ADMIN_IDS.add(uid)
        elif bound["user_id"] == uid:
            ADMIN_IDS.add(uid)
        else:
            logging.warning("Чужой аккаунт использует ник владельца: доступ не выдан")
    # Очередь живёт 30 дней: старый грант по чужому нику не должен срабатывать внезапно.
    # Чистка просроченных записей — не на каждый запрос, а раз в 10 минут (экономит подключение к БД).
    global _grant_cleanup_ts
    now_ts = int(time.time())
    if now_ts - _grant_cleanup_ts > 600:
        _grant_cleanup_ts = now_ts
        q("DELETE FROM admin_pending WHERE ts>0 AND ts<?", (now_ts - 30 * 86400,))
        q("DELETE FROM admin_pending WHERE ts=0")   # записи до миграции — без даты, считаем просроченными
    if q("DELETE FROM admin_pending WHERE username_h=?", (uhash(name),), "rows"):
        q("INSERT OR IGNORE INTO admins (user_id, added_by, ts) VALUES (?,?,?)", (uid, 0, int(time.time())))


def is_owner(uid) -> bool:
    """Владелец из OWNER_ID имеет абсолютные права. Если OWNER_ID не задан —
    владельцами считаются ADMIN_IDS (обратная совместимость со старым конфигом)."""
    if OWNER_IDS:
        return uid in OWNER_IDS
    return uid in ADMIN_IDS


def is_admin(uid) -> bool:
    return (uid in OWNER_IDS or uid in ADMIN_IDS or is_creator(uid)
            or q("SELECT 1 FROM admins WHERE user_id=?", (uid,), "one") is not None)


def is_creator(uid) -> bool:
    """Со-создатель: полный доступ владельца. Выдаётся только владельцем."""
    return q("SELECT 1 FROM creators WHERE user_id=?", (uid,), "one") is not None


def is_dev(uid) -> bool:
    """Кодер: широкий доступ к управлению контентом и пользователями, но без выдачи ролей."""
    return q("SELECT 1 FROM devs WHERE user_id=?", (uid,), "one") is not None


def role_name(uid) -> str:
    """Единая строка роли для API и интерфейса.
    Один запрос с CASE вместо цепочки is_* (каждый is_* — отдельные подключения к БД,
    а это вызывалось на каждый API-запрос и блокировало event loop)."""
    if is_owner(uid):
        return "owner"
    r = q("""SELECT CASE
        WHEN EXISTS(SELECT 1 FROM creators WHERE user_id=?) THEN 'creator'
        WHEN EXISTS(SELECT 1 FROM admins WHERE user_id=?) THEN 'admin'
        WHEN EXISTS(SELECT 1 FROM devs WHERE user_id=?) THEN 'dev'
        WHEN EXISTS(SELECT 1 FROM mods WHERE user_id=?) THEN 'mod'
        WHEN EXISTS(SELECT 1 FROM supporters WHERE user_id=?) THEN 'support'
        ELSE '' END AS role""", (uid, uid, uid, uid, uid), "one")
    db_role = (r or {}).get("role") or ""
    # приоритет как раньше: creator → admin(вкл. ADMIN_IDS) → dev → mod(вкл. ENV_MOD_IDS) → support
    if db_role == "creator":
        return "creator"
    if db_role == "admin" or uid in ADMIN_IDS:
        return "admin"
    if db_role == "dev":
        return "dev"
    if db_role == "mod" or uid in ENV_MOD_IDS:
        return "mod"
    if db_role == "support":
        return "support"
    return "user"


def db_admins():
    return {r["user_id"] for r in q("SELECT user_id FROM admins", fetch="all")}


def set_admin(arg: str, on: bool, by: int) -> str:
    """Назначить или снять админа по числовому ID или @username. Вызывать только после is_owner()."""
    arg = (arg or "").strip()
    if arg.lstrip("-").isdigit():
        uid = int(arg)
        if on:
            q("INSERT OR IGNORE INTO admins (user_id, added_by, ts) VALUES (?,?,?)", (uid, by, int(time.time())))
        else:
            if uid in ADMIN_IDS or uid in OWNER_IDS:
                return "Владельца снять нельзя."
            q("DELETE FROM admins WHERE user_id=?", (uid,))
        log_event(log_block("Права администратора",
                            ("действие", "выдан" if on else "снят"), ("игрок", f"id {uid}"),
                            ("кем", f"id {by}"), ("когда", fmt_msk())), keep=True)
        return "ok"
    if not re.match(r"^@?[A-Za-z0-9_]{5,32}$", arg):
        return "Укажи числовой ID или @username."
    name = arg.lstrip("@").lower()
    if name in ADMIN_USERNAMES:
        return "Это владелец, он уже главный."
    row = q("SELECT user_id FROM users WHERE username_h=?", (uhash(name),), "one")
    if on:
        if row:
            q("INSERT OR IGNORE INTO admins (user_id, added_by, ts) VALUES (?,?,?)", (row["user_id"], by, int(time.time())))
        else:
            q("INSERT OR REPLACE INTO admin_pending (username_h, ts) VALUES (?,?)", (uhash(name), int(time.time())))
        log_event(log_block("Права администратора",
                            ("действие", "выдан" if on else "снят"), ("игрок", f"@{name}"),
                            ("кем", f"id {by}"), ("когда", fmt_msk())), keep=True)
        return "ok"
    q("DELETE FROM admin_pending WHERE username_h=?", (uhash(name),))
    if row:
        q("DELETE FROM admins WHERE user_id=?", (row["user_id"],))
    log_event(log_block("Права администратора",
                        ("действие", "снят"), ("игрок", f"@{name}"),
                        ("кем", f"id {by}"), ("когда", fmt_msk())), keep=True)
    return "ok"


def resolve_uid(arg) -> int:
    """@username или числовой ID → user_id (0 — не найден)."""
    arg = str(arg or "").strip()
    if arg.lstrip("-").isdigit():
        return int(arg)
    if not re.match(r"^@?[A-Za-z0-9_]{5,32}$", arg):
        return 0
    row = q("SELECT user_id FROM users WHERE username_h=?", (uhash(arg.lstrip("@").lower()),), "one")
    return row["user_id"] if row else 0


def queue_grant(username_h, kind, value, by=0):
    q("DELETE FROM pending_grants WHERE username_h=? AND kind=?", (username_h, kind))
    q("INSERT INTO pending_grants (username_h, kind, value, added_by, ts) VALUES (?,?,?,?,?)",
      (username_h, kind, value or "", by, int(time.time())))


def apply_pending_grants(uid, username):
    name = (username or "").strip().lower()
    if not name:
        return
    uh = uhash(name)
    # Очередь живёт 30 дней: старый грант по чужому нику не должен срабатывать внезапно
    q("DELETE FROM pending_grants WHERE username_h=? AND ts<?", (uh, int(time.time()) - 30 * 86400))
    for r in q("SELECT id, kind, value, added_by FROM pending_grants WHERE username_h=?", (uh,), "all"):
        kind, val = r.get("kind"), r.get("value") or ""
        if kind == "admin":
            q("INSERT OR IGNORE INTO admins (user_id, added_by, ts) VALUES (?,?,?)", (uid, r.get("added_by") or 0, int(time.time())))
        elif kind == "mod":
            q("INSERT OR IGNORE INTO mods (user_id) VALUES (?)", (uid,))
        elif kind == "support":
            q("INSERT OR IGNORE INTO supporters (user_id) VALUES (?)", (uid,))
        elif kind == "creator":
            q("INSERT OR IGNORE INTO creators (user_id, added_by, ts) VALUES (?,?,?)",
              (uid, r.get("added_by") or 0, int(time.time())))
        elif kind == "dev":
            q("INSERT OR IGNORE INTO devs (user_id, added_by, ts) VALUES (?,?,?)",
              (uid, r.get("added_by") or 0, int(time.time())))
        elif kind == "priv":
            q("UPDATE users SET privilege=? WHERE user_id=?", (val, uid))
        elif kind == "verified":
            q("UPDATE users SET verified=? WHERE user_id=?", (1 if val == "1" else 0, uid))
        q("DELETE FROM pending_grants WHERE id=?", (r["id"],))


def db_mods():
    return {r["user_id"] for r in q("SELECT user_id FROM mods", fetch="all")}


def is_mod(uid) -> bool:
    # роль из одного запроса вместо is_admin+is_dev+mods (5+ подключений к БД на вызов)
    return role_name(uid) in ("owner", "creator", "admin", "dev", "mod")


def db_supporters():
    return {r["user_id"] for r in q("SELECT user_id FROM supporters", fetch="all")}


def db_creators():
    return {r["user_id"] for r in q("SELECT user_id FROM creators", fetch="all")}


def db_devs():
    return {r["user_id"] for r in q("SELECT user_id FROM devs", fetch="all")}


def is_support(uid) -> bool:
    """Поддержка: видит жалобы и закрывает их, но не модерирует и не банит."""
    return is_mod(uid) or q("SELECT 1 FROM supporters WHERE user_id=?", (uid,), "one") is not None


def staff_ids():
    return (ADMIN_IDS | OWNER_IDS | db_admins() | ENV_MOD_IDS | db_mods() | db_supporters()
            | db_creators() | db_devs())


def promote_wait(uid) -> int:
    """Секунд до следующего поднятия в ТОП (0 — можно прямо сейчас)."""
    u = q("SELECT privilege, last_promote FROM users WHERE user_id=?", (uid,), "one") or {}
    cd = PROMOTE_PRIV if (u.get("privilege") in PRIVILEGES or is_mod(uid)) else PROMOTE_BASE
    return max(0, int(u.get("last_promote") or 0) + cd - int(time.time()))


def is_banned(uid) -> bool:
    """Проверка бана с автоматическим снятием при истечении.
    Использует одну транзакцию для избежания race condition."""
    now = int(time.time())
    # Снимаем бан если срок истёк
    q("UPDATE users SET banned=0, ban_until=0 WHERE user_id=? AND ban_until > 0 AND ban_until < ?",
      (uid, now))
    # Проверяем текущий статус
    r = q("SELECT banned FROM users WHERE user_id=?", (uid,), "one")
    return bool(r and r["banned"])


def parse_target(arg: str):
    if arg.lstrip("-").isdigit():
        return int(arg)
    if arg.startswith("@") and len(arg) > 1:
        r = q("SELECT user_id FROM users WHERE username_h=?", (uhash(arg),), "one")
        return r["user_id"] if r else None
    return None


DUR_RE = re.compile(r"^(\d{1,4})([hd])$", re.I)


def parse_duration(token: str):
    m = DUR_RE.match(token or "")
    if not m:
        return None
    n = int(m.group(1))
    return n if m.group(2).lower() == "h" else n * 24


# ======================= ВАЛИДАЦИЯ =======================
URL_RE = re.compile(r"(https?://|www\.|t\.me/|telegram\.me/|\b\w+\.(com|ru|net|org|xyz|me|io|ly|cc|top|site|online|info)\b)", re.I)
NICK_RE = re.compile(r"^[A-Za-zА-Яа-яЁё]{2,12}_[A-Za-zА-Яа-яЁё0-9]{2,12}$", re.UNICODE)   # Name_Username, латиница/кириллица и цифры
JUNK_RUN_RE = re.compile(r"(\S)\1{9,}")   # 10+ одинаковых непробельных символов подряд — спам-мусор
GAME_PHONE_RE = re.compile(r"^[0-9]{5,7}$")   # контакт в игре: 5–7 цифр, без дефисов
GAME_ID_RE = re.compile(r"^[0-9]{6,7}$")   # игровой номер/SIM-код в профиле: 6–7 цифр


def game_phone_digits(s):
    return re.sub(r"[\s\-.]", "", s or "")


def fmt_game_phone(s):
    """Номер в Radmir показывают так: 22-22-88. Группы по две цифры справа, остаток слева."""
    d = game_phone_digits(s)
    parts = []
    while len(d) > 2:
        parts.insert(0, d[-2:])
        d = d[:-2]
    if d:
        parts.insert(0, d)
    return "-".join(parts)
CONTACT_RE = re.compile(r"^(@[A-Za-z0-9_]{5,32}|\+?[0-9][0-9 ()\-]{6,18}[0-9])$")
CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u200b-\u200f\u202a-\u202e]")


def clean(s: str) -> str:
    return CTRL_RE.sub("", s or "").strip()


# Эмодзи, дингбаты и иероглифы (CJK, кана, хангыль) — в текстах доски запрещены.
FORBIDDEN_RANGES = ((0x1F000, 0x1FAFF), (0x2190, 0x21FF), (0x2300, 0x23FF),
                    (0x2460, 0x24FF), (0x25A0, 0x25FF), (0x2600, 0x27BF), (0x2B00, 0x2BFF),
                    (0x2E80, 0x9FFF), (0xAC00, 0xD7AF), (0xF900, 0xFAFF),
                    (0x20000, 0x2A6DF), (0x2A700, 0x2B73F))
FORBIDDEN_CHARS = {0xFE0F, 0x200D}


def has_forbidden(s: str) -> bool:
    """Эмодзи/значки из спецдиапазонов и иероглифы (китайские, японские, корейские)."""
    for c in s or "":
        o = ord(c)
        if o in FORBIDDEN_CHARS or any(a <= o <= b for a, b in FORBIDDEN_RANGES):
            return True
    return False


def has_junk(s: str) -> bool:
    """Мусор в тексте: эмодзи/иероглифы, длинные повторы символов."""
    s = clean(s)
    if not s:
        return False
    if has_forbidden(s) or JUNK_RUN_RE.search(s):
        return True
    weird = sum(1 for c in s if ord(c) > 0x2100)   # эмодзи и декоративные значки
    return weird * 4 > len(s)


def esc(s):
    return html.escape(str(s or ""))


MSK = timezone(timedelta(hours=3))   # Москва, UTC+3 без перехода на летнее время


def fmt_msk(ts=None) -> str:
    """Время для людей: 15.12.2026 15:04 МСК."""
    return datetime.fromtimestamp(int(ts or time.time()), MSK).strftime("%d.%m.%Y %H:%M") + " МСК"


async def actor_name(bot, uid) -> str:
    """Кто выполнил действие: @username, имя из Telegram или ник в профиле."""
    try:
        ch = await bot.get_chat(uid)
        un = getattr(ch, "username", "") or ""
        if un:
            return f"@{un}"
        nm = " ".join(x for x in (getattr(ch, "first_name", "") or "",
                                  getattr(ch, "last_name", "") or "") if x).strip()
        if nm:
            return nm
    except Exception:
        pass
    r = q("SELECT display_name FROM users WHERE user_id=?", (uid,), "one")
    if r and r.get("display_name"):
        return r["display_name"]
    return f"id {uid}"


# ---------- Уведомления и журнал: единая очередь + worker ----------
# Все служебные сообщения (журнал, модерация, карточки с кнопками) идут через
# одну очередь и один worker. Приёмники — ТОЛЬКО чаты: LOG_CHANNEL_ID и
# MODERATION_CHAT_ID. В личку админам система не пишет никогда: ID
# пользователя в *_CHAT_ID отклоняется ещё при чтении env (_chat_id).
# Каждое событие уходит во ВСЕ настроенные чаты (не «первый успешный» —
# иначе при двух чатах один оставался пустым). Полный провал — возврат
# в очередь с паузой, до 5 кругов, потом событие уходит в stderr.

_log_q = queue.Queue(maxsize=2000)
LOG_TTL = 86400  # устарело: автоудаление логов отключено, журнал хранится постоянно


def mod_chat_id():
    """Эффективный ID чата модерации: переопределение из БД
    (команда /modchat внутри группы) или MODERATION_CHAT_ID из env.
    Числовой ID (-100...) — @username не везде работает для API."""
    try:
        r = q("SELECT value FROM meta WHERE key='mod_chat_id'", fetch="one")
        if r and r["value"]:
            return int(r["value"])
    except Exception:
        pass
    return MODERATION_CHAT_ID


def _notify_targets():
    """Чаты-приёмники. Чат модерации первым — админ-группа важнее канала."""
    out = []
    for t in (mod_chat_id(), LOG_CHANNEL_ID):
        if t and t not in out:
            out.append(t)
    return out


def _enqueue(item) -> bool:
    """item = (text, keep, markup, tries). False — очередь переполнена."""
    try:
        _log_q.put_nowait(item)
        return True
    except queue.Full:
        logging.error("Очередь уведомлений переполнена, событие потеряно: %s",
                      str(item[0])[:120])
        return False


def log_event(text: str, keep: bool = False) -> bool:
    """Событие журнала: шапка «лог · время» + текст. keep=True — не удалять.
    Безопасно вызывать из любого места, включая синхронный код."""
    return _enqueue((f"// <b>лог</b> · {fmt_msk()}\n{DIV}\n\n{text}", bool(keep), None, 0))


def log_notice(text: str) -> bool:
    """Важное служебное уведомление без шапки «лог» (старт/стоп бота, деплой)."""
    return _enqueue((text, True, None, 0))


def log_raw(text: str, keep: bool = False) -> bool:
    """Текст уведомления с собственным оформлением — без шапки «лог»."""
    return _enqueue((text, bool(keep), None, 0))


def log_card(text: str, markup=None) -> bool:
    """Сообщение с inline-кнопками (карточка модерации). Не удаляется."""
    return _enqueue((text, True, markup, 0))


LYRICS_PATH = os.path.join(HERE, "lyrics.txt")
_LYRICS = None


def _lyric():
    """Случайная строка из lyrics.txt — «открытка» к логу. Файла нет — None."""
    global _LYRICS
    if _LYRICS is None:
        try:
            with open(LYRICS_PATH, encoding="utf-8") as f:
                _LYRICS = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
        except OSError:
            _LYRICS = []
    return random.choice(_LYRICS) if _LYRICS else None


async def _log_delete_later(bot, chat_id, message_id, delay=LOG_TTL):
    """Удаляет рутинное уведомление из чата журнала через delay секунд."""
    try:
        await asyncio.sleep(delay)
        await bot.delete_message(chat_id, message_id)
    except Exception:
        pass  # сообщение уже удалено/слишком старое — не страшно


async def _deliver(bot, item):
    text, keep = item[0], item[1]
    markup = item[2] if len(item) > 2 else None
    tries = item[3] if len(item) > 3 else 0
    targets = _notify_targets()
    if not targets:
        logging.error("Уведомление без чатов-приёмников (задайте LOG_CHANNEL_ID "
                      "или MODERATION_CHAT_ID): %s", text[:120])
        return
    delivered = False
    for target in targets:
        try:
            await bot.send_message(target, text, reply_markup=markup)
            delivered = True
        except Exception as e:
            logging.warning("Уведомление не доставлено в %s: %s", target, e)
    if delivered:
        return
    # Ни один чат не принял — временный сбой? Возвращаем в очередь (до 5 кругов).
    if tries < 5:
        await asyncio.sleep(30)
        _enqueue((text, keep, markup, tries + 1))
    else:
        logging.error("Уведомление потеряно после 5 попыток: %s", text[:120])


async def _check_notify_targets(bot):
    """При старте проверяет, куда бот реально может писать.
    Результат — в stderr (логи Railway): сразу видно, настроен ли
    админ-чат и есть ли у бота там права."""
    targets = _notify_targets()
    if not targets:
        logging.error("УВЕДОМЛЕНИЯ: нет чатов-приёмников — журнал и модерация "
                      "никуда не уйдут. Задай MODERATION_CHAT_ID или LOG_CHANNEL_ID.")
        return
    me = await bot.get_me()
    for t in targets:
        try:
            chat = await bot.get_chat(t)
            try:
                mem = await bot.get_chat_member(t, me.id)
                st = mem.status
            except Exception:
                st = "не участник?"
            # В канале писать может только админ; в группе — любой участник.
            can_post = (chat.type == "channel" and st in ("administrator", "creator")) \
                or chat.type in ("group", "supergroup")
            level = "OK" if can_post else "НЕТ ПРАВ"
            logging.info("УВЕДОМЛЕНИЯ: %s → %s (%s), бот: %s — %s",
                         t, getattr(chat, "title", "?") or chat.type, chat.type, st, level)
            if not can_post:
                logging.error("УВЕДОМЛЕНИЯ: в чат %s бот не может писать — "
                              "добавь бота в группу/канал и дай права.", t)
        except Exception as e:
            logging.error("УВЕДОМЛЕНИЯ: чат %s недоступен боту: %s", t, e)


async def _log_worker(bot):
    """Единственный доставщик уведомлений. При наплыве событий держит
    небольшой темп (~12/мин), чтобы не ловить flood-limit Telegram."""
    while True:
        item = await asyncio.to_thread(_log_q.get)
        await _deliver(bot, item)
        if _log_q.qsize() > 3:
            await asyncio.sleep(5)


def log_block(title, *pairs):
    """Аккуратная запись журнала: заголовок события и строки «ключ: значение».
    Пустые значения пропускаются. Текст значений экранируйте через esc()."""
    lines = [f"// <b>{title}</b>", ""]
    for k, v in pairs:
        if v not in (None, ""):
            lines.append(f"{k}: {v}")
    return "\n".join(lines)


# Заголовки событий, которые не удаляются из чата журнала (важные для истории).
_KEEP_LOG_TITLES = ("Права администратора", "Привилегия", "роль", "Роль", "Модератор",
                    "забанен", "Варн", "варн", "Массовое", "Рассылка", "Категория")


async def mod_log(bot, text: str, keep: bool = False):
    """Строка в журнал модерации. Идёт через общую очередь — доставку гарантирует worker.
    Важные события (роли, баны, варны, права) остаются в чате, рутинные — 10 минут."""
    if mod_chat_id() or LOG_CHANNEL_ID:
        if not keep:
            keep = any(t in text for t in _KEEP_LOG_TITLES)
        log_event(text, keep=keep)


def _uget(user, name, default=""):
    if isinstance(user, dict):
        return user.get(name, default) or default
    return getattr(user, name, default) or default


def user_slot_free(uid):
    """Есть ли место для пользователя: существующие проходят всегда,
    новичок — только если в базе меньше MAX_USERS. Владелец/админы из
    конфига не ограничиваются."""
    if uid in OWNER_IDS or uid in ADMIN_IDS:
        return True
    if q("SELECT 1 FROM users WHERE user_id=?", (uid,), "one"):
        return True
    n = (q("SELECT COUNT(*) AS n FROM users", fetch="one") or {}).get("n", 0)
    return n < MAX_USERS


def touch_user(user):
    """Создаёт/обновляет публичный профиль по данным Telegram. username хранится только хэшем."""
    uid = user["id"] if isinstance(user, dict) else user.id
    username = (_uget(user, "username") or "").strip().lstrip("@")
    first = clean(_uget(user, "first_name", ""))[:40]
    last = clean(_uget(user, "last_name", ""))[:40]
    display = clean(" ".join(x for x in (first, last) if x))[:40] or username or f"Игрок {uid}"
    avatar = (_uget(user, "photo_url") or "").strip()
    if not avatar.startswith("https://"):
        avatar = ""
    ts = int(time.time())
    q("""INSERT INTO users (user_id, username_h, display_name, avatar_url, first_seen, last_seen, last_active)
         VALUES (?,?,?,?,?,?,?)
         ON CONFLICT(user_id) DO UPDATE SET
           username_h=excluded.username_h,
           display_name=CASE WHEN users.name_custom=1 THEN users.display_name
                             ELSE COALESCE(NULLIF(excluded.display_name,''), users.display_name) END,
           avatar_url=CASE WHEN users.avatar_url LIKE '/u/%' THEN users.avatar_url
                           ELSE COALESCE(NULLIF(excluded.avatar_url,''), users.avatar_url) END,
           last_active=excluded.last_seen,
           last_seen=excluded.last_seen""",
      (uid, uhash(username), display, avatar, ts, ts, ts))
    apply_pending_grants(uid, username)
    return uid


def category_list():
    extra = [r["name"] for r in q("SELECT name FROM categories WHERE active=1 ORDER BY sort, name", fetch="all")]
    return CATEGORIES + [x for x in extra if x not in CATEGORIES and not ACC_RE.search(x)]


def xp_need(level):
    """XP, необходимый для перехода с уровня `level` на следующий. Растёт с уровнем."""
    return 60 + (level - 1) * 40


def level_info(xp):
    xp = max(0, int(xp or 0))
    level, into = 1, xp
    need = xp_need(level)
    while into >= need:
        into -= need
        level += 1
        need = xp_need(level)
    return {"level": level, "xp": xp, "into": into, "need": need}


def award_xp(uid, event_key, xp, meta=""):
    """XP начисляется только по уникальному серверному событию — накрутка повтором не работает."""
    if not uid or not event_key or xp <= 0:
        return False
    try:
        q("INSERT INTO xp_events (event_key, user_id, xp, meta, ts) VALUES (?,?,?,?,?)",
          (event_key, uid, xp, clean(meta)[:200], int(time.time())))
    except sqlite3.IntegrityError:
        return False
    row = q("SELECT COALESCE(xp,0) AS xp FROM users WHERE user_id=?", (uid,), "one")
    if not row:
        q("INSERT INTO users (user_id, xp, level, first_seen, last_seen) VALUES (?,?,1,?,?)",
          (uid, xp, int(time.time()), int(time.time())))
        return True
    new_xp = int(row["xp"] or 0) + xp
    q("UPDATE users SET xp=?, level=? WHERE user_id=?", (new_xp, level_info(new_xp)["level"], uid))
    return True


def award_coins(uid, n, event_key, reason=""):
    """Начисляет койны один раз на серверное событие — повторное одобрение не дублирует."""
    if not uid or not event_key or n <= 0:
        return False
    try:
        q("INSERT INTO xp_events (event_key, user_id, xp, meta, ts) VALUES (?,?,?,?,?)",
          (event_key, uid, 0, clean(reason or event_key)[:200], int(time.time())))
    except sqlite3.IntegrityError:
        return False
    q("UPDATE users SET coins=COALESCE(coins,0)+? WHERE user_id=?", (int(n), uid))
    return True


def profile_stats(uid):
    now = int(time.time())
    ads = q("""SELECT COUNT(*) AS total,
               SUM(status='active' AND (expires_at=0 OR expires_at>?)) AS active,
               SUM(status='sold') AS sold,
               SUM(status='pending') AS pending,
               COALESCE(SUM(COALESCE(tears,0)),0) AS tears
             FROM ads WHERE user_id=?""", (now, uid), "one") or {}
    rev = q("SELECT ROUND(AVG(rating),1) AS av, COUNT(*) AS n FROM reviews WHERE seller_id=? AND status='active'", (uid,), "one") or {}
    given = q("SELECT COUNT(*) AS n FROM reviews WHERE user_id=? AND status='active'", (uid,), "one") or {}
    favs = q("SELECT COUNT(*) AS n FROM favs WHERE user_id=?", (uid,), "one") or {}
    unlocks = q("SELECT COUNT(*) AS n FROM contact_unlocks WHERE user_id=?", (uid,), "one") or {}
    return {
        "ads_total": ads.get("total") or 0,
        "ads_active": ads.get("active") or 0,
        "ads_sold": ads.get("sold") or 0,
        "ads_pending": ads.get("pending") or 0,
        "tears": ads.get("tears") or 0,
        "rating": rev.get("av"),
        "reviews": rev.get("n") or 0,
        "reviews_given": given.get("n") or 0,
        "favs": favs.get("n") or 0,
        "unlocks": unlocks.get("n") or 0,
    }


def achievements(stats):
    """Все достижения с флагом got — профиль показывает и закрытые."""
    out = []
    def add(key, title, desc, ok):
        out.append({"id": key, "title": title, "desc": desc, "got": bool(ok)})
    add("first_ad", "Первая сделка", "Подал первое объявление", stats["ads_total"] >= 1)
    add("seller", "Продавец", "Есть объявление в ленте", stats["ads_active"] >= 1)
    add("first_sale", "Продал", "Первое объявление снято как проданное", stats["ads_sold"] >= 1)
    add("reliable", "Надёжный", "Три и больше успешных продаж", stats["ads_sold"] >= 3)
    add("known", "Известный", "Пять и больше отзывов", stats["reviews"] >= 5)
    add("reviewer", "Покупатель", "Оставил три отзыва", stats["reviews_given"] >= 3)
    add("collector", "Коллекционер", "Десять объявлений в избранном", stats["favs"] >= 10)
    return out


def public_profile(uid):
    u = q("SELECT user_id, display_name, bio, avatar_url, xp, level, first_seen, last_seen, privilege, game_nick, game_id, tg_link, verified, badge FROM users WHERE user_id=?",
          (uid,), "one")
    if not u:
        return None
    stats = profile_stats(uid)
    sl = q("SELECT url, live FROM stream_links WHERE user_id=?", (uid,), "one") or {}
    xp = int(u.get("xp") or 0)
    name = pubtxt(u.get("display_name"))
    bio = pubtxt(dec(u.get("bio")) if u.get("bio") else "")
    avatar = pubtxt(u.get("avatar_url"))
    gnick = pubtxt(dec(u.get("game_nick")))
    gid = pubtxt(dec(u.get("game_id")))
    return {
        "id": uid,
        "name": name or f"Игрок {uid}",
        "bio": bio,
        "avatar": avatar,
        # dec() при неудаче возвращает '' — сырой мусор из базы («null», шифротекст) не показываем
        "game_nick": gnick,
        "game_id": gid,
        "tg_link": u.get("tg_link") != 0,
        "xp": xp,
        "level": level_info(xp),
        "stats": stats,
        "rating": stats["rating"],
        "reviews": stats["reviews"],
        "achievements": achievements(stats),
        "member_since": u.get("first_seen") or 0,
        "staff": is_mod(uid),
        "role": role_name(uid),
        "privilege": u.get("privilege") or "",
        "verified": bool(u.get("verified")),
        "badge": pubtxt(u.get("badge")),
        "live": bool(sl.get("live")),
        "stream_url": pubtxt(sl.get("url") or ""),
        "last_seen": int(u.get("last_seen") or 0),
        "online": bool(u.get("last_seen") and int(time.time()) - int(u.get("last_seen")) < 600),
    }


def is_moderation_chat(chat):
    ref = mod_chat_id()
    if not ref:
        return False
    cid = getattr(chat, "id", None)
    if isinstance(ref, int) and cid == ref:
        return True
    if _MOD_CHAT_ID and cid == _MOD_CHAT_ID:
        return True
    if isinstance(ref, int):
        return False
    want = str(ref).lstrip("@").lower()
    return (getattr(chat, "username", None) or "").lower() == want


async def can_moderate_chat(bot: Bot, uid: int, chat_ref=None) -> bool:
    """Модератор/админ или участник группы проверки. Проверка на сервере."""
    if is_banned(uid) and not is_mod(uid):
        return False
    if is_mod(uid):
        return True
    ref = chat_ref or mod_chat_id()
    if not ref:
        return False
    try:
        mem = await bot.get_chat_member(ref, uid)
        status = getattr(mem, "status", "")
        return status in ("creator", "administrator", "member") or (
            status == "restricted" and bool(getattr(mem, "is_member", False)))
    except Exception:
        return False


def ad_photo_files(ad):
    """Локальные фото объявления -> FSInputFile. Возвращает (files, missing)."""
    photos, missing = [], 0
    for p in json.loads(ad.get("photos") or "[]"):
        if str(p).startswith("f:"):
            path = os.path.join(DATA_DIR, p[2:])
            if not os.path.exists(path):
                path = os.path.join(HERE, p[2:])
            if os.path.exists(path):
                photos.append(FSInputFile(path))
            else:
                missing += 1
                logging.warning("Фото объявления %s не найдено: %s", ad.get("id", "preview"), path)
        else:
            photos.append(p)
    return photos, missing


def seller_rating(uid):
    """Средняя оценка продавца по всем его объявлениям."""
    if not uid:
        return None, 0
    r = q("SELECT ROUND(AVG(rating), 1) AS av, COUNT(*) AS n FROM reviews WHERE seller_id=? AND status='active'", (uid,), "one")
    return (r["av"], r["n"]) if r else (None, 0)


def rub(p):
    """Цена всегда в рублях: убирает доллары и дописывает «руб.»."""
    p = (p or "").replace("$", "").strip()
    if not re.search(r"\d", p) or re.search(r"руб|₽|\d\s*р\b", p, re.I):
        return p
    return p + " руб."


def _digits_only(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def fmt_price(p) -> str:
    """Чистое число -> с точками: 35000000 / «35 000 000» -> 35.000.000. Всё остальное («5кк», «300к») как есть."""
    p = (p or "").strip()
    if not p or re.search(r"[а-яa-z]", p, re.I):
        return p
    digits = _digits_only(p)
    if not digits:
        return p
    return f"{int(digits):,}".replace(",", ".")


def price_label(p) -> str:
    """Цена для показа людям. Число -> «5.200.000 руб.», «5кк» и «договорная» остаются как написал продавец."""
    p = (p or "").replace("$", "").strip()
    if not p:
        return ""
    t = fmt_price(p)
    if re.search(r"руб|₽|\d\s*р\b", t, re.I) or re.search(r"[а-яa-z]", t, re.I):
        return t
    return t + " руб."


def car_info(ad) -> str:
    """Дополнительная техника для категории «Транспорт»: модель, тюнинг, стаж, износ."""
    lines = []
    if ad.get("vehicle"):
        lines.append(f"Модель: {esc(ad['vehicle'])}")
    if ad.get("tuning"):
        lines.append(f"Тюнинг: {esc(ad['tuning'])}")
    if ad.get("stage"):
        lines.append(f"Стейдж: {esc(ad['stage'])}")
    if ad.get("wear"):
        lines.append(f"Износ: {esc(ad['wear'])}")
    return ("\n".join(lines) + "\n") if lines else ""


def case_info(ad) -> str:
    """Параметры кейса: количество, цена за штуку, итог."""
    if ad.get("category") != "Кейсы" or not ad.get("unit_price"):
        return ""
    qty = ad.get("qty") or 1
    lines = [f"Количество: {qty} шт.",
             f"Цена за штуку: {fmt_price(str(ad['unit_price']))} руб.",
             f"Итого: {price_label(ad.get('price'))}"]
    return "\n".join(lines) + "\n"


def ad_text(ad, private=False):
    tag = "#" + re.sub(r"\s+", "", ad["category"].split(" ", 1)[-1]) + " #Radmir14"
    rating, reviews_n = seller_rating(ad.get("user_id"))
    su = q("SELECT display_name, privilege, game_nick FROM users WHERE user_id=?", (ad.get("user_id"),), "one") or {}
    seller = pubtxt(dec(su.get("game_nick"))) or pubtxt(su.get("display_name")) or ad.get("username") or f"Игрок {ad.get('user_id')}"
    priv = PRIVILEGES.get(su.get("privilege") or "", "")
    seller_line = (f"{'Арендодатель' if ad.get('kind') == 'rent' else ('Покупатель' if ad.get('kind') == 'buy' else 'Продавец')}: {esc(seller)}"
                   + (f" · {priv}" if priv else "") + "\n")
    contacts = ""
    if private:
        contacts = ((f"Ник в игре: {esc(ad['nick'])}\n" if ad.get("nick") else "")
                    + (f"Номер в игре: {esc(ad['game_phone'])}\n" if ad.get("game_phone") else "")
                    + (f"Контакт: {esc(ad['contact'])}\n" if ad.get("contact") else ""))
    sub_line = f" · {esc(ad['subcategory'])}" if ad.get("subcategory") else ""
    return (
        f"<b>{esc(ad['title'])}</b>\n\n"
        f"{esc(ad['category'])}{sub_line}\n"
        f"Цена: {esc(price_label(ad['price']))}\n\n"
        f"{esc(ad['description'])}\n\n"
        + seller_line
        + (f"Рейтинг: ★ {rating} · отзывов: {reviews_n}\n" if reviews_n else "")
        + contacts
        + car_info(ad)
        + case_info(ad)
        + "\n"
        f"{esc(tag)}"
    )


def _visible_len(text: str) -> int:
    """Длина текста без HTML-тегов: лимит подписи к фото в Telegram — 1024."""
    return len(html.unescape(re.sub(r"<[^>]*>", "", text or "")))


async def send_ad(bot: Bot, chat_id, ad, strict=False, text=None):
    text = text or ad_text(ad)
    stored = json.loads(ad["photos"] or "[]")
    photos, missing = ad_photo_files(ad)
    if stored and not photos and strict:
        raise RuntimeError("Фото объявления не найдены на диске")
    if not photos:
        m = await bot.send_message(chat_id, text)
        return [m.message_id]

    ids = []
    # Caption Telegram ограничена 1024 символами. Короткий заголовок с ценой
    # всегда уходит с фото, полный текст — отдельным сообщением. Если оно не
    # отправится, медиа уже закреплено за объявлением и не останется «сиротой».
    full = _visible_len(text) <= 1024
    caption = text if full else f"<b>{esc(ad.get('title', ''))}</b>\n{esc(price_label(ad.get('price', '')))}"
    if len(photos) == 1:
        m = await bot.send_photo(chat_id, photos[0], caption=caption)
        ids.append(m.message_id)
    else:
        mg = MediaGroupBuilder(caption=caption)
        for p in photos:
            mg.add_photo(media=p)
        ids.extend(m.message_id for m in await bot.send_media_group(chat_id, mg.build()))
    if not full:
        try:
            ids.append((await bot.send_message(chat_id, text)).message_id)
        except Exception:
            logging.warning("Не удалось отправить полный текст объявления %s после фото", ad.get("id", "preview"))
    return ids


CHANNEL_HINT = ("Добавь бота в канал и назначь администратором с правами "
                "«Публиковать сообщения» и «Удалять сообщения».")


def channel_problem(e: Exception) -> str:
    """Понятная причина, почему не получилось опубликовать в канал."""
    if not CHANNEL_ID:
        return "Не задан CHANNEL_ID. Укажи @имя_канала или числовой ID (-100...) в переменных окружения."
    t = str(e).lower()
    if "chat not found" in t or "channel not found" in t:
        return ("Канал не найден. Проверь CHANNEL_ID (@имя_канала или -100...). "
                "Канал должен быть публичным. " + CHANNEL_HINT)
    if ("not a participant" in t or "not a member" in t or "kicked" in t or "user not found" in t):
        return "Бот не состоит в канале. " + CHANNEL_HINT
    if "can't send messages to bots" in t or "bots can't" in t:
        return "CHANNEL_ID указывает на бота, а не на канал. Укажи @имя_канала или -100...."
    if ("not enough rights" in t or "need administrator" in t or "forbidden" in t
            or "have no rights" in t or "rights to send" in t or "can't send messages" in t):
        return "У бота нет прав на публикацию в канале. " + CHANNEL_HINT
    if "caption is too long" in t or "message is too long" in t or "text is too long" in t:
        return "Слишком длинное объявление. Сократи описание и попробуй ещё раз."
    # Раньше здесь терялся текст ошибки и модератор видел только тип исключения.
    detail = str(e).strip() or "без текста ошибки"
    if len(detail) > 180:
        detail = detail[:180] + "…"
    return f"Не удалось опубликовать в канал: {type(e).__name__}: {detail}"


async def channel_diagnostic(bot: Bot):
    """Проверка канала для логов и команды /channel. Возвращает (ok, строки)."""
    if not CHANNEL_ID:
        return False, ["CHANNEL_ID не задан. Укажи @имя_канала или числовой ID (-100...)."]
    lines = [f"Канал: {CHANNEL_ID}"]
    try:
        chat = await bot.get_chat(CHANNEL_ID)
    except Exception as e:
        return False, lines + [channel_problem(e)]
    lines[0] += f" ({chat.type}" + (f": {chat.title}" if chat.title else "") + ")"
    ok = True
    if chat.type == "private":
        lines.append("CHANNEL_ID указывает на пользователя, а не на канал.")
        ok = False
    elif chat.type != "channel":
        lines.append(f"Это чат типа «{chat.type}», а не канал — проверь CHANNEL_ID.")
    try:
        me = await bot.get_me()
        bot_name = f"@{me.username}" if me.username else str(me.id)
        mem = await bot.get_chat_member(CHANNEL_ID, me.id)
    except Exception as e:
        return False, lines + [channel_problem(e)]
    status = getattr(mem, "status", "?")
    lines.append(f"Бот {bot_name}: статус {status}")
    if status not in ("administrator", "creator"):
        lines.append("Бот не админ канала.")
        lines.append("1. Добавь бота в канал.")
        lines.append("2. Назначь администратором.")
        lines.append("3. Включи «Публиковать сообщения» и «Удалять сообщения».")
        ok = False
    else:
        can_post = getattr(mem, "can_post_messages", None)
        can_del = getattr(mem, "can_delete_messages", None)
        lines.append(f"Публикация: {'да' if can_post is not False else 'нет'}; "
                     f"удаление: {'да' if can_del is not False else 'нет'}")
        if can_post is False:
            lines.append("Включи боту право «Публиковать сообщения».")
            ok = False
        if can_del is False:
            lines.append("Без права удаления не получится снимать объявления и банить.")
    return ok, lines


async def check_channel(bot: Bot):
    """При запуске проверяем, что CHANNEL_ID это канал и бот в нём админ."""
    if not CHANNEL_ID:
        logging.info("Канал не задан — объявления публикуются только в приложении")
        return
    ok, lines = await channel_diagnostic(bot)
    for line in lines:
        if ok:
            logging.info("Канал: %s", line)
        else:
            logging.error("Канал: %s", line)


async def remove_from_channel(bot: Bot, ad):
    for mid in json.loads(ad.get("channel_msg_ids") or "[]"):
        try:
            await bot.delete_message(CHANNEL_ID, mid)
        except Exception:
            logging.warning("Не удалось удалить сообщение в канале")


_MOD_CHAT_ID = None   # числовой ID группы модерации после первого успешного ответа


def mod_chat_ref():
    """Для deleteMessage надёжнее числовой ID: @username каналов и групп работает не везде."""
    return _MOD_CHAT_ID or mod_chat_id()


async def remove_moderation_message(bot: Bot, ad):
    ref = mod_chat_ref()
    if not ref:
        return
    for mid in json.loads(ad.get("moderation_msg_ids") or "[]"):
        try:
            await bot.delete_message(ref, mid)
        except Exception:
            logging.warning("Не удалось удалить сообщение модерации #%s", ad.get("id"))


async def moderation_diagnostic(bot: Bot):
    """Проверка группы модерации для логов и команды /modchat."""
    ref = mod_chat_id()
    if not ref:
        return False, ["Чат модерации не задан. Отправь /modchat внутри нужной группы."]
    lines = [f"Группа модерации: {ref}"]
    try:
        chat = await bot.get_chat(ref)
    except Exception as e:
        return False, lines + [f"Не удалось открыть чат: {type(e).__name__}: {e}"]
    global _MOD_CHAT_ID
    _MOD_CHAT_ID = chat.id
    lines[0] += f" ({chat.type}" + (f": {chat.title}" if chat.title else "") + ")"
    ok = chat.type in ("group", "supergroup")
    if not ok:
        lines.append("Это не группа/супергруппа — укажи именно чат модераторов.")
    try:
        me = await bot.get_me()
        mem = await bot.get_chat_member(ref, me.id)
        status = getattr(mem, "status", "?")
        lines.append(f"Бот в чате: {status}")
        if status in ("left", "kicked"):
            lines.append("Добавь бота в группу модерации.")
            ok = False
    except Exception as e:
        lines.append(f"Не удалось проверить участие бота: {type(e).__name__}: {e}")
        ok = False
    return ok, lines


async def check_moderation(bot: Bot):
    ok, lines = await moderation_diagnostic(bot)
    for line in lines:
        (logging.info if ok else logging.error)("Модерация: %s", line)


def ad_author(ad):
    return f"@{ad['username']}" if ad.get("username") else "без @username"


def _norm_title(t):
    return re.sub(r"\s+", " ", re.sub(r"[^\wа-яё ]", "", (t or "").lower())).strip()


def similar_ads(ad):
    """Похожие объявления на доске: тот же автор с похожим заголовком
    или любой автор с точно таким же заголовком и ценой."""
    norm = _norm_title(ad.get("title"))
    if len(norm) < 6:
        return []
    price = ad.get("price") or ""   # ad уже распакован — price в открытом виде
    out = []
    for r in q("""SELECT id, user_id, title, price, status FROM ads
                  WHERE status IN ('active','pending','publishing') AND id<>?""",
               (ad["id"],), fetch="all"):
        t = _norm_title(dec(r["title"] or ""))
        if not t:
            continue
        same_author = r["user_id"] == ad["user_id"]
        dup = t == norm or (same_author and min(len(t), len(norm)) >= 8
                            and (t in norm or norm in t)) or (t == norm and dec(r["price"] or "") == price)
        if dup:
            out.append({"id": r["id"], "user_id": r["user_id"],
                        "title": dec(r["title"]), "price": dec(r["price"]), "status": r["status"]})
    return out[:5]


def moderation_text(ad, author=""):
    created = fmt_msk(ad.get("created_at") or time.time())
    cat = esc(ad["category"]) + (f" · {esc(ad['subcategory'])}" if ad.get("subcategory") else "")
    kind = "аренда" if ad.get("kind") == "rent" else ("покупка" if ad.get("kind") == "buy" else "продажа")
    lines = [
        f"// <b>Новое объявление #{ad['id']} — на проверку</b>",
        "",
        f"<b>{esc(ad['title'])}</b>",
        "",
        f"тип: {kind}",
        f"категория: {cat}",
        f"цена: {esc(price_label(ad['price']))}",
        f"автор: {esc(author or ad_author(ad))} · tg id <code>{ad['user_id']}</code>",
        f"подано: {created}",
    ]
    if ad.get("nick"):
        lines.append(f"ник в игре: {esc(ad['nick'])}")
    if ad.get("game_phone"):
        lines.append(f"номер в игре: {esc(ad['game_phone'])}")
    if ad.get("contact"):
        lines.append(f"контакт: {esc(ad['contact'])}")
    if ad.get("description"):
        lines += ["", "описание:", esc(ad["description"])]
    ci = car_info(ad)
    if ci:
        lines += ["", ci.rstrip()]
    dupes = similar_ads(ad)
    if dupes:
        lines += ["", "⚠️ <b>похожие объявления уже есть на доске:</b>"]
        for d in dupes:
            lines.append(f"• #{d['id']} «{esc(d['title'])}» — {esc(price_label(d['price']))} "
                         f"({'тот же автор' if d['user_id'] == ad['user_id'] else 'другой автор'}, {d['status']})")
        lines.append("Если это дубль — отклоните, иначе одобряйте.")
    return "\n".join(lines)


def reject_text(ad, author=""):
    return (f"// <b>отклонить объявление #{ad['id']}</b>\n\n"
            f"«{esc(ad['title'])}»\n"
            f"{esc(ad['category'])} · {esc(price_label(ad['price']))}\n"
            f"Автор: {esc(author or ad_author(ad))}\n\n"
            "Выбери причину — она уйдёт автору:")


def mod_kb(ad_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Одобрить", callback_data=f"mod:ok:{ad_id}"),
         InlineKeyboardButton(text="Отклонить", callback_data=f"mod:no:{ad_id}")],
    ])


async def send_moderation_card(bot: Bot, ad, author=""):
    """Карточка для модерации: фото + детали + inline-кнопки approve/reject.
    Пробует чаты-приёмники по очереди: если в чат модерации писать нельзя
    (бот не добавлен/нет прав) — карточка уходит в другой настроенный чат,
    кнопки работают в любом из них."""
    stored = json.loads(ad.get("photos") or "[]")
    photos, _missing = ad_photo_files(ad)
    if stored and not photos:
        raise RuntimeError("Фото объявления не найдены на диске")
    caption = f"<b>#{ad['id']} {esc(ad['title'])}</b>\n{esc(ad['category'])} · {esc(price_label(ad['price']))}"
    # MODERATION_CHAT_ID первым — там обычно сидят модераторы; дальше остальные чаты.
    targets = []
    for t in ([mod_chat_id()] if mod_chat_id() else []) + _notify_targets():
        if t and t not in targets:
            targets.append(t)
    if not targets:
        raise RuntimeError("Не задан ни один чат модерации (MODERATION_CHAT_ID/LOG_CHANNEL_ID)")
    last_err = None
    for target in targets:
        ids = []
        try:
            if photos:
                if len(photos) == 1:
                    m = await bot.send_photo(target, photos[0], caption=caption)
                    ids.append(m.message_id)
                else:
                    mg = MediaGroupBuilder(caption=caption)
                    for p in photos:
                        mg.add_photo(media=p)
                    ids.extend(m.message_id for m in await bot.send_media_group(target, mg.build()))
            details = await bot.send_message(target, moderation_text(ad, author), reply_markup=mod_kb(ad["id"]))
            ids.append(details.message_id)
            global _MOD_CHAT_ID
            _MOD_CHAT_ID = details.chat.id
            return ids
        except Exception as e:
            last_err = e
            logging.warning("Карточка модерации не доставлена в %s: %s", target, e)
    raise RuntimeError(f"Ни один чат модерации недоступен: {last_err}")


async def deliver_to_moderation(bot: Bot, ad, author=""):
    ids = await send_moderation_card(bot, ad, author)
    q("UPDATE ads SET moderation_msg_ids=? WHERE id=?", (json.dumps(ids), ad["id"]))
    return ids


def log_moderation(ad_id, actor_id, action, reason="", message_id=0):
    q("INSERT INTO moderation_log (ad_id, actor_id, action, reason, message_id, ts) VALUES (?,?,?,?,?,?)",
      (ad_id, actor_id, action, clean(reason)[:200], int(message_id or 0), int(time.time())))


# ---------- лента сделок + подписки на поиск ----------
_CYR = {"а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
        "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
        "н": "n", "о": "o", "п": "p", "р": "r", "с": "c", "т": "t", "у": "u",
        "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sch",
        "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya"}
_CYR2LAT = {ord(k): v for k, v in _CYR.items()}


def _cyr_lat(s):
    return (s or "").lower().translate(_CYR2LAT)


def _search_hit(qq, ad):
    """Запрос подписки vs объявление: подстрока или все слова по отдельности,
    кириллица транслитерируется ('бмв' найдёт 'BMW')."""
    if not qq or len(qq) < 2:
        return False
    text = " ".join(str(ad.get(k) or "") for k in
                    ("title", "vehicle", "category", "subcategory",
                     "tuning", "stage", "wear", "kind")).lower()
    tl = _cyr_lat(text)
    ql = _cyr_lat(qq)
    if qq in text or ql in tl:
        return True
    toks = [t for t in qq.split() if len(t) >= 2]
    if not toks:
        return False
    tl_toks = set(tl.split())
    text_toks = set(text.split())
    return all(t in text_toks or _cyr_lat(t) in tl_toks or
               any(_cyr_lat(t) in w for w in tl_toks) for t in toks)


def log_activity(kind, ad, actor_id=0):
    """Событие в ленту «кто торгует»: new — лот на доске, sold — отмечен проданным."""
    try:
        q("""INSERT INTO activity (kind, ad_id, actor, title, price, ts)
             VALUES (?,?,?,?,?,?)""",
          (kind, ad["id"], actor_id or ad["user_id"],
           (ad.get("title") or "")[:120], ad.get("price") or "", int(time.time())))
    except Exception:
        logging.exception("activity log failed")


async def notify_search_subs(bot, ad):
    """Новое объявление на доске -> пуш всем, у кого подписка на похожий запрос."""
    try:
        subs = q("SELECT user_id, q FROM search_subs LIMIT 500", fetch="all")
        if not subs:
            return
        hits = []
        for s in subs:
            uid = s["user_id"]
            if uid == ad["user_id"]:
                continue
            qq = (s["q"] or "").strip().lower()
            if _search_hit(qq, ad):
                hits.append((uid, qq))
        if not hits:
            return
        link = f"ad:{ad['id']}"
        txt = f"«{esc(ad['title'])}» — {esc(ad.get('price') or 'цена не указана')}"
        for uid, qq in hits:
            try:
                q("""INSERT INTO notifications (user_id, kind, title, text, link, ts, read)
                     VALUES (?,?,?,?,?,?,0)""",
                  (uid, "search", "Появилось по твоему поиску",
                   f"Запрос «{qq}»: {txt}", link, int(time.time())))
            except Exception:
                pass
            try:
                await bot.send_message(
                    uid, f"{BRAND}\n{DIV}\n\n// <b>нашлось по твоему поиску</b>\n\n"
                         f"«{esc(ad['title'])}» — {esc(ad.get('price') or 'цена не указана')}\n"
                         "Уже на доске — не упусти.")
            except Exception:
                pass
    except Exception:
        logging.exception("search subs notify failed")


async def notify_price_drop(bot, ad_id):
    """Продавец снизил цену -> тем, кто следит за лотом (ad_watches)."""
    try:
        ad = get_ad(ad_id)
        if not ad:
            return
        old = re.sub(r"\D", "", ad.get("prev_price") or "")
        new = re.sub(r"\D", "", ad.get("price") or "")
        q("UPDATE ads SET prev_price='' WHERE id=?", (ad_id,))
        if not old or not new or int(new) >= int(old):
            return
        watchers = q("SELECT user_id FROM ad_watches WHERE ad_id=? AND user_id<>?",
                      (ad_id, ad["user_id"]), "all")
        if not watchers:
            return
        ts = int(time.time())
        title = "Цена снизилась"
        text = f"«{esc(ad['title'])}»: {price_label(old)} → {price_label(new)}"
        link = f"ad:{ad_id}"
        for w in watchers:
            uid = w["user_id"]
            try:
                q("""INSERT INTO notifications (user_id, kind, title, text, link, ts, read)
                     VALUES (?,?,?,?,?,?,0)""",
                  (uid, "watch", title, text, link, ts))
            except Exception:
                pass
            try:
                await bot.send_message(
                    uid, f"{BRAND}\n{DIV}\n\n// <b>цена снизилась</b>\n\n"
                         f"«{esc(ad['title'])}»\n{price_label(old)} → {price_label(new)}\n"
                         "Ты следил за этим лотом — самое время.")
            except Exception:
                pass
    except Exception:
        logging.exception("price drop notify failed")


async def approve_ad(bot: Bot, ad, actor_id):
    ad_id = ad["id"]
    ts = int(time.time())
    if q("UPDATE ads SET status='publishing', moderated_by=?, moderated_at=? WHERE id=? AND status='pending'",
         (actor_id, ts, ad_id), "rows") == 0:
        return False, "Уже обработано другим модератором"
    if CHANNEL_ID:
        try:
            ids = await send_ad(bot, CHANNEL_ID, ad, strict=True)
        except Exception as e:
            q("UPDATE ads SET status='pending', moderated_by=0, moderated_at=0 WHERE id=?", (ad_id,))
            logging.warning("Публикация объявления #%s не удалась: %s: %s", ad_id, type(e).__name__, e)
            return False, channel_problem(e)
    else:
        ids = []   # канала нет — объявление живёт только в приложении
    ttl = max(3600, int(ad.get("expires_at") or 0) - int(ad.get("created_at") or 0)) if ad.get("expires_at") else DEFAULT_AD_TTL
    # Защита от гонки: пока шла публикация, объявление могли снять/удалить —
    # тогда не воскрешаем его и подчищаем уже отправленные сообщения канала.
    if q("UPDATE ads SET status='active', channel_msg_ids=?, moderated_by=?, moderated_at=?, expires_at=? WHERE id=? AND status='publishing'",
         (json.dumps(ids), actor_id, ts, ts + ttl, ad_id), "rows") == 0:
        for mid in ids:
            try:
                await bot.delete_message(CHANNEL_ID, mid)
            except Exception:
                pass
        return False, "Уже обработано"
    award_xp(ad["user_id"], f"ad_approved:{ad_id}", 10, ad["title"])
    award_coins(ad["user_id"], 10, f"coins_ad:{ad_id}")
    log_moderation(ad_id, actor_id, "approve", "", 0)
    who = await actor_name(bot, actor_id)
    await mod_log(bot, log_block("Объявление одобрено и опубликовано",
                                 ("id", f"#{ad_id}"), ("название", f"«{esc(ad['title'])}»"),
                                 ("тип", "покупка" if ad.get("kind") == "buy" else "продажа"),
                                 ("категория", esc(ad["category"]) + (f" · {esc(ad['subcategory'])}" if ad.get("subcategory") else "")),
                                 ("цена", esc(price_label(ad["price"]))),
                                 ("автор", f"{esc(ad_author(ad))} · id {ad['user_id']}"),
                                 ("проверил", f"{esc(who)} · id {actor_id}"),
                                 ("когда", fmt_msk(ts))))
    try:
        await bot.send_message(ad["user_id"],
                               f"{BRAND}\n{DIV}\n\n// <b>объявление на доске</b>\n\n"
                               f"«{esc(ad['title'])}» опубликовано — уже видно в ленте.\n"
                               "Продал — отметь «Продано» в «Моих объявлениях», чтобы снять лот.")
    except Exception:
        pass
    try:
        await notify_seller_followers(bot, ad)
    except Exception:
        logging.exception("Не удалось разослать уведомления подписчикам продавца #%s", ad_id)
    try:
        log_activity("new", ad)
        await notify_search_subs(bot, ad)
    except Exception:
        logging.exception("Не удалось обработать активность/подписки для объявления #%s", ad_id)
    try:
        await notify_price_drop(bot, ad_id)
    except Exception:
        logging.exception("Не удалось разослать уведомления о снижении цены для объявления #%s", ad_id)
    return True, f"#{ad_id} опубликовано"


async def notify_seller_followers(bot, ad):
    """Пуш подписчикам продавца о новом объявлении. Только при включённых уведомлениях и привязке Telegram."""
    seller = q("SELECT display_name, game_nick, tg_link FROM users WHERE user_id=?", (ad["user_id"],), "one")
    if not seller or seller.get("tg_link") == 0:
        return
    who = pubtxt(dec(seller.get("game_nick"))) or pubtxt(seller.get("display_name")) or f"Игрок {ad['user_id']}"
    rows = q("""SELECT fs.user_id FROM fav_sellers fs JOIN users u ON u.user_id=fs.user_id
                WHERE fs.seller_id=? AND fs.user_id<>? AND fs.notify=1 AND COALESCE(u.tg_link,1)=1 LIMIT 200""",
             (ad["user_id"], ad["user_id"]), "all")
    if not rows:
        return
    text = (f"{BRAND}\n{DIV}\n\n// <b>новый лот у продавца</b>\n\n"
            f"{esc(who)} выставил «{esc(ad['title'])}» — {esc(price_label(ad['price']) or 'цена не указана')}.\n"
            "Загляни на доску — вдруг это твоё.")
    for r in rows:
        try:
            await bot.send_message(r["user_id"], text)
        except Exception:
            pass


async def reject_ad(bot: Bot, ad, actor_id, reason):
    ad_id = ad["id"]
    ts = int(time.time())
    if q("UPDATE ads SET status='rejected', moderated_by=?, moderated_at=?, reject_reason=? WHERE id=? AND status='pending'",
         (actor_id, ts, clean(reason)[:200], ad_id), "rows") == 0:
        return False, "Уже обработано другим модератором"
    award_xp(ad["user_id"], f"ad_rejected:{ad_id}", 0, ad["title"])
    log_moderation(ad_id, actor_id, "reject", reason, 0)
    who = await actor_name(bot, actor_id)
    await mod_log(bot, log_block("Объявление отклонено",
                                 ("id", f"#{ad_id}"), ("название", f"«{esc(ad['title'])}»"),
                                 ("тип", "покупка" if ad.get("kind") == "buy" else "продажа"),
                                 ("категория", esc(ad["category"]) + (f" · {esc(ad['subcategory'])}" if ad.get("subcategory") else "")),
                                 ("цена", esc(price_label(ad["price"]))),
                                 ("автор", f"{esc(ad_author(ad))} · id {ad['user_id']}"),
                                 ("причина", esc(reason)),
                                 ("проверил", f"{esc(who)} · id {actor_id}"),
                                 ("когда", fmt_msk(ts))))
    try:
        await bot.send_message(ad["user_id"],
            f"{BRAND}\n{DIV}\n\n// <b>объявление не прошло проверку</b>\n\n"
            f"«{esc(ad['title'])}»\n"
            f"Причина: {esc(reason)}\n\n"
            "Поправь и отправь заново — кнопка «+» внизу приложения.\n"
            "Если модератор ошибся — напиши в поддержку, разберёмся.")
    except Exception:
        pass
    return True, f"#{ad_id} отклонено ({reason})"


async def mark_sold_ad(bot: Bot, ad, actor_id):
    if ad["user_id"] != actor_id:
        return False, "Нет доступа"
    buyer = q("SELECT user_id FROM contact_unlocks WHERE ad_id=? AND user_id<>? ORDER BY ts DESC LIMIT 1",
              (ad["id"], ad["user_id"]), "one")
    buyer_id = buyer["user_id"] if buyer else 0
    now = int(time.time())
    if q("UPDATE ads SET status='sold', buyer_id=?, sold_at=? WHERE id=? AND status='active' AND (expires_at=0 OR expires_at>?) AND NOT EXISTS (SELECT 1 FROM deals WHERE ad_id=ads.id AND status IN ('agreed','handed_over'))",
         (buyer_id, now, ad["id"], now), "rows") == 0:
        return False, "Уже снято"
    await remove_from_channel(bot, ad)
    award_xp(ad["user_id"], f"ad_sold:{ad['id']}", 15, ad["title"])
    if buyer_id:
        award_xp(buyer_id, f"ad_bought:{ad['id']}:{buyer_id}", 5, ad["title"])
    who = await actor_name(bot, actor_id)
    buyer_txt = "—"
    if buyer_id:
        br = q("SELECT display_name FROM users WHERE user_id=?", (buyer_id,), "one")
        buyer_txt = f"{esc(br['display_name'])} · id {buyer_id}" if br and br.get("display_name") else f"id {buyer_id}"
    await mod_log(bot, log_block("Объявление продано",
                                 ("id", f"#{ad['id']}"), ("название", f"«{esc(ad['title'])}»"),
                                 ("тип", "покупка" if ad.get("kind") == "buy" else "продажа"),
                                 ("категория", esc(ad["category"]) + (f" · {esc(ad['subcategory'])}" if ad.get("subcategory") else "")),
                                 ("цена", esc(price_label(ad["price"]))),
                                 ("автор", f"{esc(ad_author(ad))} · id {ad['user_id']}"),
                                 ("купил", buyer_txt),
                                 ("отметил", f"{esc(who)} · id {actor_id}"),
                                 ("когда", fmt_msk())))
    try:
        log_activity("sold", ad, actor_id)
    except Exception:
        pass
    return True, ""


def cleanup_old_sold(days: int = 15) -> int:
    """Удаляет проданные объявления старше N дней вместе с фото с диска.
    Отзывы и журнал модерации остаются — это история репутации, а не файлы."""
    cutoff = int(time.time()) - days * 86400
    rows = q("""SELECT id, photos FROM ads WHERE status='sold'
                 AND COALESCE(NULLIF(sold_at, 0), created_at) < ?""", (cutoff,), "all")
    n = 0
    for r in rows:
        try:
            for p in json.loads(dec(r["photos"]) or "[]"):
                name = str(p).split("/")[-1]
                if not name:
                    continue
                stem = name[:-4] if name.endswith(".jpg") else name
                for f in (stem + ".jpg", stem + "_t.jpg", stem + "_t.jpg.px"):
                    try:
                        os.remove(os.path.join(UPLOADS_DIR, f))
                    except OSError:
                        pass
        except Exception:
            logging.warning("Не удалось удалить фото объявления #%s", r["id"])
        for t in ("favs", "views", "contact_unlocks", "reports"):
            q(f"DELETE FROM {t} WHERE ad_id=?", (r["id"],))
        q("DELETE FROM ads WHERE id=?", (r["id"],))
        n += 1
    # у удалённых объявлений старше срока чистим файлы фото — строки остаются в архиве
    removed = q("""SELECT id, photos FROM ads WHERE status='removed'
                   AND COALESCE(moderated_at, created_at) < ?""", (cutoff,), "all")
    for r in removed:
        try:
            for p in json.loads(dec(r["photos"]) or "[]"):
                name = str(p).split("/")[-1]
                if not name:
                    continue
                stem = name[:-4] if name.endswith(".jpg") else name
                for f in (stem + ".jpg", stem + "_t.jpg", stem + "_t.jpg.px"):
                    try:
                        os.remove(os.path.join(UPLOADS_DIR, f))
                    except OSError:
                        pass
        except Exception:
            logging.warning("Не удалось удалить фото объявления #%s", r["id"])
    if n:
        logging.info("Очистка: удалено проданных объявлений старше %d дн.: %d", days, n)
    return n


async def expire_ads(bot) -> int:
    """Снимает с доски и канала объявления, у которых истёк срок.
    Запись и фото остаются — объявление видно в «Моих объявлениях» как истёкшее."""
    now = int(time.time())
    rows = q("SELECT * FROM ads WHERE status='active' AND expires_at>0 AND expires_at<=?", (now,), "all")
    n = 0
    for r in rows:
        ad = unpack(r)
        try:
            await remove_from_channel(bot, ad)
            await remove_moderation_message(bot, ad)
        except Exception as e:
            logging.warning("Не удалось снять истёкшее объявление #%s: %s", ad["id"], e)
        q("UPDATE ads SET status='expired' WHERE id=? AND status='active'", (ad["id"],))
        n += 1
    if n:
        logging.info("Снято по истечении срока: %d", n)
    return n


# ======================= ПОДБОРКА НЕДЕЛИ =======================
DIGEST_TZ = timezone(timedelta(hours=3))          # МСК, без перехода на летнее время
DIGEST_WEEKDAY = 6                                  # воскресенье
DIGEST_HOUR = 18
DIGEST_COUNT = 5
DIGEST_MIN_ADS = 3                                  # меньше — постить нечего, пропускаем неделю


def _next_digest_delay() -> float:
    """Секунд до ближайшего воскресенья 18:00 МСК."""
    now = datetime.now(DIGEST_TZ)
    days = (DIGEST_WEEKDAY - now.weekday()) % 7
    target = (now + timedelta(days=days)).replace(hour=DIGEST_HOUR, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=7)
    return (target - now).total_seconds()


def pick_digest_ads(n=DIGEST_COUNT):
    """Топ активных объявлений за последние 7 дней по вовлечённости:
    просмотр = 1, сохранение в избранное = 5, открытый контакт = 3."""
    week_ago = int(time.time()) - 7 * 86400
    rows = q("""SELECT ads.*,
                 (SELECT COUNT(*) FROM views v WHERE v.ad_id=ads.id)
               + (SELECT COUNT(*) FROM favs f WHERE f.ad_id=ads.id)*5
               + COALESCE(ads.tears,0)*3 AS score
               FROM ads WHERE status='active' AND created_at>? ORDER BY score DESC, id DESC LIMIT ?""",
            (week_ago, n), "all")
    return [unpack(r) for r in rows]


DIGEST_TTL = 7 * 86400   # посты подборки живут в канале до следующей — потом смывает cleanup


def _digest_table():
    try:
        q("""CREATE TABLE IF NOT EXISTS digest_posts (
               msg_id INTEGER PRIMARY KEY, delete_at INTEGER NOT NULL)""")
    except Exception:
        pass


async def post_weekly_digest(bot) -> int:
    """Шапка + топ-5 объявлений недели в канал. Возвращает число опубликованных."""
    if not CHANNEL_ID:
        return 0
    ads = pick_digest_ads()
    if len(ads) < DIGEST_MIN_ADS:
        logging.info("Подборка недели: активных объявлений %d — пропуск", len(ads))
        log_event(f"Подборка недели пропущена — активных объявлений всего {len(ads)}, нужно минимум {DIGEST_MIN_ADS}.")
        return 0
    head = (f"{BRAND}\n{DIV}\n\n"
            "// <b>подборка недели</b>\n\n"
            "Самые популярные объявления за 7 дней — по просмотрам и сохранениям в избранном.\n"
            "Листай ниже ⬇️")
    try:
        head_msg = await bot.send_message(CHANNEL_ID, head)
    except Exception as e:
        logging.warning("Подборка недели: не отправить шапку: %s", e)
        log_event(f"Подборка недели не опубликована — не удалось отправить шапку в канал: {e}")
        return 0
    sent = 0
    msg_ids = [head_msg.message_id]
    for ad in ads:
        try:
            msg_ids.extend(await send_ad(bot, CHANNEL_ID, ad))
            sent += 1
            await asyncio.sleep(1)   # щадим лимиты при альбоме из 5 постов
        except Exception as e:
            logging.warning("Подборка недели: объявление #%s не ушло: %s", ad.get("id"), e)
    if sent:
        _digest_table()
        delete_at = int(time.time()) + DIGEST_TTL
        for mid in msg_ids:
            try:
                q("INSERT OR REPLACE INTO digest_posts (msg_id, delete_at) VALUES (?,?)", (mid, delete_at))
            except Exception:
                pass
    logging.info("Подборка недели: опубликовано %d из %d", sent, len(ads))
    names = ", ".join(f"#{a.get('id')}" for a in ads[:sent]) or "—"
    log_event(f"Подборка недели в канале: {sent} объявлений ({names}). Посты провисят {DIGEST_TTL // 86400} дн. и снимутся сами.", keep=True)
    return sent


async def cleanup_digest_posts(bot) -> int:
    """Удаляет посты прошлых подборок из канала — они отслужили свой срок."""
    _digest_table()
    rows = q("SELECT msg_id FROM digest_posts WHERE delete_at<=?", (int(time.time()),), "all")
    n = 0
    for r in rows:
        try:
            await bot.delete_message(CHANNEL_ID, r["msg_id"])
            n += 1
        except Exception:
            pass  # пост уже удалён руками или канал недоступен — запись всё равно чистим
        try:
            q("DELETE FROM digest_posts WHERE msg_id=?", (r["msg_id"],))
        except Exception:
            pass
    if n:
        logging.info("Подборка: удалено старых постов из канала: %d", n)
    return n


async def expiry_notify_loop(bot):
    """За ~12 часов до конца срока объявления — напоминание владельцу в колокольчик."""
    await asyncio.sleep(120)
    while True:
        try:
            now = int(time.time())
            rows = q("""SELECT id, user_id, title FROM ads
                        WHERE status='active' AND expires_at>0
                          AND expires_at BETWEEN ? AND ? AND COALESCE(exp_notified,0)=0""",
                     (now + 11 * 3600, now + 13 * 3600), "all")
            for r in rows:
                q("UPDATE ads SET exp_notified=1 WHERE id=?", (r["id"],))
                q("""INSERT INTO notifications (user_id, kind, title, text, link, ts, read)
                     VALUES (?,?,?,?,?,?,0)""",
                  (r["user_id"], "expire", "Объявление скоро снимется",
                   f"«{dec(r['title'])}» истекает примерно через 12 часов — продли срок или отметь «Продано», пока лот не ушёл.",
                   "", now))
        except Exception:
            logging.exception("Напоминания об истечении упали — повтор через час")
        await asyncio.sleep(3600)

async def weekly_digest_loop(bot):
    """Раз в неделю (вс 18:00 МСК) постит подборку в канал."""
    while True:
        await asyncio.sleep(_next_digest_delay())
        try:
            await post_weekly_digest(bot)
        except Exception:
            logging.exception("Подборка недели упала — повторю через неделю")
        await asyncio.sleep(7 * 86400)


# ======================= ЗАЩИТА: ANTI-FLOOD + БАН-ФИЛЬТР =======================
class Guard(BaseMiddleware):
    def __init__(self):
        self.last = {}

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if user is None:
            return await handler(event, data)

        is_cb = isinstance(event, CallbackQuery)
        msg = getattr(event, "message", None)
        chat = event.chat if isinstance(event, Message) else (msg.chat if msg else None)
        uid = user.id

        # Вне лички бот молчит, кроме inline-кнопок модерации в отдельной группе.
        # Доступ проверяется в moderate(): модератор/админ или участник группы.
        if chat is not None and chat.type != "private":
            if (is_cb and msg is not None and chat.type in ("group", "supergroup")
                    and is_moderation_chat(chat) and (event.data or "").startswith("mod:")):
                return await handler(event, data)
            if is_cb:
                try:
                    await event.answer()
                except Exception:
                    pass
            return
        # callback_query без привязанного сообщения — кнопка из старого сообщения
        # (после перезапуска бота или удаления). Редактировать такое нельзя.
        if is_cb and msg is None:
            try:
                await event.answer("Кнопка устарела — открой приложение заново.", show_alert=True)
            except Exception:
                pass
            return
        grant_by_username(user)
        if not user_slot_free(uid):
            # Лимит регистраций: существующие продолжают работать,
            # новичкам — вежливый отказ не чаще раза в час.
            if isinstance(event, Message):
                cap_key = f"cap:{uid}"
                if time.monotonic() - self.last.get(cap_key, 0) > 3600:
                    self.last[cap_key] = time.monotonic()
                    try:
                        await event.answer("«Купи-продай» принимает ограниченное число игроков — "
                                           "лимит уже достигнут. Загляни позже!")
                    except Exception:
                        pass
            elif is_cb:
                try:
                    await event.answer("Лимит пользователей достигнут", show_alert=True)
                except Exception:
                    pass
            return
        touch_user(user)
        is_photo = isinstance(event, Message) and bool(event.photo)
        now = time.monotonic()
        if is_cb:
            cb_key = f"cb:{uid}"
            if now - self.last.get(cb_key, 0) < 0.3:
                try:
                    await event.answer()
                except Exception:
                    pass
                return
            self.last[cb_key] = now
        elif not is_photo:
            if now - self.last.get(uid, 0) < THROTTLE_SEC:
                return
            self.last[uid] = now
        if len(self.last) > 5000:
            self.last.clear()

        if not is_mod(uid) and is_banned(uid):
            if isinstance(event, Message):
                await event.answer("Доступ к доске закрыт.")
            elif is_cb:
                await event.answer("Доступ к доске закрыт.", show_alert=True)
            return
        return await handler(event, data)


router = Router()


# ======================= КЛАВИАТУРЫ / FSM =======================
# ======================= КЛАВИАТУРЫ / FSM =======================

# Интерфейс подачи объявлений — в Mini App (index.html / webapp.py).
# Бот — точка входа: только /start открывает приложение. Других команд для игроков нет.

@router.message(CommandStart())
async def cmd_start(m: Message, command: CommandObject):
    uid = m.from_user.id
    now = time.monotonic()
    if now - _start_last.get(uid, 0) < START_COOLDOWN:
        return
    _start_last[uid] = now
    if len(_start_last) > 5000:
        _start_last.clear()
    # Диплинк «Поделиться»: /start ad_ID — сразу кнопка на конкретное объявление
    args = (command.args or "").strip() if command else ""
    if args.startswith("ad_") and args[3:].isdigit() and WEBAPP_URL:
        try:
            row = q("SELECT id FROM ads WHERE id=?", (int(args[3:]),), "one")
        except Exception:
            row = None
        if row:
            sep = "&" if "?" in WEBAPP_URL else "?"
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Открыть объявление",
                                      web_app=WebAppInfo(url=WEBAPP_URL + sep + "ad=" + args[3:]))]])
            await m.answer(
                f"{BRAND}\n{DIV}\n\n"
                "// <b>объявление с доски</b>\n\n"
                "По ссылке — конкретный лот. Жми кнопку, чтобы посмотреть.",
                reply_markup=kb)
            return
    kb = None
    if WEBAPP_URL:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Открыть доску", web_app=WebAppInfo(url=WEBAPP_URL))]])
    await m.answer(
        f"{BRAND}\n{DIV}\n\n"
        "// <b>доска объявлений</b>\n\n"
        "Продавай и покупай на Radmir RP: вещи, транспорт, услуги. "
        "Каждое объявление проходит проверку — на доске только честные лоты.\n\n"
        + ("Жми кнопку ниже — откроется приложение." if kb else
           "Приложение пока не настроено — загляни позже."),
        reply_markup=kb)


# ======================= МОДЕРАЦИЯ =======================
async def admin_contacts(bot) -> str:
    """@username всех админов для апелляций: env-ники + назначенные, через Telegram/API и объявления."""
    names = {"@" + u for u in ADMIN_USERNAMES}
    for uid in ADMIN_IDS | OWNER_IDS | db_admins():
        uname = ""
        try:
            ch = await bot.get_chat(uid)
            uname = getattr(ch, "username", "") or ""
        except Exception:
            pass
        if not uname:
            r = q("SELECT username FROM ads WHERE user_id=? AND username!='' ORDER BY id DESC LIMIT 1", (uid,), "one")
            uname = dec(r["username"]) if r else ""
        if uname:
            names.add("@" + uname.lstrip("@"))
    return ", ".join(sorted(names)) or "администратору"


async def do_ban(bot: Bot, uid: int, hours: int = 0, reason: str = "", actor_id: int = 0):
    """Бан в боте + удаление его объявлений + бан в канале. Возвращает число удалённых объявлений.
    -1 — отказ: у цели есть staff-роль, банить сотрудников нельзя ниоткуда."""
    if role_name(uid) != "user":
        return -1
    ts = int(time.time())
    until = ts + hours * 3600 if hours else 0
    q("""INSERT INTO users (user_id, banned, ban_until, reason, first_seen, last_seen) VALUES (?,1,?,?,?,?)
         ON CONFLICT(user_id) DO UPDATE SET banned=1, ban_until=excluded.ban_until, reason=excluded.reason""",
      (uid, until, enc(reason), ts, ts))
    ads = [unpack(r) for r in q("SELECT * FROM ads WHERE user_id=? AND status IN ('active','pending','publishing')", (uid,), "all")]
    for ad in ads:
        await remove_from_channel(bot, ad)
        await remove_moderation_message(bot, ad)
        q("UPDATE ads SET status='removed' WHERE id=?", (ad["id"],))
    try:
        await bot.ban_chat_member(CHANNEL_ID, uid, until_date=until or None)
    except Exception:
        logging.warning("Не удалось забанить в канале")
    u = q("SELECT display_name FROM users WHERE user_id=?", (uid,), "one") or {}
    name = u.get("display_name") or f"Игрок {uid}"
    term = "навсегда" if not hours else f"на {hours} ч."
    text = (f"{BRAND}\n{DIV}\n\n"
            "// <b>доступ закрыт</b>\n\n"
            f"Твой аккаунт заблокирован: <b>{term}</b>\n")
    if reason:
        text += f"Причина: {esc(reason)}\n"
    admins = await admin_contacts(bot)
    text += ("\nВсе объявления сняты с доски.\n\n"
             f"Если считаешь, что забанили по ошибке — напиши {admins} "
             "и расскажи, что случилось. Апелляции пересматриваем.")
    try:
        await bot.send_message(uid, text)
    except Exception:
        pass
    actor = await actor_name(bot, actor_id) if actor_id else "—"
    await mod_log(bot, log_block("Пользователь забанен",
                                 ("игрок", f"{esc(name)} · id {uid}"),
                                 ("срок", term),
                                 ("причина", esc(reason) or "—"),
                                 ("снято объявлений", str(len(ads))),
                                 ("кем", f"{esc(actor)} · id {actor_id}" if actor_id else "—"),
                                 ("когда", fmt_msk())))
    return len(ads)


@router.callback_query(F.data.startswith("mod:"))
async def moderate(c: CallbackQuery, bot: Bot):
    if not mod_chat_id() or c.message is None or not is_moderation_chat(c.message.chat):
        await c.answer("Это решается в группе модерации", show_alert=True)
        return
    if not await can_moderate_chat(bot, c.from_user.id, c.message.chat.id):
        await c.answer("Нет доступа. Добавь бота в группу модерации.", show_alert=True)
        return
    parts = c.data.split(":")
    try:
        action, ad_id = parts[1], int(parts[2])
    except (IndexError, ValueError):
        await c.answer("Не понял команду", show_alert=True)
        return
    ad = get_ad(ad_id)
    if not ad:
        await c.answer("Объявление не найдено", show_alert=True)
        return

    if action == "back":
        await c.message.edit_text(moderation_text(ad, ad_author(ad)), reply_markup=mod_kb(ad_id))
        await c.answer()
        return
    if action == "no":
        if ad["status"] != "pending":
            await c.answer("Уже обработано другим модератором", show_alert=True)
            return
        rows = [[InlineKeyboardButton(text=t, callback_data=f"mod:rj:{ad_id}:{k}")] for k, t in REASONS.items()]
        rows.append([InlineKeyboardButton(text="Назад", callback_data=f"mod:back:{ad_id}")])
        await c.message.edit_text(reject_text(ad, ad_author(ad)),
                                  reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        await c.answer()
        return

    if ad["status"] != "pending":
        await c.answer("Уже обработано другим модератором", show_alert=True)
        return

    if action == "ok":
        ok, msg = await approve_ad(bot, ad, c.from_user.id)
        if ok:
            await c.message.edit_text(f"#{ad_id} {msg}\nРешил: {esc(await actor_name(bot, c.from_user.id))} · {fmt_msk()}")
            await c.answer("Опубликовано")
        else:
            await c.answer(msg, show_alert=True)
        return

    if action == "rj":
        reason = REASONS.get(parts[3] if len(parts) > 3 else "", REASONS["other"])
        ok, msg = await reject_ad(bot, ad, c.from_user.id, reason)
        if ok:
            await c.message.edit_text(f"#{ad_id} отклонено: {reason}\nРешил: {esc(await actor_name(bot, c.from_user.id))} · {fmt_msk()}")
            await c.answer("Отклонено")
        else:
            await c.answer(msg, show_alert=True)
        return

    await c.answer("Неизвестная команда", show_alert=True)


@router.callback_query(F.data.startswith("modrev:"))
async def moderate_review(c: CallbackQuery, bot: Bot):
    """Модерация отзывов из группы: modrev:ok:{id} / modrev:no:{id}."""
    if not mod_chat_id() or c.message is None or not is_moderation_chat(c.message.chat):
        await c.answer("Это решается в группе модерации", show_alert=True)
        return
    if not await can_moderate_chat(bot, c.from_user.id, c.message.chat.id):
        await c.answer("Нет доступа. Добавь бота в группу модерации.", show_alert=True)
        return
    parts = c.data.split(":")
    try:
        action, rid = parts[1], int(parts[2])
    except (IndexError, ValueError):
        await c.answer("Не понял команду", show_alert=True)
        return
    rev = q("SELECT * FROM reviews WHERE id=?", (rid,), "one")
    if not rev:
        await c.answer("Отзыв не найден", show_alert=True)
        return
    if rev["status"] != "pending":
        await c.answer("Уже обработано другим модератором", show_alert=True)
        return
    ad = get_ad(rev["ad_id"])
    title = ad["title"] if ad else "объявление"
    who = esc(await actor_name(bot, c.from_user.id))
    if action == "ok":
        q("UPDATE reviews SET status='active' WHERE id=? AND status='pending'", (rid,))
        award_xp(rev["seller_id"], f"review_seller:{rid}", 5, title)
        award_xp(rev["user_id"], f"review_given:{rid}", 2, title)
        note = (f"{BRAND}\n{DIV}\n\n// <b>новый отзыв</b>\n\n"
                f"По объявлению #{rev['ad_id']} — оценка {rev['rating']} из 5")
        rt = dec(rev["text"] or "")
        tips = dec(rev["tips"] or "")
        if rt:
            note += "\n«" + esc(rt) + "»"
        if tips:
            note += "\n\nСовет покупателям: " + esc(tips)
        try:
            await bot.send_message(rev["seller_id"], note)
        except Exception:
            pass
        await c.message.edit_text(f"Отзыв #{rid} одобрен и опубликован.\nРешил: {who} · {fmt_msk()}")
        log_moderation(rev["ad_id"], c.from_user.id, "review_ok", "", 0)
        await c.answer("Опубликован")
        return
    if action == "no":
        q("DELETE FROM reviews WHERE id=? AND status='pending'", (rid,))
        try:
            await bot.send_message(rev["user_id"],
                                   f"{BRAND}\n{DIV}\n\n// <b>отзыв отклонён</b>\n\n"
                                   f"Твой отзыв к объявлению #{rev['ad_id']} не прошёл проверку и не опубликован.")
        except Exception:
            pass
        await c.message.edit_text(f"Отзыв #{rid} отклонён.\nРешил: {who} · {fmt_msk()}")
        log_moderation(rev["ad_id"], c.from_user.id, "review_no", "", 0)
        await c.answer("Отклонён")
        return
    await c.answer("Неизвестная команда", show_alert=True)


@router.errors()
async def on_error(event: ErrorEvent):
    # в лог только тип ошибки, без текста сообщений пользователей
    logging.error("Ошибка обработчика: %s", type(event.exception).__name__)
    return True


async def recover_moderation(bot: Bot):
    """После рестарта: дозавершает публикацию и досылает карточки, потерянные при сбое."""
    for r in q("SELECT * FROM ads WHERE status='publishing'", fetch="all"):
        ad = unpack(r)
        try:
            ids = await send_ad(bot, CHANNEL_ID, ad, strict=True)
        except Exception as e:
            logging.warning("Не удалось завершить публикацию #%s: %s", ad["id"], e)
            q("UPDATE ads SET status='pending', moderated_by=0, moderated_at=0 WHERE id=?", (ad["id"],))
            continue
        q("UPDATE ads SET status='active', channel_msg_ids=?, moderated_at=? WHERE id=?",
          (json.dumps(ids), int(time.time()), ad["id"]))
        award_xp(ad["user_id"], f"ad_approved:{ad['id']}", 10, ad["title"])
        award_coins(ad["user_id"], 10, f"coins_ad:{ad['id']}")
        log_moderation(ad["id"], ad.get("moderated_by") or 0, "approve_recovered", "", 0)
    if not mod_chat_id():
        return
    rows = q("""SELECT * FROM ads WHERE status='pending'
                AND (moderation_msg_ids IS NULL OR moderation_msg_ids IN ('','[]'))
                ORDER BY id DESC LIMIT 20""", fetch="all")
    for r in rows:
        ad = unpack(r)
        who = f"@{ad['username']}" if ad.get("username") else "без @username"
        try:
            await deliver_to_moderation(bot, ad, who)
        except Exception as e:
            logging.warning("Не удалось дослать карточку #%s в модерацию: %s", ad["id"], e)


def _git(*args) -> str:
    """git-команда в папке проекта. Пустая строка при любой ошибке (нет .git и т.п.)."""
    try:
        return subprocess.check_output(["git", *args], cwd=HERE, stderr=subprocess.DEVNULL,
                                       timeout=5).decode("utf-8", "replace").strip()
    except Exception:
        return ""


async def deploy_changelog(bot):
    """После деплоя пишет в журнал новые строки из changelog.txt.
    Формат строки: «+/-/*// текст» — категория патчноута. Работает без git.
    Отправленные строки помечаются в meta.changelog_seen ТОЛЬКО после успешной
    доставки — иначе при падении/перезапуске до отправки записи терялись навсегда."""
    try:
        with open(os.path.join(HERE, "changelog.txt"), encoding="utf-8") as f:
            lines = [l.strip() for l in f
                     if l.strip() and not l.lstrip().startswith("#")]
    except OSError:
        return
    row = q("SELECT value FROM meta WHERE key='changelog_seen'", fetch="one")
    if not row:
        # Первый запуск новой схемы: не помечаем ВСЁ прочитанным — иначе
        # накопившиеся обновления потеряются. Помечаем все строки, кроме
        # последних 15 (файл пополняется в конец), и отдаём их обычным путём.
        seen = {hashlib.sha1(l.encode()).hexdigest() for l in lines[:-15]}
        q("INSERT INTO meta (key, value) VALUES ('changelog_seen', ?) "
          "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(sorted(seen)),))
        row = q("SELECT value FROM meta WHERE key='changelog_seen'", fetch="one")
    try:
        seen = set(json.loads(row["value"]))
    except (ValueError, TypeError):
        seen = set()
    new = [l for l in lines if hashlib.sha1(l.encode()).hexdigest() not in seen]
    if not new:
        return
    groups = {"+": [], "*": [], "-": [], "/": []}
    for l in new[:30]:
        cat = l[0] if l[:1] in "+*/-" else "*"
        text = (l[1:].strip() if l[:1] in "+*/-" else l)[:110]
        if text:
            groups[cat].append(text)
    head = _git("rev-parse", "HEAD")[:7]
    out = ["<b>Здравствуйте, игроки «Купи-продай»!</b>",
           f"Представляем новое обновление <b>{head or 'latest'}</b> · {fmt_msk()}", ""]
    for mark, title in (("+", "Добавлено"), ("*", "Улучшено"), ("-", "Удалено"), ("/", "Исправлено")):
        if not groups[mark]:
            continue
        out.append(f"<b>[{mark}] {title}</b>")
        out += [f"    • {esc(m)}" for m in groups[mark][:10]]
        out.append("")
    out += ["Приятной игры на Radmir RP!"]
    ly = _lyric()
    if ly:
        out += ["", f"<i>«{ly}»</i>"]
    text = f"{BRAND}\n{DIV}\n\n" + "\n".join(out)
    # Доставка — через общую очередь уведомлений: сообщение уйдёт во ВСЕ
    # чаты-приёмники (канал журнала + чат модерации) с ретраями при сбое.
    # В личку админам журнал не дублируется — только если совсем нет чатов.
    if not log_notice(text) and not _notify_targets():
        logging.error("Журнал обновлений не доставлен: нет чатов-приёмников")
        return
    seen.update(hashlib.sha1(l.encode()).hexdigest() for l in lines)
    seen = set(list(seen)[-2000:]) if len(seen) > 2000 else seen
    q("INSERT INTO meta (key, value) VALUES ('changelog_seen', ?) "
      "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(sorted(seen)),))


# ======================= БЭКАП НА GITHUB =======================
# Автономный бэкап: раз в BACKUP_EVERY секунд бот сам упаковывает
# data.db + secret.key + uploads в zip и коммитит в приватный репозиторий
# через Git Data API. Для переезда на другой хост достаточно скачать архив.
#
# Настройка: GITHUB_TOKEN — fine-grained PAT с правом Contents: Read and write
# на ОТДЕЛЬНЫЙ приватный репозиторий (не на репозиторий кода!),
# GITHUB_REPO — "owner/name" этого репозитория.
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
GITHUB_REPO = os.getenv("GITHUB_REPO", "").strip()
BACKUP_BRANCH = os.getenv("BACKUP_BRANCH", "main")
BACKUP_DIR = os.getenv("BACKUP_DIR", "backups").strip("/") or "backups"
BACKUP_EVERY = max(3600, int(os.getenv("BACKUP_EVERY", "86400")))   # раз в сутки
BACKUP_KEEP = int(os.getenv("BACKUP_KEEP", "14"))                # хранить 14 архивов
GH_MAX = 95 * 1024 * 1024                                        # лимит blob ~100 МБ


def _backup_zip():
    """Консистентный снапшот: база через sqlite backup API + ключ + все фото."""
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        src = sqlite3.connect(DB_PATH, timeout=10)
        dst = sqlite3.connect(tmp)
        src.backup(dst)
        dst.close()
        src.close()
        buf, n_ph = io.BytesIO(), 0
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(tmp, "data.db")
            key_path = os.getenv("KEY_PATH") or os.path.join(DATA_DIR, "secret.key")
            if os.path.exists(key_path):
                z.write(key_path, "secret.key")
            if os.path.isdir(UPLOADS_DIR):
                for f in os.listdir(UPLOADS_DIR):
                    p = os.path.join(UPLOADS_DIR, f)
                    if os.path.isfile(p):
                        z.write(p, "uploads/" + f)
                        n_ph += 1
        return buf.getvalue(), n_ph
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


async def _gh(s, method, path, **kw):
    """Запрос к GitHub REST API. Возвращает json или бросает RuntimeError."""
    url = f"https://api.github.com/repos/{GITHUB_REPO}{path}"
    headers = {"Authorization": f"Bearer {GITHUB_TOKEN}",
               "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "kupiproday-bot"}
    async with s.request(method, url, headers=headers, **kw) as r:
        data = await r.json(content_type=None)
        if r.status >= 400:
            raise RuntimeError(f"GitHub {method} {path}: {r.status} {str(data)[:200]}")
        return data


async def _gh_push_backup(data: bytes, n_ph: int):
    """Один коммит с zip-архивом через Git Data API (blob→tree→commit→ref)."""
    import aiohttp
    fname = f"{BACKUP_DIR}/backup-{time.strftime('%Y-%m-%d_%H-%M')}.zip"
    async with aiohttp.ClientSession() as s:
        head = await _gh(s, "GET", f"/git/ref/heads/{BACKUP_BRANCH}")
        head_sha = head["object"]["sha"]
        commit = await _gh(s, "GET", f"/git/commits/{head_sha}")
        blob = await _gh(s, "POST", "/git/blobs", json={
            "content": base64.b64encode(data).decode(), "encoding": "base64"})
        tree = await _gh(s, "POST", "/git/trees", json={
            "base_tree": commit["tree"]["sha"],
            "tree": [{"path": fname, "mode": "100644", "type": "blob", "sha": blob["sha"]}]})
        new_commit = await _gh(s, "POST", "/git/commits", json={
            "message": f"backup {time.strftime('%Y-%m-%d %H:%M')} ({n_ph} фото)",
            "tree": tree["sha"], "parents": [head_sha]})
        await _gh(s, "PATCH", f"/git/refs/heads/{BACKUP_BRANCH}",
                  json={"sha": new_commit["sha"], "force": False})
        await _gh_prune(s)


async def _gh_prune(s):
    """Удаляет старые архивы — оставляет последние BACKUP_KEEP штук."""
    try:
        items = await _gh(s, "GET", f"/contents/{BACKUP_DIR}?ref={BACKUP_BRANCH}")
        if not isinstance(items, list):
            return
        files = {it["name"]: it["sha"] for it in items
                 if it.get("type") == "file" and it["name"].endswith(".zip")}
        zips = sorted(files, reverse=True)          # имена с датой — лексикографически = по времени
        for name in zips[BACKUP_KEEP:]:
            await _gh(s, "DELETE", f"/contents/{BACKUP_DIR}/{name}", json={
                "message": f"remove old backup {name}", "sha": files[name],
                "branch": BACKUP_BRANCH})
    except Exception:
        logging.warning("Не удалось почистить старые бэкапы", exc_info=True)


async def github_backup():
    data, n_ph = await asyncio.to_thread(_backup_zip)
    if len(data) > GH_MAX:
        raise RuntimeError(f"Архив {len(data) // 1048576} МБ больше лимита GitHub (~100 МБ) — бэкап пропущен")
    await _gh_push_backup(data, n_ph)
    logging.info("Бэкап на GitHub загружен: %s/%s (%s, %d фото)",
                 GITHUB_REPO, BACKUP_DIR, time.strftime("%Y-%m-%d %H:%M"), n_ph)


async def backup_loop():
    """Фоновая задача: первый бэкап через 2 мин после старта, дальше по расписанию."""
    await asyncio.sleep(120)
    while True:
        try:
            await github_backup()
        except Exception:
            logging.exception("GitHub-бэкап не удался — повторю позже")
        await asyncio.sleep(BACKUP_EVERY)


async def menu_button_loop(bot):
    """Самовосстановление кнопки меню «Доска»: перепроверяет и ставит её заново
    каждые полчаса — если Telegram или админка когда-нибудь сбросят кнопку,
    она вернётся сама без перезапуска бота."""
    while True:
        await asyncio.sleep(1800)
        if not WEBAPP_URL:
            continue
        try:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
                text="Доска", web_app=WebAppInfo(url=WEBAPP_URL)))
        except Exception as e:
            logging.warning("Не удалось обновить кнопку меню: %s", e)


# ======================= ЗАПУСК =======================
async def main():
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN")
    init_db()
    if not OWNER_IDS and not ADMIN_IDS and not ADMIN_USERNAMES:
        logging.warning("OWNER_ID и ADMIN_IDS пусты: некому управлять ботом!")
    if not CHANNEL_ID:
        logging.info("CHANNEL_ID пуст: канал не используется, публикация только в приложении")
    if not mod_chat_id():
        logging.warning("Чат модерации не настроен: отправь /modchat внутри админ-группы "
                        "или задай MODERATION_CHAT_ID в env")
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    asyncio.create_task(_log_worker(bot))
    asyncio.create_task(_check_notify_targets(bot))
    asyncio.create_task(weekly_digest_loop(bot))
    asyncio.create_task(expiry_notify_loop(bot))
    try:
        await deploy_changelog(bot)
    except Exception:
        logging.exception("Журнал обновлений не отправлен — продолжаем")
    log_notice(f"✅ <b>Купи-продай снова работает</b>\n{DIV}\nБот онлайн · {esc(SERVER_NAME)} · {fmt_msk()}")
    dp = Dispatcher(storage=MemoryStorage())
    guard = Guard()
    dp.message.outer_middleware(guard)
    dp.callback_query.outer_middleware(guard)
    dp.include_router(router)
    web_ok = False
    import webapp
    try:
        await webapp.start(sys.modules[__name__], bot, PORT)
        web_ok = True
    except Exception:
        logging.exception("Mini App не запустился, бот продолжит работу без него")
    if not WEBAPP_URL:
        logging.warning("WEBAPP_URL не задан: сервер слушает порт %s, но в Telegram кнопка «Открыть доску» не появится. "
                        "Нужен публичный HTTPS-адрес (см. README).", PORT)
    elif web_ok:
        try:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Доска", web_app=WebAppInfo(url=WEBAPP_URL)))
            asyncio.create_task(menu_button_loop(bot))
        except Exception:
            logging.warning("Не удалось поставить кнопку меню")
    # Стартовые проверки не должны ронять бота: сеть/Telegram могут лежать —
    # тогда просто работаем без них, polling поднимется всё равно.
    for startup_fn in (check_channel, check_moderation, recover_moderation):
        try:
            await startup_fn(bot)
        except Exception:
            logging.exception("Стартовая проверка %s не прошла — продолжаем без неё", startup_fn.__name__)
    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="Открыть доску объявлений"),
        ])
    except Exception:
        logging.warning("Не удалось обновить меню команд")
    try:
        await bot.delete_webhook(drop_pending_updates=True)
    except Exception:
        logging.exception("delete_webhook не прошёл — пробуем polling как есть")
    loop = asyncio.get_running_loop()
    poll_task = asyncio.create_task(dp.start_polling(bot, allowed_updates=["message", "callback_query"]))
    if GITHUB_TOKEN and GITHUB_REPO:
        asyncio.create_task(backup_loop())
        logging.info("GitHub-бэкап включён: %s → %s (каждые %d ч.)", GITHUB_REPO, BACKUP_DIR, BACKUP_EVERY // 3600)
    else:
        logging.info("GitHub-бэкап выключен: задай GITHUB_TOKEN и GITHUB_REPO (приватный репозиторий)")

    def _stop(*_):
        poll_task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _stop)
        except Exception:
            pass
    try:
        await poll_task
    except asyncio.CancelledError:
        pass
    log_notice(f"🔄 <b>Купи-продай обновляется</b>\n{DIV}\nБот выключен на обновление — ожидайте, скоро вернусь · {fmt_msk()}")
    await asyncio.sleep(2)   # даём журналу уйти в админ-чат до выхода
    try:
        await bot.session.close()
    except Exception:
        pass


@router.message(Command("modchat"))
async def cmd_modchat(m: Message):
    """Назначает текущую группу чатом модерации: сюда падают журнал,
    уведомления и карточки объявлений. Сохраняется в БД — работает
    даже если env-переменная MODERATION_CHAT_ID не задана или неверна."""
    if not is_mod(m.from_user.id):
        await m.answer("Команда только для модераторов.")
        return
    if m.chat.type in ("group", "supergroup"):
        global _MOD_CHAT_ID
        _MOD_CHAT_ID = m.chat.id
        q("INSERT INTO meta (key, value) VALUES ('mod_chat_id', ?) "
          "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(m.chat.id),))
        await m.answer(f"Чат модерации установлен: <b>{esc(m.chat.title or str(m.chat.id))}</b>\n"
                       "Сюда будут приходить журнал, уведомления и карточки объявлений.")
    else:
        cur = mod_chat_id()
        await m.answer(f"Сейчас чат модерации: <code>{cur}</code>\n\n"
                       "Чтобы сменить — добавь бота в нужную группу и отправь там /modchat.")


@router.message(Command("testlog"))
async def cmd_testlog(m: Message, bot: Bot):
    """Тест доставки уведомлений: шлёт тестовое сообщение во все чаты-приёмники
    и отчитывается, куда дошло, а куда нет."""
    if not is_mod(m.from_user.id):
        await m.answer("Команда только для модераторов.")
        return
    targets = _notify_targets()
    if not targets:
        await m.answer("Чаты-приёмники не настроены. Отправь /modchat в группе модерации.")
        return
    ok, fail = [], []
    for t in targets:
        try:
            msg = await bot.send_message(
                t, f"// <b>тест уведомлений</b>\n{DIV}\nСистема логов работает · {fmt_msk()}")
            ok.append(f"<code>{t}</code>")
            asyncio.create_task(_log_delete_later(bot, t, msg.message_id, delay=20))
        except Exception as e:
            fail.append(f"<code>{t}</code>: {type(e).__name__}")
    rep = "Доставлено: " + (", ".join(ok) if ok else "—")
    if fail:
        rep += "\nНе дошло: " + ", ".join(fail) + "\n(бот не в чате или нет прав писать)"
    await m.answer(rep)


@router.message(Command("addyric"))
async def cmd_addlyric(m: Message):
    """Добавляет строку в lyrics.txt — она будет попадаться в «открытках» к логам.
    Использование: /addyric текст строки. Только для модераторов."""
    if not is_mod(m.from_user.id):
        await m.answer("Команда только для модераторов.")
        return
    text = (m.text or "").split(None, 1)
    line = clean(text[1])[:200] if len(text) > 1 else ""
    if len(line) < 2:
        await m.answer("Использование: <code>/addyric строка песни</code>")
        return
    global _LYRICS
    try:
        with open(LYRICS_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        _LYRICS = None  # перечитать файл при следующем логе
        await m.answer(f"Строка добавлена в ротацию:\n<i>«{esc(line)}»</i>")
    except OSError as e:
        await m.answer(f"Не удалось записать: {e}")


@router.message(Command("backup"))
async def cmd_backup(m: Message):
    """Принудительный бэкап базы+фото на GitHub — только для владельца."""
    if not is_owner(m.from_user.id):
        return
    if not (GITHUB_TOKEN and GITHUB_REPO):
        await m.answer("Бэкап не настроен: в Railway не заданы GITHUB_TOKEN и GITHUB_REPO.")
        return
    await m.answer("Собираю бэкап (база + фото)…")
    try:
        await github_backup()
        await m.answer(f"Бэкап загружен на GitHub: {GITHUB_REPO}/{BACKUP_DIR}/")
    except Exception as e:
        logging.exception("Ручной бэкап не удался")
        await m.answer(f"Бэкап не удался: {e}")


async def _run_guarded():
    """Супервизор: если main() падает с ошибкой — пишет «бот лёг» в журнал
    и перезапускает всё с backoff. Штатная остановка по сигналу завершает процесс."""
    attempt = 0
    while True:
        started = time.monotonic()
        try:
            await main()
            return
        except (asyncio.CancelledError, SystemExit, KeyboardInterrupt):
            raise
        except Exception as e:
            uptime = time.monotonic() - started
            attempt = 1 if uptime > 120 else attempt + 1
            delay = min(60, 5 * attempt)
            logging.exception("Бот упал (попытка %s, uptime %.0f c) — перезапуск через %s c", attempt, uptime, delay)
            try:
                alert_bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
                try:
                    _t = _notify_targets()
                    target = _t[0] if _t else None
                    if target:
                        await alert_bot.send_message(
                            target,
                            f"{BRAND}\n{DIV}\n\n// <b>бот лёг</b>\n\n"
                            f"Ошибка: <code>{esc(type(e).__name__)}: {esc(str(e)[:200])}</code>\n"
                            f"Перезапуск через {delay} с · {fmt_msk()}")
                finally:
                    await alert_bot.session.close()
            except Exception:
                pass
            await asyncio.sleep(delay)


if __name__ == "__main__":
    asyncio.run(_run_guarded())
