"""Разбор бонусов из группы (RADI ERP): замороженный бонус рассрочки из баллов — в «замороженные» по номеру договора.

Зачем: при переносе из BILLZ весь баланс клиента лёг в «Баллы», в том числе бонус за рассрочку (BILLZ его не замораживает).
Руководитель пересылает в тему «Разбор бонусов» сообщения о продажах (формат — как в теме продаж, savdo.parse):
продавец (Uzum), клиент, «Shartnoma …», сумма, «Dum …», «Bonus …», телефон.

По каждому сообщению — предпросмотр (ничего не меняется), после «✅ Подтвердить»:
  - «bonus olmagan / omagan» → замороженный = сумма × SALE_BONUS_PCT (29%): из баллов −X (shop_loyalty, kind='to_frozen'),
    замороженный бонус +X (shop_bonus, contract = номер договора, привязка к продаже, если нашлась);
  - «bonus oldi / berilgan» → замороженного нет, только заметка;
  - dum (хвост) — уже в баллах, ничего не меняем;
  - само сообщение — в заметки клиента.
Пока только Uzum Nasiya (остальные оплаты — позже). Тема привязывается командой /bonus_fix в ней.
"""
import json
import re
from datetime import datetime, timedelta

import core
import savdo
import shop

TOPIC_FLAG = "bonus_fix_topic"
PCT = savdo.BONUS_PCT


def init() -> None:
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS bonus_fix(id INTEGER PRIMARY KEY, chat_id INTEGER, thread_id INTEGER, msg_id INTEGER, "
                  "text TEXT, plan TEXT, status TEXT DEFAULT 'wait', result TEXT, by_uid INTEGER, created_at TEXT, done_at TEXT)")
        cols = {r[1] for r in c.execute("PRAGMA table_info(shop_bonus)")}
        if cols and "contract" not in cols:
            c.execute("ALTER TABLE shop_bonus ADD COLUMN contract TEXT")


def topic() -> dict:
    return core.flag_json(TOPIC_FLAG) or {}


def set_topic(chat: int, thread) -> None:
    core.flag_json(TOPIC_FLAG, {"chat": chat, "thread": thread})


def is_topic(chat: int, thread) -> bool:
    t = topic()
    return bool(t) and t.get("chat") == chat and t.get("thread") == thread


def _uzum(p: dict) -> bool:
    w = f"{p.get('pay') or ''} {p.get('seller') or ''}".lower()
    return "uzum" in w or "nasiya" in w or "насия" in w


def _client(p: dict):
    """Клиент ERP: по телефону, иначе по имени (только если такой один)."""
    if p.get("phone"):
        cl = shop.find_client(p["phone"])
        if cl.get("found"):
            return cl["id"], cl["name"]
    name = " ".join(p.get("words") or []).strip()
    if len(name) >= 5:
        with core.db() as c:
            rows = c.execute("SELECT id, name FROM shop_clients WHERE lower(name)=lower(?) AND COALESCE(hidden, 0)=0",
                             (name,)).fetchall()
        if len(rows) == 1:
            return rows[0]["id"], rows[0]["name"]
    return None, ""


def _sale(c, cid: int, contract: str, total: float):
    """Продажа клиента в компании BILLZ: по номеру договора (поле «договор» или заметка), иначе по сумме (последняя)."""
    rows = [dict(r) for r in c.execute(
        "SELECT id, created_at, amount, discount, contract, note FROM shop_sales WHERE company_id=? AND client_id=? AND status='ok' "
        "ORDER BY created_at DESC", (shop.billz_company(), cid))]
    if contract:
        for r in rows:
            if (r["contract"] or "") == contract or contract in (r["note"] or ""):
                return r, "договор"
    used = {x[0] for x in c.execute("SELECT sale_id FROM shop_bonus WHERE client_id=? AND sale_id IS NOT NULL", (cid,))}
    for r in rows:  # по сумме — только продажа без своего договора и без замороженного бонуса
        if r["id"] in used or (r["contract"] and r["contract"] != contract):
            continue
        if total and abs((r["amount"] or 0) - (r["discount"] or 0) - total) < 1:
            return r, "сумма"
    return None, ""


