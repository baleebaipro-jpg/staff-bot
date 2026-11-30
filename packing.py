"""Упаковка: руководитель выдаёт товар (сколько штук), упаковщик сдаёт (сколько сделал), руководитель проверяет.

1. Выдал: N шт, ставка за штуку (150 или 75 сум — PACK_RATES).
2. Сдала: упаковщик в кабинете вводит, сколько упаковал.
3. Проверка: руководитель пересчитывает. Если выдано = сделано = проверено (разница 0) — оплата
   N × ставка попадает упаковщику в «Ожидаемый доход» (касса KPI); «💸 Оплачено» → в «Foyda».
   Если есть разница — оплата не начисляется, видно, где расхождение; можно пересчитать ещё раз.
"""
import config
import core

RATES = [int(x) for x in getattr(config, "PACK_RATES", [150, 75])]


def init() -> None:
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS pack_batches(id INTEGER PRIMARY KEY, user_id INTEGER, given INTEGER, rate INTEGER, "
                  "note TEXT, given_by INTEGER, given_at TEXT, done INTEGER, done_at TEXT, checked INTEGER, checked_by INTEGER, "
                  "checked_at TEXT, status TEXT, kpi_id INTEGER)")


def _n(v) -> int:
    s = "".join(ch for ch in str(v or "") if ch.isdigit())
    return int(s) if s else 0


def _m(n) -> str:
    return f"{int(n or 0):,}".replace(",", " ")


def _uz(uid) -> bool:
    return core.staff_lang(uid) == "uz"


def packers() -> list:
    """Кому можно выдать упаковку: сотрудники с должностью «Упаковщик» (если таких нет — все)."""
    emps = [core.employee(u) for u in config.EMPLOYEES]
    p = [e for e in emps if e and "упаков" in (e.get("role") or "").lower()]
    return [{"id": e["id"], "name": e["name"]} for e in (p or [e for e in emps if e])]


def give(by: int, uid: int, qty, rate, note: str = ""):
    qty, rate = _n(qty), _n(rate)
    if not core.employee(uid):
        return False, "Сотрудник не найден."
    if qty <= 0:
        return False, "Сколько штук выдаёте?"
    if rate not in RATES:
        return False, "Выберите ставку за штуку."
    with core.db() as c:
        c.execute("INSERT INTO pack_batches(user_id, given, rate, note, given_by, given_at, status) VALUES(?, ?, ?, ?, ?, ?, 'given')",
                  (uid, qty, rate, str(note or "").strip()[:200], by, core.now().strftime(core.FMT)))
        core.notify(c, uid, (f"📦 Sizga qadoqlash uchun berildi: {_m(qty)} dona × {rate} so'm.\nTayyor bo'lgach — kabinetda "
                             f"«📦 Qadoqlash» bo'limida qancha qadoqlaganingizni yozing.") if _uz(uid) else
                  (f"📦 Вам выдано на упаковку: {_m(qty)} шт × {rate} сум.\nКогда закончите — в кабинете в «📦 Упаковка» "
                   f"укажите, сколько упаковано."))
    return True, f"📦 Выдано {core.name(uid)}: {_m(qty)} шт × {rate} сум"


def report(uid: int, bid: int, done):
    """Упаковщик сдаёт: сколько упаковал."""
    done = _n(done)
    with core.db() as c:
        b = c.execute("SELECT * FROM pack_batches WHERE id=? AND user_id=?", (bid, uid)).fetchone()
        if not b:
            return False, "Topilmadi" if _uz(uid) else "Не найдено"
        if b["status"] not in ("given", "reported", "diff"):
            return False, "Allaqachon tekshirilgan" if _uz(uid) else "Уже проверено"
        if done <= 0:
            return False, "Qancha qadoqladingiz?" if _uz(uid) else "Сколько упаковано?"
        c.execute("UPDATE pack_batches SET done=?, done_at=?, status='reported' WHERE id=?",
                  (done, core.now().strftime(core.FMT), bid))
        diff = b["given"] - done
        core.notify_admins(c, f"📦 {core.name(uid)} сдал(а) упаковку: выдано {_m(b['given'])}, упаковано {_m(done)}"
                              + (f" (разница {diff:+d})" if diff else " ✅") + "\nПересчитайте и подтвердите в кабинете → сотрудник → «📦 Упаковка».")
    return True, (f"✅ Topshirildi: {_m(done)} dona. Rahbar tekshiradi." if _uz(uid)
                  else f"✅ Сдано: {_m(done)} шт. Руководитель проверит.")


