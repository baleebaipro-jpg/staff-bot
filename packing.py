"""Упаковка (ТЗ): руководитель выдаёт товар → доставлено сотруднику → упаковал и отдал доставщику → проверка → оплата.

1. Выдал: сколько штук по 150 сум и сколько по 75 сум (PACK_RATES).
2. Доставлено: упаковщик подтверждает, сколько получил (по 150 и по 75) — время доставки.
3. Выполнено: сколько упаковал (по 150 и по 75), сколько брака (фото брака обязательно) — «Отдал доставщику».
   Время выполнения = от «доставлено» до «отдал доставщику».
4. Проверка руководителя: пересчитал упакованное. Сходится всё (получено = выдано, упаковано + брак = выдано,
   пересчитано = упаковано) — оплата «упаковано × ставка» в «Ожидаемый доход» (касса KPI) → «Оплачено» → Foyda.
   Есть разница — оплата не начисляется, видно, где расхождение.
"""
import base64
import json
import os
from datetime import timedelta

import config
import core

RATES = [int(x) for x in getattr(config, "PACK_RATES", [150, 75])]
HI, LO = (RATES + [150, 75])[:2]
PHOTO_DIR = os.path.join(config.DATA_DIR, "pack_photos")
COLS = {"g_hi": "INTEGER DEFAULT 0", "g_lo": "INTEGER DEFAULT 0", "r_hi": "INTEGER", "r_lo": "INTEGER", "delivered_at": "TEXT",
        "p_hi": "INTEGER", "p_lo": "INTEGER", "defects": "INTEGER DEFAULT 0", "photos": "TEXT", "minutes": "INTEGER",
        "courier_at": "TEXT"}


def init() -> None:
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS pack_batches(id INTEGER PRIMARY KEY, user_id INTEGER, given INTEGER, rate INTEGER, "
                  "note TEXT, given_by INTEGER, given_at TEXT, done INTEGER, done_at TEXT, checked INTEGER, checked_by INTEGER, "
                  "checked_at TEXT, status TEXT, kpi_id INTEGER)")
        have = {r[1] for r in c.execute("PRAGMA table_info(pack_batches)")}
        for col, ddl in COLS.items():
            if col not in have:
                c.execute(f"ALTER TABLE pack_batches ADD COLUMN {col} {ddl}")
        # выдачи старого вида (одна ставка) → по 150 / по 75
        c.execute("UPDATE pack_batches SET g_hi=CASE WHEN rate=? THEN given ELSE 0 END, g_lo=CASE WHEN rate=? THEN 0 ELSE given END "
                  "WHERE COALESCE(g_hi,0)=0 AND COALESCE(g_lo,0)=0 AND given>0", (HI, HI))


def _n(v) -> int:
    s = "".join(ch for ch in str(v or "") if ch.isdigit())
    return int(s) if s else 0


def _m(n) -> str:
    return f"{int(n or 0):,}".replace(",", " ")


def _uz(uid) -> bool:
    return core.staff_lang(uid) == "uz"


def _dur(minutes) -> str:
    if minutes is None:
        return "—"
    h, m = divmod(int(minutes), 60)
    return f"{h} ч {m:02d} мин" if h else f"{m} мин"


def _pair(hi, lo, uz=False) -> str:
    p = []
    if hi:
        p.append(f"{_m(hi)} × {HI}")
    if lo:
        p.append(f"{_m(lo)} × {LO}")
    return " + ".join(p) or "0"


def packers() -> list:
    """Кому можно выдать упаковку: сотрудники с должностью «Упаковщик» (если таких нет — все)."""
    emps = [core.employee(u) for u in config.EMPLOYEES]
    p = [e for e in emps if e and "упаков" in (e.get("role") or "").lower()]
    return [{"id": e["id"], "name": e["name"]} for e in (p or [e for e in emps if e])]


def _get(c, bid):
    return c.execute("SELECT * FROM pack_batches WHERE id=?", (bid,)).fetchone()


