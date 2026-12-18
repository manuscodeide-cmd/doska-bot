# Куда загрузить бота, чтобы он реально работал

Бот одновременно делает два дела: отвечает в Telegram (long polling) и поднимает Mini App на `PORT` (по умолчанию 8080). Ему нужен процесс, который **не спит**, и постоянный диск для `data.db`, `secret.key` и `uploads`.

## Рекомендация

1. **VPS — лучший вариант.** Например Hetzner Cloud CX21/CPX21 (около 4–5 €/мес), Timeweb Cloud, Selectel, VMbill. Нужны Ubuntu 22/24, Python 3.10+, 1–2 ГБ RAM и публичный IP.
2. **Render Starter + диск** — проще, но платный. В репозитории уже есть `render.yaml` с диском `/data`.
3. **Railway** — тоже подходит, если подключить Volume и задать `DATA_DIR=/data`.
4. **Render Free / Fly.io free / любые «засыпающие» тарифы** — только для проверки. Бот перестанет отвечать, пока сервис спит, а SQLite и фото могут пропасть.

## Важно про токен

Токен берётся у [@BotFather](https://t.me/BotFather): `/newbot` для нового бота или `/token` для существующего. Он уже записан в локальный `.env`; файл добавлен в `.gitignore`. Если токен показывали в чате или скриншоте — сделайте `/revoke` у BotFather и замените значение в `.env`/на хостинге.

## VPS: пошагово

Предположим, файлы лежат в `/opt/doska`, а Mini App будет по адресу `https://doska.example.com`.

```bash
apt update
apt install -y python3 python3-venv python3-pip caddy
mkdir -p /opt/doska/data
cd /opt/doska
# загрузите сюда bot.py, webapp.py, index.html, requirements.txt, .env
python3 -m venv venv
venv/bin/pip install -r requirements.txt
chmod 600 .env
```

`.env`:

```env
BOT_TOKEN=токен_от_BotFather
ADMIN_IDS=ваш_числовой_id
CHANNEL_ID=@имя_канала
MODERATION_CHAT_ID=@Ad_Kupi_Prodai
DB_KEY=корректный_фернет_ключ_или_оставьте_пустым
DATA_DIR=/opt/doska/data
WEBAPP_URL=https://doska.example.com
PORT=8080
SERVER_NAME=Radmir RP, сервер 14
```

`DB_KEY` можно не задавать — тогда бот создаст `secret.key` в `DATA_DIR`. Но при потере этого файла базу не расшифровать. Лучше один раз сгенерировать Fernet-ключ и сохранить его отдельно от сервера.

Systemd (`/etc/systemd/system/doska.service`):

```ini
[Unit]
Description=Doska Telegram bot and Mini App
After=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/doska
ExecStart=/opt/doska/venv/bin/python bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload
systemctl enable --now doska
```

Caddy (`/etc/caddy/Caddyfile`):

```caddyfile
doska.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

```bash
systemctl reload caddy
curl https://doska.example.com/health
```

Должно быть `{"ok": true, "service": "doska"}`.

## Render

1. Залейте файлы в GitHub (без `.env`!).
2. Render → **New + → Web Service** → выберите репозиторий. Blueprint из `render.yaml` настроит Starter, диск `/data`, `DATA_DIR=/data` и `/health`.
3. В Environment вручную добавьте `BOT_TOKEN`, `ADMIN_IDS`, `CHANNEL_ID`; при желании `MODERATION_CHAT_ID` (по умолчанию `@Ad_Kupi_Prodai`), `DB_KEY`.
4. `WEBAPP_URL` можно не указывать: код сам возьмёт `RENDER_EXTERNAL_URL`.
5. После Deploy проверьте `/health`, затем отправьте боту `/start` и `/channel`.

## Что проверить после запуска

1. `/start` — бот отвечает и показывает кнопку «Открыть доску».
2. `/channel` — канал найден, бот в нём админ, права на публикацию и удаление включены.
3. `/modchat` — группа модерации найдена, бот в ней состоит. Новые объявления приходят туда карточками с кнопками «Одобрить/Отклонить»; нажимать могут участники группы и staff.
4. Подать объявление с 1–5 фото через Mini App. Фото должны быть видны в карточке, в «Моих», в группе модерации и в канале после одобрения.
4. Участник группы модерации нажимает «Одобрить» — пост с фото появляется в канале, автору приходит уведомление. При «Отклонить» автор получает причину.
5. Покупатель открывает контакты и оставляет отзыв — оценка видна в ленте и в объявлении.

## Канал

Бот не может «сам себя добавить» в канал. В Telegram откройте канал → Администраторы → Добавить администратора → выберите бота. Права: публикация сообщений, удаление сообщений, блокировка участников. В `CHANNEL_ID` укажите `@имя_канала` или числовой ID `-100...`, но не ID бота и не ваш личный ID.

## Группа модерации

Это именно группа/супергруппа, не канал: в каналах inline-кнопки не работают. По умолчанию используется `@Ad_Kupi_Prodai` — создайте супергруппу с таким username или задайтесь свою через `MODERATION_CHAT_ID`.

1. Создайте супергруппу, при необходимости задайте публичный username.
2. Добавьте туда бота и всех, кто будет проверять объявления. Бот должен уметь писать сообщения.
3. Проверьте `/modchat` в личке бота: должно быть «Группа модерации настроена».
4. Новое объявление приходит карточкой с фото, описанием, ценой, ID и автором + кнопки «✅ Одобрить» / «❌ Отклонить». Нажимать могут участники группы и staff; повторное нажатие после решения не сработает, решения пишутся в журнал.