def check(by: int, bid: int, counted):
    """Проверка руководителя: пересчитал. Разница 0 → оплата в «Ожидаемый доход»."""
    counted = _n(counted)
    with core.db() as c:
        b = c.execute("SELECT * FROM pack_batches WHERE id=?", (bid,)).fetchone()
        if not b:
            return False, "Не найдено."
        if b["status"] == "ok":
            return False, "Уже проверено и начислено."
        if counted <= 0:
            return False, "Сколько штук насчитали?"
        uid, t = b["user_id"], core.now().strftime(core.FMT)
        done = b["done"] or 0
        if b["given"] == done == counted:
            pay = counted * b["rate"]
            cur = c.execute("INSERT INTO kpi_sales(user_id, type_id, type_name, day, amount, pct, kpi, created_by, created_at) "
                            "VALUES(?, 0, ?, ?, 0, 0, ?, ?, ?)",
                            (uid, f"📦 Упаковка {_m(counted)} шт × {b['rate']}", t[:10], pay, by, t))
            c.execute("UPDATE pack_batches SET checked=?, checked_by=?, checked_at=?, status='ok', kpi_id=? WHERE id=?",
                      (counted, by, t, cur.lastrowid, bid))
            core.notify(c, uid, (f"✅ Qadoqlash tekshirildi: {_m(counted)} dona × {b['rate']} = {_m(pay)} so'm — kutilayotgan daromadga qo'shildi."
                                 if _uz(uid) else
                                 f"✅ Упаковка проверена: {_m(counted)} шт × {b['rate']} = {_m(pay)} сум — в «Ожидаемый доход»."))
            return True, f"✅ Разница 0 — начислено {core.name(uid)}: {_m(pay)} сум (в «Ожидаемый доход»)"
        c.execute("UPDATE pack_batches SET checked=?, checked_by=?, checked_at=?, status='diff' WHERE id=?", (counted, by, t, bid))
        parts = [f"выдано {_m(b['given'])}", f"сдано {_m(done) if done else '—'}", f"проверено {_m(counted)}"]
        core.notify(c, uid, (f"⚠️ Qadoqlashda farq bor: berildi {_m(b['given'])}, topshirildi {_m(done)}, sanaldi {_m(counted)}. "
                             "Rahbar bilan aniqlang." if _uz(uid) else
                             f"⚠️ Расхождение в упаковке: {', '.join(parts)}. Уточните с руководителем."))
    return False, f"⚠️ Есть разница: {', '.join(parts)}. Оплата не начислена — пересчитайте или исправьте."


def delete(bid: int):
    with core.db() as c:
        b = c.execute("SELECT * FROM pack_batches WHERE id=?", (bid,)).fetchone()
        if not b:
            return False, "Не найдено."
        if b["status"] == "ok":
            return False, "Уже начислено — сначала удалите запись в кассе KPI."
        c.execute("DELETE FROM pack_batches WHERE id=?", (bid,))
    return True, "Выдача удалена."


def _rows(where: str, args: tuple) -> list:
    with core.db() as c:
        rows = c.execute(f"SELECT * FROM pack_batches WHERE {where} ORDER BY CASE status WHEN 'ok' THEN 1 ELSE 0 END, id DESC "
                         "LIMIT 60", args).fetchall()
    return [{"id": r["id"], "uid": r["user_id"], "given": r["given"], "rate": r["rate"], "note": r["note"] or "",
             "done": r["done"], "checked": r["checked"], "status": r["status"],
             "day": f"{r['given_at'][8:10]}.{r['given_at'][5:7]}", "pay": (r["checked"] or 0) * r["rate"]} for r in rows]


def for_employee(uid: int) -> list:
    """Упаковщику: открытые выдачи и проверенные за 30 дней."""
    from datetime import timedelta
    since = (core.now() - timedelta(days=30)).strftime("%Y-%m-%d")
    return _rows("user_id=? AND (status!='ok' OR given_at>=?)", (uid, since))


def for_admin() -> dict:
    """Руководителю: по каждому сотруднику — открытые и последние выдачи; ставки; кому можно выдать."""
    out = {}
    for r in _rows("status!='ok' OR given_at>=date('now','-30 day')", ()):
        out.setdefault(str(r["uid"]), []).append(r)
    return {"by_emp": out, "rates": RATES, "packers": [p["id"] for p in packers()]}
