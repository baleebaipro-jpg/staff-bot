"""Продажа из темы продаж — «3 в 1»: три отдельных подтверждения под одним предпросмотром.

1) «✅ BILLZ» — пробить в BILLZ (savdo.run, как раньше; очередь chat_sales).
2) «✅ RADI ERP» — продажа в ERP (компания savdo_erp.company_id()), связанная с чеком BILLZ (shop_sales.billz_order):
   при скачивании из BILLZ она не задвоится. Если такая продажа в ERP уже есть (по чеку BILLZ, договору или сумме) —
   новую не создаём, а дополняем найденную (договор, связь с чеком).
   Баллы и бонусы здесь не трогаем — это шаг 3.
3) «✅ Разбор RADI ERP» — бонус по правилам: «bonus omagan» → замороженный 29% по договору (shop_bonus.contract);
   «bonus oldi» → без бонуса; dum (хвост) → в баллы (kind 'dum'); сообщение — в заметки клиента.

Баллы и перенос из BILLZ: BILLZ начисляет 29% в обычный баланс, а при переносе баллы ERP = баланс BILLZ.
Поэтому, когда сделаны и BILLZ (бонус начислен), и разбор, пишется пара строк: +X 'billz_bonus' (то, что начислил BILLZ)
и −X 'to_frozen' (ушло в замороженный). Перенос вычитает 'billz_bonus' и сохраняет 'to_frozen' и 'dum' (billz_import._clients),
так что после следующего скачивания бонус не окажется и в баллах, и в замороженном.
"""
import json
import logging
from datetime import datetime, timedelta

import core
import savdo
import shop

STEPS = ("billz", "erp", "fix")
TITLES = {"billz": "BILLZ", "erp": "RADI ERP", "fix": "Разбор RADI ERP"}


def init() -> None:
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS sale3(sid INTEGER PRIMARY KEY, eplan TEXT, erp TEXT DEFAULT 'wait', erp_res TEXT, "
                  "erp_sale INTEGER, fix TEXT DEFAULT 'wait', fix_res TEXT, frozen REAL DEFAULT 0, paired INTEGER DEFAULT 0, "
                  "done_at TEXT)")


def save(sid: int, eplan: dict) -> None:
    init()
    with core.db() as c:
        c.execute("INSERT OR REPLACE INTO sale3(sid, eplan) VALUES(?, ?)", (sid, json.dumps(eplan, ensure_ascii=False)))


def get(sid: int) -> dict:
    init()
    with core.db() as c:
        r = c.execute("SELECT * FROM sale3 WHERE sid=?", (sid,)).fetchone()
    if not r:
        return {}
    d = dict(r)
    d["eplan"] = json.loads(d["eplan"] or "{}")
    return d


KEEP_ON_REPLAN = ("cmd_date", "date_set", "date", "date_open")  # дата из выбора руководителя переживает «Проверить снова»


def replan(sid: int, fresh: dict) -> None:
    """Обновить план ERP, но сохранить выбранную дату пробития."""
    old = (get(sid).get("eplan") or {})
    for k in KEEP_ON_REPLAN:
        if k in old:
            fresh[k] = old[k]
    update_eplan(sid, fresh)


def set_date(sid: int, iso: str, today: str) -> None:
    """Руководитель выбрал дату пробития. Сегодня — без «задним числом» (date пустой)."""
    e = dict(get(sid).get("eplan") or {})
    e["date_set"] = True
    e["date"] = "" if iso == today else iso
    update_eplan(sid, e)


def clear_date(sid: int) -> None:
    """Руководитель нажал «изменить дату»: выбор откроется, автоматической даты не ставим."""
    e = dict(get(sid).get("eplan") or {})
    e["date_set"] = False
    e["date"] = ""
    e["date_open"] = True
    update_eplan(sid, e)


def send_day(sid: int) -> str:
    """День отправки команды: из сообщения; для старых записей — дата их создания."""
    e = (get(sid).get("eplan") or {})
    if e.get("cmd_date"):
        return e["cmd_date"]
    import savdo
    created = str((savdo.get(sid) or {}).get("created_at") or "")[:10]
    return created or core.now().strftime("%Y-%m-%d")


def ensure_date(sid: int) -> None:
    """По умолчанию — день отправки (без выбора). Если руководитель открыл выбор — не трогаем."""
    t = get(sid)
    if not t:
        return
    e = t.get("eplan") or {}
    if e.get("date_set") or e.get("date_open"):
        return
    set_date(sid, send_day(sid), core.now().strftime("%Y-%m-%d"))


def update_eplan(sid: int, eplan: dict) -> None:
    with core.db() as c:
        c.execute("UPDATE sale3 SET eplan=? WHERE sid=?", (json.dumps(eplan, ensure_ascii=False), sid))


