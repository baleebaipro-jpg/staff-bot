"""Инвестиции сотрудников в товар компании (по принципам шариата: без процентов
и без вкладов — сотрудник инвестирует капитал в товар и получает долю прибыли).

Термины в текстах: «инвестиция», «капитал», «доля прибыли», «ожидаемая прибыль».
НЕ используем: «вклад», «проценты», «ставка», «годовых», «начисления».

Инвестиция на 12 месяцев, доля прибыли зависит от того, как прошёл каждый месяц.

Каждый месяц (30-го числа, в феврале — в последний день) руководитель
выбирает уровень месяца: слабый / средний / хороший. Уровень задаёт годовую
ориентир прибыли за год (18% / 20,5% / 23% — только для расчёта, сотрудникам не показывается);
за месяц распределяется 1/12 от него.
Все 12 месяцев слабые — инвестор получает 18%, все хорошие — 23%,
вперемешку — среднее между ними.

Вклад работает с дня подтверждения: первый и последний календарные месяцы
засчитываются частично, по дням (подтвердили 21 ноября — за ноябрь
распределяется 10/30 месячной доли, за ноябрь следующего года — 20/30).

Жизнь инвестиции:
    pending   — заявка, ждёт руководителя (сотрудник может отменить)
    active    — капитал получен, работает в товаре
      ├ rating  — срок закончился, но последний месяц ещё не оценён
      └ matured — срок закончился, все месяцы оценены — можно выплатить
    paid      — выплачено (сумма выплаты запоминается)
    withdrawn — досрочный выход: возвращён только капитал
    rejected  — заявку отклонил руководитель
    cancelled — сотрудник отменил заявку
"""
import calendar
import json
import os
import re
from datetime import date, datetime, timedelta

import config
import core

ENABLED = getattr(config, "INVEST_ENABLED", True)      # всем сотрудникам (участие по заявке)
OWNER_PREVIEW = getattr(config, "INVEST_OWNER_PREVIEW", False)
# Раздел работает (заявки, кнопки в группе, оценка месяца, сроки): для всех или для людей из списка руководителя.
ON = bool(ENABLED or OWNER_PREVIEW)


def open_for(uid, via: str = "staff") -> bool:
    """Раздел открыт этому человеку.
    via — откуда открыт кабинет: staff (RADI TEAM) или client (XUPING Bonus).
    Руководителю — всегда (в боте сотрудников); остальным — если руководитель добавил в список
    «Кому можно инвестировать» (сотрудник — в RADI TEAM, клиент — в XUPING Bonus) или раздел открыт всем (ENABLED)."""
    if not uid or not ON:
        return False
    if via == "client":
        return listed(uid) == "client" or claim(uid)
    if core.is_admin(uid):
        return True
    if not core.employee(uid):
        return False
    return bool(ENABLED or listed(uid) == "staff")


# ---------- инвестиции, добавленные вручную в карточке клиента RADI ERP ----------

def erp_bot_uid(cid: int):
    """Telegram id клиента ERP в XUPING Bonus: привязка bot_uid или тот же номер в базе клиентов бота."""
    import re as _re
    with core.db() as c:
        r = c.execute("SELECT bot_uid, phone, phone2 FROM shop_clients WHERE id=?", (cid,)).fetchone()
        if not r:
            return None
        if r["bot_uid"]:
            return int(r["bot_uid"])
        for ph in (r["phone"], r["phone2"]):
            t = _re.sub(r"\D", "", str(ph or ""))[-9:]
            if len(t) == 9:
                x = c.execute("SELECT user_id FROM clients WHERE phone LIKE ? ORDER BY user_id LIMIT 1", ("%" + t,)).fetchone()
                if x:
                    return int(x["user_id"])
    return None


def erp_name(cid) -> str:
    try:
        with core.db() as c:
            r = c.execute("SELECT name, phone FROM shop_clients WHERE id=?", (cid,)).fetchone()
        return f"{r['name'] or '—'} (клиент ERP, {r['phone'] or ''})" if r else "клиент ERP"
    except Exception:  # noqa: BLE001
        return "клиент ERP"


def claim(uid) -> bool:
    """Клиент пришёл в XUPING Bonus: инвестиции, добавленные на него вручную в ERP (по номеру), становятся его;
    он попадает в список «Кому можно инвестировать». True — есть такие инвестиции."""
    try:
        cl = core.get_client(uid) or {}
        ec = core.erp_client(cl.get("phone") or "")
        with core.db() as c:
            ids = {ec["id"]} if ec else set()
            ids |= {r[0] for r in c.execute("SELECT id FROM shop_clients WHERE bot_uid=?", (uid,))}
            if not ids:
                return False
            q = ",".join("?" * len(ids))
            n = c.execute(f"UPDATE investments SET user_id=? WHERE user_id IS NULL AND erp_client_id IN ({q})", (uid, *ids)).rowcount
            if not n:
                return False
            r = c.execute("SELECT status FROM invest_access WHERE user_id=?", (uid,)).fetchone()
            if not r or r["status"] != "approved":
                now = core.now().strftime(core.FMT)
                c.execute("INSERT OR REPLACE INTO invest_access(user_id, status, plan_amount, note, created_at, decided_at, kind, "
                          "added_by) VALUES(?, 'approved', '', '', ?, ?, 'client', NULL)", (uid, now, now))
        return True
    except Exception:  # noqa: BLE001
        return False


def _parse_day(s):
    s = str(s or "").strip()
    for f in (DAY, "%d.%m.%Y"):
        try:
            return datetime.strptime(s, f).date()
        except ValueError:
            pass
    return None


def manual_add(by: int, cid: int, d: dict):
    """ERP → карточка клиента → «Инвестиции» → «＋ Добавить»: деньги уже получены, инвестиция работает с даты начала
    (можно задним числом). Клиент в боте — попадает в список и получает сообщение; не в боте — увидит, когда зайдёт."""
    itype = d.get("itype") if d.get("itype") in ("mudaraba", "murabaha") else "mudaraba"
    cur = d.get("currency") if d.get("currency") in CURRENCIES else DEFAULT_CUR
    try:
        months = int(d.get("months") or 0)
        amount = _parse_amount(d.get("amount", ""), cur)
    except (TypeError, ValueError, OverflowError):
        return False, "Проверьте сумму и срок."
    st = settings()
    if itype == "murabaha":
        if months not in st["murabaha_terms"]:
            return False, "Выберите срок рассрочки."
        rate = mur_pct(amount, cur, st)
        if rate is None:
            lo, hi = mur_range(cur, st)
            return False, f"Сумма Мурабахи — от {money(lo, cur)} до {money(hi, cur)}."
    else:
        if months not in TERMS:
            return False, "Выберите срок."
        if amount <= 0:
            return False, "Введите сумму."
        rate = None
    start = _parse_day(d.get("start")) or _today()
    if start > _today():
        return False, "Дата начала не может быть в будущем."
    end = add_months(start, months)
    try:
        done = int(d.get("paid_count") or 0) if itype == "murabaha" else 0
    except (TypeError, ValueError):
        done = 0
    if not 0 <= done <= months:
        return False, f"Уже выплачено — от 0 до {months}."
    with core.db() as c:
        if not c.execute("SELECT 1 FROM shop_clients WHERE id=?", (cid,)).fetchone():
            return False, "Клиент не найден."
    uid = erp_bot_uid(cid)
    now = core.now().strftime(core.FMT)
    with core.db() as c:
        if uid:
            r = c.execute("SELECT status FROM invest_access WHERE user_id=?", (uid,)).fetchone()
            if not r or r["status"] != "approved":
                c.execute("INSERT OR REPLACE INTO invest_access(user_id, status, plan_amount, note, created_at, decided_at, kind, "
                          "added_by) VALUES(?, 'approved', '', '', ?, ?, 'client', ?)", (uid, now, now, by))
        inv_id = c.execute(
            "INSERT INTO investments(user_id, amount, months, rate, status, created_at, decided_at, start_date, end_date, currency, kind, "
            "itype, erp_client_id) VALUES(?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, 'client', ?, ?)",
            (uid, amount, months, rate, now, now, start.strftime(DAY), end.strftime(DAY), cur, itype if itype == "murabaha" else None,
             cid)).lastrowid
        if done:  # выплаты, сделанные до добавления в ERP, — сразу ✅ получены
            m = mur_calc(amount, cur, months, rate)
            for n in range(1, done + 1):
                part = m["monthly"] if n < months else rnd(m["total"] - m["monthly"] * (months - 1), cur)
                c.execute("INSERT OR REPLACE INTO invest_payouts(inv_id, n, amount, paid_at, paid_by, received_at, note) "
                          "VALUES(?, ?, ?, ?, ?, ?, 'manual')", (inv_id, n, part, now, by, now))
            if done == months:
                c.execute("UPDATE investments SET status='paid', paid_at=?, paid_amount=? WHERE id=?", (now, m["total"], inv_id))
            if uid:
                c.execute("UPDATE invest_access SET murabaha=1 WHERE user_id=?", (uid,))
        who = person(uid) if uid else erp_name(cid)
        what = "Рассрочка (Мурабаха)" if itype == "murabaha" else "Инвестиция в торговлю"
        notify_team(c, f"✍️ Добавлено вручную в ERP ({core.name(by)}): {what} №{inv_id}\n👤 {who}\n"
                       f"Капитал: {money(amount, cur)} · {months} мес. · {start:%d.%m.%Y} — {end:%d.%m.%Y}"
                       + (f"\nУже выплачено: {done} из {months}" if done else ""))
        if uid:
            tell(c, uid, f"✅ {what}: {money(amount, cur)} на {months} мес. ({start:%d.%m.%Y} — {end:%d.%m.%Y}). Подробности — в кабинете, раздел «Инвестиции».",
                 f"✅ {'Murobaha' if itype == 'murabaha' else 'Savdoga investitsiya'}: {money(amount, cur)} — {months} oyga "
                 f"({start:%d.%m.%Y} — {end:%d.%m.%Y}). Batafsil — kabinetda, «Investitsiyalar» bo'limida.")
    return True, f"✅ Инвестиция добавлена: {money(amount, cur)} · {months} мес." + ("" if uid else " · клиент увидит, когда зайдёт в XUPING Bonus")


