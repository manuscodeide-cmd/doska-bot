import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import queue
import re
import sqlite3
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ErrorEvent,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    MenuButtonWebApp,
    Message,
    ReplyKeyboardMarkup,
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
ADMIN_USERNAMES = {x.strip().lstrip("@").lower() for x in (os.getenv("ADMIN_USERNAMES") or "ewu1x").split(",") if x.strip()}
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


CHANNEL_ID = _channel_id(os.getenv("CHANNEL_ID", ""))
# По умолчанию — группа проверки объявлений. Переопределяется MODERATION_CHAT_ID.
MODERATION_CHAT_ID = _channel_id(os.getenv("MODERATION_CHAT_ID", "@Ad_Kupi_Prodai"))
# Канал центрального лога: все важные события. Если не задан — дублируем в чат модерации.
LOG_CHANNEL_ID = _channel_id(os.getenv("LOG_CHANNEL_ID", ""))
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
SERVER_NAME = os.getenv("SERVER_NAME", "Radmir RP, сервер 14")
BRAND = f"// <b>Купи-продай</b> · {html.escape(SERVER_NAME)}"
DIV = "━━━━━━━━━━━━━━━"
_pub = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
WEBAPP_URL = (os.getenv("WEBAPP_URL") or os.getenv("RENDER_EXTERNAL_URL") or (f"https://{_pub}" if _pub else "")).strip()   # публичный HTTPS-адрес Render
PORT = int(os.getenv("PORT", "8080"))

# Быстрые категории под Radmir RP; пользователь может написать свою — продавать можно что угодно
CATEGORIES = ["Транспорт", "Недвижимость", "Бизнесы", "Номера", "Аксессуары", "Скины", "Прочее"]
MAX_CATEGORY = 40

