#!/usr/bin/env python3
"""
HAFT Telegram-бот (этап 1).

Что умеет:
  • /start — согласие на обработку данных, приветствие, кнопка «Открыть HAFT»
  • отдельное согласие на рекламные рассылки (акции и новости), /unsubscribe — отписаться,
    /stop — удалить свои данные из базы бота
  • «Написать администратору» — выбор филиала и переход в его Telegram
  • любые сообщения клиентов — подсказка, куда написать администратору
  • для администраторов: /broadcast — рассылка всем подписчикам, /stats — число подписчиков,
    /cancel — отменить рассылку, /myid — узнать свой Telegram ID

Работает только на стандартной библиотеке Python 3.8+, ничего устанавливать не нужно.
Настройки — в файле .env рядом с этим файлом (см. env.example).
"""
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))


# ---------- настройки ----------
def load_env(path):
    env = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    env.update({k: v for k, v in os.environ.items() if k in (
        "BOT_TOKEN", "ADMIN_IDS", "WEBAPP_URL", "POLICY_URL", "CONSENT_URL", "ADS_CONSENT_URL",
        "TELEGRAM_API", "DB_PATH")})
    return env


ENV = load_env(os.path.join(HERE, ".env"))
TOKEN = ENV.get("BOT_TOKEN", "")
ADMIN_IDS = {int(x) for x in ENV.get("ADMIN_IDS", "").replace(" ", "").split(",") if x.strip().lstrip("-").isdigit()}
WEBAPP_URL = ENV.get("WEBAPP_URL", "")
POLICY_URL = ENV.get("POLICY_URL", "") or (WEBAPP_URL + "policy.html" if WEBAPP_URL else "")
CONSENT_URL = ENV.get("CONSENT_URL", "") or (WEBAPP_URL + "consent.html" if WEBAPP_URL else "")
ADS_URL = ENV.get("ADS_CONSENT_URL", "") or (WEBAPP_URL + "ads-consent.html" if WEBAPP_URL else "")
API_BASE = ENV.get("TELEGRAM_API", "https://api.telegram.org").rstrip("/")
DB_PATH = ENV.get("DB_PATH", os.path.join(HERE, "haft.db"))

BRANCHES = [
    ("Горьковская · Саблинская, 21", "haftbarbershopG"),
    ("Чернышевская · Чернышевского, 17", "haftbarbershop"),
]

WELCOME = (
    "Добро пожаловать в <b>HAFT</b> — мужские стрижки.\n\n"
    "Здесь можно:\n"
    "• записаться к мастеру в любом из двух филиалов\n"
    "• посмотреть цены и акции\n"
    "• написать администратору\n\n"
    "Сейчас действует скидка 10% на подарочные сертификаты от 7 000 ₽ "
    "по промокоду «ДЛЯ НЕГО»."
)
def link(url, text):
    return f'<a href="{url}">{text}</a>' if url else text


def consent_text():
    return (
        "Здравствуйте! Это бот барбершопа <b>HAFT</b>.\n\n"
        "Чтобы пользоваться ботом, нужно ваше согласие на обработку персональных данных: "
        "мы сохраним только ваше имя и Telegram ID.\n\n"
        f"{link(CONSENT_URL, 'Текст согласия')} · {link(POLICY_URL, 'Политика обработки данных')}"
    )


ADS_TEXT = (
    "Хотите получать от HAFT акции, новости и сообщения о свободных окнах?\n"
    "Пишем редко и только по делу. Отписаться можно в любой момент командой /unsubscribe."
)
CONTACT_TEXT = "Выберите филиал — откроется чат с администратором.\nОтвечаем ежедневно с 10:00 до 22:00."
FALLBACK_TEXT = (
    "Этот бот не читает сообщения. Чтобы задать вопрос, напишите администратору филиала — "
    "отвечаем ежедневно с 10:00 до 22:00."
)


# ---------- Telegram API ----------
class TgError(Exception):
    def __init__(self, code, desc, retry_after=None):
        super().__init__(f"{code}: {desc}")
        self.code, self.desc, self.retry_after = code, desc, retry_after