def for_erp_client(cid: int) -> dict:
    """Карточка клиента ERP: его инвестиции (добавленные в ERP и поданные из бота) и итоги."""
    today, rated = _today(), ratings()
    uid = erp_bot_uid(cid)
    with core.db() as c:
        rows = [_row(r, today, rated) for r in c.execute(
            "SELECT * FROM investments WHERE (erp_client_id=? OR (user_id IS NOT NULL AND user_id=?)) AND status!='cancelled' "
            "ORDER BY id DESC", (cid, uid or -1))]
    live = [r for r in rows if r["status"] in ("active", "rating", "matured")]
    return {"items": rows, "in_bot": bool(uid), "invested": by_cur(live, "amount"), "payout": by_cur(live, "payout"),
            "terms": TERMS, "mur_terms": settings()["murabaha_terms"], "kinds": settings()["types"]}


def admin_ok(uid) -> bool:
    """Управлять инвестициями: руководитель бота — всегда; в ERP — у кого руководитель включил право «💰 Инвестиции»."""
    if uid is None:
        return False
    if core.is_admin(uid):
        return True
    try:
        with core.db() as c:
            for r in c.execute("SELECT perms FROM shop_access WHERE user_id=?", (uid,)):
                if "invest" in json.loads(r["perms"] or "[]"):
                    return True
    except Exception:  # noqa: BLE001
        return False
    return False


def listed(uid):
    """Есть ли человек в списке «Кому можно инвестировать»: 'staff' / 'client' / None."""
    with core.db() as c:
        r = c.execute("SELECT status, kind FROM invest_access WHERE user_id=?", (uid,)).fetchone()
    if not r or r["status"] != "approved":
        return None
    return r["kind"] or "staff"
SOON_TEXT = "💰 Раздел «Инвестиции» скоро появится ⏳"
TERM = getattr(config, "INVEST_TERM_MONTHS", 12)
# Виды инвестиций — срок в месяцах. Ориентиры прибыли, суммы и досрочный выход у всех одинаковые.
TERMS = list(getattr(config, "INVEST_TERMS", [6, 12, 18, 24]))
TERMS_TEXT = ", ".join(map(str, TERMS[:-1])) + (" или " + str(TERMS[-1]) if len(TERMS) > 1 else str(TERMS[0]))
LEVELS = getattr(config, "INVEST_LEVELS", {
    "weak": {"title": "Слабый", "emoji": "🟠", "annual": 18.0},
    "mid": {"title": "Средний", "emoji": "🟡", "annual": 20.5},
    "good": {"title": "Хороший", "emoji": "🟢", "annual": 23.0},
})
RATE_DAY = getattr(config, "INVEST_RATE_DAY", 30)
RATE_TIME = getattr(config, "INVEST_RATE_TIME", "10:00")
MIN_AMOUNT = getattr(config, "INVEST_MIN", 0)
MAX_AMOUNT = getattr(config, "INVEST_MAX", 10 ** 12)
CURRENCY = getattr(config, "INVEST_CURRENCY", "сум")
# Валюты: капитал и выплата — в той же валюте, в которой инвестировали.
CURRENCIES = getattr(config, "INVEST_CURRENCIES", {
    "UZS": {"title": "Сум", "sign": CURRENCY, "min": MIN_AMOUNT, "max": MAX_AMOUNT, "cents": False},
    "USD": {"title": "Доллар", "sign": "$", "min": 100, "max": 100_000, "cents": True},
})
DEFAULT_CUR = next(iter(CURRENCIES))
DAY = "%Y-%m-%d"
UZ_MONTHS = ["yanvar", "fevral", "mart", "aprel", "may", "iyun", "iyul", "avgust", "sentabr", "oktabr", "noyabr", "dekabr"]
UZ_LEVELS = {"weak": "sust", "mid": "o'rtacha", "good": "yaxshi"}
MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь",
          "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]

_annual = [v["annual"] for v in LEVELS.values()]
ANNUAL_MIN, ANNUAL_MAX = min(_annual), max(_annual)


# ---------- куда слать: группа с темами или руководителям в личку ----------
# Группа — INVEST_CHAT_ID в config.py (или команда /investchat в группе).
# Тема для каждого вида сообщений — INVEST_TOPICS в config.py.
TOPICS = getattr(config, "INVEST_TOPICS", {})


def group(c=None):
    """ID группы для инвестиций или None (тогда — личка руководителей)."""
    try:
        if c is not None:
            r = c.execute("SELECT value FROM flags WHERE name='invest_chat'").fetchone()
        else:
            with core.db() as c2:
                r = c2.execute("SELECT value FROM flags WHERE name='invest_chat'").fetchone()
    except Exception:
        r = None
    if r is not None:  # задано командой /investchat («» — отключено)
        return int(r["value"].partition(":")[0]) if r["value"] else None
    return getattr(config, "INVEST_CHAT_ID", None)


def set_group(chat_id) -> None:
    with core.db() as c:
        c.execute("INSERT OR REPLACE INTO flags(name, value) VALUES('invest_chat', ?)", (str(chat_id or ""),))


def topic(kind: str):
    """Номер темы для вида сообщения. Тема 1 — «General», туда шлём без номера."""
    t = TOPICS.get(kind)
    return None if t in (None, 1) else t


def notify_team(c, text: str, buttons=None, kind: str = "new", photo: str = None) -> None:
    """Сообщение по инвестициям: в нужную тему группы, иначе руководителям в личку.
    kind: new — заявки, payout — выплаты по сроку, early — досрочный выход, access — заявки на участие, rating — оценка месяца."""
    markup = json.dumps(buttons, ensure_ascii=False) if buttons else None
    chat = group(c)
    if not chat:
        for a in config.ADMINS:
            c.execute("INSERT INTO outbox(chat_id, text, markup, photo) VALUES(?, ?, ?, ?)", (a, text, markup, photo))
        return
    c.execute("INSERT INTO outbox(chat_id, text, markup, thread_id, photo) VALUES(?, ?, ?, ?, ?)",
              (chat, text, markup, topic(kind), photo))


# ---------- вспомогательное ----------

def cur_of(code) -> str:
    return code if code in CURRENCIES else DEFAULT_CUR


def rnd(x, cur=None):
    """Округление суммы: сум — до целого, доллар — до центов."""
    return round(x, 2) if CURRENCIES[cur_of(cur)].get("cents") else int(round(x))


def money(n, cur=None) -> str:
    c = CURRENCIES[cur_of(cur)]
    n = rnd(n or 0, cur)
    if isinstance(n, float) and n != int(n):
        txt = f"{n:,.2f}".replace(",", " ").replace(".", ",")
    else:
        txt = f"{int(n):,}".replace(",", " ")
    return f"{txt} {c['sign']}"


def by_cur(rows, key) -> dict:
    """Сумма по валютам: {'UZS': 1000000, 'USD': 500}."""
    out = {}
    for r in rows:
        k = cur_of(r.get("currency"))
        out[k] = rnd(out.get(k, 0) + (key(r) if callable(key) else r[key]), k)
    return out


def money_multi(d: dict) -> str:
    """{'UZS': 1000, 'USD': 5} → «1 000 сум · 5 $»; пусто — «0 сум»."""
    parts = [money(v, k) for k, v in d.items() if v]
    return " · ".join(parts) or money(0)


def person(uid: int) -> str:
    """Имя для сообщений: сотрудник / руководитель — из списка команды, клиент — из базы клиентов."""
    if not uid:
        return "клиент ERP"
    if uid in config.EMPLOYEES or core.is_admin(uid):
        return core.name(uid)
    try:
        cl = core.get_client(uid) or {}
    except Exception:  # noqa: BLE001
        cl = {}
    nm = core.client_full_name(cl) or str(uid)
    return f"{nm} (клиент{', ' + cl['phone'] if cl.get('phone') else ''})"


def is_client(c, uid: int) -> bool:
    r = c.execute("SELECT kind FROM invest_access WHERE user_id=?", (uid,)).fetchone()
    return bool(r and r["kind"] == "client")


def uz(uid: int) -> bool:
    """Клиент XUPING Bonus с узбекским языком — сообщения и ответы ему по-узбекски."""
    if listed(uid) != "client":
        return False
    try:
        return ((core.get_client(uid) or {}).get("lang") or "uz") == "uz"
    except Exception:  # noqa: BLE001
        return False


def T(uid: int, ru: str, uz_text: str) -> str:
    return uz_text.replace(" сум", " so'm") if uz(uid) else ru


def tell(c, uid: int, text: str, uz_text: str = None, photo: str = None, buttons=None) -> None:
    """Сообщение инвестору: клиенту — в XUPING Bonus (по-узбекски, если язык uz), сотруднику — в RADI TEAM."""
    if not uid:  # клиент ERP ещё не в боте — увидит в кабинете, когда зайдёт
        return
    markup = json.dumps(buttons, ensure_ascii=False) if buttons else None
    if is_client(c, uid):
        if uz_text and uz(uid):
            text = uz_text.replace(" сум", " so'm")
        c.execute("INSERT INTO outbox(chat_id, text, via, photo, markup) VALUES(?, ?, 'client', ?, ?)", (uid, text, photo, markup))
    elif photo or markup:
        c.execute("INSERT INTO outbox(chat_id, text, photo, markup, via) VALUES(?, ?, ?, ?, 'staff')", (uid, text, photo, markup))
    else:
        core.notify(c, uid, text)


def pct(x) -> str:
    return f"{round(x, 2):g}%".replace(".", ",")


def add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def month_title(ym: str) -> str:
    y, m = map(int, ym.split("-"))
    return f"{MONTHS[m - 1].capitalize()} {y}"


def rate_day(ym: str) -> date:
    """Когда можно оценить месяц: 30-е число (в феврале — последний день)."""
    y, m = map(int, ym.split("-"))
    return date(y, m, min(RATE_DAY, calendar.monthrange(y, m)[1]))


def month_weights(start: date, end: date) -> list:
    """[('2026-11', 0.333), ('2026-12', 1.0), ...] — какая доля каждого
    календарного месяца приходится на инвестицию [start, end)."""
    out = []
    cur = date(start.year, start.month, 1)
    while cur < end:
        days_in = calendar.monthrange(cur.year, cur.month)[1]
        nxt = cur + timedelta(days=days_in)
        days = (min(end, nxt) - max(start, cur)).days
        if days > 0:
            out.append((cur.strftime("%Y-%m"), days / days_in))
        cur = nxt
    return out


