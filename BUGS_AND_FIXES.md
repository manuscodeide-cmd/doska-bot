# 🐛 Найденные баги и рекомендации по улучшению

## 🔴 Критические баги

### 1. **SQL-инъекция в `similar_ads()` через`_norm_title()`**
**Файл:** `bot.py` → функция `similar_ads(ad)`

**Проблема:** Функция `_norm_title()` обрабатывает заголовок через regex, но при сравнении в `similar_ads()` используется прямое сравнение строк без параметризации в SELECT запросе. Если заголовок содержит специальные символы, это может привести к ошибкам.

**Решение:**
```python
# Вместо прямого SELECT с операциями
def similar_ads(ad):
    norm = _norm_title(ad.get("title"))
    if len(norm) < 6:
        return []
    price = ad.get("price") or ""
    out = []
    
    # Правильно: используем параметризованные запросы
    for r in q("""SELECT id, user_id, title, price, status FROM ads
                  WHERE status IN ('active','pending','publishing') AND id<>?""",
               (ad["id"],), fetch="all"):
        t = _norm_title(dec(r["title"] or ""))
        # Сравнение происходит в Python-коде после расшифровки, это ОК
```

---

### 2. **Race condition в `is_banned()` без транзакций**
**Файл:** `bot.py` → функция `is_banned(uid)`

**Проблема:** Проверка и снятие бана происходят в два отдельных запроса без транзакции. Между SELECT и UPDATE могут произойти побочные эффекты.

```python
# Текущий код (опасный)
def is_banned(uid) -> bool:
    r = q("SELECT banned, ban_until FROM users WHERE user_id=?", (uid,), "one")
    if not r or not r["banned"]:
        return False
    if r["ban_until"] and r["ban_until"] < time.time():
        q("UPDATE users SET banned=0, ban_until=0 WHERE user_id=?", (uid,))  # УЯЗВИМО
        return False
    return True
```

**Решение:** Переделать в один транзакционный запрос:
```python
def is_banned(uid) -> bool:
    now = int(time.time())
    r = q("""
        UPDATE users 
        SET banned=0, ban_until=0 
        WHERE user_id=? AND ban_until > 0 AND ban_until < ?
    """, (uid, now))
    
    r = q("SELECT banned FROM users WHERE user_id=?", (uid,), "one")
    return bool(r and r["banned"])
```

---

### 3. **Утечка памяти в `_log_q` (неограниченный рост)**
**Файл:** `bot.py` → переменная `_log_q`

**Проблема:** Queue имеет максимум 1000 элементов, но если `_log_worker` упадёт или зависнет, очередь переполнится и события будут теряться. Нет retry-логики для критических ошибок.

**Решение:**
```python
_log_q = queue.Queue(maxsize=10000)  # Увеличить буфер
_log_errors = 0

async def _log_worker(bot):
    global _log_errors
    _log_errors = 0
    while True:
        try:
            text, keep = _log_q.get(timeout=10)
            # ... отправка ...
            _log_errors = 0
        except queue.Empty:
            continue
        except Exception as e:
            _log_errors += 1
            logging.exception("Ошибка логирования #%d: %s", _log_errors, e)
            if _log_errors > 10:
                logging.critical("Работник логов упал, очередь может переполниться")
                await asyncio.sleep(5)  # Backoff
```

---

## 🟡 Серьёзные баги

### 4. **Нет проверки размера архива перед отправкой на GitHub**
**Файл:** `bot.py` → функция `github_backup()`

**Проблема:** Если фотографии займут более 100 МБ, архив не загрузится, но пользователь не узнает о проблеме.

```python
# Текущий код
if len(data) > GH_MAX:
    raise RuntimeError(f"Архив {len(data) // 1048576} МБ больше лимита GitHub (~100 МБ)")
```

**Решение:** Добавить сжатие изображений или предупреждение при приближении к лимиту:
```python
async def github_backup():
    data, n_ph = await asyncio.to_thread(_backup_zip)
    limit_mb = GH_MAX // 1048576
    size_mb = len(data) // 1048576
    
    if size_mb > limit_mb:
        logging.warning("Бэкап %d МБ превышает лимит GitHub %d МБ. Удаляю старые фото...",
                       size_mb, limit_mb)
        await _cleanup_old_photos()
        data, n_ph = await asyncio.to_thread(_backup_zip)
        
    if len(data) > GH_MAX:
        raise RuntimeError(f"Даже после чистки архив {len(data) // 1048576} МБ")
    
    await _gh_push_backup(data, n_ph)
```

---

### 5. **Недостаточная валидация URL в `parse_url()`**
**Файл:** `bot.py` → переменная `URL_RE`

**Проблема:** Регулярное выражение может срабатывать на обычный текст в контактах (например, `site.com` при описании).

```python
# Текущий код
URL_RE = re.compile(r"(https?://|www\.|t\.me/|telegram\.me/|\b\w+\.(com|ru|net|org|xyz|me|io|ly|cc|top|site|online|info)\b)", re.I)
```

**Решение:** Быть избирательнее с расширениями:
```python
# Лучше: только часто используемые расширения и явные ссылки
FORBIDDEN_URL_PATTERNS = [
    r"https?://[^\s]+",           # явные https
    r"(?:https?://)?t\.me/\w+",   # Telegram
    r"(?:https?://)?telegram\.me/\w+",
    r"www\.\w+\.\w+/",            # www.site.com/path
]
# Убрать из чёрного списка: site.com, online, info (слишком общие)
```

---

## 🟢 Незначительные проблемы и рекомендации

### 6. **Нет обработки ошибок в `make_thumb()` (webapp.py)**
**Файл:** `webapp.py` → функция `make_thumb(src, dst)`

