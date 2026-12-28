"""Подписка Silver / Gold через закрытые каналы (бот подписки — отдельный, на другом сервере).

Бот подписки после оплаты выдаёт ссылку в канал, а когда подписка не продлена — удаляет человека из канала.
XUPING Bonus — админ этих каналов и видит, кто вошёл и кто вышел:
  вошёл в «XUPING (Silver Tarif)» → статус Silver;
  вошёл в «XP ( Gold Plan)»       → статус Plus (если не в Silver);
  удалили / вышел                 → статус по оставшимся каналам, нет ни в одном — Bronza.
Статус меняется везде: XUPING Bonus (clients.tier, клиенту — сообщение) и RADI ERP (shop_clients.tier).
Кто в канале, но ещё не в XUPING Bonus — статус ставится после регистрации (subs_pending).
Один раз по каждому каналу — «подгонка» тех, кто уже там сидит (только повышение, ручные статусы не понижаем).
Порядок статусов: Bronza → Plus → Silver. Каналы — config.SUB_CHANNELS. Бывшие Gold один раз переведены в Plus (migrate_gold).
"""
import asyncio
import logging
import re

from telegram import Update
from telegram.error import TelegramError

import config
import core

RANK = {"bronza": 0, "plus": 1, "silver": 2}
ORDER = ("silver", "plus")  # от старшего: в каком канале человек — такой статус
# Канал → статус, если не задан в config: бот находит по названию.
TITLE_WORD = {"silver": "silver tarif"}


