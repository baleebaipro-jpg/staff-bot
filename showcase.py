"""КАТАЛОГ: витрина фото с ценами в мини-приложении — отдельно Silver и отдельно Bronza.

Фотограф присылает альбом с ценами (silver 45.000 bronza 55.000) — relay.py отправляет его в группы
и вызывает save_album(): фото (только фото, видео не берём) сохраняются на диск вместе с ценой
и тегами из подписи (#soat #braslet #uzuk #zirak #Toplam).

Теги настраиваются в кабинете: КАТАЛОГ → Настройки (flag «catalog_tags»).
#Toplam — «общий»: такое фото показывается в любом фильтре.
"""
import logging
import os
import re
import secrets

import config
import core

DIR = os.path.join(config.DATA_DIR, "catalog")
TIERS = ("silver", "bronza")
MAX_TAGS = 12
DEFAULT_TAGS = [
    {"tag": "soat", "label": "Soat · Часы"},
    {"tag": "braslet", "label": "Braslet · Браслеты"},
    {"tag": "uzuk", "label": "Uzuk · Кольца"},
    {"tag": "zirak", "label": "Zirak · Серьги"},
    {"tag": "toplam", "label": "Toplam · Общий"},
]
ALL_TAG = "toplam"
CURRENCY = getattr(config, "RELAY_CURRENCY", "so'm")


def _init() -> None:
    os.makedirs(DIR, exist_ok=True)
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS showcase_items("
                  "id INTEGER PRIMARY KEY, token TEXT UNIQUE, tier TEXT, price INTEGER, "
                  "title TEXT, tags TEXT, hidden INTEGER DEFAULT 0, created_at TEXT, post_link TEXT)")
        cols = {r["name"] for r in c.execute("PRAGMA table_info(showcase_items)").fetchall()}
        if "post_link" not in cols:  # миграция: ссылка на пост в Telegram
            c.execute("ALTER TABLE showcase_items ADD COLUMN post_link TEXT")
        if "has_other" not in cols:  # миграция: у альбома есть цена Silver (для строки «Silver — ******» у Bronza)
            c.execute("ALTER TABLE showcase_items ADD COLUMN has_other INTEGER DEFAULT 0")
        if "is_test" not in cols:  # миграция: тестовый альбом (слово Test в подписи) — только руководителю
            c.execute("ALTER TABLE showcase_items ADD COLUMN is_test INTEGER DEFAULT 0")
        if "sizes" not in cols:  # миграция: размеры из подписи («razmer 16 17 18») — кнопки в карточке
            c.execute("ALTER TABLE showcase_items ADD COLUMN sizes TEXT")
        # миграция: старые тестовые альбомы (слово Test остался в заголовке) — только руководителю
        test_re = re.compile(r"\btest\b", re.IGNORECASE)
        for r in c.execute("SELECT id, title FROM showcase_items WHERE is_test=0").fetchall():
            if test_re.search(r["title"] or ""):
                c.execute("UPDATE showcase_items SET is_test=1 WHERE id=?", (r["id"],))
        c.execute("CREATE INDEX IF NOT EXISTS showcase_items_tier ON showcase_items(tier, hidden)")


def tiers_for(client_tier: str) -> tuple:
    """Клиент видит только свой раздел: Bronza — только Bronza; Silver и Gold — Silver.
    Чужой раздел в ответ сервера не попадает вообще (ни фото, ни ссылки)."""
    return ("silver",) if client_tier in ("silver", "gold") else ("bronza",)  # Plus — раздел Bronza (супер низкая цена — только Silver)


_init()


# ---------- теги ----------

def get_tags() -> list:
    saved = core.flag_json("catalog_tags")
    if not saved:
        return [dict(t) for t in DEFAULT_TAGS]
    return saved


