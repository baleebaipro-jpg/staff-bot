"""Пересылка фото/видео с ценами из темы фотографа в группы Silver и Bronza.

Фотограф скидывает в тему альбом и подпись, например:
    silver 45.000 bronza 55.000
Бот ждёт, пока придёт весь альбом, находит цены и отправляет альбом
в группу Silver с ценой silver и в группу Bronza с ценой bronza.

Четыре раздела (настраиваются в кабинете → «📣 Пересылка»):
  priced  — пересылка с ценами (откуда, группы Silver / Bronza, задержка, шаблоны)
  copy    — пересылка без записи (простая копия из своей темы, свой список групп)
  sales   — касса и BILLZ (тема продаж, тема RADI ERP) — хранится в savdo / savdo_erp
  catalog — каталог в мини-приложении клиентов (ценовые альбомы)
Настройки панели лежат в flags: relay_cfg (разделы, группы, шаблоны), relay_seen (места, где бот уже видел сообщения).
Если настроек нет — работает как раньше, по config.py.
"""
import asyncio
import json
import logging
import random
import re
import urllib.error
import urllib.parse
import urllib.request

from telegram import InputMediaPhoto, InputMediaVideo, Update
from telegram.error import BadRequest, NetworkError, RetryAfter
from telegram.ext import ContextTypes

import config
import core
import showcase

SOURCE_CHAT_ID = getattr(config, "RELAY_SOURCE_CHAT_ID", None)
SOURCE_THREAD_ID = getattr(config, "RELAY_SOURCE_THREAD_ID", None)
TARGETS = getattr(config, "RELAY_TARGETS", {})
COPY_CHAT_ID = getattr(config, "RELAY_COPY_CHAT_ID", None)
COPY_THREAD_ID = getattr(config, "RELAY_COPY_THREAD_ID", None)
# Чаты, куда шла только простая переотправка (без фото с ценами)
COPY_ONLY_CHATS = getattr(config, "RELAY_COPY_ONLY_CHATS", [])

# Как может быть написано название в подписи
KEYWORDS = {
    "silver": ["silver", "силвер", "сильвер", "серебро", "kumush"],
    "bronza": ["bronza", "bronze", "bronz", "бронза", "бронз"],
}
WAIT_SECONDS = 3  # сколько ждать остальные фото альбома

_albums: dict = {}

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


# ================= Настройки из кабинета (панель «📣 Пересылка») =================

RELAY_CFG_FLAG = "relay_cfg"
SEEN_FLAG = "relay_seen"
SECTIONS = ("priced", "copy", "sales", "catalog")
SALE_DATE_MODES = ("confirm", "command")  # дата пробития: день подтверждения / день команды (по умолчанию — подтверждения)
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
        "extra": {str(k): [dict(d) for d in (v or []) if isinstance(d, dict) and d.get("chat_id")]
                  for k, v in (c.get("extra") or {}).items()},
        "source": dict(c["source"]) if isinstance(c.get("source"), dict) else None,
        "copy": dict(c["copy"]) if isinstance(c.get("copy"), dict) else {},
        "on": {str(k): bool(v) for k, v in (c.get("on") or {}).items() if k in SECTIONS},
        "sale_date": c.get("sale_date") if c.get("sale_date") in SALE_DATE_MODES else "confirm",
        "copy_routes": [dict(r) for r in (c.get("copy_routes") or []) if isinstance(r, dict) and r.get("id")],
        "cash": _cash_clean(c.get("cash")),
    }


CASH_PCT_DEFAULT = 30  # «Foyda» по умолчанию: 30% от цены


def _cash_clean(v) -> dict:
    """Канал «весь ассортимент с кэшбэк-баллами»: группа, тема, вкл/выкл, процент, шаблон."""
    v = v if isinstance(v, dict) else {}
    try:
        pct = int(v.get("pct", CASH_PCT_DEFAULT))
    except (TypeError, ValueError):
        pct = CASH_PCT_DEFAULT
    return {"on": bool(v.get("on")), "chat_id": v.get("chat_id"), "thread_id": v.get("thread_id"),
            "title": v.get("title") or "", "pct": min(max(pct, 0), 100), "footer": str(v.get("footer") or "")[:MAX_FOOTER]}