# Подкатегории-фильтры для каждой основной категории. Пустой список = свободный текст.
CAT_SUBS = {
    "Транспорт": ["Эконом", "Средний", "Премиум", "Грузовой", "Водный", "Воздушный",
                  "Мото-Вело", "Автодом", "Редкие", "Эксклюзив"],
    "Недвижимость": ["Дома", "Квартиры", "Гаражи", "Огороды"],
    "Бизнесы": [],
    "Номера": ["Беларусь", "Россия", "Украина", "Казахстан", "Кастомные"],
    "Аксессуары": ["Шапки и головные уборы", "Маски и очки",
                   "Сумки и рюкзаки", "Часы и украшения", "Автомобильные"],
    "Скины": ["Обычные", "Редкие", "Эксклюзивные"],
    "Прочее": ["Кейсы", "Инструменты", "Для крафта", "Другое"],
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
MAX_PENDING = 3      # одновременно на проверке
MAX_PER_DAY = 5      # новых объявлений за 24 часа
THROTTLE_SEC = 0.5   # антифлуд: минимум между действиями
START_COOLDOWN = 8.0     # сек между повторными /start (защита от спама кнопки старт)
AD_COOLDOWN = 4.0        # сек между созданиями объявлений (защита от спама подачи)
_start_last = {}         # uid -> monotonic time последнего /start
_ad_last = {}            # uid -> monotonic time последнего созданного объявления

# Сколько висит объявление в ленте — продавец выбирает при подаче
AD_DURATIONS = [("1 час", 3600), ("6 часов", 21600), ("1 день", 86400), ("3 дня", 259200),
                ("7 дней", 604800), ("14 дней", 1209600), ("30 дней", 2592000)]
AD_TTL = {sec for _, sec in AD_DURATIONS}
DEFAULT_AD_TTL = 7 * 86400

# Привилегии профиля: выдаются админом, видны в объявлении и профиле
PRIVILEGES = {"youtuber": "ютубер", "streamer": "стример"}
PRIV_ALIASES = {"ютубер": "youtuber", "youtuber": "youtuber", "стример": "streamer",
                "streamer": "streamer", "нет": "", "none": "", "-": "", "": ""}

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
    "admin": "Админ всегда прав",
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


# ======================= БАЗА ДАННЫХ =======================
def q(sql, args=(), fetch=None):
    """Только параметризованные запросы. fetch: one / all / rows / None(lastrowid)."""
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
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
    finally:
        conn.close()


def init_db():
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
        vehicle TEXT DEFAULT ''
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
    q("CREATE TABLE IF NOT EXISTS supporters (user_id INTEGER PRIMARY KEY)")
    q("CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY, added_by INTEGER, ts INTEGER)")
    q("CREATE TABLE IF NOT EXISTS creators (user_id INTEGER PRIMARY KEY, added_by INTEGER, ts INTEGER)")
    q("CREATE TABLE IF NOT EXISTS devs (user_id INTEGER PRIMARY KEY, added_by INTEGER, ts INTEGER)")
    q("CREATE TABLE IF NOT EXISTS admin_pending (username_h TEXT PRIMARY KEY)")
    q("""CREATE TABLE IF NOT EXISTS pending_grants (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username_h TEXT, kind TEXT, value TEXT DEFAULT '',
        added_by INTEGER DEFAULT 0, ts INTEGER DEFAULT 0)""")
    q("CREATE TABLE IF NOT EXISTS owner_bind (username TEXT PRIMARY KEY, user_id INTEGER NOT NULL)")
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
        UNIQUE (ad_id, user_id)
    )""")
    q("CREATE INDEX IF NOT EXISTS idx_reviews_seller ON reviews(seller_id)")
    q("CREATE TABLE IF NOT EXISTS favs (user_id INTEGER, ad_id INTEGER, PRIMARY KEY (user_id, ad_id))")
    q("""CREATE TABLE IF NOT EXISTS fav_sellers (
        user_id INTEGER NOT NULL, seller_id INTEGER NOT NULL,
        notify INTEGER DEFAULT 1, ts INTEGER NOT NULL,
        PRIMARY KEY (user_id, seller_id)
    )""")
    q("CREATE TABLE IF NOT EXISTS views (user_id INTEGER, ad_id INTEGER, PRIMARY KEY (user_id, ad_id))")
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
                "vip_until INTEGER DEFAULT 0", "tears INTEGER DEFAULT 0",
                "moderation_msg_ids TEXT DEFAULT '[]'", "moderated_at INTEGER DEFAULT 0",
                "reject_reason TEXT DEFAULT ''", "buyer_id INTEGER DEFAULT 0", "expires_at INTEGER DEFAULT 0",
                "sold_at INTEGER DEFAULT 0"):
        try:
            q(f"ALTER TABLE ads ADD COLUMN {col}")
        except Exception:
            pass
    for col in ("display_name TEXT DEFAULT ''", "bio TEXT DEFAULT ''", "avatar_url TEXT DEFAULT ''",
                "xp INTEGER DEFAULT 0", "level INTEGER DEFAULT 1", "name_custom INTEGER DEFAULT 0",
                "last_active INTEGER DEFAULT 0", "privilege TEXT DEFAULT ''", "last_promote INTEGER DEFAULT 0",
                "game_nick TEXT DEFAULT ''", "game_id TEXT DEFAULT ''", "tg_link INTEGER DEFAULT 1"):
        try:
            q(f"ALTER TABLE users ADD COLUMN {col}")
        except Exception:
            pass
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


def unpack(r):
    if r is None:
        return None
    r = dict(r)
    for f in ENC_FIELDS:
        r[f] = dec(r.get(f))
    return r


def get_ad(ad_id):
    return unpack(q("SELECT * FROM ads WHERE id=?", (ad_id,), "one"))


# ======================= РОЛИ И БАНЫ =======================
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
    """Единая строка роли для API и интерфейса."""
    if is_owner(uid):
        return "owner"
    if is_creator(uid):
        return "creator"
    if is_admin(uid):
        return "admin"
    if is_dev(uid):
        return "dev"
    if is_mod(uid):
        return "mod"
    if is_support(uid):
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
        log_event(f"// <b>права</b>\n\nadmin {'+' if on else '-'} id {uid} · кем: id {by}")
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
            q("INSERT OR IGNORE INTO admin_pending (username_h) VALUES (?)", (uhash(name),))
        log_event(f"// <b>права</b>\n\nadmin {'+' if on else '-'} @{name} · кем: id {by}")
        return "ok"
    q("DELETE FROM admin_pending WHERE username_h=?", (uhash(name),))
    if row:
        q("DELETE FROM admins WHERE user_id=?", (row["user_id"],))
    log_event(f"// <b>права</b>\n\nadmin {'+' if on else '-'} @{name} · кем: id {by}")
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
        q("DELETE FROM pending_grants WHERE id=?", (r["id"],))


def db_mods():
    return {r["user_id"] for r in q("SELECT user_id FROM mods", fetch="all")}


def is_mod(uid) -> bool:
    return (is_admin(uid) or uid in ENV_MOD_IDS or is_dev(uid)
            or q("SELECT 1 FROM mods WHERE user_id=?", (uid,), "one") is not None)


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
    r = q("SELECT banned, ban_until FROM users WHERE user_id=?", (uid,), "one")
    if not r or not r["banned"]:
        return False
    if r["ban_until"] and r["ban_until"] < time.time():
        q("UPDATE users SET banned=0, ban_until=0 WHERE user_id=?", (uid,))
        return False
    return True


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
NICK_RE = re.compile(r"^[A-Za-z]{2,10}[_ ][A-Za-z]{2,10}$")   # Name_Surname, только латиница, до 20 букв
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


def has_junk(s: str) -> bool:
    """Мусор в тексте: длинные повторы символов или больше четверти эмодзи/значков."""
    s = clean(s)
    if not s:
        return False
    if JUNK_RUN_RE.search(s):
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


# ---------- Центральный журнал: очередь + worker с повторами ----------
_log_q = queue.Queue(maxsize=1000)


def log_event(text: str):
    """Ставит событие в очередь журнала. Безопасно вызывать из любого места,
    включая синхронный код. При переполнении — пишем в stderr, работу не ломаем."""
    try:
        _log_q.put_nowait(f"// <b>лог</b> · {fmt_msk()}\n{DIV}\n\n{text}")
    except queue.Full:
        logging.error("Очередь логов переполнена, событие потеряно: %s", text[:120])


async def _log_worker(bot):
    """Доставляет журнал в LOG_CHANNEL_ID (или в чат модерации, если канал не задан).
    До 3 попыток с backoff; ошибка доставки не влияет на пользовательские операции."""
    target = LOG_CHANNEL_ID or MODERATION_CHAT_ID
    if not target:
        return
    while True:
        text = await asyncio.to_thread(_log_q.get)
        for attempt in range(3):
            try:
                await bot.send_message(target, text)
                break
            except Exception as e:
                if attempt == 2:
                    logging.error("Журнал не доставлен после 3 попыток: %s | %s", e, text[:120])
                await asyncio.sleep(2 ** attempt)


async def mod_log(bot, text: str):
    """Строка в журнал модерации. Идёт через общую очередь — доставку гарантирует worker."""
    if LOG_CHANNEL_ID or MODERATION_CHAT_ID:
        log_event(text)


def _uget(user, name, default=""):
    if isinstance(user, dict):
        return user.get(name, default) or default
    return getattr(user, name, default) or default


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
    is_new = not q("SELECT 1 FROM users WHERE user_id=?", (uid,), "one")
    q("""INSERT INTO users (user_id, username_h, display_name, avatar_url, first_seen, last_seen, last_active)
         VALUES (?,?,?,?,?,?,?)
         ON CONFLICT(user_id) DO UPDATE SET
           username_h=excluded.username_h,
           display_name=CASE WHEN users.name_custom=1 THEN users.display_name
                             ELSE COALESCE(NULLIF(excluded.display_name,''), users.display_name) END,
           avatar_url=COALESCE(NULLIF(excluded.avatar_url,''), users.avatar_url),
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


