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
        have = {r[1] for r in c.execute("PRAGMA table_info(msgr_quick)")}
        for col in ("duration", "w", "h"):
            if col not in have:
                c.execute(f"ALTER TABLE msgr_quick ADD COLUMN {col} INTEGER DEFAULT 0")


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
    meta_now = {k: (old[k] or 0) for k in ("duration", "w", "h")} if old else {"duration": 0, "w": 0, "h": 0}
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
        try:
            data, ext, meta = _prepare(kind, data, ext)
        except Exception as e:  # noqa: BLE001
            return False, f"Файл не подготовился: {str(e)[:150]}", 0
        _drop(token, ext_now)
        token = secrets.token_hex(16)
        with open(os.path.join(DIR, f"{token}.{ext}"), "wb") as f:
            f.write(data)
        kind_now, ext_now, fname_now, size_now = kind, ext, fname, len(data)
        meta_now = meta
    elif drop_file and token:
        _drop(token, ext_now)
        token, kind_now, ext_now, fname_now, size_now = None, "text", "", "", 0
        meta_now = {"duration": 0, "w": 0, "h": 0}
    if not token and not text:
        return False, "Добавьте текст или файл.", 0
    with core.db() as c:
        if old:
            c.execute("UPDATE msgr_quick SET name=?, text=?, kind=?, token=?, ext=?, fname=?, size=?, at=?, duration=?, w=?, h=? "
                      "WHERE id=?", (name, text, kind_now, token, ext_now, fname_now, size_now, _now(),
                                     meta_now["duration"], meta_now["w"], meta_now["h"], old["id"]))
            qid = old["id"]
        else:
            pos = (c.execute("SELECT COALESCE(MAX(pos), 0) FROM msgr_quick").fetchone()[0] or 0) + 1
            qid = c.execute("INSERT INTO msgr_quick(name, text, kind, token, ext, fname, size, pos, at, duration, w, h) "
                            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (name, text, kind_now, token, ext_now, fname_now, size_now, pos, _now(),
                             meta_now["duration"], meta_now["w"], meta_now["h"])).lastrowid
    return True, f"⚡ Сохранено: /{name}", qid


def _probe(path: str) -> dict:
    """Длительность и размер кадра (ffmpeg -i)."""
    import crm
    import subprocess
    out = {"duration": 0, "w": 0, "h": 0}
    exe = crm._ffmpeg()
    if not exe:
        return out
    r = subprocess.run([exe, "-hide_banner", "-i", path], capture_output=True, timeout=30)
    err = (r.stderr or b"").decode(errors="ignore")
    m = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", err)
    if m:
        out["duration"] = int(round(int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))))
    m = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", err)
    if m:
        out["w"], out["h"] = int(m.group(1)), int(m.group(2))
    return out


def _prepare(kind: str, data: bytes, ext: str):
    """Голосовое → OGG Opus; кружок → квадрат 384×384 до 60 с (mp4). → (байты, расширение, {duration, w, h})."""
    import subprocess
    import tempfile
    import crm
    if kind == "voice" and ext not in ("ogg", "oga", "opus"):
        data, ext = crm.to_voice(data, ext), "ogg"
    elif kind == "video_note":
        exe = crm._ffmpeg()
        if not exe:
            raise RuntimeError("на сервере нет ffmpeg")
        with tempfile.TemporaryDirectory() as d:
            src, dst = os.path.join(d, "in." + ext), os.path.join(d, "out.mp4")
            with open(src, "wb") as f:
                f.write(data)
            r = subprocess.run([exe, "-y", "-loglevel", "error", "-i", src, "-t", "60",
                                "-vf", "crop='min(iw,ih)':'min(iw,ih)',scale=384:384,setsar=1",
                                "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p",
                                "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", dst], capture_output=True, timeout=180)
            if r.returncode != 0 or not os.path.exists(dst):
                raise RuntimeError((r.stderr or b"").decode(errors="ignore")[-200:] or "ошибка ffmpeg")
            with open(dst, "rb") as f:
                data, ext = f.read(), "mp4"
    meta = {"duration": 0, "w": 0, "h": 0}
    if kind in ("voice", "video", "video_note"):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x." + ext)
            with open(p, "wb") as f:
                f.write(data)
            try:
                meta = _probe(p)
            except Exception:  # noqa: BLE001
                pass
    return data, ext, meta


def send(qid: int, nid: int, peer: int, access_hash: int = 0) -> dict:
    """Отправить быстрый ответ клиенту от имени рабочего номера (приложение: «/» или ⚡)."""
    import tgnumbers
    init()
    with core.db() as c:
        r = c.execute("SELECT * FROM msgr_quick WHERE id=?", (int(qid or 0),)).fetchone()
    if not r:
        return {"ok": False, "error": "Быстрый ответ удалён — обновите список"}
    if not nid:
        return {"ok": False, "error": "Этот номер не подключён как рабочий"}
    q = dict(r)
    path = os.path.join(DIR, f"{r['token']}.{r['ext']}") if r["token"] else ""
    if path and not os.path.exists(path):
        return {"ok": False, "error": "Файл быстрого ответа не найден — загрузите заново в кабинете"}
    return tgnumbers.send_quick(nid, int(peer), int(access_hash or 0), q, path)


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