def plan(text: str) -> dict:
    """Что будет сделано. Ничего не меняет."""
    init()
    p = savdo.parse(text)
    out = {"text": text, "contract": p.get("contract") or "", "total": p.get("total") or 0, "phone": p.get("phone") or "",
           "name": " ".join(p.get("words") or []), "pay": p.get("pay") or "", "bonus": p.get("bonus"),
           "bonus_line": p.get("bonus_line") or "", "problems": [], "skip": ""}
    try:
        import savdo_erp
        out["dum"] = savdo_erp.dum(text) or 0
    except Exception:  # noqa: BLE001
        out["dum"] = 0
    if not out["total"] and not out["phone"]:
        out["skip"] = "не продажа"
        return out
    if not _uzum(p):
        out["skip"] = "пока разбираю только Uzum Nasiya"
        return out
    cid, cname = _client(p)
    out["client_id"], out["client_name"] = cid, cname
    if not cid:
        out["problems"].append("клиент не найден в ERP (по номеру и имени)")
    if out["bonus"] is None:
        out["problems"].append("нет строки «Bonus olmagan / oldi» — не понял, был ли бонус")
    if not out["contract"]:
        out["problems"].append("нет номера договора (Shartnoma)")
    out["frozen"] = round(out["total"] * PCT / 100) if out["bonus"] else 0
    if cid:
        with core.db() as c:
            sale, how = _sale(c, cid, out["contract"], out["total"])
            out["sale_id"], out["sale_by"] = (sale["id"], how) if sale else (None, "")
            out["sale_at"] = sale["created_at"] if sale else ""
            dup = c.execute("SELECT id, amount FROM shop_bonus WHERE client_id=? AND status<>'cancelled' AND "
                            "((contract<>'' AND contract=?) OR (sale_id IS NOT NULL AND sale_id=?))",
                            (cid, out["contract"] or "-", out["sale_id"] or -1)).fetchone() if out["frozen"] else None
        out["balance"] = shop.loyalty_balance(cid)
        if dup:
            out["problems"].append(f"по этому договору уже есть замороженный бонус {savdo.money(dup['amount'])} — уже разложено")
        elif out["frozen"] and out["balance"] < out["frozen"] - 0.5:
            out["problems"].append(f"в баллах только {savdo.money(out['balance'])} — меньше, чем бонус {savdo.money(out['frozen'])}")
    base = out.get("sale_at") or core.now().strftime(core.FMT)
    try:
        out["unfreeze_at"] = (datetime.strptime(base[:19], core.FMT) + timedelta(days=shop.FREEZE_DAYS)).strftime(core.FMT)
    except ValueError:
        out["unfreeze_at"] = (core.now() + timedelta(days=shop.FREEZE_DAYS)).strftime(core.FMT)
    return out


def can_run(p: dict) -> bool:
    return not p.get("skip") and not p.get("problems") and bool(p.get("client_id"))


def preview(p: dict) -> str:
    m = savdo.money
    if p.get("skip"):
        return f"⏭ {p['skip']}"
    d = lambda s: f"{s[8:10]}.{s[5:7]}.{s[:4]}" if s else "—"  # noqa: E731
    lines = ["🧊 <b>Разбор бонуса</b>",
             f"🙍 Клиент: {p.get('client_name') or p.get('name') or '—'} · {p.get('phone') or '—'}",
             f"📄 Договор: {p.get('contract') or '—'}",
             f"💰 Сумма: {m(p['total'])}",
             (f"🧾 Продажа в ERP: №{p['sale_id']} от {d(p.get('sale_at'))} (найдена по: {p['sale_by']})" if p.get("sale_id")
              else "🧾 Продажа в ERP: не найдена — бонус будет привязан только к договору")]
    if p.get("bonus"):
        lines.append(f"🎁 Баллы сейчас: {m(p.get('balance') or 0)} → станет {m((p.get('balance') or 0) - p['frozen'])}")
        lines.append(f"❄️ В замороженный: <b>{m(p['frozen'])}</b> ({PCT}%) по договору {p.get('contract') or '—'}")
    elif p.get("bonus") is False:
        lines.append(f"🎁 Бонус уже получил («{p.get('bonus_line')}») — замороженного нет, только заметка")
    if p.get("dum"):
        lines.append(f"➕ Хвост (dum) {m(p['dum'])} — остаётся в баллах")
    lines.append("📝 Сообщение сохранится в заметки клиента")
    if p.get("problems"):
        lines.append("\n⚠️ " + "\n⚠️ ".join(p["problems"]) + "\nНичего не меняю.")
    return "\n".join(lines)