def api(method, _http_timeout=30, **params):
    data = json.dumps({k: v for k, v in params.items() if v is not None}).encode()
    req = urllib.request.Request(f"{API_BASE}/bot{TOKEN}/{method}", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=_http_timeout) as r:
            res = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            res = json.loads(e.read().decode())
        except Exception:
            raise TgError(e.code, str(e))
    if not res.get("ok"):
        ra = (res.get("parameters") or {}).get("retry_after")
        raise TgError(res.get("error_code"), res.get("description"), ra)
    return res["result"]


def send(chat_id, text, markup=None):
    return api("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
               reply_markup=markup, link_preview_options={"is_disabled": True})


def kb(rows):
    return {"inline_keyboard": rows}


def btn_webapp(text="Открыть HAFT", screen=None):
    if not WEBAPP_URL:
        return None
    url = WEBAPP_URL + (f"#{screen}" if screen else "")
    return {"text": text, "web_app": {"url": url}}


def main_menu():
    rows = []
    if WEBAPP_URL:
        rows.append([btn_webapp("Записаться", "book")])
        rows.append([btn_webapp("Цены", "prices"), btn_webapp("Акции", "promos")])
    rows.append([{"text": "Написать администратору", "callback_data": "contact"}])
    return kb(rows)


def contact_menu():
    return kb([[{"text": name, "url": f"https://t.me/{user}"}] for name, user in BRANCHES])


# ---------- база подписчиков ----------
_db_lock = threading.Lock()


def db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("""CREATE TABLE IF NOT EXISTS users(
        chat_id INTEGER PRIMARY KEY, first_name TEXT, username TEXT,
        joined_at TEXT, active INTEGER DEFAULT 1)""")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
    for col, typ in (("pd_consent_at", "TEXT"), ("ads", "INTEGER DEFAULT 0"), ("ads_consent_at", "TEXT")):
        if col not in cols:
            conn.execute(f"ALTER TABLE users ADD COLUMN {col} {typ}")
    conn.commit()
    return conn


DB = db()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def has_consent(uid):
    with _db_lock:
        return DB.execute("SELECT 1 FROM users WHERE chat_id=?", (uid,)).fetchone() is not None


def save_user(u):
    """Сохраняет человека — вызывается только после согласия на обработку данных."""
    with _db_lock:
        DB.execute("""INSERT INTO users(chat_id, first_name, username, joined_at, active, pd_consent_at)
                      VALUES(?,?,?,?,1,?)
                      ON CONFLICT(chat_id) DO UPDATE SET first_name=excluded.first_name,
                      username=excluded.username, active=1""",
                   (u["id"], u.get("first_name", ""), u.get("username", ""), now(), now()))
        DB.commit()


def touch_user(u):
    """Обновляет имя, только если человек уже дал согласие."""
    with _db_lock:
        DB.execute("UPDATE users SET first_name=?, username=?, active=1 WHERE chat_id=?",
                   (u.get("first_name", ""), u.get("username", ""), u["id"]))
        DB.commit()


def set_ads(uid, on):
    with _db_lock:
        DB.execute("UPDATE users SET ads=?, ads_consent_at=? WHERE chat_id=?",
                   (1 if on else 0, now() if on else None, uid))
        DB.commit()


def delete_user(uid):
    with _db_lock:
        DB.execute("DELETE FROM users WHERE chat_id=?", (uid,))
        DB.commit()


def set_inactive(chat_id):
    with _db_lock:
        DB.execute("UPDATE users SET active=0 WHERE chat_id=?", (chat_id,))
        DB.commit()


def active_ids():
    with _db_lock:
        return [r[0] for r in DB.execute("SELECT chat_id FROM users WHERE active=1 AND ads=1")]


def stats():
    with _db_lock:
        total = DB.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        active = DB.execute("SELECT COUNT(*) FROM users WHERE active=1").fetchone()[0]
        ads = DB.execute("SELECT COUNT(*) FROM users WHERE active=1 AND ads=1").fetchone()[0]
        week = DB.execute("SELECT COUNT(*) FROM users WHERE joined_at >= datetime('now','-7 days')").fetchone()[0]
    return total, active, ads, week


