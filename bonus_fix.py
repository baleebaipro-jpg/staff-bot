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


# ---------- карточка клиента ERP: «🧊 Исправить бонус» — все договоры клиента сразу ----------
_CONTRACT_RE = re.compile(r"(?:shartnoma|shartnomа|договор|dogovor|contract)[\s:№#]{0,6}([A-Za-z]{0,5}-?\d{5,})", re.I)


def _contract_in(text: str) -> str:
    m = _CONTRACT_RE.search(text or "")
    return m.group(1) if m else ""


def _note_info(note: str) -> dict:
    """Сообщение из группы в заметке продажи BILLZ (одной строкой): «… Shartnoma 68065180 1.800.000 Bonus omagan Dum yoq …»."""
    low = (note or "").lower()
    out = {"contract": _contract_in(note), "bonus": None, "uzum": "uzum" in low or "узум" in low, "dumbor": bool(savdo.is_debt_case(note)),
           "other": bool(re.search(r"variant|alif|anor|iman|вариант|алиф|анор|иман", low))}
    m = re.search(r"(?:bonus|бонус)\s+([^\s,.;]+)", low)
    if m:
        w = m.group(1)
        if re.search(r"ma.?g?.?an|magan|yo.?q|нет|не", w):
            out["bonus"] = True
        elif re.search(r"beril|o.?l?gan|oldi|bor|получ|дали", w):
            out["bonus"] = False
    return out


