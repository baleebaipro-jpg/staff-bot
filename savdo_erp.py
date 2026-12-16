"""Продажа из чата в RADI ERP (вторая тема группы; первая тема — в BILLZ, savdo.py).

Сообщение менеджера — в том же формате, что и для BILLZ (savdo.parse): продавец (оплата), «Фамилия Имя», дата рождения,
«shartnoma: …», сумма, «bonus omagan / berilgan», телефон. Пока только Uzum Nasiya («Hojayin sizsiz Eplomayman!!» на остальное).
После «✅ Пробить» руководителя — продажа в ERP (shop.create_sale) в компании SALE_ERP_COMPANY (по умолчанию RADI):
оплата Uzum Nasiya, бонус 29% — замороженный на 210 дней (если «bonus omagan»), номер договора, текст — в заметку продажи.
Тема привязывается командой /erp_savdo в этой теме (руководитель). Очередь — та же таблица chat_sales (plan["erp"] = True).
"""
import re

import config
import core
import savdo
import shop


def topic() -> dict:
    return core.flag_json("savdo_erp_topic") or {}


def set_topic(chat: int, thread) -> None:
    core.flag_json("savdo_erp_topic", {"chat": chat, "thread": thread})


def is_topic(chat: int, thread) -> bool:
    from relay import sales_on  # раздел «Касса и BILLZ» в панели «📣 Пересылка»
    if not sales_on():
        return False
    t = topic()
    return bool(t) and t.get("chat") == chat and t.get("thread") == thread


def company_id() -> int:
    """Компания ERP для продаж из чата: config.SALE_ERP_COMPANY (название), по умолчанию XUPING."""
    want = str(getattr(config, "SALE_ERP_COMPANY", "XUPING") or "XUPING").strip().lower()
    cos = shop.companies()
    hit = [c for c in cos if (c["title"] or "").strip().lower() == want]
    return (hit or cos or [{"id": 1}])[0]["id"]


def _key(s: str) -> str:
    return re.sub(r"[^a-zа-я]", "", (s or "").lower().replace("x", "h").replace("kh", "h"))


def _seller(word: str, poster: int):
    """Продавец ERP — сотрудник RADI TEAM по имени («mohinur» → Moxinur …); несколько похожих — тот, кто написал."""
    key = _key(word)
    if not key:
        return poster if core.employee(poster) else None
    emps = [u for u, e in config.EMPLOYEES.items()
            if (k := _key((e.get("name") or "").split()[0] if e.get("name") else "")) and (k.startswith(key) or key.startswith(k))]
    if len(emps) > 1 and poster in emps:
        return poster
    return emps[0] if emps else None


def _nasiya():
    types = [t for t in shop.pay_types() if t.get("active", 1) and t.get("kind") == "nasiya"]
    uz = [t for t in types if "uzum" in (t["title"] or "").lower()]
    return (uz or types or [None])[0]


DUM_RE = re.compile(r"(?:^|[^a-zа-я])(dumi?|думи?)(?![a-zа-я])(.*)$", re.I)


def dum(text: str):
    """«dum» — добавить в активные баллы: «dum yoq» → 0; «dum 200.000» / «dumi bor 200 000» → 200000;
    «dumi bor» без суммы → None (такие не пробиваем); строки нет → 0."""
    for ln in (text or "").splitlines():
        mt = DUM_RE.search(ln)
        if not mt:
            continue
        rest = mt.group(2).lower()
        if re.search(r"yo.?q|йук|нет", rest):
            return 0
        n = savdo._num(rest)
        return n if n >= 1000 else (None if re.search(r"bor|бор", rest) else 0)
    return 0


def is_blocked(text: str) -> bool:
    """«dumi bor» без суммы — не пробиваем (ответ «Hojayin sizsiz…»)."""
    return dum(text) is None


def sale_date(text: str):
    """«08.12.2026 sale» (или «sale 08.12.2026») — продажа задним числом. Возвращает (ГГГГ-ММ-ДД | "", ошибка)."""
    from datetime import date
    m = savdo.SALE_DATE_RE.search(text or "")
    if not m:
        return "", ""
    d, mth, y = (int(x) for x in (m.group(1, 2, 3) if m.group(1) else m.group(4, 5, 6)))
    try:
        iso = date(y, mth, d).isoformat()
    except ValueError:
        return "", f"дата продажи «{m.group(0).strip()}» — такой даты нет"
    if iso > core.now().strftime("%Y-%m-%d"):
        return "", f"дата продажи {d:02d}.{mth:02d}.{y} — в будущем"
    if iso == core.now().strftime("%Y-%m-%d"):
        return "", ""
    return iso, ""


def plan(text: str, poster: int = 0) -> dict:
    """Что будет пробито в ERP. Ничего не создаёт."""
    move_old()
    p = savdo.parse(text)
    p["text"], p["erp"], p["problems"] = text, True, list(p["problems"])
    p["date"], why = sale_date(text)
    if why:
        p["problems"].append(why)
        p["date_bad"] = True
    with shop.company_ctx(company_id()):
        s = _seller(p["seller"], poster)
        p["seller_uid"], p["seller_name"] = (s, core.name(s)) if s else (None, "")
        if p["seller"] and not s:
            p["problems"].append(f"продавец «{p['seller']}» не найден среди сотрудников RADI TEAM")
        pay = _nasiya()
        p["pay_id"], p["pay_name"] = (pay["id"], pay["title"]) if pay else (None, "")
        if not pay:
            p["problems"].append("в ERP нет типа оплаты «Uzum Nasiya» (Настройки → Типы оплат)")
        cl = shop.find_client(p["phone"]) if p["phone"] else {}
        p["client_known"] = bool(cl.get("found"))
        p["client_now"] = cl.get("name") or "" if cl.get("found") else ""
        if not p["client_known"]:
            if not p.get("words"):
                p["problems"].append("не нашёл имя клиента (строка «Фамилия Имя»)")
            if not p["birth"]:
                p["problems"].append("новый клиент — нужна дата рождения")
        p["company"] = next((c["title"] for c in shop.companies() if c["id"] == shop.company()), "")
    p["bonus_add"] = round(p["total"] * savdo.BONUS_PCT / 100) if p.get("bonus") else 0
    p["dum"] = dum(text) or 0  # в активные баллы сразу
    return p