def init() -> None:
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS subs_pending(uid INTEGER PRIMARY KEY, tier TEXT, at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS subs_log(id INTEGER PRIMARY KEY, uid INTEGER, tier TEXT, why TEXT, at TEXT)")
    migrate_gold()


def migrate_gold() -> None:
    """Один раз: Gold → Plus везде (канал «XP ( Gold Plan)» теперь Plus). Без сообщений клиентам."""
    if not core.flag_once("tier_gold_to_plus_v1"):
        return
    n = 0
    with core.db() as c:
        for tbl in ("clients", "store_tiers", "subs_pending", "shop_clients"):
            try:
                n += c.execute(f"UPDATE {tbl} SET tier='plus' WHERE tier='gold'").rowcount
            except Exception:  # noqa: BLE001 — таблицы может не быть
                pass
        try:
            c.execute("UPDATE subs_log SET tier='plus' WHERE tier='gold'")
        except Exception:  # noqa: BLE001
            pass
    saved = core.flag_json("sub_channels") or {}
    if "gold" in saved:  # найденный раньше по названию канал Gold — это Plus
        saved.setdefault("plus", saved.pop("gold"))
        core.flag_json("sub_channels", saved)
    logging.info("Подписка: Gold → Plus, строк: %s", n)


def channels() -> dict:
    """{'silver': chat_id, 'gold': chat_id} — из config.SUB_CHANNELS и найденных по названию."""
    out = {k: v for k, v in (getattr(config, "SUB_CHANNELS", {}) or {}).items() if v and k in RANK}
    for k, v in (core.flag_json("sub_channels") or {}).items():
        if k in RANK and v not in out.values():
            out.setdefault(k, v)
    return out


def _tier_of_chat(chat_id) -> str:
    for k, v in channels().items():
        if int(v) == int(chat_id):
            return k
    return ""


def _discover(chat) -> None:
    """Канал со словом «silver tarif» в названии — запомнить, если такого статуса ещё нет."""
    if not chat or chat.type not in ("channel", "supergroup", "group"):
        return
    title = (chat.title or "").lower()
    known = channels()
    for tier, word in TITLE_WORD.items():
        if tier not in known and word in title and chat.id not in known.values():
            saved = core.flag_json("sub_channels") or {}
            saved[tier] = chat.id
            core.flag_json("sub_channels", saved)
            logging.info("Подписка: канал %s «%s» → %s", chat.id, chat.title, tier)


def set_everywhere(uid: int, tier: str, why: str) -> bool:
    """Статус в XUPING Bonus (с сообщением клиенту при смене) и в карточке RADI ERP. False — клиента нет в боте."""
    cl = core.get_client(uid)
    if not cl or not cl.get("phone"):
        with core.db() as c:
            c.execute("INSERT OR REPLACE INTO subs_pending(uid, tier, at) VALUES(?, ?, ?)",
                      (uid, tier, core.now().strftime(core.FMT)))
        return False
    if core.tier_of(cl) != tier:
        core.set_client_tier(uid, tier)
        with core.db() as c:
            c.execute("INSERT INTO subs_log(uid, tier, why, at) VALUES(?, ?, ?, ?)", (uid, tier, why, core.now().strftime(core.FMT)))
    tail = re.sub(r"\D", "", str(cl.get("phone") or ""))[-9:]
    try:
        with core.db() as c:
            c.execute("UPDATE shop_clients SET tier=?, tier_at=?, tier_sync=1 WHERE bot_uid=? OR "
                      "(? <> '' AND (phone LIKE ? OR COALESCE(phone2, '') LIKE ?))",
                      (tier, core.now().strftime(core.FMT), uid, tail, "%" + tail, "%" + tail))
    except Exception:  # noqa: BLE001 — база без ERP
        pass
    return True


def apply_pending(uid: int) -> None:
    """После регистрации в XUPING Bonus — статус, полученный в канале раньше."""
    with core.db() as c:
        r = c.execute("SELECT tier FROM subs_pending WHERE uid=?", (uid,)).fetchone()
    if r and (core.get_client(uid) or {}).get("phone"):
        with core.db() as c:
            c.execute("DELETE FROM subs_pending WHERE uid=?", (uid,))
        set_everywhere(uid, r["tier"], "канал до регистрации")


async def _in_channel(bot, chat_id, uid) -> bool:
    try:
        m = await bot.get_chat_member(chat_id, uid)
    except TelegramError:
        return False
    # админы канала (руководитель, сотрудники, бот подписки) — не подписчики: статус им не даём
    return m.status == "member" or (m.status == "restricted" and getattr(m, "is_member", False))


async def recompute(bot, uid: int, why: str) -> str:
    """Статус по каналам, в которых человек сейчас: Silver → Plus → Bronza."""
    ch = channels()
    tier = "bronza"
    for t in ORDER:
        if t in ch and await _in_channel(bot, ch[t], uid):
            tier = t
            break
    set_everywhere(uid, tier, why)
    return tier


async def on_update(update: Update, context) -> None:
    """Бот клиентов, до всех остальных: вход / выход из каналов подписки. Ничего не блокирует."""
    try:
        chat = update.effective_chat
        _discover(chat)
        cm = update.chat_member
        if not cm or not chat or not _tier_of_chat(chat.id):
            return
        user = cm.new_chat_member.user
        if user.is_bot:
            return
        admin = ("administrator", "creator")
        if cm.new_chat_member.status in admin or cm.old_chat_member.status in admin:
            return  # админы канала — не подписчики
        was = cm.old_chat_member.status in ("member", "restricted")
        now = cm.new_chat_member.status in ("member", "restricted")
        if was == now:
            return
        tier = _tier_of_chat(chat.id)
        t = await recompute(context.bot, user.id, f"{'вошёл в' if now else 'вышел из'} {tier}")
        logging.info("Подписка: %s %s канал %s → статус %s", user.id, "вошёл в" if now else "вышел из", tier, t)
    except Exception:  # noqa: BLE001 — подписка не должна ломать бота
        logging.exception("Подписка: обработка канала")


async def sync_loop(bot) -> None:
    """Один раз по каждому каналу: кто уже в нём сидит — повысить статус (не понижаем).
    Telegram не отдаёт список подписчиков канала, поэтому проверяем всех клиентов XUPING Bonus по одному."""
    await asyncio.sleep(30)
    if core.flag_once("subs_admin_fix_v1"):
        await _undo_admins(bot)
    while True:
        try:
            done = core.flag_json("sub_synced") or {}
            for tier, chat_id in channels().items():
                if str(chat_id) in done:
                    continue
                with core.db() as c:
                    ids = [r[0] for r in c.execute("SELECT user_id FROM clients WHERE phone IS NOT NULL AND phone<>''")]
                up = 0
                for uid in ids:
                    if await _in_channel(bot, chat_id, uid):
                        cl = core.get_client(uid) or {}
                        if RANK[tier] > RANK.get(core.tier_of(cl), 0):
                            set_everywhere(uid, tier, f"уже в канале {tier}")
                            up += 1
                    await asyncio.sleep(0.07)  # не больше ~15 запросов в секунду
                done[str(chat_id)] = {"tier": tier, "checked": len(ids), "up": up, "at": core.now().strftime(core.FMT)}
                core.flag_json("sub_synced", done)
                logging.info("Подписка: подгонка канала %s (%s) — проверено %s, повышено %s", chat_id, tier, len(ids), up)
        except Exception:  # noqa: BLE001
            logging.exception("Подписка: подгонка")
        await asyncio.sleep(600)  # новый канал (например, найден позже) — подгоним в следующий круг


async def _undo_admins(bot) -> None:
    """Один раз: первая подгонка считала админов канала подписчиками — вернуть им статус без сообщения."""
    with core.db() as c:
        rows = c.execute("SELECT id, uid, tier, why FROM subs_log WHERE why LIKE 'уже в канале%'").fetchall()
    ch = channels()
    for r in rows:
        chat_id = ch.get(r["tier"])
        try:
            m = await bot.get_chat_member(chat_id, r["uid"]) if chat_id else None
        except TelegramError:
            m = None
        if not m or m.status not in ("administrator", "creator"):
            continue
        tier = "bronza"
        for t in ORDER:
            if t in ch and await _in_channel(bot, ch[t], r["uid"]):
                tier = t
                break
        cl = core.get_client(r["uid"]) or {}
        tail = re.sub(r"\D", "", str(cl.get("phone") or ""))[-9:]
        with core.db() as c:  # тихо, без сообщения клиенту
            c.execute("UPDATE clients SET tier=? WHERE user_id=?", (tier, r["uid"]))
            if cl.get("billz_id"):
                c.execute("UPDATE store_tiers SET tier=? WHERE billz_id=?", (tier, cl["billz_id"]))
            c.execute("INSERT INTO subs_log(uid, tier, why, at) VALUES(?, ?, ?, ?)",
                      (r["uid"], tier, "админ канала — возврат", core.now().strftime(core.FMT)))
            try:
                c.execute("UPDATE shop_clients SET tier=?, tier_at=?, tier_sync=1 WHERE bot_uid=? OR "
                          "(? <> '' AND (phone LIKE ? OR COALESCE(phone2, '') LIKE ?))",
                          (tier, core.now().strftime(core.FMT), r["uid"], tail, "%" + tail, "%" + tail))
            except Exception:  # noqa: BLE001
                pass
        logging.info("Подписка: %s — админ канала, статус возвращён: %s", r["uid"], tier)


def status_text() -> str:
    ch = channels()
    done = core.flag_json("sub_synced") or {}
    lines = ["💳 Подписка через каналы:"]
    for t in ("plus", "silver"):
        cid = ch.get(t)
        d = done.get(str(cid)) if cid else None
        lines.append(f"• {t.capitalize()}: " + (f"канал {cid}" if cid else "канал не найден — напишите в нём любой пост")
                     + (f" · подогнано {d['up']} из {d['checked']} ({d['at'][:16]})" if d else (" · подгонка ждёт" if cid else "")))
    with core.db() as c:
        n = c.execute("SELECT COUNT(*) FROM subs_pending").fetchone()[0]
        last = c.execute("SELECT uid, tier, why, at FROM subs_log ORDER BY id DESC LIMIT 5").fetchall()
    lines.append(f"• ждут регистрации в боте: {n}")
    if last:
        lines.append("Последние смены:")
        lines += [f"  {r['at'][5:16]} · {r['uid']} → {r['tier']} ({r['why']})" for r in last]
    return "\n".join(lines)
