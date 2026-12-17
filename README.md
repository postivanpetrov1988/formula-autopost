# formula-autopost

Автопубликация постов «Твоя формула образа» в Instagram (@tvoya_formula_obraza, @azizarusso) и Telegram-канал.

**Как работает:** каждые 15 минут GitHub запускает `autopost.py`. Скрипт смотрит `schedule.json`, публикует посты, время которых пришло, и отмечает их в `posted.json`.

**Что где лежит**
- `schedule.json` — расписание: когда, куда, какие картинки и какой текст.
- `media/` — картинки и видео постов.
- `texts/` — подписи к постам.
- `posted.json` — что уже вышло (заполняется само).

**Ключи** хранятся только в Settings → Secrets and variables → Actions:
`TG_BOT_TOKEN`, `TG_CHAT_ID`, `IG_TOKEN` (ключ системного пользователя для обеих страниц; запасной вариант — `IG_TOKEN_TVOYA` и `IG_TOKEN_AZIZA`). В файлах репозитория ключей нет.

**Проверка без публикации:** Actions → «Автопостинг» → Run workflow → mode = check.

**Остановить всё:** Actions → «Автопостинг» → ⋯ → Disable workflow.