def move_old() -> None:
    """Один раз: продажи из этой темы, пробитые не в ту компанию (до выбора XUPING), — перенести в нужную компанию."""
    if not core.flag_once("savdo_erp_moved_" + str(company_id())):
        return
    cid = company_id()
    with core.db() as c:
        ids = [int(r["order_id"]) for r in c.execute("SELECT order_id, plan FROM chat_sales WHERE status='ok' AND order_id<>''")
               if '"erp": true' in (r["plan"] or "") and str(r["order_id"]).isdigit()]
        pt = c.execute("SELECT id FROM shop_points WHERE company_id=? AND active=1 ORDER BY id LIMIT 1", (cid,)).fetchone()
        for sid in ids:
            c.execute("UPDATE shop_sales SET company_id=?, point_id=? WHERE id=? AND company_id<>?", (cid, pt["id"] if pt else None, sid, cid))


def can_run(p: dict) -> bool:
    return bool(not p.get("date_bad") and p.get("seller_uid") and p.get("pay_id") and p.get("total") and p.get("phone")
                and (p.get("client_known") or (p.get("words") and p.get("birth"))))


def preview(p: dict, poster_name: str = "") -> str:
    m = savdo.money
    lines = [f"🧾 <b>Продажа из чата → RADI ERP</b>{' · от ' + poster_name if poster_name else ''}",
             f"🏢 Компания: {p.get('company') or '—'}",
             *([f"🗓 <b>Задним числом: {p['date'][8:10]}.{p['date'][5:7]}.{p['date'][:4]}</b>"] if p.get("date") else []),
             f"👤 Продавец: {p.get('seller_name') or '❓ ' + (p['seller'] or '—')}",
             f"💳 Оплата: {p.get('pay_name') or '❓'}",
             f"🙍 Клиент: {' '.join(p.get('words') or []) or '—'} · {p['phone'] or '❓'}"
             + (f"\n    в ERP: {p['client_now'] or 'есть'}" if p.get("client_known") else "\n    в ERP нет — будет создан"),
             f"🎂 {p['birth'][8:10]}.{p['birth'][5:7]}.{p['birth'][:4]}" if p["birth"] else "🎂 —",
             f"📄 Договор: {p['contract'] or '—'}",
             f"💰 Сумма: <b>{m(p['total'])}</b>",
             (f"❄️ Бонус клиенту: +{m(p['bonus_add'])} ({savdo.BONUS_PCT}%) — заморожен на {shop.FREEZE_DAYS} дней" if p.get("bonus")
              else "🎁 Бонус: не начисляется" + (f" («{p['bonus_line']}») — ✅ отмечу «Бонус получен»" if p.get("bonus") is False
                                                 else " — ⚠️ в сообщении нет строки «bonus omagan / berilgan»")),
             f"🎁 В активные баллы: +{m(p['dum'])} (dum)" if p.get("dum") else "🎁 В активные баллы: ничего (dum yoq)"]
    if p["problems"]:
        lines.append("\n⚠️ " + "\n⚠️ ".join(p["problems"]))
    return "\n".join(lines)


def run(sid: int, confirmer: int):
    """Пробить в ERP (после «✅ Пробить»). Кассир — тот, кто подтвердил. Возвращает (ok, текст)."""
    s = savdo.get(sid)
    p = s["plan"] or {}
    with shop.company_ctx(company_id()):
        ok, msg, sale_id = shop.create_sale(confirmer, {
            "phone": p["phone"], "name": " ".join(p.get("words") or []), "birth": p.get("birth") or "", "date": p.get("date") or "",
            "amount": p["total"], "seller_id": p["seller_uid"],
            "payments": [{"type_id": p["pay_id"], "amount": p["total"]}],
            "loyalty_on": False, "frozen_bonus": p.get("bonus_add") or 0, "bonus_mode": "sum", "bonus_value": p.get("dum") or 0, "contract": p.get("contract") or "", "bonus_got": p.get("bonus") is False,
            "note": ("Из чата: " + (s.get("poster_name") or "") + "\n" + (s.get("text") or ""))[:300]}, allow_backdate=True)
    if not ok:
        savdo.finish(sid, "error", msg)
        return False, "⚠️ " + msg
    savdo.finish(sid, "ok", msg, str(sale_id), str(sale_id))
    try:  # само сообщение из группы — в заметки клиента (как написал менеджер)
        with core.db() as c:
            r = c.execute("SELECT client_id FROM shop_sales WHERE id=?", (sale_id,)).fetchone()
            if r and r["client_id"]:
                c.execute("INSERT INTO shop_client_notes(client_id, text, by_uid, src, created_at, company_id) VALUES(?, ?, ?, 'group', ?, ?)",
                          (r["client_id"], ("Из группы (продажа №" + str(sale_id) + "):\n" + (s.get("text") or ""))[:1000],
                           confirmer, core.now().strftime(core.FMT), company_id()))
    except Exception:  # noqa: BLE001
        import logging
        logging.exception("ERP: заметка клиента из группы")
    return True, msg
