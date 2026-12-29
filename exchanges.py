"""ERP: обмены по договору и «Бонус получен».

Обмены: при продаже (рассрочка) под номером договора — сколько обменов положено (0–4): shop_sales.exch_total.
Клиент в мини-приложении (XUPING Bonus из ERP / тест) видит кнопку «🔁 Обмен» всегда:
- обменов нет / все использованы — кнопка серая: «У вас нет возможности обменять товар»;
- не пятница (Ташкент) — «Обмен можно только в пятницу»;
- пятница — предупреждение «нажав, вы используете 1 обмен» → обмен списывается (exch_used + 1) и показывается QR-код
  с кодом из 6 цифр. Обмены действуют 30 дней со дня покупки (VALID_DAYS), за 3 дня до конца — напоминание клиенту
  (reminders, из shop.daily). Кнопка — внутри договора («Рассрочки» → договор → «🔁 Обмен: 1 из 2»); в один день — один обмен
  на договор; QR действует до конца дня (открыть его ещё раз можно).
Продавец в RADI ERP: Меню → Клиенты → «🔁 Обмен по QR» — сканирует QR (или вводит код) → видит клиента, договор и
«Обмен №2 из 3» → «✅ Обмен выполнен».

«Бонус получен»: shop_sales.bonus_got. Ставится сам, когда замороженный бонус перешёл в баллы (статус released);
руководитель ставит / снимает вручную в карточке клиента → «Рассрочки». Поставил — замороженный бонус договора
больше не перейдёт в баллы (shop_bonus.status='given'), снял — снова замороженный.
"""
import io
import logging
import secrets

import core
import shop

MAX_EXCH = 4
VALID_DAYS = 30   # обмены договора действуют 30 дней со дня покупки, потом сгорают
REMIND_DAYS = 3   # за 3 дня до конца — напоминание клиенту в XUPING Bonus


def till(created_at: str):
    """Последний день, когда можно обменять (дата покупки + 30 дней)."""
    import datetime
    try:
        return datetime.date.fromisoformat(str(created_at)[:10]) + datetime.timedelta(days=VALID_DAYS)
    except ValueError:
        return None


def expired(created_at: str, t=None) -> bool:
    d = till(created_at)
    return bool(d) and (t or core.now()).date() > d


def init() -> None:
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS shop_exch(id INTEGER PRIMARY KEY, client_id INTEGER, sale_id INTEGER, "
                  "company_id INTEGER, code TEXT, day TEXT, n INTEGER, total INTEGER, status TEXT DEFAULT 'open', "
                  "created_at TEXT, done_at TEXT, done_by INTEGER)")
        c.execute("CREATE INDEX IF NOT EXISTS shop_exch_code ON shop_exch(code, day)")
        cols = {r[1] for r in c.execute("PRAGMA table_info(shop_sales)")}
        for col in ("exch_total", "exch_used", "bonus_got"):
            if col not in cols:
                c.execute(f"ALTER TABLE shop_sales ADD COLUMN {col} INTEGER DEFAULT 0")
        if "exch_plus" not in cols:  # обмен уровня Plus (1 — дан Plus, 2 — отменён: клиент вышел из Plus)
            c.execute("ALTER TABLE shop_sales ADD COLUMN exch_plus INTEGER DEFAULT 0")
        if "tier_at" not in cols:  # уровень клиента в момент покупки (отчёт: кэшбэк по уровням)
            c.execute("ALTER TABLE shop_sales ADD COLUMN tier_at TEXT")
        if "freeze_m" not in cols:  # срок разморозки бонуса договора, месяцев (NULL — 7; можно 13)
            c.execute("ALTER TABLE shop_sales ADD COLUMN freeze_m INTEGER")
        if "nav_mode" not in cols:  # «🚀 Наворот режим» у договора: NULL — как в настройках, 1 / 0 — включён / выключен вручную
            c.execute("ALTER TABLE shop_sales ADD COLUMN nav_mode INTEGER")


def nav_on(v) -> bool:
    """«🚀 Наворот режим» договора (вкладки Инфо / Обмен / Бонус / Rozilik): вручную у договора — главнее общего выключателя."""
    if v is not None:
        return bool(v)
    import shop
    return bool(shop.settings().get("nav_mode"))


FREEZE_MONTHS = (7, 13)  # срок разморозки замороженного бонуса договора: 7 (по умолчанию) или 13 месяцев


