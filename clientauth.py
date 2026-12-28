"""XUPING Bonus: вход в кабинет («👛 Hamyon») без подписи Telegram.

Кнопка нижнего меню (web_app) открывает мини-приложение без initData — Telegram не говорит, кто открыл.
Тогда кабинет один раз просит номер (WebApp.requestContact): Telegram сам присылает номер в бот и отдаёт
мини-приложению ответ с подписью. Проверяем подпись (как initData) — или, если подписи нет, что бот только что
получил от этого человека тот же номер. Дальше — токен сессии (в памяти телефона), повторно не спрашиваем.
В запросах кабинета токен идёт вместо initData строкой «cl:<токен>» (webapp.telegram_user_id, erp_testbot.check_any).
"""
import hashlib
import hmac
import json
import secrets
import time
from datetime import timedelta
from urllib.parse import parse_qsl

import config
import core

SESSION_DAYS = 180
SEEN_SECONDS = 300  # номер, присланный в бот, годится для входа 5 минут
PREFIX = "cl:"


def init() -> None:
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS client_sessions(token TEXT PRIMARY KEY, user_id INTEGER, "
                  "created_at TEXT, last_seen TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS client_contact_seen(user_id INTEGER PRIMARY KEY, phone TEXT, at REAL)")


def _digits(p) -> str:
    return "".join(ch for ch in str(p or "") if ch.isdigit())


def contact_seen(uid: int, phone: str) -> None:
    """Бот получил от человека его собственный номер (контакт) — запомнить на несколько минут."""
    init()
    with core.db() as c:
        c.execute("INSERT OR REPLACE INTO client_contact_seen(user_id, phone, at) VALUES(?, ?, ?)",
                  (int(uid), _digits(phone), time.time()))


def register(uid: int, phone: str, first_name: str = "", username: str = "") -> bool:
    """Регистрация через «👛 Hamyon» (без шагов в чате): номер есть в RADI ERP — имя и дата рождения оттуда, сразу «done».
    Уже зарегистрированный — True. Сотрудник / руководитель / пущенный по /invite — тоже пускаем (имя из Telegram).
    Номера в RADI ERP нет — False (в базу не пишем)."""
    cl = core.get_client(uid) or {}
    if cl.get("step") == "done" and cl.get("phone") and core.client_allowed(uid):
        return True
    found = core.erp_client(phone) if _digits(phone) else None
    special = core.employee(uid) or core.is_admin(uid) or uid in (core.flag_json("client_invited") or [])
    if not found and not special:
        return False
    core.save_client(uid, phone=phone, first_name=first_name or cl.get("first_name") or "", username=username or "")
    upd = {"lang": cl.get("lang") or "uz", "step": "done"}  # язык по умолчанию — узбекский (сменить: «🌐 Til» / кабинет)
    if found and (found.get("name") or "").strip():
        parts = found["name"].split()
        upd.update(first_name=parts[0], last_name=" ".join(parts[1:]) or None,
                   birth_date=found.get("birth") or cl.get("birth_date"))
    core.update_client(uid, **upd)
    return True


def _signed(pairs: dict, received: str) -> bool:
    token = getattr(config, "CLIENT_BOT_TOKEN", "") or ""
    if not token or not received:
        return False
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    return hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), received)


def login(response: str):
    """Ответ requestContact (строка «contact=…&auth_date=…&hash=…») → (uid, token) или (None, причина)."""
    init()
    pairs = dict(parse_qsl(str(response or ""), keep_blank_values=True))
    received = pairs.pop("hash", None)
    try:
        contact = json.loads(pairs.get("contact") or "{}")
        uid = int(contact.get("user_id") or 0)
    except (ValueError, TypeError):
        return None, "bad"
    if not uid:
        return None, "bad"
    ok = _signed(pairs, received) and time.time() - int(pairs.get("auth_date", 0) or 0) < 3600
    if not ok:  # подпись не сошлась — годится, если бот только что получил от этого человека тот же номер
        with core.db() as c:
            r = c.execute("SELECT phone, at FROM client_contact_seen WHERE user_id=?", (uid,)).fetchone()
        tail = _digits(contact.get("phone_number"))[-9:]
        ok = bool(r and tail and r["phone"].endswith(tail) and time.time() - r["at"] < SEEN_SECONDS)
    if not ok:
        return None, "sign"
    if not register(uid, contact.get("phone_number") or "", contact.get("first_name") or ""):
        return None, "not_client"
    token = secrets.token_urlsafe(32)
    now = core.now().strftime(core.FMT)
    with core.db() as c:
        c.execute("INSERT INTO client_sessions(token, user_id, created_at, last_seen) VALUES(?, ?, ?, ?)", (token, uid, now, now))
    return uid, token


def session_user(init_data: str):
    """«cl:<токен>» → id клиента (или None). Вышел из бота («Chiqish») или сессия старая — None."""
    s = str(init_data or "")
    if not s.startswith(PREFIX):
        return None
    token = s[len(PREFIX):]
    if not token:
        return None
    init()
    with core.db() as c:
        r = c.execute("SELECT user_id, last_seen FROM client_sessions WHERE token=?", (token,)).fetchone()
        if not r:
            return None
        if r["last_seen"] < (core.now() - timedelta(days=SESSION_DAYS)).strftime(core.FMT):
            c.execute("DELETE FROM client_sessions WHERE token=?", (token,))
            return None
        if (core.get_client(r["user_id"]) or {}).get("step") != "done":
            return None
        c.execute("UPDATE client_sessions SET last_seen=? WHERE token=?", (core.now().strftime(core.FMT), token))
    return r["user_id"]