def take(sid: int, step: str) -> bool:
    """Атомарно: шаг из 'wait'/'fail' в 'run' (двойное нажатие не сделает дважды)."""
    with core.db() as c:
        return c.execute(f"UPDATE sale3 SET {step}='run' WHERE sid=? AND {step} IN ('wait', 'fail')", (sid,)).rowcount == 1


def _set(sid: int, step: str, status: str, res: str, **extra) -> None:
    cols = ", ".join(f"{k}=?" for k in extra)
    with core.db() as c:
        c.execute(f"UPDATE sale3 SET {step}=?, {step}_res=?{', ' + cols if cols else ''} WHERE sid=?",
                  (status, res[:1500], *extra.values(), sid))


def state(sid: int) -> dict:
    """{'billz': (status, текст), 'erp': …, 'fix': …}; статус: wait / run / ok / fail / cancel."""
    s = savdo.get(sid)
    t = get(sid)
    st = s.get("status") or "wait"
    b = "ok" if st == "ok" else "fail" if st in ("fail", "error", "stuck") else "run" if st == "run" else "cancel" if st == "cancel" else "wait"
    return {"billz": (b, s.get("result") or ""), "erp": (t.get("erp") or "wait", t.get("erp_res") or ""),
            "fix": (t.get("fix") or "wait", t.get("fix_res") or "")}


def all_ok(sid: int) -> bool:
    import erp
    return all(v[0] == "ok" for k, v in state(sid).items() if not (k == "billz" and erp.off()))  # BILLZ отключён — без него


# ---------- шаг 2: RADI ERP ----------

def _find_sale(c, cid: int, order_id: str, contract: str, total: float):
    if order_id:
        r = c.execute("SELECT id FROM shop_sales WHERE billz_order=?", (order_id,)).fetchone()
        if r:
            return r["id"], "чек BILLZ"
    import bonus_fix
    r, how = bonus_fix._sale(c, cid, contract, total)
    if r and (how == "договор" or r["created_at"][:10] == core.now().strftime("%Y-%m-%d")):
        return r["id"], how  # по сумме — только сегодняшняя (старая продажа на ту же сумму — это другая покупка)
    return None, ""


def _link_billz(sid: int) -> None:
    """Чек BILLZ появился — привязать к продаже ERP (чтобы перенос из BILLZ её не задвоил)."""
    s, t = savdo.get(sid), get(sid)
    if s.get("order_id") and t.get("erp_sale"):
        with core.db() as c:
            if not c.execute("SELECT 1 FROM shop_sales WHERE billz_order=? AND id<>?", (s["order_id"], t["erp_sale"])).fetchone():
                c.execute("UPDATE shop_sales SET billz_order=? WHERE id=? AND billz_order IS NULL", (s["order_id"], t["erp_sale"]))


def run_erp(sid: int, confirmer: int):
    import savdo_erp
    s, t = savdo.get(sid), get(sid)
    p = t.get("eplan") or {}
    if not p.get("total"):
        p = savdo_erp.plan(s["text"], s["poster"])
    try:
        with shop.company_ctx(savdo_erp.company_id()):
            cl = shop.find_client(p["phone"]) if p.get("phone") else {}
            found = None
            if cl.get("found"):
                with core.db() as c:
                    found, how = _find_sale(c, cl["id"], s.get("order_id") or "", p.get("contract") or "", p.get("total") or 0)
            if found:
                with core.db() as c:
                    if p.get("contract"):
                        c.execute("UPDATE shop_sales SET contract=? WHERE id=? AND COALESCE(contract, '')=''", (p["contract"], found))
                msg = f"✅ Продажа уже есть в ERP: №{found} (найдена по: {how}) — новую не создаю, связал"
                _set(sid, "erp", "ok", msg, erp_sale=found)
                _link_billz(sid)
                return True, msg
            if not savdo_erp.can_run(p):
                msg = "⚠️ " + "; ".join(p.get("problems") or ["не хватает данных"])
                _set(sid, "erp", "fail", msg)
                return False, msg
            ok, res, sale_id = shop.create_sale(confirmer, {
                "phone": p["phone"], "name": " ".join(p.get("words") or []), "birth": p.get("birth") or "", "date": p.get("date") or "",
                "amount": p["total"], "seller_id": p["seller_uid"], "payments": [{"type_id": p["pay_id"], "amount": p["total"]}],
                "loyalty_on": False, "frozen_bonus": 0, "bonus_mode": "sum", "bonus_value": 0, "contract": p.get("contract") or "", "bonus_got": p.get("bonus") is False,
                "note": ("Из чата: " + (s.get("poster_name") or "") + "\n" + (s.get("text") or ""))[:300]}, allow_backdate=True)
    except Exception as e:  # noqa: BLE001
        logging.exception("3 в 1: ERP %s", sid)
        ok, res, sale_id = False, str(e)[:200], None
    if not ok:
        _set(sid, "erp", "fail", "⚠️ " + res)
        return False, "⚠️ " + res
    msg = f"✅ Продажа в ERP №{sale_id}"
    _set(sid, "erp", "ok", msg, erp_sale=sale_id)
    _link_billz(sid)
    return True, msg