def profile_stats(uid):
    now = int(time.time())
    ads = q("""SELECT COUNT(*) AS total,
               SUM(status='active' AND (expires_at=0 OR expires_at>?)) AS active,
               SUM(status='sold') AS sold,
               SUM(status='pending') AS pending,
               COALESCE(SUM(COALESCE(tears,0)),0) AS tears
             FROM ads WHERE user_id=?""", (now, uid), "one") or {}
    rev = q("SELECT ROUND(AVG(rating),1) AS av, COUNT(*) AS n FROM reviews WHERE seller_id=?", (uid,), "one") or {}
    given = q("SELECT COUNT(*) AS n FROM reviews WHERE user_id=?", (uid,), "one") or {}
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
    out = []
    def add(key, title, desc, ok):
        if ok:
            out.append({"id": key, "title": title, "desc": desc})
    add("first_ad", "Первая сделка", "Подал первое объявление", stats["ads_total"] >= 1)
    add("seller", "Продавец", "Есть объявление в ленте", stats["ads_active"] >= 1)
    add("first_sale", "Продал", "Первое объявление снято как проданное", stats["ads_sold"] >= 1)
    add("reliable", "Надёжный", "Три и больше успешных продаж", stats["ads_sold"] >= 3)
    add("known", "Известный", "Пять и больше отзывов", stats["reviews"] >= 5)
    add("reviewer", "Покупатель", "Оставил три отзыва", stats["reviews_given"] >= 3)
    add("collector", "Коллекционер", "Десять объявлений в избранном", stats["favs"] >= 10)
    return out[:8]