def freeze_days(months) -> int:
    """Дней до разморозки: 7 мес = 210 дней (как было), 13 мес = 390."""
    return int(months or 7) * 30


def set_freeze(uid: int, sale_id: int, months):
    """Карточка клиента → «Рассрочки» → договор → «Срок разморозки» 7 / 13 мес (только руководитель).
    Дата разморозки замороженного бонуса — от даты продажи."""
    from datetime import datetime, timedelta
    init()
    if not _owner(uid):
        return False, "Срок разморозки меняет только руководитель."
    try:
        months = int(months)
    except (TypeError, ValueError):
        return False, "Выберите срок."
    if months not in FREEZE_MONTHS:
        return False, "Срок — 7 или 13 месяцев."
    with core.db() as c:
        s = c.execute("SELECT id, created_at FROM shop_sales WHERE id=?", (int(sale_id),)).fetchone()
        if not s:
            return False, "Продажа не найдена."
        c.execute("UPDATE shop_sales SET freeze_m=? WHERE id=?", (None if months == 7 else months, s["id"]))
        until = (datetime.strptime(s["created_at"][:19], core.FMT) + timedelta(days=freeze_days(months))).strftime(core.FMT)
        c.execute("UPDATE shop_bonus SET unfreeze_at=? WHERE sale_id=? AND status='frozen'", (until, s["id"]))
    return True, f"❄︎ Срок разморозки — {months} мес. (до {until[8:10]}.{until[5:7]}.{until[:4]})"


def set_nav(uid: int, sale_id: int, on: bool):
    if not _owner(uid):
        return False, "Только владелец."
    with core.db() as c:
        n = c.execute("UPDATE shop_sales SET nav_mode=? WHERE id=?", (1 if on else 0, int(sale_id))).rowcount
    return (True, "🚀 Наворот режим " + ("включён" if on else "выключен")) if n else (False, "Договор не найден.")


DAY_NAMES = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]


def days() -> list:
    """Дни обмена (0 — понедельник … 6 — воскресенье). ERP → Настройки → «🔁 Дни обмена»; по умолчанию — только пятница."""
    v = core.flag_json("exch_days")
    return sorted({int(x) for x in v if str(x).isdigit() and 0 <= int(x) <= 6}) if isinstance(v, list) and v else [4]


def set_days(uid: int, ds) -> tuple:
    if shop.staff_row(uid).get("role") != "owner":
        return False, "Дни обмена меняет только владелец."
    try:
        ds = sorted({int(x) for x in ds or [] if 0 <= int(x) <= 6})
    except (TypeError, ValueError):
        return False, "Проверьте дни."
    if not ds:
        return False, "Выберите хотя бы один день."
    core.flag_json("exch_days", ds)
    return True, "🔁 Дни обмена: " + ", ".join(DAY_NAMES[d] for d in ds)


def is_friday(t=None) -> bool:
    """Сегодня день обмена? (название осталось с тех пор, когда обмен был только в пятницу)"""
    return (t or core.now()).weekday() in days()


def _qr_svg(text: str) -> str:
    try:
        import segno
        buf = io.BytesIO()
        segno.make(text, error="m").save(buf, kind="svg", scale=8, border=2, dark="#000", light="#fff", xmldecl=False,
                                          svgns=True, nl=False, omitsize=True)
        return buf.getvalue().decode()
    except Exception:  # noqa: BLE001
        logging.exception("обмен: QR")
        return ""


def qr_text(code: str) -> str:
    return "RADIX-" + code


def plus_sync(c, cid: int, co: int) -> bool:
    """Клиент не Plus (вышел из канала Plus) — неиспользованные обмены Plus отменяются. True — клиент сейчас Plus."""
    import erp_clients
    if erp_clients.is_plus(c, cid, co):
        return True
    c.execute("UPDATE shop_sales SET exch_total=COALESCE(exch_used, 0), exch_plus=2 WHERE client_id=? AND company_id=? "
              "AND exch_plus=1 AND COALESCE(exch_used, 0) < COALESCE(exch_total, 0)", (cid, co))
    return False