def set_tags(items) -> tuple:
    """Сохранить список тегов из кабинета. → (ok, msg)."""
    clean, seen = [], set()
    for it in items or []:
        tag = re.sub(r"^#", "", str((it or {}).get("tag") or "").strip()).lower()
        label = str((it or {}).get("label") or "").strip()[:40]
        if not tag:
            continue
        if not re.fullmatch(r"[\w]{1,32}", tag) or tag in seen:
            return False, f"Тег «{tag}» некорректен или повторяется. Только буквы и цифры, без пробелов."
        seen.add(tag)
        clean.append({"tag": tag, "label": label or tag})
    if not clean:
        return False, "Добавьте хотя бы один тег."
    if len(clean) > MAX_TAGS:
        return False, f"Не больше {MAX_TAGS} тегов."
    if ALL_TAG not in seen:  # «Toplam» всегда есть — это «общий» раздел
        clean.append({"tag": ALL_TAG, "label": "Toplam · Общий"})
    core.flag_json("catalog_tags", clean)
    return True, "Теги сохранены ✅"


def tags_in(caption: str) -> list:
    """Теги из подписи, которые есть в настройках (#soat → soat)."""
    known = {t["tag"] for t in get_tags()}
    found = []
    for raw in re.findall(r"#(\w+)", caption or ""):
        tag = raw.lower()
        if tag in known and tag not in found:
            found.append(tag)
    return found


# ---------- фото ----------

def photo_path(token: str):
    if not re.fullmatch(r"[0-9a-f]{32}", token or ""):
        return None
    p = os.path.join(DIR, token + ".jpg")
    return p if os.path.exists(p) else None


SIZE_LINE_RE = re.compile(r"^[ \t]*(?:razmer\w*|размер\w*|o['’`]?lcham\w*|size\w*)[ \t]*[:\-–—]?[ \t]*(.*)$",
                          re.IGNORECASE | re.MULTILINE)
MAX_SIZES = 12


def parse_sizes(caption: str) -> list:
    """Размеры из строки подписи, которая начинается со слова razmer / размер / size:
    «razmer 16 17 18» или «Размеры: S M L XL». Строки «Uzuk razmerli» не трогаем (слово не в начале)."""
    found = []
    for m in SIZE_LINE_RE.finditer(caption or ""):
        rest = re.sub(r"#\w+", " ", m.group(1))  # теги и цены в той же строке не считаем размерами
        rest = re.sub(r"\b(silver|bronz\w*)\b[\s\d.,']*", " ", rest, flags=re.IGNORECASE)
        for raw in re.split(r"[\s,/;]+", rest):
            val = raw.strip(".")
            if val and re.fullmatch(r"[\w.]{1,8}", val) and val not in found:
                found.append(val)
    return found[:MAX_SIZES]