def public_profile(uid):
    u = q("SELECT user_id, display_name, bio, avatar_url, xp, level, first_seen, privilege, game_nick, game_id, tg_link FROM users WHERE user_id=?",
          (uid,), "one")
    if not u:
        return None
    stats = profile_stats(uid)
    xp = int(u.get("xp") or 0)
    return {
        "id": uid,
        "name": u.get("display_name") or f"Игрок {uid}",
        "bio": dec(u.get("bio")) if u.get("bio") else "",
        "avatar": u.get("avatar_url") or "",
        "game_nick": dec(u.get("game_nick")) if u.get("game_nick") else "",
        "game_id": dec(u.get("game_id")) if u.get("game_id") else "",
        "tg_link": bool(u.get("tg_link", 1)),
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
    }


def is_moderation_chat(chat):
    if not MODERATION_CHAT_ID:
        return False
    cid = getattr(chat, "id", None)
    if isinstance(MODERATION_CHAT_ID, int) and cid == MODERATION_CHAT_ID:
        return True
    if _MOD_CHAT_ID and cid == _MOD_CHAT_ID:
        return True
    if isinstance(MODERATION_CHAT_ID, int):
        return False
    want = str(MODERATION_CHAT_ID).lstrip("@").lower()
    return (getattr(chat, "username", None) or "").lower() == want


async def can_moderate_chat(bot: Bot, uid: int, chat_ref=None) -> bool:
    """Модератор/админ или участник группы проверки. Проверка на сервере."""
    if is_banned(uid) and not is_mod(uid):
        return False
    if is_mod(uid):
        return True
    ref = chat_ref or MODERATION_CHAT_ID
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
    r = q("SELECT ROUND(AVG(rating), 1) AS av, COUNT(*) AS n FROM reviews WHERE seller_id=?", (uid,), "one")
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
        lines.append(f"Износ тюнинга: {esc(ad['wear'])}")
    return ("\n".join(lines) + "\n") if lines else ""


def ad_text(ad, private=False):
    tag = "#" + re.sub(r"\s+", "", ad["category"].split(" ", 1)[-1]) + " #Radmir14"
    rating, reviews_n = seller_rating(ad.get("user_id"))
    su = q("SELECT display_name, privilege FROM users WHERE user_id=?", (ad.get("user_id"),), "one") or {}
    seller = su.get("display_name") or ad.get("username") or f"Игрок {ad.get('user_id')}"
    priv = PRIVILEGES.get(su.get("privilege") or "", "")
    seller_line = f"Продаёт: {esc(seller)}" + (f" · {priv}" if priv else "") + "\n"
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
        + (f"Отзывы продавца: {rating} / 5 ({reviews_n})\n" if reviews_n else "")
        + contacts
        + car_info(ad)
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
    return _MOD_CHAT_ID or MODERATION_CHAT_ID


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
    if not MODERATION_CHAT_ID:
        return False, ["MODERATION_CHAT_ID не задан. Укажи ID группы/супергруппы (-100...) или @username."]
    lines = [f"Группа модерации: {MODERATION_CHAT_ID}"]
    try:
        chat = await bot.get_chat(MODERATION_CHAT_ID)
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
        mem = await bot.get_chat_member(MODERATION_CHAT_ID, me.id)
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


