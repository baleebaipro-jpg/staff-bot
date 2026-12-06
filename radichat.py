"""RADI Chat (веб): вход по логину/паролю, реальные переписки менеджера / руководителя.

- Менеджер входит логином/паролем (теми, что руководитель задаёт в кабинете) → видит ТОЛЬКО свои чаты,
  не может отправлять ссылки / @юзернеймы / номера.
- Руководитель входит своим логином/паролем (задаётся в кабинете) → видит ВСЕ чаты, без ограничений.
Переиспользует crm.py (чаты/сообщения/отправка) и msgr.py (логины, воронки/этапы, карточка BILLZ, белый список).
"""
import hashlib
import re
import secrets
import time

import core
import crm
import msgr

_fails: dict = {}  # ip -> [timestamps попыток входа]

# те же запреты, что в приложении (RadiContacts): ссылки, @юзернеймы, номера
_USERNAME = re.compile(r"(?<![A-Za-z0-9_.])@([A-Za-z][A-Za-z0-9_]{3,31})")
_LINK = re.compile(r"(?i)(?:https?://|www\.|t\.me/|telegram\.me/|instagram\.com|wa\.me|whatsapp|vk\.com|tiktok\.com|"
                   r"facebook\.com|fb\.me|t\.me|tg://)")
_DIGITS = re.compile(r"\+?\d[\d\s\-().]{7,}\d")


def init() -> None:
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS rc_sessions(token TEXT PRIMARY KEY, staff_uid INTEGER, is_owner INTEGER, "
                  "name TEXT, created_at TEXT, last_seen TEXT)")


def _now() -> str:
    return core.now().strftime(core.FMT)


# ---------- веб-логин/пароль руководителя (хранится в msgr_kv) ----------

def _kv_get(k: str) -> str:
    with core.db() as c:
        r = c.execute("SELECT value FROM msgr_kv WHERE key=?", (k,)).fetchone()
    return (r["value"] if r else "") or ""