# ---------- рассылка ----------
pending = {}  # admin_id -> {"from_chat": id, "message_id": id}


def do_broadcast(admin_id, src, with_button):
    ids = active_ids()
    markup = kb([[btn_webapp("Открыть HAFT")]]) if (with_button and WEBAPP_URL) else None
    ok = fail = 0
    for cid in ids:
        for attempt in range(3):
            try:
                api("copyMessage", chat_id=cid, from_chat_id=src["from_chat"],
                    message_id=src["message_id"], reply_markup=markup)
                ok += 1
                break
            except TgError as e:
                if e.retry_after:
                    time.sleep(e.retry_after + 1)
                    continue
                if e.code in (400, 403):  # заблокировал бота / удалил аккаунт
                    set_inactive(cid)
                fail += 1
                break
            except Exception:
                time.sleep(2)
        time.sleep(0.05)  # не больше ~20 сообщений в секунду
    try:
        send(admin_id, f"Рассылка завершена.\nДоставлено: <b>{ok}</b>\nНе доставлено: {fail}")
    except Exception:
        pass


# ---------- обработка ----------
def is_admin(uid):
    return uid in ADMIN_IDS


def handle_message(m):
    chat = m["chat"]
    if chat.get("type") != "private":
        return
    uid = m["from"]["id"]
    text = (m.get("text") or "").strip()
    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""

    if cmd == "/start":
        if has_consent(uid):
            touch_user(m["from"])
            send(uid, WELCOME, main_menu())
        else:
            send(uid, consent_text(), kb([[{"text": "Даю согласие", "callback_data": "pd:yes"}]]))
        return
    if cmd == "/stop":
        delete_user(uid)
        pending.pop(uid, None)
        send(uid, "Ваши данные удалены из базы бота, рассылки отключены.\n"
                  "Вернуться можно в любой момент командой /start.")
        return
    if cmd == "/unsubscribe":
        if has_consent(uid):
            set_ads(uid, False)
        send(uid, "Вы отписались от акций и новостей. Подписаться снова — /subscribe")
        return
    if cmd == "/subscribe":
        if has_consent(uid):
            send(uid, ADS_TEXT, ads_menu())
        else:
            send(uid, consent_text(), kb([[{"text": "Даю согласие", "callback_data": "pd:yes"}]]))
        return
    if cmd == "/myid":
        send(uid, f"Ваш Telegram ID: <code>{uid}</code>")
        return
    if cmd in ("/contact", "/admin"):
        send(uid, CONTACT_TEXT, contact_menu())
        return

    if is_admin(uid):
        if cmd == "/stats":
            total, active, ads, week = stats()
            send(uid, f"Пользователей бота: <b>{total}</b>\n"
                      f"Активных (не заблокировали бота): {active}\n"
                      f"Подписаны на рассылки: <b>{ads}</b>\n"
                      f"Новых за 7 дней: {week}")
            return
        if cmd == "/broadcast":
            pending[uid] = {"waiting": True}
            send(uid, "Пришлите сообщение для рассылки: текст, фото с подписью или видео.\n"
                      "Я покажу предпросмотр перед отправкой. Отмена — /cancel")
            return
        if cmd == "/cancel":
            pending.pop(uid, None)
            send(uid, "Рассылка отменена.")
            return
        if pending.get(uid, {}).get("waiting") and not cmd:
            pending[uid] = {"from_chat": uid, "message_id": m["message_id"]}
            n = len(active_ids())
            send(uid, f"Предпросмотр выше. Отправить его <b>{n}</b> подписчикам рассылки?",
                 kb([[{"text": "Отправить с кнопкой «Открыть HAFT»", "callback_data": "bc:btn"}],
                     [{"text": "Отправить без кнопки", "callback_data": "bc:plain"}],
                     [{"text": "Отмена", "callback_data": "bc:cancel"}]]))
            return
        if cmd == "/help":
            send(uid, "/broadcast — рассылка\n/stats — подписчики\n/cancel — отменить\n/myid — ваш ID")
            return

    # любое другое сообщение от клиента — данные не сохраняем
    send(uid, FALLBACK_TEXT, contact_menu())