def cash_channel():
    """Канал с кэшбэком, если он включён и выбран; иначе None."""
    c = cfg()["cash"]
    return dict(c) if c["on"] and c.get("chat_id") else None


def _save(c: dict) -> None:
    core.flag_json(RELAY_CFG_FLAG, c)


def section_on(name: str) -> bool:
    return cfg()["on"].get(name, True)


def set_section_on(name: str, on: bool) -> None:
    if name not in SECTIONS:
        raise ValueError("Нет такого раздела.")
    c = cfg()
    c["on"][name] = bool(on)
    _save(c)


def sale_date_mode() -> str:
    return cfg()["sale_date"]


def set_sale_date_mode(mode: str) -> None:
    if mode not in SALE_DATE_MODES:
        raise ValueError("Выберите: день подтверждения или день команды.")
    c = cfg()
    c["sale_date"] = mode
    _save(c)


def _key(chat_id, thread_id) -> str:
    return f"{int(chat_id)}:{int(thread_id or 0)}"


def parse_place(chat_id, thread_id):
    """Поля из кабинета -> (chat, thread). Тема необязательна."""
    try:
        chat = int(str(chat_id or "").strip())
    except ValueError:
        raise ValueError("ID группы — число, например -1001234567890.")
    t = str(thread_id or "").strip()
    if not t or t == "0":
        return chat, None
    try:
        return chat, int(t)
    except ValueError:
        raise ValueError("Номер темы — число (или оставьте поле пустым).")


# ---------- проверка через Telegram: бот в группе и админ ----------

_bot_id_cache: dict = {}


def _tg_error_text(desc: str) -> str:
    low = (desc or "").lower()
    if "chat not found" in low:
        return "Группа с таким ID не найдена. Проверьте ID (у групп он начинается с -100)."
    if "not found" in low or "forbidden" in low or "kicked" in low or "left" in low:
        return "Бот не состоит в этой группе. Добавьте бота в группу и сделайте администратором."
    return "Telegram: " + (desc or "неизвестная ошибка")


def _tg(method: str, **params):
    if not getattr(config, "BOT_TOKEN", ""):
        raise ValueError("На сервере не задан токен бота.")
    data = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{config.BOT_TOKEN}/{method}", data=data)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            body = json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode() or "{}")
        except ValueError:
            body = {}
    except Exception:
        raise ValueError("Нет связи с Telegram, попробуйте ещё раз.")
    if not body.get("ok"):
        raise ValueError(_tg_error_text(body.get("description", "")))
    return body.get("result")


def _bot_id() -> int:
    if "id" not in _bot_id_cache:
        _bot_id_cache["id"] = (_tg("getMe") or {}).get("id")
    return _bot_id_cache["id"]


def check_place(chat: int, thread) -> str:
    """Проверяет группу (и тему): бот в ней и админ. Возвращает название группы или поднимает ValueError."""
    info = _tg("getChat", chat_id=chat) or {}
    title = info.get("title") or info.get("username") or f"ID {chat}"
    if thread and not info.get("is_forum"):
        raise ValueError("В этой группе не включены темы. Уберите номер темы или включите темы в настройках группы.")
    member = _tg("getChatMember", chat_id=chat, user_id=_bot_id()) or {}
    status = member.get("status")
    if status == "creator":
        return title
    if status != "administrator":
        raise ValueError("Бот в группе, но не администратор. Сделайте его администратором (право отправлять сообщения и медиа).")
    if member.get("can_post_messages") is False:
        raise ValueError("Бот админ, но ему запрещено отправлять сообщения. Включите это право.")
    return title