# ---------- шаг 3: разбор ----------

def _billz_bonus(sid: int) -> float:
    """Сколько бонуса BILLZ начислил клиенту по этой продаже (0 — не пробито или не начислял)."""
    s = savdo.get(sid)
    if s.get("status") != "ok" or "🎁 Бонус +" not in (s.get("result") or ""):
        return 0
    return float((s.get("plan") or {}).get("bonus_add") or 0)


def _pair(sid: int) -> None:
    """И BILLZ начислил бонус, и разбор заморозил его — пара строк, чтобы перенос из BILLZ не вернул его в баллы."""
    t = get(sid)
    x = _billz_bonus(sid)
    if t.get("fix") != "ok" or t.get("paired") or not t.get("frozen") or not x:
        return
    cid = (t.get("eplan") or {}).get("_client_id")
    if not cid:
        return
    now = core.now().strftime(core.FMT)
    contract = (t.get("eplan") or {}).get("contract") or ""
    with core.db() as c:
        c.execute("INSERT INTO shop_loyalty(client_id, amount, kind, sale_id, note, created_at) VALUES(?, ?, 'billz_bonus', ?, ?, ?)",
                  (cid, x, t.get("erp_sale"), f"бонус BILLZ {savdo.BONUS_PCT}% по договору {contract}", now))
        c.execute("INSERT INTO shop_loyalty(client_id, amount, kind, sale_id, note, created_at) VALUES(?, ?, 'to_frozen', ?, ?, ?)",
                  (cid, -x, t.get("erp_sale"), f"в замороженный по договору {contract}", now))
        c.execute("UPDATE sale3 SET paired=1 WHERE sid=?", (sid,))


def run_fix(sid: int, confirmer: int):
    import bonus_fix
    import erp_clients as ec
    import savdo_erp
    s, t = savdo.get(sid), get(sid)
    p = t.get("eplan") or {}
    text = s.get("text") or ""
    with shop.company_ctx(savdo_erp.company_id()):
        cl = shop.find_client(p["phone"]) if p.get("phone") else {}
        if not cl.get("found"):
            msg = "⚠️ Клиента нет в ERP — сначала «RADI ERP»"
            _set(sid, "fix", "fail", msg)
            return False, msg
        cid = cl["id"]
        contract, total = p.get("contract") or "", p.get("total") or 0
        frozen = round(total * savdo.BONUS_PCT / 100) if p.get("bonus") else 0
        dum = p.get("dum") or 0
        if p.get("bonus") is None:
            msg = "⚠️ Нет строки «Bonus omagan / oldi» — не понял, был ли бонус"
            _set(sid, "fix", "fail", msg)
            return False, msg
        if frozen and not contract:
            msg = "⚠️ Нет номера договора (Shartnoma)"
            _set(sid, "fix", "fail", msg)
            return False, msg
        now = core.now()
        with core.db() as c:
            sale_id = t.get("erp_sale")
            if not sale_id:
                sale_id, _ = _find_sale(c, cid, s.get("order_id") or "", contract, total)
            if frozen and c.execute("SELECT 1 FROM shop_bonus WHERE client_id=? AND status<>'cancelled' AND contract=?",
                                    (cid, contract)).fetchone():
                msg = f"⚠️ По договору {contract} уже есть замороженный бонус — уже разложено"
                _set(sid, "fix", "fail", msg)
                return False, msg
            base = now
            if sale_id:
                r = c.execute("SELECT created_at FROM shop_sales WHERE id=?", (sale_id,)).fetchone()
                try:
                    base = datetime.strptime(r["created_at"][:19], core.FMT) if r else now
                except ValueError:
                    pass
            if frozen:
                c.execute("INSERT INTO shop_bonus(client_id, sale_id, amount, unfreeze_at, contract) VALUES(?, ?, ?, ?, ?)",
                          (cid, sale_id, frozen, (base + timedelta(days=shop.FREEZE_DAYS)).strftime(core.FMT), contract))
                if sale_id:
                    c.execute("UPDATE shop_sales SET bonus_amount=?, bonus_frozen=1, contract=COALESCE(NULLIF(contract, ''), ?) WHERE id=?",
                              (frozen, contract, sale_id))
                ec._blog(c, cid, "to_frozen", f"Замороженный бонус {savdo.BONUS_PCT}% по договору {contract} (продажа из чата)",
                         frozen, confirmer)
            if dum:
                c.execute("INSERT INTO shop_loyalty(client_id, amount, kind, sale_id, note, created_at) VALUES(?, ?, 'dum', ?, ?, ?)",
                          (cid, dum, sale_id, f"хвост (dum) по договору {contract}", now.strftime(core.FMT)))
            c.execute("INSERT INTO shop_client_notes(client_id, text, by_uid, src, created_at) VALUES(?, ?, ?, 'group', ?)",
                      (cid, ("Из группы" + (f" (продажа №{sale_id})" if sale_id else "") + ":\n" + text)[:1000], confirmer,
                       now.strftime(core.FMT)))
        # чтобы «FIX B» / «Разложить все» не разложили эту продажу второй раз
        bonus_fix.init()
        with core.db() as c:
            c.execute("INSERT INTO bonus_fix(chat_id, thread_id, msg_id, text, plan, status, result, by_uid, created_at, done_at) "
                      "VALUES(?, ?, ?, ?, '{}', 'ok', ?, ?, ?, ?)", (s.get("chat_id"), s.get("thread_id"), s.get("msg_id"), text,
                                                                    "3 в 1", confirmer, now.strftime(core.FMT), now.strftime(core.FMT)))
    m = savdo.money
    parts = [f"❄️ {m(frozen)} в замороженный по договору {contract}" if frozen else "без замороженного бонуса («bonus oldi»)"]
    if dum:
        parts.append(f"+{m(dum)} в баллы (dum)")
    msg = "✅ " + " · ".join(parts) + " · заметка добавлена"
    p["_client_id"] = cid
    update_eplan(sid, p)
    _set(sid, "fix", "ok", msg, frozen=frozen)
    _pair(sid)
    return True, msg