def moderation_text(ad, author=""):
    created = fmt_msk(ad.get("created_at") or time.time())
    cat = esc(ad["category"]) + (f" · {esc(ad['subcategory'])}" if ad.get("subcategory") else "")
    lines = [
        "// <b>новое объявление — на проверку</b>",
        "",
        f"<b>#{ad['id']} {esc(ad['title'])}</b>",
        "",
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
    return "\n".join(lines)


def reject_text(ad, author=""):
    return (f"// <b>отклонить объявление #{ad['id']}</b>\n\n"
            f"«{esc(ad['title'])}»\n"
            f"{esc(ad['category'])} · {esc(price_label(ad['price']))}\n"
            f"Автор: {esc(author or ad_author(ad))}\n\n"
            "Выбери причину — она уйдёт автору:")


def mod_kb(ad_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="[ ok ] одобрить", callback_data=f"mod:ok:{ad_id}"),
         InlineKeyboardButton(text="[ no ] отклонить", callback_data=f"mod:no:{ad_id}")],
    ])


async def send_moderation_card(bot: Bot, ad, author=""):
    """Карточка для группы модерации: фото + детали + inline-кнопки approve/reject."""
    if not MODERATION_CHAT_ID:
        raise RuntimeError("Не задан MODERATION_CHAT_ID")
    stored = json.loads(ad.get("photos") or "[]")
    photos, _missing = ad_photo_files(ad)
    if stored and not photos:
        raise RuntimeError("Фото объявления не найдены на диске")
    caption = f"<b>#{ad['id']} {esc(ad['title'])}</b>\n{esc(ad['category'])} · {esc(price_label(ad['price']))}"
    ids = []
    if photos:
        if len(photos) == 1:
            m = await bot.send_photo(MODERATION_CHAT_ID, photos[0], caption=caption)
            ids.append(m.message_id)
        else:
            mg = MediaGroupBuilder(caption=caption)
            for p in photos:
                mg.add_photo(media=p)
            ids.extend(m.message_id for m in await bot.send_media_group(MODERATION_CHAT_ID, mg.build()))
    details = await bot.send_message(MODERATION_CHAT_ID, moderation_text(ad, author), reply_markup=mod_kb(ad["id"]))
    ids.append(details.message_id)
    global _MOD_CHAT_ID
    _MOD_CHAT_ID = details.chat.id
    return ids


async def deliver_to_moderation(bot: Bot, ad, author=""):
    ids = await send_moderation_card(bot, ad, author)
    q("UPDATE ads SET moderation_msg_ids=? WHERE id=?", (json.dumps(ids), ad["id"]))
    return ids


def log_moderation(ad_id, actor_id, action, reason="", message_id=0):
    q("INSERT INTO moderation_log (ad_id, actor_id, action, reason, message_id, ts) VALUES (?,?,?,?,?,?)",
      (ad_id, actor_id, action, clean(reason)[:200], int(message_id or 0), int(time.time())))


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
    q("UPDATE ads SET status='active', channel_msg_ids=?, moderated_by=?, moderated_at=?, expires_at=? WHERE id=?",
      (json.dumps(ids), actor_id, ts, ts + ttl, ad_id))
    award_xp(ad["user_id"], f"ad_approved:{ad_id}", 10, ad["title"])
    log_moderation(ad_id, actor_id, "approve", "", 0)
    who = await actor_name(bot, actor_id)
    await mod_log(bot, f"// <b>одобрено</b> #{ad_id} «{esc(ad['title'])}»\n"
                       f"Автор: {esc(ad_author(ad))} (id {ad['user_id']})\n"
                       f"Решил: {esc(who)} (id {actor_id}) · {fmt_msk(ts)}")
    try:
        await bot.send_message(ad["user_id"],
                               f"{BRAND}\n{DIV}\n\n// <b>объявление опубликовано</b>\n\n"
                               f"«{esc(ad['title'])}» уже в ленте доски.\n"
                               "Удачных продаж!")
    except Exception:
        pass
    try:
        await notify_seller_followers(bot, ad)
    except Exception:
        logging.exception("Не удалось разослать уведомления подписчикам продавца #%s", ad_id)
    return True, f"#{ad_id} опубликовано"


