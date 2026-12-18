# Использование Rate Limiter в webapp.py

## Что это?

`SimpleRateLimiter` — простая система защиты API от спама. Позволяет ограничить количество запросов, которые может сделать один пользователь за определённый период времени.

**Текущие настройки:** 50 запросов в минуту на пользователя.

---

## Как использовать в API-маршрутах

### Пример 1: Защита API-маршрута

```python
async def get_ads(request: web.Request):
    user_id = request.match_info.get('user_id')
    
    # Проверяем rate limit
    if not api_limiter.check(user_id):
        return web.json_response(
            {'error': 'too_many_requests', 'message': 'Слишком много запросов. Попробуйте позже.'},
            status=429
        )
    
    # ... остальной код обработчика
    ads = get_user_ads(user_id)
    return web.json_response({'ads': ads})
```

### Пример 2: Защита загрузки фото

```python
async def upload_photo(request: web.Request):
    user_id = int(request.match_info.get('user_id', 0))
    
    # Rate limit: максимум 5 фото за 10 сек на пользователя
    if not api_limiter.check(user_id):
        return web.json_response(
            {'error': 'upload_limit'},
            status=429
        )
    
    data = await request.read()
    # ... сохранение фото
    return web.json_response({'ok': True})
```

### Пример 3: Дифференцированный rate limit

```python
# Разные лимиты для разных операций
read_limiter = SimpleRateLimiter(calls=100, period=60)      # 100 чтений в минуту
write_limiter = SimpleRateLimiter(calls=20, period=60)      # 20 записей в минуту
upload_limiter = SimpleRateLimiter(calls=10, period=120)    # 10 загрузок за 2 минуты

async def api_handler(request: web.Request):
    user_id = int(request.match_info.get('user_id', 0))
    method = request.method
    
    if method == 'GET':
        if not read_limiter.check(user_id):
            return web.json_response({'error': 'read_limit'}, status=429)
    elif method == 'POST':
        if not write_limiter.check(user_id):
            return web.json_response({'error': 'write_limit'}, status=429)
    elif method == 'PUT' and 'photo' in request.path:
        if not upload_limiter.check(user_id):
            return web.json_response({'error': 'upload_limit'}, status=429)
    
    # ... обработка запроса
```

---

## Когда использовать

✅ **Используйте rate limit:**
- При загрузке фото/медиа
- При создании/обновлении объявлений
- При отправке сообщений через API
- При поиске с фильтрацией (тяжёлые запросы)
- При операциях с базой данных

❌ **Не требует лимит:**
- Статические файлы (CSS, JS, изображения)
- Кэшированные данные
- Простые GET-запросы к кэшу (если кэш работает)

---

## Настройка лимитов

### Увеличить лимит (более мягкий)

```python
# Вместо стандартного 50 за 60 сек:
api_limiter = SimpleRateLimiter(calls=100, period=60)  # 100 за минуту
```

### Уменьшить лимит (более строгий)

```python
# Защита от DDoS:
api_limiter = SimpleRateLimiter(calls=10, period=60)  # 10 за минуту
```

### По типам пользователей

```python
def get_limiter_for_user(user_id: int):
    """Премиум-пользователи могут больше."""
    is_vip = check_vip(user_id)  # ваша функция
    
    if is_vip:
        return SimpleRateLimiter(calls=200, period=60)
    return SimpleRateLimiter(calls=50, period=60)

# В маршруте:
limiter = get_limiter_for_user(user_id)
if not limiter.check(user_id):
    return web.json_response({'error': 'limit'}, status=429)
```

---

## HTTP ответ при превышении лимита

**Код:** `429 Too Many Requests`

**Тело:**
```json
{
  "error": "too_many_requests",
  "message": "Слишком много запросов. Попробуйте позже."
}
```

**Пример обработки на клиенте (JavaScript):**

```javascript
async function fetchWithRetry(url, options = {}) {
  const response = await fetch(url, options);
  
  if (response.status === 429) {
    // Слишком много запросов — ждём и повторяем
    console.warn('Rate limit — ожидаю 2 сек...');
    await new Promise(r => setTimeout(r, 2000));
    return fetchWithRetry(url, options);  // Повторяем
  }
  
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}
```

---

## Выключение rate limit'а (для локальной разработки)

```python
# Создайте "пустой" лимитер, который всегда разрешает:
class NoRateLimiter:
    def check(self, user_id: int) -> bool:
        return True  # Всегда True

api_limiter = NoRateLimiter()
```

---

## Мониторинг

Если хотите видеть, кто превышает лимит:

```python
async def api_handler(request: web.Request):
    user_id = int(request.match_info.get('user_id', 0))
    
    if not api_limiter.check(user_id):
        logging.warning(f"Rate limit превышен для пользователя {user_id}")
        return web.json_response({'error': 'limit'}, status=429)
    
    # ... остальной код
```

---

## Лучшие практики

1. **Лимит на чтение > Лимит на запись**: Чтение обычно безопаснее, чем создание данных
2. **Увеличьте период для тяжёлых операций**: Загрузки фото → 2-5 минут вместо 1
3. **Логируйте превышение**: Поможет заметить DDoS-атаки
4. **Комбинируйте с другими защитами**: IP-ban, CAPTCHA, Rate limit'ы на уровне nginx

