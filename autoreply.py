"""Автоответы клиентам в рабочих аккаунтах (Telegram Business), без искусственного интеллекта.

Руководитель в кабинете (CRM → «🤖 Автоответы») пишет правила: слова → ответ, для каких аккаунтов.
Клиент пишет на рабочий аккаунт; если в его сообщении есть одно из слов правила — бот сразу отвечает
от имени этого аккаунта. Ничего не подошло — бот молчит, отвечает менеджер.

Защита от лишних ответов:
- одно правило одному клиенту — не чаще раза в REPEAT_HOURS часов;
- если менеджер сам писал этому клиенту последние ACTIVE_MINUTES минут — бот не вмешивается;
- на одно сообщение — максимум один ответ (первое подходящее правило сверху).
"""
import json
import logging
from datetime import timedelta

import core

REPEAT_HOURS = 6
ACTIVE_MINUTES = 15
BOT_SENDER = -1  # biz_messages.sent_by для автоответов (в CRM: «🤖 Автоответ»)


def init() -> None:
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS crm_autoreplies(id INTEGER PRIMARY KEY, words TEXT, text TEXT, "
                  "accounts TEXT DEFAULT '[]', enabled INTEGER DEFAULT 1, sort INTEGER DEFAULT 0, hits INTEGER DEFAULT 0, "
                  "last_at TEXT, created_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS crm_autoreply_log(id INTEGER PRIMARY KEY, rule_id INTEGER, conn_id TEXT, "
                  "chat_id INTEGER, at TEXT)")


def _norm(s: str) -> str:
    s = (s or "").lower().replace("ё", "е")
    for ch in "ʻʼ’‘`´":
        s = s.replace(ch, "'")
    return " ".join(s.split())


def _words(raw: str) -> list:
    out = []
    for w in (raw or "").replace("\n", ",").replace(";", ",").split(","):
        w = _norm(w)
        if w and w not in out:
            out.append(w)
    return out


def is_on() -> bool:
    v = core.flag_json("autoreply_on")
    return True if v is None else bool(v)


def set_on(on: bool) -> None:
    core.flag_json("autoreply_on", bool(on))


def rules() -> list:
    with core.db() as c:
        rows = c.execute("SELECT * FROM crm_autoreplies ORDER BY sort, id").fetchall()
    out = []
    for r in rows:
        try:
            acc = json.loads(r["accounts"] or "[]")
        except ValueError:
            acc = []
        out.append({"id": r["id"], "words": r["words"] or "", "text": r["text"] or "", "accounts": acc,
                    "enabled": bool(r["enabled"]), "hits": r["hits"] or 0, "last_at": r["last_at"] or ""})
    return out


def accounts() -> list:
    """Рабочие аккаунты для выбора в правиле: [{user_id, name}]."""
    import bizwatch
    with core.db() as c:
        rows = c.execute("SELECT * FROM biz_connections ORDER BY created_at").fetchall()
    seen, out = set(), []
    for r in rows:
        if r["user_id"] in seen:
            continue
        seen.add(r["user_id"])
        out.append({"user_id": r["user_id"], "name": bizwatch._owner_name(r), "enabled": bool(r["enabled"])})
    return out


def save(rid: int, words: str, text: str, accounts_: list, enabled: bool = True):
    words_l, text = _words(words), (text or "").strip()[:4000]
    if not words_l:
        return False, "Напишите хотя бы одно слово, на которое отвечать."
    if not text:
        return False, "Напишите текст ответа."
    acc = sorted({int(a) for a in (accounts_ or []) if str(a).lstrip("-").isdigit()})
    with core.db() as c:
        if rid:
            c.execute("UPDATE crm_autoreplies SET words=?, text=?, accounts=?, enabled=? WHERE id=?",
                      (", ".join(words_l), text, json.dumps(acc), int(bool(enabled)), rid))
        else:
            c.execute("INSERT INTO crm_autoreplies(words, text, accounts, enabled, sort, created_at) "
                      "VALUES(?, ?, ?, ?, (SELECT COALESCE(MAX(sort), 0) + 1 FROM crm_autoreplies), ?)",
                      (", ".join(words_l), text, json.dumps(acc), int(bool(enabled)), core.now().strftime(core.FMT)))
    return True, "Автоответ сохранён ✅"