async def notify_seller_followers(bot, ad):
    """Пуш подписчикам продавца о новом объявлении. Только при включённых уведомлениях и привязке Telegram."""
    seller = q("SELECT display_name, game_nick, tg_link FROM users WHERE user_id=?", (ad["user_id"],), "one")
    if not seller or not seller.get("tg_link", 1):
        return
    who = dec(seller.get("game_nick")) or seller.get("display_name") or f"Игрок {ad['user_id']}"
    rows = q("""SELECT fs.user_id FROM fav_sellers fs JOIN users u ON u.user_id=fs.user_id
                WHERE fs.seller_id=? AND fs.user_id<>? AND fs.notify=1 AND COALESCE(u.tg_link,1)=1 LIMIT 200""",
             (ad["user_id"], ad["user_id"]), "all")
    if not rows:
        return
    text = (f"{BRAND}\n{DIV}\n\n// <b>избранный продавец</b>\n\n"
            f"{esc(who)} опубликовал «{esc(ad['title'])}» — {esc(price_label(ad['price']) or 'цена не указана')}.\n"
            "Открой доску, чтобы посмотреть.")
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
    await mod_log(bot, f"// <b>отклонено</b> #{ad_id} «{esc(ad['title'])}»\n"
                       f"Автор: {esc(ad_author(ad))} (id {ad['user_id']})\n"
                       f"Причина: {esc(reason)}\n"
                       f"Решил: {esc(who)} (id {actor_id}) · {fmt_msk(ts)}")
    try:
        await bot.send_message(ad["user_id"],
            f"{BRAND}\n{DIV}\n\n// <b>объявление отклонено</b>\n\n"
            f"«{esc(ad['title'])}»\n"
            f"Причина: {esc(reason)}\n\n"
            "Исправь текст/фото и подай заново — кнопка «Подать объявление».\n"
            "Если это ошибка модерации — напиши в поддержку.")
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
    if q("UPDATE ads SET status='sold', buyer_id=?, sold_at=? WHERE id=? AND status='active' AND (expires_at=0 OR expires_at>?)",
         (buyer_id, now, ad["id"], now), "rows") == 0:
        return False, "Уже снято"
    await remove_from_channel(bot, ad)
    award_xp(ad["user_id"], f"ad_sold:{ad['id']}", 15, ad["title"])
    if buyer_id:
        award_xp(buyer_id, f"ad_bought:{ad['id']}:{buyer_id}", 5, ad["title"])
    who = await actor_name(bot, actor_id)
    await mod_log(bot, f"// <b>продано</b>\n\n#{ad['id']} «{esc(ad['title'])}»\n"
                       f"Автор: {esc(ad_author(ad))} (id {ad['user_id']})\n"
                       f"Отметил: {esc(who)} (id {actor_id}) · {fmt_msk()}")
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
            for p in json.loads(r["photos"] or "[]"):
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
    if n:
        logging.info("Очистка: удалено проданных объявлений старше %d дн.: %d", days, n)
    return n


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
                await event.answer("Сообщение устарело. Начните подачу заново.", show_alert=True)
            except Exception:
                pass
            return
        grant_by_username(user)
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
                await event.answer("Ты заблокирован.")
            elif is_cb:
                await event.answer("Ты заблокирован.", show_alert=True)
            return
        return await handler(event, data)


router = Router()


# ======================= КЛАВИАТУРЫ / FSM =======================
# ======================= КЛАВИАТУРЫ / FSM =======================

# Интерфейс подачи объявлений — в Mini App (index.html / webapp.py).
# Бот только точка входа: /start открывает приложение.

# ======================= МОДЕРАЦИЯ =======================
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
    """Бан в боте + удаление его объявлений + бан в канале. Возвращает число удалённых объявлений."""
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
    text = ("// <b>Купи-продай</b> · Radmir RP, сервер 14\n"
            "━━━━━━━━━━━━━━━\n\n"
            "// <b>доступ ограничен</b>\n\n"
            f"Ваш аккаунт заблокирован: <b>{term}</b>\n")
    if reason:
        text += f"Причина: {esc(reason)}\n"
    admins = await admin_contacts(bot)
    text += ("\nВсе ваши объявления сняты с доски.\n\n"
             f"<b>Не согласны с наказанием?</b> Подайте апелляцию: напишите {admins} "
             "и опишите ситуацию — решение пересмотрят.")
    try:
        await bot.send_message(uid, text)
    except Exception:
        pass
    actor = await actor_name(bot, actor_id) if actor_id else "—"
    try:
        await bot.send_message(MODERATION_CHAT_ID,
                               "// <b>модерация</b>\n━━━━━━━━━━━━━━━\n\n"
                               "// <b>бан</b>\n\n"
                               f"Игрок: {esc(name)} (id {uid})\n"
                               f"Срок: <b>{term}</b>\n"
                               f"Причина: {esc(reason) or '—'}\n"
                               f"Снято объявлений: {len(ads)}\n"
                               f"Выполнил: {esc(actor)} · {fmt_msk()}")
    except Exception:
        pass
    return len(ads)