**Текущее:**
```python
def make_thumb(src, dst):
    if os.path.exists(dst):
        return
    from PIL import Image, ImageOps
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        # ... НЕТ ТРА-CATCH ДЛЯ ПОВРЕЖДЁННЫХ ФАЙЛОВ
```

**Решение:**
```python
def make_thumb(src, dst):
    if os.path.exists(dst):
        return
    try:
        from PIL import Image, ImageOps
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            im.thumbnail((THUMB_PX, THUMB_PX), Image.LANCZOS)
            tmp = dst + "." + uuid.uuid4().hex + ".tmp"
            im.save(tmp, "JPEG", quality=90, optimize=True, progressive=True)
        os.replace(tmp, dst)
    except Exception as e:
        logging.warning("Не удалось создать миниатюру %s: %s", src, e)
        if os.path.exists(dst + ".tmp"):
            os.remove(dst + ".tmp")
```

---

### 7. **Слабая проверка игровых никнеймов**
**Файл:** `bot.py` → переменная `NICK_RE`

**Текущее:**
```python
NICK_RE = re.compile(r"^[A-Za-z]{2,12}_[A-Za-z]{2,12}$")  # Только латиница
```

**Проблема:** В Radmir RP возможны кириллица, кириллица+латиница и кириллица+цифры.

**Решение:**
```python
# Поддержать русские символы и цифры
NICK_RE = re.compile(r"^[A-Za-zА-Яа-яЁё]{2,12}_[A-Za-zА-Яа-яЁё0-9]{2,12}$", re.UNICODE)
```

---

### 8. **Нет rate limiting для API-запросов мини-приложения**
**Файл:** `webapp.py` → все async def (GET /u/, POST /api/, и т.д.)

**Проблема:** Пользователь может спамить запросы и перегрузить базу.

**Решение:** Добавить простой rate limiter в начало webapp.py:
```python
class RateLimiter:
    def __init__(self, calls: int, period: int):
        self.calls = calls
        self.period = period
        self.requests = {}
    
    async def check(self, user_id: int) -> bool:
        now = time.time()
        if user_id not in self.requests:
            self.requests[user_id] = []
        
        # Удалить старые запросы
        self.requests[user_id] = [ts for ts in self.requests[user_id] 
                                   if now - ts < self.period]
        
        if len(self.requests[user_id]) >= self.calls:
            return False
        
        self.requests[user_id].append(now)
        return True

# Использование
limiter = RateLimiter(calls=30, period=60)  # 30 запросов в минуту

async def api_route(request):
    user_id = request.match_info['uid']
    if not await limiter.check(user_id):
        return web.json_response({'error': 'too many requests'}, status=429)
```

---

### 9. **Нет проверки на дублирование фотографий в объявлении**
**Файл:** `webapp.py` → обработка фото

**Проблема:** Пользователь может загрузить одно и то же фото 5 раз, заняв место.

**Решение:**
```python
# При сохранении фото
def get_photo_hash(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()

# В обработчике загрузки
loaded_hashes = set()
for photo_blob in photos:
    h = get_photo_hash(photo_blob)
    if h in loaded_hashes:
        return {'error': 'Дублирующееся фото'}
    loaded_hashes.add(h)
```

---

### 10. **Нет скобок в обработчике ошибок базы данных**
**Файл:** `bot.py` → функция `q()`

**Текущее:**
```python
def q(sql, args=(), fetch=None):
    conn = _db()
    with _DB_LOCK:
        cur = conn.execute(sql, args)
        conn.commit()
        # ... нет обработки sqlite3.OperationalError при блокировке БД
```

**Решение:** Добавить retry при блокировке:
```python
def q(sql, args=(), fetch=None, retries=3):
    conn = _db()
    for attempt in range(retries):
        try:
            with _DB_LOCK:
                cur = conn.execute(sql, args)
                conn.commit()
                # ... rest
                return ...
        except sqlite3.OperationalError as e:
            if 'database is locked' in str(e) and attempt < retries - 1:
                time.sleep(0.1 * (2 ** attempt))  # exponential backoff
            else:
                raise
```

---

## 📋 Итоговый чеклист для исправления

- [ ] **КРИТИЧНО**: Переделать `is_banned()` на одна транзакция
- [ ] **КРИТИЧНО**: Увеличить буфер очереди логов и добавить retry
- [ ] **ВАЖНО**: Добавить обработку ошибок в `make_thumb()`
- [ ] **ВАЖНО**: Реализовать бэкап-очистку старых фото при переполнении
- [ ] **ЖЕЛАТЕЛЬНО**: Добавить rate limiting в webapp
- [ ] **ЖЕЛАТЕЛЬНО**: Поддержать кириллицу в игровых никнеймах
- [ ] **ЖЕЛАТЕЛЬНО**: Улучшить регулярное выражение для URL
- [ ] **ЖЕЛАТЕЛЬНО**: Добавить проверку дублей фото
- [ ] **ЖЕЛАТЕЛЬНО**: Добавить retry для заблокированной БД

---

## ✅ Что работает хорошо

✓ Шифрование полей объявлений (Fernet)  
✓ Система ролей и прав доступа (owner, creator, admin, dev, mod)  
✓ Асинхронная обработка с aiogram  
✓ Параметризованные SQL-запросы (защита от инъекций)  
✓ Логирование в журнал и Telegram  
✓ Восстановление меню-кнопки каждые 30 минут  
✓ Автоматический бэкап на GitHub  

---

## 🎨 Дизайн

Переделан:
- ✅ **Logo.svg** — современный градиент с иконками покупателя/продавца
- ✅ **Index.html** (loader) — полностью переписан с красивой анимацией, прогресс-баром и адаптивностью