# ---------- 1. выдал ----------
def give(by: int, uid: int, hi, lo, note: str = ""):
    hi, lo = _n(hi), _n(lo)
    if not core.employee(uid):
        return False, "Сотрудник не найден."
    if hi + lo <= 0:
        return False, f"Сколько штук выдаёте (по {HI} и/или по {LO})?"
    with core.db() as c:
        c.execute("INSERT INTO pack_batches(user_id, given, rate, g_hi, g_lo, note, given_by, given_at, status, defects) "
                  "VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'given', 0)",
                  (uid, hi + lo, HI if hi else LO, hi, lo, str(note or "").strip()[:200], by, core.now().strftime(core.FMT)))
        core.notify(c, uid, (f"📦 Sizga qadoqlash uchun yuborildi: {_pair(hi, lo)} so'm.\nYetib kelganda kabinetda «📦 Qadoqlash» → "
                             "«Qabul qilindi» tugmasini bosing.") if _uz(uid) else
                  (f"📦 Вам отправлен товар на упаковку: {_pair(hi, lo)} сум.\nКогда доставят — в кабинете «📦 Упаковка» "
                   "нажмите «Получено»."))
    return True, f"📦 Выдано {core.name(uid)}: {_pair(hi, lo)} сум"


# ---------- 2. доставлено (руководитель / доставщик) → получено (упаковщик) ----------
def delivered(by: int, bid: int):
    """Руководитель: «🚚 Доставлено» — товар привезли упаковщику (с этого момента идёт время)."""
    with core.db() as c:
        b = _get(c, bid)
        if not b:
            return False, "Не найдено."
        if b["status"] != "given" or b["courier_at"]:
            return False, "Уже отмечено."
        c.execute("UPDATE pack_batches SET courier_at=? WHERE id=?", (core.now().strftime(core.FMT), bid))
        uid = b["user_id"]
        core.notify(c, uid, ("🚚 Qadoqlash uchun tovar yetkazildi. Kabinetda «📦 Qadoqlash» → sonini tekshirib «Qabul qilindi»ni bosing."
                             if _uz(uid) else "🚚 Товар на упаковку доставлен. В кабинете «📦 Упаковка» проверьте количество и нажмите «Получено»."))
    return True, f"🚚 Доставлено {core.name(uid)} — ждём «Получено»"


def receive(uid: int, bid: int, hi, lo):
    hi, lo = _n(hi), _n(lo)
    uz = _uz(uid)
    with core.db() as c:
        b = _get(c, bid)
        if not b or b["user_id"] != uid:
            return False, "Topilmadi" if uz else "Не найдено"
        if b["status"] != "given":
            return False, "Allaqachon qabul qilingan" if uz else "Уже отмечено"
        if hi + lo <= 0:
            return False, "Qancha qabul qildingiz?" if uz else "Сколько получили?"
        t = core.now().strftime(core.FMT)
        c.execute("UPDATE pack_batches SET r_hi=?, r_lo=?, delivered_at=?, status='delivered' WHERE id=?", (hi, lo, t, bid))
        same = (hi, lo) == (b["g_hi"] or 0, b["g_lo"] or 0)
        core.notify_admins(c, f"🚚 {core.name(uid)} получил(а) товар на упаковку: {_pair(hi, lo)}"
                              + ("" if same else f"\n⚠️ Выдавали: {_pair(b['g_hi'], b['g_lo'])}"))
    return True, ("✅ Qabul qilindi. Vaqt hisoblanmoqda — tugatgach «Kuryerga topshirdim»ni bosing." if uz
                  else "✅ Получено. Время пошло — когда закончите, нажмите «Отдал(а) доставщику».")


