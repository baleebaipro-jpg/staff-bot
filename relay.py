"""Пересылка фото/видео с ценами из темы фотографа в группы Silver и Bronza.

Фотограф скидывает в тему альбом и подпись, например:
    silver 45.000 bronza 55.000
Бот ждёт, пока придёт весь альбом, находит цены и отправляет альбом
в группу Silver с ценой silver и в группу Bronza с ценой bronza.
"""
import asyncio
import logging
import random
import re

from telegram import InputMediaPhoto, InputMediaVideo, Update
from telegram.error import BadRequest, NetworkError, RetryAfter
from telegram.ext import ContextTypes

import config
import core
import showcase

SOURCE_CHAT_ID = getattr(config, "RELAY_SOURCE_CHAT_ID", None)
SOURCE_THREAD_ID = getattr(config, "RELAY_SOURCE_THREAD_ID", None)
TARGETS = getattr(config, "RELAY_TARGETS", {})

# Как может быть написано название в подписи
KEYWORDS = {
    "silver": ["silver", "силвер", "сильвер", "серебро", "kumush"],
    "bronza": ["bronza", "bronze", "bronz", "бронза", "бронз"],
}
WAIT_SECONDS = 3  # сколько ждать остальные фото альбома

_albums: dict = {}


# ================= Настройки из кабинета (панель «📣 Пересылка») =================
# Хранятся в базе (flag "relay_cfg"): выключенные группы, задержка по Silver/Bronza,
# свой шаблон (подпись внизу) по каждой группе. Пусто — работает как в RELAY_TARGETS.
RELAY_CFG_FLAG = "relay_cfg"
MAX_FOOTER = 500
MAX_DELAY = 3600


def cfg() -> dict:
    try:
        c = core.flag_json(RELAY_CFG_FLAG) or {}
    except Exception:
        c = {}
    if not isinstance(c, dict):
        c = {}
    return {
        "off": [str(x) for x in c.get("off", []) if x is not None],
        "delay": {str(k): v for k, v in (c.get("delay") or {}).items()},
        "footer": {str(k): v for k, v in (c.get("footer") or {}).items()},
    }


def _save(c: dict) -> None:
    core.flag_json(RELAY_CFG_FLAG, c)


def _all_dests(target: dict) -> list:
    """Все чаты цели, включая выключенные."""
    chats = target.get("chats") or [target]
    return [c for c in chats if c.get("chat_id")]


def destinations(target: dict) -> list:
    """Куда слать: чаты цели, кроме выключенных в панели."""
    off = set(cfg()["off"])
    return [c for c in _all_dests(target) if str(c["chat_id"]) not in off]


def delay_for(name: str) -> int:
    """Задержка цели (Silver / Bronza) в секундах: из панели или из config."""
    v = cfg()["delay"].get(name)
    if v is None:
        return int((TARGETS.get(name) or {}).get("delay_seconds", 0) or 0)
    return int(v)


def footer_for(dest: dict):
    """Свой шаблон группы из панели или None (тогда берётся шаблон цели)."""
    text = cfg()["footer"].get(str(dest.get("chat_id")))
    return text.strip() if text and text.strip() else None


def enabled() -> bool:
    return bool(SOURCE_CHAT_ID) and any(_all_dests(t) for t in TARGETS.values())


def _known_ids() -> dict:
    out = {}
    for name, t in TARGETS.items():
        for d in _all_dests(t):
            out[str(d["chat_id"])] = (name, d)
    return out


def panel_state() -> dict:
    c = cfg()
    targets = []
    for name, t in TARGETS.items():
        default_footer = t.get("footer", "") or ""
        chats = []
        for d in _all_dests(t):
            cid = str(d["chat_id"])
            override = c["footer"].get(cid)
            chats.append({
                "chat_id": cid,
                "title": d.get("title") or name,
                "on": cid not in c["off"],
                "footer": override if override and override.strip() else default_footer,
                "custom": bool(override and override.strip()),
                "default_footer": default_footer,
            })
        targets.append({
            "name": name,
            "delay": delay_for(name),
            "default_delay": int(t.get("delay_seconds", 0) or 0),
            "chats": chats,
        })
    return {"targets": targets, "enabled": enabled()}


def set_chat(chat_id, on: bool) -> None:
    cid = str(chat_id)
    if cid not in _known_ids():
        raise ValueError("Такой группы нет в настройках.")
    c = cfg()
    off = set(c["off"])
    if on:
        off.discard(cid)
    else:
        off.add(cid)
    c["off"] = sorted(off)
    _save(c)