# ---------- места, где бот уже видел сообщения ----------

_seen_keys = None


def _seen_map() -> dict:
    try:
        return core.flag_json(SEEN_FLAG) or {}
    except Exception:
        return {}


def note_seen(msg) -> None:
    """Запоминает группу и тему, откуда пришло сообщение (для выбора в панели)."""
    global _seen_keys
    chat = getattr(msg, "chat", None)
    if chat is None or chat.type not in ("group", "supergroup"):
        return
    key = _key(chat.id, msg.message_thread_id)
    if _seen_keys is None:
        _seen_keys = set(_seen_map().keys())
    if key in _seen_keys:
        return
    _seen_keys.add(key)
    data = _seen_map()
    data[key] = {"chat_id": chat.id, "thread_id": msg.message_thread_id or None, "title": chat.title or ""}
    if len(data) > 300:  # храним последние 300 мест
        for k in list(data)[:len(data) - 300]:
            del data[k]
    core.flag_json(SEEN_FLAG, data)


def seen_list() -> list:
    out = []
    for key, e in _seen_map().items():
        out.append({"key": key, "chat_id": str(e.get("chat_id")), "thread_id": e.get("thread_id"),
                    "title": e.get("title") or f"ID {e.get('chat_id')}"})
    return sorted(out, key=lambda x: (x["title"], x["thread_id"] or 0))


def _place_label(chat, thread, title=None) -> str:
    if chat is None:
        return "не выбрано"
    if not title:
        title = (_seen_map().get(_key(chat, thread)) or {}).get("title") or ""
    text = title or f"ID {chat}"
    if thread:
        text += f" · тема {thread}"
    return f"{text} (ID {chat})" if title else text


# ---------- разделы: откуда и куда ----------

def source():
    """Откуда берём альбомы с ценами: (chat, thread, title)."""
    src = cfg()["source"]
    if src and src.get("chat_id"):
        return int(src["chat_id"]), (int(src["thread_id"]) if src.get("thread_id") else None), src.get("title")
    return SOURCE_CHAT_ID, SOURCE_THREAD_ID, None


def copy_source():
    """Откуда копируем без записи: (chat, thread, title)."""
    src = cfg()["copy"].get("source")
    if src and src.get("chat_id"):
        return int(src["chat_id"]), (int(src["thread_id"]) if src.get("thread_id") else None), src.get("title")
    return COPY_CHAT_ID, COPY_THREAD_ID, None


def chats_of(name: str) -> list:
    """Группы цели (Silver / Bronza): из config и добавленные в панели, без учёта выключения."""
    t = TARGETS.get(name) or {}
    out, seen = [], set()
    for d in (t.get("chats") or [t]):
        if not d.get("chat_id"):
            continue
        k = _key(d["chat_id"], d.get("thread_id"))
        if k in seen:
            continue
        seen.add(k)
        out.append({"chat_id": int(d["chat_id"]), "thread_id": d.get("thread_id") or None,
                    "title": d.get("title") or name})
    for d in cfg()["extra"].get(name, []):
        k = _key(d["chat_id"], d.get("thread_id"))
        if k in seen:
            continue
        seen.add(k)
        out.append({"chat_id": int(d["chat_id"]), "thread_id": d.get("thread_id") or None,
                    "title": d.get("title") or name})
    return out


def destinations(name: str) -> list:
    """Куда слать альбом с ценами: группы цели, кроме выключенных в панели."""
    off = set(cfg()["off"])
    return [c for c in chats_of(name) if str(c["chat_id"]) not in off]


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
    return section_on("priced") and bool(source()[0]) and any(chats_of(n) for n in TARGETS)


def catalog_on() -> bool:
    return section_on("catalog")


def sales_on() -> bool:
    """Касса и BILLZ: если выключено — сообщения из темы продаж не обрабатываются."""
    return section_on("sales")