# ---------- 3. упаковал, брак, отдал доставщику ----------
def finish(uid: int, bid: int, hi, lo, defects, photos: list):
    hi, lo, defects = _n(hi), _n(lo), _n(defects)
    uz = _uz(uid)
    photos = [p for p in (photos or []) if isinstance(p, str) and p.startswith("data:image")][:10]
    with core.db() as c:
        b = _get(c, bid)
        if not b or b["user_id"] != uid:
            return False, "Topilmadi" if uz else "Не найдено"
        if b["status"] not in ("delivered", "diff"):
            return False, ("Avval «Qabul qilindi»ni bosing" if b["status"] == "given" else "Allaqachon topshirilgan") if uz \
                else ("Сначала нажмите «Получено»" if b["status"] == "given" else "Уже сдано")
        if hi + lo + defects <= 0:
            return False, "Qancha qadoqladingiz?" if uz else "Сколько упаковано?"
        if defects and not photos and not (b["photos"] or ""):
            return False, "Brak bo'lsa — rasmini yuklang 📷" if uz else "Есть брак — приложите фото 📷"
        saved = json.loads(b["photos"] or "[]")
        os.makedirs(PHOTO_DIR, exist_ok=True)
        for i, p in enumerate(photos):
            path = os.path.join(PHOTO_DIR, f"{bid}_{len(saved) + i + 1}.jpg")
            with open(path, "wb") as f:
                f.write(base64.b64decode(p.split(",", 1)[1]))
            saved.append(path)
        t = core.now()
        start = core.parse(b["courier_at"] or b["delivered_at"] or b["given_at"])  # от доставки
        minutes = max(0, int((t - start).total_seconds() // 60))
        c.execute("UPDATE pack_batches SET p_hi=?, p_lo=?, defects=?, photos=?, done=?, done_at=?, minutes=?, status='reported' "
                  "WHERE id=?", (hi, lo, defects, json.dumps(saved), hi + lo, t.strftime(core.FMT), minutes, bid))
        given = (b["g_hi"] or 0) + (b["g_lo"] or 0)
        diff = given - (hi + lo + defects)
        core.notify_admins(c, f"📦 {core.name(uid)} отдал(а) доставщику: упаковано {_pair(hi, lo)}"
                              + (f", брак {defects} шт (фото ниже)" if defects else "")
                              + f"\n⏱ Выполнено за {_dur(minutes)} после доставки"
                              + (f"\n⚠️ Не сходится с выданным ({_m(given)} шт): разница {diff:+d}" if diff else "")
                              + "\nПересчитайте и подтвердите: кабинет → сотрудник → «📦 Упаковка».")
        for path in saved[-len(photos):] if photos else []:
            for a in config.ADMINS:
                c.execute("INSERT INTO outbox(chat_id, text, photo, via) VALUES(?, ?, ?, 'staff')",
                          (a, f"📷 Брак · {core.name(uid)} · выдача №{bid}", path))
    return True, (f"✅ Kuryerga topshirildi: {_m(hi + lo)} dona" + (f", brak {defects}" if defects else "") + ". Rahbar tekshiradi."
                  if uz else f"✅ Отдано доставщику: {_m(hi + lo)} шт" + (f", брак {defects}" if defects else "")
                  + ". Руководитель проверит.")


# ---------- 4. проверка ----------
def check(by: int, bid: int, counted):
    counted = _n(counted)
    with core.db() as c:
        b = _get(c, bid)
        if not b:
            return False, "Не найдено."
        if b["status"] == "ok":
            return False, "Уже проверено и начислено."
        if b["status"] not in ("reported", "diff"):
            return False, "Сотрудник ещё не сдал упаковку."
        if counted <= 0:
            return False, "Сколько упакованных штук насчитали?"
        uid, t = b["user_id"], core.now().strftime(core.FMT)
        g_hi, g_lo = b["g_hi"] or 0, b["g_lo"] or 0
        r_hi, r_lo = b["r_hi"] or 0, b["r_lo"] or 0
        p_hi, p_lo, defects = b["p_hi"] or 0, b["p_lo"] or 0, b["defects"] or 0
        problems = []
        if (r_hi, r_lo) != (g_hi, g_lo):
            problems.append(f"получено {_pair(r_hi, r_lo)}, а выдано {_pair(g_hi, g_lo)}")
        if p_hi + p_lo + defects != g_hi + g_lo:
            problems.append(f"упаковано {_m(p_hi + p_lo)} + брак {defects} ≠ выдано {_m(g_hi + g_lo)}")
        if counted != p_hi + p_lo:
            problems.append(f"пересчитано {_m(counted)}, а сдано {_m(p_hi + p_lo)}")
        if problems:
            c.execute("UPDATE pack_batches SET checked=?, checked_by=?, checked_at=?, status='diff' WHERE id=?", (counted, by, t, bid))
            core.notify(c, uid, ("⚠️ Qadoqlashda farq bor — rahbar bilan aniqlang." if _uz(uid) else
                                 "⚠️ В упаковке расхождение: " + "; ".join(problems) + ". Уточните с руководителем."))
            return False, "⚠️ Разница: " + "; ".join(problems) + ". Оплата не начислена."
        pay = p_hi * HI + p_lo * LO
        cur = c.execute("INSERT INTO kpi_sales(user_id, type_id, type_name, day, amount, pct, kpi, created_by, created_at) "
                        "VALUES(?, 0, ?, ?, 0, 0, ?, ?, ?)",
                        (uid, f"📦 Упаковка {_pair(p_hi, p_lo)}" + (f" · брак {defects}" if defects else ""), t[:10], pay, by, t))
        c.execute("UPDATE pack_batches SET checked=?, checked_by=?, checked_at=?, status='ok', kpi_id=? WHERE id=?",
                  (counted, by, t, cur.lastrowid, bid))
        core.notify(c, uid, (f"✅ Qadoqlash tekshirildi: {_pair(p_hi, p_lo)} = {_m(pay)} so'm — kutilayotgan daromadga qo'shildi."
                             if _uz(uid) else f"✅ Упаковка проверена: {_pair(p_hi, p_lo)} = {_m(pay)} сум — в «Ожидаемый доход»."))
    return True, f"✅ Разница 0 — начислено {core.name(uid)}: {_m(pay)} сум (в «Ожидаемый доход»)"


def delete(bid: int):
    with core.db() as c:
        b = _get(c, bid)
        if not b:
            return False, "Не найдено."
        if b["status"] == "ok":
            return False, "Уже начислено — сначала удалите запись в кассе KPI."
        c.execute("DELETE FROM pack_batches WHERE id=?", (bid,))
    return True, "Выдача удалена."


def photos(bid: int) -> list:
    """Фото брака (data URL) — руководителю по кнопке."""
    with core.db() as c:
        b = _get(c, bid)
    out = []
    for p in json.loads((b["photos"] if b else None) or "[]"):
        try:
            with open(p, "rb") as f:
                out.append("data:image/jpeg;base64," + base64.b64encode(f.read()).decode())
        except OSError:
            pass
    return out


# ---------- для кабинета ----------
def _row(r) -> dict:
    d = lambda s: f"{s[8:10]}.{s[5:7]} {s[11:16]}" if s else ""  # noqa: E731
    return {"id": r["id"], "uid": r["user_id"], "status": r["status"], "note": r["note"] or "",
            "g_hi": r["g_hi"] or 0, "g_lo": r["g_lo"] or 0, "r_hi": r["r_hi"], "r_lo": r["r_lo"],
            "p_hi": r["p_hi"], "p_lo": r["p_lo"], "defects": r["defects"] or 0, "checked": r["checked"],
            "photos": len(json.loads(r["photos"] or "[]")), "minutes": r["minutes"], "dur": _dur(r["minutes"]) if r["minutes"] is not None else "",
            "given_at": d(r["given_at"]), "delivered_at": d(r["delivered_at"]), "done_at": d(r["done_at"]),
            "courier_at": d(r["courier_at"]),
            "pay": (r["p_hi"] or 0) * HI + (r["p_lo"] or 0) * LO}


def _rows(where: str, args: tuple) -> list:
    with core.db() as c:
        rows = c.execute(f"SELECT * FROM pack_batches WHERE {where} ORDER BY CASE status WHEN 'ok' THEN 1 ELSE 0 END, id DESC "
                         "LIMIT 60", args).fetchall()
    return [_row(r) for r in rows]


def for_employee(uid: int) -> list:
    since = (core.now() - timedelta(days=30)).strftime("%Y-%m-%d")
    return _rows("user_id=? AND (status!='ok' OR given_at>=?)", (uid, since))


def for_admin() -> dict:
    since = (core.now() - timedelta(days=30)).strftime("%Y-%m-%d")
    out = {}
    for r in _rows("status!='ok' OR given_at>=?", (since,)):
        out.setdefault(str(r["uid"]), []).append(r)
    return {"by_emp": out, "rates": [HI, LO], "packers": [p["id"] for p in packers()]}