def set_delay(name: str, seconds) -> None:
    if name not in TARGETS:
        raise ValueError("Не та группа (Silver или Bronza).")
    try:
        sec = int(seconds)
    except (TypeError, ValueError):
        raise ValueError("Задержка — число секунд.")
    if not 0 <= sec <= MAX_DELAY:
        raise ValueError(f"Задержка от 0 до {MAX_DELAY} секунд.")
    c = cfg()
    c["delay"][name] = sec
    _save(c)


def set_footer(chat_id, text: str) -> None:
    cid = str(chat_id)
    if cid not in _known_ids():
        raise ValueError("Такой группы нет в настройках.")
    text = (text or "").strip()
    if len(text) > MAX_FOOTER:
        raise ValueError(f"Шаблон не длиннее {MAX_FOOTER} знаков.")
    c = cfg()
    if text:
        c["footer"][cid] = text
    else:
        c["footer"].pop(cid, None)  # пусто — снова шаблон по умолчанию
    _save(c)


CURRENCY = getattr(config, "RELAY_CURRENCY", "so'm")
_PRICE_RE = {
    target: re.compile(
        rf"(?:{'|'.join(re.escape(w) for w in words)})\w*[\s:=\-–—]*(\d[\d\s.,']*\d|\d)"
        r"(?:\s*(?:so'?m|сум|sum|uzs))?",
        re.IGNORECASE,
    )
    for target, words in KEYWORDS.items()
}


def parse_caption(text: str):
    """'Probalik yangi Toplam\nsilver 45.000 bronza 55.000'
    -> ({'silver': 45000, 'bronza': 55000}, 'Probalik yangi Toplam')"""
    prices = {}
    rest = text
    for target, rx in _PRICE_RE.items():
        m = rx.search(text)
        if m:
            digits = re.sub(r"\D", "", m.group(1))
            if digits:
                prices[target] = int(digits)
            rest = rest.replace(m.group(0), " ")
    # всё, что осталось кроме цен, — заголовок
    lines = [re.sub(r"\s+", " ", ln).strip(" ,;:-–—|/") for ln in rest.splitlines()]
    title = "\n".join(ln for ln in lines if ln)
    return prices, title


def parse_prices(text: str) -> dict:
    return parse_caption(text)[0]


def money(n: int) -> str:
    return f"{n:,}".replace(",", ".") + f" {CURRENCY}"


def build_caption(target: str, prices: dict, title: str, footer=None) -> str:
    s, b = prices.get("silver"), prices.get("bronza")
    if target == "silver":
        if b and b > s:
            price_line = f"{money(b)}❌ {money(s)}✅ ({money(b - s)} foyda)"
        else:
            price_line = f"{money(s)}✅"
    else:
        price_line = f"{money(b)}✅"
    if footer is None:  # свой шаблон группы (из панели) или шаблон цели
        footer = (TARGETS.get(target) or {}).get("footer", "")
    parts = [title, price_line, footer]
    return "\n\n".join(p.strip() for p in parts if p and p.strip())[:1024]


def _is_source(update: Update) -> bool:
    msg = update.effective_message
    if not msg or msg.chat_id != SOURCE_CHAT_ID:
        return False
    if SOURCE_THREAD_ID and msg.message_thread_id != SOURCE_THREAD_ID:
        return False
    return True