# ---------- виды инвестиций и настройки (кабинет → 💰 Инвестиции → ⚙️) ----------
# mudaraba — инвестиция в торговлю (доля прибыли по итогам месяцев);
# murabaha — рассрочка: наценка % в месяц по ступеням суммы (в $; сумы — по курсу), выплата ровными частями каждый месяц;
# wadiah — депозит (хранение), пока «скоро».
KINDS = {"mudaraba": "Инвестиция в торговлю (Мудараба)", "murabaha": "Рассрочка (Мурабаха)", "wadiah": "Депозит (Вадиа)"}
DEFAULT_SETTINGS = {
    "types": {"mudaraba": True, "murabaha": True, "wadiah": True},
    "usd_rate": getattr(config, "INVEST_USD_RATE", 12800),
    "murabaha_terms": [6, 12, 24],
    "murabaha_pct": 1.5,  # наценка Мурабахи — всем одна, % в месяц (решение владельца: без ступеней по сумме)
}
REMIND_DAYS = 2  # инвестор не нажал «✅ Получил» — напомнить ему и сообщить руководителю


def settings() -> dict:
    st = json.loads(json.dumps(DEFAULT_SETTINGS))
    saved = core.flag_json("invest_settings") or {}
    for k, v in saved.items():
        if k == "types" and isinstance(v, dict):
            st["types"].update({t: bool(on) for t, on in v.items() if t in KINDS})
        elif k in st:
            st[k] = v
    return st


def save_settings(d: dict):
    """Руководитель меняет виды (вкл / выкл), курс $, наценку и сроки Мурабахи."""
    st = settings()
    try:
        if "types" in d:
            st["types"].update({t: bool(on) for t, on in (d["types"] or {}).items() if t in KINDS})
        if "usd_rate" in d:
            r = float(str(d["usd_rate"]).replace(" ", "").replace(",", "."))
            if not 100 <= r <= 1_000_000:
                return False, "Курс доллара — числом, например 12 800."
            st["usd_rate"] = round(r, 2)
        if "murabaha_terms" in d:
            t = sorted({int(x) for x in d["murabaha_terms"] if 1 <= int(x) <= 120})
            if not t:
                return False, "Укажите сроки рассрочки, например 6, 12, 24."
            st["murabaha_terms"] = t
        if "murabaha_pct" in d:
            p = float(str(d["murabaha_pct"]).replace(",", "."))
            if not 0 < p <= 20:
                return False, "Наценка — от 0,1 до 20 % в месяц."
            st["murabaha_pct"] = round(p, 2)
    except (TypeError, ValueError, KeyError):
        return False, "Проверьте числа."
    core.flag_json("invest_settings", st)
    return True, "⚙️ Настройки инвестиций сохранены"


def kind_on(kind: str) -> bool:
    return bool(settings()["types"].get(kind, False))


def mur_pct(amount, cur: str, st: dict = None):
    """Наценка Мурабахи, % в месяц — одна для всех (настройки). None — сумма вне допустимой."""
    st = st or settings()
    lo, hi = mur_range(cur, st)
    if not amount or float(amount) < lo or float(amount) > hi:
        return None
    return float(st.get("murabaha_pct") or 1.5)


def mur_calc(amount, cur: str, months: int, pct: float) -> dict:
    """Мурабаха: наценка за весь срок, всего к выплате и ровная часть в месяц."""
    markup = rnd(amount * pct * months / 100, cur)
    total = rnd(amount + markup, cur)
    return {"pct": pct, "pct_total": round(pct * months, 2), "markup": markup, "total": total,
            "monthly": rnd(total / months, cur)}


def pct_s(x) -> str:
    return f"{float(x):g}".replace(".", ",")


MUR_MAX_USD = 200_000  # самая большая рассрочка (в сумах — по курсу)


def mur_range(cur: str, st: dict = None):
    """Мин. и макс. сумма Мурабахи в валюте."""
    st = st or settings()
    c = CURRENCIES[cur_of(cur)]
    top = MUR_MAX_USD if c.get("cents") else rnd(MUR_MAX_USD * float(st["usd_rate"]), cur)
    return c.get("min") or 1, max(c.get("max") or 0, top)


def _today() -> date:
    return core.now().date()


def _d(s: str) -> date:
    return datetime.strptime(s, DAY).date()


def ratings() -> dict:
    """{'2026-11': 'good', ...}"""
    with core.db() as c:
        return {r["month"]: r["level"] for r in c.execute("SELECT month, level FROM invest_months")}


def monthly_rate(level: str) -> float:
    """% за полный месяц для уровня."""
    return LEVELS[level]["annual"] / 12


# ---------- расчёт по одному вкладу ----------

def _row(r, today: date, rated: dict) -> dict:
    d = dict(r)
    if d.get("itype") == "murabaha":
        return _row_mur(d, today)
    d["itype"] = "mudaraba"
    amount = d["amount"]
    cur = d["currency"] = cur_of(d.get("currency"))
    R = lambda x: rnd(x, cur)
    d["created"] = datetime.strptime(d["created_at"][:10], DAY).strftime("%d.%m.%Y")
    d["min_total"] = R(amount * ANNUAL_MIN / 100 * d["months"] / 12)
    d["max_total"] = R(amount * ANNUAL_MAX / 100 * d["months"] / 12)
    d["accrued"], d["progress"], d["days_left"], d["months_list"] = 0, 0, None, []
    if d["status"] in ("active", "paid") and d["start_date"]:
        start, end = _d(d["start_date"]), _d(d["end_date"])
        accrued, rest_w = 0.0, 0.0
        for ym, w in month_weights(start, end):
            lvl = rated.get(ym)
            earned = amount * w * monthly_rate(lvl) / 100 if lvl else 0
            accrued += earned
            if not lvl:
                rest_w += w
            if lvl or rate_day(ym) <= today or ym <= today.strftime("%Y-%m"):
                d["months_list"].append({"month": ym, "title": month_title(ym), "share": round(w * 100),
                                         "level": lvl, "earned": R(earned)})
        d["accrued"] = R(accrued)
        d["min_total"] = R(accrued + amount * rest_w * ANNUAL_MIN / 12 / 100)
        d["max_total"] = R(accrued + amount * rest_w * ANNUAL_MAX / 12 / 100)
        span = max(1, (end - start).days)
        passed = span if d["status"] == "paid" else min(span, max(0, (today - start).days))
        d["progress"] = round(passed / span * 100, 1)
        d["days_left"] = max(0, (end - today).days)
        d["start"], d["end"] = start.strftime("%d.%m.%Y"), end.strftime("%d.%m.%Y")
        if d["status"] == "active" and today >= end:
            d["status"] = "matured" if rest_w == 0 else "rating"
    d["early"] = bool(d.get("early_at")) and d["status"] == "active"
    d["early_info"] = json.loads(d["early_info"]) if d.get("early_info") else None
    d["pay_method_title"] = PAY_METHODS.get(d.get("pay_method") or "", "")
    d.pop("pay_report", None)
    if d["status"] in ("paid", "withdrawn") and d.get("paid_amount") is not None:
        d["payout"] = d["paid_amount"]
        d["accrued"] = R(d["paid_amount"] - amount)
    else:
        d["payout"] = R(amount + d["accrued"])
    d["percent"] = round(d["accrued"] / amount * 100, 2) if amount else 0
    p = payouts(d["id"]).get(0) if d["status"] == "paid" else None
    d["final"] = {"paid_at": _dm(p["paid_at"]), "received_at": _dm(p["received_at"])} if p else None
    d["wait"] = [{"n": 0, "amount": d["payout"], "date": _dm(p["paid_at"])}] if p and not p["received_at"] else []
    d["received"] = d["payout"] if d["status"] == "paid" and not d["wait"] else 0
    return d


def _row_mur(d: dict, today: date) -> dict:
    """Мурабаха: сумма к выплате известна заранее, выплата ровными частями каждый месяц (график)."""
    amount = d["amount"]
    cur = d["currency"] = cur_of(d.get("currency"))
    m = mur_calc(amount, cur, d["months"], float(d["rate"] or 0))
    d.update(m)
    d["created"] = datetime.strptime(d["created_at"][:10], DAY).strftime("%d.%m.%Y")
    d["min_total"] = d["max_total"] = m["markup"]
    d["accrued"], d["progress"], d["days_left"], d["months_list"], d["schedule"] = 0, 0, None, [], []
    if d["status"] in ("active", "paid") and d["start_date"]:
        start, end = _d(d["start_date"]), _d(d["end_date"])
        pays = payouts(d["id"])
        due = 0
        for i in range(1, d["months"] + 1):
            day = add_months(start, i)
            part = m["monthly"] if i < d["months"] else rnd(m["total"] - m["monthly"] * (d["months"] - 1), cur)
            p = pays.get(i)
            st = ("received" if p["received_at"] else "paid") if p else ("due" if day <= today else "future")
            if d["status"] == "paid" and not p:
                st = "received"
            past = st in ("received", "paid")
            due += past
            d["schedule"].append({"n": i, "date": day.strftime("%d.%m.%Y"), "amount": part, "past": past, "st": st,
                                  "paid_at": _dm(p["paid_at"]) if p else None, "received_at": _dm(p["received_at"]) if p else None})
        d["due_count"] = due
        d["received"] = rnd(sum(x["amount"] for x in d["schedule"] if x["st"] == "received"), cur)
        d["wait"] = [x for x in d["schedule"] if x["st"] == "paid"]
        d["accrued"] = rnd(m["markup"] * due / d["months"], cur)
        span = max(1, (end - start).days)
        passed = span if d["status"] == "paid" else min(span, max(0, (today - start).days))
        d["progress"] = round(passed / span * 100, 1)
        d["days_left"] = max(0, (end - today).days)
        d["start"], d["end"] = start.strftime("%d.%m.%Y"), end.strftime("%d.%m.%Y")
        nxt = next((x for x in d["schedule"] if not x["past"]), None)
        d["next_pay"] = nxt
        if d["status"] == "active" and today >= end and nxt:
            d["status"] = "matured"
    d["early"] = bool(d.get("early_at")) and d["status"] == "active"
    d["early_info"] = json.loads(d["early_info"]) if d.get("early_info") else None
    d["pay_method_title"] = PAY_METHODS.get(d.get("pay_method") or "", "")
    d.pop("pay_report", None)
    if d["status"] in ("paid", "withdrawn") and d.get("paid_amount") is not None:
        d["payout"] = d["paid_amount"]
    else:
        d["payout"] = rnd(amount + d["accrued"], cur)
    d["percent"] = round(d["accrued"] / amount * 100, 2) if amount else 0
    return d


# ---------- выплаты: «💸 Оплатил» (руководитель) → «✅ Получил» (инвестор) ----------