def after_billz(sid: int) -> None:
    """Шаг BILLZ закончился — связать чек с продажей ERP и, если разбор уже был, записать пару строк бонуса."""
    try:
        _link_billz(sid)
        _pair(sid)
    except Exception:  # noqa: BLE001
        logging.exception("3 в 1: после BILLZ %s", sid)


# ---------- текст ----------

def date_line(e: dict) -> str:
    """Строка даты пробития в предпросмотре: всегда с датой. По умолчанию — день сообщения с продажей."""
    if not e.get("date_set"):
        return "🗓 <b>Дата пробития: выберите ниже</b>"
    iso = e.get("date") or core.now().strftime("%Y-%m-%d")  # пустая дата = сегодня
    shown = f"{iso[8:10]}.{iso[5:7]}.{iso[:4]}"
    where = "день сообщения" if iso == (e.get("cmd_date") or "") else "выбрано вручную"
    return f"🗓 <b>Дата пробития: {shown}</b> ({where})"


def preview(sid: int, poster_name: str = "") -> str:
    ensure_date(sid)
    s, t = savdo.get(sid), get(sid)
    p, e = s.get("plan") or {}, t.get("eplan") or {}
    m = savdo.money
    lines = [savdo.preview(p, poster_name), "",
             f"🏢 RADI ERP: продавец {e.get('seller_name') or '❓ ' + (e.get('seller') or '—')} · "
             + ("клиент есть" if e.get("client_known") else "клиент будет создан")
             ]
    lines.append(date_line(e))
    if e.get("bonus"):
        lines.append(f"❄️ Разбор: {m(e.get('bonus_add') or 0)} ({savdo.BONUS_PCT}%) — в замороженный по договору {e.get('contract') or '❓'}")
    elif e.get("bonus") is False:
        lines.append("🎁 Разбор: бонус уже получил — замороженного нет")
    if e.get("dum"):
        lines.append(f"➕ Разбор: хвост {m(e['dum'])} — в баллы")
    if e.get("problems"):
        lines.append("⚠️ ERP: " + "; ".join(e["problems"]))
    lines.append("")
    import erp
    icon = {"wait": "⏳", "run": "🔄", "ok": "", "fail": "", "cancel": "✖️"}
    for i, (k, (st, res)) in enumerate(state(sid).items(), 1):
        short = (res.splitlines()[0] if res else "") if st in ("ok", "fail") else {"wait": "ждёт подтверждения", "run": "выполняю…",
                                                                                     "cancel": "отменено"}.get(st, "")
        if k == "billz" and st == "wait" and erp.off():
            short, st = "связь с BILLZ отключена", "cancel"
        lines.append(f"{i}️⃣ <b>{TITLES[k]}</b>: {icon.get(st, '')}{' ' if icon.get(st) else ''}{_h(short)}")
    return "\n".join(lines)


def _h(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
