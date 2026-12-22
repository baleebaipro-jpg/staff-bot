"""RADI Hamyon (бот «XUPING Bonus TEST»): вход в кабинет без подписи Telegram — как clientauth.py у XUPING, но всё своё.

Кнопка «👛 Hamyon» нижнего меню открывает мини-приложение без initData — кабинет один раз просит номер (requestContact).
Проверяем подпись ответа токеном ERP_TEST_BOT_TOKEN; нет подписи — годится, если бот только что получил от этого человека
тот же номер. Номер есть в RADI ERP (компания RADI) — привязка erp_testbot.bind (erp_test_users) и токен сессии «rd:<токен>».
Таблицы, префикс и токен бота — отдельные от XUPING: вход RADI не открывает XUPING Hamyon и наоборот.
"""
import hashlib
import hmac
import json
import secrets
import time
from datetime import timedelta
from urllib.parse import parse_qsl

import core
import erp_testbot

SESSION_DAYS = 180
SEEN_SECONDS = 300  # номер, присланный в бот, годится для входа 5 минут
PREFIX = "rd:"


def init() -> None:
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS erp_test_sessions(token TEXT PRIMARY KEY, user_id INTEGER, "
                  "created_at TEXT, last_seen TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS erp_test_contact_seen(user_id INTEGER PRIMARY KEY, phone TEXT, at REAL)")


def _digits(p) -> str:
    return "".join(ch for ch in str(p or "") if ch.isdigit())


def contact_seen(uid: int, phone: str) -> None:
    """Бот получил от человека его собственный номер (контакт) — запомнить на несколько минут."""
    init()
    with core.db() as c:
        c.execute("INSERT OR REPLACE INTO erp_test_contact_seen(user_id, phone, at) VALUES(?, ?, ?)",
                  (int(uid), _digits(phone), time.time()))


def register(uid: int, phone: str) -> bool:
    """Номер есть у компании RADI — привязать (язык не меняется, новому — узбекский). Уже привязан раньше — тоже True."""
    u = erp_testbot._user(uid)
    return erp_testbot.bind(uid, phone, (u or {}).get("lang") or "uz") is not None or bool(u)


def _signed(pairs: dict, received: str) -> bool:
    token = erp_testbot.TOKEN
    if not token or not received:
        return False
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    return hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), received)


def login(response: str):
    """Ответ requestContact («contact=…&auth_date=…&hash=…») → (uid, token) или (None, причина: bad / sign / not_client)."""
    init()
    pairs = dict(parse_qsl(str(response or ""), keep_blank_values=True))
    received = pairs.pop("hash", None)
    try:
        contact = json.loads(pairs.get("contact") or "{}")
        uid = int(contact.get("user_id") or 0)
        phone = _digits(contact.get("phone_number"))
        fresh = time.time() - int(pairs.get("auth_date") or 0) < 3600
    except (ValueError, TypeError, AttributeError):
        return None, "bad"
    if not uid or len(phone) < 9:
        return None, "bad"
    ok = fresh and _signed(pairs, received)
    if not ok:  # подпись не сошлась — годится, если бот только что получил от этого человека тот же номер
        with core.db() as c:
            r = c.execute("SELECT phone, at FROM erp_test_contact_seen WHERE user_id=?", (uid,)).fetchone()
        ok = bool(r and r["phone"].endswith(phone[-9:]) and time.time() - r["at"] < SEEN_SECONDS)
    if not ok:
        return None, "sign"
    if not register(uid, phone):
        return None, "not_client"
    token = secrets.token_urlsafe(32)
    now = core.now().strftime(core.FMT)
    with core.db() as c:
        c.execute("INSERT INTO erp_test_sessions(token, user_id, created_at, last_seen) VALUES(?, ?, ?, ?)", (token, uid, now, now))
    return uid, token


def session_user(auth: str):
    """«rd:<токен>» → id клиента (или None: нет такого входа, старый, клиент не привязан)."""
    s = str(auth or "")
    if not s.startswith(PREFIX) or len(s) == len(PREFIX):
        return None
    token = s[len(PREFIX):]
    init()
    with core.db() as c:
        r = c.execute("SELECT user_id, last_seen FROM erp_test_sessions WHERE token=?", (token,)).fetchone()
        if not r:
            return None
        if r["last_seen"] < (core.now() - timedelta(days=SESSION_DAYS)).strftime(core.FMT):
            c.execute("DELETE FROM erp_test_sessions WHERE token=?", (token,))
            return None
        if not c.execute("SELECT 1 FROM erp_test_users WHERE user_id=?", (r["user_id"],)).fetchone():
            return None
        c.execute("UPDATE erp_test_sessions SET last_seen=? WHERE token=?", (core.now().strftime(core.FMT), token))
    return r["user_id"]