def plus_sync_all() -> int:
    """Раз в день (shop.daily): у кого есть неиспользованные обмены Plus — проверить, Plus ли ещё."""
    init()
    n = 0
    with core.db() as c:
        for (cid, co) in c.execute("SELECT DISTINCT client_id, company_id FROM shop_sales WHERE exch_plus=1 "
                                   "AND COALESCE(exch_used, 0) < COALESCE(exch_total, 0)").fetchall():
            n += 0 if plus_sync(c, cid, co) else 1
    return n


def _contracts(c, cid: int, co: int) -> list:
    plus_sync(c, cid, co)
    return [dict(r) for r in c.execute(
        "SELECT id, contract, created_at, COALESCE(exch_total, 0) AS total, COALESCE(exch_used, 0) AS used FROM shop_sales "
        "WHERE client_id=? AND company_id=? AND status='ok' AND COALESCE(exch_total, 0) > 0 ORDER BY created_at, id", (cid, co))]


def client_state(cid: int, co: int) -> dict:
    """Для мини-приложения клиента: сколько обменов осталось, пятница ли, QR этой пятницы (если уже взят)."""
    init()
    t = core.now()
    day = t.strftime("%Y-%m-%d")
    with core.db() as c:
        rows = _contracts(c, cid, co)
        qs = c.execute("SELECT e.*, s.contract FROM shop_exch e LEFT JOIN shop_sales s ON s.id=e.sale_id "
                       "WHERE e.client_id=? AND e.company_id=? AND e.day=? ORDER BY e.id DESC", (cid, co, day)).fetchall()
    left = sum(max(0, r["total"] - r["used"]) for r in rows if not expired(r["created_at"], t))
    res = {"left": left, "total": sum(r["total"] for r in rows), "friday": is_friday(t), "days": days(), "today": None, "by": {},
           "list": [{"s": r["id"], "c": r["contract"] or "", "t": r["total"], "u": r["used"], "exp": expired(r["created_at"], t),
                     "till": str(till(r["created_at"]) or "")} for r in rows]}
    for q in qs:  # QR этого дня — по каждому договору свой
        if str(q["sale_id"]) in res["by"]:
            continue
        res["by"][str(q["sale_id"])] = {"s": q["sale_id"], "code": q["code"], "n": q["n"], "total": q["total"], "c": q["contract"] or "",
                                        "done": q["status"] == "done", "qr": _qr_svg(qr_text(q["code"])) if q["status"] == "open" else ""}
    if qs:
        res["today"] = res["by"][str(qs[0]["sale_id"])]
    return res