def client_plan(cid: int, _msgs=None) -> dict:
    """Все рассрочки клиента: сообщения из группы (по номеру) + продажи ERP с оплатой рассрочкой. Ничего не меняет.
    status: freeze — «omagan», заморозить; oldi — бонус уже получил; done — уже разложено; ask — неизвестно (решает владелец);
    other — не Uzum Nasiya (пока не разбираем)."""
    init()
    with core.db() as c:
        cl = c.execute("SELECT * FROM shop_clients WHERE id=?", (int(cid),)).fetchone()
        if not cl:
            return {"items": [], "balance": 0}
        tails = {shop._tail(p) for p in (cl["phone"], cl["phone2"] if "phone2" in cl.keys() else "") if p and len(shop._tail(p)) == 9}
        msgs = _msgs if _msgs is not None else _all_msgs(c)
        nas = {r[0] for r in c.execute("SELECT id FROM shop_pay_types WHERE kind='nasiya'")}
        sales = [dict(r) for r in c.execute(
            "SELECT id, created_at, amount, discount, contract, note FROM shop_sales WHERE client_id=? AND status='ok' ORDER BY created_at",
            (int(cid),))]
        pays = {}
        for r in c.execute("SELECT sale_id, pay_type_id, t.title FROM shop_sale_pay p LEFT JOIN shop_pay_types t ON t.id=p.pay_type_id "
                           "WHERE sale_id IN (SELECT id FROM shop_sales WHERE client_id=?)", (int(cid),)):
            pays.setdefault(r[0], []).append((r[1], r[2] or ""))
        bon = [dict(r) for r in c.execute("SELECT id, sale_id, contract, amount FROM shop_bonus WHERE client_id=? AND status<>'cancelled'",
                                          (int(cid),))]
    items, seen_txt = {}, set()
    for mm in msgs:  # сообщения из группы с номером клиента
        t = mm["text"] or ""
        if t in seen_txt:
            continue
        p = savdo.parse(t)
        if not p.get("phone") or shop._tail(p["phone"]) not in tails:
            continue
        seen_txt.add(t)
        key = p.get("contract") or f"msg{len(items)}"
        try:
            import savdo_erp
            dm = savdo_erp.dum(t) or 0
        except Exception:  # noqa: BLE001
            dm = 0
        items[key] = {"key": key, "contract": p.get("contract") or "", "total": p.get("total") or 0, "date": (mm["created_at"] or "")[:10],
                      "sale_id": None, "text": t, "bonus": p.get("bonus"), "uzum": _uzum(p), "dum": dm, "src": "группа"}
    # заметки клиента (из BILLZ, из группы, старое поле «заметка»): те же сообщения о продажах — договор, «omagan / oldi», сумма
    with core.db() as c:
        ntexts = [r[0] or "" for r in c.execute("SELECT text FROM shop_client_notes WHERE client_id=?", (int(cid),))]
    old = cl["note"] or ""
    ntexts += [x for x in re.split(r"\n\s*\n|(?=\[\d{2}\.\d{2}\.\d{4}\])|(?=BILLZ \d{4}-\d{2}-\d{2}:)", old) if x.strip()]
    for t in ntexts:
        if t in seen_txt or not re.search(r"bonus|бонус|shartnoma|договор", t, re.I):
            continue
        seen_txt.add(t)
        multi = "\n" in t.strip()
        p = savdo.parse(t) if multi else {}
        ni = _note_info(t)
        ctr = (p.get("contract") or ni["contract"] or "") if multi else ni["contract"]
        bonus = p.get("bonus") if multi and p.get("bonus") is not None else ni["bonus"]
        total = p.get("total") or 0
        if not total:
            mt = re.search(r"(\d{1,3}(?:[.\s,]\d{3}){1,3})(?!\d)", t)
            total = savdo._num(mt.group(1)) if mt else 0
        it = items.get(ctr) if ctr else next((x for x in items.values() if x["total"] and abs(x["total"] - total) < 1), None)
        if it:  # уже есть (сообщение из группы) — только дополнить
            if it.get("bonus") is None:
                it["bonus"] = bonus
            it["dumbor"] = it.get("dumbor") or ni["dumbor"]
            continue
        if bonus is None and not ctr:
            continue
        key = ctr or f"note{len(items)}"
        items[key] = {"key": key, "contract": ctr, "total": total, "date": "", "sale_id": None, "text": "", "bonus": bonus,
                      "uzum": (_uzum(p) if multi else False) or (ni["uzum"] and not ni["other"]), "dum": 0, "dumbor": ni["dumbor"],
                      "src": "заметка клиента", "from_note": True}
    for s in sales:  # продажи ERP с оплатой рассрочкой
        sp = pays.get(s["id"]) or []
        if not any(t in nas for t, _ in sp):
            continue
        ctr = s["contract"] or _contract_in(s["note"]) or ""
        net = (s["amount"] or 0) - (s["discount"] or 0)
        it = items.get(ctr) if ctr else None
        if not it:  # без договора — найти сообщение по сумме
            it = next((x for x in items.values() if not x["sale_id"] and x["total"] and abs(x["total"] - net) < 1
                       and (not ctr or not x["contract"])), None)
        if it:
            it["sale_id"], it["date"] = s["id"], (s["created_at"] or "")[:10]
            it["contract"] = it["contract"] or ctr
            it["total"] = it["total"] or net
            if it.get("bonus") is None:  # нет «omagan / oldi» в сообщении — может быть в заметке продажи
                ni = _note_info(s["note"])
                it["bonus"], it["dumbor"] = ni["bonus"], it.get("dumbor") or ni["dumbor"]
            if it.get("from_note"):  # из заметки клиента: Uzum ли — смотрим и по оплате продажи
                it["uzum"] = it["uzum"] or any("uzum" in (n or "").lower() for _, n in sp)
            continue
        key = ctr or f"sale{s['id']}"
        ni = _note_info(s["note"])  # в заметке BILLZ часто лежит само сообщение из группы — «omagan / oldi» берём оттуда
        uz = (any("uzum" in (n or "").lower() for _, n in sp) or ni["uzum"]) and not (ni["other"] and not ni["uzum"])
        items[key] = {"key": key, "contract": ctr, "total": net, "date": (s["created_at"] or "")[:10], "sale_id": s["id"], "text": "",
                      "bonus": ni["bonus"], "uzum": uz, "dum": 0, "dumbor": ni["dumbor"],
                      "src": "заметка BILLZ" if ni["bonus"] is not None or ni["dumbor"] else "продажа", "pay": ", ".join(n for _, n in sp)}
    out = []
    for it in sorted(items.values(), key=lambda x: x["date"] or ""):
        it["frozen"] = round(it["total"] * PCT / 100)
        b = next((x for x in bon if (it["contract"] and x["contract"] == it["contract"]) or (it["sale_id"] and x["sale_id"] == it["sale_id"])), None)
        if b:
            it["status"], it["frozen"] = "done", b["amount"]
        elif not it["total"]:
            it["status"], it["why"] = "other", "нет суммы — проверьте вручную"
        elif it.get("from_note") and not it["sale_id"] and not it["uzum"] and it["bonus"] is not None:
            it["status"], it["why"] = "other", "из заметки, продажа не найдена и не видно, что Uzum"
        elif it.get("dumbor") or (it["text"] and savdo.is_debt_case(it["text"])):
            it["status"], it["why"] = "other", "dumi bor — пока не разбираю"
        elif (it["text"] or it["src"] == "заметка BILLZ") and not it["uzum"]:
            it["status"], it["why"] = "other", "не Uzum Nasiya — пока не разбираю"
        elif it["bonus"] is True:
            it["status"] = "freeze"
        elif it["bonus"] is False:
            it["status"] = "oldi"
        else:
            it["status"] = "ask"
        it["date"] = f"{it['date'][8:10]}.{it['date'][5:7]}.{it['date'][:4]}" if it["date"] else ""
        out.append(it)
    return {"items": out, "balance": shop.loyalty_balance(int(cid))}


