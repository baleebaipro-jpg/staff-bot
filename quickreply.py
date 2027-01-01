"""RADI Chat — ⚡ быстрые ответы (как в Telegram Business): один набор на все рабочие номера.

Руководитель создаёт и меняет их в кабинете (RADI Chat → номер → «⚡ Быстрые ответы»), менеджеры в приложении
только отправляют: «/» в поле ввода или кнопка ⚡. Ответ — текст и/или файл: фото, видео, кружок, голосовое, документ.
Файлы — DATA_DIR/quick/<токен>.<расширение>, адрес /quick/<токен>.<расширение> (случайный токен).
"""
import os
import re
import secrets

import config
import core

DIR = os.path.join(config.DATA_DIR, "quick")
MAX_BYTES = 30 * 1024 * 1024  # 30 МБ на файл
MAX_ITEMS = 200
KINDS = {"text": "✍️ Текст", "photo": "🖼 Фото", "video": "🎬 Видео", "video_note": "⭕ Кружок",
         "voice": "🎤 Голосовое", "file": "📎 Файл"}
EXT = {"photo": {"jpg", "jpeg", "png", "heic", "webp"}, "video": {"mp4", "mov", "m4v"}, "video_note": {"mp4", "mov", "m4v"},
       "voice": {"ogg", "oga", "opus", "m4a", "mp3", "aac", "wav"}}


def init() -> None:
    os.makedirs(DIR, exist_ok=True)
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS msgr_quick(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, text TEXT, "
                  "kind TEXT, token TEXT, ext TEXT, fname TEXT, size INTEGER, pos INTEGER, at TEXT)")


def _name(v) -> str:
    """Короткое имя для «/»: латиница, кириллица, цифры и _ (как в Telegram Business)."""
    s = re.sub(r"[^\w]+", "_", str(v or "").strip().lstrip("/").lower()).strip("_")
    return s[:32]


def _row(r) -> dict:
    d = {"id": r["id"], "name": r["name"], "text": r["text"] or "", "kind": r["kind"] or "text",
         "fname": r["fname"] or "", "size": r["size"] or 0}
    d["url"] = f"/quick/{r['token']}.{r['ext']}" if r["token"] else ""
    return d


def items() -> list:
    init()
    with core.db() as c:
        return [_row(r) for r in c.execute("SELECT * FROM msgr_quick ORDER BY pos, id")]


def path_of(token: str, ext: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{32}", token or "") or not re.fullmatch(r"[0-9a-z]{1,5}", ext or ""):
        return ""
    init()
    with core.db() as c:
        if not c.execute("SELECT 1 FROM msgr_quick WHERE token=? AND ext=?", (token, ext)).fetchone():
            return ""
    p = os.path.join(DIR, f"{token}.{ext}")
    return p if os.path.exists(p) else ""


def save(qid: int, name: str, text: str, kind: str = "", data: bytes = None, fname: str = "", drop_file: bool = False):
    """Создать (qid=0) или изменить быстрый ответ. data — новый файл (или None — оставить как был). → (ok, msg, id)."""
    init()
    name, text = _name(name), str(text or "").strip()[:4096]
    if not name:
        return False, "Введите короткое имя, например privet (в чате: /privet).", 0
    fname = os.path.basename(str(fname or ""))[:120]
    ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
    ext = re.sub(r"[^0-9a-z]", "", ext)[:5]
    with core.db() as c:
        old = c.execute("SELECT * FROM msgr_quick WHERE id=?", (int(qid or 0),)).fetchone() if qid else None
        if qid and not old:
            return False, "Быстрый ответ не найден.", 0
        if c.execute("SELECT 1 FROM msgr_quick WHERE name=? AND id<>?", (name, int(qid or 0))).fetchone():
            return False, f"Имя /{name} уже занято — придумайте другое.", 0
        if not qid and c.execute("SELECT COUNT(*) FROM msgr_quick").fetchone()[0] >= MAX_ITEMS:
            return False, f"Не больше {MAX_ITEMS} быстрых ответов.", 0
    token = old["token"] if old else None
    kind_now = (old["kind"] if old else "text") or "text"
    ext_now, fname_now, size_now = (old["ext"], old["fname"], old["size"]) if old else ("", "", 0)
    if data is not None:
        kind = kind if kind in KINDS and kind != "text" else "file"
        if not data:
            return False, "Файл пустой.", 0
        if len(data) > MAX_BYTES:
            return False, "Файл больше 30 МБ.", 0
        if kind in EXT and ext not in EXT[kind]:
            return False, f"{KINDS[kind]}: нужен файл {', '.join(sorted(EXT[kind]))}.", 0
        if not ext:
            return False, "У файла нет расширения.", 0
        _drop(token, ext_now)
        token = secrets.token_hex(16)
        with open(os.path.join(DIR, f"{token}.{ext}"), "wb") as f:
            f.write(data)
        kind_now, ext_now, fname_now, size_now = kind, ext, fname, len(data)
    elif drop_file and token:
        _drop(token, ext_now)
        token, kind_now, ext_now, fname_now, size_now = None, "text", "", "", 0
    if not token and not text:
        return False, "Добавьте текст или файл.", 0
    with core.db() as c:
        if old:
            c.execute("UPDATE msgr_quick SET name=?, text=?, kind=?, token=?, ext=?, fname=?, size=?, at=? WHERE id=?",
                      (name, text, kind_now, token, ext_now, fname_now, size_now, _now(), old["id"]))
            qid = old["id"]
        else:
            pos = (c.execute("SELECT COALESCE(MAX(pos), 0) FROM msgr_quick").fetchone()[0] or 0) + 1
            qid = c.execute("INSERT INTO msgr_quick(name, text, kind, token, ext, fname, size, pos, at) "
                            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (name, text, kind_now, token, ext_now, fname_now, size_now, pos, _now())).lastrowid
    return True, f"⚡ Сохранено: /{name}", qid


def _drop(token, ext) -> None:
    if token and ext:
        try:
            os.remove(os.path.join(DIR, f"{token}.{ext}"))
        except OSError:
            pass


def delete(qid: int) -> bool:
    init()
    with core.db() as c:
        r = c.execute("SELECT token, ext FROM msgr_quick WHERE id=?", (int(qid or 0),)).fetchone()
        if not r:
            return False
        c.execute("DELETE FROM msgr_quick WHERE id=?", (int(qid),))
    _drop(r["token"], r["ext"])
    return True


def move(qid: int, delta: int) -> None:
    """Порядок в списке: ▲ / ▼."""
    ids = [x["id"] for x in items()]
    if int(qid) not in ids:
        return
    i = ids.index(int(qid))
    j = max(0, min(len(ids) - 1, i + (1 if delta > 0 else -1)))
    ids[i], ids[j] = ids[j], ids[i]
    with core.db() as c:
        c.executemany("UPDATE msgr_quick SET pos=? WHERE id=?", [(n + 1, x) for n, x in enumerate(ids)])


def _now() -> str:
    return core.now().strftime(core.FMT)
