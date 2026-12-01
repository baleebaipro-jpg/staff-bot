"""Квитанции о доставке: менеджер выбирает клиента и прикладывает фото квитанции (почта / курьер).
Клиент получает фото в боте XUPING Bonus и видит все свои квитанции в мини-приложении («🧾 Квитанции»).

Квитанция привязана к номеру телефона (последние 9 цифр): если клиент ещё не в боте —
она появится у него в приложении, как только он зарегистрируется с этим номером."""
import os
import re
import secrets

import config
import core
import i18n

DIR = os.path.join(config.DATA_DIR, "receipts")
MAX_BYTES = 5_000_000
NOTE_MAX = 300


def _tail(p) -> str:
    return re.sub(r"\D", "", str(p or ""))[-9:]


def _init():
    os.makedirs(DIR, exist_ok=True)
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS delivery_receipts("
                  "id INTEGER PRIMARY KEY, token TEXT UNIQUE, phone_tail TEXT, phone TEXT, user_id INTEGER, "
                  "client_name TEXT, note TEXT, by_uid INTEGER, created_at TEXT, sent INTEGER DEFAULT 0)")
        c.execute("CREATE INDEX IF NOT EXISTS delivery_receipts_tail ON delivery_receipts(phone_tail)")


_init()


def path_of(token: str):
    """Путь к фото по токену (токен — случайный, ссылку не угадать); None — нет такого."""
    if not re.fullmatch(r"[0-9a-f]{32}", token or ""):
        return None
    p = os.path.join(DIR, token + ".jpg")
    return p if os.path.exists(p) else None


def _bot_client(c, tail: str):
    return c.execute("SELECT * FROM clients WHERE phone IS NOT NULL AND "
                     "REPLACE(REPLACE(REPLACE(phone, ' ', ''), '-', ''), '+', '') LIKE ? "
                     "ORDER BY user_id DESC LIMIT 1", ("%" + tail,)).fetchone()


def add(by_uid: int, phone: str, name: str, img: bytes, note: str = ""):
    """Менеджер добавил квитанцию. → (ok, msg)."""
    tail = _tail(phone)
    if len(tail) < 9:
        return False, "Выберите клиента с номером телефона."
    if not img.startswith(b"\xff\xd8\xff"):
        return False, "Прикрепите фото квитанции."
    if len(img) > MAX_BYTES:
        return False, "Фото слишком большое."
    note = str(note or "").strip()[:NOTE_MAX]
    token = secrets.token_hex(16)
    path = os.path.join(DIR, token + ".jpg")
    with open(path, "wb") as f:
        f.write(img)
    with core.db() as c:
        cl = _bot_client(c, tail)
        cname = str(name or "").strip()[:120] or (core.client_full_name(dict(cl)) if cl else "")
        uid = cl["user_id"] if cl else None
        c.execute("INSERT INTO delivery_receipts(token, phone_tail, phone, user_id, client_name, note, by_uid, created_at, sent) "
                  "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (token, tail, str(phone or "")[:32], uid, cname, note, by_uid, core.now().strftime(core.FMT), int(bool(uid))))
        if uid:  # клиент в боте — сразу шлём фото через бот клиентов
            text = i18n.t(cl["lang"], "receipt_new") + (f"\n\n💬 {note}" if note else "")
            c.execute("INSERT INTO outbox(chat_id, text, photo, via) VALUES(?, ?, ?, 'client')", (uid, text, path))
    who = cname or ("+998" + tail)
    if uid:
        return True, f"🧾 Квитанция отправлена клиенту {who} ✅"
    return True, (f"🧾 Квитанция сохранена ({who}). Клиента пока нет в боте XUPING Bonus — "
                  "увидит её в приложении после регистрации.")


def _row(r, staff=False, me=None) -> dict:
    d = {"id": r["id"], "url": f"/receipt/{r['token']}.jpg", "date": r["created_at"][:16], "note": r["note"] or ""}
    if staff:
        d.update(client=r["client_name"] or "", phone=r["phone"] or "", in_bot=bool(r["user_id"]),
                 by=core.name(r["by_uid"]) if r["by_uid"] else "", mine=bool(me and r["by_uid"] == me))
    return d


def for_client(uid: int) -> list:
    """Квитанции клиента: по его id в боте и по номеру телефона."""
    cl = core.get_client(uid) or {}
    tail = _tail(cl.get("phone"))
    with core.db() as c:
        if len(tail) == 9:
            rows = c.execute("SELECT * FROM delivery_receipts WHERE user_id=? OR phone_tail=? ORDER BY id DESC LIMIT 200",
                             (uid, tail)).fetchall()
        else:
            rows = c.execute("SELECT * FROM delivery_receipts WHERE user_id=? ORDER BY id DESC LIMIT 200", (uid,)).fetchall()
    return [_row(r) for r in rows]


def count_for_client(uid: int) -> int:
    return len(for_client(uid))


def recent(me: int = None, limit: int = 50) -> list:
    """Последние квитанции — для менеджеров и руководителя."""
    with core.db() as c:
        rows = c.execute("SELECT * FROM delivery_receipts ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [_row(r, staff=True, me=me) for r in rows]


def delete(rid: int, uid: int):
    """Удалить квитанцию: руководитель — любую, менеджер — свою за последние 24 часа."""
    with core.db() as c:
        r = c.execute("SELECT * FROM delivery_receipts WHERE id=?", (rid,)).fetchone()
        if not r:
            return False, "Квитанция не найдена."
        if not core.is_admin(uid):
            fresh = (core.now() - core.parse(r["created_at"])).total_seconds() < 86400
            if r["by_uid"] != uid or not fresh:
                return False, "Удалить может руководитель (или вы — свою, в течение суток)."
        c.execute("DELETE FROM delivery_receipts WHERE id=?", (rid,))
    p = path_of(r["token"])
    if p:
        try:
            os.remove(p)
        except OSError:
            pass
    return True, "🗑 Квитанция удалена"