def toggle(rid: int, enabled: bool):
    with core.db() as c:
        c.execute("UPDATE crm_autoreplies SET enabled=? WHERE id=?", (int(bool(enabled)), rid))
    return True, "Включён ✅" if enabled else "Выключен"


def delete(rid: int):
    with core.db() as c:
        c.execute("DELETE FROM crm_autoreplies WHERE id=?", (rid,))
    return True, "Автоответ удалён."


def match(text: str, owner_id=None):
    """Первое включённое правило, слово которого есть в тексте клиента (и подходит аккаунту)."""
    t = _norm(text)
    if not t:
        return None
    for r in rules():
        if not r["enabled"]:
            continue
        if r["accounts"] and owner_id is not None and owner_id not in r["accounts"]:
            continue
        if any(w in t for w in _words(r["words"])):
            return r
    return None


def test(text: str) -> dict:
    r = match(text)
    return {"rule": r} if r else {"rule": None}


def _first_name(chat_name: str) -> str:
    return (chat_name or "").split()[0] if chat_name else ""


def _blocked(c, rule_id: int, conn: str, chat: int) -> bool:
    now = core.now()
    since = (now - timedelta(hours=REPEAT_HOURS)).strftime(core.FMT)
    if c.execute("SELECT 1 FROM crm_autoreply_log WHERE rule_id=? AND conn_id=? AND chat_id=? AND at>? LIMIT 1",
                 (rule_id, conn, chat, since)).fetchone():
        return True
    active = (now - timedelta(minutes=ACTIVE_MINUTES)).strftime(core.FMT)
    return bool(c.execute("SELECT 1 FROM biz_messages WHERE conn_id=? AND chat_id=? AND outgoing=1 AND sent_at>? "
                          "AND COALESCE(sent_by, 0)<>? LIMIT 1", (conn, chat, active, BOT_SENDER)).fetchone())


async def handle(bot, m, owner_row, chat_name: str) -> None:
    """Вызывается из bizwatch на новое сообщение клиента. Ошибки только в лог — контроль переписок не ломаем."""
    try:
        if not is_on() or m.chat.type != "private":
            return
        text = m.text or m.caption or ""
        owner_id = owner_row["user_id"] if owner_row else None
        rule = match(text, owner_id)
        if not rule:
            return
        conn, chat = m.business_connection_id, m.chat.id
        with core.db() as c:
            if _blocked(c, rule["id"], conn, chat):
                return
        first = _first_name(chat_name)
        reply = rule["text"].replace("{имя}", first).replace("{ism}", first).replace("{name}", first)
        sent = await bot.send_message(chat, reply[:4096], business_connection_id=conn)
        t = core.now().strftime(core.FMT)
        import bizwatch
        with core.db() as c:
            c.execute("INSERT INTO crm_autoreply_log(rule_id, conn_id, chat_id, at) VALUES(?, ?, ?, ?)",
                      (rule["id"], conn, chat, t))
            c.execute("UPDATE crm_autoreplies SET hits=COALESCE(hits, 0)+1, last_at=? WHERE id=?", (t, rule["id"]))
            c.execute("INSERT INTO biz_messages(conn_id, chat_id, msg_id, chat_name, chat_username, from_id, from_name, "
                      "outgoing, kind, text, file_id, sent_at, edited, sent_by) VALUES(?, ?, ?, ?, ?, ?, ?, 1, 'text', ?, NULL, ?, 0, ?) "
                      "ON CONFLICT(conn_id, chat_id, msg_id) DO UPDATE SET sent_by=excluded.sent_by",
                      (conn, chat, sent.message_id, chat_name, m.chat.username or "", owner_id,
                       bizwatch._owner_name(owner_row), reply, t, BOT_SENDER))
            c.execute("DELETE FROM crm_autoreply_log WHERE at < ?", ((core.now() - timedelta(days=7)).strftime(core.FMT),))
        core.flag_json("autoreply_error", "")
    except Exception as e:  # noqa: BLE001
        logging.exception("Автоответ не отправлен")
        import crm
        core.flag_json("autoreply_error", f"{core.now():%d.%m %H:%M} — {crm._explain(str(e))}")


def last_error() -> str:
    return core.flag_json("autoreply_error") or ""
