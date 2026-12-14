"""«👤 Мой менеджер» — персональный менеджер клиента (тарифы Silver и Gold).

Руководитель назначает менеджера в карточке клиента в кабинете (рядом со статусом). Назначение хранится и по
клиенту бота, и по клиенту BILLZ — не потеряется, если клиент ещё не в боте или войдёт заново.
Клиент видит раздел в боте; на Bronza — «доступно с тарифа Silver».
"""
import html
import re

import config
import core

TIERS_ALLOWED = getattr(config, "MANAGER_TIERS", ("silver", "gold"))


def init() -> None:
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS client_managers(key TEXT PRIMARY KEY, uid INTEGER, set_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS manager_links(uid INTEGER PRIMARY KEY, link TEXT, set_at TEXT)")


def _keys(bot_id=None, store_id=None) -> list:
    """Все ключи клиента: b:<ID в боте>, s:<ID в BILLZ> (связанные друг с другом)."""
    keys = []
    with core.db() as c:
        if bot_id:
            keys.append(f"b:{int(bot_id)}")
            r = c.execute("SELECT billz_id FROM clients WHERE user_id=?", (int(bot_id),)).fetchone()
            if r and r["billz_id"]:
                store_id = store_id or r["billz_id"]
        if store_id:
            keys.append(f"s:{store_id}")
            if not bot_id:
                r = c.execute("SELECT user_id FROM clients WHERE billz_id=?", (str(store_id),)).fetchone()
                if r:
                    keys.insert(0, f"b:{r['user_id']}")
    return keys


def get(bot_id=None, store_id=None):
    keys = _keys(bot_id, store_id)
    if not keys:
        return None
    with core.db() as c:
        for k in keys:
            r = c.execute("SELECT uid FROM client_managers WHERE key=?", (k,)).fetchone()
            if r and r["uid"] and core.employee(r["uid"]):
                return r["uid"]
    return None


def assign(bot_id=None, store_id=None, uid=0):
    uid = int(uid or 0)
    if uid and not core.employee(uid):
        return False, "Такого сотрудника нет"
    keys = _keys(bot_id, store_id)
    if not keys:
        return False, "Клиент не найден"
    old = get(bot_id, store_id)
    t = core.now().strftime(core.FMT)
    with core.db() as c:
        bot = next((int(k[2:]) for k in keys if k.startswith("b:")), None)
        if uid and uid != old and bot:  # клиенту в бот — кто его личный менеджер (только Silver / Gold)
            cl = core.get_client(bot) or {}
            if core.tier_of(cl) in TIERS_ALLOWED:
                import i18n
                core.notify(c, bot, i18n.t(cl.get("lang"), "manager_assigned", name=core.name(uid)))
        for k in keys:
            if uid:
                c.execute("INSERT OR REPLACE INTO client_managers(key, uid, set_at) VALUES(?, ?, ?)", (k, uid, t))
            else:
                c.execute("DELETE FROM client_managers WHERE key=?", (k,))
    return True, (f"👤 Менеджер: {core.name(uid)}" if uid else "Менеджер снят")


def team() -> list:
    return [{"id": u, "name": e["name"]} for u, e in config.EMPLOYEES.items()]


def normalize_link(raw: str):
    """@nick / nick / t.me/nick / https://t.me/… → (url, подпись) или (None, ошибка). Пусто → ("", "")."""
    v = str(raw or "").strip()
    if not v:
        return "", ""
    if re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,31}", v):
        nick = v.lstrip("@")
        return f"https://t.me/{nick}", "@" + nick
    m = re.fullmatch(r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/(.+)", v, re.I)
    if m and re.fullmatch(r"[A-Za-z0-9_+/=?&.-]{2,200}", m.group(1)):
        path = m.group(1)
        label = "@" + path if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", path) else "t.me/" + path
        return f"https://t.me/{path}", label
    return None, "Вставьте @ник или ссылку t.me/… (ссылка Telegram)"


def get_link(uid: int) -> str:
    with core.db() as c:
        r = c.execute("SELECT link FROM manager_links WHERE uid=?", (int(uid),)).fetchone()
    return r["link"] if r and r["link"] else ""


def all_links() -> dict:
    with core.db() as c:
        return {r["uid"]: r["link"] for r in c.execute("SELECT uid, link FROM manager_links WHERE link != ''")}


def set_link(uid: int, raw: str):
    """Руководитель вставляет ссылку менеджера для клиентов (кабинет → карточка сотрудника)."""
    uid = int(uid or 0)
    if not core.employee(uid):
        return False, "Такого сотрудника нет"
    url, label = normalize_link(raw)
    if url is None:
        return False, label
    with core.db() as c:
        c.execute("INSERT OR REPLACE INTO manager_links(uid, link, set_at) VALUES(?, ?, ?)",
                  (uid, url, core.now().strftime(core.FMT)))
    return True, (f"🔗 Ссылка сохранена: {label}" if url else "Ссылка убрана")


def contact(uid: int) -> dict:
    """Как написать менеджеру: @username рабочего аккаунта (подключён к контролю переписок) или ссылка по ID."""
    username = ""
    with core.db() as c:
        try:
            r = c.execute("SELECT username FROM biz_connections WHERE user_id=? AND username != '' "
                          "ORDER BY enabled DESC, updated_at DESC LIMIT 1", (uid,)).fetchone()
            username = r["username"] if r else ""
        except Exception:  # noqa: BLE001 — таблицы контроля может не быть
            pass
    username = username or (config.EMPLOYEES.get(uid, {}).get("username") or "").lstrip("@")
    link = get_link(uid)  # ссылка, вставленная руководителем в карточке сотрудника, — главнее
    if link:
        m = re.fullmatch(r"https://t\.me/([A-Za-z][A-Za-z0-9_]{3,31})", link)
        username = m.group(1) if m else ""
    return {"name": core.name(uid), "username": username, "id": uid,
            "url": link or (f"https://t.me/{username}" if username else "")}


def client_text(client_uid: int, lang: str):
    """(текст, url кнопки или '') для раздела «Мой менеджер» в клиентском боте."""
    import i18n
    cl = core.get_client(client_uid) or {}
    tier = core.tier_of(cl)
    if tier not in TIERS_ALLOWED:
        return i18n.t(lang, "manager_locked", tier=core.tier_title(tier)), ""
    mid = get(client_uid)
    if not mid:
        return i18n.t(lang, "manager_none"), ""
    m = contact(mid)
    name = html.escape(m["name"])
    if m["username"]:
        who = f"{name} (@{html.escape(m['username'])})"
    elif m["url"]:
        who = f'<a href="{html.escape(m["url"])}">{name}</a>'
    else:
        who = f'<a href="tg://user?id={mid}">{name}</a>'
    return i18n.t(lang, "manager_info", name=who, tier=core.tier_title(tier)), m["url"]


def client_contact(uid: int) -> dict:
    """Кому написать клиенту XUPING Bonus (окно «📢 Канал» без покупок): его менеджер из RADI ERP или из кабинета,
    иначе — общий менеджер config.CLIENT_DEFAULT_MANAGER (Omina Sadikova). {'name', 'url'} или {}."""
    import re
    cl = core.get_client(uid) or {}
    tail = re.sub(r"\D", "", str(cl.get("phone") or ""))[-9:]
    mid = None
    try:
        with core.db() as c:
            r = c.execute("SELECT manager_id FROM shop_clients WHERE manager_id IS NOT NULL AND (bot_uid=? OR "
                          "(? <> '' AND (phone LIKE ? OR COALESCE(phone2, '') LIKE ?))) ORDER BY id LIMIT 1",
                          (uid, tail, "%" + tail, "%" + tail)).fetchone()
            mid = r[0] if r else None
    except Exception:  # noqa: BLE001 — база без ERP
        pass
    mid = mid or get(uid)
    out = {}
    for m in (mid, getattr(config, "CLIENT_DEFAULT_MANAGER", None)):
        if m and (core.employee(m) or core.is_admin(m)):
            ct = contact(m)
            if ct["url"]:
                return {"name": ct["name"], "url": ct["url"]}
    return out