def client_run(uid: int, cid: int, picks=()):
    """Разложить: все «freeze» + отмеченные владельцем «ask». (ok, текст)."""
    import erp_clients as ec
    if not shop.can(uid, "bonus_edit"):
        return False, "Исправлять бонусы может только владелец."
    pl = client_plan(cid)
    picks = {str(k) for k in (picks or [])}
    todo = [x for x in pl["items"] if x["status"] == "freeze" or (x["status"] == "ask" and x["key"] in picks)]
    if not todo:
        return False, "Нечего исправлять — всё уже на своих местах."
    bal, done, skipped = pl["balance"], [], []
    now = core.now()
    m = savdo.money
    with core.db() as c:
        for it in todo:
            x = it["frozen"]
            if x <= 0:
                continue
            if bal < x - 0.5:
                skipped.append(f"{it['contract'] or 'продажа №' + str(it['sale_id'])}: в баллах {m(bal)} — меньше {m(x)}")
                continue
            base = now
            if it["sale_id"]:
                r = c.execute("SELECT created_at FROM shop_sales WHERE id=?", (it["sale_id"],)).fetchone()
                try:
                    base = datetime.strptime(r["created_at"][:19], core.FMT)
                except (TypeError, ValueError):
                    pass
            label = f"договору {it['contract']}" if it["contract"] else f"продаже №{it['sale_id']}"
            c.execute("INSERT INTO shop_loyalty(client_id, amount, kind, sale_id, note, created_at, by_uid) VALUES(?, ?, 'to_frozen', ?, ?, ?, ?)",
                      (cid, -x, it["sale_id"], f"в замороженный по {label} (Исправить бонус)", now.strftime(core.FMT), uid))
            c.execute("INSERT INTO shop_bonus(client_id, sale_id, amount, unfreeze_at, contract) VALUES(?, ?, ?, ?, ?)",
                      (cid, it["sale_id"], x, (base + timedelta(days=shop.FREEZE_DAYS)).strftime(core.FMT), it["contract"] or ""))
            if it["sale_id"] and it["contract"]:
                c.execute("UPDATE shop_sales SET contract=? WHERE id=? AND COALESCE(contract, '')=''", (it["contract"], it["sale_id"]))
            ec._blog(c, cid, "to_frozen", f"Из баллов в замороженный по {label} (Исправить бонус)", -x, uid)
            if it["text"] and not c.execute("SELECT 1 FROM shop_client_notes WHERE client_id=? AND text LIKE ?",
                                            (cid, "%" + it["text"][:60] + "%")).fetchone():
                c.execute("INSERT INTO shop_client_notes(client_id, text, by_uid, src, created_at) VALUES(?, ?, ?, 'group', ?)",
                          (cid, ("Из группы:\n" + it["text"])[:1000], uid, now.strftime(core.FMT)))
            if it["text"]:  # FIX B / «Разложить все» второй раз не возьмут
                c.execute("INSERT INTO bonus_fix(text, plan, status, result, by_uid, created_at, done_at) VALUES(?, '{}', 'ok', ?, ?, ?, ?)",
                          (it["text"], "Исправить бонус (карточка)", uid, now.strftime(core.FMT), now.strftime(core.FMT)))
            bal -= x
            done.append(f"{label}: {m(x)}")
    msg = (f"✅ В замороженный: {len(done)} · {m(sum(float(d.rsplit(': ', 1)[1].replace(' ', '')) for d in done))}" if done else "Ничего не перенесено")
    if skipped:
        msg += "\n⚠️ Не хватило баллов: " + "; ".join(skipped)
    return bool(done), msg