# ---------- копии раздела «Пересылка без записи» (дубликаты со своими «откуда» и группами) ----------
# Каждая копия: {id, title, on, source: {chat_id, thread_id, title}, dests: [как у раздела 2]}.

def cash_set_place(chat_id, thread_id) -> str:
    chat, thread = parse_place(chat_id, thread_id)
    title = check_place(chat, thread)
    c = cfg()
    c["cash"] = dict(c["cash"], chat_id=chat, thread_id=thread, title=title)
    _save(c)
    return title


def cash_set_on(on: bool) -> None:
    c = cfg()
    if on and not c["cash"].get("chat_id"):
        raise ValueError("Сначала выберите канал.")
    c["cash"] = dict(c["cash"], on=bool(on))
    _save(c)


def cash_set_pct(pct) -> None:
    try:
        v = int(str(pct).strip())
    except (TypeError, ValueError):
        raise ValueError("Процент — целое число от 0 до 100.")
    if not 0 <= v <= 100:
        raise ValueError("Процент от 0 до 100.")
    c = cfg()
    c["cash"] = dict(c["cash"], pct=v)
    _save(c)


def cash_set_footer(text) -> None:
    text = (text or "").strip()
    if len(text) > MAX_FOOTER:
        raise ValueError(f"Шаблон не длиннее {MAX_FOOTER} знаков.")
    c = cfg()
    c["cash"] = dict(c["cash"], footer=text)
    _save(c)


def build_cash_caption(prices: dict, title: str, pct: int, footer: str = "") -> str:
    """Подпись для канала: цена Bronza (или Silver, если Bronza нет) и «+ Foyda» от процента."""
    base = prices.get("bronza") or prices.get("silver")
    if not base:
        return ""
    foyda = base * pct // 100
    price_line = f"{money(base)}✅ (+{money(foyda)} Foyda)"
    return "\n\n".join(p.strip() for p in [title, price_line, footer] if p and p.strip())[:1024]


def copy_routes() -> list:
    return [dict(r, dests=[dict(d) for d in (r.get("dests") or [])]) for r in cfg()["copy_routes"]]


def _save_routes(routes: list) -> None:
    c = cfg()
    c["copy_routes"] = routes
    _save(c)


def _route(routes: list, rid) -> dict:
    try:
        rid = int(rid)
    except (TypeError, ValueError):
        raise ValueError("Копия не найдена.")
    for r in routes:
        if r["id"] == rid:
            return r
    raise ValueError("Копия не найдена.")


def route_duplicate() -> tuple:
    """Копия раздела 2 со всеми его настройками: откуда и группы берём как есть, дальше меняете в панели."""
    routes = copy_routes()
    rid = max([r["id"] for r in routes] + [0]) + 1
    chat, thread, title = copy_source()
    n = len(routes) + 1
    routes.append({"id": rid, "title": f"Пересылка без записи · копия {n}", "on": True,
                   "source": {"chat_id": chat, "thread_id": thread, "title": title},
                   "dests": [dict(d) for d in copy_dests()]})
    _save_routes(routes)
    return rid, f"Копия {n} создана: настройки раздела 2 скопированы"


def route_set_on(rid, on: bool) -> None:
    routes = copy_routes()
    _route(routes, rid)["on"] = bool(on)
    _save_routes(routes)


def route_set_source(rid, chat_id, thread_id) -> str:
    chat, thread = parse_place(chat_id, thread_id)
    title = check_place(chat, thread)
    routes = copy_routes()
    _route(routes, rid)["source"] = {"chat_id": chat, "thread_id": thread, "title": title}
    _save_routes(routes)
    return title


