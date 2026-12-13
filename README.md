## Что умеет
- `/warn`, `/warnings`, `/removewarn`
- `/ban`, `/unban`, `/kick`
- `/mute`, `/unmute`, `/clear`
- `/trust`, `/untrust` для списка доверенных анти-нюка
- `/help`, `/dice`, `/coin`, `/quote`
- Ответ на упоминание `@Ruby` с помощью AI API
- Анти-спам и уведомления анти-нюка
- SQLite хранит предупреждения и доверенный список
- HTTP health endpoint для Render Web Service

## Переменные окружения в Render
Обязательно:
- `DISCORD_TOKEN` — токен Discord-бота
- `AI_API_KEY` — ключ выбранного AI API (не отправляй его в чат и никому не показывай)

Необязательно:
- `AI_BASE_URL` — адрес OpenAI-совместимого API, по умолчанию `https://api.openai.com/v1`
- `AI_MODEL` — модель, по умолчанию `gpt-4o-mini`
- `MOD_LOG_CHANNEL_ID` — ID канала для логов модерации и анти-нюка

## Discord Developer Portal
В разделе Bot включи Privileged Gateway Intents:
- Server Members Intent
- Message Content Intent

Не выдавай боту Administrator. Нужны только соответствующие права:
View Channels, Send Messages, Read Message History, Embed Links, Manage Messages,
Moderate Members, View Audit Log, Kick Members, Ban Members.
Роль Ruby должна быть выше ролей участников, которых она модерирует.

## Render
Создай/оставь Web Service. Build command: `pip install -r requirements.txt`
Start command: `python main.py`
После добавления переменных окружения сделай Manual Deploy.

## Важно
- Slash-команды синхронизируются при запуске. Иногда Discord обновляет глобальные команды не мгновенно.
- Анти-нюк — базовый мониторинг подозрительных действий с уведомлениями, а не абсолютная защита. Он требует права View Audit Log и настроенного `MOD_LOG_CHANNEL_ID`.
- Анти-спам применяет тайм-аут при 6 сообщениях за 7 секунд.
- `/clear` очищает только сообщения, которые Discord разрешает удалять массово (обычно не старше 14 дней).
- Без `AI_API_KEY` Ruby сможет выполнять команды, но AI-общение работать не будет.
- Не вставляй токен или API-ключ в исходный код и не отправляй их другим людям.