def _all_msgs(c) -> list:
    return [dict(r) for r in c.execute("SELECT text, created_at FROM chat_sales WHERE status<>'cancel' ORDER BY id")] + \
           [dict(r) for r in c.execute("SELECT text, created_at FROM bonus_fix WHERE status<>'skip' ORDER BY id")]


def all_plan() -> dict:
    """ERP → Бонусы → «Разобрать все»: все клиенты с рассрочками (продажи с оплатой рассрочкой) — одной таблицей. Ничего не меняет."""
    init()
    with core.db() as c:
        ids = [r[0] for r in c.execute(
            "SELECT DISTINCT s.client_id FROM shop_sales s JOIN shop_sale_pay p ON p.sale_id=s.id JOIN shop_pay_types t ON t.id=p.pay_type_id "
            "WHERE t.kind='nasiya' AND s.status='ok' AND s.client_id IS NOT NULL")]
        # + клиенты, у которых договор только в заметках (продажи в ERP может не быть) — чтобы попали все
        ids += [r[0] for r in c.execute(
            "SELECT DISTINCT client_id FROM shop_client_notes WHERE lower(text) LIKE '%shartnoma%' OR text LIKE '%договор%' "
            "UNION SELECT id FROM shop_clients WHERE lower(COALESCE(note, '')) LIKE '%shartnoma%'") if r[0] and r[0] not in ids]
        names = {r[0]: (r[1] or "", r[2] or "") for r in c.execute("SELECT id, name, phone FROM shop_clients")}
        msgs = _all_msgs(c)
    rows, tot = [], {"freeze": 0, "ask": 0, "done": 0, "oldi": 0, "other": 0, "sum": 0, "short": 0}
    for cid in ids:
        pl = client_plan(cid, msgs)
        need = sum(x["frozen"] for x in pl["items"] if x["status"] == "freeze")
        for x in pl["items"]:
            x["client_id"], (x["name"], x["phone"]) = cid, names.get(cid, ("", ""))
            x["short"] = x["status"] == "freeze" and need > pl["balance"] + 0.5
            tot[x["status"]] = tot.get(x["status"], 0) + 1
            if x["status"] == "freeze":
                tot["sum"] += x["frozen"]
                tot["short"] += x["short"]
            x.pop("text", None)  # полный текст не нужен в таблице
            rows.append(x)
    order = {"freeze": 0, "ask": 1, "oldi": 2, "other": 3, "done": 4}
    rows.sort(key=lambda x: (order.get(x["status"], 9), x["name"]))
    return {"rows": rows, "total": tot}


def all_run(uid: int, picks=()):
    """Разложить все «omagan» + отмеченные «ask» (picks: ["<client_id>:<key>", …]). (ok, текст)."""
    if not shop.can(uid, "bonus_edit"):
        return False, "Исправлять бонусы может только владелец."
    by = {}
    for p in picks or []:
        a, _, k = str(p).partition(":")
        if a.isdigit():
            by.setdefault(int(a), []).append(k)
    pl = all_plan()
    cids = sorted({x["client_id"] for x in pl["rows"] if x["status"] == "freeze"} | set(by))
    n, bad = 0, []
    for cid in cids:
        ok, msg = client_run(uid, cid, by.get(cid, []))
        if ok:
            n += 1
        if "⚠️" in msg or not ok and "Нечего" not in msg:
            bad.append(msg.replace("\n", " "))
    return n > 0, f"✅ Исправлено клиентов: {n}" + (f"\n⚠️ {len(bad)}: " + " | ".join(bad[:10]) if bad else "")