def route_add_dest(rid, chat_id, thread_id, delay=0) -> str:
    chat, thread = parse_place(chat_id, thread_id)
    try:
        sec = int(delay or 0)
    except (TypeError, ValueError):
        raise ValueError("Задержка — число секунд.")
    if not 0 <= sec <= MAX_DELAY:
        raise ValueError(f"Задержка от 0 до {MAX_DELAY} секунд.")
    title = check_place(chat, thread)
    routes = copy_routes()
    r = _route(routes, rid)
    r["dests"] = [d for d in r["dests"] if not (d["chat_id"] == chat and d.get("thread_id") == thread)]
    r["dests"].append({"chat_id": chat, "thread_id": thread, "title": title, "delay": sec})
    _save_routes(routes)
    return title


def route_del_dest(rid, chat_id, thread_id) -> None:
    chat, thread = parse_place(chat_id, thread_id)
    routes = copy_routes()
    r = _route(routes, rid)
    r["dests"] = [d for d in r["dests"] if not (d["chat_id"] == chat and d.get("thread_id") == thread)]
    _save_routes(routes)


def route_delete(rid) -> None:
    routes = copy_routes()
    _route(routes, rid)
    _save_routes([r for r in routes if r["id"] != int(rid)])


def copy_matches(msg) -> list:
    """Разделы «без записи», которые принимают это сообщение: [(название, группы)] — раздел 2 и включённые копии."""
    out = []
    if copy_on() and _is_copy_source(msg):
        out.append(("", copy_dests()))
    for r in copy_routes():
        s = r.get("source") or {}
        if r.get("on") and s.get("chat_id") and int(s["chat_id"]) == msg.chat_id \
                and (not s.get("thread_id") or msg.message_thread_id == s["thread_id"]):
            out.append((r["title"], r["dests"]))
    return out


def _known_ids() -> dict:
    out = {}
    for name in TARGETS:
        for d in chats_of(name):
            out[str(d["chat_id"])] = (name, d)
    return out


def _legacy_copy_dests() -> list:
    """Как было до панели: группы цели (кроме выключенных) + COPY_ONLY_CHATS."""
    off = set(cfg()["off"])
    out, seen = [], set()
    for name in TARGETS:
        for d in chats_of(name):
            if str(d["chat_id"]) in off:
                continue
            k = _key(d["chat_id"], d["thread_id"])
            if k not in seen:
                seen.add(k)
                out.append({**d, "delay": delay_for(name)})
    for d in COPY_ONLY_CHATS:
        if not d.get("chat_id"):
            continue
        k = _key(d["chat_id"], d.get("thread_id"))
        if k not in seen:
            seen.add(k)
            out.append({"chat_id": int(d["chat_id"]), "thread_id": d.get("thread_id") or None,
                        "title": d.get("title") or "copy", "delay": int(d.get("delay_seconds", 0) or 0)})
    return out


def copy_dests() -> list:
    c = cfg()["copy"]
    if isinstance(c.get("dests"), list):
        return [dict(d) for d in c["dests"]]
    return _legacy_copy_dests()


def copy_on() -> bool:
    return section_on("copy")


def _save_copy_dests(dests: list) -> None:
    c = cfg()
    c["copy"]["dests"] = dests
    _save(c)


# ---------- сохранение из панели (с проверкой через Telegram) ----------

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


def set_source(section: str, chat_id, thread_id) -> str:
    chat, thread = parse_place(chat_id, thread_id)
    title = check_place(chat, thread)
    if section == "sales":
        from savdo import set_topic as set_sales_topic
        set_sales_topic(chat, thread)
    elif section == "erp":
        from savdo_erp import set_topic as set_erp_topic
        set_erp_topic(chat, thread)
    elif section in ("priced", "copy"):
        c = cfg()
        place = {"chat_id": chat, "thread_id": thread, "title": title}
        if section == "priced":
            c["source"] = place
        else:
            c["copy"]["source"] = place
        _save(c)
    else:
        raise ValueError("Нет такого раздела.")
    return title