def _dm(s):
    return datetime.strptime(s[:10], DAY).strftime("%d.%m.%Y") if s else None


def payouts(inv_id: int) -> dict:
    """{n: строка invest_payouts}; n=0 — итоговая выплата Мудараба."""
    with core.db() as c:
        return {r["n"]: dict(r) for r in c.execute("SELECT * FROM invest_payouts WHERE inv_id=?", (inv_id,))}


def _rcv_btn(uid, inv_id: int, n: int):
    return [[(T(uid, "✅ Получил", "✅ Oldim"), f"inv_rcv:{inv_id}:{n}")]] if uid else None


def pay_out(by: int, inv_id: int, n: int):
    """Руководитель: «💸 Оплатил» выплату №n Мурабахи. Инвестор получает сообщение с кнопкой «✅ Получил».
    Инвестора нет в боте — выплата сразу закрыта."""
    today = _today()
    with core.db() as c:
        r = c.execute("SELECT * FROM investments WHERE id=?", (inv_id,)).fetchone()
    if not r or r["itype"] != "murabaha" or r["status"] != "active":
        return False, "Рассрочка не найдена или уже выплачена."
    row = _row(r, today, {})
    item = next((x for x in row["schedule"] if x["n"] == n), None)
    if not item:
        return False, "Выплата не найдена."
    if item["past"]:
        return False, "Эта выплата уже отмечена."
    first = next(x for x in row["schedule"] if not x["past"])
    if first["n"] != n:
        return False, f"Сначала отметьте выплату №{first['n']} ({first['date']})."
    cur, uid, now = row["currency"], r["user_id"], core.now().strftime(core.FMT)
    with core.db() as c:
        c.execute("INSERT OR REPLACE INTO invest_payouts(inv_id, n, amount, paid_at, paid_by, received_at) VALUES(?, ?, ?, ?, ?, ?)",
                  (inv_id, n, item["amount"], now, by, None if uid else now))
        last = n == row["months"]
        if last:
            c.execute("UPDATE investments SET status='paid', paid_at=?, paid_amount=? WHERE id=?", (now, row["total"], inv_id))
        who = person(uid) if uid else erp_name(r["erp_client_id"])
        notify_team(c, f"💸 Оплачено: рассрочка №{inv_id}, {who} — выплата {n} из {row['months']}: {money(item['amount'], cur)}"
                       + ("\n✔️ Это последняя выплата — рассрочка закрыта." if last else "")
                       + ("\nЖдём, когда инвестор нажмёт «✅ Получил»." if uid else ""), kind="payout")
        tell(c, uid, f"💸 Вам выплачено {money(item['amount'], cur)} — рассрочка №{inv_id}, выплата {n} из {row['months']}.\n"
                     f"Подтвердите, пожалуйста, что получили деньги.",
             f"💸 Sizga {money(item['amount'], cur)} to'landi — №{inv_id} murobaha, {n}/{row['months']} to'lov.\n"
             f"Iltimos, pulni olganingizni tasdiqlang.", buttons=_rcv_btn(uid, inv_id, n))
    return True, f"💸 Оплачено: {money(item['amount'], cur)} ({n} из {row['months']})" + ("" if uid else " · инвестора нет в боте — закрыто")


def received(uid: int, inv_id: int, n: int):
    """Инвестор: «✅ Получил» — выплата закрыта, руководителю сообщение. n=-1 — все оплаченные выплаты этой инвестиции."""
    if n < 0:
        with core.db() as c:
            ns = [r[0] for r in c.execute("SELECT n FROM invest_payouts p JOIN investments i ON i.id=p.inv_id "
                                          "WHERE p.inv_id=? AND i.user_id=? AND p.received_at IS NULL ORDER BY n", (inv_id, uid))]
        if not ns:
            return False, T(uid, "Выплата не найдена.", "To'lov topilmadi.")
        res = [received(uid, inv_id, k) for k in ns]
        return res[-1]
    with core.db() as c:
        r = c.execute("SELECT * FROM investments WHERE id=? AND user_id=?", (inv_id, uid)).fetchone()
        p = c.execute("SELECT * FROM invest_payouts WHERE inv_id=? AND n=?", (inv_id, n)).fetchone()
        if not r or not p:
            return False, T(uid, "Выплата не найдена.", "To'lov topilmadi.")
        if p["received_at"]:
            return True, T(uid, "✅ Уже подтверждено. Спасибо!", "✅ Allaqachon tasdiqlangan. Rahmat!")
        c.execute("UPDATE invest_payouts SET received_at=? WHERE inv_id=? AND n=?", (core.now().strftime(core.FMT), inv_id, n))
        cur = cur_of(r["currency"])
        what = f"выплата {n} из {r['months']}" if n else "итоговая выплата"
        notify_team(c, f"✅ {person(uid)} подтвердил(а) получение {money(p['amount'], cur)} — №{inv_id}, {what}.", kind="payout")
    return True, T(uid, f"✅ Спасибо! Получение {money(p['amount'], cur)} подтверждено.",
                   f"✅ Rahmat! {money(p['amount'], cur)} olingani tasdiqlandi.")


def check_receipts() -> None:
    """Оплачено, а инвестор не нажал «✅ Получил» за REMIND_DAYS дня — один раз напомнить ему и сообщить руководителю."""
    edge = (core.now() - timedelta(days=REMIND_DAYS)).strftime(core.FMT)
    with core.db() as c:
        rows = c.execute("SELECT p.*, i.user_id, i.currency, i.months FROM invest_payouts p JOIN investments i ON i.id=p.inv_id "
                         "WHERE p.received_at IS NULL AND p.reminded_at IS NULL AND p.paid_at<=?", (edge,)).fetchall()
        for p in rows:
            cur, uid = cur_of(p["currency"]), p["user_id"]
            c.execute("UPDATE invest_payouts SET reminded_at=? WHERE inv_id=? AND n=?",
                      (core.now().strftime(core.FMT), p["inv_id"], p["n"]))
            tell(c, uid, f"⏰ Напоминание: вам выплачено {money(p['amount'], cur)} (инвестиция №{p['inv_id']}). "
                         f"Получили? Нажмите «✅ Получил».",
                 f"⏰ Eslatma: sizga {money(p['amount'], cur)} to'langan (№{p['inv_id']}). Oldingizmi? «✅ Oldim» tugmasini bosing.",
                 buttons=_rcv_btn(uid, p["inv_id"], p["n"]))
            notify_team(c, f"⏰ {person(uid)} ещё не подтвердил(а) получение {money(p['amount'], cur)} — №{p['inv_id']}"
                           f"{', выплата ' + str(p['n']) + ' из ' + str(p['months']) if p['n'] else ''} (оплачено {_dm(p['paid_at'])}).",
                        kind="payout")


def mur_ok(uid) -> bool:
    """Руководитель открыл человеку Рассрочку (Мурабаху)."""
    if not uid:
        return False
    with core.db() as c:
        r = c.execute("SELECT murabaha FROM invest_access WHERE user_id=? AND status='approved'", (uid,)).fetchone()
    return bool(r and r["murabaha"])


def set_mur(uid: int, on: bool):
    with core.db() as c:
        r = c.execute("SELECT status FROM invest_access WHERE user_id=?", (uid,)).fetchone()
        if not r or r["status"] != "approved":
            return False, "Сначала откройте человеку раздел «Инвестиции»."
        c.execute("UPDATE invest_access SET murabaha=? WHERE user_id=?", (1 if on else 0, uid))
        if on:
            tell(c, uid, "🤝 Вам открыта Рассрочка (Мурабаха): наценка известна заранее, выплаты ровными частями каждый месяц. "
                         "Кабинет → «Инвестиции» → «＋ Новая инвестиция».",
                 "🤝 Sizga Murobaha ochildi: ustama oldindan ma'lum, to'lovlar har oy teng qismlarda. "
                 "Kabinet → «Investitsiyalar» → «＋ Yangi investitsiya».")
    return True, f"🤝 Мурабаха {'открыта' if on else 'закрыта'}: {person(uid)}"


# ---------- инвестор (сотрудник или клиент) ----------

# Доступ к инвестициям:
#   • список «Кому можно инвестировать» — руководитель сам добавляет сотрудников и клиентов (кабинет);
#   • заявка на участие (тема «access» в группе) — сотрудник просит сам, если раздел открыт всем (ENABLED).

def can_invest(uid: int) -> bool:
    return bool(core.employee(uid)) or core.is_admin(uid) or listed(uid) == "client"


def access_status(uid: int) -> str:
    """approved / pending / rejected / none. У кого уже были инвестиции — доступ есть."""
    with core.db() as c:
        r = c.execute("SELECT status FROM invest_access WHERE user_id=?", (uid,)).fetchone()
        if r and r["status"] == "approved":
            return "approved"
        if r and r["status"] == "removed":  # руководитель убрал из списка
            return "none"
        had = c.execute("SELECT COUNT(*) FROM investments WHERE user_id=? AND status IN ('active', 'paid', 'withdrawn')",
                        (uid,)).fetchone()[0]
    if had:
        return "approved"
    return r["status"] if r else "none"


def access_request(uid: int, plan_amount: str = "", note: str = ""):
    if not (core.employee(uid) or core.is_admin(uid)):
        return False, "Инвестиции доступны только сотрудникам компании."
    st = access_status(uid)
    if st == "approved":
        return False, "Доступ к инвестициям у вас уже открыт."
    if st == "pending":
        return False, "Ваша заявка на участие уже на рассмотрении."
    plan_amount, note = str(plan_amount or "").strip()[:40], str(note or "").strip()[:500]
    with core.db() as c:
        c.execute("INSERT OR REPLACE INTO invest_access(user_id, status, plan_amount, note, created_at, kind) "
                  "VALUES(?, 'pending', ?, ?, ?, 'staff')", (uid, plan_amount, note, core.now().strftime(core.FMT)))
        e = core.employee(uid) or {}
        role = e.get("role") or ("Руководитель" if core.is_admin(uid) else "")
        text = f"🙋 Заявка на участие в инвестициях\n👤 {core.name(uid)}" + (f" · {role}" if role else "")
        if plan_amount:
            text += f"\nПланирует инвестировать: {plan_amount}"
        if note:
            text += f"\nКомментарий: {note}"
        notify_team(c, text, [[("✅ Открыть доступ", f"inv_acc:ok:{uid}"), ("✕ Отклонить", f"inv_acc:no:{uid}")]],
                    kind="access")
    return True, "📨 Заявка на участие отправлена руководителю. Когда доступ откроют, бот пришлёт сообщение."