async def collect(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Принимает каждое фото/видео из темы фотографа."""
    if not enabled() or not _is_source(update):
        return
    msg = update.effective_message
    if msg.photo:
        item = ("photo", msg.photo[-1].file_id)
    elif msg.video:
        item = ("video", msg.video.file_id)
    else:
        return
    key = msg.media_group_id or f"single-{msg.message_id}"
    album = _albums.setdefault(key, {"items": [], "captions": [], "first": msg, "task": None})
    album["items"].append((msg.message_id, item))
    if msg.caption:
        album["captions"].append(msg.caption)
    if album["task"]:
        album["task"].cancel()
    album["task"] = asyncio.create_task(_flush_later(key, context))


async def _flush_later(key, context):
    try:
        await asyncio.sleep(WAIT_SECONDS)
    except asyncio.CancelledError:
        return
    album = _albums.pop(key, None)
    if album:
        await _send(album, context)


def _media(items, caption):
    out = []
    for i, (kind, file_id) in enumerate(items):
        cap = caption if i == 0 else None
        out.append(InputMediaPhoto(file_id, caption=cap) if kind == "photo" else InputMediaVideo(file_id, caption=cap))
    return out


async def _send_with_retry(coro_factory):
    for attempt in range(5):
        try:
            return await coro_factory()
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except BadRequest:
            raise
        except NetworkError as e:
            logging.warning("Сбой сети при пересылке (%s), пробую ещё раз...", e)
            await asyncio.sleep(2 + attempt * 2)
    raise RuntimeError("не удалось отправить после 5 попыток")


_background: set = set()


def _later(delay: float, coro) -> None:
    """Запустить отправку через delay секунд, не задерживая остальное."""
    async def run():
        await asyncio.sleep(delay)
        await coro
    task = asyncio.create_task(run())
    _background.add(task)
    task.add_done_callback(_background.discard)


async def _deliver_album(dest, label, items, caption, context, on_sent=None) -> bool:
    try:
        first = None
        for start in range(0, len(items), 10):  # в альбоме Telegram максимум 10
            chunk = items[start:start + 10]
            media = _media(chunk, caption if start == 0 else None)
            res = await _send_with_retry(lambda m=media: context.bot.send_media_group(
                dest["chat_id"], m, message_thread_id=dest.get("thread_id")))
            if first is None and res:
                first = res[0]
        logging.info("Альбом (%s шт.) отправлен в %s", len(items), label)
        if on_sent and first is not None:
            try:
                await on_sent(first)
            except Exception:
                logging.exception("Не удалось сохранить ссылку на пост (%s)", label)
        return True
    except Exception as e:
        logging.error("Не удалось переслать в %s: %s", label, e)
        return False


def _catalog_link_saver(ids):
    """После отправки альбома в группу — ссылка на его первое сообщение для карточек КАТАЛОГА."""
    async def save(msg):
        showcase.set_link(ids, getattr(msg, "link", None))
    return save


async def _send(album, context):
    prices, title = parse_caption("\n".join(album["captions"]))
    if not prices:
        return  # подписи с ценами нет — это не товар, пропускаем
    items = [it for _, it in sorted(album["items"])]
    # КАТАЛОГ: фото с ценами — в витрину мини-приложения (Silver и Bronza отдельно).
    # Сохраняем до отправки, чтобы после отправки дописать ссылку на пост.
    all_captions = "\n".join(album["captions"])
    is_test = showcase.is_test_caption(all_captions)
    item_ids = {}
    for name, price in prices.items():
        try:
            item_ids[name] = await showcase.save_album(
                context.bot, name, price, all_captions, items,
                has_other=(name == "bronza" and "silver" in prices), test=is_test)
        except Exception:
            logging.exception("Каталог: не удалось сохранить альбом (%s)", name)
            item_ids[name] = []
    if is_test:  # слово Test в подписи: тестовый альбом только в каталог руководителю, в группы не шлём
        logging.info("Тестовый альбом (слово Test): только в каталоге, в группы не отправлен")
        try:
            await album["first"].set_reaction("❤")  # тестовые отмечаем ❤, обычные — 👍 (без лишнего символа U+FE0F)
        except Exception:
            logging.exception("Тестовый альбом: не удалось поставить реакцию")
        return
    sent, scheduled = [], []
    for name in prices:
        target = TARGETS.get(name) or {}
        delay = delay_for(name)
        for dest in destinations(target):
            label = dest.get("title") or name
            caption = build_caption(name, prices, title, footer_for(dest))
            on_sent = _catalog_link_saver(item_ids.get(name) or [])
            if delay:
                _later(delay, _deliver_album(dest, label, items, caption, context, on_sent))
                scheduled.append(label)
            elif await _deliver_album(dest, label, items, caption, context, on_sent):
                sent.append(label)
    if sent or scheduled:
        if scheduled:
            logging.info("Запланировано позже: %s", ", ".join(scheduled))
        try:
            core.log_relay_post(len(items))
        except Exception:
            logging.exception("Не удалось записать альбом в счётчик")
        _last_source["thread_id"] = album["first"].message_thread_id
        await _praise(album["first"])
        try:
            await album["first"].set_reaction("👍")
        except Exception:
            pass


# ================= Простая переотправка из отдельной темы =================
# Всё из этой темы копируется в группы без изменений.
# Копия не показывает «Переслано от …» — источник скрыт.

COPY_CHAT_ID = getattr(config, "RELAY_COPY_CHAT_ID", None)
COPY_THREAD_ID = getattr(config, "RELAY_COPY_THREAD_ID", None)
# Чаты, куда идёт ТОЛЬКО простая переотправка (без фото с ценами)
COPY_ONLY_CHATS = getattr(config, "RELAY_COPY_ONLY_CHATS", [])

_copy_albums: dict = {}


def _is_copy_source(msg) -> bool:
    return bool(COPY_CHAT_ID) and msg.chat_id == COPY_CHAT_ID and (
        not COPY_THREAD_ID or msg.message_thread_id == COPY_THREAD_ID
    )


async def on_group_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Все сообщения из групп: либо простая копия, либо фото с ценами."""
    msg = update.effective_message
    if not msg:
        return
    if _is_copy_source(msg):
        await _collect_copy(msg, context)
    elif msg.photo or msg.video:
        await collect(update, context)


async def _collect_copy(msg, context):
    if not msg.media_group_id:
        await _copy([msg.message_id], msg, context)
        return
    album = _copy_albums.setdefault(msg.media_group_id, {"ids": [], "first": msg, "task": None})
    album["ids"].append(msg.message_id)
    if album["task"]:
        album["task"].cancel()
    album["task"] = asyncio.create_task(_copy_later(msg.media_group_id, context))


async def _copy_later(key, context):
    try:
        await asyncio.sleep(WAIT_SECONDS)
    except asyncio.CancelledError:
        return
    album = _copy_albums.pop(key, None)
    if album:
        await _copy(sorted(album["ids"]), album["first"], context)


async def _deliver_copy(dest, label, ids, first, context) -> bool:
    try:
        await _send_with_retry(lambda: context.bot.copy_messages(
            dest["chat_id"], first.chat_id, ids, message_thread_id=dest.get("thread_id")))
        logging.info("Скопировано %s сообщ. в %s", len(ids), label)
        return True
    except Exception as e:
        logging.error("Не удалось скопировать в %s: %s", label, e)
        return False


async def _copy(ids, first, context):
    all_dests = [(delay_for(name), name, d) for name, t in TARGETS.items() for d in destinations(t)]
    all_dests += [(d.get("delay_seconds", 0), "copy", d) for d in COPY_ONLY_CHATS if d.get("chat_id")]
    ok = False
    for delay, name, dest in all_dests:
        label = dest.get("title") or name
        if delay:
            _later(delay, _deliver_copy(dest, label, ids, first, context))
            ok = True
        elif await _deliver_copy(dest, label, ids, first, context):
            ok = True
    if ok:
        try:
            await first.set_reaction("👍")
        except Exception:
            pass


# ================= Подколка фотографа, если альбомов мало =================

TEASE = getattr(config, "RELAY_TEASE", None)
_last_source = {"thread_id": None}


async def daily_check(bot) -> None:
    """Вызывается ботом каждые ~10 секунд. Один раз в день в TEASE['time']
    проверяет, сколько альбомов с ценами разослано, и подкалывает фотографа."""
    if not TEASE or not SOURCE_CHAT_ID:
        return
    t = core.now()
    if t.weekday() not in TEASE.get("days", range(7)):
        return
    if t < core.at(t, TEASE.get("time", "18:00")):
        return
    count = core.relay_posts_today()
    if count >= TEASE.get("min_albums", 3):
        return
    if not core.flag_once(f"tease:{t:%Y-%m-%d}"):
        return  # сегодня уже подкалывали
    thread = TEASE.get("thread_id") or SOURCE_THREAD_ID or _last_source["thread_id"]
    text = TEASE["text"].format(count=count, min=TEASE.get("min_albums", 3))
    try:
        await bot.send_message(TEASE.get("chat_id") or SOURCE_CHAT_ID, text, message_thread_id=thread)
        logging.info("Подколка отправлена (альбомов сегодня: %s)", count)
    except Exception as e:
        logging.error("Не удалось отправить подколку: %s", e)


# ================= Похвала после каждого альбома =================

PRAISE = getattr(config, "RELAY_PRAISE", None)
_praise_last = {"text": None}


async def _praise(first) -> None:
    """Ответить на альбом, отметив отправителя."""
    if not PRAISE:
        return
    user = first.from_user
    mention = user.mention_html() if user and not user.is_bot else ""
    if isinstance(PRAISE, (list, tuple)):  # случайная похвала, подряд не повторяется
        options = [p for p in PRAISE if p != _praise_last["text"]] or list(PRAISE)
        tpl = random.choice(options)
        _praise_last["text"] = tpl
    else:
        tpl = PRAISE
    text = tpl.format(mention=mention).strip()
    try:
        await _send_with_retry(lambda: first.reply_html(text))
    except Exception as e:
        logging.warning("Не удалось отправить похвалу: %s", e)