def burn(cid: int, co: int, sale_id=None):
    """Клиент нажал «🔁 Обмен» в договоре (после предупреждения). Возвращает (ok, msg_key, state).
    sale_id — договор, с которого списать обмен (кнопка внутри договора); в один день — один QR на договор."""
    init()
    t = core.now()
    if not is_friday(t):
        return False, "friday", client_state(cid, co)
    day = t.strftime("%Y-%m-%d")
    with core.db() as c:
        rows = _contracts(c, cid, co)
        if sale_id:
            try:
                sale_id = int(sale_id)
            except (TypeError, ValueError):
                return False, "none", client_state(cid, co)
            if not any(r["id"] == sale_id for r in rows):
                return False, "none", client_state(cid, co)
            if c.execute("SELECT 1 FROM shop_exch WHERE client_id=? AND company_id=? AND day=? AND sale_id=?", (cid, co, day, sale_id)).fetchone():
                return True, "", client_state(cid, co)  # по этому договору сегодня уже взят — тот же QR
            rows = [r for r in rows if r["id"] == sale_id]
        elif c.execute("SELECT 1 FROM shop_exch WHERE client_id=? AND company_id=? AND day=?", (cid, co, day)).fetchone():
            return True, "", client_state(cid, co)  # в этот день уже взят — показываем тот же QR
        row = next((r for r in rows if r["used"] < r["total"] and not expired(r["created_at"], t)), None)
        if not row:
            return False, "none", client_state(cid, co)
        busy = {x[0] for x in c.execute("SELECT code FROM shop_exch")}
        code = next(x for x in (f"{secrets.randbelow(900000) + 100000}" for _ in range(1000)) if x not in busy)
        if c.execute("UPDATE shop_sales SET exch_used=COALESCE(exch_used, 0)+1 WHERE id=? AND COALESCE(exch_used, 0)<COALESCE(exch_total, 0)",
                     (row["id"],)).rowcount != 1:
            return False, "none", client_state(cid, co)
        c.execute("INSERT INTO shop_exch(client_id, sale_id, company_id, code, day, n, total, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                  (cid, row["id"], co, code, day, row["used"] + 1, row["total"], t.strftime(core.FMT)))
    return True, "", client_state(cid, co)


def _code(raw) -> str:
    s = "".join(ch for ch in str(raw or "") if ch.isdigit())
    return s[-6:] if len(s) >= 6 else ""


def check(uid: int, raw):
    """Продавец отсканировал QR / ввёл код. Возвращает (ok, msg, info)."""
    init()
    if not shop.staff_row(uid):
        return False, "Нет доступа к ERP.", None
    code = _code(raw)
    if not code:
        return False, "Код — 6 цифр (под QR-кодом у клиента).", None
    with core.db() as c:
        e = c.execute("SELECT e.*, s.contract, s.created_at AS sdate, s.amount, sc.name, sc.phone FROM shop_exch e "
                      "LEFT JOIN shop_sales s ON s.id=e.sale_id LEFT JOIN shop_clients sc ON sc.id=e.client_id "
                      "WHERE e.code=? ORDER BY e.id DESC", (code,)).fetchone()
    if not e:
        return False, "Такого кода нет.", None
    info = {"id": e["id"], "code": code, "client_id": e["client_id"], "name": e["name"] or "", "phone": e["phone"] or "",
            "contract": e["contract"] or "", "sale_id": e["sale_id"], "n": e["n"], "total": e["total"],
            "sdate": (e["sdate"] or "")[:10], "amount": e["amount"] or 0, "status": e["status"],
            "done_at": (e["done_at"] or "")[11:16], "done_by": core.name(e["done_by"]) if e["done_by"] else ""}
    if e["day"] != core.now().strftime("%Y-%m-%d"):
        info["status"] = "expired"
        return True, "QR-код уже не действует (только в день, когда клиент его взял).", info
    return True, "", info


def done(uid: int, xid: int):
    init()
    if not shop.staff_row(uid):
        return False, "Нет доступа к ERP."
    with core.db() as c:
        n = c.execute("UPDATE shop_exch SET status='done', done_at=?, done_by=? WHERE id=? AND status='open' AND day=?",
                      (core.now().strftime(core.FMT), uid, int(xid), core.now().strftime("%Y-%m-%d"))).rowcount
    return (True, "✅ Обмен выполнен") if n else (False, "Этот QR-код уже использован или не действует.")


def _owner(uid: int) -> bool:
    return shop.staff_row(uid).get("role") == "owner"


def set_exch(uid: int, sale_id: int, total, used):
    """Карточка клиента → «Рассрочки» → договор: сколько обменов всего / использовано (только руководитель)."""
    init()
    if not _owner(uid):
        return False, "Менять обмены может только руководитель."
    try:
        total, used = int(total), int(used)
    except (TypeError, ValueError):
        return False, "Проверьте числа."
    if not (0 <= total <= MAX_EXCH) or not (0 <= used <= total):
        return False, f"Обменов — от 0 до {MAX_EXCH}, использовано — не больше, чем всего."
    with core.db() as c:
        n = c.execute("UPDATE shop_sales SET exch_total=?, exch_used=? WHERE id=?", (total, used, int(sale_id))).rowcount
    return (True, "🔁 Обмены сохранены") if n else (False, "Продажа не найдена.")


def set_bonus_got(uid: int, sale_id: int, on: bool):
    """«Бонус получен» (только руководитель). Поставили — замороженный бонус договора в баллы уже не перейдёт."""
    init()
    if not _owner(uid):
        return False, "Отмечать бонус может только руководитель."
    t = core.now().strftime(core.FMT)
    with core.db() as c:
        if not c.execute("SELECT 1 FROM shop_sales WHERE id=?", (int(sale_id),)).fetchone():
            return False, "Продажа не найдена."
        if on:
            c.execute("UPDATE shop_bonus SET status='given', released_at=?, released_by=? WHERE sale_id=? AND status='frozen'",
                      (t, uid, int(sale_id)))
        else:
            if c.execute("SELECT 1 FROM shop_bonus WHERE sale_id=? AND status='released'", (int(sale_id),)).fetchone():
                return False, "Бонус уже перешёл в баллы — снять отметку нельзя."
            c.execute("UPDATE shop_bonus SET status='frozen', released_at=NULL, released_by=NULL WHERE sale_id=? AND status='given'",
                      (int(sale_id),))
        c.execute("UPDATE shop_sales SET bonus_got=? WHERE id=?", (int(bool(on)), int(sale_id)))
    return True, "✅ Бонус получен" if on else "Отметка «Бонус получен» снята"


def set_contract(uid: int, sale_id: int, contract):
    """Карточка клиента → «Рассрочки» → «📄 Номер договора» (только руководитель)."""
    import re
    if not _owner(uid):
        return False, "Номер договора меняет только руководитель."
    con = re.sub(r"\s+", " ", str(contract or "")).strip()[:40]
    with core.db() as c:
        if not c.execute("UPDATE shop_sales SET contract=? WHERE id=?", (con, int(sale_id))).rowcount:
            return False, "Продажа не найдена."
        c.execute("UPDATE shop_bonus SET contract=? WHERE sale_id=?", (con, int(sale_id)))
    return True, f"📄 Договор №{con}" if con else "Номер договора убран"


def set_frozen(uid: int, sale_id: int, amount):
    """«❄︎ Бонус» у договора (только руководитель): поставить / изменить замороженный бонус (210 дней от даты продажи),
    0 — убрать. Одна запись бонуса на договор (без дублей)."""
    from datetime import datetime, timedelta
    import erp_clients
    if not _owner(uid):
        return False, "Бонус меняет только руководитель."
    try:
        v = round(float(str(amount if amount is not None else "").replace(" ", "").replace(",", ".") or 0), 2)
    except ValueError:
        return False, "Введите сумму."
    if v < 0:
        return False, "Сумма не может быть меньше нуля."
    with core.db() as c:
        s = c.execute("SELECT * FROM shop_sales WHERE id=?", (int(sale_id),)).fetchone()
        if not s or s["status"] != "ok":
            return False, "Продажа не найдена."
        if v > (s["amount"] or 0):
            return False, "Бонус больше суммы договора."
        b = c.execute("SELECT * FROM shop_bonus WHERE sale_id=? ORDER BY id DESC", (s["id"],)).fetchone()
        if b and b["status"] == "released":
            return False, "Бонус уже перешёл в баллы — менять его нельзя (баллы — во вкладке «Бонусы»)."
        old = b["amount"] if b and b["status"] in ("frozen", "given") else 0
        tail = f" (договор {s['contract'] or '№' + str(s['id'])})"
        now = core.now().strftime(core.FMT)
        if v == 0:
            if not old:
                return True, "Бонуса и так нет."
            c.execute("UPDATE shop_bonus SET status='cancelled', released_at=?, released_by=? WHERE id=?", (now, uid, b["id"]))
            c.execute("UPDATE shop_sales SET bonus_amount=MAX(0, COALESCE(bonus_amount, 0)-?), bonus_frozen=0 WHERE id=?", (old, s["id"]))
            erp_clients._blog(c, s["client_id"], "frozen", f"Убран замороженный бонус {erp_clients._sum(old)}" + tail, -old, uid)
            return True, "Бонус убран"
        fm = s["freeze_m"] if "freeze_m" in s.keys() else None
        until = (datetime.strptime(s["created_at"], core.FMT) + timedelta(days=freeze_days(fm))).strftime(core.FMT)
        if b:
            st = "given" if b["status"] == "given" else "frozen"
            c.execute("UPDATE shop_bonus SET amount=?, status=?, unfreeze_at=CASE WHEN ?='frozen' AND status<>'frozen' THEN ? ELSE unfreeze_at END, "
                      "released_at=CASE WHEN ?='given' THEN released_at ELSE NULL END, contract=COALESCE(NULLIF(contract, ''), ?) WHERE id=?",
                      (v, st, st, until, st, s["contract"] or "", b["id"]))
        else:
            c.execute("INSERT INTO shop_bonus(client_id, sale_id, amount, unfreeze_at, contract) VALUES(?, ?, ?, ?, ?)",
                      (s["client_id"], s["id"], v, until, s["contract"] or ""))
        c.execute("UPDATE shop_sales SET bonus_amount=MAX(0, COALESCE(bonus_amount, 0)-?)+?, bonus_frozen=1 WHERE id=?", (old, v, s["id"]))
        erp_clients._blog(c, s["client_id"], "frozen", (f"Замороженный бонус: {erp_clients._sum(old)} → {erp_clients._sum(v)}" if old
                                                         else f"Добавлен замороженный бонус {erp_clients._sum(v)}") + tail, v - old, uid)
        nb = c.execute("SELECT status, unfreeze_at FROM shop_bonus WHERE sale_id=? AND status IN ('frozen', 'given') ORDER BY id DESC",
                       (s["id"],)).fetchone()
        if v > old and nb and nb["status"] == "frozen" and (s["company_id"] or 1) == 1:  # бонус увеличен — поздравление клиенту
            try:
                import erp_testbot
                u = nb["unfreeze_at"] or until
                erp_testbot.notify_bonus_up(c, s["client_id"], "bonus_up", c={"contract": s["contract"] or "", "id": s["id"]},
                                            old=erp_clients._sum(old), new=erp_clients._sum(v), d=f"{u[8:10]}.{u[5:7]}.{u[:4]}")
            except Exception:  # noqa: BLE001
                logging.exception("бонус увеличен: сообщение клиенту")
    return True, f"❄︎ Бонус {erp_clients._sum(v)} — станет баллами {until[8:10]}.{until[5:7]}.{until[:4]}"


_RM = {"uz": "⏳ {c} bo'yicha {n} ta almashtirish qoldi. Muddati — {d} gacha, keyin yonib ketadi.\n"
             "Almashtirish faqat {w} kunlari: Kabinet → Bo'lib to'lash → shartnoma → «🔁 Almashtirish».",
       "ru": "⏳ По {c} осталось обменов: {n}. Срок — до {d}, потом сгорят.\n"
             "Обмен только в эти дни: {w}. Кабинет → Bo'lib to'lash → договор → «🔁 Обмен».",
       "en": "⏳ {c}: {n} exchange(s) left. Valid until {d}, then they expire.\n"
             "Exchange days: {w}. Cabinet → Installments → contract → «🔁 Exchange»."}
_CN = {"uz": ("Shartnoma №{c}", "Xarid №{s}"), "ru": ("договору №{c}", "покупке №{s}"), "en": ("Contract #{c}", "Purchase #{s}")}
_DN = {"uz": ["dushanba", "seshanba", "chorshanba", "payshanba", "juma", "shanba", "yakshanba"],
       "ru": ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"],
       "en": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]}


