"""ERP: слайдер рекламы в кабинете клиента (сейчас — тестовый бот «XUPING Bonus TEST»).

Картинки загружает владелец (Меню → Слайдер рекламы), хранятся в DATA_DIR/slides/<токен>.jpg, адрес /slide/<токен>.jpg.
У слайда — необязательная ссылка (пост в канале, товар), вкл / выкл, порядок.
"""
import os
import re
import secrets

import core

DIR = os.path.join(core._DATA_DIR, "slides")
MAX_BYTES = 4 * 1024 * 1024
MAX_SLIDES = 12


def init() -> None:
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS erp_slides(id INTEGER PRIMARY KEY, token TEXT UNIQUE, link TEXT, "
                  "active INTEGER DEFAULT 1, sort INTEGER DEFAULT 0, created_at TEXT)")


def slides(active_only=False) -> list:
    with core.db() as c:
        rows = c.execute("SELECT * FROM erp_slides" + (" WHERE active=1" if active_only else "") + " ORDER BY sort, id").fetchall()
    return [{"id": r["id"], "url": f"/slide/{r['token']}.jpg", "link": r["link"] or "", "active": bool(r["active"])} for r in rows]


def path(token: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,40}", str(token or "")):
        return None
    p = os.path.join(DIR, token + ".jpg")
    return p if os.path.exists(p) else None


def _link(v) -> str:
    v = str(v or "").strip()[:300]
    if v and not re.match(r"^https://", v):
        v = "https://" + v.removeprefix("http://") if "." in v else ""
    return v


def add(img: bytes, link: str = ""):
    if not img or len(img) > MAX_BYTES or not (img[:3] == b"\xff\xd8\xff" or img[:8] == b"\x89PNG\r\n\x1a\n"):
        return False, "Фото не подошло — выберите картинку (JPG / PNG) до 4 МБ."
    with core.db() as c:
        n = c.execute("SELECT COUNT(*), COALESCE(MAX(sort), 0) FROM erp_slides").fetchone()
    if n[0] >= MAX_SLIDES:
        return False, f"Не больше {MAX_SLIDES} слайдов — удалите лишние."
    os.makedirs(DIR, exist_ok=True)
    token = secrets.token_urlsafe(12)
    with open(os.path.join(DIR, token + ".jpg"), "wb") as f:
        f.write(img)
    with core.db() as c:
        c.execute("INSERT INTO erp_slides(token, link, sort, created_at) VALUES(?, ?, ?, ?)",
                  (token, _link(link), n[1] + 1, core.now().strftime(core.FMT)))
    return True, "🖼 Слайд добавлен"


def update(sid: int, d: dict):
    with core.db() as c:
        r = c.execute("SELECT * FROM erp_slides WHERE id=?", (int(sid),)).fetchone()
        if not r:
            return False, "Слайд не найден."
        if d.get("delete"):
            c.execute("DELETE FROM erp_slides WHERE id=?", (r["id"],))
            try:
                os.remove(os.path.join(DIR, r["token"] + ".jpg"))
            except OSError:
                pass
            return True, "Слайд удалён"
        if "active" in d:
            c.execute("UPDATE erp_slides SET active=? WHERE id=?", (int(bool(d["active"])), r["id"]))
        if "link" in d:
            c.execute("UPDATE erp_slides SET link=? WHERE id=?", (_link(d["link"]), r["id"]))
        if d.get("move") in ("up", "down"):
            ids = [x[0] for x in c.execute("SELECT id FROM erp_slides ORDER BY sort, id")]
            i = ids.index(r["id"])
            j = i - 1 if d["move"] == "up" else i + 1
            if 0 <= j < len(ids):
                ids[i], ids[j] = ids[j], ids[i]
            for k, x in enumerate(ids):
                c.execute("UPDATE erp_slides SET sort=? WHERE id=?", (k, x))
    return True, "Сохранено"