def save(chat, thread, msg_id, uid, text, p) -> int:
    init()
    with core.db() as c:
        cur = c.execute("INSERT INTO bonus_fix(chat_id, thread_id, msg_id, text, plan, by_uid, created_at) VALUES(?, ?, ?, ?, ?, ?, ?)",
                        (chat, thread, msg_id, text, json.dumps(p, ensure_ascii=False), uid, core.now().strftime(core.FMT)))
        return cur.lastrowid


def get(fid: int) -> dict:
    with core.db() as c:
        r = c.execute("SELECT * FROM bonus_fix WHERE id=?", (int(fid),)).fetchone()
    return dict(r) if r else {}


def _finish(fid: int, status: str, result: str) -> None:
    with core.db() as c:
        c.execute("UPDATE bonus_fix SET status=?, result=?, done_at=? WHERE id=?", (status, result, core.now().strftime(core.FMT), fid))


def skip(fid: int) -> None:
    _finish(fid, "skip", "пропущено")


def run(fid: int, uid: int):
    """Подтверждено: заново проверить (данные могли измениться) и разложить. (ok, текст)."""
    r = get(fid)
    if not r:
        return False, "Запись не найдена."
    if r["status"] == "ok":
        return False, "Уже разложено."
    p = plan(r["text"])
    if not can_run(p):
        msg = p.get("skip") or "; ".join(p.get("problems") or ["не получилось"])
        _finish(fid, "error", msg)
        return False, "⚠️ " + msg
    import erp_clients as ec
    now = core.now().strftime(core.FMT)
    cid, m = p["client_id"], savdo.money
    with core.db() as c:
        if p["frozen"]:
            c.execute("INSERT INTO shop_loyalty(client_id, amount, kind, sale_id, note, created_at, by_uid) VALUES(?, ?, 'to_frozen', ?, ?, ?, ?)",
                      (cid, -p["frozen"], p.get("sale_id"), f"в замороженный по договору {p['contract']} (разбор из группы)", now, uid))
            c.execute("INSERT INTO shop_bonus(client_id, sale_id, amount, unfreeze_at, contract) VALUES(?, ?, ?, ?, ?)",
                      (cid, p.get("sale_id"), p["frozen"], p["unfreeze_at"], p["contract"]))
            if p.get("sale_id"):
                c.execute("UPDATE shop_sales SET contract=? WHERE id=? AND COALESCE(contract, '')=''", (p["contract"], p["sale_id"]))
            ec._blog(c, cid, "to_frozen", f"Из баллов в замороженный по договору {p['contract']} (разбор из группы)", -p["frozen"], uid)
        c.execute("INSERT INTO shop_client_notes(client_id, text, by_uid, src, created_at) VALUES(?, ?, ?, 'group', ?)",
                  (cid, ("Из группы:\n" + r["text"])[:1000], uid, now))
    res = (f"✅ {p['client_name']}: {m(p['frozen'])} из баллов → замороженный по договору {p['contract']}" if p["frozen"]
           else f"✅ {p['client_name']}: замороженного нет, заметка добавлена")
    _finish(fid, "ok", res)
    return True, res


def from_chat_sales() -> list:
    """Продажи, уже прошедшие через тему продаж в BILLZ (chat_sales): Uzum, бонус начислен — их тоже можно разложить."""
    with core.db() as c:
        rows = c.execute("SELECT id, text, plan FROM chat_sales WHERE status='ok' ORDER BY id").fetchall()
        done = {r[0] for r in c.execute("SELECT text FROM bonus_fix WHERE status IN ('ok', 'wait')")} if rows else set()
    out = []
    for r in rows:
        if '"erp": true' in (r["plan"] or "") or r["text"] in done:
            continue  # продажи темы ERP уже с замороженным бонусом
        out.append(r["text"])
    return out


def summary() -> str:
    init()
    with core.db() as c:
        rows = c.execute("SELECT status, plan, result FROM bonus_fix").fetchall()
    n = {"ok": 0, "wait": 0, "skip": 0, "error": 0}
    moved = 0
    for r in rows:
        n[r["status"]] = n.get(r["status"], 0) + 1
        if r["status"] == "ok":
            mt = re.search(r"([\d ]+) из баллов", r["result"] or "")
            moved += int(mt.group(1).replace(" ", "")) if mt else 0
    return (f"🧊 <b>Разбор бонусов — итог</b>\n✅ Разложено: {n['ok']} · в замороженный {savdo.money(moved)}\n"
            f"⏳ Ждут подтверждения: {n['wait']}\n⚠️ Не получилось: {n['error']}\n⏭ Пропущено: {n['skip']}")
