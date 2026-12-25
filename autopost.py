#!/usr/bin/env python3
"""
Автопостер «Твоя формула образа».

Каждые 15 минут GitHub Actions запускает этот скрипт. Он читает schedule.json,
находит посты, время которых уже наступило и которых ещё нет в posted.json,
публикует их в Instagram (официальный Instagram API) и Telegram (Bot API)
и записывает результат в posted.json.

Ключи берутся только из переменных окружения (GitHub → Settings → Secrets):
  TG_BOT_TOKEN      — токен бота из @BotFather
  TG_CHAT_ID        — канал, например @tvoya_formula_obraza
  IG_TOKEN_TVOYA    — ключ Instagram основной страницы
  IG_TOKEN_AZIZA    — ключ Instagram страницы azizarusso

Режимы:
  python autopost.py            — опубликовать то, чему пришло время
  python autopost.py --check    — только проверить ключи и расписание, ничего не публикуя
  python autopost.py --dry-run  — показать, что было бы опубликовано
"""
import json
import os
import sys
import time
from datetime import datetime, timezone

import requests

ROOT = os.path.dirname(os.path.abspath(__file__))
SCHEDULE = os.path.join(ROOT, "schedule.json")
POSTED = os.path.join(ROOT, "posted.json")
KEYWORDS = os.path.join(ROOT, "keywords.json")
REPLIED = os.path.join(ROOT, "replied.json")

REPO = os.environ.get("GITHUB_REPOSITORY", "postivanpetrov1988/formula-autopost")
BRANCH = os.environ.get("GITHUB_REF_NAME", "main")
RAW = f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/"

IG_BASE = os.environ.get("IG_API_BASE", "https://graph.instagram.com")
TG_BASE = "https://api.telegram.org"

def env(name):
    # убираем случайные пробелы, переносы строк и кавычки, попавшие при копировании
    v = os.environ.get(name, "").strip().strip('"\'«»').strip()
    return "".join(v.split()) if name != "TG_CHAT_ID" else v


# Основной способ (новые приложения Meta): один ключ системного пользователя
# бизнес-портфолио — IG_TOKEN, работает через graph.facebook.com для обеих страниц.
# Запасной способ: отдельные ключи Instagram для каждой страницы (graph.instagram.com).
IG_SYSTEM_TOKEN = env("IG_TOKEN")
IG_TOKENS = {
    "tvoya": env("IG_TOKEN_TVOYA") or IG_SYSTEM_TOKEN,
    "aziza": env("IG_TOKEN_AZIZA") or IG_SYSTEM_TOKEN,
}
# ID профессиональных аккаунтов Instagram (не секрет, видны в Meta Business Suite)
IG_IDS = {
    "tvoya": "17841475689921474",   # @tvoya_formula_obraza
    "aziza": "17841415338940352",   # @azizarusso
}
# Страница Facebook, связанная с аккаунтом (нужна для директа через страницу).
# Если страницы здесь нет, скрипт ищет её сам через /me/accounts.
FB_PAGES = {
    "aziza": "849939528701257",     # AzizaRusso
    "tvoya": "1575343178984237",    # Твоя формула образа
}
FB_GRAPH = os.environ.get("FB_GRAPH_BASE", "https://graph.facebook.com/v25.0")
TG_TOKEN = env("TG_BOT_TOKEN")

if TG_TOKEN.lower().startswith("bot") and ":" in TG_TOKEN:
    TG_TOKEN = TG_TOKEN[3:]
TG_CHAT = env("TG_CHAT_ID")

# Не публиковать посты, которые опоздали больше чем на 6 часов (например, если
# GitHub долго не запускал задачу) — лучше пропустить, чем выйти ночью.
MAX_LATE_SEC = 6 * 3600


def log(*a):
    print(*a, flush=True)