@router.callback_query(F.data.startswith("mod:"))
async def moderate(c: CallbackQuery, bot: Bot):
    if not MODERATION_CHAT_ID or c.message is None or not is_moderation_chat(c.message.chat):
        await c.answer("Решения по объявлениям принимаются только в группе модерации", show_alert=True)
        return
    if not await can_moderate_chat(bot, c.from_user.id, c.message.chat.id):
        await c.answer("Нет доступа: добавь себя в группу проверки", show_alert=True)
        return
    parts = c.data.split(":")
    try:
        action, ad_id = parts[1], int(parts[2])
    except (IndexError, ValueError):
        await c.answer("Ошибка данных", show_alert=True)
        return
    ad = get_ad(ad_id)
    if not ad:
        await c.answer("Не найдено", show_alert=True)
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

    await c.answer("Неизвестное действие", show_alert=True)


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
        log_moderation(ad["id"], ad.get("moderated_by") or 0, "approve_recovered", "", 0)
    if not MODERATION_CHAT_ID:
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


# ======================= ЗАПУСК =======================
async def main():
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN")
    if not ADMIN_IDS and not ADMIN_USERNAMES:
        logging.warning("ADMIN_IDS пуст: некому управлять ботом!")
    if not CHANNEL_ID:
        logging.info("CHANNEL_ID пуст: канал не используется, публикация только в приложении")
    if not MODERATION_CHAT_ID:
        logging.warning("MODERATION_CHAT_ID пуст: модерация через группу не настроена!")
    init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    asyncio.create_task(_log_worker(bot))
    log_event("// <b>запуск</b>\n\nбот онлайн")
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
        except Exception:
            logging.warning("Не удалось поставить кнопку меню")
    await check_channel(bot)
    await check_moderation(bot)
    await recover_moderation(bot)
    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="Открыть доску объявлений"),
            BotCommand(command="my", description="Мои объявления"),
            BotCommand(command="help", description="Справка по боту"),
        ])
    except Exception:
        logging.warning("Не удалось обновить меню команд")
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot, allowed_updates=["message", "callback_query"])


@router.message(Command("help"))
async def cmd_help(m: Message):
    await m.answer(
        f"{BRAND}\n{DIV}\n\n"
        "<b>Доска объявлений Radmir RP</b>\n\n"
        "1. Нажмите «Открыть доску» — внутри приложения выбирайте категорию, подкатегорию и предмет.\n"
        "2. Выберите «Покупаю» или «Продаю», укажите цену, описание, фото, контакт.\n"
        "3. Подтвердите подачу — объявление уйдёт на модерацию.\n\n"
        "<b>Команды:</b>\n"
        "/start — открыть главное меню с кнопкой приложения\n"
        "/my — ваши объявления и их статусы\n"
        "/help — эта справка\n\n"
        "Объявление попадает в канал только после одобрения модератором."
    )


@router.message(Command("my"))
async def cmd_my(m: Message):
    uid = m.from_user.id
    now = int(time.time())
    rows = q("""SELECT id, category, subcategory, title, price, status, created_at, expires_at
                FROM ads WHERE user_id=? ORDER BY id DESC LIMIT 10""", (uid,), "all")
    if not rows:
        await m.answer("У вас пока нет объявлений.")
        return
    lines = [f"Ваши объявления (последние {len(rows)}):\n"]
    for r in rows:
        status = r["status"]
        if status == "active" and r["expires_at"] and r["expires_at"] <= now:
            status = "expired"
        status_emoji = {"pending": "⏳", "active": "✅", "rejected": "❌", "sold": "💸", "removed": "🗑", "expired": "⌛"}.get(status, "❓")
        lines.append(
            f"#{r['id']} {status_emoji} {r['category']}"
            + (f" · {r['subcategory']}" if r.get("subcategory") else "")
            + f"\n   {r['title']} — {price_label(r['price'])}"
        )
    await m.answer("\n".join(lines))


if __name__ == "__main__":
    asyncio.run(main())