OPEN_TEXT = {
    "staff": "✅ Доступ к инвестициям открыт!\nОткройте «🏠 Личный кабинет» → «💰 Инвестиции», "
             "чтобы инвестировать в товар компании.",
    "client": "✅ Sizga XUPING investitsiyalari ochildi!\nKabinet → «💼 Investitsiyalar» — kapitalingiz tovarda ishlaydi, "
              "siz savdo foydasidan ulush olasiz.\n\n"
              "✅ Вам открыты инвестиции XUPING!\nКабинет → «💼 Инвестиции»: ваш капитал работает в товаре, "
              "а вы получаете долю прибыли от продаж.",
}


def access_decide(uid: int, approve: bool):
    with core.db() as c:
        r = c.execute("SELECT status FROM invest_access WHERE user_id=?", (uid,)).fetchone()
        if not r or r["status"] != "pending":
            return False, "Заявки на участие уже нет."
        c.execute("UPDATE invest_access SET status=?, decided_at=? WHERE user_id=?",
                  ("approved" if approve else "rejected", core.now().strftime(core.FMT), uid))
        if approve:
            tell(c, uid, OPEN_TEXT["staff"])
            return True, f"✅ Доступ открыт: {core.name(uid)}"
        tell(c, uid, "✕ Заявка на участие в инвестициях пока отклонена. Подробности — у руководителя.")
    return True, f"✕ Отклонено: {core.name(uid)}"


def access_add(uid: int, kind: str, by: int = None):
    """Руководитель добавляет человека в список «Кому можно инвестировать».
    kind: staff — сотрудник (раздел в RADI TEAM), client — клиент (раздел в XUPING Bonus)."""
    if kind not in ("staff", "client"):
        return False, "Выберите: сотрудник или клиент."
    try:
        uid = int(uid)
    except (TypeError, ValueError):
        return False, "Человек не найден."
    if kind == "staff" and not (core.employee(uid) or core.is_admin(uid)):
        return False, "Сотрудник не найден."
    if kind == "client" and not core.get_client(uid):
        return False, "Клиент не найден в XUPING Bonus — он должен быть зарегистрирован в боте."
    with core.db() as c:
        r = c.execute("SELECT status, kind FROM invest_access WHERE user_id=?", (uid,)).fetchone()
        if r and r["status"] == "approved" and (r["kind"] or "staff") == kind:
            return False, f"{person(uid)} уже в списке."
        if r and r["status"] == "approved":  # был в списке в другом качестве — переносим
            busy = c.execute("SELECT COUNT(*) FROM investments WHERE user_id=? AND status IN ('pending', 'active')",
                             (uid,)).fetchone()[0]
            if busy:
                return False, "У человека есть работающие инвестиции — сначала их нужно завершить."
        now = core.now().strftime(core.FMT)
        c.execute("INSERT OR REPLACE INTO invest_access(user_id, status, plan_amount, note, created_at, decided_at, kind, "
                  "added_by) VALUES(?, 'approved', '', '', ?, ?, ?, ?)", (uid, now, now, kind, by))
        tell(c, uid, OPEN_TEXT[kind])
    return True, f"✅ Добавлен(а): {person(uid)}"


def access_remove(uid: int):
    """Убрать из списка: новые инвестиции нельзя, работающие — продолжают работать до конца срока."""
    with core.db() as c:
        r = c.execute("SELECT status, kind FROM invest_access WHERE user_id=?", (uid,)).fetchone()
        if not r or r["status"] != "approved":
            return False, "Человека нет в списке."
        busy = c.execute("SELECT COUNT(*) FROM investments WHERE user_id=? AND status IN ('pending', 'active')",
                         (uid,)).fetchone()[0]
        if busy:
            return False, "Есть работающая инвестиция или заявка — убрать из списка можно после выплаты."
        if (r["kind"] or "staff") == "client":
            tell(c, uid, "🔒 Раздел «Инвестиции» в XUPING Bonus для вас закрыт. Подробности — у вашего менеджера.",
                 "🔒 XUPING Bonus'dagi «Investitsiyalar» bo'limi siz uchun yopildi. Batafsil — menejeringizdan.")
        else:
            tell(c, uid, "🔒 Раздел «Инвестиции» для вас закрыт. Подробности — у руководителя.")
        c.execute("UPDATE invest_access SET status='removed', decided_at=? WHERE user_id=?",
                  (core.now().strftime(core.FMT), uid))
    return True, f"Убран(а) из списка: {person(uid)}"


def access_list() -> list:
    """Список «Кому можно инвестировать»."""
    with core.db() as c:
        rows = c.execute("SELECT * FROM invest_access WHERE status='approved' ORDER BY kind DESC, decided_at").fetchall()
        live = {r["user_id"]: r["n"] for r in c.execute(
            "SELECT user_id, COUNT(*) n FROM investments WHERE status IN ('pending', 'active') GROUP BY user_id")}
    out = []
    for r in rows:
        kind = r["kind"] or "staff"
        cl = core.get_client(r["user_id"]) if kind == "client" else None
        out.append({"user_id": r["user_id"], "kind": kind, "murabaha": bool(r["murabaha"]),
                    "name": core.name(r["user_id"]) if kind == "staff" else (core.client_full_name(cl) or str(r["user_id"])),
                    "phone": (cl or {}).get("phone") or "", "live": live.get(r["user_id"], 0)})
    return out


def candidates(kind: str, q: str = "") -> list:
    """Кого можно добавить: сотрудники (все) или клиенты XUPING Bonus (поиск по имени / номеру)."""
    have = {x["user_id"] for x in access_list() if x["kind"] == kind}
    q = str(q or "").strip().lower()
    if kind == "staff":
        ids = list(config.EMPLOYEES) + [a for a in config.ADMINS if a not in config.EMPLOYEES]
        out = [{"user_id": u, "name": core.name(u), "phone": "",
                "role": (core.employee(u) or {}).get("role") or ("Руководитель" if core.is_admin(u) else "")}
               for u in ids if u not in have]
        return [x for x in out if not q or q in x["name"].lower()][:100]
    digits = re.sub(r"\D", "", q)
    if len(digits) < 3 and len(q) < 2:
        return []
    out = []
    with core.db() as c:
        for r in c.execute("SELECT * FROM clients ORDER BY rowid DESC"):
            cl = dict(r)
            if cl["user_id"] in have:
                continue
            nm = core.client_full_name(cl) or ""
            ph = cl.get("phone") or ""
            if (len(digits) >= 3 and digits in re.sub(r"\D", "", ph)) or (len(q) >= 2 and not digits and q in nm.lower()):
                out.append({"user_id": cl["user_id"], "name": nm or str(cl["user_id"]), "phone": ph,
                            "role": core.CLIENT_TIERS.get(core.tier_of(cl), {}).get("title", "")})
            if len(out) >= 30:
                break
    return out


def access_pending() -> list:
    with core.db() as c:
        return [{"user_id": r["user_id"], "name": core.name(r["user_id"]), "plan_amount": r["plan_amount"],
                 "note": r["note"],
                 "created": datetime.strptime(r["created_at"][:10], DAY).strftime("%d.%m.%Y")}
                for r in c.execute("SELECT * FROM invest_access WHERE status='pending' ORDER BY created_at")]


def _parse_amount(amount, cur):
    s = str(amount).replace(" ", "").replace("\u00a0", "").replace("\u202f", "")
    if CURRENCIES[cur].get("cents"):
        s = s.replace(",", ".")
        if s.count(".") > 1:
            raise ValueError
        v = round(float(s), 2)
        if v != v or v in (float("inf"),):
            raise ValueError
        return int(v) if v == int(v) else v
    return int(s.replace(".", "").replace(",", ""))


def request(uid: int, amount, currency: str = None, months=None, itype: str = None):
    itype = itype if itype in KINDS else "mudaraba"
    if itype == "wadiah" or not kind_on(itype):
        return False, T(uid, "Этот вид инвестиции сейчас недоступен.", "Bu investitsiya turi hozir mavjud emas.")
    if itype == "murabaha":
        return request_murabaha(uid, amount, currency, months)
    if not can_invest(uid):
        return False, T(uid, "Инвестиции доступны только по приглашению руководителя.", "Investitsiya faqat rahbar taklifi bilan ochiladi.")
    if access_status(uid) != "approved":
        return False, "Сначала подайте заявку на участие — руководитель откроет доступ."
    try:
        months = int(months or TERM)
    except (TypeError, ValueError):
        months = 0
    if months not in TERMS:
        return False, T(uid, "Выберите срок инвестиции.", "Investitsiya muddatini tanlang.")
    cur = cur_of(currency)
    if currency and currency not in CURRENCIES:
        return False, T(uid, "Выберите валюту.", "Valyutani tanlang.")
    try:
        amount = _parse_amount(amount, cur)
    except (ValueError, OverflowError):
        return False, T(uid, "Введите сумму числом.", "Summani raqam bilan yozing.")
    cfg = CURRENCIES[cur]
    if amount < cfg["min"]:
        return False, T(uid, f"Минимальная сумма — {money(cfg['min'], cur)}.", f"Eng kam summa — {money(cfg['min'], cur)}.")
    if amount > cfg["max"]:
        return False, T(uid, f"Максимальная сумма — {money(cfg['max'], cur)}.", f"Eng ko'p summa — {money(cfg['max'], cur)}.")
    kind = listed(uid) or "staff"
    with core.db() as c:
        if c.execute("SELECT COUNT(*) FROM investments WHERE user_id=? AND status='pending'", (uid,)).fetchone()[0]:
            return False, T(uid, "У вас уже есть заявка на рассмотрении. Дождитесь ответа или отмените её.", "Sizda ko'rib chiqilayotgan ariza bor. Javobni kuting yoki uni bekor qiling.")
        cr = c.execute(
            "INSERT INTO investments(user_id, amount, months, status, created_at, currency, kind) "
            "VALUES(?, ?, ?, 'pending', ?, ?, ?)",
            (uid, amount, months, core.now().strftime(core.FMT), cur, kind))
        inv_id = cr.lastrowid
        lo, hi = amount * ANNUAL_MIN / 100 * months / 12, amount * ANNUAL_MAX / 100 * months / 12
        notify_team(
            c,
            f"💰 Заявка на инвестицию №{inv_id}" + (" · 👤 клиент" if kind == "client" else "") + "\n"
            f"👤 {person(uid)}\n"
            f"Капитал: {money(amount, cur)} в товар на {months} мес.\n"
            f"Ожидаемая доля прибыли: {money(lo, cur)} – {money(hi, cur)} (не гарантируется)\n\n"
            f"Подтвердите, когда получите деньги.",
            [[("✅ Деньги получил", f"inv:ok:{inv_id}"), ("✕ Отклонить", f"inv:no:{inv_id}")]],
        )
    return True, T(uid, "📨 Заявка отправлена руководителю. Передайте ему деньги — после подтверждения ваш капитал начнёт работать в товаре.", "📨 Ariza rahbarga yuborildi. Pulni unga topshiring — tasdiqlangach kapitalingiz tovarda ishlay boshlaydi.")