def load(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def read_text(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8-sig") as f:
        return f.read().strip()


def url_of(rel):
    return RAW + "/".join(requests.utils.quote(p) for p in rel.split("/"))


# ---------------- Instagram ----------------

class IGError(Exception):
    pass


def ig_base(token):
    # ключ системного пользователя работает через graph.facebook.com,
    # ключ «входа через Instagram» (начинается с IG) — через graph.instagram.com
    return IG_BASE if token.startswith("IG") else FB_GRAPH


def ig_call(method, path, token, **params):
    params["access_token"] = token
    r = requests.request(method, f"{ig_base(token)}/{path}", data=params if method == "POST" else None,
                         params=params if method == "GET" else None, timeout=120)
    try:
        js = r.json()
    except ValueError:
        raise IGError(f"{r.status_code} {r.text[:300]}")
    if r.status_code >= 400 or "error" in js:
        err = js.get("error", {})
        extra = ", ".join(f"{k}={err[k]}" for k in ("type", "code", "error_subcode", "error_user_title", "error_user_msg", "is_transient")
                          if k in err)
        raise IGError(f"{r.status_code} {err.get('message', js)}" + (f" [{extra}]" if extra else ""))
    return js


def ig_user(token, account):
    if token.startswith("IG"):
        js = ig_call("GET", "me", token, fields="user_id,username")
        return js["user_id"], js.get("username", "")
    uid = IG_IDS[account]
    js = ig_call("GET", uid, token, fields="username")
    return uid, js.get("username", "")


def ig_wait(container_id, token, timeout=600):
    t0 = time.time()
    while True:
        js = ig_call("GET", container_id, token, fields="status_code,status")
        st = js.get("status_code")
        if st == "FINISHED":
            return
        if st in ("ERROR", "EXPIRED"):
            raise IGError(f"контейнер {container_id}: {js.get('status')}")
        if time.time() - t0 > timeout:
            raise IGError(f"контейнер {container_id} не готов за {timeout} с ({st})")
        time.sleep(10)


def ig_publish(post):
    token = IG_TOKENS.get(post["account"], "")
    if not token:
        raise IGError(f"нет ключа для аккаунта {post['account']}")
    uid, uname = ig_user(token, post["account"])
    caption = read_text(post["caption"]) if post.get("caption") else ""
    kind = post["type"]
    # Метка «Информация об ИИ» (is_ai_generated). По умолчанию ставим всем постам:
    # картинки и видео проекта созданы с помощью ИИ. Отключить для поста: "ai": false.
    ai = {"is_ai_generated": "true"} if post.get("ai", True) else {}
    if kind == "carousel":
        children = []
        for rel in post["media"]:
            js = ig_call("POST", f"{uid}/media", token, image_url=url_of(rel), is_carousel_item="true")
            children.append(js["id"])
        for c in children:
            ig_wait(c, token)
        js = ig_call("POST", f"{uid}/media", token, media_type="CAROUSEL",
                     children=",".join(children), caption=caption, **ai)
    elif kind == "image":
        js = ig_call("POST", f"{uid}/media", token, image_url=url_of(post["media"][0]), caption=caption, **ai)
    elif kind == "reel":
        extra = {}
        # Музыка из каталога Instagram (Instagram Audio API): "audio_id" в посте расписания.
        # audio_volume / video_volume — 1..100 (громкость трека и звука самого видео).
        if post.get("audio_id"):
            extra["audio_configuration"] = json.dumps({
                "audio_id": str(post["audio_id"]),
                "audio_volume": int(post.get("audio_volume", 100)),
                "video_volume": int(post.get("video_volume", 30)),
            })
        # Пробный рилс (trial reel): показывается только тем, кто не подписан.
        # "trial": "SS_PERFORMANCE" — Instagram сам покажет подписчикам, если зайдёт; "MANUAL" — вручную в приложении.
        if post.get("trial"):
            extra["trial_params"] = json.dumps({"graduation_strategy": post["trial"]})
        else:
            extra["share_to_feed"] = "true"
        js = ig_call("POST", f"{uid}/media", token, media_type="REELS",
                     video_url=url_of(post["media"][0]), caption=caption, **ai, **extra)
    else:
        raise IGError(f"неизвестный тип {kind}")
    container = js["id"]
    ig_wait(container, token, timeout=900)
    pub = ig_call("POST", f"{uid}/media_publish", token, creation_id=container)
    media_id = pub["id"]
    link = ""
    try:
        link = ig_call("GET", media_id, token, fields="permalink").get("permalink", "")
    except IGError:
        pass
    return {"instagram": uname, "media_id": media_id, "link": link}


# ---------------- Telegram ----------------

class TGError(Exception):
    pass


def tg(method, **payload):
    r = requests.post(f"{TG_BASE}/bot{TG_TOKEN}/{method}", json=payload, timeout=120)
    js = r.json()
    if not js.get("ok"):
        raise TGError(f"{method}: {js.get('description', js)}")
    return js["result"]


def tg_publish(post):
    if not TG_TOKEN or not TG_CHAT:
        raise TGError("нет TG_BOT_TOKEN или TG_CHAT_ID")
    text = read_text(post["caption"]) if post.get("caption") else ""
    media = post.get("media", [])
    ids = []
    if not media:
        res = tg("sendMessage", chat_id=TG_CHAT, text=text)
        return {"message_ids": [res["message_id"]]}
    fits = len(text) <= 1024
    if len(media) == 1:
        rel = media[0]
        method, field = ("sendVideo", "video") if rel.lower().endswith(".mp4") else ("sendPhoto", "photo")
        args = {"chat_id": TG_CHAT, field: url_of(rel)}
        if fits:
            args["caption"] = text
        ids.append(tg(method, **args)["message_id"])
    else:
        group = []
        for i, rel in enumerate(media[:10]):
            item = {"type": "video" if rel.lower().endswith(".mp4") else "photo", "media": url_of(rel)}
            if i == 0 and fits:
                item["caption"] = text
            group.append(item)
        ids += [m["message_id"] for m in tg("sendMediaGroup", chat_id=TG_CHAT, media=group)]
    if text and not fits:
        ids.append(tg("sendMessage", chat_id=TG_CHAT, text=text)["message_id"])
    poll = post.get("poll")
    if poll:
        # Опрос или викторина (угадайка) сразу после картинки
        args = {"chat_id": TG_CHAT, "question": poll["question"], "options": poll["options"],
                "is_anonymous": True}
        if "correct" in poll:
            args.update(type="quiz", correct_option_id=int(poll["correct"]))
            if poll.get("explanation"):
                args["explanation"] = poll["explanation"][:200]
        ids.append(tg("sendPoll", **args)["message_id"])
    if post.get("pin") and ids:
        # Закрепить первое сообщение поста (тихо, без уведомления подписчикам)
        try:
            tg("pinChatMessage", chat_id=TG_CHAT, message_id=ids[0], disable_notification=True)
            log(f"Telegram: пост закреплён (сообщение {ids[0]})")
        except TGError as e:
            log(f"Telegram: закрепить не получилось — {e}. Закрепите вручную.")
    return {"message_ids": ids}




# ---------------- Ответы на кодовые слова в комментариях ----------------

import random
import re

COMMENT_MAX_AGE_SEC = 7 * 24 * 3600   # Instagram разрешает личный ответ на комментарий 7 дней


def norm_words(text):
    t = (text or "").upper().replace("Ё", "Е")
    # латинские буквы-двойники → кириллица (ГAЙД, ЦBЕТ и т.п.)
    t = t.translate(str.maketrans("AEKMHOPCTXBY", "АЕКМНОРСТХВУ"))
    return set(re.findall(r"[А-ЯA-Z]+", t))


def match_keyword(text, keywords):
    words = norm_words(text)
    for kw in keywords:
        if kw.startswith("_"):
            continue
        if kw.upper().replace("Ё", "Е") in words:
            return kw
    return None


def ig_json_post(path, token, body):
    r = requests.post(f"{ig_base(token)}/{path}", params={"access_token": token}, json=body, timeout=60)
    js = r.json()
    if r.status_code >= 400 or "error" in js:
        raise IGError(f"{r.status_code} {js.get('error', {}).get('message', js)}")
    return js


def send_private_reply(acc, uid, token, comment_id, text):
    """Личное сообщение автору комментария (Private Replies). Пробуем новую схему
    (через аккаунт Instagram), затем старую (через связанную страницу Facebook)."""
    body = {"recipient": {"comment_id": comment_id}, "message": {"text": text}}
    errors = []
    try:
        return ig_json_post(f"{uid}/messages", token, body)
    except IGError as e:
        errors.append(f"через Instagram: {e}")
    # страница, связанная с этим аккаунтом Instagram: сначала ищем через /me/accounts
    candidates = []
    try:
        pages = ig_call("GET", "me/accounts", token,
                        fields="id,name,access_token,instagram_business_account", limit="50").get("data", [])
        for p in pages:
            if (p.get("instagram_business_account") or {}).get("id") == uid and p.get("access_token"):
                candidates.append((p["id"], p["access_token"]))
    except IGError as e:
        errors.append(f"список страниц: {e}")
    page = FB_PAGES.get(acc)
    if page and page not in [c[0] for c in candidates]:
        try:
            ptoken = ig_call("GET", page, token, fields="access_token").get("access_token")
            if ptoken:
                candidates.append((page, ptoken))
        except IGError as e:
            errors.append(f"страница {page}: {e}")
    for page_id, ptoken in candidates:
        try:
            return ig_json_post(f"{page_id}/messages", ptoken, body)
        except IGError as e:
            errors.append(f"через страницу {page_id}: {e}")
    raise IGError("; ".join(errors))


def process_comments(dry=False):
    cfg = load(KEYWORDS, None)
    if not cfg:
        return True
    site = cfg.get("site", "")
    kws = cfg.get("keywords", {})

    def dm_text(kw):
        t = kws[kw]
        while t.startswith("@"):          # ссылка на другое слово: "@ГАЙД"
            t = kws[t[1:]]
        return t.replace("{site}", site)

    replied = load(REPLIED, {})
    now = datetime.now(timezone.utc)
    ok = True
    seen_tokens = set()
    for acc, token in IG_TOKENS.items():
        n_media = n_comments = 0
        if not token:
            continue
        try:
            uid, uname = ig_user(token, acc)
            media = ig_call("GET", f"{uid}/media", token, fields="id,timestamp", limit="15").get("data", [])
        except Exception as e:
            log(f"Комментарии {acc}: не удалось получить посты — {e}")
            ok = False
            continue
        for m in media:
            try:
                ts = datetime.strptime(m["timestamp"], "%Y-%m-%dT%H:%M:%S%z")
            except Exception:
                continue
            if (now - ts).total_seconds() > COMMENT_MAX_AGE_SEC:
                continue
            n_media += 1
            try:
                comments = ig_call("GET", f"{m['id']}/comments", token,
                                   fields="id,text,timestamp,username", limit="50").get("data", [])
                n_comments += len(comments)
                if dry and os.environ.get("DEBUG_COMMENTS"):
                    for c in comments:
                        log(f"   [{acc}] пост {m['id']} {m.get('timestamp','')}: @{c.get('username')}: {(c.get('text') or '')[:40]!r}")
            except Exception as e:
                log(f"Комментарии {acc}: ошибка чтения — {e}")
                ok = False
                continue
            for c in comments:
                cid = c["id"]
                if cid in replied:
                    continue
                if (c.get("username") or "").lower() == (uname or "").lower():
                    continue          # свои комментарии не трогаем
                kw = match_keyword(c.get("text", ""), kws)
                if not kw:
                    continue
                try:
                    cts = datetime.strptime(c["timestamp"], "%Y-%m-%dT%H:%M:%S%z")
                    if (now - cts).total_seconds() > COMMENT_MAX_AGE_SEC:
                        continue
                except Exception:
                    pass
                log(f"Комментарий «{kw}» от @{c.get('username')} ({acc})")
                if dry:
                    continue
                rec = {"account": acc, "keyword": kw, "user": c.get("username"), "at": now.isoformat()}
                # тому же человеку то же слово в директ — не чаще раза в сутки
                recent = any(v.get("user") == c.get("username") and v.get("keyword") == kw and v.get("dm") == "ok"
                             and v.get("account") == acc
                             and (now - datetime.fromisoformat(v["at"])).total_seconds() < 24 * 3600
                             for v in replied.values() if isinstance(v, dict) and v.get("at"))
                try:
                    if recent:
                        rec["dm"] = "уже отправляли сегодня"
                        public = random.choice(cfg.get("public_replies") or ["Отправила в директ 💌"])
                        ig_call("POST", f"{cid}/replies", token, message=public)
                        rec["reply"] = public
                        replied[cid] = rec
                        save(REPLIED, replied)
                        continue
                    send_private_reply(acc, uid, token, cid, dm_text(kw))
                    rec["dm"] = "ok"
                    public = random.choice(cfg.get("public_replies") or ["Отправила в директ 💌"])
                except Exception as e:
                    rec["dm"] = f"ошибка: {e}"
                    log(f"  директ не отправлен: {e}")
                    public = random.choice(cfg.get("fallback_replies") or ["Ссылка в шапке профиля 👆"])
                try:
                    ig_call("POST", f"{cid}/replies", token, message=public)
                    rec["reply"] = public
                except Exception as e:
                    rec["reply"] = f"ошибка: {e}"
                    log(f"  ответ под комментарием не отправлен: {e}")
                    ok = False
                if rec.get("dm") != "ok" and str(rec.get("reply", "")).startswith("ошибка"):
                    continue   # ничего не получилось — попробуем снова при следующем запуске
                replied[cid] = rec
                save(REPLIED, replied)
        if dry:
            log(f"Комментарии {acc}: просмотрено постов за 7 дней — {n_media}, комментариев — {n_comments}")
    return ok


# ---------------- main ----------------

def parse_when(s):
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        raise ValueError(f"у времени нет часового пояса: {s}")
    return dt


def check():
    ok = True
    for acc, token in IG_TOKENS.items():
        if not token:
            log(f"Instagram {acc}: ключ не задан")
            continue
        try:
            uid, uname = ig_user(token, acc)
            log(f"Instagram {acc}: OK — @{uname} (id {uid})")
        except Exception as e:
            ok = False
            log(f"Instagram {acc}: ОШИБКА — {e}")
    if TG_TOKEN:
        try:
            shape = "похож на ключ" if (":" in TG_TOKEN and TG_TOKEN.split(":")[0].isdigit()) else "НЕ похож на ключ бота (должно быть число:буквы)"
            log(f"Telegram ключ: длина {len(TG_TOKEN)}, {shape}")
            me = tg("getMe")
            log(f"Telegram бот: OK — @{me.get('username')}")
            if TG_CHAT:
                chat = tg("getChat", chat_id=TG_CHAT)
                log(f"Telegram канал: OK — {chat.get('title')}")
                try:
                    mem = tg("getChatMember", chat_id=TG_CHAT, user_id=me["id"])
                except TGError:
                    mem = {"status": "не администратор"}
                can = mem.get("status") == "administrator" and mem.get("can_post_messages", False)
                if can:
                    log("Telegram: бот — администратор канала, публиковать может")
                    log(f"Telegram: закреплять (право «Изменение сообщений») — {'да' if mem.get('can_edit_messages') else 'НЕТ'}; "
                        f"удалять чужие сообщения — {'да' if mem.get('can_delete_messages') else 'НЕТ'}")
                else:
                    ok = False
                    log(f"Telegram: бот НЕ может публиковать (статус {mem.get('status')}) — сделайте его администратором с правом «Публикация сообщений»")
        except Exception as e:
            ok = False
            log(f"Telegram: ОШИБКА — {e}")
    else:
        log("Telegram: ключ не задан")
    sched = load(SCHEDULE, [])
    posted = load(POSTED, {})
    ids = set()
    for p in sched:
        if p["id"] in ids:
            ok = False
            log(f"повтор id: {p['id']}")
        ids.add(p["id"])
        parse_when(p["when"])
        for rel in p.get("media", []):
            if not os.path.exists(os.path.join(ROOT, rel)):
                ok = False
                log(f"{p['id']}: нет файла {rel}")
        if p.get("caption") and not os.path.exists(os.path.join(ROOT, p["caption"])):
            ok = False
            log(f"{p['id']}: нет текста {p['caption']}")
    left = [p for p in sched if p["id"] not in posted]
    log(f"В расписании {len(sched)} постов, ждут публикации {len(left)}.")
    for p in sorted(left, key=lambda p: parse_when(p["when"])):
        log(f"  {p['when']}  {p['platform']:9} {p.get('account', ''):6} {p['id']}")
    return ok


def run(dry=False):
    if not dry:
        notify_register()
    sched = load(SCHEDULE, [])
    posted = load(POSTED, {})
    now = datetime.now(timezone.utc)
    failures = 0
    due = sorted((p for p in sched if p["id"] not in posted and parse_when(p["when"]) <= now),
                 key=lambda p: parse_when(p["when"]))
    # Однократная сверка названия для Reels Азизы. Только метаданные каталога.
    if not dry and not due and now < datetime.fromisoformat("2026-12-25T20:00:00+00:00") and any(
        p["id"] == "2026-12-26-1200-ig-aziza-reel-light-dark" and not p.get("audio_id")
        and p["id"] not in posted for p in sched
    ):
        try:
            key = IG_TOKENS["aziza"]
            uid, _ = ig_user(key, "aziza")
            for query in ("Margaret (feat. Bleachers)", "Bleachers", "Margaret Lana Del Rey", "Margaret", "Lana Del Rey", ""):
                data = ig_call("GET", "ig_audio", key, user_id=uid, audio_type="music", **({"search_query": query} if query else {}))
                rows = data.get("audio") or data.get("data") or []
                log("Aziza catalog:", query, len(rows))
                for row in rows:
                    title = str(row.get("title", ""))
                    artist = str(row.get("display_artist") or row.get("ig_username", ""))
                    if row.get("audio_id") and (title or artist):
                        log("Aziza match:", str(row.get("audio_id", ""))[:30], title[:90], artist[:90], row.get("duration_in_ms"))
        except Exception as exc:
            log("Aziza catalog unavailable", type(exc).__name__)
    if not due:
        log("Публиковать пока нечего.")
    for p in due:
        late = (now - parse_when(p["when"])).total_seconds()
        if late > MAX_LATE_SEC:
            log(f"ПРОПУСК {p['id']}: опоздание {int(late // 60)} мин")
            posted[p["id"]] = {"skipped": "too late", "at": now.isoformat()}
            continue
        log(f"Публикую {p['id']} ({p['platform']})")
        if dry:
            continue
        try:
            if p["platform"] == "instagram":
                res = ig_publish(p)
            elif p["platform"] == "telegram":
                res = tg_publish(p)
            else:
                raise ValueError(f"неизвестная площадка {p['platform']}")
            res["at"] = datetime.now(timezone.utc).isoformat()
            posted[p["id"]] = res
            log(f"  готово: {res}")
            if p["platform"] == "instagram" and p.get("type") in ("carousel", "image"):
                notify_music(p, res)
        except Exception as e:
            if "5258005" in str(e):
                # Meta целиком заблокировала доступ приложения: ждём снятия блокировки,
                # пост остаётся в очереди, запуск не считаем ошибкой (без писем каждые 15 минут).
                log(f"  Meta временно блокирует доступ приложения (5258005) — пост ждёт: {e}")
            else:
                failures += 1
                log(f"  ОШИБКА: {e}")
        save(POSTED, posted)
    if not dry:
        save(POSTED, posted)
    try:
        comments_ok = process_comments(dry=dry)
    except Exception as e:
        log(f"Комментарии: ошибка — {e}")
        comments_ok = True   # не помечаем весь запуск ошибкой из-за комментариев
    return failures == 0


def probe():
    """Проверка права на публикацию без публикации: создаём неопубликованный
    контейнер с картинкой (он никому не виден и сам удаляется через 24 часа)."""
    ok = True
    sched = load(SCHEDULE, [])
    img = next((m for p in sched for m in p.get("media", []) if m.endswith(".jpg")), None)
    for acc, token in IG_TOKENS.items():
        if not token or not img:
            continue
        try:
            uid, uname = ig_user(token, acc)
            js = ig_call("POST", f"{uid}/media", token, image_url=url_of(img), is_ai_generated="true")
            ig_wait(js["id"], token, timeout=120)
            log(f"Instagram {acc}: право на публикацию есть (тестовый контейнер готов, НЕ опубликован)")
        except Exception as e:
            ok = False
            log(f"Instagram {acc}: публикация НЕ разрешена — {e}")
    return ok


# ---------------- Напоминания Юлии в личку от бота ----------------
# Юлия пишет боту /start → бот запоминает её чат и после публикации карусели
# присылает ссылку на пост и трек, который нужно добавить вручную.
# Репозиторий публичный, поэтому номер чата хранится зашифрованным ключом бота
# (в replied.json под ключом "_notify") и не попадает в логи.
import hashlib


def _keystream(nonce, n):
    key = hashlib.sha256(b"notify:" + TG_TOKEN.encode()).digest()
    out, i = b"", 0
    while len(out) < n:
        out += hashlib.sha256(key + nonce + i.to_bytes(4, "big")).digest()
        i += 1
    return out[:n]


def _enc(text):
    nonce = os.urandom(12)
    data = text.encode()
    return (nonce + bytes(a ^ b for a, b in zip(data, _keystream(nonce, len(data))))).hex()


def _dec(blob):
    raw = bytes.fromhex(blob)
    nonce, data = raw[:12], raw[12:]
    return bytes(a ^ b for a, b in zip(data, _keystream(nonce, len(data)))).decode()


def notify_chat():
    if not TG_TOKEN:
        return None
    blob = load(REPLIED, {}).get("_notify")
    if not blob:
        return None
    try:
        cid = _dec(blob)
    except Exception:
        return None
    print(f"::add-mask::{cid}")
    return cid


def notify_register():
    """Ищем /start в личке бота. Первый написавший становится получателем напоминаний."""
    if not TG_TOKEN:
        return
    try:
        ups = tg("getUpdates", allowed_updates=["message"], timeout=0)
    except Exception as e:
        log(f"Напоминания: getUpdates не удался — {e}")
        return
    if not ups:
        return
    replied = load(REPLIED, {})
    have = notify_chat()
    for u in ups:
        m = u.get("message") or {}
        chat = m.get("chat") or {}
        if chat.get("type") != "private" or not str(m.get("text", "")).startswith("/start"):
            continue
        cid = str(chat["id"])
        print(f"::add-mask::{cid}")
        if have and have != cid:
            log("Напоминания: /start от другого человека — пропускаю")
            continue
        if not have:
            replied["_notify"] = _enc(cid)
            save(REPLIED, replied)
            have = cid
            tg("sendMessage", chat_id=cid, text="Готово! После публикации каждой карусели или фото "
               "я пришлю сюда ссылку на пост и трек, который нужно добавить: ⋯ → Изменить → музыка.")
            log("Напоминания: получатель сохранён (номер чата скрыт)")
    try:
        tg("getUpdates", offset=ups[-1]["update_id"] + 1, timeout=0)
    except Exception:
        pass


def notify_music(post, res):
    cid = notify_chat()
    if not cid:
        return
    who = "Азиза" if post.get("account") == "aziza" else "Юлия"
    track = post.get("music") or "любой подходящий трек"
    text = (f"Опубликовано ({who}): {res.get('link', '')}\n\n"
            f"Добавьте музыку: откройте пост → ⋯ → Изменить → музыка.\nТрек: {track}")
    try:
        tg("sendMessage", chat_id=cid, text=text, disable_web_page_preview=True)
        log("  напоминание о музыке отправлено")
    except Exception as e:
        log(f"  напоминание не отправлено — {e}")


def probe_reels():
    """Проверка рилс с музыкой без публикации: создаём контейнер REELS с audio_configuration
    для ближайшего рилс каждого аккаунта и ждём обработки. Контейнер не публикуется и сам удаляется."""
    now = datetime.now(timezone.utc)
    done = set()
    for p in sorted(load(SCHEDULE, []), key=lambda x: x["when"]):
        if p.get("platform") != "instagram" or p.get("type") != "reel" or not p.get("audio_id"):
            continue
        acc = p.get("account")
        if acc in done or p["id"] in load(POSTED, {}):
            continue
        if parse_when(p["when"]) < now:
            continue
        token = IG_TOKENS.get(acc)
        if not token:
            continue
        done.add(acc)
        try:
            uid, _ = ig_user(token, acc)
            conf = json.dumps({"audio_id": str(p["audio_id"]), "audio_volume": int(p.get("audio_volume", 100)),
                               "video_volume": int(p.get("video_volume", 30))})
            js = ig_call("POST", f"{uid}/media", token, media_type="REELS", video_url=url_of(p["media"][0]),
                         caption="проверка", share_to_feed="true", is_ai_generated="true", audio_configuration=conf)
            ig_wait(js["id"], token, timeout=300)
            log(f"Рилс с музыкой ({acc}, {p['id']}): контейнер готов — публикация пройдёт (не опубликован)")
        except Exception as e:
            log(f"Рилс с музыкой ({acc}, {p['id']}): ОШИБКА — {e}")
        try:
            js = ig_call("POST", f"{uid}/media", token, media_type="REELS", video_url=url_of(p["media"][0]),
                         caption="проверка пробного рилс", is_ai_generated="true",
                         trial_params=json.dumps({"graduation_strategy": "SS_PERFORMANCE"}))
            ig_wait(js["id"], token, timeout=300)
            log(f"Пробные рилс ({acc}): контейнер готов — доступны (не опубликован)")
        except Exception as e:
            log(f"Пробные рилс ({acc}): недоступны — {e}")


AUDIO_QUERIES = os.path.join(ROOT, "audio_queries.json")


def audio_search(token, uid, query=None, audio_type="music", limit=8):
    """Музыка из каталога Instagram, разрешённая для сторонних приложений (Instagram Audio API)."""
    params = {"audio_type": audio_type, "user_id": uid}
    if query:
        params["search_query"] = query
    js = ig_call("GET", "ig_audio", token, **params)
    items = (js.get("audio") or js.get("data") or [])[:limit]
    if os.environ.get("DEBUG_AUDIO"):
        log("    сырой ответ: " + json.dumps(js, ensure_ascii=False)[:600])
    for a in items:
        sec = int(a.get("duration_in_ms") or 0) // 1000
        log(f"    {a.get('audio_id')} | {a.get('title', '')} — "
            f"{a.get('display_artist') or a.get('ig_username', '')} | {sec} с | "
            f"{a.get('on_platform_audio_preview_link', '')}")
    if not items:
        log("    (пусто)")
    return items


def audio_probe():
    """Только чтение: проверяем, отдаёт ли API музыку для рилс, и ищем треки по audio_queries.json."""
    queries = load(AUDIO_QUERIES, [])
    for acc, token in IG_TOKENS.items():
        if not token or token.startswith("IG"):
            continue
        try:
            uid, uname = ig_user(token, acc)
            log(f"Музыка для рилс ({acc}): в тренде")
            audio_search(token, uid)

            for q in queries:
                log(f"Музыка ({acc}): поиск «{q}»")
                audio_search(token, uid, q)
        except Exception as e:
            log(f"Музыка ({acc}): API недоступен — {e}")
        break   # каталог одинаковый для обоих аккаунтов



if __name__ == "__main__":
    if "--comments-dry" in sys.argv:
        sys.exit(0 if process_comments(dry=True) else 1)
    if "--probe" in sys.argv:
        res = probe()
        probe_reels()
        sys.exit(0 if res else 1)
    if "--tg-delete" in sys.argv:
        # Удалить сообщения канала по номерам (только после «да» Юлии): --tg-delete 12,15
        raw = sys.argv[sys.argv.index("--tg-delete") + 1] if len(sys.argv) > sys.argv.index("--tg-delete") + 1 else ""
        nums = [int(x) for x in re.split(r"[ ,;]+", raw.strip()) if x.strip().isdigit()]
        if not nums:
            log("Нет номеров сообщений для удаления"); sys.exit(1)
        bad = 0
        for n in nums:
            try:
                tg("deleteMessage", chat_id=TG_CHAT, message_id=n)
                log(f"Telegram: сообщение {n} удалено")
            except TGError as e:
                bad += 1
                log(f"Telegram: сообщение {n} НЕ удалено — {e}")
        sys.exit(1 if bad else 0)
    if "--check" in sys.argv:
        notify_register()
        log("Напоминания о музыке: " + ("получатель есть" if notify_chat() else "получателя пока нет (нужно написать боту /start)"))
        sys.exit(0 if check() else 1)
    sys.exit(0 if run(dry="--dry-run" in sys.argv) else 1)