def add_extra(name: str, chat_id, thread_id) -> str:
    if name not in TARGETS:
        raise ValueError("Не та группа (Silver или Bronza).")
    chat, thread = parse_place(chat_id, thread_id)
    if any(d["chat_id"] == chat and d["thread_id"] == thread for d in chats_of(name)):
        raise ValueError("Эта группа уже в списке.")
    title = check_place(chat, thread)
    c = cfg()
    c["extra"].setdefault(name, []).append({"chat_id": chat, "thread_id": thread, "title": title})
    _save(c)
    return title


def del_extra(name: str, chat_id, thread_id) -> None:
    chat, thread = parse_place(chat_id, thread_id)
    c = cfg()
    lst = c["extra"].get(name, [])
    c["extra"][name] = [d for d in lst if not (int(d["chat_id"]) == chat and (d.get("thread_id") or None) == thread)]
    _save(c)


def copy_add(chat_id, thread_id, delay=0) -> str:
    chat, thread = parse_place(chat_id, thread_id)
    try:
        sec = int(delay or 0)
    except (TypeError, ValueError):
        raise ValueError("Задержка — число секунд.")
    if not 0 <= sec <= MAX_DELAY:
        raise ValueError(f"Задержка от 0 до {MAX_DELAY} секунд.")
    title = check_place(chat, thread)
    dests = [d for d in copy_dests() if not (d["chat_id"] == chat and d.get("thread_id") == thread)]
    dests.append({"chat_id": chat, "thread_id": thread, "title": title, "delay": sec})
    _save_copy_dests(dests)
    return title


def copy_del(chat_id, thread_id) -> None:
    chat, thread = parse_place(chat_id, thread_id)
    _save_copy_dests([d for d in copy_dests() if not (d["chat_id"] == chat and d.get("thread_id") == thread)])


def seen_do(key: str, do: str) -> str:
    e = _seen_map().get(key)
    if not e:
        raise ValueError("Место не найдено — обновите список.")
    chat, thread = int(e["chat_id"]), e.get("thread_id") or None
    if do in ("src_priced", "src_copy", "src_sales", "src_erp"):
        return set_source(do[4:], chat, thread)
    if do == "to_copy":
        return copy_add(chat, thread, 0)
    if do == "to_silver":
        return add_extra("silver", chat, thread)
    if do == "to_bronza":
        return add_extra("bronza", chat, thread)
    raise ValueError("Не понятно, что сделать с местом.")


# ---------- состояние для панели ----------

