"""XUPING Bonus: каждую субботу в 11:00 — напоминание клиенту о баллах и замороженных бонусах (RADI ERP, компания XUPING)
с кнопками «👛 Hamyonni ochish» и «✍️ Menejerga yozish». Получают все клиенты в боте, у кого есть баллы или замороженные бонусы."""
import json
import logging

import core
import i18n

XUPING_CO = 1
DAY, HOUR = 5, 11  # суббота, 11:00 (Asia/Tashkent)

T = {
    "uz": {"hi": "💜 {name}, sizda bonuslar kutib turibdi!", "pts": "🎁 Bonus ballaringiz: {s}",
           "frz": "❄️ Muzlatilgan bonus: {s}", "open": "🔓 Ochiladi: {d}",
           "use": "🛍 Ballaringizni keyingi xaridda ishlating — xarid summasidan ayiriladi ✨\nSizni kutib qolamiz 🤗",
           "cab": "👛 Hamyonni ochish", "mgr": "✍️ Menejerga yozish", "cur": "so'm", "client": "Hurmatli mijoz"},
    "ru": {"hi": "💜 {name}, вас ждут бонусы!", "pts": "🎁 Ваши бонусные баллы: {s}",
           "frz": "❄️ Замороженный бонус: {s}", "open": "🔓 Разморозится: {d}",
           "use": "🛍 Потратьте баллы на следующую покупку — они вычитаются из суммы ✨\nЖдём вас 🤗",
           "cab": "👛 Открыть Hamyon", "mgr": "✍️ Написать менеджеру", "cur": "сум", "client": "Дорогой клиент"},
}
T["en"] = T["ru"]


def _m(v) -> str:
    return f"{round(v or 0):,}".replace(",", " ")


def _d(iso: str) -> str:
    return f"{iso[8:10]}.{iso[5:7]}.{iso[:4]}" if iso and len(iso) >= 10 else ""


def text_for(cid: int, uid: int):
    """Текст и кнопки для клиента; None — нечего напоминать (нет баллов и замороженных)."""
    import erp_testbot
    import managers
    pts = erp_testbot.points(cid, XUPING_CO) or 0
    frz = erp_testbot.frozen(cid, XUPING_CO) or []
    fsum = sum(x.get("amount") or 0 for x in frz)
    if pts <= 0 and fsum <= 0:
        return None
    cl = core.get_client(uid) or {}
    lang = i18n.lang_of(cl.get("lang"))
    t = T.get(lang, T["uz"])
    name = core.client_first_name(cl) or t["client"]
    lines = [t["hi"].format(name=name), "", t["pts"].format(s=f"{_m(pts)} {t['cur']}")]
    if fsum > 0:
        lines.append(t["frz"].format(s=f"{_m(fsum)} {t['cur']}"))
        near = min((x.get("unfreeze_at") or "" for x in frz if x.get("unfreeze_at")), default="")
        if near:
            lines.append(t["open"].format(d=_d(near)))
    lines += ["", t["use"]]
    rows = [[[t["cab"], "webapp"]]]
    try:
        url = (managers.client_contact(uid) or {}).get("url")
        if url:
            rows.append([[t["mgr"], "url:" + url]])
    except Exception:  # noqa: BLE001 — без кнопки менеджера
        logging.exception("XUPING Bonus: менеджер в напоминании о бонусах")
    return "\n".join(lines), json.dumps(rows)


def run() -> int:
    """Разослать напоминание всем клиентам XUPING в боте с баллами / замороженными. Возвращает, скольким."""
    import erp_testbot
    with core.db() as c:
        ids = [r[0] for r in c.execute("SELECT DISTINCT client_id FROM shop_client_co WHERE company_id=?", (XUPING_CO,))]
    sent, seen = 0, set()
    for cid in ids:
        try:
            uid = erp_testbot.xp_bot_uid(cid)
            if not uid or uid in seen or (core.get_client(uid) or {}).get("step") != "done":
                continue
            seen.add(uid)
            r = text_for(cid, uid)
            if not r:
                continue
            with core.db() as c:
                c.execute("INSERT INTO outbox(chat_id, text, markup, via) VALUES(?, ?, ?, 'client')", (uid, r[0], r[1]))
            sent += 1
        except Exception:  # noqa: BLE001 — один клиент не мешает остальным
            logging.exception("XUPING Bonus: напоминание о бонусах, клиент %s", cid)
    logging.info("XUPING Bonus: субботнее напоминание о бонусах — %s клиентам", sent)
    return sent


def tick() -> int:
    """Из фоновой проверки: в субботу с 11:00 — один раз за день."""
    t = core.now()
    if t.weekday() != DAY or t.hour < HOUR or not core.flag_once(f"bonus_week:{t.date().isoformat()}"):
        return 0
    return run()