def _clean_title(caption: str) -> str:
    """Заголовок для карточки: без цен, тегов и строки с размерами."""
    text = SIZE_LINE_RE.sub(" ", caption or "")
    text = re.sub(r"#\w+", " ", text)
    text = TEST_RE.sub(" ", text)
    text = re.sub(r"\b(silver|bronz\w*|силвер\w*|сильвер\w*|серебро|kumush|бронз\w*)\b", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\d[\d\s.,']*\d|\d", " ", text)
    text = re.sub(r"\bso'?m\b|\bсум\b", " ", text, flags=re.IGNORECASE)
    lines = [re.sub(r"\s+", " ", ln).strip(" ,;:-–—|/") for ln in text.splitlines()]
    return " ".join(ln for ln in lines if ln)[:120]


TEST_RE = re.compile(r"\btest\b", re.IGNORECASE)


def is_test_caption(caption: str) -> bool:
    """Слово Test в подписи — тестовый альбом: только в каталог руководителю, в группы не идёт."""
    return bool(TEST_RE.search(caption or ""))


async def save_album(bot, tier: str, price: int, caption: str, items, has_other: bool = False,
                     test: bool = False) -> list:
    """Сохранить фото альбома в витрину (tier = silver | bronza). items — (kind, file_id).
    has_other — у альбома есть цена другого раздела (для Bronza: строка «Silver — ******»).
    → id сохранённых строк (ссылку на пост допишет set_link). Ошибки не мешают пересылке в группы."""
    if tier not in TIERS or not price:
        return []
    title = _clean_title(caption)
    tags = tags_in(caption)
    sizes = ",".join(parse_sizes(caption))
    if test:
        has_other = False  # у теста нет строки Silver для Bronza
    os.makedirs(DIR, exist_ok=True)
    ids = []
    for kind, file_id in items:
        if kind != "photo":
            continue
        token = secrets.token_hex(16)
        path = os.path.join(DIR, token + ".jpg")
        try:
            tg_file = await bot.get_file(file_id)
            await tg_file.download_to_drive(path)
            with core.db() as c:
                cur = c.execute("INSERT INTO showcase_items(token, tier, price, title, tags, hidden, created_at, "
                                "has_other, is_test, sizes) VALUES(?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
                                (token, tier, int(price), title, ",".join(tags), core.now().strftime(core.FMT),
                                 int(bool(has_other)), int(bool(test)), sizes))
                ids.append(cur.lastrowid)
        except Exception:
            logging.exception("Каталог: не удалось сохранить фото (%s)", tier)
            if os.path.exists(path):
                os.remove(path)
    return ids


def set_link(ids, link) -> None:
    """Ссылка на пост в Telegram для фото альбома. Первая отправка побеждает — не перезаписываем."""
    if not ids or not link:
        return
    marks = ",".join("?" * len(ids))
    with core.db() as c:
        c.execute(f"UPDATE showcase_items SET post_link=? WHERE id IN ({marks}) "
                  "AND (post_link IS NULL OR post_link='')", [str(link), *ids])


def _row(r, admin: bool = False) -> dict:
    d = {"id": r["id"], "url": f"/catalog/{r['token']}.jpg", "price": r["price"],
         "title": r["title"] or "", "tags": [t for t in (r["tags"] or "").split(",") if t],
         "tier": r["tier"], "link": r["post_link"] or "", "test": bool(r["is_test"]),
         "sizes": [s for s in (r["sizes"] or "").split(",") if s],
         # у Bronza — строка «Silver — ******» (саму цену Silver сервер не отдаёт)
         "upgrade": bool(r["has_other"]) and r["tier"] == "bronza"}
    if admin:
        d.update(hidden=bool(r["hidden"]), date=(r["created_at"] or "")[:16])
    return d


def public_items(tiers=TIERS, include_test: bool = False) -> dict:
    """Фото по разделам, только для переданных разделов, без скрытых, новые сверху.
    Тестовые (слово Test) — только если include_test (руководителю)."""
    tiers = tuple(t for t in tiers if t in TIERS)
    out = {t: [] for t in tiers}
    if not tiers:
        return out
    marks = ",".join("?" * len(tiers))
    test_sql = "" if include_test else " AND is_test=0"
    with core.db() as c:
        rows = c.execute(f"SELECT * FROM showcase_items WHERE hidden=0 AND tier IN ({marks}){test_sql} "
                         "ORDER BY id DESC LIMIT 600", tiers).fetchall()
    for r in rows:
        out[r["tier"]].append(_row(r))
    return out


def admin_items() -> list:
    with core.db() as c:
        rows = c.execute("SELECT * FROM showcase_items ORDER BY id DESC LIMIT 300").fetchall()
    return [_row(r, admin=True) for r in rows]


def set_hidden(item_id: int, hidden: bool) -> bool:
    with core.db() as c:
        cur = c.execute("UPDATE showcase_items SET hidden=? WHERE id=?", (int(bool(hidden)), int(item_id)))
        return cur.rowcount > 0


def delete_item(item_id: int) -> bool:
    with core.db() as c:
        r = c.execute("SELECT token FROM showcase_items WHERE id=?", (int(item_id),)).fetchone()
        if not r:
            return False
        c.execute("DELETE FROM showcase_items WHERE id=?", (int(item_id),))
    p = photo_path(r["token"])
    if p:
        try:
            os.remove(p)
        except OSError:
            pass
    return True


# ---------- пост для закрепа ----------

POST_TEXT = (
    "📚 <b>КАТАЛОГ XUPING ⚡</b>\n\n"
    "Все украшения с ценами в одном месте — Silver и Bronza.\n"
    "Выберите часы, браслеты, кольца или серьги, без лишних кликов.\n\n"
    "👇 Нажмите «КАТАЛОГ»\n\n"
    "—\n"
    "📚 <b>XUPING KATALOG ⚡</b>\n\n"
    "Barcha zargarlik buyumlari narxlari bilan bir joyda — Silver va Bronza.\n"
    "Soat, braslet, uzuk yoki zirakni tanlang, ortiqcha bosishsiz.\n\n"
    "👇 «KATALOG» tugmasini bosing"
)