def _kv_set(k: str, v: str) -> None:
    with core.db() as c:
        c.execute("INSERT INTO msgr_kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))


def owner_login_name() -> str:
    return _kv_get("rc_owner_login")


def set_owner(login: str, password: str = "") -> dict:
    """Руководитель задаёт себе логин/пароль для входа в веб-RADI Chat."""
    login = (login or "").strip().lower()[:40]
    if not login:
        return {"ok": False, "error": "Введите логин руководителя."}
    if not login.replace("_", "").isalnum() or not login.isascii():
        return {"ok": False, "error": "Логин — латиница, цифры и _ (без пробелов)."}
    _kv_set("rc_owner_login", login)
    if password:
        salt = secrets.token_hex(16)
        _kv_set("rc_owner_salt", salt)
        _kv_set("rc_owner_phash", msgr._pwhash(password, salt))
    elif not _kv_get("rc_owner_phash"):
        return {"ok": False, "error": "Придумайте пароль."}
    return {"ok": True}


# ---------- вход / сессия ----------

def _tok_hash(t: str) -> str:
    return hashlib.sha256((t or "").encode()).hexdigest()


def login(login_: str, password: str, ip: str = "") -> dict:
    login_ = (login_ or "").strip().lower()[:40]
    now = time.time()
    f = [t for t in _fails.get(ip, []) if now - t < 3600]
    if len(f) >= 12:
        return {"ok": False, "error": "Слишком много попыток. Попробуйте через час."}
    is_owner, staff_uid, name = 0, 0, ""
    ol = _kv_get("rc_owner_login")
    if (ol and login_ == ol and _kv_get("rc_owner_phash")
            and msgr._pwhash(password or "", _kv_get("rc_owner_salt")) == _kv_get("rc_owner_phash")):
        is_owner, name = 1, "Руководитель"
    else:
        with core.db() as c:
            r = c.execute("SELECT * FROM msgr_logins WHERE login=?", (login_,)).fetchone()
        if r and msgr._pwhash(password or "", r["salt"]) == r["pass_hash"]:
            staff_uid, name = r["staff_uid"], core.name(r["staff_uid"])
        else:
            _fails[ip] = f + [now]
            return {"ok": False, "error": "Неверный логин или пароль."}
    token = secrets.token_urlsafe(32)
    with core.db() as c:
        c.execute("INSERT INTO rc_sessions(token, staff_uid, is_owner, name, created_at, last_seen) VALUES(?, ?, ?, ?, ?, ?)",
                  (_tok_hash(token), staff_uid, is_owner, name, _now(), _now()))
    return {"ok": True, "token": token, "role": "owner" if is_owner else "manager", "name": name}


def session(token: str):
    if not token:
        return None
    with core.db() as c:
        r = c.execute("SELECT * FROM rc_sessions WHERE token=?", (_tok_hash(token),)).fetchone()
        if not r:
            return None
        c.execute("UPDATE rc_sessions SET last_seen=? WHERE token=?", (_now(), _tok_hash(token)))
    return {"staff_uid": r["staff_uid"], "is_owner": bool(r["is_owner"]), "name": r["name"]}


def logout(token: str) -> None:
    with core.db() as c:
        c.execute("DELETE FROM rc_sessions WHERE token=?", (_tok_hash(token),))


# ---------- данные с разграничением доступа ----------

def _asg_uid(sess: dict) -> int:
    """Чей уровень воронок/этапов: руководитель — общий (0), менеджер — свой."""
    return 0 if sess["is_owner"] else int(sess["staff_uid"] or 0)


def _can_see(sess: dict, peer: int) -> bool:
    if sess["is_owner"]:
        return True
    return msgr.owner_of(int(peer)) == sess["staff_uid"]


def _forbidden(text: str):
    """Для менеджера: нашли ссылку/@юзернейм/номер (кроме белого списка) — вернуть фрагмент, иначе None."""
    t = text or ""
    wl = set()
    try:
        wl = {str(x).strip().lower() for x in (msgr.settings().get("whitelist") or [])}
    except Exception:  # noqa: BLE001
        wl = set()
    m = _USERNAME.search(t)
    if m and ("@" + m.group(1).lower()) not in wl and m.group(1).lower() not in wl:
        return m.group(0)
    m = _LINK.search(t)
    if m:
        frag = t[m.start():m.start() + 40]
        if not any(w and w in t.lower() for w in wl):
            return frag
    m = _DIGITS.search(t)
    if m:
        digits = re.sub(r"\D", "", m.group(0))
        if len(digits) >= 9 and digits[-9:] not in {re.sub(r'\D', '', w)[-9:] for w in wl if re.sub(r'\D', '', w)}:
            return m.group(0).strip()
    return None


def chats(sess: dict, q: str = "", only: str = "") -> dict:
    allc = crm.chats("", q, only)
    if not sess["is_owner"]:
        me = sess["staff_uid"]
        allc = [c for c in allc if msgr.owner_of(c["chat"]) == me]
    u = _asg_uid(sess)
    return {"ok": True, "chats": allc, "role": "owner" if sess["is_owner"] else "manager", "name": sess["name"],
            "funnels": msgr.funnels(), "stages": msgr.stages_all(),
            "chat_funnels": msgr.chat_funnels(u), "chat_stages": msgr.chat_stages(u)}


def messages(sess: dict, conn: str, chat: int, before: int = 0) -> dict:
    if not _can_see(sess, chat):
        return {"ok": False, "error": "Этот чат вам не назначен.", "items": []}
    return dict(crm.messages(conn, int(chat), before), ok=True)


def send(sess: dict, conn: str, chat: int, text: str = "", photo: bytes = b"") -> tuple:
    if not _can_see(sess, chat):
        return False, "Этот чат вам не назначен."
    if not sess["is_owner"]:
        v = _forbidden(text)
        if v:
            return False, "🚫 Нельзя отправлять ссылки, @юзернеймы и номера: «" + v + "»"
    uid = int(sess["staff_uid"] or 0)
    return crm.send(uid, conn, int(chat), text, photo)


def card(sess: dict, tg_id: int, phone: str = "") -> dict:
    if not _can_see(sess, tg_id):
        return {"found": False, "error": "Нет доступа."}
    return msgr.card(int(tg_id), phone)


def assign_state(sess: dict) -> dict:
    u = _asg_uid(sess)
    return {"funnels": msgr.funnels(), "stages": msgr.stages_all(),
            "chat_funnels": msgr.chat_funnels(u), "chat_stages": msgr.chat_stages(u)}


def move_funnel(sess: dict, peer: int, funnel: int) -> dict:
    if not _can_see(sess, peer):
        return {"ok": False, "error": "Нет доступа."}
    msgr._set_chat(_asg_uid(sess), int(peer), funnel, 1)
    return dict(assign_state(sess), ok=True)


def move_stage(sess: dict, peer: int, stage: int) -> dict:
    if not _can_see(sess, peer):
        return {"ok": False, "error": "Нет доступа."}
    u = _asg_uid(sess)
    cur = msgr.chat_funnels(u).get(str(int(peer)), 1)
    msgr._set_chat(u, int(peer), cur, stage)
    return dict(assign_state(sess), ok=True)


def set_stages(sess: dict, funnel: int, names) -> dict:
    """Этапы задаёт только руководитель (общие для всех)."""
    if not sess["is_owner"]:
        return {"ok": False, "error": "Этапы меняет только руководитель."}
    r = msgr.set_stages(int(funnel or 1), names or [])
    return dict(assign_state(sess), ok=r.get("ok", True))