def request_murabaha(uid: int, amount, currency: str = None, months=None):
    """Мурабаха: наценка % в месяц (одна для всех), выплата ровными частями каждый месяц. Только кому открыл руководитель."""
    if not can_invest(uid) or access_status(uid) != "approved":
        return False, T(uid, "Инвестиции доступны только по приглашению руководителя.", "Investitsiya faqat rahbar taklifi bilan ochiladi.")
    if not mur_ok(uid):
        return False, T(uid, "Рассрочка (Мурабаха) открывается по приглашению руководителя.", "Murobaha rahbar taklifi bilan ochiladi.")
    st = settings()
    try:
        months = int(months or 0)
    except (TypeError, ValueError):
        months = 0
    if months not in st["murabaha_terms"]:
        return False, T(uid, "Выберите срок рассрочки.", "Muddatni tanlang.")
    if currency and currency not in CURRENCIES:
        return False, T(uid, "Выберите валюту.", "Valyutani tanlang.")
    cur = cur_of(currency)
    try:
        amount = _parse_amount(amount, cur)
    except (ValueError, OverflowError):
        return False, T(uid, "Введите сумму числом.", "Summani raqam bilan yozing.")
    pct = mur_pct(amount, cur, st)
    if pct is None:
        lo, hi = mur_range(cur, st)
        return False, T(uid, f"Сумма — от {money(lo, cur)} до {money(hi, cur)}.", f"Summa — {money(lo, cur)} dan {money(hi, cur)} gacha.")
    m = mur_calc(amount, cur, months, pct)
    kind = listed(uid) or "staff"
    with core.db() as c:
        if c.execute("SELECT COUNT(*) FROM investments WHERE user_id=? AND status='pending'", (uid,)).fetchone()[0]:
            return False, T(uid, "У вас уже есть заявка на рассмотрении. Дождитесь ответа или отмените её.", "Sizda ko'rib chiqilayotgan ariza bor. Javobni kuting yoki uni bekor qiling.")
        inv_id = c.execute(
            "INSERT INTO investments(user_id, amount, months, rate, status, created_at, currency, kind, itype) "
            "VALUES(?, ?, ?, ?, 'pending', ?, ?, ?, 'murabaha')",
            (uid, amount, months, pct, core.now().strftime(core.FMT), cur, kind)).lastrowid
        notify_team(
            c,
            f"🤝 Заявка: рассрочка (Мурабаха) №{inv_id}" + (" · 👤 клиент" if kind == "client" else "") + "\n"
            f"👤 {person(uid)}\n"
            f"Капитал: {money(amount, cur)} на {months} мес.\n"
            f"Наценка: {pct_s(pct)}% в месяц · {pct_s(m['pct_total'])}% за срок = {money(m['markup'], cur)}\n"
            f"Вернуть: {money(m['total'], cur)} — по {money(m['monthly'], cur)} каждый месяц\n\n"
            f"Подтвердите, когда получите деньги.",
            [[("✅ Деньги получил", f"inv:ok:{inv_id}"), ("✕ Отклонить", f"inv:no:{inv_id}")]],
        )
    return True, T(uid, "📨 Заявка отправлена руководителю. Передайте ему деньги — после подтверждения начнутся ежемесячные выплаты.",
                   "📨 Ariza rahbarga yuborildi. Pulni unga topshiring — tasdiqlangach har oylik to'lovlar boshlanadi.")


def cancel(uid: int, inv_id: int):
    with core.db() as c:
        r = c.execute("SELECT * FROM investments WHERE id=? AND user_id=?", (inv_id, uid)).fetchone()
        if not r:
            return False, "Заявка не найдена."
        if r["status"] != "pending":
            return False, "Инвестиция уже работает — заявку отменить нельзя. Досрочно можно забрать только капитал (кнопка «Досрочный выход»)."
        c.execute("UPDATE investments SET status='cancelled', decided_at=? WHERE id=?",
                  (core.now().strftime(core.FMT), inv_id))
        notify_team(c, f"↩️ {person(uid)} отменил(а) заявку на инвестицию №{inv_id} ({money(r['amount'], r['currency'])}).")
    return True, T(uid, "Заявка отменена.", "Ariza bekor qilindi.")


def mine(uid: int) -> dict:
    today, rated = _today(), ratings()
    with core.db() as c:
        rows = [_row(r, today, rated) for r in c.execute(
            "SELECT * FROM investments WHERE user_id=? AND status!='cancelled' ORDER BY id DESC", (uid,))]
    live = [r for r in rows if r["status"] in ("active", "rating", "matured")]
    return {
        "access": access_status(uid),
        "mur_ok": mur_ok(uid),
        "received": by_cur(rows, lambda r: r.get("received") or 0),
        "items": rows,
        "invested": by_cur(live, "amount"),
        "accrued": by_cur(live, "accrued"),
        "payout": by_cur(live, "payout"),
        "earned": by_cur([r for r in rows if r["status"] == "paid"], "accrued"),
    }


def cfg_info() -> dict:
    """Настройки для кабинета (без ориентиров прибыли в тексте — только для расчёта)."""
    return {"levels": levels_info(), "term": TERM, "terms": TERMS, "min": MIN_AMOUNT, "max": MAX_AMOUNT, "currency": CURRENCY,
            "currencies": [{"key": k, "title": v["title"], "sign": v["sign"], "min": v["min"], "max": v["max"],
                            "cents": bool(v.get("cents"))} for k, v in CURRENCIES.items()],
            "annual_min": ANNUAL_MIN, "annual_max": ANNUAL_MAX, "history": history_public(), "settings": settings()}


# ---------- руководитель ----------

def decide(inv_id: int, approve: bool):
    with core.db() as c:
        r = c.execute("SELECT * FROM investments WHERE id=?", (inv_id,)).fetchone()
        if not r:
            return False, "Заявка не найдена."
        if r["status"] != "pending":
            return False, {"cancelled": "Инвестор уже отменил эту заявку.",
                           "rejected": "Заявка уже отклонена."}.get(r["status"], "Заявка уже подтверждена.")
        now = core.now().strftime(core.FMT)
        who = person(r["user_id"])
        cur = cur_of(r["currency"])
        if not approve:
            c.execute("UPDATE investments SET status='rejected', decided_at=? WHERE id=?", (now, inv_id))
            tell(c, r["user_id"], f"✕ Заявка на инвестицию {money(r['amount'], cur)} отклонена руководителем.",
                 f"✕ {money(r['amount'], cur)} investitsiya arizasi rahbar tomonidan rad etildi.")
            return True, f"✕ Заявка отклонена: {who}, {money(r['amount'], cur)}"
        start = _today()
        end = add_months(start, r["months"])
        c.execute("UPDATE investments SET status='active', decided_at=?, start_date=?, end_date=? WHERE id=?",
                  (now, start.strftime(DAY), end.strftime(DAY), inv_id))
        a = r["amount"]
        if r["itype"] == "murabaha":
            m = mur_calc(a, cur, r["months"], float(r["rate"] or 0))
            first = add_months(start, 1)
            tell(c, r["user_id"],
                 f"✅ Рассрочка (Мурабаха) принята!\nКапитал: {money(a, cur)}\nСрок: {start:%d.%m.%Y} — {end:%d.%m.%Y}\n"
                 f"К выплате: {money(m['total'], cur)} — по {money(m['monthly'], cur)} каждый месяц, первая выплата {first:%d.%m.%Y}.\n"
                 f"График выплат — в кабинете.",
                 f"✅ Murobaha qabul qilindi!\nKapital: {money(a, cur)}\nMuddat: {start:%d.%m.%Y} — {end:%d.%m.%Y}\n"
                 f"To'lovga: {money(m['total'], cur)} — har oy {money(m['monthly'], cur)}, birinchi to'lov {first:%d.%m.%Y}.\n"
                 f"To'lov jadvali — kabinetda.")
            return True, f"✅ Мурабаха принята: {who}, {money(a, cur)} · по {money(m['monthly'], cur)} в месяц до {end:%d.%m.%Y}"
        tell(c, r["user_id"],
                    f"✅ Инвестиция в товар принята!\n"
                    f"Капитал: {money(a, cur)}\n"
                    f"Срок: {start:%d.%m.%Y} — {end:%d.%m.%Y}\n"
                    f"Ваша доля прибыли зависит от итогов продаж каждого месяца. "
                    f"Ожидаемо за {r['months']} мес.: {money(a * ANNUAL_MIN / 100 * r['months'] / 12, cur)} – "
                    f"{money(a * ANNUAL_MAX / 100 * r['months'] / 12, cur)} (не гарантируется).\n"
                    f"Доля прибыли за каждый месяц будет видна в кабинете.",
             f"✅ Tovarga investitsiya qabul qilindi!\n"
             f"Kapital: {money(a, cur)}\n"
             f"Muddat: {start:%d.%m.%Y} — {end:%d.%m.%Y}\n"
             f"Foyda ulushingiz har oyning savdo natijasiga bog'liq. "
             f"{r['months']} oyda kutilmoqda: {money(a * ANNUAL_MIN / 100 * r['months'] / 12, cur)} – "
             f"{money(a * ANNUAL_MAX / 100 * r['months'] / 12, cur)} (kafolatlanmaydi).\n"
             f"Har oy uchun foyda ulushi kabinetda ko'rinadi.")
    return True, f"✅ Инвестиция принята: {who}, {money(r['amount'], cur)} до {end:%d.%m.%Y}"


def months_to_rate(today: date = None) -> list:
    """Месяцы, которые уже пора оценить, но оценки нет (только если в них работали инвестиции)."""
    today = today or _today()
    rated = ratings()
    need = set()
    with core.db() as c:
        for r in c.execute("SELECT start_date, end_date FROM investments WHERE status='active' AND COALESCE(itype, '')!='murabaha'"):
            for ym, _ in month_weights(_d(r["start_date"]), _d(r["end_date"])):
                if ym not in rated and rate_day(ym) <= today:
                    need.add(ym)
    return sorted(need)