def _bot_uid(c, cid: int):
    try:
        import erp_testbot
        u = erp_testbot.trial_bot_uid(cid)
        if u:
            return u
    except Exception:  # noqa: BLE001
        logging.exception("обмен: кому напомнить")
    r = c.execute("SELECT bot_uid FROM shop_clients WHERE id=?", (cid,)).fetchone()
    if r and r["bot_uid"] and c.execute("SELECT 1 FROM clients WHERE user_id=?", (r["bot_uid"],)).fetchone():
        return r["bot_uid"]
    return None


def reminders() -> int:
    """Раз в сутки (shop.daily): за 3 дня до конца срока обменов — сообщение клиенту в XUPING Bonus (по договору один раз)."""
    init()
    t = core.now()
    sent = 0
    with core.db() as c:
        rows = c.execute("SELECT id, client_id, contract, created_at, COALESCE(exch_total, 0) - COALESCE(exch_used, 0) AS left FROM shop_sales "
                         "WHERE status='ok' AND COALESCE(exch_total, 0) > COALESCE(exch_used, 0) AND client_id IS NOT NULL").fetchall()
        for r in rows:
            d = till(r["created_at"])
            if not d or not (0 <= (d - t.date()).days <= REMIND_DAYS):
                continue
            uid = _bot_uid(c, r["client_id"])
            if not uid or not core.flag_once(f"exch_remind:{r['id']}"):
                continue
            cl = c.execute("SELECT lang FROM clients WHERE user_id=?", (uid,)).fetchone()
            lang = (cl["lang"] if cl else "") or "uz"
            lang = lang if lang in _RM else "uz"
            cn = _CN[lang][0].format(c=r["contract"]) if r["contract"] else _CN[lang][1].format(s=r["id"])
            text = _RM[lang].format(c=cn, n=r["left"], d=d.strftime("%d.%m.%Y"), w=", ".join(_DN[lang][i] for i in days()))
            c.execute("INSERT INTO outbox(chat_id, text, via) VALUES(?, ?, 'client')", (uid, text))
            sent += 1
    return sent