def panel_state() -> dict:
    c = cfg()
    try:
        from savdo import topic as sales_topic
        st = sales_topic() or {}
    except Exception:
        st = {}
    try:
        from savdo_erp import topic as erp_topic
        et = erp_topic() or {}
    except Exception:
        et = {}
    sc, sth, stitle = source()
    cc, cth, ctitle = copy_source()
    targets = []
    for name, t in TARGETS.items():
        default_footer = t.get("footer", "") or ""
        extra_keys = {_key(d["chat_id"], d.get("thread_id")) for d in c["extra"].get(name, [])}
        chats = []
        for d in chats_of(name):
            cid = str(d["chat_id"])
            override = c["footer"].get(cid)
            chats.append({
                "chat_id": cid,
                "thread_id": d.get("thread_id"),
                "label": _place_label(d["chat_id"], d.get("thread_id"), d.get("title")),
                "on": cid not in c["off"],
                "extra": _key(d["chat_id"], d.get("thread_id")) in extra_keys,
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
    copies = [{"chat_id": str(d["chat_id"]), "thread_id": d.get("thread_id"), "delay": int(d.get("delay") or 0),
               "label": _place_label(d["chat_id"], d.get("thread_id"), d.get("title"))} for d in copy_dests()]
    routes = []
    for r in copy_routes():
        s = r.get("source") or {}
        routes.append({
            "id": r["id"], "title": r["title"], "on": bool(r.get("on")),
            "source": _place_label(s.get("chat_id"), s.get("thread_id"), s.get("title")) if s.get("chat_id") else "не выбрано",
            "source_chat": str(s.get("chat_id") or ""), "source_thread": s.get("thread_id") or "",
            "dests": [{"chat_id": str(d["chat_id"]), "thread_id": d.get("thread_id"), "delay": int(d.get("delay") or 0),
                       "label": _place_label(d["chat_id"], d.get("thread_id"), d.get("title"))} for d in r["dests"]],
        })
    sales_chat = st.get("chat")
    erp_chat = et.get("chat")
    return {
        "enabled": enabled(),
        "sections": {
            "priced": {"on": section_on("priced"), "source": _place_label(sc, sth, stitle)},
            "copy": {"on": copy_on(), "source": _place_label(cc, cth, ctitle)},
            "sales": {"on": sales_on(), "date_mode": sale_date_mode(),
                      "source": _place_label(sales_chat, st.get("thread")) if sales_chat else "не выбрано",
                      "erp": _place_label(erp_chat, et.get("thread")) if erp_chat else "не выбрано"},
            "catalog": {"on": catalog_on()},
        },
        "targets": targets,
        "copy_dests": copies,
        "copy_routes": routes,
        "cash": dict(cfg()["cash"], label=_place_label(cfg()["cash"].get("chat_id"), cfg()["cash"].get("thread_id"),
                                                      cfg()["cash"].get("title")) if cfg()["cash"].get("chat_id") else "не выбран"),
        "seen": seen_list(),
    }


# ================= Приём альбомов фотографа =================

def _is_source(update: Update) -> bool:
    msg = update.effective_message
    chat, thread, _ = source()
    if not msg or not chat or msg.chat_id != chat:
        return False
    if thread and msg.message_thread_id != thread:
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
    if catalog_on():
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
        if not section_on("priced"):
            break
        delay = delay_for(name)
        for dest in destinations(name):
            label = dest.get("title") or name
            caption = build_caption(name, prices, title, footer_for(dest))
            on_sent = _catalog_link_saver(item_ids.get(name) or [])
            if delay:
                _later(delay, _deliver_album(dest, label, items, caption, context, on_sent))
                scheduled.append(label)
            elif await _deliver_album(dest, label, items, caption, context, on_sent):
                sent.append(label)
    cash = cash_channel() if section_on("priced") else None
    if cash:  # канал с кэшбэком: весь ассортимент с ценой и Foyda
        caption = build_cash_caption(prices, title, cash["pct"], cash.get("footer") or "")
        if caption:
            dest = {"chat_id": cash["chat_id"], "thread_id": cash.get("thread_id")}
            label = cash.get("title") or "канал с кэшбэком"
            if await _deliver_album(dest, label, items, caption, context):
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


# ================= Простая переотправка (без записи) =================

_copy_albums: dict = {}


def _is_copy_source(msg) -> bool:
    chat, thread, _ = copy_source()
    return bool(chat) and msg.chat_id == chat and (not thread or msg.message_thread_id == thread)


async def on_group_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Все сообщения из групп: либо простая копия, либо фото с ценами."""
    msg = update.effective_message
    if not msg:
        return
    try:
        note_seen(msg)
    except Exception:
        logging.exception("Не удалось запомнить место сообщения")
    if _is_copy_source(msg) or any(r.get("on") for r in copy_routes() if _route_hits(r, msg)):
        await _collect_copy(msg, context)
    elif msg.photo or msg.video:
        await collect(update, context)


def _route_hits(r: dict, msg) -> bool:
    s = r.get("source") or {}
    return bool(s.get("chat_id")) and int(s["chat_id"]) == msg.chat_id and (not s.get("thread_id") or msg.message_thread_id == s["thread_id"])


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
    seen, dests = set(), []
    for _, group in copy_matches(first):
        for d in group:
            k = (str(d["chat_id"]), d.get("thread_id"))
            if k not in seen:
                seen.add(k)
                dests.append(d)
    ok = False
    for dest in dests:
        label = dest.get("title") or "copy"
        delay = int(dest.get("delay") or 0)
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