def set_level(ym: str, level: str):
    """Руководитель оценивает месяц. Повторный выбор меняет оценку
    (на уже выплаченные инвестиции это не влияет)."""
    if level not in LEVELS:
        return False, "Выберите уровень месяца."
    try:
        rd = rate_day(ym)
    except (ValueError, IndexError):
        return False, "Неверный месяц."
    today = _today()
    if rd > today:
        return False, f"{month_title(ym)} можно оценить с {rd:%d.%m.%Y}."
    lv = LEVELS[level]
    with core.db() as c:
        old = c.execute("SELECT level FROM invest_months WHERE month=?", (ym,)).fetchone()
        c.execute("INSERT OR REPLACE INTO invest_months(month, level, set_at) VALUES(?, ?, ?)",
                  (ym, level, core.now().strftime(core.FMT)))
        # сообщить инвесторам, сколько им начислено за этот месяц
        per_user = {}
        for r in c.execute("SELECT * FROM investments WHERE status='active' AND COALESCE(itype, '')!='murabaha'"):
            for m, w in month_weights(_d(r["start_date"]), _d(r["end_date"])):
                if m == ym:
                    u = per_user.setdefault(r["user_id"], {})
                    k = cur_of(r["currency"])
                    u[k] = u.get(k, 0) + r["amount"] * w * monthly_rate(level) / 100
        verb = "изменена" if old else "подведён"
        for uid, earned in per_user.items():
            tell(c, uid, f"📊 Итог месяца {verb}: {month_title(ym).lower()} — {lv['emoji']} {lv['title'].lower()} месяц\n"
                         f"Ваша доля прибыли за месяц: +{money_multi(earned)}",
                 f"📊 Oy natijasi: {UZ_MONTHS[int(ym[5:]) - 1]} {ym[:4]} — {lv['emoji']} {UZ_LEVELS.get(level, '')} oy\n"
                 f"Shu oy uchun foyda ulushingiz: +{money_multi(earned)}")
    return True, f"{lv['emoji']} {month_title(ym)}: {lv['title'].lower()} месяц"


def mark_paid(inv_id: int):
    today, rated = _today(), ratings()
    with core.db() as c:
        r = c.execute("SELECT * FROM investments WHERE id=?", (inv_id,)).fetchone()
        if not r or r["status"] != "active":
            return False, "Инвестиция не найдена или уже выплачена."
        row = _row(r, today, rated)
        if row["status"] == "active":
            return False, "Срок инвестиции ещё не закончился."
        if row["status"] == "rating":
            return False, "Сначала оцените все месяцы инвестиции."
        cur = row["currency"]
        if r["itype"] == "murabaha":
            return False, "Рассрочку отмечайте по каждой выплате — «💸 Оплатил» в графике."
        now = core.now().strftime(core.FMT)
        c.execute("UPDATE investments SET status='paid', paid_at=?, paid_amount=? WHERE id=?", (now, row["payout"], inv_id))
        c.execute("INSERT OR REPLACE INTO invest_payouts(inv_id, n, amount, paid_at, received_at) VALUES(?, 0, ?, ?, ?)",
                  (inv_id, row["payout"], now, None if r["user_id"] else now))
        notify_team(c, f"💸 Выплачено: инвестиция №{inv_id}, {person(r['user_id'])} — {money(row['payout'], cur)}", kind="payout")
        if r["itype"] == "murabaha":
            tell(c, r["user_id"], f"💸 Рассрочка (Мурабаха) №{inv_id} выплачена полностью: {money(row['payout'], cur)} "
                                  f"(капитал {money(r['amount'], cur)} + наценка {money(row['accrued'], cur)}). Спасибо!",
                 f"💸 №{inv_id} murobaha to'liq to'landi: {money(row['payout'], cur)} "
                 f"(kapital {money(r['amount'], cur)} + ustama {money(row['accrued'], cur)}). Rahmat!")
            return True, f"💸 Выплачено: {person(r['user_id'])}, {money(row['payout'], cur)}"
        tell(c, r["user_id"], f"💸 Инвестиция №{inv_id} выплачена: {money(row['payout'], cur)} "
                                     f"(капитал {money(r['amount'], cur)} + доля прибыли {money(row['accrued'], cur)}). "
                                     f"Спасибо, что инвестируете в команду!",
             f"💸 №{inv_id} investitsiya to'landi: {money(row['payout'], cur)} "
             f"(kapital {money(r['amount'], cur)} + foyda ulushi {money(row['accrued'], cur)}). Ishonchingiz uchun rahmat!",
             buttons=_rcv_btn(r["user_id"], inv_id, 0))
    return True, f"💸 Выплачено: {person(r['user_id'])}, {money(row['payout'], cur)}"


# ---------- досрочный вывод: возвращается только тело вклада ----------

PAY_METHODS = {"online": "💳 онлайн", "offline": "💵 офлайн"}
REPORT_HINT = {"online": "чек / скриншот перевода", "offline": "фото передачи денег"}
REPORT_DIR = os.path.join(core._DATA_DIR, "invest_reports")


def _digits(s) -> str:
    return re.sub(r"\D", "", str(s or ""))


def early_request(uid: int, inv_id: int, full_name: str = "", phone: str = "", requisites: str = ""):
    """Сотрудник просит досрочный выход из инвестиции. Нужны ФИО, телефон и реквизиты."""
    full_name, requisites = str(full_name or "").strip()[:100], str(requisites or "").strip()[:300]
    phone = str(phone or "").strip()[:30]
    if len(full_name) < 3:
        return False, T(uid, "Укажите ФИО полностью.", "F.I.Sh. ni to'liq yozing.")
    if not 9 <= len(_digits(phone)) <= 15:
        return False, T(uid, "Укажите номер телефона, например +998 90 123 45 67.", "Telefon raqamini yozing, masalan +998 90 123 45 67.")
    if len(requisites) < 4:
        return False, T(uid, "Укажите реквизиты: номер карты или банк и счёт.", "Rekvizitlarni yozing: karta raqami yoki bank va hisob raqami.")
    today, rated = _today(), ratings()
    with core.db() as c:
        r = c.execute("SELECT * FROM investments WHERE id=? AND user_id=?", (inv_id, uid)).fetchone()
        if not r or r["status"] != "active":
            return False, "Инвестиция не найдена."
        if r["itype"] == "murabaha":
            return False, T(uid, "Досрочный выход из рассрочки — через руководителя.", "Murobahadan muddatidan oldin chiqish — rahbar orqali.")
        row = _row(r, today, rated)
        cur = row["currency"]
        if row["status"] != "active":
            return False, "Срок инвестиции уже закончился — вам выплатят капитал и долю прибыли."
        if r["early_at"]:
            return False, T(uid, "Заявка на досрочный выход уже отправлена.", "Muddatidan oldin chiqish arizasi allaqachon yuborilgan.")
        info = json.dumps({"name": full_name, "phone": phone, "requisites": requisites}, ensure_ascii=False)
        c.execute("UPDATE investments SET early_at=?, early_info=? WHERE id=?",
                  (core.now().strftime(core.FMT), info, inv_id))
        notify_team(
            c,
            f"↩️ Досрочный выход — инвестиция №{inv_id}\n"
            f"👤 {person(uid)}\n"
            f"Капитал: {money(r['amount'], cur)} с {row['start']} (до {row['end']})\n"
            f"Доля прибыли: +{money(row['accrued'], cur)} — не выплачивается\n"
            f"Вернуть капитал: {money(r['amount'], cur)}\n\n"
            f"ФИО: {full_name}\n"
            f"Телефон: {phone}\n"
            f"Реквизиты: {requisites}",
            [[("✅ Выплатить", f"inv_early:ok:{inv_id}"), ("✕ Отклонить", f"inv_early:no:{inv_id}")]],
            kind="early")
    return True, T(uid, f"📨 Заявка на досрочный выход отправлена. Вам вернут капитал {money(r['amount'], cur)}.", f"📨 Muddatidan oldin chiqish arizasi yuborildi. Sizga kapital {money(r['amount'], cur)} qaytariladi.")


def early_cancel(uid: int, inv_id: int):
    with core.db() as c:
        r = c.execute("SELECT * FROM investments WHERE id=? AND user_id=?", (inv_id, uid)).fetchone()
        if not r or r["status"] != "active" or not r["early_at"]:
            return False, "Заявки на досрочный выход нет."
        c.execute("UPDATE investments SET early_at=NULL WHERE id=?", (inv_id,))
        notify_team(c, f"↩️ {person(uid)} передумал(а) выходить из инвестиции №{inv_id} — она продолжает работать.",
                    kind="early")
    return True, T(uid, "Заявка отменена — инвестиция продолжает работать.", "Ariza bekor qilindi — investitsiya ishlashda davom etadi.")


def early_reject(inv_id: int):
    with core.db() as c:
        r = c.execute("SELECT * FROM investments WHERE id=?", (inv_id,)).fetchone()
        if not r or r["status"] != "active" or not r["early_at"]:
            return False, "Заявки на досрочный выход уже нет."
        c.execute("UPDATE investments SET early_at=NULL WHERE id=?", (inv_id,))
        tell(c, r["user_id"], f"✕ Досрочный выход из инвестиции №{inv_id} отклонён — она продолжает работать.",
             f"✕ №{inv_id} investitsiyadan muddatidan oldin chiqish rad etildi — u ishlashda davom etadi.")
    return True, f"✕ Отклонено: {person(r['user_id'])}, инвестиция продолжает работать"