def ads_menu():
    rows = [[{"text": "Да, присылайте", "callback_data": "ads:yes"},
             {"text": "Нет, спасибо", "callback_data": "ads:no"}]]
    if ADS_URL:
        rows.append([{"text": "Текст согласия на рассылку", "url": ADS_URL}])
    return kb(rows)


def clear_buttons(q):
    msg = q.get("message") or {}
    try:
        api("editMessageReplyMarkup", chat_id=q["from"]["id"], message_id=msg.get("message_id"),
            reply_markup=kb([]))
    except Exception:
        pass


def handle_callback(q):
    uid = q["from"]["id"]
    data = q.get("data", "")
    api("answerCallbackQuery", callback_query_id=q["id"])
    if data == "contact":
        send(uid, CONTACT_TEXT, contact_menu())
        return
    if data == "pd:yes":
        clear_buttons(q)
        save_user(q["from"])
        send(uid, WELCOME, main_menu())
        send(uid, ADS_TEXT, ads_menu())
        return
    if data in ("ads:yes", "ads:no"):
        clear_buttons(q)
        if not has_consent(uid):
            return
        set_ads(uid, data == "ads:yes")
        send(uid, "Готово! Будем присылать акции и новости. Отписаться — /unsubscribe"
             if data == "ads:yes" else "Хорошо, рассылок не будет. Передумаете — /subscribe")
        return
    if data.startswith("bc:") and is_admin(uid):
        src = pending.pop(uid, None)
        msg = q.get("message") or {}
        try:
            api("editMessageReplyMarkup", chat_id=uid, message_id=msg.get("message_id"),
                reply_markup=kb([]))
        except Exception:
            pass
        if data == "bc:cancel" or not src or "message_id" not in src:
            send(uid, "Рассылка отменена.")
            return
        send(uid, "Начинаю рассылку… Сообщу, когда закончу.")
        threading.Thread(target=do_broadcast, args=(uid, src, data == "bc:btn"), daemon=True).start()


def setup():
    me = api("getMe")
    print(f"Бот @{me['username']} запущен", flush=True)
    api("setMyCommands", commands=[
        {"command": "start", "description": "Главное меню"},
        {"command": "contact", "description": "Написать администратору"},
        {"command": "unsubscribe", "description": "Отписаться от акций"},
        {"command": "stop", "description": "Удалить мои данные"},
    ])
    if ADMIN_IDS:
        for aid in ADMIN_IDS:
            try:
                api("setMyCommands", scope={"type": "chat", "chat_id": aid}, commands=[
                    {"command": "start", "description": "Главное меню"},
                    {"command": "broadcast", "description": "Рассылка подписчикам"},
                    {"command": "stats", "description": "Сколько подписчиков"},
                    {"command": "cancel", "description": "Отменить рассылку"},
                ])
            except TgError as e:
                print(f"Не удалось задать команды для админа {aid}: {e}", flush=True)
    if WEBAPP_URL:
        api("setChatMenuButton", menu_button={"type": "web_app", "text": "HAFT",
                                              "web_app": {"url": WEBAPP_URL}})


def run():
    if not TOKEN:
        sys.exit("Нет BOT_TOKEN. Заполните файл .env (см. env.example).")
    setup()
    offset = 0
    while True:
        try:
            updates = api("getUpdates", _http_timeout=70, timeout=50, offset=offset,
                          allowed_updates=["message", "callback_query"])
        except TgError as e:
            print(f"Ошибка Telegram: {e}", flush=True)
            time.sleep(e.retry_after or 5)
            continue
        except Exception as e:
            print(f"Нет связи: {e}", flush=True)
            time.sleep(5)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            try:
                if "message" in u:
                    handle_message(u["message"])
                elif "callback_query" in u:
                    handle_callback(u["callback_query"])
            except Exception as e:
                print(f"Ошибка при обработке: {e}", flush=True)


if __name__ == "__main__":
    run()