def early_pay(inv_id: int, method: str, report: str, post_to_group: bool = True):
    """Досрочная выплата. method — online/offline, report — фото-отчёт:
    'tg:<file_id>' (прислали в Telegram) или путь к файлу (загрузили в кабинете)."""
    if method not in PAY_METHODS:
        return False, "Выберите: онлайн или офлайн оплата."
    if not report:
        return False, "Нужен фото-отчёт о выплате."
    with core.db() as c:
        r = c.execute("SELECT * FROM investments WHERE id=?", (inv_id,)).fetchone()
        if not r or r["status"] != "active" or not r["early_at"]:
            return False, "Заявки на досрочный выход уже нет."
        cur = cur_of(r["currency"])
        c.execute("UPDATE investments SET status='withdrawn', paid_at=?, paid_amount=?, pay_method=?, pay_report=? "
                  "WHERE id=?", (core.now().strftime(core.FMT), r["amount"], method, report, inv_id))
        who = person(r["user_id"])
        caption = (f"↩️ Досрочный выход: капитал возвращён, инвестиция №{inv_id}\n👤 {who} — {money(r['amount'], cur)}\n"
                   f"Способ: {PAY_METHODS[method]}")
        if post_to_group:
            notify_team(c, caption, kind="early", photo=report)
        tell(c, r["user_id"], f"↩️ Досрочный выход из инвестиции №{inv_id}: вам возвращён капитал {money(r['amount'], cur)} "
                                     f"({PAY_METHODS[method]}). Фото-отчёт ниже.",
             f"↩️ №{inv_id} investitsiyadan muddatidan oldin chiqish: kapital {money(r['amount'], cur)} qaytarildi. "
             f"Foto-hisobot pastda.")
        tell(c, r["user_id"], f"📸 Отчёт о выплате по инвестиции №{inv_id}", f"📸 №{inv_id} investitsiya bo'yicha to'lov hisoboti",
             photo=report)
    return True, f"↩️ Капитал возвращён досрочно: {who}, {money(r['amount'], cur)} ({PAY_METHODS[method]})"


def save_report(inv_id: int, jpeg: bytes) -> str:
    os.makedirs(REPORT_DIR, exist_ok=True)
    path = os.path.join(REPORT_DIR, f"{inv_id}_{int(core.now().timestamp())}.jpg")
    with open(path, "wb") as f:
        f.write(jpeg)
    return path


# Ожидание фото-отчёта в Telegram: руководитель выбрал способ — ждём его фото 30 минут.

def wait_report(admin_id: int, inv_id: int, method: str) -> None:
    until = (core.now() + timedelta(minutes=30)).strftime(core.FMT)
    with core.db() as c:
        c.execute("INSERT OR REPLACE INTO flags(name, value) VALUES(?, ?)",
                  (f"inv_pay:{admin_id}", f"{inv_id}|{method}|{until}"))


def waiting_report(admin_id: int):
    """(inv_id, method) если ждём от руководителя фото-отчёт, иначе None."""
    with core.db() as c:
        r = c.execute("SELECT value FROM flags WHERE name=?", (f"inv_pay:{admin_id}",)).fetchone()
    if not r or not r["value"]:
        return None
    inv_id, method, until = r["value"].split("|")
    if core.now().strftime(core.FMT) > until:
        return None
    return int(inv_id), method


def stop_waiting(admin_id: int) -> None:
    with core.db() as c:
        c.execute("DELETE FROM flags WHERE name=?", (f"inv_pay:{admin_id}",))


def person_info(uid: int) -> dict:
    """Для карточки сотрудника / клиента: открыт ли раздел, итоги, заявки, ближайшая выплата и вся история."""
    today, rated = _today(), ratings()
    with core.db() as c:
        acc = c.execute("SELECT status, kind FROM invest_access WHERE user_id=?", (uid,)).fetchone()
        rows = [_row(r, today, rated) for r in c.execute(
            "SELECT * FROM investments WHERE user_id=? AND status!='cancelled' ORDER BY id DESC", (uid,))]
    name = person(uid)
    for r in rows:
        r["name"], r["kind"] = name, r.get("kind") or "staff"
    live = [r for r in rows if r["status"] in ("active", "rating", "matured")]
    nxt = min(live, key=lambda r: (r["end_date"] or "")) if live else None
    return {
        "on": bool(acc and acc["status"] == "approved"),
        "kind": (acc["kind"] or "staff") if acc else None,
        "busy": any(r["status"] in ("pending", "active", "rating", "matured") for r in rows),
        "invested": by_cur(live, "amount"),
        "accrued": by_cur(live, "accrued"),
        "payout": by_cur(live, "payout"),
        "earned": by_cur([r for r in rows if r["status"] == "paid"], "accrued"),
        "pending": [r for r in rows if r["status"] == "pending"],
        "next": {"date": nxt["end"], "amount": nxt["payout"], "currency": nxt["currency"], "id": nxt["id"],
                 "status": nxt["status"]} if nxt else None,
        "history": rows,
    }


def people_map() -> dict:
    """{uid: person_info} — у кого доступ открыт или есть инвестиции (для карточек сотрудников)."""
    with core.db() as c:
        ids = {r[0] for r in c.execute("SELECT user_id FROM invest_access WHERE status='approved'")}
        ids |= {r[0] for r in c.execute("SELECT DISTINCT user_id FROM investments WHERE status!='cancelled'")}
    return {str(u): person_info(u) for u in ids}


def overview() -> dict:
    """Для руководителя: все инвестиции, итоги и какие месяцы надо оценить."""
    today, rated = _today(), ratings()
    with core.db() as c:
        rows = [_row(r, today, rated) for r in c.execute(
            "SELECT * FROM investments WHERE status IN ('pending', 'active', 'paid', 'withdrawn') "
            "ORDER BY id DESC LIMIT 300")]
    for r in rows:
        r["name"] = person(r["user_id"]) if r["user_id"] else erp_name(r.get("erp_client_id"))
        r["kind"] = r.get("kind") or "staff"
    live = [r for r in rows if r["status"] in ("active", "rating", "matured")]
    cur = today.strftime("%Y-%m")
    last = sorted(rated)[-1] if rated else None
    return {
        "access": access_pending(),
        "pending": [r for r in rows if r["status"] == "pending"],
        "matured": [r for r in rows if r["status"] == "matured"],
        "active": [r for r in rows if r["status"] in ("active", "rating")],
        "early": [r for r in rows if r["early"]],
        "paid": [r for r in rows if r["status"] in ("paid", "withdrawn")][:20],
        "invested": by_cur(live, "amount"),
        "accrued": by_cur(live, "accrued"),
        "obligations_min": by_cur(live, lambda r: r["amount"] + r["min_total"]),
        "obligations_max": by_cur(live, lambda r: r["amount"] + r["max_total"]),
        "to_pay_now": by_cur([r for r in rows if r["status"] == "matured"], "payout"),
        "people": access_list(),
        "settings": settings(),
        "mur_due": _mur_due(rows, today),
        "wait": _wait(rows),
        "received": by_cur(rows, lambda r: r.get("received") or 0),
        "to_rate": [{"month": m, "title": month_title(m)} for m in months_to_rate(today)],
        "last_rated": {"month": last, "title": month_title(last), "level": rated[last]} if last else None,
        "current": {"month": cur, "title": month_title(cur), "opens": rate_day(cur).strftime("%d.%m"),
                    "level": rated.get(cur)},
        "history": [{"month": m, "title": month_title(m), "level": rated[m]} for m in sorted(rated, reverse=True)[:12]],
    }


def _mur_due(rows: list, today: date) -> list:
    """Мурабаха: что платить — просроченные и выплаты этого месяца, ещё не отмеченные «💸 Оплатил»."""
    ym = today.strftime("%m.%Y")
    out = []
    for r in rows:
        if r.get("itype") != "murabaha" or r["status"] not in ("active", "matured"):
            continue
        for x in r.get("schedule") or []:
            if x["st"] == "due" or (x["st"] == "future" and x["date"][3:] == ym):
                out.append({"id": r["id"], "name": r.get("name") or person(r["user_id"]), "date": x["date"], "n": x["n"],
                            "of": r["months"], "amount": x["amount"], "currency": r["currency"], "late": x["st"] == "due"})
    return sorted(out, key=lambda x: (x["date"][6:], x["date"][3:5], x["date"][:2]))


def _wait(rows: list) -> list:
    """Оплачено, ждём «✅ Получил» от инвестора."""
    return [{"id": r["id"], "name": r.get("name"), "n": x["n"], "of": r["months"], "amount": x["amount"], "currency": r["currency"],
             "date": x.get("paid_at") or x.get("date")} for r in rows for x in (r.get("wait") or [])]


def levels_info() -> list:
    return [{"key": k, "title": v["title"], "emoji": v["emoji"], "annual": v["annual"],
             "monthly": round(v["annual"] / 12, 3)} for k, v in LEVELS.items()]


def history_public(limit: int = 12) -> list:
    rated = ratings()
    return [{"month": m, "title": month_title(m), "level": rated[m]} for m in sorted(rated, reverse=True)[:limit]]


# ---------- фоновые проверки (из цикла бота) ----------

def check_rating_day() -> None:
    """В день оценки (30-е) напомнить руководителю и прислать кнопки."""
    now = core.now()
    ym = now.strftime("%Y-%m")
    if now.date() != rate_day(ym) or now.strftime("%H:%M") < RATE_TIME:
        return
    if ym not in months_to_rate(now.date()):
        return
    if not core.flag_once(f"inv_rate:{ym}"):
        return
    with core.db() as c:
        notify_team(
            c, f"📊 Пора оценить месяц: {month_title(ym).lower()}.\nКак прошли продажи? От этого зависит доля прибыли инвесторов.",
            [[(f"{v['emoji']} {v['title']}", f"inv_lvl:{ym}:{k}") for k, v in LEVELS.items()]], kind="rating")


def check_matured() -> None:
    """Срок инвестиции закончился и все месяцы оценены — сообщить один раз."""
    today, rated = _today(), ratings()
    with core.db() as c:
        due = c.execute("SELECT * FROM investments WHERE status='active' AND end_date<=?",
                        (today.strftime(DAY),)).fetchall()
    for r in due:
        row = _row(r, today, rated)
        if row["status"] != "matured" or not core.flag_once(f"inv_matured:{r['id']}"):
            continue
        cur = row["currency"]
        with core.db() as c:
            tell(c, r["user_id"], f"🎉 Срок вашей инвестиции №{r['id']} закончился!\n"
                                         f"К выплате: {money(row['payout'], cur)} (капитал {money(r['amount'], cur)} + "
                                         f"доля прибыли {money(row['accrued'], cur)}). Руководитель получил уведомление.",
                 f"🎉 №{r['id']} investitsiyangiz muddati tugadi!\n"
                 f"To'lovga: {money(row['payout'], cur)} (kapital {money(r['amount'], cur)} + "
                 f"foyda ulushi {money(row['accrued'], cur)}). Rahbarga xabar berildi.")
            notify_team(c, f"⏰ Пора выплатить инвестицию №{r['id']}: {person(r['user_id'])} — "
                                  f"{money(row['payout'], cur)}.\nПосле выплаты отметьте в кабинете → Инвестиции.",
                        kind="payout")
