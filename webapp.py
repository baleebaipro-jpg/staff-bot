"""Мини-апп: личный кабинет сотрудника и панель руководителя."""
import base64
from datetime import timedelta
import gzip
import hashlib
import hmac
import json
import logging
import time
from functools import wraps
from urllib.parse import parse_qsl

import os

from flask import Flask, abort, g, jsonify, request, send_file

import config
import core
import i18n
import erp
import shop
import appauth
import invest
import kpi
import sellers
import followup
import crm
import autoreply
import msgr
import tgnumbers
import posts
import relay
import projects
import receipts
import managers
import showcase
import staff_text as st

AVATAR_DIR = getattr(config, "AVATAR_DIR", "/home/abdullohbe/avatars")

app = Flask(__name__)
core.init_db()


def _signed_by(token: str, check: str, received: str) -> bool:
    if not token:
        return False
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    return hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), received)


ERP_APP_PATHS = ("/api/me", "/api/shop/", "/api/app/")


def telegram_user_id():
    """Проверить подпись Telegram и вернуть ID пользователя (или None).
    Запоминает в g.via, из какого бота открыт кабинет: "staff" (BOT_TOKEN) или "client" (CLIENT_BOT_TOKEN).
    В мобильном приложении вместо подписи — токен сессии (appToken)."""
    body = request.get_json(silent=True) or {}
    if body.get("appToken") and not body.get("initData"):
        uid = appauth.session_user(body["appToken"])
        if uid and appauth.session_platform(body["appToken"]).startswith("erp") \
                and not request.path.startswith(ERP_APP_PATHS):  # приложение RADI ERP — только раздел ERP
            return None
        if uid:
            g.via = "staff"
        return uid
    init_data = body.get("initData", "")
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received = pairs.pop("hash", None)
    if not received:
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    if _signed_by(config.BOT_TOKEN, check, received):
        g.via = "staff"
    elif _signed_by(getattr(config, "CLIENT_BOT_TOKEN", ""), check, received):
        g.via = "client"
    else:
        return None
    if time.time() - int(pairs.get("auth_date", 0)) > 86400:
        return None
    return json.loads(pairs.get("user", "{}")).get("id")


def as_client(uid) -> bool:
    """Показывать ли кабинет клиента: открыт из бота клиентов — всегда да; иначе — если это не сотрудник."""
    return getattr(g, "via", "staff") == "client" or core.is_client(uid)


def need_user(admin=False, staff=False):
    """admin — только руководитель; staff — сотрудник или руководитель; иначе — любой (в т.ч. клиент)."""
    def deco(fn):
        @wraps(fn)
        def wrapper():
            uid = telegram_user_id()
            if uid is None:
                return jsonify(error="Откройте кабинет через Telegram-бота."), 401
            if (admin or staff) and g.via == "client":  # служебные действия — только из бота сотрудников
                return jsonify(error="Откройте кабинет через бота сотрудников."), 403
            if admin and not core.is_admin(uid):
                return jsonify(error="Только для руководителя."), 403
            if staff and not (core.employee(uid) or core.is_admin(uid)):
                return jsonify(error="Только для сотрудников."), 403
            if g.via == "client" and not core.client_allowed(uid):  # закрытый клиентский бот
                return jsonify(error="🔒 Faqat XUPING mijozlari uchun · Только для клиентов XUPING"), 403
            if request.path.startswith("/api/shop"):  # ERP: только компания, где у сотрудника есть доступ
                shop.bind_company(uid)
            return fn(uid, request.get_json(silent=True) or {})
        return wrapper
    return deco


@app.before_request
def shop_company():
    """ERP: какую компанию просит кабинет (заголовок X-Co); проверяется в need_user по доступам сотрудника."""
    shop.set_company(request.headers.get("X-Co"))


@app.before_request
def invest_closed():
    """Пока раздел «Инвестиции» выключен (INVEST_ENABLED = False) — все его действия закрыты."""
    if not invest.ENABLED and request.path.startswith("/api/invest"):
        return jsonify(ok=False, msg=invest.SOON_TEXT)


_PAGE_CACHE = {}


@app.route("/katalog")
def katalog_page():
    """Отдельная ссылка на каталог: та же страница, но сразу КАТАЛОГ, без остального кабинета."""
    html = PAGE.replace("<head>", "<head><script>window.KATALOG_ONLY = true;</script>", 1)
    return app.response_class(html, mimetype="text/html")


@app.route("/sw-erp.js")
def sw_erp():
    """R-Kassa офлайн: service worker — страница программы хранится на устройстве (erp_offline.SW_JS)."""
    import erp_offline
    return app.response_class(erp_offline.SW_JS, mimetype="application/javascript",
                              headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.post("/api/shop/offline_pack")
@need_user(staff=True)
def api_shop_offline_pack(uid, data):
    """R-Kassa офлайн: копия базы (товары, клиенты, долги) — устройство хранит у себя."""
    bad = _shop_guard(uid)
    if bad:
        return bad
    import erp_offline
    body = json.dumps(erp_offline.pack(uid), ensure_ascii=False, separators=(",", ":")).encode()
    gz = "gzip" in request.headers.get("Accept-Encoding", "")
    resp = app.response_class(gzip.compress(body, 6) if gz else body, mimetype="application/json")
    if gz:
        resp.headers["Content-Encoding"] = "gzip"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/health")
def health():
    """Проверка, что сайт и база живы (для UptimeRobot: если не «ok» — сообщение владельцу)."""
    try:
        with core.db() as c:
            c.execute("SELECT 1").fetchone()
        return "ok", 200, {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store"}
    except Exception:  # noqa: BLE001
        return "db error", 503


@app.route("/")
def index():
    """Кабинет: сжатый (gzip, в ~4 раза меньше) и с меткой версии (ETag) — телефон хранит страницу у себя
    и скачивает заново только после обновления (иначе ответ «не изменилось», несколько байт)."""
    if not _PAGE_CACHE:
        raw = PAGE.encode()
        _PAGE_CACHE.update(raw=raw, gz=gzip.compress(raw, 9), etag='"' + hashlib.sha1(raw).hexdigest()[:20] + '"')
    pc = _PAGE_CACHE
    if pc["etag"] in request.headers.get("If-None-Match", ""):
        resp = app.response_class(status=304)
    else:
        gz = "gzip" in request.headers.get("Accept-Encoding", "")
        resp = app.response_class(pc["gz"] if gz else pc["raw"], mimetype="text/html")
        if gz:
            resp.headers["Content-Encoding"] = "gzip"
    resp.headers["ETag"] = pc["etag"]
    resp.headers["Vary"] = "Accept-Encoding"
    resp.headers["Cache-Control"] = "no-cache"  # хранить можно, но перед показом — сверить версию
    return resp


# ---------- мобильное приложение ----------

@app.post("/api/app/login_start")
def api_app_login_start():
    return jsonify(appauth.start_login())


@app.post("/api/app/login_check")
def api_app_login_check():
    d = request.get_json(silent=True) or {}
    return jsonify(appauth.check_login(d.get("code"), d.get("platform")))


@app.post("/api/app/login_password")
def api_app_login_password():
    """Приложение RADI ERP: вход по логину и паролю, которые задал владелец."""
    d = request.get_json(silent=True) or {}
    uid, err = shop.check_login(d.get("login"), d.get("password"))
    if not uid:
        return jsonify(status="bad", msg=err)
    return jsonify(status="ok", token=appauth.new_session(uid, "erp-pass"), name=core.name(uid))


ERP_APK_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "radi-erp.apk")


@app.route("/app/radi-erp.apk")
def erp_apk_download():
    """Android-приложение RADI ERP — скачать и установить."""
    if not os.path.exists(ERP_APK_PATH):
        return "APK ещё не собран", 404
    return send_file(ERP_APK_PATH, mimetype="application/vnd.android.package-archive", as_attachment=True,
                     download_name="RADI-ERP.apk")


# ---------- RADI Chat (приложение Telegram для рабочих аккаунтов) ----------

def need_device(fn):
    """Запрос от подключённого телефона RADI Chat: заголовок X-Radi-Token."""
    @wraps(fn)
    def wrapper():
        dev = msgr.device(request.headers.get("X-Radi-Token", ""), request.headers.get("X-Radi-Version", ""))
        if not dev:
            return jsonify(ok=False, error="Телефон не подключён или отключён руководителем.", unpaired=True), 401
        return fn(dev, request.get_json(silent=True) or {})
    return wrapper


@app.post("/api/msgr/pair")
def api_msgr_pair():
    d = request.get_json(silent=True) or {}
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    r = msgr.pair(str(d.get("code") or ""), str(d.get("device") or ""), ip)
    return jsonify(r), (200 if r.get("ok") else 400)


@app.post("/api/msgr/gate")
def api_msgr_gate():
    """Проверка кода владельца перед входом по номеру в приложении (без токена — это шлагбаум)."""
    d = request.get_json(silent=True) or {}
    return jsonify(msgr.check_owner_code(str(d.get("code") or "")))


@app.post("/api/msgr/keylogin")
def api_msgr_keylogin():
    """RADI Chat: вход в рабочий аккаунт только по ключу (login_token — из auth.exportLoginToken телефона)."""
    d = request.get_json(silent=True) or {}
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    r = msgr.keylogin(str(d.get("key") or ""), str(d.get("login_token") or ""), str(d.get("device") or ""), ip)
    return jsonify(r), (200 if r.get("ok") else 400)


@app.post("/api/msgr/login")
def api_msgr_login():
    """RADI Chat: вход менеджера по логину/паролю (login_token — из auth.exportLoginToken телефона)."""
    d = request.get_json(silent=True) or {}
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    r = msgr.mgr_login(str(d.get("login") or ""), str(d.get("password") or ""),
                       str(d.get("login_token") or ""), str(d.get("device") or ""), ip)
    return jsonify(r), (200 if r.get("ok") else 400)


@app.post("/api/msgr/funnel")
@need_device
def api_msgr_funnel(dev, data):
    """Менеджер перемещает клиента в воронку 1/2/3."""
    return jsonify(msgr.set_chat_funnel(dev, int(data.get("peer") or 0), int(data.get("funnel") or 1)))


@app.post("/api/msgr/stage")
@need_device
def api_msgr_stage(dev, data):
    """Менеджер перемещает клиента на этап внутри его воронки."""
    return jsonify(msgr.set_chat_stage(dev, int(data.get("peer") or 0), int(data.get("stage") or 1)))


@app.post("/api/msgr/stages")
@need_device
def api_msgr_stages(dev, data):
    """Задать этапы одной воронки прямо из приложения (до 10)."""
    return jsonify(msgr.set_stages(int(data.get("funnel") or 1), data.get("names") or []))


@app.post("/api/msgr/srp")
@need_device
def api_msgr_srp(dev, data):
    """Облачный пароль рабочего аккаунта — только в первые 15 минут после входа по ключу; пароль телефону не отдаётся."""
    if not dev.get("number_id") or core.now() - core.parse(dev["created_at"]) > timedelta(minutes=15):
        return jsonify(ok=False, error="Время входа истекло. Получите новый ключ."), 403
    return jsonify(tgnumbers.srp_check(dev["number_id"], data.get("params") or {}))


@app.post("/api/msgr/config")
@need_device
def api_msgr_config(dev, data):
    s = msgr.settings()
    if isinstance(data.get("groups"), list):
        msgr.report_groups(data["groups"])
    return jsonify(ok=True, name=msgr.dev_name(dev), funnel=msgr.dev_funnel(dev),
                   perms=msgr.staff_perms(dev.get("staff_uid") or 0)["perms"],
                   whitelist=s["whitelist"], keepalive=s["keepalive"], assign=msgr.assignments_for(dev))


@app.post("/api/msgr/claim")
@need_device
def api_msgr_claim(dev, data):
    return jsonify(msgr.claim(dev, int(data.get("peer") or 0)))


@app.post("/api/msgr/client")
@need_device
def api_msgr_client(dev, data):
    return jsonify(ok=True, **msgr.card(int(data.get("tg_id") or 0), str(data.get("phone") or "")))


@app.post("/api/msgr/search")
@need_device
def api_msgr_search(dev, data):
    return jsonify(ok=True, items=msgr.search(str(data.get("q") or "")))


@app.post("/api/msgr/link")
@need_device
def api_msgr_link(dev, data):
    tg_id = int(data.get("tg_id") or 0)
    if not tg_id:
        return jsonify(ok=False, error="Нет клиента."), 400
    msgr.link(tg_id, str(data.get("billz_id") or ""), dev)
    return jsonify(ok=True, **msgr.card(tg_id))


@app.post("/api/msgr/violation")
@need_device
def api_msgr_violation(dev, data):
    msgr.violation(dev, str(data.get("kind") or ""), int(data.get("peer") or 0), str(data.get("detail") or ""))
    return jsonify(ok=True)


@app.post("/api/msgr/deleted")
@need_device
def api_msgr_deleted(dev, data):
    return jsonify(ok=True, items=msgr.deleted(int(data.get("chat_id") or 0)))


@app.post("/api/msgr/admin")
@need_user(admin=True)
def api_msgr_admin(uid, data):
    """Кабинет руководителя → RADI Chat: код подключения, телефоны, разрешения, белый список, журнал."""
    a, msg = data.get("action"), ""
    if a == "code":
        r = msgr.new_code(uid, int(data.get("staff_uid") or 0), str(data.get("name") or ""), int(data.get("number_id") or 0))
        if r.get("ok") and data.get("send") and data.get("staff_uid"):
            snd = msgr.send_key_to_staff(int(data["staff_uid"]), r["code"], str(data.get("number_title") or ""))
            r["sent"] = snd.get("ok")
        return jsonify(r), (200 if r.get("ok") else 400)
    if a in ("num_add", "num_code", "num_password"):  # подключение рабочего номера: номер → код → облачный пароль
        nid = int(data.get("number_id") or 0)
        r = (tgnumbers.add_start(str(data.get("phone") or ""), str(data.get("title") or "")) if a == "num_add" else
             tgnumbers.add_code(nid, str(data.get("code") or "")) if a == "num_code" else
             tgnumbers.add_password(nid, str(data.get("password") or "")))
        r["numbers"] = tgnumbers.numbers()
        return jsonify(r), (200 if r.get("ok") else 400)
    if a == "num_remove":
        tgnumbers.remove(int(data.get("number_id") or 0))
        msg = "Рабочий номер удалён с сервера"
    if a == "num_rename":
        rr = tgnumbers.set_title(int(data.get("number_id") or 0), str(data.get("title") or ""))
        if not rr.get("ok"):
            return jsonify(rr), 400
        msg = "✅ Название воронки сохранено"
    if a == "login_set":
        rr = msgr.set_login(uid, int(data.get("staff_uid") or 0), int(data.get("number_id") or 0),
                            str(data.get("login") or ""), str(data.get("password") or ""))
        if not rr.get("ok"):
            return jsonify(rr), 400
        msg = "✅ Логин менеджера сохранён"
    if a == "login_del":
        msgr.del_login(int(data.get("staff_uid") or 0))
        msg = "Логин удалён"
    if a == "set_stages":
        msgr.set_stages(int(data.get("funnel") or 1), data.get("names") or [])
        msg = "✅ Этапы воронки сохранены"
    if a == "owner_code":
        msgr.set_owner_code(str(data.get("code") or ""))
        msg = "✅ Код входа по номеру сохранён" if (data.get("code") or "").strip() else "Код снят — вход по номеру открыт"
    if a in ("disable", "enable", "kick"):
        msgr.set_disabled(str(data.get("id") or ""), a != "enable")
        msg = {"disable": "🚫 Телефон отключён", "enable": "✅ Телефон снова подключён",
               "kick": "🚪 Сессия закрыта — сотрудник вышел из аккаунта"}[a]
    if a == "save":
        msgr.save_settings(data.get("perms"), data.get("whitelist"), data.get("keepalive"), data.get("assign"))
        msg = "✅ Сохранено. Телефоны получат настройки в течение 5 минут."
    if a == "assign":
        msgr.assign(int(data.get("peer") or 0), int(data.get("staff_uid") or 0))
        msg = "✅ Назначено" if data.get("staff_uid") else "Чат снова свободный"
    if a == "staff":
        msgr.save_staff(int(data.get("staff_uid") or 0), data.get("perms"), data.get("see_others"), bool(data.get("reset")))
        msg = "✅ Доступы сотрудника сохранены"
    s = msgr.settings()
    fcount = msgr.funnels_count()
    staff = [dict(x, **msgr.staff_perms(x["uid"]), funnels=fcount.get(x["uid"], 0)) for x in msgr.staff()]
    return jsonify(ok=True, msg=msg, devices=msgr.devices(), staff=staff, perms=s["perms"], perm_titles=msgr.PERMS,
                   funnels=msgr.funnels(), stages=msgr.stages_all(),
                   whitelist="\n".join(s["whitelist"]), keepalive=s["keepalive"], violations=msgr.violations(50),
                   sessions=msgr.sessions_by_staff(), owner_code_set=msgr.owner_code_set(), logins=msgr.logins(),
                   assign={k: s[k] for k in ("assign_mode", "unassigned_visible", "timeout_min", "timeout_action")},
                   assign_modes=msgr.ASSIGN_MODES, timeout_actions=msgr.TIMEOUT_ACTIONS,
                   chats=msgr.chats_admin(str(data.get("q") or "")), numbers=tgnumbers.numbers(),
                   numbers_enabled=tgnumbers.enabled())


@app.post("/api/app/team_token")
def api_app_team_token():
    """RADI ERP → RADI Team без второго входа: по сессии приложения ERP выдаётся сессия кабинета сотрудника
    (platform «team-erp» — как у приложения RADI Team). Только для тех, кто в команде (сотрудник или руководитель)."""
    tok = (request.get_json(silent=True) or {}).get("appToken")
    uid = appauth.session_user(tok)
    if not uid or not appauth.session_platform(tok).startswith("erp"):
        return jsonify(ok=False, msg="Войдите в R-Kassa заново"), 403
    if not (core.employee(uid) or core.is_admin(uid)):
        return jsonify(ok=False, msg="Вас нет в команде RADI Team"), 403
    with core.db() as c:  # одна такая сессия на человека — старые (прошлые нажатия) убираем
        c.execute("DELETE FROM app_sessions WHERE user_id=? AND platform='team-erp' AND last_seen < ?",
                  (uid, (core.now() - timedelta(days=1)).strftime(core.FMT)))
    return jsonify(ok=True, token=appauth.new_session(uid, "team-erp"))


@app.post("/api/app/logout")
def api_app_logout():
    appauth.logout((request.get_json(silent=True) or {}).get("appToken"))
    return jsonify(ok=True)


APK_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "radi-team.apk")


@app.route("/app/radi-team.apk")
def apk_download():
    """Android-приложение RADI Team — скачать и установить."""
    if not os.path.exists(APK_PATH):
        return "APK ещё не собран", 404
    return send_file(APK_PATH, mimetype="application/vnd.android.package-archive", as_attachment=True,
                     download_name="RADI-Team.apk")


@app.after_request
def no_cache(resp):
    """Telegram запоминает страницу мини-приложения — без этого после обновления бота
    у людей может открываться старая версия кабинета (например, без бонусов)."""
    if request.path.startswith("/api/"):  # «/» — своя проверка версии (ETag) в index()
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp


@app.after_request
def gzip_text(resp):
    """Сжимать ответы (данные кабинета, страницы) — по мобильному интернету в разы быстрее."""
    if (resp.direct_passthrough or resp.is_streamed or resp.status_code != 200 or resp.headers.get("Content-Encoding")
            or "gzip" not in request.headers.get("Accept-Encoding", "")
            or not (resp.mimetype.startswith("text/") or resp.mimetype in ("application/json", "application/javascript"))):
        return resp
    data = resp.get_data()
    if len(data) < 1400:
        return resp
    resp.set_data(gzip.compress(data, 5))
    resp.headers["Content-Encoding"] = "gzip"
    resp.headers["Vary"] = "Accept-Encoding"
    return resp


@app.route("/avatar/<int:uid>.jpg")
def avatar(uid):
    path = os.path.join(AVATAR_DIR, f"{uid}.jpg")
    if not os.path.exists(path):
        abort(404)
    return send_file(path, max_age=86400)


def ava_version(uid) -> int:
    path = os.path.join(AVATAR_DIR, f"{uid}.jpg")
    return int(os.path.getmtime(path)) if os.path.exists(path) else 0


# ---------- КАТАЛОГ (витрина Silver / Bronza) ----------

@app.route("/catalog/<token>.jpg")
def catalog_photo(token):
    """Фото витрины: имя — случайный токен, открыть без ссылки нельзя."""
    path = showcase.photo_path(token)
    if not path:
        abort(404)
    return send_file(path, max_age=86400)


@app.post("/api/catalog")
@need_user()
def api_catalog(uid, data):
    """Каталог: клиент получает только свой раздел (Bronza — Bronza, Silver / Gold — Silver),
    сотрудник и руководитель — оба. Чужой раздел в ответе не появляется."""
    if g.via == "client":
        tiers = showcase.tiers_for(core.tier_of(core.get_client(uid) or {}))
    else:
        tiers = showcase.TIERS
    # ссылка на оплату Silver — только Bronza (для строки «Silver — ******»)
    # пока оплата Silver не открыта (SILVER_UPGRADE_SOON = True) — строку не показываем
    upgrade_url = ""
    if g.via == "client" and "bronza" in tiers and not getattr(config, "SILVER_UPGRADE_SOON", True):
        upgrade_url = getattr(config, "SILVER_UPGRADE_URL", "")
    include_test = g.via != "client"  # тестовые альбомы (слово Test) — только сотрудникам и руководителю
    return jsonify(ok=True, tiers=showcase.public_items(tiers, include_test=include_test), tags=showcase.get_tags(),
                   allowed=list(tiers), upgrade_url=upgrade_url)


@app.post("/api/catalog_admin")
@need_user(admin=True)
def api_catalog_admin(uid, data):
    return jsonify(ok=True, items=showcase.admin_items(), tags=showcase.get_tags())


@app.post("/api/relay")
@need_user(admin=True)
def api_relay(uid, data):
    """Панель «📣 Пересылка»: 4 раздела (priced, copy, sales, catalog) и их настройки.
    action: section (section, on) · chat (chat_id, on) · delay (name, seconds) · footer (chat_id, text) ·
    source (section: priced|copy|sales|erp, chat_id, thread_id) · extra_add / extra_del (name, chat_id, thread_id) ·
    copy_add (chat_id, thread_id, delay) · copy_del (chat_id, thread_id) · seen (key, do) · иначе — только состояние."""
    act = data.get("action")
    msg = "Сохранено ✅"
    try:
        if act == "section":
            relay.set_section_on(data.get("section"), bool(data.get("on")))
            msg = "Раздел включён ✅" if data.get("on") else "Раздел выключен"
        elif act == "chat":
            relay.set_chat(data.get("chat_id"), bool(data.get("on")))
            msg = "Группа включена ✅" if data.get("on") else "Группа выключена — сюда пересылки не идут"
        elif act == "delay":
            relay.set_delay(data.get("name"), data.get("seconds"))
        elif act == "footer":
            relay.set_footer(data.get("chat_id"), data.get("text") or "")
        elif act == "source":
            title = relay.set_source(data.get("section"), data.get("chat_id"), data.get("thread_id"))
            msg = f"Сохранено: {title} ✅"
        elif act == "extra_add":
            title = relay.add_extra(data.get("name"), data.get("chat_id"), data.get("thread_id"))
            msg = f"Добавлено: {title} ✅"
        elif act == "extra_del":
            relay.del_extra(data.get("name"), data.get("chat_id"), data.get("thread_id"))
            msg = "Убрано из списка"
        elif act == "copy_add":
            title = relay.copy_add(data.get("chat_id"), data.get("thread_id"), data.get("delay"))
            msg = f"Добавлено: {title} ✅"
        elif act == "copy_del":
            relay.copy_del(data.get("chat_id"), data.get("thread_id"))
            msg = "Убрано из списка"
        elif act == "seen":
            title = relay.seen_do(data.get("key"), data.get("do"))
            msg = f"Готово: {title} ✅"
        elif act == "sale_date":
            relay.set_sale_date_mode(data.get("mode"))
            msg = "Дата пробития: " + ("день команды" if data.get("mode") == "command" else "день подтверждения") + " ✅"
    except ValueError as e:
        return jsonify(error=str(e)), 400
    return jsonify(ok=True, msg=msg, **relay.panel_state())


@app.post("/api/catalog_tags")
@need_user(admin=True)
def api_catalog_tags(uid, data):
    ok, msg = showcase.set_tags(data.get("tags") or [])
    if not ok:
        return jsonify(error=msg), 400
    return jsonify(ok=True, msg=msg, tags=showcase.get_tags())


@app.post("/api/catalog_item")
@need_user(admin=True)
def api_catalog_item(uid, data):
    """Скрыть / показать фото (hidden: true|false) или удалить (delete: true)."""
    try:
        item_id = int(data.get("id") or 0)
    except (TypeError, ValueError):
        return jsonify(error="Не найдено."), 400
    if data.get("delete"):
        if not showcase.delete_item(item_id):
            return jsonify(error="Фото не найдено."), 404
        return jsonify(ok=True, msg="🗑 Фото удалено")
    if not showcase.set_hidden(item_id, bool(data.get("hidden"))):
        return jsonify(error="Фото не найдено."), 404
    return jsonify(ok=True, msg="Сохранено ✅")


# ---------- квитанции о доставке ----------

@app.route("/receipt/<token>.jpg")
def receipt_photo(token):
    """Фото квитанции: имя файла — случайный токен (ссылку знает только клиент и сотрудники)."""
    path = receipts.path_of(token)
    if not path:
        abort(404)
    return send_file(path, max_age=86400)


def _rc_staff(uid) -> bool:
    """Квитанции о доставке добавляют сотрудники и руководители — и из RADI TEAM, и из XUPING Bonus."""
    return bool(core.employee(uid) or core.is_admin(uid))


@app.post("/api/receipts")
@need_user()
def api_receipts(uid, data):
    """Клиент — свои квитанции; сотрудник / руководитель — последние добавленные
    (в XUPING Bonus сотрудник видит свои квитанции клиента, а с staff=true — раздел сотрудника)."""
    if _rc_staff(uid) and (g.via == "staff" or data.get("staff")):
        return jsonify(ok=True, items=receipts.recent(uid), admin=core.is_admin(uid))
    return jsonify(ok=True, items=receipts.for_client(uid))


@app.post("/api/receipt_find")
@need_user()
def api_receipt_find(uid, data):
    if not _rc_staff(uid):
        return jsonify(ok=False, msg="Только для сотрудников.", items=[]), 403
    """Поиск клиента для квитанции: часть номера или имя."""
    return jsonify(items=shop.search_clients(data.get("q")))


@app.post("/api/receipt_add")
@need_user()
def api_receipt_add(uid, data):
    if not _rc_staff(uid):
        return jsonify(ok=False, msg="Только для сотрудников.", items=[]), 403
    raw = str(data.get("image", ""))
    if "," in raw:
        raw = raw.split(",", 1)[1]
    try:
        img = base64.b64decode(raw, validate=True)
    except Exception:
        img = b""
    ok, msg = receipts.add(uid, data.get("phone"), data.get("name"), img, data.get("note"))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/receipt_delete")
@need_user()
def api_receipt_delete(uid, data):
    if not _rc_staff(uid):
        return jsonify(ok=False, msg="Только для сотрудников.", items=[]), 403
    ok, msg = receipts.delete(int(data.get("id") or 0), uid)
    return jsonify(ok=ok, msg=msg)


@app.post("/api/avatar")
@need_user()
def api_avatar(uid, data):
    """Сотрудник загружает своё фото (уже сжатое в браузере до JPEG)."""
    L = core.staff_lang(uid)  # язык сотрудника (для клиента ответ ниже — на его языке)
    raw = str(data.get("image", ""))
    if "," in raw:
        raw = raw.split(",", 1)[1]
    try:
        img = base64.b64decode(raw, validate=True)
    except Exception:
        return jsonify(ok=False, msg=st.s(L, "photo_bad"))
    if len(img) > 2_000_000:
        return jsonify(ok=False, msg=st.s(L, "photo_big"))
    if not img.startswith(b"\xff\xd8\xff"):
        return jsonify(ok=False, msg=st.s(L, "photo_jpeg"))
    os.makedirs(AVATAR_DIR, exist_ok=True)
    tmp = os.path.join(AVATAR_DIR, f"{uid}.tmp")
    with open(tmp, "wb") as f:
        f.write(img)
    os.replace(tmp, os.path.join(AVATAR_DIR, f"{uid}.jpg"))
    # отметка, что фото своё — бот не будет заменять его фото из Telegram
    open(os.path.join(AVATAR_DIR, f"{uid}.custom"), "w").close()
    if not as_client(uid):
        return jsonify(ok=True, msg=st.s(L, "photo_updated"))
    lang = i18n.lang_of((core.get_client(uid) or {}).get("lang"))
    return jsonify(ok=True, msg={"uz": "Rasm yangilandi 📸", "ru": "Фото обновлено 📸", "en": "Photo updated 📸"}[lang])


def _ranks(uid):
    """Названия званий: для сотрудника, выбравшего узбекский, — по-узбекски."""
    ranks = getattr(config, "RANKS", None)
    if core.employee(uid) and core.staff_lang(uid) == "uz" and (not ranks or list(ranks) == st.RANKS["ru"]):
        return st.RANKS["uz"]
    return ranks


def _erp_trial(uid: int):
    """XUPING Bonus «пробно из ERP»: цифры кабинета клиента из RADI ERP (None — не включено)."""
    try:
        import erp_testbot
        return erp_testbot.trial_cabinet(uid)
    except Exception:  # noqa: BLE001
        logging.exception("ERP пробно")
        return None


@app.post("/api/client_debts")
@need_user()
def api_client_debts(uid, data):
    """Клиент: каждый непогашенный долг отдельно."""
    if not as_client(uid):
        return jsonify(ok=False, items=[])
    trial = _erp_trial(uid) if getattr(g, "via", "") == "client" else None
    return jsonify(ok=True, items=trial["debts"] if trial else erp.debts(uid) if core.client_billz() else [])


@app.post("/api/client_purchases")
@need_user()
def api_client_purchases(uid, data):
    """Клиент: покупки по чекам — сумма за выбранный месяц и список."""
    if not as_client(uid):
        return jsonify(ok=False, items=[])
    trial = _erp_trial(uid) if getattr(g, "via", "") == "client" else None
    if trial:
        return jsonify(ok=True, items=trial["items"])
    if not core.client_billz():
        return jsonify(ok=True, items=[])
    return jsonify(ok=True, **erp.client_purchases(uid))


@app.post("/api/client_lang")
@need_user()
def api_client_lang(uid, data):
    """Клиент меняет язык (uz / ru / en) — панель и бот переключаются сразу."""
    if not as_client(uid):
        return jsonify(ok=False, msg="—")
    lang = i18n.lang_of(str(data.get("lang", "")))
    core.update_client(uid, lang=lang)
    with core.db() as c:  # бот пришлёт клавиатуру на новом языке
        c.execute("INSERT INTO outbox(chat_id, text, markup) VALUES(?, ?, 'client_kb')", (uid, i18n.t(lang, "lang_set")))
    return jsonify(ok=True, msg=i18n.t(lang, "lang_set"))


@app.post("/api/staff_lang")
@need_user(staff=True)
def api_staff_lang(uid, data):
    """Сотрудник меняет язык кабинета и бота (uz / ru)."""
    if not core.employee(uid):
        return jsonify(ok=False, msg="Только для сотрудников.")
    L = core.set_staff_lang(uid, str(data.get("lang", "")))
    with core.db() as c:  # бот пришлёт кнопки на новом языке
        c.execute("INSERT INTO outbox(chat_id, text, markup) VALUES(?, ?, 'staff_kb')", (uid, st.s(L, "lang_set")))
    return jsonify(ok=True, msg=st.s(L, "lang_set"))


# Разделы кабинета, которые руководитель может скрыть в приложении RADI Team (Android / iPhone).
# В Telegram-боте видно всё. Ключ → название (порядок = порядок в настройке).
APP_SECTIONS = {
    "shop": "🧾 Продажи", "clients": "💎 Клиенты", "staff": "👥 Команда", "projects": "📁 Проекты",
    "crm": "💬 Чаты · CRM", "earn": "💰 Мой доход", "earn-admin": "📈 Foyda сотрудников", "history": "🕘 История посещений",
    "posting": "📣 Постинг", "invest": "💼 Инвестиции", "msgr": "📱 RADI Chat",
}
APP_SECTIONS_DEFAULT = {"hidden": ["posting", "invest", "msgr"], "admin_too": False}


def app_sections() -> dict:
    s = core.flag_json("app_sections") or {}
    return {"hidden": [k for k in s.get("hidden", APP_SECTIONS_DEFAULT["hidden"]) if k in APP_SECTIONS],
            "admin_too": bool(s.get("admin_too", APP_SECTIONS_DEFAULT["admin_too"]))}


@app.post("/api/app_sections")
@need_user(admin=True)
def api_app_sections(uid, data):
    """Руководитель: какие разделы скрыть в приложении RADI Team (без data.hidden — просто прочитать)."""
    msg = ""
    if isinstance(data.get("hidden"), list):
        core.flag_json("app_sections", {"hidden": [k for k in data["hidden"] if k in APP_SECTIONS],
                                        "admin_too": bool(data.get("admin_too"))})
        msg = "✅ Сохранено. В приложении изменения видны после обновления страницы."
    return jsonify(ok=True, msg=msg, titles=APP_SECTIONS, **app_sections())


@app.post("/api/me")
@need_user()
def api_me(uid, data):
    staff_view = g.via == "staff"  # из бота клиентов — всегда кабинет клиента, даже у сотрудника
    res = {"is_admin": staff_view and core.is_admin(uid), "is_employee": staff_view and bool(core.employee(uid)),
           "branding": core.flag_json("branding") or {},
           "shop_access": staff_view and shop.has_access(uid),
           "goal": config.GOAL_HOURS,
           "ranks": _ranks(uid),
           "today_wd": core.now().weekday()}
    sec = app_sections()  # что скрыть, если кабинет открыт в приложении RADI Team (в боте — всё)
    res["app_hidden"] = sec["hidden"] if (not res["is_admin"] or sec["admin_too"]) else []
    if res["is_employee"]:
        res["profile"] = core.profile(uid)
        res["profile"]["ava_v"] = ava_version(uid)
        res["tasks"] = core.tasks(uid)
        res["history"] = core.history(uid)
        res["earnings"] = core.earnings_of(uid, core.staff_lang(uid))
        res["my_team"] = _team_tree(uid)
        if can_assign(uid) and not core.is_admin(uid):  # может ставить задачи всем
            res["assign_team"] = [{"id": e, "name": core.name(e)} for e in config.EMPLOYEES if e != uid]
        res["kpi_me"] = kpi.summary_for_employee(uid)  # без выручки
        import packing
        res["pack_me"] = packing.for_employee(uid)  # упаковка: выдано / сдано / проверено
    res["invest_enabled"] = invest.ENABLED
    if invest.ENABLED and (res["is_employee"] or res["is_admin"]):
        res["invest"] = invest.mine(uid)  # руководители тоже могут инвестировать (по заявке)
    res["is_client"] = not res["is_admin"] and not res["is_employee"]
    trial = _erp_trial(uid) if getattr(g, "via", "") == "client" else None  # XUPING Bonus «пробно из ERP»
    res["erp_trial"] = bool(trial)
    if res["is_client"]:
        # покупки и бонусы из BILLZ: при открытии кабинета и по «🔄» — свежие (fresh), при автообновлении — из кэша
        if trial:  # тот же кабинет, но цифры из RADI ERP (компания XUPING)
            billz = {"linked": True, "purchases": trial["purchases"], "balance": trial["points"], "debt": trial["debt"],
                     "synced": core.now().strftime(core.FMT), "erp_trial": True}
        else:
            billz = erp.sync_client(uid, force=bool(data.get("fresh"))) if erp.enabled() and core.client_billz() else {}
        cl = core.get_client(uid) or {}
        tier = trial["tier"] if trial and trial["tier"] in core.CLIENT_TIERS else core.tier_of(cl)
        birth = cl.get("birth_date")
        res["client"] = {"id": uid, "name": core.client_full_name(cl), "first": core.client_first_name(cl),
                         "phone": cl.get("phone"),
                         "tier": tier, "tier_title": core.CLIENT_TIERS[tier]["title"],
                         "ava_v": ava_version(uid), "lang": i18n.lang_of(cl.get("lang")),
                         "registered": cl.get("step") == "done",
                         "birth": f"{birth[8:10]}.{birth[5:7]}" if birth else None,
                         "billz": dict(billz, enabled=bool(billz) or (erp.enabled() and core.client_billz())),
                         "erp": ({"points": trial["points"], "frozen": trial["frozen"], "frozen_until": trial["frozen_until"]}
                                 if trial else shop.client_wallet_for_bot(uid)),
                         # «📢 Канал» — личная ссылка-заявка (как кнопка в боте клиентов)
                         "channel": i18n.t(i18n.lang_of(cl.get("lang")), "btn_channel") if _channel_on() else "",
                         # «🥈 Стать Silver» — клиентам Bronza: ссылка на бот подписки
                         "upgrade": (getattr(config, "SILVER_UPGRADE_URL", "") or "") if tier == "bronza" else "",
                         "upgrade_soon": bool(getattr(config, "SILVER_UPGRADE_SOON", False)),
                         "receipts": receipts.count_for_client(uid),
                         "staff": bool(core.employee(uid) or core.is_admin(uid))}  # сотрудник — «📦 Квитанции о доставке»
        res["news"] = core.news_list(10, i18n.lang_of(cl.get("lang")))  # каждый клиент — на своём языке
    if invest.ENABLED and (res["is_employee"] or res["is_admin"]):
        res["invest_cfg"] = {"levels": invest.levels_info(), "term": invest.TERM, "min": invest.MIN_AMOUNT,
                             "max": invest.MAX_AMOUNT, "currency": invest.CURRENCY,
                             "annual_min": invest.ANNUAL_MIN, "annual_max": invest.ANNUAL_MAX,
                             "history": invest.history_public()}
    if res["is_admin"] or (staff_view and is_poster(uid)):
        aud = posts.audience_info()
        if not res["is_admin"]:
            aud["bonus_on"] = False  # бонусы в постах начисляет только руководитель
        res["posting"] = {"audience": aud, "history": posts.history(),
                          "client_bot": (core.flag_json("client_bot") or {}).get("username", "")}
    if res["is_admin"]:
        res["projects"] = projects.overview(uid)
        if not res["is_employee"]:
            res["boss_day"] = core.boss_day(uid)  # «Пришёл / Ушёл» руководителя
            res["boss_day"]["video"] = core.PROOF_REQUIRED
        res["earnings_team"] = core.earnings_team()
        res["kpi"] = {str(k): v for k, v in kpi.team_summary().items()}
        import packing
        res["packing"] = packing.for_admin()
        res["role_choices"] = core.role_choices()
        if invest.ENABLED:
            res["invest_admin"] = invest.overview()
        res["news"] = core.news_list(10)
        res["clients"] = core.clients_stats()
        base = core.billz_base("", 0, 0)  # единый список: бот + база магазина без дублей
        res["clients"].update(all=base["total"], store_at=(base["status"] or {}).get("at"))
        res["client_list"] = core.clients_list()
        res["tiers"] = {k: v["title"] for k, v in core.CLIENT_TIERS.items()}
        res["shifts"] = {k: v["title"] for k, v in core.SHIFTS.items()}
        res["shifts"][core.OFF] = "Выходной"
        res["team"] = core.team()
        res["pins"] = core.pins_of(uid)  # что закреплено у этого руководителя (сотрудники, задачи, проекты)
        res["team_leads"] = {str(k): v for k, v in core.team_leads().items()}
        bl = sellers.links()
        import managers
        mlinks = managers.all_links()  # «🔗 Ссылка для клиентов» (кнопка «Мой менеджер» в XUPING Bonus)
        for e in res["team"]:
            e["ava_v"] = ava_version(e["id"])
            e["client_link"] = mlinks.get(e["id"], "")
            e["billz"] = [n for n, u in bl.items() if u == e["id"]]  # как он записан продавцом в BILLZ
    return jsonify(res)


@app.post("/api/checkin")
@need_user(staff=True)
def api_checkin(uid, data):
    if "geo" in data:  # геолокация — кабинет берёт сам при нажатии «Пришёл»
        core.save_geo(uid, "in", data.get("geo"))
    if core.PROOF_REQUIRED:
        ok, msg = core.start_proof(uid)
        if not ok:
            return jsonify(ok=False, msg=msg)
        # руководитель и мобильное приложение — видео записывается прямо в кабинете
        if not core.employee(uid) or data.get("video"):
            return jsonify(ok=True, video=True, code=core.proof_code(uid), min_sec=core.PROOF_MIN_SECONDS,
                           minutes=core.PROOF_MINUTES)
        with core.db() as c:
            core.notify(c, uid, "HTML:" + msg)  # бот пришлёт просьбу о кружке в чат
        return jsonify(ok=True, close=True, msg=st.s(core.staff_lang(uid), "proof_closed"))
    ok, msg = core.check_in(uid)
    return jsonify(ok=ok, msg=msg)


PROOF_DIR = os.path.join(config.DATA_DIR, "proofs")
PROOF_KEEP_DAYS = 30


@app.post("/api/proof_video")
@need_user(staff=True)
def api_proof_video(uid, data):
    """Видео-подтверждение прихода, записанное прямо в кабинете (вместо кружка в чате)."""
    raw = str(data.get("video") or "")
    mime = raw[5:raw.find(";")] if raw.startswith("data:") and ";" in raw else ""
    if "," in raw:
        raw = raw.split(",", 1)[1]
    try:
        blob = base64.b64decode(raw, validate=True)
    except Exception:
        return jsonify(ok=False, msg="Видео не загрузилось, запишите ещё раз.")
    if len(blob) < 2000 or len(blob) > 25 * 1024 * 1024:
        return jsonify(ok=False, msg="Видео не подходит, запишите ещё раз (3–10 секунд).")
    try:
        dur = float(data.get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0
    os.makedirs(PROOF_DIR, exist_ok=True)
    old = time.time() - PROOF_KEEP_DAYS * 86400
    for f in os.listdir(PROOF_DIR):  # старые видео — удаляем
        fp = os.path.join(PROOF_DIR, f)
        try:
            if os.path.getmtime(fp) < old:
                os.remove(fp)
        except OSError:
            pass
    sha = hashlib.sha256(blob).hexdigest()
    ok, msg, code = core.take_proof(uid, file_unique_id="app:" + sha, duration=int(round(dur)))
    if not ok:
        return jsonify(ok=False, msg=msg)
    ext = "mp4" if "mp4" in mime or "quicktime" in mime else "webm"
    path = os.path.join(PROOF_DIR, f"{uid}_{core.now():%Y%m%d_%H%M%S}.{ext}")
    with open(path, "wb") as f:
        f.write(blob)
    with core.db() as c:  # в чат бота самому человеку — уведомление «✅ Приход отмечен в …» (без видео)
        core.notify(c, uid, msg)
    if core.employee(uid):  # видео сотрудника — руководителю / в группу проверки, как кружок
        cin, late = core.last_checkin(uid)
        note = f"📹 {core.name(uid)}: приход отмечен в {cin} (видео из приложения)\n🔢 Код: {code} — проверьте, что назвал(а) его"
        if late:
            note += f"\n⚠️ Опоздание: {core.fmt_min(late)}"
        note += core.geo_line(uid, "in")
        chat = getattr(config, "PROOF_CHAT_ID", None)
        if core.STAT_CHAT_ID:  # видео из приложения — в тему сотрудника в группе статистики (нет темы — в общую)
            targets = [(core.STAT_CHAT_ID, core.stat_thread(uid))]
        else:
            targets = [(chat, getattr(config, "PROOF_THREAD_ID", None))] if chat else [(a, None) for a in config.ADMINS]
        with core.db() as c:
            for chat_id, thread in targets:
                c.execute("INSERT INTO outbox(chat_id, text, photo, thread_id) VALUES(?, ?, ?, ?)",
                          (chat_id, note, "video:" + path, thread))
    return jsonify(ok=True, msg=msg)


def _channel_on() -> bool:
    return bool(getattr(config, "CLIENT_CHANNEL_ID", None) and (getattr(config, "CLIENT_BOT_TOKEN", "") or config.BOT_TOKEN))


def _tg(method: str, **params):
    """Вызов Telegram Bot API от бота клиентов (он админ канала и одобряет заявки)."""
    import urllib.request
    token = getattr(config, "CLIENT_BOT_TOKEN", "") or config.BOT_TOKEN
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=json.dumps(params).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        j = json.loads(r.read().decode())
    if not j.get("ok"):
        raise RuntimeError(j.get("description") or "telegram error")
    return j["result"]


@app.post("/api/client_channel")
@need_user()
def api_client_channel(uid, data):
    """«📢 Канал» в мини-аппе клиента: покупателю — личная ссылка-заявка на 24 часа (одна на человека)."""
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    lang = i18n.lang_of((core.get_client(uid) or {}).get("lang"))
    chat = getattr(config, "CLIENT_CHANNEL_ID", None)
    if not _channel_on():
        return jsonify(ok=False, msg=i18n.t(lang, "channel_error"))
    try:
        m = _tg("getChatMember", chat_id=chat, user_id=uid)
        if m.get("status") in ("member", "administrator", "creator"):
            return jsonify(ok=True, status="already", msg=i18n.t(lang, "channel_already"), link=core.channel_open_url(chat))
    except Exception:  # noqa: BLE001 — не смогли проверить, продолжаем
        pass
    trial = _erp_trial(uid)  # XUPING Bonus «пробно из ERP» — покупки из RADI ERP
    stats = ({"purchases": trial["purchases"]} if trial else erp.sync_client(uid, True) if erp.enabled() and core.client_billz()
             else {"purchases": core.erp_purchases(uid)})
    if float((stats or {}).get("purchases") or 0) < getattr(config, "CLIENT_CHANNEL_MIN_PURCHASES", 1):
        return jsonify(ok=False, status="no_purchase", msg=i18n.t(lang, "channel_no_purchase"),
                       mgr=managers.client_contact(uid), mgr_btn=i18n.t(lang, "post_mgr_btn"), close=i18n.t(lang, "close_btn"))
    link = core.channel_link_get(uid, chat)
    if not link:
        hours = getattr(config, "CLIENT_CHANNEL_LINK_HOURS", 24)
        try:
            inv = _tg("createChatInviteLink", chat_id=chat, name=f"client {uid}"[:32], creates_join_request=True,
                      expire_date=int((_dt.now(_tz.utc) + _td(hours=hours)).timestamp()))
        except Exception as e:  # noqa: BLE001
            app.logger.warning("Канал (мини-апп): не удалось создать ссылку для %s: %s", uid, e)
            return jsonify(ok=False, msg=i18n.t(lang, "channel_error"))
        link = inv["invite_link"]
        core.channel_link_add(link, uid, chat, core.now() + _td(hours=hours))
    return jsonify(ok=True, status="link", link=link, msg=i18n.t(lang, "channel_link"), btn=i18n.t(lang, "channel_btn"))


@app.post("/api/sellers")
@need_user(admin=True)
def api_sellers(uid, data):
    """Продавцы BILLZ ↔ сотрудники: список с предложениями системы; action=save {links: {имя BILLZ: ID}}."""
    ok, msg = True, ""
    if data.get("action") == "save":
        ok, msg = sellers.save(data.get("links") or {})
    elif data.get("action") == "refresh":
        ok, msg = sellers.refresh_week()
    elif data.get("action") == "save_emp":
        ok, msg = sellers.save_by_employee(data.get("links") or {})
    if data.get("view") == "billz":  # список реальных продавцов BILLZ для кнопки выбора
        return jsonify(ok=True, emps=sellers.by_employee(), **sellers.billz_names())
    if data.get("view") == "emp":  # связь без продаж: сотрудник → как записан в BILLZ
        return jsonify(ok=ok, msg=msg, emps=sellers.by_employee())
    return jsonify(ok=ok, msg=msg, items=sellers.overview(), diag=sellers.diagnose(),
                   team=[{"id": e, "name": core.name(e), "role": core.employee(e).get("role", "")} for e in config.EMPLOYEES],
                   mirror=(core.flag_json("billz_mirror") or {}).get("at", ""))


@app.post("/api/followup")
@need_user(admin=True)
def api_followup(uid, data):
    """Обратная связь после покупки: статус, предпросмотр (preview), режим (mode = test / live)."""
    a, ok, msg, text = data.get("action"), True, "", ""
    if a == "mode":
        ok, msg = followup.set_mode(str(data.get("mode") or "test"))
    elif a == "preview":
        text = followup.preview_now()
    elif a == "now":
        ok, msg = followup.run_now()
    elif a == "test":  # отметить / снять тестового клиента
        ok, msg = followup.mark_test(str(data.get("key") or ""), str(data.get("name") or ""), bool(data.get("on")))
    return jsonify(ok=ok, msg=msg, text=text, clients=followup.recent_clients(), **followup.status())


@app.post("/api/direct_message")
@need_user(admin=True)
def api_direct_message(uid, data):
    """Личное сообщение одному человеку в бот: клиенту — через бот клиентов, сотруднику — через бот сотрудников.
    {name} / {ism} — подставится имя."""
    to, kind = int(data.get("to") or 0), data.get("kind")
    text = str(data.get("text") or "").strip()[:4000]
    if not to or not text:
        return jsonify(ok=False, msg="Напишите сообщение.")
    with core.db() as c:
        if kind == "client":
            cl = core.get_client(to)
            if not cl:
                return jsonify(ok=False, msg="Клиент не найден в боте — написать ему нельзя.")
            first = core.client_first_name(cl) or ""
            text = text.replace("{name}", first).replace("{ism}", first).replace("{имя}", first)
            c.execute("INSERT INTO outbox(chat_id, text, via) VALUES(?, ?, 'client')", (to, text))
        else:
            if not core.employee(to):
                return jsonify(ok=False, msg="Сотрудник не найден.")
            first = core.name(to).split()[0]
            text = text.replace("{name}", first).replace("{ism}", first).replace("{имя}", first)
            core.notify(c, to, text)
    return jsonify(ok=True, msg="✉️ Сообщение отправлено в бот")


@app.post("/api/cancel_late_fines")
@need_user(admin=True)
def api_cancel_late_fines(uid, data):
    """Отменить штрафы за опоздание за сегодня (например, бот не работал) и не выписывать новые сегодня."""
    ok, msg = core.cancel_late_fines()
    return jsonify(ok=ok, msg=msg)


@app.post("/api/admin_checkout")
@need_user(admin=True)
def api_admin_checkout(uid, data):
    """Руководитель закрывает смену сотрудника, который забыл нажать «Ушёл»."""
    ok, msg = core.admin_checkout(int(data.get("user_id") or 0), str(data.get("time") or ""))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/checkout")
@need_user(staff=True)
def api_checkout(uid, data):
    if "geo" in data:
        core.save_geo(uid, "out", data.get("geo"))
    ok, msg = core.check_out(uid)
    if ok:
        with core.db() as c:
            core.notify(c, uid, msg)  # «Уход отмечен» — и в чат бота
    return jsonify(ok=ok, msg=msg)


@app.post("/api/task_done")
@need_user(staff=True)
def api_task_done(uid, data):
    ok, msg = core.complete_task(int(data.get("id", 0)), uid)
    return jsonify(ok=ok, msg=msg)


# ---------- ERP: учёт продаж ----------

def ec_debt_left(uid, point_id=None) -> float:
    """«⏳ Ожидается из долгов»: сколько клиенты ещё должны (видимые сотруднику продажи текущей компании; выбран магазин — только его)."""
    import erp_clients
    try:
        return erp_clients.debts(uid, "open", f={"point": point_id} if point_id else None)["left"]
    except Exception:  # noqa: BLE001 — главная не должна ломаться из-за этого блока
        logging.exception("ERP: долги для главной")
        return 0


def _shop_guard(uid):
    if not shop.has_access(uid):
        return jsonify(ok=False, msg="Нет доступа к продажам — попросите руководителя выдать роль."), 403
    return None


@app.post("/api/shop/state")
@need_user(staff=True)
def api_shop_state(uid, data):
    bad = _shop_guard(uid)
    if bad:
        return bad
    me = shop.staff_row(uid)
    owner_view = me["role"] == "owner" or "settings" in me["perms"]
    source = "billz" if data.get("source") == "billz" and owner_view else "erp"
    args = (data.get("from") or None, data.get("to") or None)
    erp_rows = shop.sales_list(uid, *args, q=data.get("q") or "", point_id=data.get("point_id") or None)
    rows = shop.billz_sales_list(*args, q=data.get("q") or "", point_id=data.get("point_id") or None) if source == "billz" else erp_rows
    co = shop.company()
    res = {"me": {"id": uid, "role": me["role"], "role_title": shop.ROLES[me["role"]], "perms": me["perms"],
                  "ava_v": ava_version(uid), "team": bool(core.employee(uid) or core.is_admin(uid)),
                  "point_id": me.get("point_id"), "name": core.name(uid), "login": shop.my_login(uid),
                  "edit_sale": shop.can_edit_sale(uid)},
           "company": co, "companies": [{"id": x["id"], "title": x["title"]} for x in shop.companies(uid)],
           "settings": shop.settings(), "points": shop.points(), "pay_types": shop.pay_types(),
           "pay_kinds": shop.PAY_KINDS, "roles": shop.ROLES, "perm_titles": shop.PERMS,
           "client_cf": _client_cf(),
           "sellers": [{"id": s["id"], "name": s["name"], "point_id": s["point_id"]} for s in shop.staff_list()
                       if s["role"] != "none"] + [{"id": a, "name": core.name(a) + " (руководитель)", "point_id": None}
                                                  for a in config.ADMINS],
           "sales": rows, "summary": shop.summary(rows), "debt_left": ec_debt_left(uid, data.get("point_id") or None) if source == "erp" else 0, "drafts": shop.drafts(uid) if "sell" in me["perms"] else [],
           "billz_on": erp.enabled() and co == shop.billz_company(), "source": source, "owner_view": owner_view}
    try:  # прошлый период той же длины (главная: «↑ +12% к прошлому периоду»)
        from datetime import date as _d, timedelta as _td
        d0 = _d.fromisoformat(args[0] or core.now().strftime("%Y-%m-%d"))
        d1 = _d.fromisoformat(args[1] or args[0] or core.now().strftime("%Y-%m-%d"))
        n = max(1, (d1 - d0).days + 1)
        pa = ((d0 - _td(days=n)).isoformat(), (d0 - _td(days=1)).isoformat())
        prow = (shop.billz_sales_list(*pa, point_id=data.get("point_id") or None) if source == "billz"
                else shop.sales_list(uid, *pa, point_id=data.get("point_id") or None))
        ps = shop.summary(prow)
        res["prev"] = {"total": ps["total"], "count": ps["count"], "avg": ps["avg"], "from": pa[0], "to": pa[1]}
    except Exception:
        res["prev"] = None
    if "settings" in me["perms"]:
        import catalog
        res["fx"] = catalog.fx()
    if owner_view and erp.enabled() and co == shop.billz_company():  # сверка: BILLZ и наш учёт за тот же период и точку
        b = shop.summary(shop.billz_sales_list(*args, point_id=data.get("point_id") or None)) if source != "billz" else res["summary"]
        e = shop.summary(erp_rows)
        res["recon"] = {"billz_count": b["sales_n"], "billz_total": b["gross"], "erp_count": e["sales_n"], "erp_total": e["gross"],
                        "mirror": core.flag_json("billz_mirror") or {}}
    if me["role"] == "owner" or "settings" in me["perms"]:
        res["staff"] = shop.staff_list()
        if me["role"] == "owner":
            res["all_companies"] = shop.companies()
        res["promos"] = shop.promos()
    if me["role"] == "owner":  # замороженные бонусы размораживает только владелец
        res["bonuses"] = shop.bonuses_due()
    return jsonify(res)


@app.post("/api/shop/client")
@need_user(staff=True)
def api_shop_client(uid, data):
    bad = _shop_guard(uid)
    if bad:
        return bad
    if data.get("recent"):  # список под поиском: последние покупатели
        return jsonify(items=shop.recent_clients(uid))
    if data.get("q") is not None:  # гибкий поиск: часть номера или имя
        return jsonify(items=shop.search_clients(data.get("q")))
    return jsonify(shop.find_client(data.get("phone")))


@app.post("/api/shop/sale")
@need_user(staff=True)
def api_shop_sale(uid, data):
    bad = _shop_guard(uid)
    if bad:
        return bad
    lid = str(data.get("offline_id") or "").strip()[:40]
    if lid:  # R-Kassa офлайн: продажа, сохранённая на устройстве без интернета (docs/ERP.md, «R-Kassa офлайн»)
        with core.db() as c:
            r = c.execute("SELECT sale_id FROM shop_offline_sales WHERE lid=?", (lid,)).fetchone()
        if r:  # уже пришла раньше (ответ потерялся) — не задваиваем
            return jsonify(ok=True, msg="Уже отправлена", id=r[0], dup=True, receipt=request.host_url + "check/" + shop.sale_token(r[0]))
        data = dict(data, _offline_ts=data.get("offline_ts")) if not data.get("date") else dict(data)
    else:
        data = {k: v for k, v in data.items() if k != "_offline_ts"}
    ok, msg, sid = shop.create_sale(uid, data)
    if ok and lid:
        with core.db() as c:
            c.execute("INSERT OR IGNORE INTO shop_offline_sales(lid, sale_id, user_id, created_at) VALUES(?, ?, ?, ?)",
                      (lid, sid, uid, core.now().strftime(core.FMT)))
    return jsonify(ok=ok, msg=msg, id=sid, receipt=(request.host_url + "check/" + shop.sale_token(sid)) if ok else "")


@app.get("/erptest")
def erptest_page():
    """Мини-приложение тестового бота «XUPING Bonus TEST» (данные RADI ERP)."""
    import erp_testbot
    resp = app.response_class(erp_testbot.PAGE, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"  # Telegram (iPhone) хранил старую страницу
    return resp


@app.route("/slide/<token>.jpg")
def slide_image(token):
    import erp_slides
    p = erp_slides.path(token)
    if not p:
        abort(404)
    resp = send_file(p, mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.post("/api/erptest/lang")
def api_erptest_lang():
    import erp_testbot
    body = request.get_json(silent=True) or {}
    uid, main = erp_testbot.check_any(body.get("initData") or "")
    if not uid:
        return jsonify(ok=False), 403
    return jsonify(ok=erp_testbot.set_lang(uid, body.get("lang"), main))


@app.post("/api/shop/slides")
@need_user(staff=True)
def api_shop_slides(uid, data):
    """ERP: слайдер рекламы (Меню → Слайдер рекламы) — только владелец / «Настройки ERP»."""
    import erp_slides
    if not shop.can(uid, "settings"):
        return jsonify(ok=False, msg="Только для владельца."), 403
    a = data.get("action") or "list"
    if a == "add":
        raw = str(data.get("image", ""))
        raw = raw.split(",", 1)[1] if "," in raw else raw
        try:
            img = base64.b64decode(raw, validate=True)
        except Exception:  # noqa: BLE001
            img = b""
        ok, msg = erp_slides.add(img, data.get("link") or "")
        return jsonify(ok=ok, msg=msg, items=erp_slides.slides())
    if a == "update":
        ok, msg = erp_slides.update(int(data.get("id") or 0), data)
        return jsonify(ok=ok, msg=msg, items=erp_slides.slides())
    return jsonify(ok=True, items=erp_slides.slides())


def _client_cf() -> dict:
    """4 поля клиента (город, тип магазина, чей клиент, тип оплаты) и их списки значений."""
    import erp_clients
    try:
        return {"keys": erp_clients.CF_KEYS, "opts": erp_clients.cf_opts()}
    except Exception:  # noqa: BLE001
        logging.exception("поля клиента")
        return {"keys": [], "opts": {}}


@app.post("/api/erptest/exch")
def api_erptest_exch():
    """Кабинет клиента (ERP): «🔁 Обмен» — после предупреждения списать 1 обмен и показать QR (только в пятницу)."""
    import erp_testbot
    uid, main = erp_testbot.check_any((request.get_json(silent=True) or {}).get("initData") or "")
    if not uid:
        return jsonify(ok=False), 403
    ok, key, state = erp_testbot.exch_burn(uid, main, (request.get_json(silent=True) or {}).get("sale_id"))
    return jsonify(ok=ok, key=key, state=state)


@app.post("/api/erptest/me")
def api_erptest_me():
    import erp_testbot
    uid, main = erp_testbot.check_any((request.get_json(silent=True) or {}).get("initData") or "")
    if not uid:
        return jsonify(ok=False, msg="Откройте через бот"), 403
    res = erp_testbot.me_data(uid, main)
    if main and res.get("linked"):  # XUPING Bonus «пробно из ERP»: как в кабинете XUPING Bonus — фото, Канал, Квитанции, Новости
        lang = i18n.lang_of((core.get_client(uid) or {}).get("lang"))
        res.update(uid=uid, ava_v=ava_version(uid), receipts=receipts.count_for_client(uid), news=core.news_list(10, lang),
                   channel=i18n.t(lang, "btn_channel") if _channel_on() else "")
    return jsonify(res)


@app.post("/api/shop/clients")
@need_user(staff=True)
def api_shop_clients(uid, data):
    """ERP: клиенты, долги, погашения, отчёты (Меню → Клиенты / Долги клиентов / Отчёт)."""
    import erp_clients as ec
    bad = _shop_guard(uid)
    if bad:
        return bad
    a = data.get("action") or "list"
    if a == "list":
        return jsonify(ec.clients(uid, data.get("q") or "", int(data.get("offset") or 0), mine=bool(data.get("mine")),
                                   flt=data.get("flt") if isinstance(data.get("flt"), dict) else None))
    if a == "get":
        r = ec.client(uid, int(data.get("id") or 0))
        return jsonify(r) if r else (jsonify(ok=False, msg="Клиент не найден."), 404)
    if a == "inst_add":  # «Рассрочки» → добавить вручную (дата, продавец, договор; бонус по умолчанию 29%, замороженный)
        ok, msg = ec.add_installment(uid, int(data.get("id") or 0), data)
        return jsonify(ok=ok, msg=msg)
    if a in ("inst_frozen", "inst_contract"):  # договор: «❄︎ Бонус» (замороженный, 210 дней) и «📄 Номер договора» — только руководитель
        import exchanges
        ok, msg = (exchanges.set_frozen(uid, int(data.get("sale_id") or 0), data.get("amount")) if a == "inst_frozen"
                   else exchanges.set_contract(uid, int(data.get("sale_id") or 0), data.get("contract")))
        return jsonify(ok=ok, msg=msg)
    if a in ("inst_exch", "inst_bonus"):  # договор: обмены (всего / использовано), «Бонус получен» — только руководитель
        import exchanges
        ok, msg = (exchanges.set_exch(uid, int(data.get("sale_id") or 0), data.get("total"), data.get("used")) if a == "inst_exch"
                   else exchanges.set_bonus_got(uid, int(data.get("sale_id") or 0), bool(data.get("on"))))
        return jsonify(ok=ok, msg=msg)
    if a in ("exch_check", "exch_done"):  # «🔁 Обмен по QR»: продавец сканирует QR клиента / вводит код
        import exchanges
        if a == "exch_check":
            ok, msg, info = exchanges.check(uid, data.get("code"))
            return jsonify(ok=ok, msg=msg, info=info)
        ok, msg = exchanges.done(uid, int(data.get("xid") or 0))
        return jsonify(ok=ok, msg=msg)
    if a == "save":
        ok, msg, cid = ec.save_client(uid, data)
        return jsonify(ok=ok, msg=msg, id=cid)
    if a in ("note_add", "note_del"):  # заметки о клиенте — вкладка «Заметки»
        ok, msg = (ec.add_note(uid, int(data.get("id") or 0), data.get("text")) if a == "note_add"
                   else ec.delete_note(uid, int(data.get("nid") or 0)))
        return jsonify(ok=ok, msg=msg)
    if a == "points":  # баланс баллов: поставить сумму / прибавить-отнять
        ok, msg = ec.set_points(uid, int(data.get("id") or 0), data.get("mode") or "add", data.get("value"), data.get("reason") or "")
        return jsonify(ok=ok, msg=msg)
    if a == "pct":
        ok, msg = ec.set_pct(uid, int(data.get("id") or 0), data.get("value"))
        return jsonify(ok=ok, msg=msg)
    if a == "frozen":  # замороженный бонус: изменить сумму / отменить
        ok, msg = ec.frozen_edit(uid, int(data.get("bonus_id") or 0), data.get("op") or "", data.get("amount"), data.get("reason") or "")
        return jsonify(ok=ok, msg=msg)
    if a == "bfix_plan":  # «🧊 Исправить бонус»: все договоры клиента — что будет сделано
        import bonus_fix
        if not shop.can(uid, "bonus_edit"):
            return jsonify(ok=False, msg="Исправлять бонусы может только владелец."), 403
        return jsonify(ok=True, **bonus_fix.client_plan(int(data.get("id") or 0)))
    if a in ("bfix_all", "bfix_all_run"):  # ERP → Бонусы → «Разобрать все продажи по заметкам BILLZ»
        import bonus_fix
        if not shop.can(uid, "bonus_edit"):
            return jsonify(ok=False, msg="Исправлять бонусы может только владелец."), 403
        if a == "bfix_all":
            return jsonify(ok=True, **bonus_fix.all_plan())
        ok, msg = bonus_fix.all_run(uid, data.get("picks") or [])
        return jsonify(ok=ok, msg=msg)
    if a == "bfix_run":
        import bonus_fix
        ok, msg = bonus_fix.client_run(uid, int(data.get("id") or 0), data.get("picks") or [])
        return jsonify(ok=ok, msg=msg)
    if a == "delete":
        ok, msg = ec.delete_client(uid, int(data.get("id") or 0))
        return jsonify(ok=ok, msg=msg)
    if a == "trial":  # XUPING Bonus «пробно из ERP» — только владелец
        ok, msg = ec.set_trial(uid, int(data.get("id") or 0), bool(data.get("on")))
        return jsonify(ok=ok, msg=msg)
    if a == "tier":  # статус Bronza / Silver / Gold — один и в ERP, и в боте XUPING Bonus, и в кабинете (только владелец)
        # решение владельца: статус меняется только по подписке на каналы Silver / Gold (subs.py), вручную в ERP — нет
        return jsonify(ok=False, msg="Статус меняется сам — по подписке на каналы Silver / Gold.")
    if a == "debt_stats":
        return jsonify(ec.debt_stats(uid, data.get("f") or None, data.get("q") or ""))
    if a == "debts":
        return jsonify(ec.debts(uid, data.get("filter") or "all", data.get("q") or "", data.get("offset") or 0, data.get("limit") or 300,
                                data.get("f") or None))
    if a == "repayments":
        return jsonify(ec.repayments(uid, data.get("from") or None, data.get("to") or None))
    if a == "repay":
        ok, msg = ec.repay(uid, data)
        return jsonify(ok=ok, msg=msg)
    if a == "debt_card":
        return jsonify(ec.debt_card(uid, int(data.get("sale_id") or 0)))
    if a == "due":
        ok, msg = ec.set_due(uid, int(data.get("sale_id") or 0), data.get("due") or "")
        return jsonify(ok=ok, msg=msg)
    if a == "report":
        return jsonify(ec.report(uid, data.get("kind") or "svod", data.get("from") or None, data.get("to") or None,
                                 data.get("point_id") or None))
    return jsonify(ok=False, msg="Неизвестное действие"), 400


@app.post("/api/shop/sale_delete")
@need_user(staff=True)
def api_shop_sale_delete(uid, data):
    """ERP: удалить продажу (владелец или право «Удалять продажи»); список удалённых."""
    bad = _shop_guard(uid)
    if bad:
        return bad
    if data.get("action") == "list":
        return jsonify(ok=True, items=shop.deleted_sales(uid))
    ok, msg = shop.delete_sale(uid, int(data.get("id") or 0), data.get("reason") or "")
    return jsonify(ok=ok, msg=msg)


@app.post("/api/shop/sale_edit")
@need_user(staff=True)
def api_shop_sale_edit(uid, data):
    """ERP: продажа — ссылка на чек (кто видит продажу) / редактирование (только руководитель)."""
    bad = _shop_guard(uid)
    if bad:
        return bad
    sid = int(data.get("id") or 0)
    if data.get("action") == "receipt":
        tok = shop.receipt_link_token(sid, uid)
        return jsonify(ok=bool(tok), url=(request.host_url + "check/" + tok) if tok else "", msg="" if tok else "Продажа не найдена")
    ok, msg = shop.edit_sale(uid, sid, data)
    return jsonify(ok=ok, msg=msg)


@app.post("/api/shop/promo")
@need_user(staff=True)
def api_shop_promo(uid, data):
    """Кассир проверяет промокод; владелец (права «settings») — создаёт / меняет / удаляет."""
    bad = _shop_guard(uid)
    if bad:
        return bad
    if data.get("action") == "check":
        p, why = shop.check_promo(data.get("code"))
        return jsonify(ok=bool(p), msg=why or "", promo={"code": p["code"], "mode": p["mode"], "value": p["value"]} if p else None)
    if not shop.can(uid, "settings"):
        return jsonify(ok=False, msg="Промокоды создаёт владелец.")
    if data.get("action") == "list":
        return jsonify(ok=True, items=shop.promos())
    ok, msg = shop.save_promo(data)
    return jsonify(ok=ok, msg=msg, items=shop.promos())


@app.route("/check/<token>")
def sale_check(token):
    """Чек продажи ERP для клиента (ссылка — в «Поделиться чеком»)."""
    from html import escape as h
    d = shop.receipt(token)
    if not d:
        return "Чек не найден", 404
    m = lambda v: f"{(v or 0):,.0f}".replace(",", " ")
    when = d["created_at"][8:10] + "." + d["created_at"][5:7] + "." + d["created_at"][:4] + " " + d["created_at"][11:16]
    items = "".join(f"<tr><td>{h(i['name'])}<br><small>{h(i['sku'] or '')} {h(i['barcode'] or '')}</small></td>"
                    f"<td class=r>{m(i['qty'])} × {m(i['price'])}</td></tr>" for i in d["items"])
    free = d["amount"] - sum(i["price"] * i["qty"] for i in d["items"])
    if free > 0.5:
        items += f"<tr><td>{'Произвольная сумма' if d['items'] else 'Покупка'}</td><td class=r>{m(free)}</td></tr>"
    auto_print = "<script>addEventListener('load',()=>setTimeout(print,300))</script>" if request.args.get("print") else ""
    rows = [("Сумма", m(d["amount"]))]
    if d["discount"]:
        rows.append(("Скидка" + (f" ({h(d['promo'])})" if d.get("promo") else ""), "−" + m(d["discount"])))
    if d["points_spent"]:
        rows.append(("Оплачено баллами", "−" + m(d["points_spent"])))
    rows += [(h(p["title"] or "Оплата"), m(p["amount"])) for p in d["pays"]]
    if d.get("contract"):
        rows.append(("Договор", "№" + h(d["contract"])))
    if shop.settings()["client_live"]:  # баллы ERP клиенту — только когда ERP основной (пока основной — BILLZ)
        if d["loyalty_amount"]:
            rows.append(("Начислено баллов", "+" + m(d["loyalty_amount"])))
        if d["bonus_amount"]:
            rows.append(("Бонус" + (" (с замороженным на 7 мес.)" if d["bonus_frozen"] else ""), "+" + m(d["bonus_amount"])))
        rows.append(("Баланс баллов", m(d["balance"])))
    tot = d["amount"] - (d["discount"] or 0)
    page = f"""<!DOCTYPE html><html lang=ru><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Чек №{d['id']} · RADI &amp; CO.</title><style>
body{{margin:0;background:#eee;font-family:-apple-system,Segoe UI,Roboto,sans-serif;color:#111}}
.c{{max-width:380px;margin:16px auto;background:#fff;padding:22px 20px;border-radius:14px;box-shadow:0 4px 20px rgba(0,0,0,.08)}}
h1{{text-align:center;font-size:22px;letter-spacing:4px;margin:0}} .s{{text-align:center;color:#666;font-size:13px;margin:4px 0 14px}}
table{{width:100%;border-collapse:collapse;font-size:14px}} td{{padding:7px 0;border-top:1px dashed #ccc;vertical-align:top}}
.r{{text-align:right;white-space:nowrap;padding-left:10px}} small{{color:#888}} .t{{font-size:20px;font-weight:800}}
.p{{text-align:center;margin-top:16px}} button{{padding:12px 22px;border:0;border-radius:12px;background:#8b5cf6;color:#fff;font-size:15px}}
@media print{{.p{{display:none}} body{{background:#fff}} .c{{box-shadow:none}}}}</style></head><body><div class=c>
<h1>RADI &amp; CO.</h1><div class=s>{h(d['point'] or '')}{(' · ' + h(d['address'])) if d.get('address') else ''}</div>
<table><tr><td>Чек №{d['id']}</td><td class=r>{when}</td></tr>
<tr><td>Клиент</td><td class=r>{h(d['client_name'] or '')} {h(d['client_phone'] or '')}</td></tr>
{f"<tr><td>Продавец</td><td class=r>{h(d['seller'])}</td></tr>" if d['seller'] else ''}
{items}
<tr><td class=t>Итого</td><td class="r t">{m(tot)} UZS</td></tr>
{''.join(f"<tr><td>{k}</td><td class=r>{v}</td></tr>" for k, v in rows)}
</table><div class=s style="margin-top:14px">Спасибо за покупку! · Xaridingiz uchun rahmat!</div>
<div class=p><button onclick="print()">🖨 Печать / Сохранить PDF</button></div></div>{auto_print}</body></html>"""
    return page


@app.post("/api/shop/catalog")
@need_user(staff=True)
def api_shop_catalog(uid, data):
    """ERP: каталог товаров (копия BILLZ) — поиск по названию, артикулу, штрихкоду."""
    bad = _shop_guard(uid)
    if bad:
        return bad
    import catalog
    try:
        off = max(0, int(data.get("offset") or 0))
    except (TypeError, ValueError):
        off = 0
    act = data.get("action")
    if act in ("save", "add_stock"):  # правка товара — только у нас (BILLZ не меняется)
        if not shop.can(uid, "products"):
            return jsonify(ok=False, msg="Изменять товары может только владелец (или кому он дал доступ в Настройках)."), 403
        ok, msg = (catalog.save(uid, str(data.get("id") or ""), data) if act == "save"
                   else catalog.add_stock(uid, str(data.get("id") or ""), data.get("shop"), data.get("qty")))
        return jsonify(ok=ok, msg=msg, item=catalog.full(str(data.get("id") or "")) if ok else None)
    if act == "full":  # карточка товара: история, цены и остатки по магазинам
        it = catalog.full(str(data.get("id") or ""), with_supply=shop.can(uid, "products"))
        if it:
            it["can_edit"] = shop.can(uid, "products")
        return jsonify(it) if it else (jsonify(ok=False, msg="Товар не найден."), 404)
    if data.get("id"):  # один товар — панель справа на компьютере
        it = catalog.detail(data["id"])
        if it and shop.staff_row(uid).get("role") != "owner":
            it.pop("supply", None)  # цену поставки видит только владелец
        return jsonify(it) if it else (jsonify(ok=False, msg="Товар не найден."), 404)
    point = data.get("point_id") or shop.staff_row(uid).get("point_id")
    lim = 50 if data.get("desk") else 30
    return jsonify(catalog.search(data.get("q"), data.get("only") or "all", off, lim, point))


@app.post("/api/shop/billz_import")
@need_user(staff=True)
def api_shop_billz_import(uid, data):
    """ERP: перенос из BILLZ (только владелец) — скачать, связать магазины с филиалами, разложить, отменить."""
    if shop.staff_row(uid).get("role") != "owner":
        return jsonify(ok=False, msg="Перенос из BILLZ — только владелец."), 403
    import billz_import as bi
    import savdo_erp
    cid = savdo_erp.company_id()
    act = data.get("action") or "status"
    ok, msg = True, ""
    if act == "download":
        ok, msg = bi.start_download(bool(data.get("full")))
    elif act == "set_shop":
        ok, msg = bi.set_shop(cid, str(data.get("shop_id") or ""), data.get("point_id"))
    elif act == "apply":
        ok, msg = bi.apply(uid)
    elif act == "undo":
        ok, msg = bi.undo(uid)
    elif act == "remind":
        core.flag_json("billz_debt_remind", bool(data.get("on")))
        msg = "🔔 Напоминания по долгам из BILLZ включены" if data.get("on") else "🔕 Напоминания по долгам из BILLZ выключены"
    with core.db() as c:
        pts = [dict(r) for r in c.execute("SELECT id, title FROM shop_points WHERE company_id=? ORDER BY title", (cid,))]
    return jsonify(ok=ok, msg=msg, status=bi.status(), shops=bi.shops_map(cid), points=pts,
                   remind=bool(core.flag_json("billz_debt_remind")), billz_on=erp.enabled())


@app.post("/api/shop/draft")
@need_user(staff=True)
def api_shop_draft(uid, data):
    if data.get("action") == "delete":
        ok, msg = shop.delete_draft(uid, int(data.get("id") or 0))
        return jsonify(ok=ok, msg=msg)
    ok, msg, did = shop.save_draft(uid, data.get("data") or {}, data.get("id"))
    return jsonify(ok=ok, msg=msg, id=did)


@app.post("/api/shop/unfreeze")
@need_user(staff=True)
def api_shop_unfreeze(uid, data):
    ok, msg = shop.unfreeze(uid, int(data.get("id") or 0))
    return jsonify(ok=ok, msg=msg)


def _company_action(uid, act, data):
    """Страница компании (владелец): данные, сотрудники с доступами, филиалы — для компании company_id."""
    if act == "company_get":
        co = next((x for x in shop.companies() if x["id"] == shop.company()), None)
        if not co:
            return jsonify(ok=False, msg="Компания не найдена."), 404
        staff = [x for x in shop.staff_list() if x["role"] != "none"]
        return jsonify(ok=True, company=dict(co, billz=shop.billz_company() == co["id"]), points=shop.points(), staff=staff,
                       team=[{"id": e, "name": core.name(e), "role": core.employee(e).get("role", "")} for e in config.EMPLOYEES], roles=shop.ROLES, perm_titles=shop.PERMS,
                       billz_on=erp.enabled())
    if act == "point":
        ok, msg = shop.save_point(data.get("id"), data.get("title"), data.get("address"), data.get("active", True))
    else:
        ok, msg = shop.set_staff(uid, int(data.get("user_id") or 0), data.get("role"), data.get("point_id"), data.get("kpi_pct"),
                                 data.get("senior_id"), data.get("senior_pct"), data.get("perms"))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/shop/me")
@need_user(staff=True)
def api_shop_me(uid, data):
    """ERP: свои настройки сотрудника — сменить пароль (любой сотрудник с входом по паролю)."""
    bad = _shop_guard(uid)
    if bad:
        return bad
    if data.get("action") == "password":
        ok, msg = shop.change_my_password(uid, data.get("old"), data.get("new"))
        return jsonify(ok=ok, msg=msg)
    return jsonify(ok=False, msg="Неизвестное действие.")


@app.post("/api/shop/settings")
@need_user(staff=True)
def api_shop_settings(uid, data):
    if not shop.can(uid, "settings"):
        return jsonify(ok=False, msg="Нет права менять настройки ERP.")
    act = data.get("action")
    owner = shop.staff_row(uid).get("role") == "owner"
    if act in ("company", "company_get", "staff", "point", "billz_company") and not owner:  # доступы и компании — только владелец
        return jsonify(ok=False, msg="Компании, филиалы и доступы сотрудников меняет только владелец.")
    if act in ("company_get", "staff", "point") and data.get("company_id"):
        with shop.company_ctx(int(data["company_id"])):
            return _company_action(uid, act, data)
    if act in ("cf_get", "cf_set"):  # «🗂 Поля клиента» — только владелец
        import erp_clients
        if not owner:
            return jsonify(ok=False, msg="Только владелец.")
        ok, msg = (True, "") if act == "cf_get" else erp_clients.cf_settings(uid, data)
        return jsonify(ok=ok, msg=msg, **_client_cf(), unsorted=erp_clients.cf_unsorted())
    if act in ("exch_days", "exch_days_get"):  # «🔁 Дни обмена» (по умолчанию пятница) — только владелец
        import exchanges
        if act == "exch_days_get":
            return jsonify(ok=True, days=exchanges.days())
        ok, msg = exchanges.set_days(uid, data.get("days") or [])
        return jsonify(ok=ok, msg=msg, days=exchanges.days())
    if act in ("trial_all", "trial_all_get"):  # «Перевести всех клиентов XUPING в XUPING Bonus из ERP» — только владелец
        import erp_testbot
        if not owner:
            return jsonify(ok=False, msg="Только владелец.")
        if act == "trial_all_get":
            return jsonify(ok=True, **erp_testbot.all_stats())
        n = erp_testbot.set_all(bool(data.get("on")))
        return jsonify(ok=True, msg=(f"✅ Все клиенты XUPING — из ERP (переведено {n})" if data.get("on")
                                     else f"↩️ Клиенты XUPING снова из BILLZ (вернул {n}; включённые вручную — остались)"), **erp_testbot.all_stats())
    if act == "billz_company":
        shop.set_billz_company(int(data.get("id") or 0))
        return jsonify(ok=True, msg="BILLZ подключён к этой компании" if data.get("id") else "BILLZ отключён")
    if act == "settings":
        ok, msg = shop.save_settings(data)
    elif act == "fx":  # курсы валют (для цены прихода в товарах)
        import catalog
        try:
            rates = {k: float(str(data.get(k) or 0).replace(" ", "").replace(",", ".")) for k in ("USD", "CNY")}
        except ValueError:
            return jsonify(ok=False, msg="Проверьте курс.")
        core.flag_json(catalog.FX_FLAG, dict(catalog.fx(), **{k: v for k, v in rates.items() if v > 0}))
        ok, msg = True, "💱 Курсы сохранены"
    elif act == "point":
        ok, msg = shop.save_point(data.get("id"), data.get("title"), data.get("address"), data.get("active", True))
    elif act == "pay_types":  # Настройки → «💳 Типы оплаты»: все строки одной кнопкой «Сохранить»
        items = [x for x in (data.get("items") or []) if isinstance(x, dict)]
        bad = [x for x in items if not str(x.get("title") or "").strip()]
        if bad:
            ok, msg = False, "У каждого типа оплаты должно быть название."
        else:
            for x in items:
                shop.save_pay_type(x.get("id"), x.get("title"), x.get("icon"), x.get("kind"), x.get("active", True))
            ok, msg = True, f"✅ Типы оплаты сохранены ({len(items)})"
    elif act == "pay_type":
        ok, msg = shop.save_pay_type(data.get("id"), data.get("title"), data.get("icon"), data.get("kind"), data.get("active", True))
    elif act == "company":
        if not (shop.staff_row(uid).get("role") == "owner"):
            return jsonify(ok=False, msg="Компании меняет только владелец.")
        ok, msg = shop.save_company(data.get("id"), data.get("title"), data.get("active", True))
    elif act in ("import_billz", "mirror_billz", "catalog_sync") and shop.company() != shop.billz_company():
        ok, msg = False, "BILLZ подключён к другой компании."
    elif act == "import_billz":
        ok, msg = shop.import_from_billz()
    elif act == "mirror_billz":
        try:
            n = erp.mirror_sales(str(data.get("from") or core.now().strftime("%Y-%m-%d"))[:10],
                                 str(data.get("to") or data.get("from") or core.now().strftime("%Y-%m-%d"))[:10])
            ok, msg = True, f"🅱️ Из BILLZ загружено транзакций: {n}"
        except erp.BillzError as e:
            ok, msg = False, f"Не удалось загрузить продажи из BILLZ: {e}"
    elif act == "catalog_sync":
        import catalog
        if catalog.start_full():
            ok, msg = True, "📦 Загрузка каталога из BILLZ началась — идёт в фоне (долго: товаров много). Прогресс — в «Каталоге»."
        else:
            ok, msg = False, "Загрузка уже идёт или BILLZ не подключён."
    elif act == "login":
        if not (shop.staff_row(uid).get("role") == "owner"):
            return jsonify(ok=False, msg="Логины и пароли задаёт только владелец.")
        ok, msg = shop.set_login(int(data.get("user_id") or 0), data.get("login"), data.get("password"))
    elif act == "staff":
        ok, msg = shop.set_staff(uid, int(data.get("user_id") or 0), data.get("role"), data.get("point_id"), data.get("kpi_pct"),
                                 data.get("senior_id"), data.get("senior_pct"), data.get("perms"))
    else:
        ok, msg = False, "Неизвестное действие."
    return jsonify(ok=ok, msg=msg)


@app.post("/api/my_task")
@need_user(staff=True)
def api_my_task(uid, data):
    """Сотрудник: своя задача на сегодня/завтра (action=add) или удалить свою (action=delete)."""
    if data.get("action") == "delete":
        ok, msg = core.delete_self_task(uid, int(data.get("id") or 0))
    else:
        ok, msg = core.add_self_task(uid, data.get("title"), str(data.get("day") or "today"))
    return jsonify(ok=ok, msg=msg)


def can_assign(uid) -> bool:
    return core.is_admin(uid) or uid in getattr(config, "TASK_ASSIGNERS", [])


@app.post("/api/add_task")
@need_user(staff=True)
def api_add_task(uid, data):
    """Задача одному или сразу нескольким сотрудникам (user_ids) — каждому своя.
    Ставят руководитель и сотрудники из TASK_ASSIGNERS."""
    if not can_assign(uid):
        return jsonify(ok=False, msg="Нет доступа: ставить задачи может руководитель."), 403
    raw = data.get("user_ids") or ([data.get("user_id")] if data.get("user_id") else [])
    targets = []
    for t in raw:
        try:
            t = int(t)
        except (TypeError, ValueError):
            continue
        if core.employee(t) and t not in targets:
            targets.append(t)
    title = str(data.get("title", "")).strip()
    if not targets or not title:
        return jsonify(ok=False, msg="Выберите сотрудников и введите задачу.")
    repeat = str(data.get("repeat") or "once")
    pen = None  # штраф, привязанный к задаче: выпишется, если её вернут как невыполненную
    pk = str((data.get("pen") or {}).get("kind") or "")
    if pk in ("nopeni", "peni"):
        pa = str((data.get("pen") or {}).get("amount") or "").strip()
        if pk == "peni" and not core._digits(pa):
            return jsonify(ok=False, msg="Для штрафа «с пеней» укажите сумму.")
        if repeat in ("daily", "weekly"):
            return jsonify(ok=False, msg="Штраф пока можно привязать только к разовой задаче.")
        pen = (pk, pa)
    if repeat in ("daily", "weekly"):  # повторяющаяся: каждый рабочий день / каждую неделю
        results = [core.add_recurring(t, title, repeat, data.get("weekday")) for t in targets]
        if not all(ok for ok, _ in results):
            return jsonify(ok=False, msg=next(m for ok, m in results if not ok))
        if len(targets) == 1:
            return jsonify(ok=True, msg=results[0][1])
        when = "каждый рабочий день" if repeat == "daily" else "каждую неделю"
        return jsonify(ok=True, msg=f"🔁 Задача {when} поставлена {len(targets)} сотрудникам: " +
                                    ", ".join(core.name(t) for t in targets))
    for t in targets:
        core.add_task(t, title, by=uid, pen=pen)
    who = ", ".join(core.name(t) for t in targets)
    if not core.is_admin(uid):  # руководителю — кто кому что поставил
        with core.db() as c:
            core.notify_admins(c, f"📌 {core.name(uid)} поставил(а) задачу «{title}»: {who}")
    return jsonify(ok=True, msg="Задача поставлена: " + who)


@app.post("/api/crm/chats")
@need_user(admin=True)
def api_crm_chats(uid, data):
    """CRM: рабочие аккаунты и список чатов (поиск, фильтры: waiting / closing / deleted)."""
    return jsonify(ok=True, accounts=crm.accounts(),
                   chats=crm.chats(str(data.get("account") or ""), str(data.get("q") or ""), str(data.get("only") or "")))


@app.post("/api/crm/messages")
@need_user(admin=True)
def api_crm_messages(uid, data):
    return jsonify(ok=True, **crm.messages(str(data.get("conn") or ""), int(data.get("chat") or 0), int(data.get("before") or 0)))


@app.post("/api/crm/send")
@need_user(admin=True)
def api_crm_send(uid, data):
    """Ответ клиенту из CRM: текст и/или фото (base64) — от имени рабочего аккаунта."""
    photo = b""
    raw = str(data.get("photo") or "")
    if raw:
        try:
            photo = base64.b64decode(raw.split(",", 1)[-1], validate=True)
        except Exception:  # noqa: BLE001
            return jsonify(ok=False, msg="Фото не загрузилось, выберите ещё раз.")
    ok, msg = crm.send(uid, str(data.get("conn") or ""), int(data.get("chat") or 0), str(data.get("text") or ""), photo)
    return jsonify(ok=ok, msg=msg)


@app.post("/api/crm/voice")
@need_user(admin=True)
def api_crm_voice(uid, data):
    """Голосовое из CRM: запись из браузера (base64) → OGG/Opus → голосовое от рабочего аккаунта."""
    raw = str(data.get("audio") or "")
    mime = raw[5:raw.find(";")] if raw.startswith("data:") and ";" in raw else str(data.get("mime") or "")
    try:
        blob = base64.b64decode(raw.split(",", 1)[-1], validate=True)
    except Exception:  # noqa: BLE001
        return jsonify(ok=False, msg="Запись не загрузилась, попробуйте ещё раз.")
    if len(blob) > 20 * 1024 * 1024:
        return jsonify(ok=False, msg="Слишком длинная запись.")
    try:
        dur = float(data.get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0
    ok, msg = crm.send_voice(uid, str(data.get("conn") or ""), int(data.get("chat") or 0), blob, mime, dur)
    return jsonify(ok=ok, msg=msg)


@app.post("/api/crm/circle")
@need_user(admin=True)
def api_crm_circle(uid, data):
    """Кружок из CRM: видео из браузера (base64) → кружок Telegram от рабочего аккаунта."""
    raw = str(data.get("video") or "")
    mime = raw[5:raw.find(";")] if raw.startswith("data:") and ";" in raw else ""
    try:
        blob = base64.b64decode(raw.split(",", 1)[-1], validate=True)
    except Exception:  # noqa: BLE001
        return jsonify(ok=False, msg="Видео не загрузилось, запишите ещё раз.")
    if len(blob) > 40 * 1024 * 1024:
        return jsonify(ok=False, msg="Слишком большое видео.")
    try:
        dur = float(data.get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0
    ok, msg = crm.send_circle(uid, str(data.get("conn") or ""), int(data.get("chat") or 0), blob, mime, dur)
    return jsonify(ok=ok, msg=msg)


@app.post("/api/crm/info")
@need_user(admin=True)
def api_crm_info(uid, data):
    """Заметки и задачи по клиенту: action = note / del_note / task (иначе — просто прочитать)."""
    conn, chat, a = str(data.get("conn") or ""), int(data.get("chat") or 0), data.get("action")
    ok, msg = True, ""
    if a == "note":
        ok, msg = crm.add_note(uid, conn, chat, str(data.get("text") or ""))
    elif a == "del_note":
        ok, msg = crm.delete_note(int(data.get("id") or 0))
    elif a == "task":
        ok, msg = crm.add_task(uid, conn, chat, str(data.get("title") or ""), str(data.get("day") or "today"),
                               int(data.get("assignee") or 0))
    return jsonify(ok=ok, msg=msg, **crm.info(conn, chat))


@app.post("/api/crm/templates")
@need_user(admin=True)
def api_crm_templates(uid, data):
    a = data.get("action")
    if a == "save":
        ok, msg = crm.save_template(int(data.get("id") or 0), str(data.get("title") or ""), str(data.get("text") or ""))
    elif a == "delete":
        ok, msg = crm.delete_template(int(data.get("id") or 0))
    else:
        ok, msg = True, ""
    return jsonify(ok=ok, msg=msg, items=crm.templates())


@app.post("/api/crm/autoreplies")
@need_user(admin=True)
def api_crm_autoreplies(uid, data):
    """Автоответы по словам: action = save / toggle / delete / onoff / test (иначе — список)."""
    a, rid = data.get("action"), int(data.get("id") or 0)
    ok, msg, extra = True, "", {}
    if a == "save":
        ok, msg = autoreply.save(rid, str(data.get("words") or ""), str(data.get("text") or ""),
                                 list(data.get("accounts") or []), bool(data.get("enabled", True)))
    elif a == "toggle":
        ok, msg = autoreply.toggle(rid, bool(data.get("enabled")))
    elif a == "delete":
        ok, msg = autoreply.delete(rid)
    elif a == "onoff":
        autoreply.set_on(bool(data.get("on")))
        msg = "Автоответы включены ✅" if data.get("on") else "Автоответы выключены"
    elif a == "test":
        extra = autoreply.test(str(data.get("text") or ""))
    return jsonify(ok=ok, msg=msg, items=autoreply.rules(), accounts=autoreply.accounts(), on=autoreply.is_on(),
                   error=autoreply.last_error(), **extra)


@app.get("/crm/ava/<int:chat>")
def crm_ava(chat):
    """Фото профиля клиента (ссылка подписана сервером)."""
    path = crm.avatar(chat, request.args.get("s", ""))
    if not path:
        abort(404)
    return send_file(path, mimetype="image/jpeg", max_age=6 * 3600)


@app.get("/crm/media/<conn>/<int:chat>/<int:msg>")
def crm_media(conn, chat, msg):
    """Фото / видео / голосовые из переписки (ссылка подписана сервером — открывается только из CRM)."""
    try:
        path, mime = crm.media_file(conn, chat, msg, request.args.get("s", ""), request.args.get("f", ""))
    except Exception as e:  # noqa: BLE001
        app.logger.warning("CRM медиа %s/%s/%s: %s", conn, chat, msg, e)
        abort(404)
    if not path:
        abort(404)
    return send_file(path, mimetype=mime, max_age=86400)


@app.post("/api/kpi")
@need_user(admin=True)
def api_kpi(uid, data):
    """Касса и KPI сотрудника: тип продаж (save_type/delete_type), продажа (add/delete), «Оплачено» (pay)."""
    a, emp = data.get("action"), int(data.get("user_id") or 0)
    if a == "save_type":
        ok, msg = kpi.save_type(emp, str(data.get("name") or ""), data.get("pct"), int(data.get("id") or 0))
    elif a == "delete_type":
        ok, msg = kpi.delete_type(int(data.get("id") or 0))
    elif a == "add":
        ok, msg = kpi.add_sale(emp, int(data.get("type_id") or 0), data.get("amount"), str(data.get("day") or ""), uid)
    elif a == "delete":
        ok, msg = kpi.delete_sale(int(data.get("id") or 0))
    elif a == "pay":
        ok, msg = kpi.pay(emp, int(data.get("id") or 0))
    else:
        ok, msg = False, "Неизвестное действие."
    return jsonify(ok=ok, msg=msg)


@app.post("/api/pack")
@need_user(staff=True)
def api_pack(uid, data):
    """Упаковка: сотрудник — receive (получил) / finish (упаковал, брак с фото, отдал доставщику);
    руководитель — give / check / delete / photos."""
    import packing
    a, i = data.get("action"), int(data.get("id") or 0)
    if a == "receive":
        ok, msg = packing.receive(uid, i, data.get("hi"), data.get("lo"))
    elif a == "finish":
        ok, msg = packing.finish(uid, i, data.get("hi"), data.get("lo"), data.get("defects"), data.get("photos") or [])
    elif not core.is_admin(uid):
        return jsonify(error="Только для руководителя."), 403
    elif a == "give":
        ok, msg = packing.give(uid, int(data.get("user_id") or 0), data.get("hi"), data.get("lo"), data.get("note") or "")
    elif a == "delivered":
        ok, msg = packing.delivered(uid, i)
    elif a == "check":
        ok, msg = packing.check(uid, i, data.get("counted"))
    elif a == "delete":
        ok, msg = packing.delete(i)
    elif a == "photos":
        return jsonify(ok=True, photos=packing.photos(i))
    else:
        ok, msg = False, "Неизвестное действие."
    return jsonify(ok=ok, msg=msg)


@app.post("/api/emp_role")
@need_user(admin=True)
def api_emp_role(uid, data):
    if data.get("add") or data.get("remove"):  # список должностей
        ok, msg = core.edit_roles(str(data.get("add") or ""), str(data.get("remove") or ""))
        return jsonify(ok=ok, msg=msg)
    ok, msg = core.set_role(int(data.get("user_id") or 0), str(data.get("role") or ""))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/emp_link")
@need_user(admin=True)
def api_emp_link(uid, data):
    """Руководитель: ссылка менеджера для клиентов («👤 Мой менеджер» в XUPING Bonus)."""
    import managers
    ok, msg = managers.set_link(int(data.get("user_id") or 0), str(data.get("link") or ""))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/team_set")
@need_user(admin=True)
def api_team_set(uid, data):
    """CEO: состав команды лидера (отмеченные сотрудники)."""
    ok, msg = core.set_team(int(data.get("leader") or 0), data.get("members") or [])
    return jsonify(ok=ok, msg=msg)


def _team_tree(uid: int) -> dict:
    """Лидер и команда сотрудника — с аватарками и статусом «на месте» на сегодня."""
    t = core.my_team(uid)
    if t["members"]:
        st_by = {e["id"]: e for e in core.team()}

        def deco(n):
            e = st_by.get(n["id"], {})
            n.update(ava_v=ava_version(n["id"]), icon=e.get("icon", ""), status=e.get("status", ""))
            for k in n["team"]:
                deco(k)
        for n in t["members"]:
            deco(n)
    if t["lead"]:
        t["lead"]["ava_v"] = ava_version(t["lead"]["id"])
    return t


@app.post("/api/rest")
@need_user(admin=True)
def api_rest(uid, data):
    """Отдых сотрудника: отметить (action=mark) или отменить (action=undo)."""
    if data.get("action") == "undo":
        ok, msg = core.rest_undo(int(data.get("id") or 0))
    else:
        ok, msg = core.rest_add(int(data.get("user_id") or 0), str(data.get("day") or ""))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/earning")
@need_user(admin=True)
def api_earning(uid, data):
    """Заработок сотрудника: добавить (action=add) или удалить (action=delete) запись."""
    if data.get("action") == "delete":
        ok, msg = core.delete_earning(int(data.get("id") or 0))
    elif data.get("action") == "report":  # отчёт «ISH NATIJALARI»: предпросмотр с днями / отправка
        u = int(data.get("user_id") or 0)
        vals = {k: data.get(k) for k in ("days", "sales", "bonus", "prev_total", "prev_days") if k in data}
        if not data.get("send"):
            return jsonify(ok=True, report=core.report_form(u, str(data.get("key") or ""), vals))
        ok, msg = core.send_report(u, str(data.get("key") or ""), vals)
    elif data.get("action") == "slot":
        ok, msg = core.set_earn_slot(int(data.get("user_id") or 0), data.get("slot"))
    else:
        ok, msg = core.add_earning(int(data.get("user_id") or 0), data.get("amount", ""), str(data.get("month") or ""),
                                   str(data.get("note") or ""), str(data.get("date_from") or ""),
                                   str(data.get("date_to") or ""), str(data.get("kind") or ""))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/stop_recurring")
@need_user(admin=True)
def api_stop_recurring(uid, data):
    ok, msg = core.stop_recurring(int(data.get("id") or 0))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/add_penalty")
@need_user(admin=True)
def api_add_penalty(uid, data):
    target = int(data.get("user_id", 0))
    reason = str(data.get("reason", "")).strip()
    if not core.employee(target) or not reason:
        return jsonify(ok=False, msg="Выберите сотрудника и укажите причину.")
    peni = bool(data.get("peni"))
    if peni and not core._digits(data.get("amount")):
        return jsonify(ok=False, msg="Для штрафа «с пеней» укажите сумму.")
    core.add_penalty(target, reason, str(data.get("amount", "")), peni=peni)
    return jsonify(ok=True, msg=f"Штраф выписан: {core.name(target)}" + (" (с пеней)" if peni else ""))


@app.post("/api/pay_penalty")
@need_user(admin=True)
def api_pay_penalty(uid, data):
    ok, msg = core.pay_penalty(int(data.get("id", 0)))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/delete_penalty")
@need_user(admin=True)
def api_delete_penalty(uid, data):
    ok, msg = core.delete_penalty(int(data.get("id", 0)))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/set_week")
@need_user(admin=True)
def api_set_week(uid, data):
    week = data.get("week") or {}
    ok, msg = core.set_week(int(data.get("user_id", 0)), {str(k): v for k, v in week.items()})
    return jsonify(ok=ok, msg=msg)


@app.post("/api/set_shift")
@need_user(admin=True)
def api_set_shift(uid, data):
    ok, msg = core.set_shift(int(data.get("user_id", 0)), str(data.get("shift", "")))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/task_review")
@need_user(admin=True)
def api_task_review(uid, data):
    act = data.get("action") or ("ok" if data.get("approve") else "back")
    if act not in ("ok", "back", "later"):
        return jsonify(ok=False, msg="Неизвестное действие.")
    ok, msg = core.review_task(int(data.get("id", 0)), act)
    return jsonify(ok=ok, msg=msg)


@app.post("/api/billz_base")
@need_user(admin=True)
def api_billz_base(uid, data):
    """Клиентская база BILLZ (копия): поиск и постраничный список; action=refresh — обновить сейчас."""
    if data.get("action") == "refresh":
        if not erp.enabled():
            return jsonify(ok=False, msg="BILLZ не подключён: нет BILLZ_SECRET_TOKEN в Railway.")
        started = erp.start_import()
        return jsonify(ok=True, msg="🔄 Загружаю базу из BILLZ — это займёт до пары минут." if started
                       else "Загрузка уже идёт…")
    res = core.billz_base(data.get("q", ""), max(0, int(data.get("offset") or 0)))
    res["status"]["running"] = erp.import_running()
    res["enabled"] = erp.enabled()
    return jsonify(res)


@app.post("/api/export_clients")
@need_user(admin=True)
def api_export_clients(uid, data):
    """Выгрузить ID всех клиентов бота — бот пришлёт файл CSV руководителю в личку."""
    path = core.export_clients()
    with core.db() as c:
        n = c.execute("SELECT COUNT(*) FROM clients").fetchone()[0]
        c.execute("INSERT INTO outbox(chat_id, text, photo) VALUES(?, ?, ?)",
                  (uid, f"📤 Клиенты бота: {n} (Telegram ID, имя, телефон, @username)", "doc:" + path))
    return jsonify(ok=True, msg=f"📤 Файл с {n} клиентами придёт вам в бот через несколько секунд")


@app.post("/api/import_clients")
@need_user(admin=True)
def api_import_clients(uid, data):
    text = str(data.get("text") or "")
    if data.get("xlsx"):  # файл Excel — читаем на сервере
        try:
            text = core.xlsx_to_text(base64.b64decode(str(data["xlsx"]).split(",", 1)[-1]))
        except Exception as e:  # noqa: BLE001
            return jsonify(ok=False, msg=f"Не удалось прочитать Excel: {e}")
    if len(text) > 3_000_000:
        return jsonify(ok=False, msg="Файл слишком большой.")
    r = core.import_clients(text, str(data.get("name") or ""), uid)
    msg = f"📥 Добавлено: {r['added']} · уже были: {r['existing']}"
    if r["bad_count"]:
        msg += f"\nНе понял строк: {r['bad_count']} (например: {r['bad'][0]})"
    return jsonify(ok=True, msg=msg, **r)


@app.post("/api/import_list")
@need_user(admin=True)
def api_import_list(uid, data):
    return jsonify(ok=True, items=core.list_imports())


@app.post("/api/import_undo")
@need_user(admin=True)
def api_import_undo(uid, data):
    r = core.undo_import(int(data.get("id") or 0), dry=bool(data.get("dry")))
    return jsonify(**r)


@app.post("/api/client_card")
@need_user(admin=True)
def api_client_card(uid, data):
    """Карточка клиента: профиль, статистика BILLZ, заметки, долги, история покупок."""
    if data.get("action") == "note":
        ok, msg = shop.save_note(data.get("phone"), data.get("note"), data.get("name") or "")
        return jsonify(ok=ok, msg=msg)
    if data.get("action") == "history":
        started = erp.history_backfill()
        return jsonify(ok=True, msg="📥 Загружаю историю продаж из BILLZ за год — это займёт несколько минут." if started
                       else "Загрузка истории уже идёт…")
    if erp.enabled() and not (core.flag_json("billz_history") or {}).get("from"):
        erp.history_backfill()  # первый раз — история продаж за год загрузится сама (в фоне)
    import managers
    card = shop.client_card(data.get("bot_id") or None, data.get("store_id") or None)
    card["manager"] = managers.get(card.get("bot_id"), card.get("store_id")) or 0
    card["managers"] = managers.team()
    return jsonify(card)


@app.post("/api/branding")
@need_user(admin=True)
def api_branding(uid, data):
    """Надписи кабинета: название вверху, подпись, приветствие на главной (пусто — по умолчанию)."""
    keys = {"title": 40, "sub": 60, "welcome": 60, "welcome_sub": 120}
    b = {k: str(data.get(k) or "").strip()[:n] for k, n in keys.items()}
    core.flag_json("branding", {k: v for k, v in b.items() if v})
    return jsonify(ok=True, msg="✏️ Надписи сохранены")


@app.post("/api/client_manager")
@need_user(admin=True)
def api_client_manager(uid, data):
    """Назначить клиенту личного менеджера (раздел «👤 Мой менеджер» в клиентском боте, Silver / Gold)."""
    import managers
    ok, msg = managers.assign(data.get("user_id") or None, data.get("store_id") or None, data.get("manager") or 0)
    return jsonify(ok=ok, msg=msg)


@app.post("/api/set_tier")
@need_user(admin=True)
def api_set_tier(uid, data):
    if getattr(config, "TIER_BY_SUBS_ONLY", True):  # статус — только по подписке на каналы (subs.py)
        return jsonify(ok=False, msg="Статус меняется только по подписке (каналы Silver / Gold)."), 403
    if data.get("store_id"):  # клиент из базы магазина (ещё не в боте)
        ok, msg = core.set_store_tier(str(data["store_id"]), str(data.get("tier", "")))
    else:
        ok, msg = core.set_client_tier(int(data.get("user_id", 0)), str(data.get("tier", "")))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/add_news")
@need_user(admin=True)
def api_add_news(uid, data):
    texts = i18n.clean_texts(data.get("texts")) or i18n.clean_texts({"uz": data.get("text", "")})
    if not texts:
        return jsonify(ok=False, msg="Напишите текст новости хотя бы на одном языке.")
    core.add_news(texts=texts)
    return jsonify(ok=True, msg="📰 Новость опубликована для клиентов")


@app.post("/api/delete_news")
@need_user(admin=True)
def api_delete_news(uid, data):
    core.delete_news(int(data.get("id", 0)))
    return jsonify(ok=True, msg="Новость удалена.")


@app.post("/api/pin")
@need_user(admin=True)
def api_pin(uid, data):
    ok, pinned = core.toggle_pin(uid, str(data.get("kind") or ""), int(data.get("id", 0)))
    return jsonify(ok=ok, pinned=pinned, msg="📍 Закреплено" if pinned else "Откреплено")


@app.post("/api/task_penalty")
@need_user(admin=True)
def api_task_penalty(uid, data):
    ok, msg = core.set_task_penalty(int(data.get("id", 0)), str(data.get("kind") or ""), str(data.get("amount") or ""))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/delete_task")
@need_user(admin=True)
def api_delete_task(uid, data):
    core.delete_task(int(data.get("id", 0)))
    return jsonify(ok=True, msg="Задача удалена.")



# ---------- постинг ----------

def is_poster(uid) -> bool:
    return core.is_admin(uid) or uid in getattr(config, "POSTERS", [])


@app.post("/api/post")
@need_user(staff=True)
def api_post(uid, data):
    if not is_poster(uid):
        return jsonify(ok=False, msg="Постинг доступен только руководителю."), 403
    if not core.is_admin(uid):
        data["bonus"] = 0  # бонусы в постах начисляет только руководитель
    act = data.get("action")
    if act == "cancel":
        ok, msg = posts.cancel(uid, int(data.get("id") or 0))
        return jsonify(ok=ok, msg=msg)
    photo = None
    raw = str(data.get("image") or "")
    if raw:
        header = raw.split(",", 1)[0] if "," in raw else ""
        if "," in raw:
            raw = raw.split(",", 1)[1]
        try:
            blob = base64.b64decode(raw, validate=True)
        except Exception:
            blob = b""
        if header.startswith("data:video/") or blob[4:8] == b"ftyp":  # видео поста — только MP4
            if blob[4:8] != b"ftyp" or len(blob) > posts.VIDEO_MAX:
                return jsonify(ok=False, msg="Видео: только формат MP4, не больше 20 МБ.")
            photo = posts.save_video(blob)
        else:
            if not blob.startswith(b"\xff\xd8\xff") or len(blob) > 5_000_000:
                return jsonify(ok=False, msg="Не удалось прочитать фото.")
            photo = posts.save_photo(blob)
    args = (data.get("texts"), photo, data.get("button_text"), data.get("button_url"))
    if act == "test":
        ok, msg = posts.test(uid, *args, text=data.get("text", ""), audience=data.get("audience") or [],
                             mgr_btn=bool(data.get("mgr_btn")))
    elif act == "create":
        ok, msg = posts.create(uid, *args, data.get("audience") or [], bool(data.get("to_news")),
                               data.get("send_at") or "", text=data.get("text", ""), bonus=data.get("bonus") or 0,
                               mgr_btn=bool(data.get("mgr_btn")))
    else:
        ok, msg = False, "Неизвестное действие."
    return jsonify(ok=ok, msg=msg)


# ---------- личные проекты руководителя ----------

@app.post("/api/proj")
@need_user(admin=True)
def api_proj(uid, data):
    """Одна точка для всех действий с проектами: data.action = ..."""
    act, i = data.get("action"), int(data.get("id") or 0)
    if act == "add_project":
        ok, msg = projects.add_project(uid, data.get("title"))
    elif act == "rename_project":
        ok, msg = projects.rename_project(uid, i, data.get("title"))
    elif act == "delete_project":
        ok, msg = projects.delete_project(uid, i)
    elif act == "add_task":
        ok, msg = projects.add_task(uid, i, data.get("title"), data.get("due"))
    elif act == "update_task":
        ok, msg = projects.update_task(uid, i, data.get("title"), data.get("note"), data.get("due"))
    elif act == "plan":
        ok, msg = projects.plan(uid, i, str(data.get("when") or ""))
    elif act == "done":
        ok, msg = projects.set_done(uid, i, bool(data.get("done")))
    elif act == "daily":  # 🔁 каждый день в «Мой день», в проекте — до полного выполнения
        ok, msg = projects.set_daily(uid, i, bool(data.get("on")))
    elif act == "day_done":  # сегодняшняя часть повторяющейся задачи
        ok, msg = projects.set_day_done(uid, i, bool(data.get("done")))
    elif act == "delete_task":
        ok, msg = projects.delete_task(uid, i)
    else:
        ok, msg = False, "Неизвестное действие."
    return jsonify(ok=ok, msg=msg)


@app.post("/api/invest_request")
@need_user(staff=True)
def api_invest_request(uid, data):
    ok, msg = invest.request(uid, data.get("amount", ""))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/invest_cancel")
@need_user(staff=True)
def api_invest_cancel(uid, data):
    ok, msg = invest.cancel(uid, int(data.get("id", 0)))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/invest_decide")
@need_user(admin=True)
def api_invest_decide(uid, data):
    ok, msg = invest.decide(int(data.get("id", 0)), bool(data.get("approve")))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/invest_early")
@need_user(staff=True)
def api_invest_early(uid, data):
    if data.get("cancel"):
        ok, msg = invest.early_cancel(uid, int(data.get("id", 0)))
    else:
        ok, msg = invest.early_request(uid, int(data.get("id", 0)), data.get("name", ""),
                                       data.get("phone", ""), data.get("requisites", ""))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/invest_early_decide")
@need_user(admin=True)
def api_invest_early_decide(uid, data):
    inv_id = int(data.get("id", 0))
    if not data.get("approve"):
        ok, msg = invest.early_reject(inv_id)
        return jsonify(ok=ok, msg=msg)
    method = str(data.get("method", ""))
    if method not in invest.PAY_METHODS:
        return jsonify(ok=False, msg="Выберите: онлайн или офлайн оплата.")
    raw = str(data.get("image", ""))
    if "," in raw:
        raw = raw.split(",", 1)[1]
    try:
        img = base64.b64decode(raw, validate=True)
    except Exception:
        img = b""
    if not img.startswith(b"\xff\xd8\xff"):
        return jsonify(ok=False, msg="Прикрепите фото-отчёт о выплате.")
    if len(img) > 5_000_000:
        return jsonify(ok=False, msg="Фото слишком большое.")
    ok, msg = invest.early_pay(inv_id, method, invest.save_report(inv_id, img))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/invest_access")
@need_user(staff=True)
def api_invest_access(uid, data):
    ok, msg = invest.access_request(uid, data.get("plan", ""), data.get("note", ""))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/invest_access_decide")
@need_user(admin=True)
def api_invest_access_decide(uid, data):
    ok, msg = invest.access_decide(int(data.get("user_id", 0)), bool(data.get("approve")))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/invest_rate")
@need_user(admin=True)
def api_invest_rate(uid, data):
    ok, msg = invest.set_level(str(data.get("month", "")), str(data.get("level", "")))
    return jsonify(ok=ok, msg=msg)


@app.post("/api/invest_paid")
@need_user(admin=True)
def api_invest_paid(uid, data):
    ok, msg = invest.mark_paid(int(data.get("id", 0)))
    return jsonify(ok=ok, msg=msg)


PAGE = r"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, user-scalable=no">
<title>Личный кабинет</title>
<script>/* R-Kassa (бывш. RADI ERP, ?app=erp): своё название вкладки / окна и иконка */
if (/[?&]app=erp\b/.test(location.search)) { document.title = "R-Kassa";
  [["icon", "/static/r-kassa-192.png"], ["apple-touch-icon", "/static/r-kassa-180.png"]].forEach(([r, h]) => { const l = document.createElement("link"); l.rel = r; l.href = h; document.head.appendChild(l); }); }</script>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
  @font-face { font-family: "Inter ERP"; font-style: normal; font-display: swap; font-weight: 100 900; src: url(/static/fonts/inter-cyrillic-ext-opsz-normal.woff2) format("woff2-variations"), url(/static/fonts/inter-cyrillic-ext-opsz-normal.woff2) format("woff2"); unicode-range: U+0460-052F,U+1C80-1C8A,U+20B4,U+2DE0-2DFF,U+A640-A69F,U+FE2E-FE2F; }
  @font-face { font-family: "Inter ERP"; font-style: normal; font-display: swap; font-weight: 100 900; src: url(/static/fonts/inter-cyrillic-opsz-normal.woff2) format("woff2-variations"), url(/static/fonts/inter-cyrillic-opsz-normal.woff2) format("woff2"); unicode-range: U+0301,U+0400-045F,U+0490-0491,U+04B0-04B1,U+2116; }
  @font-face { font-family: "Inter ERP"; font-style: normal; font-display: swap; font-weight: 100 900; src: url(/static/fonts/inter-latin-ext-opsz-normal.woff2) format("woff2-variations"), url(/static/fonts/inter-latin-ext-opsz-normal.woff2) format("woff2"); unicode-range: U+0100-02BA,U+02BD-02C5,U+02C7-02CC,U+02CE-02D7,U+02DD-02FF,U+0304,U+0308,U+0329,U+1D00-1DBF,U+1E00-1E9F,U+1EF2-1EFF,U+2020,U+20A0-20AB,U+20AD-20C0,U+2113,U+2C60-2C7F,U+A720-A7FF; }
  @font-face { font-family: "Inter ERP"; font-style: normal; font-display: swap; font-weight: 100 900; src: url(/static/fonts/inter-latin-opsz-normal.woff2) format("woff2-variations"), url(/static/fonts/inter-latin-opsz-normal.woff2) format("woff2"); unicode-range: U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD; }
  :root {
    --bg: #0d0e1c; --card: #171a2e; --card2: #1e2140; --line: rgba(255,255,255,.07);
    --text: #f4f5ff; --hint: #9a9fbd; --accent: #7c5cff; --accent2: #5b8cff;
    --green: #34d399; --red: #f87171; --orange: #fbbf24;
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  body { margin: 0; background: var(--bg); color: var(--text); font-size: 15px;
         font-family: -apple-system, system-ui, "Segoe UI", Roboto, sans-serif;
         background-image: radial-gradient(600px 300px at 90% -5%, rgba(var(--ebr, 124,92,255),.28), transparent 70%);
         background-repeat: no-repeat; min-height: 100vh; }
  .wrap { padding: 16px 14px 36px; max-width: 560px; margin: 0 auto; }
  .card { background: var(--card); border: 1px solid var(--line); border-radius: 20px; padding: 16px; margin-bottom: 14px; }
  .hint { color: var(--hint); }
  .hidden { display: none !important; }
  h3 { margin: 0 0 14px; font-size: 18px; }

  /* профиль */
  .profile { display: flex; gap: 16px; align-items: center; margin: 4px 0 18px; position: relative; }
  .ava { position: relative; width: 96px; height: 96px; border-radius: 50%; flex: none; padding: 3px;
         background: linear-gradient(135deg, var(--accent), var(--accent2)); box-shadow: 0 0 24px rgba(var(--ebr, 124,92,255),.45); }
  .ava > div, .ava > img, #me-ava > div, #me-ava > img { width: 100%; height: 100%; border-radius: 50%; object-fit: cover; background: var(--card2);
         display: flex; align-items: center; justify-content: center; font-size: 34px; font-weight: 700; border: 3px solid var(--bg); }
  .pname { font-size: 22px; font-weight: 800; line-height: 1.15; }
  .prole { color: var(--hint); margin: 2px 0 8px; }
  .lvl-pill { display: inline-flex; align-items: center; gap: 6px; padding: 4px 12px 4px 4px; border-radius: 99px;
              background: linear-gradient(90deg, rgba(var(--ebr, 124,92,255),.35), rgba(var(--ebr, 124,92,255),.12)); font-weight: 700; font-size: 14px; }
  .lvl-pill svg { width: 26px; height: 26px; }
  .sparkle { position: absolute; right: 6px; top: -4px; color: var(--accent); font-size: 22px; opacity: .8; }

  .goal { font-size: 32px; font-weight: 800; font-variant-numeric: tabular-nums; }
  .goal small { font-size: 22px; color: var(--hint); font-weight: 600; }
  .bar-row { display: flex; align-items: center; gap: 10px; margin: 10px 0 18px; }
  .bar { flex: 1; height: 16px; background: var(--card2); border-radius: 99px; overflow: hidden; }
  .bar > div { height: 100%; min-width: 6px; border-radius: 99px; transition: width .8s;
               background: linear-gradient(90deg, var(--accent), var(--accent2)); box-shadow: 0 0 14px rgba(var(--ebr, 124,92,255),.6); }
  .pct { padding: 4px 10px; border-radius: 99px; border: 1px solid var(--line); background: var(--card); font-weight: 700; font-size: 14px; }

  /* статистика */
  .stats { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; margin-bottom: 14px; }
  .stat { border-radius: 18px; padding: 14px 6px; text-align: center; border: 1px solid var(--line); }
  .stat .ic { font-size: 24px; }
  .stat b { display: block; font-size: 20px; margin: 6px 0 2px; }
  .stat span { color: var(--hint); font-size: 13px; }
  .s1 { background: linear-gradient(180deg, #172540, #141a30); }
  .s2 { background: linear-gradient(180deg, #33231f, #1d1a26); }
  .s3 { background: linear-gradient(180deg, var(--es, #2a2150), #1b1a36); }

  /* статус и кнопка */
  .status { display: flex; justify-content: space-between; align-items: center; gap: 10px; }
  .dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 6px; }
  button { font: inherit; border: none; cursor: pointer; color: var(--text); }
  .btn { border-radius: 14px; padding: 13px 16px; font-weight: 700; white-space: nowrap; }
  .btn-main { background: linear-gradient(90deg, var(--accent), var(--accent2)); color: var(--et, #fff); }
  .btn-soft { background: var(--card2); }
  .tier-ring.bronza { background: linear-gradient(135deg, #f0b27a, #8a4f24); box-shadow: 0 0 22px rgba(205,127,50,.45); }
  .tier-ring.silver { background: linear-gradient(135deg, #f4f6fa, #8e98a8); box-shadow: 0 0 22px rgba(200,210,225,.45); }
  .tier-ring.gold   { background: linear-gradient(135deg, #ffe680, #c58a10); box-shadow: 0 0 24px rgba(255,200,60,.55); }
  .tier-ring #cl-ava > div, .tier-ring #cl-ava > img { width: 100%; height: 100%; border-radius: 50%; object-fit: cover;
         background: var(--card2); display: flex; align-items: center; justify-content: center; font-size: 34px;
         font-weight: 700; border: 3px solid var(--bg); }
  .cl-edit { right: auto; left: -2px; width: 30px; height: 30px; font-size: 14px; }
  .tier-badge { position: absolute; right: -2px; bottom: -2px; width: 34px; height: 34px; border-radius: 50%;
                border: 3px solid var(--bg); display: flex; align-items: center; justify-content: center; font-size: 17px;
                background: var(--card2); }
  .tier-pill { display: inline-flex; align-items: center; gap: 6px; padding: 5px 14px; border-radius: 99px;
               font-weight: 800; font-size: 14px; letter-spacing: .02em; color: #1a1306; }
  .tier-pill.bronza { background: linear-gradient(90deg, #f0b27a, #b26a32); }
  .tier-pill.silver { background: linear-gradient(90deg, #ffffff, #a9b3c2); }
  /* «🥈 Стать Silver» — блок для клиентов Bronza */
  .silver-up { position: relative; overflow: hidden; width: 100%; text-align: left; display: block; margin: 0 0 14px; padding: 16px;
    border-radius: 22px; border: 1px solid rgba(226,232,240,.55); color: var(--et, #fff); cursor: pointer;
    background: radial-gradient(120% 90% at 100% 0%, rgba(226,232,240,.28), transparent 55%),
                linear-gradient(140deg, #2a2d3a 0%, #4b5163 45%, #1c1e28 100%);
    box-shadow: 0 10px 34px rgba(203,213,225,.18), inset 0 1px 0 rgba(var(--wr, 255,255,255),.25); animation: suGlow 3s ease-in-out infinite; }
  .silver-up:active { transform: scale(.985); }
  .silver-up.su-off { cursor: default; }
  .silver-up.su-off:active { transform: none; }
  .silver-up.su-off .su-cta { animation: none; background: rgba(var(--wr, 255,255,255),.16); color: #e2e8f0; border: 1px dashed rgba(226,232,240,.5); }
  .su-shine { position: absolute; top: 0; left: 0; width: 40%; height: 100%; pointer-events: none;
    background: linear-gradient(100deg, transparent, rgba(var(--wr, 255,255,255),.28), transparent); animation: suShine 3.2s ease-in-out infinite; }
  .su-top { display: flex; align-items: center; gap: 12px; }
  .su-medal { width: 52px; height: 52px; flex: none; border-radius: 50%; display: flex; align-items: center; justify-content: center; font-size: 28px;
    background: linear-gradient(135deg, #f8fafc, #94a3b8); box-shadow: 0 0 20px rgba(226,232,240,.55); }
  .su-kicker { font-size: 12px; letter-spacing: .08em; text-transform: uppercase; color: #cbd5e1; }
  .su-title { font-size: 19px; line-height: 1.2; background: linear-gradient(90deg, #fff, #cbd5e1); -webkit-background-clip: text; background-clip: text; color: transparent; }
  .su-perks { display: grid; gap: 6px; margin: 12px 0; font-size: 13.5px; color: #e2e8f0; }
  .su-cta { text-align: center; padding: 11px; border-radius: 14px; font-weight: 800; font-size: 15.5px; color: #1e293b;
    background: linear-gradient(90deg, #ffffff, #cbd5e1, #ffffff); background-size: 200% 100%; animation: suCta 2.4s linear infinite; }
  @keyframes suShine { 0% { transform: translateX(-120%) skewX(-12deg); } 60%, 100% { transform: translateX(320%) skewX(-12deg); } }
  @keyframes suGlow { 0%, 100% { box-shadow: 0 10px 34px rgba(203,213,225,.14), inset 0 1px 0 rgba(var(--wr, 255,255,255),.25); }
    50% { box-shadow: 0 10px 40px rgba(226,232,240,.32), inset 0 1px 0 rgba(var(--wr, 255,255,255),.35); } }
  @keyframes suCta { from { background-position: 0 0; } to { background-position: 200% 0; } }
  .tier-pill.gold   { background: linear-gradient(90deg, #fff0a8, #e0a21c); }
  .cl-row { display: flex; align-items: center; gap: 10px; padding: 9px 0; border-top: 1px solid var(--line); }
  .cl-row:first-child { border-top: none; }
  .cl-row select { width: auto; margin: 0; padding: 7px 8px; font-size: 13px; }
  .soon-stat { position: relative; opacity: .7; }
  .buy-card { text-align: left; padding: 16px 14px 14px; position: relative; color: inherit; font: inherit;
    background: linear-gradient(150deg, rgba(var(--ebr, 124,92,255),.30), rgba(91,140,255,.12) 60%, rgba(52,211,153,.10)); border-color: rgba(var(--ebr, 124,92,255),.45); }
  .buy-card .ic { position: absolute; top: 12px; right: 12px; font-size: 22px; }
  .buy-card > span { display: block; font-size: 11.5px; color: var(--hint); text-transform: uppercase; letter-spacing: .05em; padding-right: 26px; min-height: 28px; }
  .buy-card { min-width: 0; }
  .buy-card > b { font-size: clamp(15px, 4.6vw, 19px); margin: 6px 0 0; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
  .buy-card > i { display: block; font-style: normal; font-size: 12px; color: var(--hint); margin-top: 2px; }
  .stat.month-card { background: linear-gradient(150deg, rgba(52,211,153,.26), rgba(91,140,255,.10) 65%); border-color: rgba(52,211,153,.45); cursor: pointer; }
  .month-card .mc-more { font-size: 12px; color: var(--ea, #c4b5fd); margin-top: 6px; font-weight: 600; }
  .month-card.open { box-shadow: 0 0 0 2px rgba(52,211,153,.6); }
  .bm-nav { display: flex; align-items: center; gap: 8px; }
  .bm-nav button { width: 36px; height: 36px; border-radius: 12px; border: 1px solid var(--line); background: rgba(var(--wr, 255,255,255),.05);
    color: inherit; font-size: 18px; flex: none; }
  .bm-nav button:disabled { opacity: .3; }
  .bm-nav div { flex: 1; text-align: center; font-weight: 700; font-size: 15px; }
  .bm-sum { text-align: center; margin: 10px 0 2px; }
  .bm-sum b { font-size: 24px; display: block; font-variant-numeric: tabular-nums; }
  .bm-sum span { font-size: 12.5px; color: var(--hint); }
  .bm-list { margin-top: 8px; }
  .bm-row { display: flex; justify-content: space-between; gap: 10px; padding: 8px 0; border-top: 1px solid var(--line); font-size: 13.5px; }
  .bm-row b { display: inline; margin: 0; font-size: 13.5px; white-space: nowrap; font-variant-numeric: tabular-nums; }
  .bm-row > span { display: inline; font-size: 13.5px; color: inherit; text-transform: none; letter-spacing: 0; }
  .stat.buy-card { background: linear-gradient(150deg, rgba(var(--ebr, 124,92,255),.30), rgba(91,140,255,.12) 60%, rgba(52,211,153,.10)); }
  .soon-stat em { position: absolute; top: 8px; right: 10px; font-style: normal; font-size: 11px; color: var(--hint); }
  textarea { width: 100%; font: inherit; color: var(--text); background: var(--card2); border: 1px solid var(--line);
             border-radius: 12px; padding: 12px; margin-bottom: 10px; outline: none; resize: vertical; }
  .news-item { padding: 10px 0; border-top: 1px solid var(--line); white-space: pre-wrap; word-break: break-word; }
  .news-item:first-child { border-top: none; }
  .soon { display: flex; align-items: center; gap: 12px; opacity: .6; cursor: not-allowed; user-select: none;
          background: linear-gradient(90deg, rgba(52,211,153,.12), rgba(var(--ebr, 124,92,255),.08)); }
  .soon-ic { font-size: 28px; filter: grayscale(.3); }
  .soon-pill { padding: 5px 11px; border-radius: 99px; font-size: 12.5px; font-weight: 700; white-space: nowrap;
               background: var(--card2); border: 1px solid var(--line); color: var(--hint); }
  .btn-danger { background: linear-gradient(90deg, #ef4444, #f97316); color: var(--et, #fff); }
  .pen { display: flex; gap: 10px; align-items: center; padding: 8px 0; border-top: 1px solid var(--line); font-size: 14px; }
  .pen .tt { flex: 1; word-break: break-word; }
  .pen.paid .tt { opacity: .55; }
  .kpi-types { display: flex; flex-wrap: wrap; gap: 8px; margin: 4px 0 12px; }
  .kpi-types button { background: rgba(var(--wr, 255,255,255),.06); border: 1px solid var(--line); border-radius: 999px; padding: 7px 12px;
    font-size: 13.5px; color: inherit; }
  .kpi-types button b { color: var(--ea, #c4b5fd); }
  .kpi-form .f-lbl { margin: 12px 0 6px; font-size: 13px; color: var(--muted); }
  .kpi-seg { display: flex; flex-wrap: wrap; gap: 8px; }
  .kpi-seg > * { flex: 1 1 0; min-width: 0; position: relative; background: rgba(var(--wr, 255,255,255),.05); border: 1px solid var(--line);
    border-radius: 14px; padding: 10px 8px; font-size: 14px; color: inherit; text-align: center; display: flex; flex-direction: column;
    align-items: center; justify-content: center; gap: 2px; cursor: pointer; }
  .kpi-seg > * b { color: var(--ea, #c4b5fd); font-size: 15px; }
  .kpi-seg > .on { background: linear-gradient(150deg, rgba(var(--ebr, 167,139,250),.35), rgba(var(--ebr, 124,58,237),.35)); border-color: var(--eb, #a78bfa); }
  .kpi-seg > .on b { color: var(--et, #fff); }
  .kpi-other input { position: absolute; inset: 0; opacity: 0; width: 100%; height: 100%; margin: 0; cursor: pointer; }
  .kpi-sum { display: flex; align-items: center; background: rgba(var(--wr, 255,255,255),.05); border: 1px solid var(--line);
    border-radius: 14px; padding: 0 14px; }
  .kpi-sum input { flex: 1; margin: 0; background: none; border: 0; font-size: 22px; font-weight: 800; padding: 12px 0;
    font-variant-numeric: tabular-nums; }
  .kpi-sum span { color: var(--muted); font-weight: 600; }
  .kpi-res { margin: 10px 0; padding: 10px 14px; border-radius: 14px; background: rgba(52,211,153,.08); border: 1px solid rgba(52,211,153,.25);
    font-size: 14px; display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 8px; }
  .kpi-res b { color: var(--green); font-size: 18px; }
  .kpi-res span { color: var(--muted); font-size: 12.5px; margin-left: auto; }
  .kpi-row { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 10px; padding: 9px 0; border-top: 1px solid var(--line); font-size: 14px; }
  .kpi-row .tt { flex: 1 1 60%; min-width: 0; }
  .kpi-row .k { font-weight: 800; color: var(--green); white-space: nowrap; }
  .kpi-row.paid .tt, .kpi-row.paid .k { opacity: .55; }
  .pen-act { flex-wrap: wrap; } .pen-act .tt { flex: 1 1 100%; }
  .pen-btns { display: flex; gap: 8px; width: 100%; } .pen-btns .btn { flex: 1; }
  .pen-tag { font-size: 12px; color: var(--green); white-space: nowrap; }
  .pen-hist summary { cursor: pointer; color: var(--hint); font-size: 14px; padding: 10px 0 4px; list-style: none; }
  .pen-stats.three { grid-template-columns: 1fr 1fr 1fr; }
  .pen-stats { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 8px; text-align: center; }
  .pen-stats > div { background: var(--card2); border-radius: 14px; padding: 10px 6px; }
  .pen-stats b { display: block; font-size: 24px; }
  .pen-stats span { color: var(--hint); font-size: 13px; }
  .btn:disabled { opacity: .35; cursor: default; }
  .btn-sm { padding: 8px 12px; font-size: 13px; border-radius: 11px; }

  /* уровни */
  .levels { display: flex; align-items: flex-start; justify-content: space-between; }
  .lv { flex: 1; text-align: center; min-width: 0; }
  .lv svg { width: 48px; height: 48px; display: block; margin: 0 auto 6px; }
  .lv b { display: block; font-size: 11px; letter-spacing: -.2px; white-space: nowrap; }
  .lv span { color: var(--hint); font-size: 10.5px; }
  .lv.locked { opacity: .38; filter: grayscale(.6); }
  .lv.cur svg { filter: drop-shadow(0 0 10px rgba(var(--ebr, 124,92,255),.9)); }
  .arrow { color: var(--hint); padding-top: 14px; font-size: 14px; width: 8px; flex: none; text-align: center; }

  /* списки */
  .head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }
  .emp-sec { margin-bottom: 14px; background: var(--card); border: 1px solid var(--line); border-radius: 20px; }
  .emp-sec > summary { list-style: none; cursor: pointer; padding: 14px 16px; font-weight: 700; font-size: 16px; display: flex; justify-content: space-between; align-items: center; }
  .emp-sec > summary::-webkit-details-marker { display: none; }
  .emp-sec > summary::after { content: "▾"; color: var(--hint); transition: transform .2s; }
  .emp-sec[open] > summary::after { transform: rotate(180deg); }
  .emp-sec > .card { border: 0; margin: 0; border-radius: 0; padding: 0 16px 16px; background: none; }
  .emp-sec > .card > .head h3 { display: none; }
  .emp-sec > .card > .head > .hint { display: none; }
  .head h3 { margin: 0; display: flex; align-items: center; gap: 8px; }
  .link { background: none; color: var(--ea, #8b7bff); font-weight: 600; padding: 0; }
  .visit { display: grid; grid-template-columns: 1fr auto; gap: 8px; align-items: center; padding: 10px 0; border-bottom: 1px solid var(--line); }
  .visit:last-child { border-bottom: none; }
  .visit .t { display: flex; gap: 6px 16px; flex-wrap: wrap; font-variant-numeric: tabular-nums; }
  .visit.short .t { flex-wrap: nowrap; white-space: nowrap; gap: 10px; font-size: 13.5px; }
  .visit.short .t > span { gap: 4px; }
  .visit.short .ico { width: 15px; height: 15px; }
  .visit.short .dur { font-size: 12.5px; padding: 4px 9px; }
  @media (max-width: 400px) {
    .visit.short .yr { display: none; }
    .lv b { font-size: 10px; }
    .lv svg { width: 42px; height: 42px; }
  }
  .visit .t > span { display: inline-flex; align-items: center; gap: 6px; }
  .ico { width: 18px; height: 18px; color: var(--ea, #8b7bff); flex: none; }
  .dur { background: rgba(var(--ebr, 124,92,255),.22); color: var(--ea, #cfc6ff); padding: 5px 11px; border-radius: 99px; font-weight: 700; font-size: 14px; white-space: nowrap; }
  .tag { font-size: 12px; margin-top: 3px; }
  .task { display: flex; gap: 10px; align-items: center; padding: 10px 0; border-bottom: 1px solid var(--line); }
  .task:last-child { border-bottom: none; }
  .task .tt { flex: 1; word-break: break-word; }
  .task.done .tt { color: var(--hint); text-decoration: line-through; }
  .empty { color: var(--hint); text-align: center; padding: 10px 0; }
  .rc-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .rc-item { background: var(--card2); border-radius: 14px; overflow: hidden; cursor: pointer; text-align: left; padding: 0; border: 0; color: inherit; }
  .rc-item img { width: 100%; height: 150px; object-fit: cover; object-position: top; display: block; background: var(--card2); }
  .rc-item div { padding: 7px 9px 9px; font-size: 12px; }
  .rc-item b { display: block; font-size: 12.5px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .rc-cl { display: flex; align-items: center; gap: 10px; padding: 9px 4px; border-bottom: 1px solid var(--line, rgba(var(--wr, 255,255,255),.08)); cursor: pointer; }
  .rc-cl.on { background: rgba(var(--ebr, 124,92,255),.16); border-radius: 10px; }
  #rc-viewer { position: fixed; inset: 0; z-index: 9999; background: rgba(0,0,0,.92); display: flex; flex-direction: column;
    align-items: center; justify-content: center; padding: 16px; }
  #rc-viewer img { max-width: 100%; max-height: 80vh; object-fit: contain; border-radius: 10px; }
  #rc-viewer .hint { color: #ddd; margin-top: 10px; text-align: center; }

  .motiv { display: flex; align-items: center; gap: 14px; background: linear-gradient(90deg, var(--es, #2b2160), #1c1c3a); }
  .motiv .cup { font-size: 40px; }
  .motiv b { display: block; font-size: 17px; }

  /* переключатель и команда */
  .seg { display: flex; background: var(--card); border: 1px solid var(--line); border-radius: 14px; padding: 4px; margin-bottom: 14px; }
  .seg button { flex: 1; background: none; padding: 9px; border-radius: 10px; font-weight: 600; color: var(--hint); }
  .seg button.on { background: var(--card2); color: var(--text); }
  .member { display: flex; gap: 12px; align-items: center; }
  .ava-edit { position: absolute; right: 0; bottom: 0; width: 32px; height: 32px; border-radius: 50%;
              background: var(--accent); border: 3px solid var(--bg); display: flex; align-items: center;
              justify-content: center; font-size: 15px; cursor: pointer; }
  .member .ava { width: 52px; height: 52px; padding: 2px; box-shadow: none; }
  .member .ava > div, .member .ava > img { font-size: 20px; border-width: 2px; }
  .mini-bar { height: 7px; margin-top: 8px; }
  .rank-sm svg { width: 20px; height: 20px; vertical-align: -5px; }
  .week { display: grid; grid-template-columns: repeat(7, 1fr); gap: 4px; margin-top: 8px; }
  .week div { background: var(--card2); border-radius: 9px; padding: 5px 2px; text-align: center; font-size: 11px; line-height: 1.25; }
  .week div b { display: block; font-size: 11px; color: var(--hint); font-weight: 600; }
  .week div.today { outline: 1.5px solid var(--accent); }
  .week div.off { opacity: .45; }
  .name-btn { background: none; padding: 0; font-weight: 700; text-align: left; color: var(--text); text-decoration: underline dotted rgba(var(--wr, 255,255,255),.35); text-underline-offset: 4px; }
  .sheet-bg { position: fixed; inset: 0; background: rgba(0,0,0,.6); z-index: 20; display: flex; align-items: flex-end; }
  .sheet { background: var(--card); border-top: 1px solid var(--line); border-radius: 22px 22px 0 0; width: 100%;
           max-width: 560px; margin: 0 auto; padding: 18px 16px 24px; max-height: 92vh; overflow-y: auto; }
  .sheet .row-day { display: grid; grid-template-columns: 40px 1fr; align-items: center; gap: 10px; margin-bottom: 8px; }
  .sheet .row-day select { margin: 0; }
  select, input { width: 100%; font: inherit; color: var(--text); background: var(--card2); border: 1px solid var(--line);
                  border-radius: 12px; padding: 12px; margin-bottom: 10px; outline: none; }

  /* инвестиции */
  .inv-tiles { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-bottom: 12px; }
  .inv-tiles > div { background: var(--card2); border-radius: 14px; padding: 10px 6px; text-align: center; min-width: 0; }
  .inv-tiles b { display: block; font-size: 15px; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
  .inv-tiles span { color: var(--hint); font-size: 11.5px; }
  input[type=date] { min-width: 0; max-width: 100%; width: 100%; display: block; -webkit-appearance: none; appearance: none; box-sizing: border-box; }
  .ava.ava-xs { width: 36px; height: 36px; padding: 2px; box-shadow: none; flex: none; }
  .ava.ava-xs > div, .ava.ava-xs > img { font-size: 13px; border-width: 1.5px; }
  .tm-row { display: flex; align-items: center; gap: 10px; padding: 7px 0; border-top: 1px solid var(--line); }
  .tm-row:first-child { border-top: 0; }
  .tm-pick { display: flex; align-items: center; gap: 10px; width: 100%; padding: 9px 10px; margin-bottom: 6px; border-radius: 14px;
             border: 1px solid var(--line); background: var(--card2); color: inherit; font: inherit; text-align: left; cursor: pointer; }
  .tm-pick.on { border-color: rgba(var(--ebr, 167,139,250),.9); background: rgba(var(--ebr, 139,92,246),.2); }
  .tm-pick[disabled] { opacity: .4; cursor: default; }
  .tm-pick .ck { width: 22px; height: 22px; border-radius: 7px; border: 1.5px solid var(--hint); flex: none; display: grid; place-items: center; font-size: 13px; }
  .tm-pick.on .ck { background: var(--eb, #8b5cf6); border-color: var(--eb, #8b5cf6); }
  .edates { display: flex; gap: 8px; width: 100%; }
  .edates > label { flex: 1 1 0; min-width: 0; width: 0; overflow: hidden; }
  .edates input { font-size: 14px; padding-left: 8px; padding-right: 8px; }
  .estages { display: grid; gap: 8px; margin-bottom: 10px; }
  .estage { min-width: 0; border: 1px solid var(--line); border-radius: 16px; background: var(--card2); color: inherit; font: inherit;
            padding: 10px 6px; text-align: center; cursor: pointer; display: flex; flex-direction: column; gap: 3px; }
  .estage b { font-size: 16px; color: var(--green); font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
  .estage .es-d { font-size: 12.5px; font-weight: 600; }
  .estage .es-t { font-size: 11px; color: var(--hint); }
  .estage.on { border-color: rgba(var(--ebr, 167,139,250),.9); background: rgba(var(--ebr, 139,92,246),.2); box-shadow: 0 0 0 1px rgba(var(--ebr, 167,139,250),.35); }
  .estage.future { opacity: .55; }
  .estage-box { border: 1px solid var(--line); border-radius: 16px; padding: 10px 12px 6px; background: rgba(var(--wr, 255,255,255),.03); }
  .emode { border: 1px solid var(--line); border-radius: 16px; padding: 10px 12px; margin-bottom: 10px; background: rgba(var(--wr, 255,255,255),.03); }
  .emode > summary { list-style: none; display: flex; align-items: center; gap: 8px; cursor: pointer; font-size: 14px; }
  .emode > summary::-webkit-details-marker { display: none; }
  .emode .es-arr { transition: transform .2s; color: var(--hint); }
  .emode[open] .es-arr { transform: rotate(180deg); }
  .emode-btn { border: 1px solid var(--line); border-radius: 14px; background: var(--card2); color: inherit; font: inherit; padding: 10px;
               text-align: left; cursor: pointer; display: flex; flex-direction: column; gap: 2px; min-width: 0; }
  .emode-btn span { font-size: 12px; color: var(--hint); }
  .per-row { display: flex; align-items: center; gap: 10px; margin-bottom: 8px; }
  .per-row > span:first-child { width: 72px; flex: none; font-size: 13px; font-weight: 600; }
  .per-row label { display: flex; align-items: center; gap: 6px; font-size: 13px; color: var(--hint); flex: none; }
  .per-row input { width: 64px; margin: 0; text-align: center; font-size: 16px; padding: 8px 4px; }
  .per-row .per-to { font-size: 13px; color: var(--hint); flex: 1; min-width: 0; }
  .own-row { display: flex; gap: 8px; margin-top: 8px; }
  .own-row label { flex: 1 1 0; min-width: 0; font-size: 12px; color: var(--hint); }
  .own-row input { margin: 4px 0 0; text-align: center; font-size: 16px; padding: 8px 4px; }
  .emode-btn.on { border-color: rgba(var(--ebr, 167,139,250),.9); background: rgba(var(--ebr, 139,92,246),.22); }
  .inv { padding: 11px 0; border-top: 1px solid var(--line); }
  .inv-top { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .inv-top b { font-variant-numeric: tabular-nums; }
  .chip { font-size: 12px; font-weight: 700; padding: 4px 10px; border-radius: 99px; white-space: nowrap; }
  .chip.pending { background: rgba(251,191,36,.16); color: var(--orange); }
  .chip.active { background: rgba(var(--ebr, 124,92,255),.22); color: var(--ea, #cfc6ff); }
  .chip.matured { background: rgba(52,211,153,.18); color: var(--green); }
  .chip.paid, .chip.rejected { background: var(--card2); color: var(--hint); }
  .inv .mini-bar > div { background: linear-gradient(90deg, var(--green), #10b981); box-shadow: none; }
  .inv-sub { font-size: 12.5px; margin-top: 4px; display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
  .inv-act { display: flex; gap: 8px; margin-top: 8px; }
  .inv-act .btn { flex: 1; }
  .plans { display: grid; grid-template-columns: repeat(auto-fit, minmax(90px, 1fr)); gap: 8px; margin-bottom: 10px; }
  .plans button { background: var(--card2); border: 1.5px solid var(--line); border-radius: 12px; padding: 9px 4px; line-height: 1.3; }
  .plans button b { display: block; font-size: 15px; }
  .plans button span { font-size: 12px; color: var(--hint); }
  .plans button.on { border-color: var(--accent); background: rgba(var(--ebr, 124,92,255),.18); }
  .inv-calc { background: var(--card2); border-radius: 12px; padding: 10px 12px; margin-bottom: 10px; font-size: 14px; line-height: 1.6; }
  .inv-calc b { color: var(--green); }
  .inv-h { font-size: 13px; color: var(--hint); font-weight: 600; margin: 12px 0 2px; }
  .lvl-row { padding: 10px 0; border-top: 1px solid var(--line); }
  .lvl-row:first-of-type { border-top: none; }
  .lvl-btns { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; margin-top: 8px; }
  .lvl-btns button { background: var(--card2); border: 1.5px solid var(--line); border-radius: 11px; padding: 8px 2px;
                     font-size: 13px; font-weight: 700; line-height: 1.25; }
  .lvl-btns button span { display: block; font-size: 11px; font-weight: 500; color: var(--hint); }
  .lvl-btns button.on { border-color: var(--accent); background: rgba(var(--ebr, 124,92,255),.2); }
  .mchips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
  .mchips span { background: var(--card2); border-radius: 9px; padding: 4px 8px; font-size: 12px; white-space: nowrap; }
  .chip.rating { background: rgba(251,191,36,.16); color: var(--orange); }
  details.inv-months summary { font-size: 12.5px; color: var(--ea, #8b7bff); cursor: pointer; margin-top: 6px; }
  details.inv-form summary { list-style: none; cursor: pointer; }
  .emonth summary::-webkit-details-marker { display: none; }
  .emonth[open] summary b:first-child { color: var(--ea, #cfc6ff); }
  .staff-act { padding: 14px 16px; }
  /* проекты руководителя */
  .ptask { display: flex; gap: 12px; align-items: flex-start; padding: 11px 0; border-top: 1px solid var(--line); }
  .ptask:first-child { border-top: none; }
  .pcheck { width: 26px; height: 26px; flex: none; border-radius: 50%; border: 2px solid var(--hint); background: none;
            padding: 0; display: flex; align-items: center; justify-content: center; font-size: 14px; margin-top: 1px; }
  .ptask.done .pcheck { background: var(--green); border-color: var(--green); color: #06281c; }
  .ptask .pbody { flex: 1; min-width: 0; cursor: pointer; }
  .role-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin: 4px 0 12px; }
  .role-tile { display: flex; flex-direction: column; align-items: flex-start; gap: 4px; padding: 12px; border-radius: 16px; text-align: left;
    background: rgba(var(--wr, 255,255,255),.05); border: 1px solid var(--line); color: inherit; cursor: pointer; min-width: 0; }
  .role-tile .ri { font-size: 24px; width: 40px; height: 40px; border-radius: 12px; display: flex; align-items: center; justify-content: center;
    background: rgba(var(--ebr, 167,139,250),.14); }
  .role-tile .rn { font-weight: 700; font-size: 14.5px; line-height: 1.2; word-break: break-word; }
  .role-tile .rc { font-size: 12px; color: var(--hint); }
  .role-tile.on { background: linear-gradient(150deg, rgba(var(--ebr, 167,139,250),.35), rgba(var(--ebr, 124,58,237),.35)); border-color: var(--eb, #a78bfa); box-shadow: 0 0 18px rgba(var(--ebr, 167,139,250),.25); }
  .role-tile.on .ri { background: rgba(var(--wr, 255,255,255),.18); }
  .role-new input { margin: 0 0 10px; }
  .pt-acts { display: flex; flex-direction: column; gap: 6px; flex: none; align-self: center; }
  .take-today { flex: none; align-self: center; border-color: rgba(var(--ebr, 167,139,250),.45) !important; color: var(--ea, #e9e3ff); }
  .ptask .pt { word-break: break-word; }
  .ptask.done .pt { color: var(--hint); text-decoration: line-through; }
  .pmeta { font-size: 12.5px; color: var(--hint); margin-top: 3px; display: flex; gap: 6px 10px; flex-wrap: wrap; }
  .pmeta .late { color: var(--red); font-weight: 600; }
  .pmeta .dl { color: var(--ea, #cfc6ff); }
  .prow { display: flex; align-items: center; gap: 12px; padding: 12px 0; border-top: 1px solid var(--line); cursor: pointer; }
  .prow:first-child { border-top: none; }
  .prow .f-ic { width: 40px; height: 40px; font-size: 20px; border-radius: 12px; flex: none; display: flex; align-items: center;
                justify-content: center; background: rgba(251,191,36,.14); }
  .add-row { display: flex; gap: 8px; }
  .add-row input { margin-bottom: 0; }
  .add-row .btn { flex: none; }
  .quick { display: flex; gap: 6px; flex-wrap: wrap; margin: 10px 0 0; }
  .quick button { background: var(--card2); border: 1.5px solid var(--line); border-radius: 99px; padding: 6px 12px; font-size: 13px; }
  .quick button.on { border-color: var(--accent); background: rgba(var(--ebr, 124,92,255),.2); }
  .day-h { font-size: 13px; font-weight: 700; margin: 12px 0 2px; }
  /* переключатель языка в профиле */
  .lang-switch { display: inline-flex; gap: 4px; margin-top: 10px; background: var(--card2); border: 1px solid var(--line);
                 border-radius: 11px; padding: 3px; }
  .lang-switch button { background: none; border-radius: 8px; padding: 5px 10px; font-size: 12.5px; font-weight: 700;
                        color: var(--hint); white-space: nowrap; }
  .lang-switch button.on { background: var(--accent); color: var(--et, #fff); }
  /* тексты на трёх языках */
  .ltabs { display: flex; gap: 6px; margin-bottom: 8px; }
  .ltabs button { flex: 1; background: var(--card2); border: 1.5px solid var(--line); border-radius: 11px; padding: 8px 4px;
                  font-size: 13.5px; font-weight: 700; }
  .ltabs button.on { border-color: var(--accent); background: rgba(var(--ebr, 124,92,255),.2); }
  .ltabs button .ok { color: var(--green); margin-left: 3px; }
  .lang-badges { display: inline-flex; gap: 4px; margin-left: 6px; }
  .lang-badges span { font-size: 10.5px; font-weight: 700; padding: 1px 6px; border-radius: 6px; background: var(--card2); color: var(--hint); }
  /* постинг */
  .po-lbl { font-size: 13px; color: var(--hint); margin: 12px 0 6px; }
  .po-post { padding: 11px 0; border-top: 1px solid var(--line); }
  .po-post:first-child { border-top: none; }
  .po-post .pt { white-space: pre-wrap; word-break: break-word; display: -webkit-box; -webkit-line-clamp: 3;
                 -webkit-box-orient: vertical; overflow: hidden; margin: 4px 0; }
  .chk { display: flex; gap: 10px; align-items: center; margin-top: 12px; font-size: 14px; cursor: pointer; }
  .chk input { width: 20px; height: 20px; margin: 0; flex: none; accent-color: var(--accent); }
  .day-h:first-child { margin-top: 0; }
  .staff-act summary { list-style: none; cursor: pointer; display: flex; justify-content: space-between; align-items: center; }
  .staff-act summary::-webkit-details-marker { display: none; }
  .staff-act summary .hint { font-size: 22px; transition: transform .2s; }
  .staff-act[open] summary .hint { transform: rotate(90deg); }
  .folder { display: flex; align-items: center; gap: 14px; width: 100%; text-align: left; color: var(--text);
            background: linear-gradient(110deg, rgba(52,211,153,.16), rgba(var(--ebr, 124,92,255),.14) 60%, var(--card));
            border: 1px solid rgba(52,211,153,.25); }
  .folder:active { transform: scale(.985); }
  .folder .f-ic { width: 48px; height: 48px; border-radius: 14px; flex: none; display: flex; align-items: center;
                  justify-content: center; font-size: 26px; background: rgba(52,211,153,.16); }
  .folder b { display: block; font-size: 16.5px; }
  .folder .f-sub { color: var(--hint); font-size: 13px; margin-top: 2px; }
  .folder .f-arrow { margin-left: auto; font-size: 26px; color: var(--hint); flex: none; }
  .f-badge { background: var(--red); color: var(--et, #fff); font-size: 12px; font-weight: 800; border-radius: 99px;
             padding: 2px 8px; margin-left: 6px; vertical-align: 2px; }
  .page-title { font-size: 22px; font-weight: 800; margin: 4px 0 4px; }
  .page-sub { color: var(--hint); font-size: 13.5px; margin-bottom: 14px; }
  details.inv-form summary::-webkit-details-marker { display: none; }

  .toast { position: fixed; left: 14px; right: 14px; bottom: 18px; background: var(--es, #2a2d4d); border: 1px solid var(--line);
           padding: 13px 15px; border-radius: 14px; white-space: pre-line; display: none; z-index: 9; box-shadow: 0 10px 30px rgba(0,0,0,.4); }
  /* стрелка свайпа «назад» от левого края */
  #swipe-back { position: fixed; left: 0; top: 50%; width: 40px; height: 40px; border-radius: 50%; z-index: 50;
                display: flex; align-items: center; justify-content: center; font-size: 26px; line-height: 1;
                color: var(--et, #fff); background: rgba(var(--sr, 42,45,77),.92); border: 1px solid rgba(var(--ebr, 168,140,255),.35);
                opacity: 0; pointer-events: none; transform: translate(-40px, -50%); transition: background .15s; }
  #swipe-back.ready { background: var(--eb, #7c5cff); }
  .app-hide { display: none !important; }

  /* ===== Тема RADI: чёрный + фиолетовое свечение, стеклянные карточки ===== */
  :root { --bg: #06050c; --card: #15112a; --card2: rgba(255,255,255,.06); --line: rgba(168,140,255,.16);
          --text: #f5f3ff; --hint: #a39dc6; --accent: #8b5cf6; --accent2: #6d5dfc;
          --glass: linear-gradient(160deg, rgba(44,33,82,.66), rgba(13,10,26,.82));
          --icon: linear-gradient(150deg, #b9a2ff 0%, #8b5cf6 45%, #5b21b6 100%); }
  body { background: var(--es, #06050c); background-image: none; }
  body::before { content: ""; position: fixed; inset: 0; z-index: -1; pointer-events: none;
    background: radial-gradient(460px 320px at 105% -4%, rgba(var(--ebr, 124,58,237),.42), transparent 70%),
                radial-gradient(420px 360px at -10% 104%, rgba(var(--ebr, 91,33,182),.32), transparent 70%),
                url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 400 800' preserveAspectRatio='none'%3E%3Cdefs%3E%3ClinearGradient id='g' x1='0' y1='0' x2='1' y2='1'%3E%3Cstop offset='0' stop-color='%23a78bfa' stop-opacity='.55'/%3E%3Cstop offset='1' stop-color='%234c1d95' stop-opacity='0'/%3E%3C/linearGradient%3E%3C/defs%3E%3Cpath d='M250 0C300 70 330 120 400 150V0Z' fill='url(%23g)' opacity='.55'/%3E%3Cpath d='M230 0C290 80 320 140 400 175' fill='none' stroke='%23a78bfa' stroke-opacity='.35' stroke-width='1.2'/%3E%3Cpath d='M270 0C315 60 345 100 400 120' fill='none' stroke='%23c4b5fd' stroke-opacity='.25'/%3E%3Cpath d='M400 600C340 660 310 740 230 800H400Z' fill='url(%23g)' opacity='.45'/%3E%3Cpath d='M400 570C330 640 300 730 205 800' fill='none' stroke='%23a78bfa' stroke-opacity='.3' stroke-width='1.2'/%3E%3C/svg%3E"); background-size: auto, auto, 100% 100%; }
  .card, .folder, .soon { background: var(--glass); border: 1px solid var(--line); border-radius: 24px;
    box-shadow: inset 0 1px 0 rgba(var(--wr, 255,255,255),.07), 0 12px 30px rgba(0,0,0,.35);
    -webkit-backdrop-filter: blur(14px); backdrop-filter: blur(14px); }
  .soon { border-color: rgba(var(--ebr, 168,140,255),.42); opacity: .8; }
  .f-ic, .folder .f-ic, .prow .f-ic { background: var(--icon) !important; border-radius: 16px !important;
    box-shadow: inset 0 1px 0 rgba(var(--wr, 255,255,255),.4), inset 0 -6px 12px rgba(var(--ebr, 46,16,101),.5), 0 6px 18px rgba(var(--ebr, 124,58,237),.42); }
  .folder .f-arrow { color: var(--ea, #c4b5fd); }
  .btn-main { background: linear-gradient(135deg, var(--eb, #a78bfa), var(--eb, #7c3aed) 60%, #6366f1); box-shadow: 0 8px 22px rgba(var(--ebr, 124,58,237),.45); }
  .btn-soft { background: rgba(var(--wr, 255,255,255),.06); border: 1px solid var(--line); }
  select, input, textarea { background: rgba(var(--wr, 255,255,255),.045); border-color: var(--line); }
  select:focus, input:focus, textarea:focus { border-color: rgba(var(--ebr, 167,139,250),.7); }
  .seg { background: rgba(var(--wr, 255,255,255),.04); border-color: var(--line); border-radius: 16px; }
  .seg button.on { background: linear-gradient(135deg, var(--eb, #8b5cf6), var(--eb, #6d28d9)); color: var(--on-t, #fff); box-shadow: 0 4px 14px rgba(var(--ebr, 124,58,237),.4); }
  .quick button.on, .plans button.on, .lvl-btns button.on, .ltabs button.on { border-color: var(--eb, #a78bfa); background: rgba(var(--ebr, 139,92,246),.22); }
  .s1, .s2, .s3 { background: var(--glass); }
  .stat { border-radius: 20px; }
  .motiv { background: linear-gradient(110deg, rgba(var(--ebr, 91,33,182),.55), rgba(var(--sr, 20,15,40),.85)); }
  .sheet { background: linear-gradient(180deg, var(--es, #1b1533), #0c0917); border-top-color: rgba(var(--ebr, 168,140,255),.3); }
  .toast { background: rgba(var(--sr, 32,24,60),.96); border-color: rgba(var(--ebr, 168,140,255),.3); }
  .inv-tiles > div, .pen-stats > div, .week div { background: rgba(var(--wr, 255,255,255),.05); }
  .inv-tiles > div { background: var(--glass); border: 1px solid var(--line); border-radius: 18px; }
  .link { color: var(--ea, #b9a2ff); }

  /* шапка: логотип RADI & CO. по центру */
  .brand-c { flex-direction: column; justify-content: center; gap: 4px; margin: 6px 0 16px; text-align: center; }
  .brand-logo { width: 62%; max-width: 280px; height: auto; display: block; filter: drop-shadow(0 2px 14px rgba(var(--ebr, 167,139,250),.35)); }
  .brand-c #br-sub { color: var(--hint); font-size: 11.5px; letter-spacing: .28em; text-transform: uppercase; }
  .load-logo { width: 55%; max-width: 240px; opacity: .9; animation: spPulse 1.6s ease-in-out infinite; margin: 18px auto; display: block; }
  #splash { position: fixed; inset: 0; z-index: 100; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 26px;
    background: radial-gradient(420px 320px at 85% 0%, rgba(var(--ebr, 124,58,237),.35), transparent 70%),
                radial-gradient(380px 320px at 0% 100%, rgba(var(--ebr, 91,33,182),.28), transparent 70%), var(--es, #06050c);
    transition: opacity .6s ease, visibility .6s; }
  .bday .bd-top { display: flex; align-items: center; gap: 12px; }
  .bday .bd-top span { display: block; font-size: 13px; color: var(--muted); }
  .bday .bd-top b { display: block; font-size: 22px; font-weight: 800; margin-top: 2px; font-variant-numeric: tabular-nums; }
  .bday #bd-btn { flex: none; padding: 12px 18px; }
  .bd-goal { height: 8px; border-radius: 8px; background: rgba(var(--wr, 255,255,255),.07); margin: 14px 0 6px; overflow: hidden; }
  .bd-goal i { display: block; height: 100%; width: 0; border-radius: 8px; background: linear-gradient(90deg, var(--eb, #7c3aed), var(--eb, #c4b5fd)); transition: width .6s; }
  .bd-goal-t { font-size: 12.5px; color: var(--muted); }
  .bd-stats { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-top: 12px; }
  .bd-stats div { background: rgba(var(--wr, 255,255,255),.04); border: 1px solid var(--line); border-radius: 14px; padding: 10px; text-align: center; }
  .bd-stats b { display: block; font-size: 17px; font-variant-numeric: tabular-nums; }
  .bd-stats span { font-size: 11.5px; color: var(--muted); }
  .bd-hist { margin-top: 12px; }
  .bd-hist summary { cursor: pointer; font-size: 14px; color: var(--muted); list-style: none; }
  .bd-row { display: flex; justify-content: space-between; padding: 9px 2px; border-bottom: 1px solid var(--line); font-size: 14px; font-variant-numeric: tabular-nums; }
  .bd-row:last-child { border-bottom: 0; }
  #rec { position: fixed; inset: 0; z-index: 90; display: flex; flex-direction: column; align-items: center; justify-content: center;
    gap: 18px; padding: 24px; background: radial-gradient(420px 320px at 50% 30%, rgba(var(--ebr, 124,58,237),.3), transparent 70%), var(--es, #06050c); }
  #rec.hidden { display: none; }
  .rec-code { text-align: center; color: var(--muted); font-size: 15px; }
  .rec-code b { display: block; font-size: 56px; color: var(--et, #fff); font-weight: 800; letter-spacing: 2px; margin-top: 4px; }
  .rec-ring { position: relative; width: min(72vw, 300px); aspect-ratio: 1; }
  .rec-ring svg { position: absolute; inset: -8px; width: calc(100% + 16px); height: calc(100% + 16px); transform: rotate(-90deg); }
  .rec-ring circle { fill: none; stroke: var(--ea, #a78bfa); stroke-width: 2.4; stroke-dasharray: 301.6; stroke-dashoffset: 301.6; stroke-linecap: round; }
  .rec-ring video { width: 100%; height: 100%; object-fit: cover; border-radius: 50%; transform: scaleX(-1); background: var(--es, #120f22);
    border: 1px solid var(--line); }
  .rec-ph { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; font-size: 54px; pointer-events: none; }
  .rec-hint { color: var(--muted); font-size: 14px; text-align: center; min-height: 20px; }
  .rec-btn { width: min(80vw, 320px); }
  .rec-x { background: none; border: 0; color: var(--muted); font-size: 15px; padding: 8px; }
  .crm-item { display: flex; gap: 12px; align-items: center; padding: 11px 0; border-bottom: 1px solid var(--line); cursor: pointer; }
  .crm-item:last-child { border-bottom: 0; }
  .crm-ava { width: 46px; height: 46px; border-radius: 50%; flex: none; display: flex; align-items: center; justify-content: center;
    font-weight: 800; font-size: 17px; background: linear-gradient(150deg, var(--eb, #a78bfa), var(--eb, #6d28d9)); color: var(--on-t, #fff); }
  .crm-item .mid { flex: 1; min-width: 0; }
  .crm-ava { position: relative; overflow: hidden; }
  .crm-ava img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
  .crm-item .nm { display: flex; justify-content: space-between; gap: 8px; }
  .crm-item .nm b { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .crm-item .nm span { color: var(--muted); font-size: 12px; white-space: nowrap; }
  .crm-item .pv { color: var(--muted); font-size: 13.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; margin-top: 2px; }
  .crm-tags { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 4px; }
  .crm-tag { font-size: 11px; padding: 2px 7px; border-radius: 999px; background: rgba(var(--wr, 255,255,255),.07); color: var(--muted); }
  .crm-tag.wait { background: rgba(251,191,36,.15); color: #fbbf24; }
  .crm-tag.del { background: rgba(248,113,113,.15); color: var(--red); }
  .crm-tag.win { background: rgba(52,211,153,.12); color: var(--green); }
  body.crm-open { background: radial-gradient(circle at 20% 20%, rgba(var(--ebr, 124,58,237),.10) 0 2px, transparent 3px) 0 0/34px 34px,
    radial-gradient(circle at 70% 60%, rgba(var(--ebr, 196,181,253),.07) 0 1.5px, transparent 2.5px) 0 0/26px 26px, var(--bg); }
  body.crm-open .wrap, body.crm-open main { padding-top: 0 !important; }
  .crm-bar { position: sticky; top: 0; z-index: 7; display: flex; align-items: center; gap: 8px; margin: 0 -16px 8px;
    padding: 8px 12px; background: rgba(var(--sr, 12,10,24),.86); backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px);
    border-bottom: 1px solid var(--line); }
  .crm-back { background: none; border: 0; color: var(--ea, #c4b5fd); font-size: 34px; line-height: 1; padding: 0 6px 4px; }
  .crm-head { flex: 1; min-width: 0; display: flex; align-items: center; gap: 10px; }
  .crm-head .crm-ava { width: 40px; height: 40px; font-size: 15px; }
  .crm-head b { display: block; font-size: 16px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .crm-head .st { font-size: 12.5px; color: var(--muted); }
  .crm-head .st.on { color: #86efac; }
  .crm-pin { display: flex; gap: 10px; align-items: center; margin: -8px -16px 8px; padding: 8px 16px; font-size: 13px;
    background: rgba(var(--sr, 12,10,24),.7); border-bottom: 1px solid var(--line); cursor: pointer; }
  .crm-pin i { width: 3px; align-self: stretch; background: var(--eb, #a78bfa); border-radius: 2px; }
  .crm-pin div { min-width: 0; flex: 1; }
  .crm-pin b { color: var(--ea, #c4b5fd); font-size: 12.5px; display: block; }
  .crm-pin span { color: var(--muted); display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  #crm-feed { display: flex; flex-direction: column; gap: 6px; padding-bottom: 130px; }
  .crm-day { align-self: center; font-size: 12px; color: var(--muted); background: rgba(var(--wr, 255,255,255),.06); padding: 3px 10px;
    border-radius: 999px; margin: 8px 0 2px; }
  .crm-msg { max-width: 82%; padding: 6px 10px 5px 12px; border-radius: 18px 18px 18px 6px; font-size: 15px; line-height: 1.35; word-wrap: break-word;
    background: rgba(var(--wr, 255,255,255),.07); border: 1px solid var(--line); align-self: flex-start; }
  .crm-msg.out { align-self: flex-end; border-radius: 18px 18px 6px 18px; background: linear-gradient(150deg, var(--eb, #7c3aed), var(--eb, #5b21b6));
    border-color: transparent; }
  .crm-msg.out .meta { color: rgba(var(--ear, 237,233,254),.75); }
  .crm-msg { background: var(--es, #1c1830); border-color: transparent; }
  .crm-msg.del { border: 1.5px dashed var(--red) !important; background: rgba(127,29,29,.35) !important; }
  .crm-msg .crm-tx { white-space: pre-wrap; }
  .crm-msg .meta { font-size: 11px; color: var(--muted); text-align: right; margin: 2px 0 0 12px; float: right; white-space: nowrap;
    position: relative; top: 4px; }
  .crm-msg::after { content: ""; display: block; clear: both; }
  .crm-msg .who { font-size: 12px; font-weight: 700; color: var(--ea, #c4b5fd); margin-bottom: 1px; white-space: normal; }
  .crm-msg.out .who { color: var(--ea, #e9d5ff); }
  .crm-msg img, .crm-msg video { max-width: 100%; border-radius: 12px; display: block; margin-bottom: 4px; }
  .crm-msg audio { width: 230px; max-width: 100%; }
  .vp { display: flex; align-items: center; gap: 10px; width: 250px; max-width: 100%; padding: 4px 0 2px; }
  .vp-btn { width: 42px; height: 42px; flex: none; border-radius: 50%; border: 0; font-size: 16px; color: var(--on-t, #fff); padding-left: 3px;
    background: linear-gradient(150deg, var(--eb, #a78bfa), var(--eb, #7c3aed)); box-shadow: 0 4px 14px rgba(var(--ebr, 124,58,237),.45); }
  .crm-msg.out .vp-btn { background: #fff; color: var(--ea, #6d28d9); }
  .vp-btn.on { padding-left: 0; }
  .vp-mid { flex: 1; min-width: 0; }
  .vp-bar { -webkit-appearance: none; appearance: none; width: 100%; height: 4px; margin: 8px 0 6px; border-radius: 4px; padding: 0;
    border: 0; background: linear-gradient(90deg, var(--eb, #c4b5fd) var(--p, 0%), rgba(var(--wr, 255,255,255),.22) var(--p, 0%)); }
  .vp-bar::-webkit-slider-thumb { -webkit-appearance: none; width: 14px; height: 14px; border-radius: 50%; background: #fff;
    box-shadow: 0 1px 4px rgba(0,0,0,.4); }
  .vp-bar::-moz-range-thumb { width: 14px; height: 14px; border-radius: 50%; background: #fff; border: 0; }
  .crm-msg.out .vp-bar { background: linear-gradient(90deg, #fff var(--p, 0%), rgba(var(--wr, 255,255,255),.3) var(--p, 0%)); }
  .vp-t { display: flex; justify-content: space-between; font-size: 11.5px; color: var(--muted); font-variant-numeric: tabular-nums; }
  .crm-msg.out .vp-t { color: rgba(var(--ear, 237,233,254),.8); }
  .vp-sp { flex: none; border: 0; border-radius: 10px; padding: 3px 7px; font-size: 12px; font-weight: 700; color: inherit;
    background: rgba(var(--wr, 255,255,255),.12); }
  .crm-msg video.circle { width: 220px; height: 220px; border-radius: 50%; object-fit: cover; }
  .crm-msg .old { font-size: 12.5px; color: var(--muted); border-left: 2px solid #fbbf24; padding-left: 6px; margin-top: 4px; white-space: pre-wrap; }
  .crm-foot { position: fixed; left: 0; right: 0; bottom: 0; padding: 10px 16px calc(10px + env(safe-area-inset-bottom));
    background: linear-gradient(180deg, transparent, var(--bg) 30%); z-index: 6; }
  .crm-foot > * { max-width: 600px; margin-left: auto; margin-right: auto; }
  .crm-note { text-align: center; font-size: 13px; color: var(--muted); background: rgba(var(--wr, 255,255,255),.06);
    border: 1px solid var(--line); border-radius: 14px; padding: 10px; margin-bottom: 8px; }
  .crm-comp { display: flex; align-items: flex-end; gap: 6px; background: var(--card); border: 1px solid var(--line);
    border-radius: 22px; padding: 6px; }
  .crm-comp.off { opacity: .45; pointer-events: none; }
  .crm-comp textarea { flex: 1; margin: 0; border: 0; background: none; resize: none; max-height: 140px; min-height: 22px;
    padding: 8px 4px; font-size: 16px; line-height: 1.35; font-family: inherit; color: inherit; }
  .crm-ib { width: 38px; height: 38px; flex: none; border-radius: 50%; display: flex; align-items: center; justify-content: center;
    font-size: 19px; background: rgba(var(--wr, 255,255,255),.06); border: 0; color: inherit; cursor: pointer; }
  .crm-send { width: 42px; height: 42px; flex: none; border-radius: 50%; border: 0; color: var(--on-t, #fff); font-size: 18px;
    background: linear-gradient(150deg, var(--eb, #a78bfa), var(--eb, #6d28d9)); }
  .crm-send:disabled { opacity: .5; }
  .crm-recbar { display: flex; align-items: center; gap: 10px; background: var(--card); border: 1px solid var(--line);
    border-radius: 22px; padding: 6px 6px 6px 16px; }
  .crm-recbar .dot { width: 10px; height: 10px; border-radius: 50%; background: #ef4444; animation: recBlink 1s infinite; }
  .crm-recbar b { font-variant-numeric: tabular-nums; }
  @keyframes recBlink { 50% { opacity: .2; } }
  .crm-sug { background: var(--card); border: 1px solid var(--line); border-radius: 16px; margin-bottom: 8px; max-height: 40vh; overflow: auto; }
  .crm-sug div { padding: 10px 14px; border-bottom: 1px solid var(--line); cursor: pointer; font-size: 14px; }
  .crm-sug div:last-child { border-bottom: 0; }
  .crm-sug div b { display: block; font-size: 13px; color: var(--ea, #c4b5fd); }
  .crm-sug div span { color: var(--muted); display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .crm-photo { display: flex; align-items: center; gap: 10px; background: var(--card); border: 1px solid var(--line);
    border-radius: 14px; padding: 6px; margin-bottom: 8px; font-size: 12.5px; color: var(--muted); }
  .crm-photo img { width: 46px; height: 46px; object-fit: cover; border-radius: 10px; }
  .crm-photo span { flex: 1; }
  .crm-photo button { background: none; border: 0; color: inherit; font-size: 18px; }
  #splash.out { opacity: 0; visibility: hidden; }
  /* заставка RADI ERP: белый фон; логотип проявляется из размытия → фиолетовый блик по буквам → плавный уход */
  #splash.erp-sp { background: #fff; gap: 34px; transition: opacity .55s ease, visibility .55s, transform .55s ease; }
  #splash.erp-sp.out { transform: scale(1.04); }
  .esp-logo { position: relative; width: 72%; max-width: 380px; aspect-ratio: 1130 / 209; }
  .esp-logo img { width: 100% !important; max-width: none !important; height: 100%; display: block;
    animation: espIn 1s cubic-bezier(.2,.8,.2,1) both !important; }
  .esp-shine { position: absolute; inset: 0; pointer-events: none;
    -webkit-mask: url(/static/radi-erp-logo.png) center / contain no-repeat; mask: url(/static/radi-erp-logo.png) center / contain no-repeat;
    background: linear-gradient(105deg, transparent 35%, rgba(167,139,250,.95) 48%, #7c3aed 52%, transparent 65%) no-repeat;
    background-size: 260% 100%; background-position: 130% 0; animation: espShine 1s ease-in-out .85s both; }
  .esp-line { opacity: 0; animation: espLate .4s ease 2.2s forwards; background: rgba(0,0,0,.07) !important; }
  .esp-line i { background: linear-gradient(90deg, transparent, #7c3aed, transparent) !important; }
  @keyframes espIn { from { opacity: 0; transform: scale(.9); filter: blur(12px); letter-spacing: .2em; } to { opacity: 1; transform: none; filter: blur(0); } }
  @keyframes espShine { from { background-position: 130% 0; } to { background-position: -30% 0; } }
  @keyframes espLate { to { opacity: 1; } }
  #splash img { width: 70%; max-width: 360px; animation: spIn 1.1s cubic-bezier(.2,.8,.2,1) both, spGlow 2.4s ease-in-out 1.1s infinite; }
  .sp-line { width: 120px; height: 2px; border-radius: 2px; background: rgba(var(--wr, 255,255,255),.08); overflow: hidden; }
  .sp-line i { display: block; width: 40%; height: 100%; background: linear-gradient(90deg, transparent, var(--eb, #c4b5fd), transparent);
    animation: spBar 1.2s ease-in-out infinite; }
  @keyframes spIn { from { opacity: 0; transform: scale(.94); filter: blur(8px); } to { opacity: 1; transform: none; filter: blur(0); } }
  @keyframes spGlow { 0%, 100% { filter: drop-shadow(0 0 0 rgba(var(--ebr, 167,139,250),0)); } 50% { filter: drop-shadow(0 0 18px rgba(var(--ebr, 167,139,250),.55)); } }
  @keyframes spPulse { 0%, 100% { opacity: .45; } 50% { opacity: 1; } }
  @keyframes spBar { from { transform: translateX(-120%); } to { transform: translateX(320%); } }
  /* шапка */
  .brand { display: flex; align-items: center; gap: 14px; margin: 2px 0 16px; }
  .logo-mark { width: 58px; height: 58px; border-radius: 18px; flex: none; display: flex; align-items: center; justify-content: center;
    background: radial-gradient(circle at 35% 25%, #2c2546, #0e0b1a 75%); border: 1px solid rgba(var(--wr, 255,255,255),.1);
    box-shadow: inset 0 1px 0 rgba(var(--wr, 255,255,255),.12), 0 8px 22px rgba(0,0,0,.5); }
  .logo-mark svg { width: 74%; }
  .brand-sep { width: 1px; align-self: stretch; margin: 6px 0; background: linear-gradient(transparent, rgba(var(--ebr, 196,181,253),.6), transparent); }
  .brand b { display: block; font-size: 19px; letter-spacing: .06em; font-weight: 700; }
  .brand span { color: var(--hint); font-size: 13.5px; }
  /* заголовок страницы */
  .hero { position: relative; overflow: hidden; display: flex; align-items: center; gap: 16px; padding: 18px; margin-bottom: 14px;
    border-radius: 24px; border: 1px solid rgba(var(--ebr, 168,140,255),.32);
    background: linear-gradient(115deg, rgba(var(--ebr, 88,60,170),.6), rgba(var(--sr, 28,20,56),.85) 60%, rgba(var(--sr, 12,9,24),.9)); }
  .hero::after { content: ""; position: absolute; right: -40px; top: -30px; width: 180px; height: 160px; pointer-events: none;
    background: radial-gradient(closest-side, rgba(var(--ebr, 167,139,250),.45), transparent); }
  .hero .logo-mark { width: 56px; height: 56px; background: none; border: none; box-shadow: none; }
  .hero .page-title { margin: 0; font-size: 21px; }
  .hero .page-sub { margin: 3px 0 0; }
  /* главная руководителя */
  .welcome { display: flex; align-items: center; gap: 14px; border-color: rgba(var(--ebr, 168,140,255),.38); }
  .welcome b { display: block; font-size: 18px; }
  .welcome .f-sub { color: var(--hint); font-size: 13.5px; margin-top: 3px; }
  .dash { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 14px; }
  .dtile { display: flex; align-items: center; gap: 10px; padding: 14px 12px; text-align: left; position: relative; margin: 0; min-width: 0; }
  .dtile .f-ic { width: 44px; height: 44px; font-size: 22px; flex: none; display: flex; align-items: center; justify-content: center; }
  .dtile b { display: block; font-size: 21px; font-variant-numeric: tabular-nums; white-space: nowrap; }
  .dtile span { color: var(--hint); font-size: 12.5px; display: block; line-height: 1.2; }
  .dtile i { position: absolute; right: 10px; bottom: 6px; font-style: normal; color: var(--ea, #c4b5fd); font-size: 18px; }
  .dtile > div:nth-child(2) { min-width: 0; }
  .dayc { width: 100%; text-align: left; border-color: rgba(var(--ebr, 168,140,255),.38); }
  .dayc .top { display: flex; align-items: center; gap: 14px; }
  .dayc .f-ic { width: 52px; height: 52px; font-size: 24px; display: flex; align-items: center; justify-content: center; flex: none; }
  .dayc .top span { color: var(--hint); font-size: 14px; }
  .dayc .top b { display: block; font-size: 28px; line-height: 1.1; }
  .day-pill { margin-left: auto; padding: 7px 12px; border-radius: 99px; background: rgba(0,0,0,.35); border: 1px solid var(--line);
    font-size: 13px; white-space: nowrap; color: var(--text) !important; }
  .dayc .bottom { display: flex; align-items: center; gap: 10px; margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--line);
    color: var(--hint); font-size: 14px; }
  .sec-h { font-size: 13px; color: var(--hint); font-weight: 700; letter-spacing: .04em; text-transform: uppercase; margin: 4px 4px 10px; }
  /* постинг: выбор аудитории в боте */
  .po-bot { width: 100%; margin-bottom: 4px; }
  .po-bot-head { width: 100%; display: flex; justify-content: space-between; align-items: center; gap: 8px; text-align: left;
    background: rgba(var(--wr, 255,255,255),.05) !important; border: 1.5px solid var(--line) !important; border-radius: 14px !important;
    padding: 12px 14px !important; font-size: 14px !important; font-weight: 700; }
  .po-bot-head.on { border-color: var(--eb, #a78bfa) !important; background: rgba(var(--ebr, 139,92,246),.18) !important; }
  .po-bot-cur { color: #d8ccff; font-weight: 600; font-size: 13px; white-space: nowrap; display: flex; align-items: center; gap: 6px; }
  .po-caret { display: inline-block; transition: transform .2s; color: var(--ea, #c4b5fd); }
  .po-bot-list { display: flex; flex-direction: column; gap: 6px; margin-top: 6px; }
  .po-bot-list button { display: flex; justify-content: space-between; align-items: center; text-align: left; width: 100%;
    background: rgba(var(--wr, 255,255,255),.03) !important; border: 1px solid var(--line) !important; border-radius: 12px !important;
    padding: 11px 14px !important; font-size: 14px !important; }
  .po-bot-list button.on { border-color: var(--eb, #a78bfa) !important; background: rgba(var(--ebr, 139,92,246),.2) !important; }
  /* команда: список сотрудников */
  .emp-row { display: flex; align-items: center; gap: 12px; width: 100%; background: none; padding: 12px 0; border-top: 1px solid var(--line); }
  .emp-row:first-child { border-top: none; }
  .emp-row .ava { width: 50px; height: 50px; padding: 2px; box-shadow: none; flex: none; }
  .emp-row .ava > div, .emp-row .ava > img { font-size: 18px; border-width: 2px; }
  .emp-row b { display: block; font-size: 15.5px; }
  .emp-badges { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 4px; }
  .emp-badges:empty { display: none; }
  /* ERP: продажи — экраны в стиле кассы */
  .sh-head { display: flex; align-items: center; justify-content: space-between; margin: 2px 2px 14px; }
  .sh-title { font-size: 30px; font-weight: 800; letter-spacing: -.5px; }
  .sh-icon { width: 48px; height: 48px; border-radius: 50%; background: rgba(var(--wr, 255,255,255),.07) !important; border: 1px solid var(--line);
    font-size: 20px; display: flex; align-items: center; justify-content: center; }
  .chips { display: flex; gap: 8px; overflow-x: auto; padding-bottom: 4px; margin-bottom: 12px; scrollbar-width: none; }
  .chips::-webkit-scrollbar { display: none; }
  .chips button { flex: none; padding: 9px 14px; border-radius: 99px; background: rgba(var(--wr, 255,255,255),.05); border: 1.5px solid var(--line);
    font-weight: 600; font-size: 13.5px; white-space: nowrap; }
  .chips button.on { border-color: var(--eb, #a78bfa); background: rgba(var(--ebr, 139,92,246),.22); color: var(--ea, #e9e3ff); }
  .big-sum { font-size: 34px; font-weight: 800; color: var(--ea, #b9a2ff); font-variant-numeric: tabular-nums; }
  .big-sum small { font-size: 18px; color: var(--hint); font-weight: 700; }
  .bars { display: flex; align-items: flex-end; gap: 3px; height: 110px; margin-top: 12px; }
  /* главная: плитки и большой график */
  .hm-k { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 12px; }
  .hm-k .hm-t { margin: 0; padding: 14px 14px 12px; display: flex; flex-direction: column; gap: 8px; min-width: 0; }
  .hm-th { display: flex; align-items: center; gap: 9px; font-size: 13.5px; font-weight: 600; min-width: 0; }
  .hm-th span:last-child { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .hm-ic { width: 34px; height: 34px; flex: none; border-radius: 10px; display: grid; place-items: center; color: #7c3aed; background: rgba(124,58,237,.12); }
  .hm-ic svg { width: 19px; height: 19px; }
  .hm-tv { display: flex; align-items: flex-end; justify-content: space-between; gap: 6px; }
  .hm-tv > div:first-child { min-width: 0; }
  .hm-n { font-size: 22px; font-weight: 800; letter-spacing: -.02em; font-variant-numeric: tabular-nums; white-space: nowrap; }
  .hm-n small { font-size: 12px; font-weight: 600; color: var(--hint); }
  .hm-d { font-size: 12px; margin-top: 3px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .hm-d b.up { color: #16a34a; } .hm-d b.dn { color: #dc2626; }
  .hm-sp { width: 64px; height: 28px; color: #8b5cf6; flex: none; opacity: .85; }
  .hm-mb { display: flex; align-items: flex-end; gap: 3px; height: 30px; flex: none; }
  .hm-mb i { width: 6px; border-radius: 2px; background: #a78bfa; } .hm-mb i:last-child { background: #7c3aed; }
  .hm-dn { width: 42px; height: 42px; flex: none; border-radius: 50%; background: conic-gradient(#7c3aed calc(var(--p) * 1%), rgba(124,58,237,.18) 0);
    -webkit-mask: radial-gradient(circle, transparent 54%, #000 55%); mask: radial-gradient(circle, transparent 54%, #000 55%); }
  .hm-ch-h { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  @media (max-width: 700px) {
    .hm-k .hm-t { position: relative; padding: 12px 12px 11px; }
    .hm-th { padding-right: 0; font-size: 12.5px; } .hm-th .hm-ic { width: 30px; height: 30px; } .hm-ic svg { width: 17px; height: 17px; }
    .hm-tv { display: block; } .hm-n { font-size: 19px; } .hm-n small { font-size: 10.5px; }
    .hm-tv > :last-child:not(:first-child) { position: absolute; right: 11px; top: 12px; }
    .hm-th span:last-child { padding-right: 34px; white-space: normal; line-height: 1.2; }
    .hm-sp { width: 34px; height: 22px; } .hm-mb { height: 22px; gap: 2px; } .hm-mb i { width: 4px; } .hm-dn { width: 28px; height: 28px; }
    .hm-dt { display: none; }
    .hm-seg { order: 3; width: 100%; } .hm-seg button { flex: 1; }
  }
  .hm-seg { display: flex; background: rgba(124,58,237,.08); border-radius: 12px; padding: 3px; }
  .hm-seg button { background: none; border: 0; font: inherit; font-size: 13px; padding: 6px 11px; border-radius: 9px; color: var(--hint); cursor: pointer; }
  .hm-seg button.on { background: #7c3aed; color: #fff; font-weight: 600; }
  .hm-dl { width: 34px; height: 34px; border-radius: 10px; border: 0; background: rgba(124,58,237,.08); color: var(--text); display: grid; place-items: center; cursor: pointer; flex: none; }
  .hm-dl svg { width: 18px; height: 18px; }
  .hm-ch { display: flex; gap: 8px; height: 190px; margin-top: 14px; }
  .hm-y { display: flex; flex-direction: column; justify-content: space-between; font-size: 10.5px; color: var(--hint); text-align: right; min-width: 30px; transform: translateY(-6px); padding-bottom: 0; }
  .hm-y span { height: 12px; line-height: 12px; }
  .hm-pl { position: relative; flex: 1; min-width: 0; }
  .hm-gr { position: absolute; inset: 0; display: flex; flex-direction: column; justify-content: space-between; pointer-events: none; }
  .hm-gr i { border-top: 1px dashed rgba(127,127,127,.22); } .hm-gr i:last-child { border-top: 1px solid rgba(127,127,127,.35); }
  .hm-bs { position: absolute; inset: 0; display: flex; align-items: flex-end; }
  .hm-bs > div { flex: 1; height: 100%; display: flex; align-items: flex-end; cursor: pointer; min-width: 0; }
  .hm-bs i { display: block; width: 100%; border-radius: 5px 5px 0 0; background: linear-gradient(180deg, #8b5cf6, #6d28d9); opacity: .88; transition: opacity .15s; }
  .hm-bs > div.on i, .hm-bs > div:hover i { opacity: 1; background: linear-gradient(180deg, #a78bfa, #7c3aed); }
  .hm-tip { position: absolute; z-index: 3; pointer-events: none; background: var(--bg, #fff); color: var(--text); border-radius: 10px; padding: 7px 10px; white-space: nowrap;
    box-shadow: 0 6px 22px rgba(0,0,0,.16); font-size: 12.5px; display: flex; flex-direction: column; }
  .hm-tip b { display: flex; align-items: center; gap: 6px; } .hm-tip b::before { content: ""; width: 8px; height: 8px; border-radius: 50%; background: #7c3aed; }
  .hm-tip span { color: var(--hint); font-size: 11px; padding-left: 14px; }
  .hm-x { display: flex; margin: 6px 0 0 38px; font-size: 10.5px; color: var(--hint); }
  .hm-x span { flex: 1; text-align: center; white-space: nowrap; min-width: 0; overflow: visible; }
  .bars div { flex: 1; background: linear-gradient(180deg, var(--eb, #a78bfa), var(--eb, #6d28d9)); border-radius: 4px 4px 0 0; min-height: 2px; opacity: .9; }
  .bars-x { display: flex; justify-content: space-between; font-size: 10.5px; color: var(--hint); margin-top: 4px; }
  .kv { display: flex; justify-content: space-between; align-items: center; padding: 11px 0; border-top: 1px solid var(--line); gap: 10px; }
  .kv:first-of-type { border-top: none; }
  .kv b { color: var(--ea, #b9a2ff); font-variant-numeric: tabular-nums; white-space: nowrap; }
  .dot-c { width: 12px; height: 12px; border-radius: 50%; display: inline-block; margin-right: 8px; vertical-align: -1px; }
  .cat-row { display: flex; align-items: center; gap: 12px; padding: 10px 0; border-top: 1px solid var(--line); }
  .cat-row:first-child { border-top: 0; }
  .cat-img { width: 58px; height: 58px; flex: 0 0 58px; border-radius: 16px; border: 1px solid var(--line); object-fit: cover;
    display: flex; align-items: center; justify-content: center; font-size: 24px; background: rgba(var(--wr, 255,255,255),.04); }
  .cat-info { flex: 1; min-width: 0; } .cat-info b { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .cat-price { color: var(--ea, #b9a2ff); font-weight: 700; margin: 2px 0; }
  .cat-add { width: 44px; height: 44px; border-radius: 14px; border: 0; background: var(--eb, #8b5cf6); color: var(--on-t, #fff); font-size: 22px; }
  .cat-cart { position: sticky; bottom: 96px; width: 100%; padding: 16px; border-radius: 20px; font-size: 16px; box-shadow: 0 8px 30px rgba(0,0,0,.5); }
  .qty { display: flex; align-items: center; gap: 8px; } .qty span { min-width: 18px; text-align: center; font-weight: 700; }
  .qty button { width: 34px; height: 34px; border-radius: 12px; border: 1px solid var(--line); background: rgba(var(--wr, 255,255,255),.06); color: inherit; font-size: 18px; }
  .done-ok { width: 64px; height: 64px; margin: 0 auto; border-radius: 50%; background: #22c55e; color: var(--et, #fff); font-size: 34px;
    font-weight: 800; display: flex; align-items: center; justify-content: center; }
  .pad-sum { text-align: center; font-size: 46px; font-weight: 800; padding: 22px 0 6px; font-variant-numeric: tabular-nums; }
  .pad-sum small { font-size: 22px; color: var(--hint); }
  .pad-parts { text-align: center; color: var(--hint); font-size: 13px; min-height: 18px; margin-bottom: 12px; }
  .numpad { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; }
  .numpad button { height: 68px; border-radius: 20px; background: rgba(var(--wr, 255,255,255),.06); border: 1px solid var(--line);
    font-size: 28px; font-weight: 700; }
  .numpad button:active { background: rgba(var(--ebr, 139,92,246),.3); }
  .numpad .fn { color: var(--hint); font-size: 24px; }
  .row-btn { display: flex; align-items: center; gap: 14px; width: 100%; text-align: left; padding: 18px 16px !important; margin-bottom: 10px; }
  .row-btn .ri { font-size: 22px; width: 28px; text-align: center; flex: none; }
  .row-btn .rt { flex: 1; min-width: 0; }
  .row-btn .rt b { display: block; font-size: 16.5px; }
  .row-btn .rt span { color: var(--ea, #b9a2ff); font-size: 14px; font-weight: 600; }
  .row-btn .ra { color: var(--ea, #b9a2ff); font-weight: 700; font-size: 14px; white-space: nowrap; }
  .bottom-bar { position: sticky; bottom: 88px; display: grid; grid-template-columns: 1fr 1.3fr; gap: 10px; z-index: 5;
    margin: 6px -14px 0; padding: 18px 14px 10px; background: linear-gradient(to top, var(--es, #06050c) 78%, rgba(var(--sr, 6,5,12),0)); }
  .bottom-bar .btn-soft { background: #1d1833 !important; }
  .bottom-bar .btn { padding: 17px 10px; border-radius: 20px; font-size: 16px; }
  /* продажа: выбранные клиент и продавец — зелёный только сам выбор (имя, номер), строка обычная */
  .row-btn.sel-ok .rt > span, body.erp-ui #view-shop .row-btn.sel-ok .rt > span { color: #30d158 !important; font-weight: 600; }
  .row-btn.sel-ok .rt b::after { content: " ✓"; font-weight: 800; color: #30d158; }
  .exn { display: flex; gap: 6px; margin: 6px 0 0; } .exn button { flex: 1; padding: 9px 0; border-radius: 10px; border: 1px solid var(--line, rgba(127,127,127,.25)); background: transparent; color: inherit; font-weight: 700; font-size: 15px; cursor: pointer; }
  .exn button.on { background: var(--accent, #0a84ff); border-color: transparent; color: #fff; }
  .ic-tg { display: flex; gap: 8px; margin-top: 10px; } .ic-tg button { flex: 1; padding: 8px 6px; border-radius: 10px; border: 1px solid var(--line, rgba(127,127,127,.25)); background: transparent; color: inherit; font-size: 13px; font-weight: 600; cursor: pointer; text-align: center; }
  .ic-tg button.ok { color: #30d158; border-color: rgba(48,209,88,.5); } .ic-tg button:disabled { cursor: default; }
  .xqr-box { background: #fff; border-radius: 14px; padding: 10px; max-width: 260px; margin: 8px auto; } .xqr-box svg { width: 100%; height: auto; display: block; }
  .cc-inst { display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); gap: 10px; }
  .cc-inst .cc-ic { margin: 0; padding: 14px 16px; } .cc-inst .cc-ic .pmeta { margin-top: 6px; }
  #ptr { position: fixed; top: calc(env(safe-area-inset-top, 0px) + 8px); left: 50%; z-index: 9999; width: 40px; height: 40px; border-radius: 50%;
    transform: translate(-50%, -46px); opacity: 0; pointer-events: none; display: grid; place-items: center;
    background: var(--card, #fff); box-shadow: 0 6px 20px rgba(0,0,0,.25); transition: opacity .15s; }
  #ptr i { width: 20px; height: 20px; border-radius: 50%; border: 2.5px solid rgba(139,92,246,.35); border-top-color: #8b5cf6; display: block; }
  #ptr.ready i { border-color: #8b5cf6; border-top-color: transparent; }
  #ptr.spin { transition: transform .2s, opacity .15s; } #ptr.spin i { animation: ptrSpin .7s linear infinite; }
  @keyframes ptrSpin { to { transform: rotate(360deg); } }
  .pay-tiles { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .pay-tile { border-radius: 20px; padding: 20px 10px 16px !important; text-align: center; background: rgba(var(--wr, 255,255,255),.05) !important;
    border: 1.5px solid var(--line) !important; }
  .pay-tile .pi { font-size: 26px; display: block; margin-bottom: 8px; }
  .pay-tile b { font-size: 15.5px; }
  .pay-tile.on { border-color: var(--eb, #a78bfa) !important; background: rgba(var(--ebr, 139,92,246),.24) !important; box-shadow: 0 0 0 3px rgba(var(--ebr, 139,92,246),.18); }
  .pay-tile input { margin: 10px 0 0; padding: 9px; text-align: center; }
  .to-pay { text-align: center; font-weight: 700; margin: 4px 0 2px; }
  .tx-date { display: flex; justify-content: space-between; font-weight: 800; font-size: 17px; margin: 14px 4px 8px; }
  .tx { padding: 14px 0; border-top: 1px solid var(--line); cursor: pointer; }
  .tx:first-child { border-top: none; }
  .tx-a { color: var(--ea, #b9a2ff); font-weight: 800; }
  .pill { display: inline-flex; align-items: center; gap: 6px; padding: 6px 12px; border-radius: 99px; background: rgba(var(--wr, 255,255,255),.07); font-size: 13px; font-weight: 600; }
  .menu-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .menu-grid button { padding: 22px 10px !important; text-align: center; font-weight: 700; font-size: 15px; }
  .menu-grid button span { display: block; font-size: 26px; margin-bottom: 6px; }
  .mod-h { display: flex; align-items: center; gap: 12px; padding-bottom: 12px; margin-bottom: 12px; border-bottom: 1px solid var(--line); }
  .mod-h span { width: 44px; height: 44px; border-radius: 50%; display: grid; place-items: center; font-size: 22px; background: rgba(var(--ebr, 139,92,246),.18); }
  .mod-h b { font-size: 20px; }
  .mod-grid button { padding: 18px 8px !important; font-size: 14.5px; }
  .mod-grid button small { display: block; font-size: 11px; color: var(--hint); font-weight: 600; margin-top: 3px; }
  .mod-off { opacity: .45; }
  .bd-btn { width: 100%; text-align: left; padding: 14px 16px; font-weight: 700; }
  .wheel { position: relative; display: grid; grid-template-columns: .8fr 1.6fr 1fr; height: 220px; overflow: hidden; margin: 4px 0;
    -webkit-mask-image: linear-gradient(transparent, #000 30%, #000 70%, transparent); mask-image: linear-gradient(transparent, #000 30%, #000 70%, transparent); }
  .wcol { height: 220px; overflow-y: auto; scroll-snap-type: y mandatory; scrollbar-width: none; position: relative; z-index: 1; overscroll-behavior: contain; }
  .wcol::-webkit-scrollbar { display: none; }
  .wpad { height: 88px; }
  .wit { height: 44px; line-height: 44px; text-align: center; scroll-snap-align: center; font-size: 19px; color: var(--hint); transition: color .15s, transform .15s; }
  .wit.on { color: var(--text, #fff); font-weight: 700; transform: scale(1.06); }
  .wsel { position: absolute; left: 0; right: 0; top: 88px; height: 44px; border-radius: 12px; background: rgba(var(--ebr, 139,92,246),.18); pointer-events: none; }
  .cl-stats { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .cl-stats .card { padding: 14px !important; margin-bottom: 0; }
  .cl-stats .card b { font-size: 19px; display: block; margin-top: 4px; }
  .cl-stats + .card, .cl-stats + .chips { margin-top: 10px; }
  .cl-ava { width: 64px; height: 64px; border-radius: 50%; margin: 0 auto 8px; display: grid; place-items: center; font-size: 28px; font-weight: 800;
    background: linear-gradient(135deg, var(--eb, #8b5cf6), #6366f1); color: var(--on-t, #fff); }
  .rp-bar { margin-top: 10px; font-size: 13.5px; }
  .rp-bar i { display: block; height: 6px; border-radius: 6px; margin-top: 5px; background: linear-gradient(90deg, var(--eb, #8b5cf6), #60a5fa); }
  /* ERP: продажи */
  .sw { position: relative; width: 50px; height: 30px; flex: none; display: inline-block; }
  .sw input { opacity: 0; width: 0; height: 0; position: absolute; }
  .sw span { position: absolute; inset: 0; border-radius: 99px; background: rgba(var(--wr, 255,255,255),.14); transition: .2s; cursor: pointer; }
  .sw span::before { content: ""; position: absolute; left: 3px; top: 3px; width: 24px; height: 24px; border-radius: 50%;
    background: #fff; transition: .2s; box-shadow: 0 2px 6px rgba(0,0,0,.4); }
  .sw input:checked + span { background: linear-gradient(135deg, #34d399, #10b981); }
  .sw input:checked + span::before { transform: translateX(20px); }
  .sw-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 10px 0; border-top: 1px solid var(--line); }
  .sw-row:first-child { border-top: none; }
  .f-lbl { font-size: 12.5px; color: var(--hint); margin: 10px 0 5px; }
  .two { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
  .sv-top { display: flex; justify-content: space-between; align-items: center; gap: 10px; }
  .sv-acts { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
  .sv-mi { display: flex; align-items: center; gap: 12px; width: 100%; padding: 14px 16px; margin-bottom: 8px; border-radius: 14px;
           background: var(--card2); color: var(--text); font-size: 15.5px; font-weight: 600; text-align: left; }
  .sv-mi > span:first-child { width: 22px; text-align: center; }
  .sv-eh { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .sv-pr { display: grid; grid-template-columns: 1fr 1fr 34px; gap: 8px; align-items: center; background: var(--card2); border-radius: 14px; padding: 6px 8px 6px 14px; margin-top: 8px; }
  .sv-pr input { margin: 0; text-align: right; }
  .sv-px { width: 30px; height: 30px; border-radius: 50%; background: var(--red); color: #fff; font-weight: 700; }
  .pay-row { display: grid; grid-template-columns: 1.3fr 1fr auto; gap: 6px; align-items: center; margin-bottom: 6px; }
  .pay-row select, .pay-row input { margin: 0; }
  .cl-card { background: rgba(var(--ebr, 139,92,246),.14); border: 1px solid rgba(var(--ebr, 167,139,250),.35); border-radius: 14px; padding: 10px 12px; margin: 8px 0; }
  .tot { background: rgba(var(--wr, 255,255,255),.05); border-radius: 12px; padding: 10px 12px; margin-top: 10px; font-size: 13.5px; line-height: 1.7; }
  .sale { padding: 11px 0; border-top: 1px solid var(--line); }
  .sale:first-child { border-top: none; }
  .badge { font-size: 11px; font-weight: 700; padding: 2px 7px; border-radius: 7px; background: rgba(var(--wr, 255,255,255),.08); margin-right: 4px; }
  .st-row { padding: 10px 0; border-top: 1px solid var(--line); }
  .st-row:first-child { border-top: none; }
  .perm-chk { display: flex; flex-wrap: wrap; gap: 6px 12px; font-size: 12.5px; margin-top: 6px; }
  .perm-chk label { display: flex; align-items: center; gap: 5px; }
  .perm-chk input { width: 16px; height: 16px; margin: 0; accent-color: var(--accent); }
  /* мобильное приложение: без выделения и копирования текста */
  html.app body { -webkit-user-select: none; user-select: none; -webkit-touch-callout: none; }
  html.app input, html.app textarea { -webkit-user-select: text; user-select: text; }
  /* на компьютере в ERP текст выделяется и копируется мышкой (имя, телефон, договор, заметки, таблицы); кнопки и меню — нет */
  /* RADI ERP (компьютер, Windows, телефон): выделенный текст копируется (Ctrl+C, правая кнопка, долгое нажатие); кнопки и меню — нет */
  html.app body.erp-ui { -webkit-user-select: text; user-select: text; -webkit-touch-callout: default; }
  html.app body.erp-ui button, html.app body.erp-ui .seg, html.app body.erp-ui #erp-side, html.app body.erp-ui .ds-g, html.app body.erp-ui .tabbar,
  html.app body.erp-ui .pay-tile, html.app body.erp-ui .chips { -webkit-user-select: none; user-select: none; }
  html.app body.erp-ui button .rt span, html.app body.erp-ui .tbl td, html.app body.erp-ui .tbl th, html.app body.erp-ui .sale, html.app body.erp-ui .tx,
  html.app body.erp-ui .ch-det { -webkit-user-select: text; user-select: text; }
  .app-only { display: none; }
  html.app .app-only { display: block; }
  /* нижнее меню */
  .tabbar { position: fixed; left: 12px; right: 12px; bottom: 12px; max-width: 536px; margin: 0 auto; z-index: 8;
    display: grid; grid-template-columns: repeat(4, 1fr); padding: 8px 6px; border-radius: 26px;
    background: rgba(var(--sr, 18,14,34),.86); border: 1px solid rgba(var(--ebr, 168,140,255),.25);
    -webkit-backdrop-filter: blur(18px); backdrop-filter: blur(18px); box-shadow: 0 12px 34px rgba(0,0,0,.55); }
  .tabbar button { background: none; display: flex; flex-direction: column; align-items: center; gap: 4px; padding: 6px 2px;
    font-size: 12px; color: var(--hint); font-weight: 600; }
  .tabbar svg { width: 24px; height: 24px; }
  .tabbar button.on { color: var(--ea, #b9a2ff); }
  .tabbar button.on svg { filter: drop-shadow(0 0 8px rgba(var(--ebr, 167,139,250),.8)); }
  body.has-tabs .wrap { padding-bottom: 110px; }
  body.has-tabs .toast { bottom: 96px; }

  /* ===== RADI ERP — стиль Apple (цвета прежние, фиолетовые). Только в разделе ERP: body.erp-ui ===== */
  body.erp-ui { font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "SF Pro Display", "Helvetica Neue", Inter, system-ui, sans-serif;
    -webkit-font-smoothing: antialiased; letter-spacing: -.012em; font-variant-numeric: tabular-nums; background: var(--es, #07060e); }
  body.erp-ui::before { background: radial-gradient(520px 380px at 100% -8%, rgba(var(--ebr, 124,58,237),.34), transparent 70%),
    radial-gradient(480px 420px at -12% 108%, rgba(var(--ebr, 91,33,182),.26), transparent 70%), var(--es, #07060e) !important; }
  body.erp-ui .sh-head { margin: 6px 4px 16px; }
  body.erp-ui .sh-title { font-size: 34px; font-weight: 700; letter-spacing: -.035em; }
  body.erp-ui #shop-sub { font-size: 13px !important; color: rgba(var(--lr, 235,235,245),.6); font-weight: 500; }
  body.erp-ui .sh-icon { width: 40px; height: 40px; background: rgba(118,118,128,.24) !important; border: 0; font-size: 20px; color: var(--ea, #c4b5fd);
    -webkit-backdrop-filter: blur(20px); backdrop-filter: blur(20px); }
  body.erp-ui #view-shop .card, body.erp-ui .sheet .card { background: rgba(var(--sr, 30,26,52),.55); border: .5px solid rgba(var(--wr, 255,255,255),.09); border-radius: 22px;
    box-shadow: inset 0 .5px 0 rgba(var(--wr, 255,255,255),.08), 0 10px 30px rgba(0,0,0,.28); }
  body.erp-ui .sheet .card { -webkit-backdrop-filter: none; backdrop-filter: none; background: rgba(var(--wr, 255,255,255),.06); box-shadow: none; }
  body.erp-ui #view-shop button.card, body.erp-ui .sheet button.card { transition: transform .18s cubic-bezier(.2,.8,.2,1), background .2s; }
  body.erp-ui #view-shop button.card:active, body.erp-ui .sheet button.card:active, body.erp-ui .btn:active { transform: scale(.97); }
  body.erp-ui #view-shop b, body.erp-ui #view-shop h3 { letter-spacing: -.02em; }
  body.erp-ui .hint { color: rgba(var(--lr, 235,235,245),.58); }
  body.erp-ui .kv { border-top: .5px solid rgba(var(--wr, 255,255,255),.08); padding: 12px 0; }
  body.erp-ui .kv span { color: rgba(var(--lr, 235,235,245),.72); }
  body.erp-ui .big-sum { font-weight: 700; letter-spacing: -.03em; color: var(--et, #fff); }
  body.erp-ui .big-sum small { font-weight: 600; font-size: 16px; }
  body.erp-ui .tx-a { color: var(--ea, #c4b5fd); font-weight: 600; }
  body.erp-ui .tx, body.erp-ui .sale { border-top: .5px solid rgba(var(--wr, 255,255,255),.08); }
  body.erp-ui .tx-date { font-size: 20px; font-weight: 700; letter-spacing: -.02em; margin: 20px 6px 8px; }
  body.erp-ui .pill { background: rgba(118,118,128,.22); font-weight: 500; }
  /* ===== RADI ERP на компьютере (body.erp-desk, экран от 1100px): меню слева, таблицы, панель справа ===== */
  #erp-side { display: none; }
  body.erp-desk #erp-side { display: flex; flex-direction: column; position: fixed; left: 0; top: 0; bottom: 0; width: 260px; padding: 22px 12px 16px;
    background: rgba(var(--sr, 16,12,32),.94); border-right: .5px solid rgba(var(--wr, 255,255,255),.08); z-index: 15; overflow-y: auto; }
  body.erp-desk #shop-nav, body.erp-desk .app-only { display: none !important; }
  body.erp-desk .wrap { max-width: none; margin: 0 0 0 260px; padding: 26px 36px 40px; }
  body.erp-desk #view-shop .sh-head { max-width: none; }
  body.erp-desk #shop-body { max-width: 1200px; }
  body.erp-desk[data-stab="catalog"] #shop-body, body.erp-desk[data-stab="home"] #shop-body { max-width: none; }
  body.erp-desk[data-stab="sell"] #shop-body { max-width: 640px; }
  body.erp-desk[data-stab="sell"] #shop-body:has(> .sell2) { max-width: 1240px; }
  .sell2 { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 0 24px; align-items: start; }
  .sell2 #sell-r .bottom-bar { position: static; padding: 0; margin: 6px 0 0 !important; background: none !important; }
  .ds-logo { display: flex; align-items: center; gap: 10px; padding: 0 10px 14px; }
  .ds-logo span { width: 34px; height: 34px; border-radius: 10px; background: linear-gradient(135deg, var(--eb, #a78bfa), var(--eb, #6d28d9)); display: grid; place-items: center; font-weight: 800; color: var(--on-t, #fff); }
  .ds-logo b { font-size: 16px; letter-spacing: .12em; }
  .ds-nav { flex: 1; }
  .ds-g { margin-top: 4px; }
  #erp-side .ds-h, #erp-side .ds-home { display: flex; gap: 12px; align-items: center; width: 100%; background: none; border: 0; color: var(--et, #fff); font: inherit;
    font-size: 16px; font-weight: 600; padding: 11px 12px; border-radius: 12px; cursor: pointer; text-align: left; }
  #erp-side .ds-h:hover, #erp-side .ds-home:hover { background: rgba(var(--wr, 255,255,255),.06); }
  .ds-i { width: 22px; height: 22px; flex: none; color: var(--ea, #a78bfa); display: grid; place-items: center; } .ds-i svg { width: 22px; height: 22px; }
  .ds-t { flex: 1; } .ds-ch { color: var(--hint); font-size: 20px; line-height: 1; transition: transform .2s; }
  .ds-g.open .ds-ch { transform: rotate(90deg); } .ds-h.here .ds-t { color: var(--ea, #c4b5fd); }
  .ds-items { display: none; padding: 2px 0 6px; } .ds-g.open .ds-items { display: block; }
  #erp-side .ds-items button[data-dk], #erp-side .ds-items button[data-xscan] { display: block; width: 100%; text-align: left; background: none; border: 0; color: rgba(var(--wr, 255,255,255),.82); font: inherit;
    font-size: 15px; padding: 9px 12px 9px 46px; border-radius: 10px; cursor: pointer; }
  #erp-side button[data-dk]:hover, #erp-side button[data-xscan]:hover { background: rgba(var(--wr, 255,255,255),.06); }
  #erp-side button[data-dk].on { background: rgba(var(--ebr, 139,92,246),.32); color: var(--on-t, #fff); font-weight: 600; }
  .ds-me { display: flex; gap: 10px; align-items: center; padding: 14px 8px 4px; border-top: .5px solid rgba(var(--wr, 255,255,255),.08); cursor: pointer; }
  .ds-me b { display: block; font-size: 13.5px; } .ds-me span { font-size: 12px; color: var(--hint); }
  .ds-ava { width: 36px; height: 36px; flex: none; border-radius: 50%; background: linear-gradient(135deg, var(--eb, #a78bfa), var(--eb, #6d28d9)); display: grid; place-items: center; font-weight: 700; color: var(--on-t, #fff); }
  .ds-out { background: none; border: 0; color: var(--hint); font: inherit; font-size: 13px; text-align: left; padding: 8px 12px; cursor: pointer; }
  /* главная — в две колонки, период и точки сверху */
  body.erp-desk[data-stab="home"] #shop-body { display: grid; grid-template-columns: 1fr 1fr; gap: 0 18px; align-items: start; }
  body.erp-desk[data-stab="home"] #shop-body > #hs, body.erp-desk[data-stab="home"] #shop-body > #hp,
  body.erp-desk[data-stab="home"] #shop-body > #sd-range, body.erp-desk #hm-sales, body.erp-desk #hm-debts { grid-column: 1 / -1; }
  body.erp-desk[data-stab="home"] #shop-body > #hs { order: -3; } body.erp-desk[data-stab="home"] #shop-body > #hp { order: -2; }
  body.erp-desk[data-stab="home"] #shop-body > #sd-range { order: -1; max-width: 420px; }
  body.erp-desk #hm-sales .bars { height: 220px; }
  body.erp-desk[data-stab="home"] #shop-body > .hm-k { grid-column: 1 / -1; grid-template-columns: repeat(4, 1fr); }
  body.erp-desk .hm-ch { height: 280px; }
  /* окна снизу — по центру */
  body.erp-desk .sheet-bg { align-items: center; justify-content: center; }
  body.erp-desk .sheet { max-width: 560px; border-radius: 26px !important; max-height: 86vh; }
  /* каталог-таблица */
  .dk-tabs { display: flex; gap: 6px; margin-bottom: 12px; flex-wrap: wrap; }
  .dk-tabs button { background: none; border: 0; color: var(--hint); font: inherit; font-size: 14px; padding: 8px 14px; border-radius: 10px; cursor: pointer; }
  .dk-tabs button.on { background: rgba(var(--wr, 255,255,255),.1); color: var(--et, #fff); font-weight: 600; }
  .dk-bar { display: flex; gap: 10px; margin-bottom: 14px; align-items: stretch; }
  body.erp-ui #view-shop .dk-bar input { flex: 1; margin: 0; }
  .dk-bar .btn { white-space: nowrap; width: auto; padding: 0 20px; }
  .dk-bar .btn:disabled { opacity: .45; }
  body.erp-ui #view-shop .dk-wrap { padding: 0; overflow-x: auto; }
  .dk-tbl { width: 100%; border-collapse: collapse; font-size: 14px; }
  .dk-tbl th { text-align: left; font-weight: 500; color: var(--hint); font-size: 12.5px; padding: 14px 10px; border-bottom: .5px solid rgba(var(--wr, 255,255,255),.1); white-space: nowrap; }
  .dk-tbl td { padding: 8px 10px; border-bottom: .5px solid rgba(var(--wr, 255,255,255),.06); vertical-align: middle; }
  .dk-tbl tbody tr { cursor: pointer; } .dk-tbl tbody tr:hover { background: rgba(var(--wr, 255,255,255),.04); }
  .dk-tbl .r { text-align: right; white-space: nowrap; } .dk-tbl .nm { color: var(--ea, #c4b5fd); font-weight: 600; }
  .dk-tbl .cat-img { width: 42px; height: 42px; border-radius: 10px; font-size: 18px; margin: 0; }
  .dk-tbl input[type=checkbox], .dk-tbl th input[type=checkbox] { width: 17px !important; height: 17px; margin: 0 !important; padding: 0 !important; accent-color: var(--ea, #8b5cf6); cursor: pointer; }
  .dk-pq { display: inline-flex; align-items: center; gap: 6px; }
  body.erp-ui #view-shop .dk-pq input { width: 58px; margin: 0; padding: 7px 6px; text-align: center; border-radius: 10px; }
  .dk-pq button { border: 0; border-radius: 10px; padding: 7px 11px; background: rgba(var(--ebr, 139,92,246),.35); color: var(--on-t, #fff); cursor: pointer; font-size: 15px; }
  .dk-pq button:hover { background: rgba(var(--ebr, 139,92,246),.6); }
  .dk-tbl .cat-add { width: 34px; height: 34px; font-size: 18px; border-radius: 10px; }
  body.erp-desk .bottom-bar { position: static; background: none; margin-top: 12px; }
  /* компьютер: «Отложить / Оплатить», «Сохранить» — всегда видны внизу, листать не нужно */
  body.erp-desk #shop-body > .bottom-bar.dk-stick { position: sticky; bottom: 0; z-index: 6; margin-top: 4px; padding: 14px 0 16px;
    background: linear-gradient(to top, var(--bg) 78%, transparent) !important; }
  body.erp-desk .toast { left: auto !important; right: 28px !important; width: auto; max-width: 440px; }
  body.erp-desk[data-stab="clients"] #sh-head-btn, body.erp-desk[data-stab="debts"] #sh-head-btn, body.erp-desk[data-stab="drafts"] #sh-head-btn, body.erp-desk[data-stab="rep-svod"] #sh-head-btn, body.erp-desk[data-stab="rep-clients"] #sh-head-btn, body.erp-desk[data-stab="rep-items"] #sh-head-btn, body.erp-desk[data-stab="rep-sellers"] #sh-head-btn, body.erp-desk[data-stab="bonus"] #sh-head-btn, body.erp-desk[data-stab="set"] #sh-head-btn, body.erp-desk[data-stab="slides"] #sh-head-btn, body.erp-desk[data-stab="companies"] #sh-head-btn { visibility: hidden !important; }
  /* панель товара справа и окно печати */
  .dk-drawer, .dk-modal { position: fixed; inset: 0; z-index: 30; display: flex; }
  .dk-drawer { justify-content: flex-end; } .dk-modal { align-items: center; justify-content: center; }
  .dk-bg { position: absolute; inset: 0; background: rgba(0,0,0,.5); }
  .dk-in { position: relative; background: #17122c; border: .5px solid rgba(var(--wr, 255,255,255),.1); display: flex; flex-direction: column; overflow-y: auto; }
  .dk-drawer .dk-in { width: min(780px, 62vw); height: 100%; border-radius: 28px 0 0 28px; padding: 26px 30px; animation: dkIn .22s ease; }
  .dk-modal .dk-in { width: min(720px, 92vw); max-height: 90vh; border-radius: 24px; padding: 22px 26px; }
  @keyframes dkIn { from { transform: translateX(40px); opacity: 0; } }
  .dk-dh { display: flex; gap: 14px; align-items: center; padding-bottom: 16px; border-bottom: .5px solid rgba(var(--wr, 255,255,255),.1); }
  .dk-dh .cat-img { width: 56px; height: 56px; }
  .dk-sec { font-weight: 700; font-size: 16px; margin: 20px 0 8px; }
  .dk-btns { display: flex; gap: 10px; margin-top: 18px; } .dk-btns .btn { flex: 1; }
  .dk-mh { display: flex; align-items: center; gap: 12px; margin-bottom: 16px; } .dk-mh .hint { flex: 1; font-size: 13px; }
  .dk-mg { display: grid; grid-template-columns: 1fr 300px; gap: 20px; }
  .dk-modal input { width: 100%; box-sizing: border-box; }
  .dk-prev { background: #ece9f3; border-radius: 18px; display: grid; place-items: center; min-height: 240px; overflow: hidden; }
  .dk-prev .lbl { background: #fff; box-shadow: 0 6px 20px rgba(0,0,0,.25); }
  .tg-wrap { display: grid; gap: 0 16px; }
  body.erp-desk .tg-wrap { grid-template-columns: minmax(0,1fr) 380px; align-items: start; }
  body.erp-desk .tg-side { position: sticky; top: 12px; order: 2; }
  .tg-side { order: -1; }
  body:not(.erp-desk) .tg-side { position: sticky; top: 0; z-index: 3; }
  body:not(.erp-desk) .tg-side .card { padding: 8px 12px; margin-bottom: 10px; }
  body:not(.erp-desk) .tg-side .dk-prev { min-height: 120px; }
  .tg-row.off { opacity: .6; }
  .tg-rh { display: flex; align-items: center; gap: 10px; }
  .tg-rh b { font-size: 16px; }
  .tg-seg { display: flex; flex-wrap: wrap; }
  .tg-seg button { flex: 1; white-space: nowrap; }
  .tg-r { display: flex; align-items: center; gap: 12px; }
  .tg-r input { flex: 1; margin: 0; padding: 0; accent-color: var(--blue, #7c3aed); }
  .tg-r b { min-width: 64px; text-align: right; font-variant-numeric: tabular-nums; }
  /* «Все модули» на телефоне: разделы свёрнуты, нажатие — открыть */
  .mod-c .mod-h { cursor: pointer; margin-bottom: 0 !important; border-bottom: 0 !important; padding-bottom: 0 !important; }
  .mod-c .mod-h::after { content: "›"; margin-left: auto; font-size: 24px; color: var(--hint); transition: transform .25s; }
  .mod-c.open .mod-h::after { transform: rotate(90deg); }
  .mod-c .mod-grid { display: none; margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--line); }
  .mod-c.open .mod-grid { display: grid; }

  .pill.tier-silver { background: rgba(192,198,210,.28); } .pill.tier-gold { background: rgba(232,184,60,.28); } .pill.tier-bronza { background: rgba(205,127,50,.24); }
  body.erp-ui .btn { border-radius: 14px; font-weight: 600; letter-spacing: -.01em; transition: transform .15s, opacity .15s; }
  body.erp-ui .btn-main { background: linear-gradient(180deg, var(--eb, #9b74ff), var(--eb, #7c3aed)); box-shadow: 0 6px 18px rgba(var(--ebr, 124,58,237),.35), inset 0 .5px 0 rgba(var(--wr, 255,255,255),.35); }
  body.erp-ui .btn-soft { background: rgba(118,118,128,.24); border: 0; }
  body.erp-ui .bottom-bar { background: linear-gradient(to top, var(--es, #07060e) 72%, rgba(var(--sr, 7,6,14),0)); }
  body.erp-ui .bottom-bar .btn-soft { background: rgba(118,118,128,.28) !important; }
  body.erp-ui #view-shop input, body.erp-ui #view-shop select, body.erp-ui #view-shop textarea,
  body.erp-ui .sheet input, body.erp-ui .sheet select, body.erp-ui .sheet textarea { background: rgba(118,118,128,.2); border: 0; border-radius: 12px; }
  body.erp-ui #view-shop input:focus, body.erp-ui .sheet input:focus, body.erp-ui .sheet textarea:focus { box-shadow: 0 0 0 2px rgba(var(--ebr, 155,116,255),.7); outline: none; }
  body.erp-ui .seg { background: rgba(118,118,128,.24); border: 0; border-radius: 10px; padding: 2px; }
  body.erp-ui .seg button { border-radius: 8px; padding: 8px 6px; font-weight: 600; font-size: 13.5px; color: rgba(var(--lr, 235,235,245),.85); transition: background .25s, color .25s; }
  body.erp-ui .seg button.on { background: var(--eb, #7c3aed); color: var(--on-t, #fff); box-shadow: 0 3px 8px rgba(0,0,0,.3), inset 0 .5px 0 rgba(var(--wr, 255,255,255),.25); }
  body.erp-ui .chips button { border: 0; background: rgba(118,118,128,.22); font-weight: 600; padding: 8px 14px; }
  body.erp-ui .chips button.on { background: var(--eb, #7c3aed); color: var(--on-t, #fff); }
  /* строки как в «Настройках» iPhone: цветной квадрат-иконка, название, серое значение и › */
  body.erp-ui .row-btn { padding: 14px 16px !important; gap: 14px; margin-bottom: 8px; }
  body.erp-ui .ri, body.erp-ui .mod-h span { width: 32px !important; height: 32px !important; border-radius: 9px; display: grid !important; place-items: center;
    background: linear-gradient(180deg, var(--eb, #9b74ff), var(--eb, #6d28d9)); color: var(--on-t, #fff); font-size: 17px; flex: none; box-shadow: inset 0 .5px 0 rgba(var(--wr, 255,255,255),.35); }
  body.erp-ui .ri svg, body.erp-ui .mod-h span svg { width: 19px; height: 19px; }
  body.erp-ui .row-btn .rt b { font-size: 16px; font-weight: 600; }
  body.erp-ui .row-btn .rt span { color: rgba(var(--lr, 235,235,245),.6); font-weight: 500; }
  body.erp-ui .row-btn .ra { color: rgba(var(--lr, 235,235,245),.45); font-weight: 500; }
  body.erp-ui .mod-h { border-bottom: .5px solid rgba(var(--wr, 255,255,255),.08); }
  body.erp-ui .mod-h span { width: 38px !important; height: 38px !important; border-radius: 11px; }
  body.erp-ui .mod-h span svg { width: 22px; height: 22px; }
  body.erp-ui .mod-h b { font-size: 21px; font-weight: 700; }
  body.erp-ui .mod-grid button { background: rgba(118,118,128,.16) !important; border: 0 !important; border-radius: 16px !important; box-shadow: none !important;
    font-weight: 600; font-size: 14.5px; -webkit-backdrop-filter: none; backdrop-filter: none; }
  body.erp-ui #view-shop .f-ic { width: 44px !important; height: 44px !important; border-radius: 12px !important; color: var(--et, #fff);
    box-shadow: inset 0 .5px 0 rgba(var(--wr, 255,255,255),.4), 0 6px 16px rgba(var(--ebr, 124,58,237),.35) !important; }
  body.erp-ui #view-shop .f-ic svg { width: 24px; height: 24px; }
  body.erp-ui .pay-tile { border-radius: 18px; border: 1px solid rgba(var(--wr, 255,255,255),.08) !important; background: rgba(118,118,128,.14) !important; }
  body.erp-ui .pay-tile .pi { width: 40px; height: 40px; margin: 0 auto 8px; border-radius: 11px; display: grid; place-items: center;
    background: rgba(var(--ebr, 155,116,255),.2); color: var(--ea, #c4b5fd); font-size: 22px; }
  body.erp-ui .pay-tile .pi svg { width: 23px; height: 23px; }
  body.erp-ui .pay-tile.on { border-color: var(--eb, #9b74ff) !important; background: rgba(var(--ebr, 124,58,237),.22) !important; box-shadow: 0 0 0 3px rgba(var(--ebr, 124,58,237),.18); }
  body.erp-ui .pay-tile.on .pi { background: linear-gradient(180deg, var(--eb, #9b74ff), var(--eb, #6d28d9)); color: var(--on-t, #fff); }
  /* нижняя панель — стекло, как на iPhone */
  body.erp-ui #shop-nav { background: rgba(22,18,40,.62); border: .5px solid rgba(var(--wr, 255,255,255),.1); border-radius: 28px;
    -webkit-backdrop-filter: saturate(180%) blur(30px); backdrop-filter: saturate(180%) blur(30px); box-shadow: 0 10px 30px rgba(0,0,0,.45); padding: 6px; }
  body.erp-ui #shop-nav button { color: rgba(var(--lr, 235,235,245),.55); font-size: 10.5px; font-weight: 600; border-radius: 22px; padding: 7px 2px 6px; transition: color .2s, background .2s; }
  body.erp-ui #shop-nav button.on { color: var(--on-t, #fff); background: rgba(var(--ebr, 124,58,237),.32); }
  body.erp-ui #shop-nav button.on svg { filter: none; }
  body.erp-ui #shop-nav svg { width: 25px; height: 25px; }
  /* окна снизу — как на iPhone: «ручка» сверху, стекло, плавный выезд */
  body.erp-ui .sheet-bg { background: rgba(0,0,0,.45); -webkit-backdrop-filter: blur(3px); backdrop-filter: blur(3px); }
  body.erp-ui .sheet { background: rgba(28,24,46,.86); border-top: .5px solid rgba(var(--wr, 255,255,255),.14); border-radius: 30px 30px 0 0; padding-top: 26px;
    -webkit-backdrop-filter: saturate(180%) blur(30px); backdrop-filter: saturate(180%) blur(30px); position: relative; animation: erpSheet .38s cubic-bezier(.2,.9,.25,1); }
  body.erp-ui .sheet::before { content: ""; position: absolute; top: 9px; left: 50%; width: 38px; height: 5px; margin-left: -19px; border-radius: 3px; background: rgba(var(--lr, 235,235,245),.3); }
  body.erp-ui .sheet h3 { font-size: 20px; font-weight: 700; letter-spacing: -.02em; }
  @keyframes erpSheet { from { transform: translateY(40%); opacity: .4; } to { transform: none; opacity: 1; } }
  body.erp-ui .wsel { background: rgba(118,118,128,.24); }
  body.erp-ui .cl-ava { background: linear-gradient(180deg, var(--eb, #9b74ff), var(--eb, #6d28d9)); box-shadow: 0 10px 26px rgba(var(--ebr, 124,58,237),.4); }
  /* экран выбора клиента и «Новый клиент» (как в iPhone) */
  .cs-search { display: flex; align-items: center; gap: 10px; background: var(--card2); border: 1.5px solid var(--accent, var(--eb, #8b5cf6)); border-radius: 16px; padding: 0 14px; margin-bottom: 12px; }
  .cs-search svg { width: 20px; height: 20px; color: var(--hint); flex: none; }
  .cs-search input { border: 0 !important; background: none !important; padding: 14px 0 !important; margin: 0 !important; box-shadow: none !important; font-size: 16px; }
  .cs-add, .nc-more { display: flex; align-items: center; gap: 12px; width: 100%; background: none; color: var(--ea, #a78bfa); font-weight: 600; font-size: 16px; padding: 14px 4px; text-align: left; }
  .cs-add span, .nc-more span { font-size: 24px; line-height: 1; font-weight: 400; }
  .cs-cap, .nc-cap { font-size: 13px; text-transform: uppercase; letter-spacing: .04em; color: var(--hint); margin: 6px 4px 8px; }
  .cs-list { padding: 0 !important; overflow: hidden; }
  .cs-row { display: flex; align-items: center; gap: 12px; width: 100%; background: none; padding: 11px 16px; text-align: left; border-bottom: 1px solid var(--line); color: var(--text); }
  .cs-row:last-child { border-bottom: 0; }
  .cs-row:active { background: rgba(var(--wr, 255,255,255),.05); }
  .cs-row .cl-ava { width: 40px; height: 40px; font-size: 17px; margin: 0; flex: none; }
  .cs-t { flex: 1; min-width: 0; display: flex; flex-direction: column; }
  .cs-t b { font-size: 16px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .cs-t span { font-size: 14px; color: var(--hint); }
  .cs-p { color: var(--green); font-weight: 600; font-size: 14px; }
  .cs-chev { color: var(--hint); font-size: 20px; }
  .nc-sec { display: flex; flex-direction: column; gap: 10px; margin-bottom: 16px; }
  .nc-sec input, .nc-sec textarea { margin: 0 !important; }
  .nc-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .nc-phone { display: flex; align-items: stretch; background: var(--card2); border-radius: 14px; overflow: hidden; flex: 1; }
  .nc-cc { display: flex; align-items: center; padding: 0 12px; font-weight: 600; white-space: nowrap; border-right: 1px solid var(--line); }
  .nc-phone { position: relative; overflow: visible !important; }
  .ph-fl { width: 21px; height: 14px; border-radius: 3px; vertical-align: -2px; margin-right: 6px; box-shadow: 0 0 0 .5px rgba(0,0,0,.25); flex: none; }
  .nc-ccb { background: none; border: 0; border-right: 1px solid var(--line); color: inherit; font: inherit; font-weight: 600; font-size: 15px; cursor: pointer; gap: 2px; }
  .nc-ccb .ph-fl { margin-right: 6px; } .nc-ar { opacity: .5; font-size: 12px; margin-left: 4px; }
  .nc-ccm { position: absolute; left: 0; top: calc(100% + 6px); z-index: 20; min-width: 250px; background: var(--card, #fff); border-radius: 14px; padding: 6px;
    box-shadow: 0 12px 36px rgba(0,0,0,.25); border: .5px solid var(--line); }
  .nc-ccm button { display: flex; align-items: center; gap: 10px; width: 100%; background: none; border: 0; color: inherit; font: inherit; font-size: 15px;
    padding: 11px 12px; border-radius: 10px; cursor: pointer; text-align: left; } .nc-ccm button .ph-fl { margin: 0; }
  .nc-ccm button span { flex: 1; } .nc-ccm button b { opacity: .6; font-weight: 600; }
  .nc-ccm button:hover, .nc-ccm button.on { background: rgba(var(--ebr, 139,92,246),.14); }
  select.nc-cc { width: auto !important; margin: 0 !important; border: 0 !important; border-right: 1px solid var(--line) !important; border-radius: 0 !important;
    background: none !important; color: inherit; font: inherit; font-weight: 600; font-size: 15px; padding: 0 8px 0 12px !important; cursor: pointer; flex: none; }
  .nc-phone input { border: 0 !important; background: none !important; box-shadow: none !important; font-size: 16px; }
  .nc-two { display: flex; gap: 8px; }
  .nc-x { background: var(--card2); color: var(--hint); border-radius: 14px; width: 48px; flex: none; }
  .nc-more { background: var(--card2); border-radius: 14px; justify-content: center; color: var(--text); }
  .nc-more span { color: var(--ea, #a78bfa); }
  .nc-field { display: flex; align-items: center; justify-content: space-between; width: 100%; background: var(--card2); border-radius: 14px; padding: 14px 16px; color: var(--text); font-size: 16px; text-align: left; }
  .nc-field .nc-ph { color: var(--hint); }
  .nc-field i { color: var(--red); font-style: normal; }
  .nc-cal { width: 26px; height: 26px; color: var(--ea, #a78bfa); display: flex; }
  .nc-cal svg { width: 26px; height: 26px; }
  .nc-seg { margin: 0 !important; }
  /* экран «Готово» после оплаты (как в Apple Store) */
  .ok-wrap { position: relative; width: 120px; height: 120px; margin: 8px auto 14px; }
  .ok-halo { position: absolute; inset: -14px; border-radius: 50%; background: radial-gradient(circle, rgba(var(--ebr, 139,92,246),.45), transparent 68%); animation: okHalo 1.6s ease-out .5s both; }
  .ok-anim { position: relative; width: 120px; height: 120px; filter: drop-shadow(0 12px 28px rgba(var(--ebr, 124,58,237),.55)); }
  .ok-anim .okr { stroke-dasharray: 352; stroke-dashoffset: 352; transform: rotate(-90deg); transform-origin: 60px 60px; animation: okDraw .55s cubic-bezier(.65,0,.35,1) forwards; }
  .ok-anim .okc { transform: scale(0); transform-origin: 60px 60px; animation: okPop .45s cubic-bezier(.2,1.4,.4,1) .35s forwards; }
  .ok-anim .okp { stroke-dasharray: 70; stroke-dashoffset: 70; animation: okDraw .4s cubic-bezier(.65,0,.35,1) .62s forwards; }
  @keyframes okDraw { to { stroke-dashoffset: 0; } }
  @keyframes okPop { to { transform: scale(1); } }
  @keyframes okHalo { from { opacity: 0; transform: scale(.6); } 40% { opacity: 1; } to { opacity: .55; transform: scale(1); } }
  .ok-title { text-align: center; font-size: 22px; font-weight: 700; letter-spacing: -.02em; line-height: 1.25; }
  .ok-sum { text-align: center; font-size: 30px; font-weight: 800; margin-top: 10px; letter-spacing: -.02em; }
  .ok-sum small { font-size: 16px; color: var(--hint); font-weight: 600; }
  .ok-cl { text-align: center; color: var(--hint); font-size: 15px; margin-top: 2px; }
  .ok-tiles { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin: 22px 0 12px; }
  .ok-tile { display: flex; flex-direction: column; align-items: center; gap: 8px; padding: 18px 8px; border-radius: 18px; background: rgba(118,118,128,.18); color: var(--text); font-weight: 600; font-size: 15px; }
  .ok-tile svg { width: 26px; height: 26px; color: var(--ea, #a78bfa); }
  .ok-tile:active { transform: scale(.97); }
  /* окно «Выбрать дату» (период от — до) */
  .rg-head { display: grid; grid-template-columns: 1fr auto 1fr; align-items: center; margin: -4px 0 12px; }
  .rg-head button { background: none; color: var(--ea, #a78bfa); font-size: 16px; font-weight: 500; justify-self: start; padding: 4px 0; }
  .rg-head b { font-size: 17px; }
  .rg-chips { display: flex; gap: 8px; overflow-x: auto; margin: 0 -16px 10px; padding: 0 16px 4px; scrollbar-width: none; }
  .rg-chips::-webkit-scrollbar { display: none; }
  .rg-chips button { flex: none; padding: 9px 15px; border-radius: 20px; background: rgba(118,118,128,.2); color: var(--ea, #c4b5fd); font-weight: 600; font-size: 14.5px; }
  .rg-chips button.on { background: linear-gradient(135deg, var(--eb, #8b5cf6), var(--eb, #6d28d9)); color: var(--on-t, #fff); }
  .rg-wd { display: grid; grid-template-columns: repeat(7, 1fr); text-align: center; color: var(--hint); font-size: 13px; font-weight: 600; padding: 6px 0; border-bottom: .5px solid var(--line); }
  .rg-scroll { height: 46vh; overflow-y: auto; -webkit-overflow-scrolling: touch; position: relative; }
  .rg-mt { font-weight: 700; font-size: 17px; padding: 14px 4px 8px; }
  .rg-grid { display: grid; grid-template-columns: repeat(7, 1fr); row-gap: 4px; }
  .rg-grid button { height: 44px; background: none; color: var(--text); font-size: 16.5px; font-weight: 500; border-radius: 0; }
  .rg-grid button:disabled { color: rgba(var(--lr, 235,235,245),.22); }
  .rg-grid button.rt-today { color: var(--ea, #a78bfa); font-weight: 800; }
  .rg-grid button.rin { background: rgba(var(--ebr, 139,92,246),.28); }
  .rg-grid button.rs, .rg-grid button.re { background: linear-gradient(135deg, var(--eb, #8b5cf6), var(--eb, #6d28d9)); color: var(--on-t, #fff); font-weight: 700; }
  .rg-grid button.rs { border-radius: 22px 0 0 22px; } .rg-grid button.re { border-radius: 0 22px 22px 0; }
  .rg-grid button.rs.re { border-radius: 22px; }
  .rg-sel { text-align: center; color: var(--hint); font-size: 14px; font-weight: 600; margin: 10px 0 8px; }
  /* выбор компании (RADI / XUPING) */
  #co-pick { position: fixed; inset: 0; z-index: 9000; background: radial-gradient(520px 380px at 100% -8%, rgba(var(--ebr, 124,58,237),.34), transparent 70%), var(--es, #07060e);
    display: flex; align-items: center; justify-content: center; padding: 24px; }
  #co-pick.hidden { display: none; }
  .co-in { width: 100%; max-width: 420px; }
  .co-h { font-size: 30px; font-weight: 700; letter-spacing: -.03em; color: var(--et, #fff); }
  .co-s { color: rgba(var(--lr, 235,235,245),.6); margin: 4px 0 22px; font-size: 15px; }
  .co-card { display: flex; align-items: center; gap: 14px; width: 100%; padding: 16px; margin-bottom: 12px; border-radius: 22px; text-align: left; color: var(--et, #fff);
    background: rgba(var(--sr, 30,26,52),.7); border: .5px solid rgba(var(--wr, 255,255,255),.1); box-shadow: 0 10px 30px rgba(0,0,0,.3); }
  .co-card.on { border-color: rgba(var(--ebr, 167,139,250),.7); }
  .co-card:active { transform: scale(.98); }
  .co-logo { width: 54px; height: 54px; border-radius: 16px; display: flex; align-items: center; justify-content: center; font-size: 26px; font-weight: 800;
    background: linear-gradient(160deg, var(--eb, #a78bfa), var(--eb, #6d28d9)); box-shadow: 0 8px 22px rgba(var(--ebr, 124,58,237),.45); flex: none; }
  .co-t { flex: 1; display: flex; flex-direction: column; }
  .co-t b { font-size: 19px; } .co-t span { color: rgba(var(--lr, 235,235,245),.55); font-size: 14px; }
  .co-chev { color: rgba(var(--lr, 235,235,245),.4); font-size: 24px; }
  .co-sw { color: var(--ea, #c4b5fd); cursor: pointer; }
  /* ===== RADI ERP — две темы: «день» (Apple / Dior: белый, чёрный текст) и «ночь» (Tesla: чёрный, белый текст).
     Без фиолетового: цвета ERP-части через переменные (--ea текст-акцент, --eb фон-акцент, --wr/--lr/--sr — каналы rgb).
     Переключатель — erpTheme(); выбор хранится в localStorage radi_erp_theme. ===== */
  body.erp-ui { --bg: #000; --card: #121214; --card2: rgba(255,255,255,.075); --line: rgba(255,255,255,.1); --text: #f5f5f7; --hint: #8e8e93;
    --accent: #f5f5f7; --accent2: #f5f5f7; --glass: #121214; --icon: rgba(255,255,255,.08);
    --ea: #f5f5f7; --eb: #f5f5f7; --ear: 255,255,255; --ebr: 255,255,255; --es: #121214; --sr: 18,18,20; --et: #f5f5f7; --wr: 255,255,255; --lr: 235,235,245;
    --on-bg: #f5f5f7; --on-t: #000; --side: #0a0a0b; --sheet: #1c1c1e; --green: #30d158; --red: #ff453a; --orange: #ff9f0a;
    background: var(--bg) !important; color: var(--text); color-scheme: dark; }
  body.erp-ui.erp-light { --bg: #f5f5f7; --card: #fff; --card2: rgba(0,0,0,.045); --line: rgba(0,0,0,.08); --text: #1d1d1f; --hint: #6e6e73;
    --accent: #1d1d1f; --accent2: #1d1d1f; --glass: #fff; --icon: rgba(0,0,0,.05);
    --ea: #1d1d1f; --eb: #1d1d1f; --ear: 0,0,0; --ebr: 0,0,0; --es: #fff; --sr: 255,255,255; --et: #1d1d1f; --wr: 0,0,0; --lr: 60,60,67;
    --on-bg: #1d1d1f; --on-t: #fff; --side: #fff; --sheet: #fff; --green: #1a8f45; --red: #d70015; --orange: #b85c00; color-scheme: light; }
  body.erp-ui::before { background: none !important; }
  body.erp-ui .sh-title { font-weight: 600; letter-spacing: -.035em; color: var(--text); }
  body.erp-ui #shop-sub, body.erp-ui #shop-sub * { color: var(--hint) !important; }
  body.erp-ui .hint, body.erp-ui .kv span { color: var(--hint); }
  body.erp-ui .kv b, body.erp-ui .big-sum, body.erp-ui .tx-a, body.erp-ui b, body.erp-ui h3 { color: inherit; }
  body.erp-ui #view-shop .card, body.erp-ui .sheet .card, body.erp-ui .dk-in { background: var(--card) !important; border: 1px solid var(--line) !important;
    box-shadow: none !important; -webkit-backdrop-filter: none !important; backdrop-filter: none !important; color: var(--text); }
  body.erp-ui.erp-light #view-shop .card, body.erp-ui.erp-light .dk-in { box-shadow: 0 1px 2px rgba(0,0,0,.03), 0 6px 22px rgba(0,0,0,.035) !important; border-color: rgba(0,0,0,.06) !important; }
  body.erp-ui .sheet .card { background: var(--card2) !important; border: 0 !important; }
  body.erp-ui .btn { color: var(--text); }
  body.erp-ui .btn-main, body.erp-ui label.btn-main { background: var(--on-bg) !important; color: var(--on-t) !important; box-shadow: none !important; border: 0 !important; }
  body.erp-ui .btn-soft { background: var(--card2) !important; color: var(--text) !important; border: 0 !important; }
  body.erp-ui .btn-danger { background: var(--red) !important; color: #fff !important; }
  body.erp-ui #view-shop input, body.erp-ui #view-shop select, body.erp-ui #view-shop textarea, body.erp-ui .sheet input, body.erp-ui .sheet select,
  body.erp-ui .sheet textarea, body.erp-ui .dk-in input, body.erp-ui .dk-in select { background: var(--card2) !important; color: var(--text) !important; border: 0 !important; }
  body.erp-ui input::placeholder, body.erp-ui textarea::placeholder { color: var(--hint); }
  body.erp-ui #view-shop input:focus, body.erp-ui .sheet input:focus, body.erp-ui .sheet textarea:focus, body.erp-ui .dk-in input:focus { box-shadow: 0 0 0 1.5px var(--text) !important; }
  body.erp-ui select option { background: var(--sheet); color: var(--text); }
  /* выбранное — как в Apple / Tesla: сплошная заливка цветом текста */
  body.erp-ui .seg { background: var(--card2) !important; }
  body.erp-ui .seg button { color: var(--hint) !important; }
  body.erp-ui .seg button.on, body.erp-ui .chips button.on, body.erp-ui .rg-chips button.on, body.erp-ui .dk-tabs button.on, body.erp-ui .kpi-seg > .on,
  body.erp-ui #erp-side button[data-dk].on, body.erp-ui .pay-tile.on .pi, body.erp-ui .rg-day.on, body.erp-ui .rg-day.sel {
    background: var(--on-bg) !important; color: var(--on-t) !important; box-shadow: none !important; }
  body.erp-ui .chips button, body.erp-ui .rg-chips button, body.erp-ui .pill { background: var(--card2) !important; color: var(--text); }
  body.erp-ui .pay-tile { background: var(--card2) !important; border: 1px solid transparent !important; }
  body.erp-ui .pay-tile.on { border-color: var(--text) !important; background: var(--card2) !important; box-shadow: none !important; }
  body.erp-ui .ri, body.erp-ui .mod-h span, body.erp-ui #view-shop .f-ic, body.erp-ui .pay-tile .pi, body.erp-ui .sh-icon {
    background: var(--icon) !important; color: var(--text) !important; box-shadow: none !important; }
  body.erp-ui .mod-grid button { background: var(--card2) !important; color: var(--text) !important; }
  body.erp-ui .cl-ava, body.erp-ui .ds-ava, body.erp-ui .ds-logo span { background: var(--on-bg) !important; color: var(--on-t) !important; box-shadow: none !important; }
  body.erp-ui .bottom-bar { background: linear-gradient(to top, var(--bg) 72%, transparent) !important; }
  body.erp-ui #shop-nav { background: rgba(var(--sr),.82) !important; border: 1px solid var(--line) !important; box-shadow: 0 8px 30px rgba(0,0,0,.18) !important; }
  body.erp-ui #shop-nav button { color: var(--hint) !important; }
  body.erp-ui #shop-nav button.on { color: var(--text) !important; background: var(--card2) !important; }
  body.erp-ui .sheet { background: var(--sheet) !important; color: var(--text); border-top: 1px solid var(--line) !important; }
  body.erp-ui .sheet-bg { background: rgba(0,0,0,.4) !important; }
  body.erp-ui .toast { background: var(--on-bg) !important; color: var(--on-t) !important; border: 0 !important; }
  body.erp-ui .tx-date { color: var(--text); }
  body.erp-ui .ok-halo { display: none; } body.erp-ui .ok-anim { filter: none; }
  /* меню слева на компьютере */
  body.erp-desk #erp-side { background: var(--side) !important; border-right: 1px solid var(--line) !important; }
  body.erp-ui #erp-side .ds-h, body.erp-ui #erp-side .ds-home { color: var(--text) !important; font-weight: 500; }
  body.erp-ui #erp-side .ds-items button[data-dk] { color: var(--hint) !important; }
  body.erp-ui #erp-side .ds-items button[data-dk].on { color: var(--on-t) !important; }
  body.erp-ui .ds-i { color: var(--text) !important; } body.erp-ui .ds-h.here .ds-t { color: var(--text) !important; font-weight: 600; }
  body.erp-ui .ds-logo b { font-weight: 500; letter-spacing: .32em; font-size: 15px; }
  body.erp-ui .ds-logo span { border-radius: 50% !important; }
  .rk-net { display: none; align-items: center; gap: 7px; border: 0; background: rgba(118,118,128,.1); color: inherit; border-radius: 99px; padding: 6px 12px;
    font: 600 12.5px/1.25 inherit; cursor: pointer; margin: -6px 10px 12px; flex-wrap: wrap; text-align: left; max-width: calc(100% - 20px); }
  .rk-net u { text-decoration: none; background: #f59e0b; color: #fff; border-radius: 99px; padding: 1px 8px; font-size: 11.5px; }
  .rk-net i { width: 8px; height: 8px; border-radius: 50%; background: #22c55e; flex: none; } .rk-net.off i { background: #ef4444; }
  .rk-net.off { background: rgba(239,68,68,.12); color: #dc2626; }
  /* онлайн / офлайн — кольцо вокруг кружка профиля (как сторис): зелёное / красное, плавно; точка — продажи ждут отправки */
  body.rk-app .ds-ava, body.rk-app .sh-ava { position: relative; outline: 2.5px solid #22c55e; outline-offset: 2px; transition: outline-color 1.2s ease; }
  body.rk-app.rk-off .ds-ava, body.rk-app.rk-off .sh-ava { outline-color: #ef4444; }
  body.rk-app .sh-ava { overflow: visible !important; }
  body.rk-app .ds-ava::after, body.rk-app .sh-ava::after { content: ""; position: absolute; right: -4px; top: -4px; width: 12px; height: 12px; border-radius: 50%;
    background: #f59e0b; box-shadow: 0 0 0 2px var(--bg, #fff); opacity: 0; transform: scale(.4); transition: opacity .8s ease, transform .8s ease; }
  body.rk-app.rk-pend .ds-ava::after, body.rk-app.rk-pend .sh-ava::after { opacity: 1; transform: none; }
  .rk-ban { position: fixed; top: calc(8px + env(safe-area-inset-top)); left: 50%; transform: translateX(-50%); z-index: 40; margin: 0; box-shadow: 0 6px 20px rgba(0,0,0,.15); background: #fff; }

  .ds-logo .ds-rk { width: 34px; height: 34px; border-radius: 9px; flex: none; }
  body.erp-ui .ds-logo b { letter-spacing: .06em !important; font-weight: 700 !important; font-size: 17px !important; }
  .ds-theme { display: flex; gap: 2px; margin: 10px 8px 4px; padding: 3px; border-radius: 12px; background: var(--card2); }
  .ds-theme button { flex: 1; border: 0; background: none; color: var(--hint); font: inherit; font-size: 13px; padding: 7px 0; border-radius: 9px; cursor: pointer;
    display: flex; align-items: center; justify-content: center; gap: 6px; }
  .ds-theme button svg { width: 15px; height: 15px; }
  .ds-theme button.on { background: var(--card); color: var(--text); font-weight: 600; box-shadow: 0 1px 3px rgba(0,0,0,.12); }
  body.erp-ui .ok-anim stop { stop-color: var(--on-bg); } body.erp-ui .ok-anim .okr { stroke: var(--text); } body.erp-ui .ok-anim .okp { stroke: var(--on-t); }
  body.erp-ui .bars div { background: var(--text) !important; opacity: .85; border-radius: 3px 3px 0 0; }
  body.erp-ui #erp-side button.on .ds-i { color: var(--on-t) !important; }
  body.erp-ui .ok-tile svg, body.erp-ui .nc-cal, body.erp-ui .cs-add, body.erp-ui .nc-more span, body.erp-ui .rg-head button { color: var(--text) !important; }
  body.erp-ui .cs-search { border-color: var(--line) !important; transition: border-color .2s; }
  /* Поле внутри рамки (поиск клиента) — без своей обводки: подсвечивается сама рамка (docs/ERP.md, «Полировка R-Kassa») */
  body.erp-ui #view-shop .cs-search input, body.erp-ui .sheet .cs-search input { background: none !important; }
  body.erp-ui #view-shop .cs-search input:focus, body.erp-ui .sheet .cs-search input:focus { box-shadow: none !important; outline: none !important; }
  body.erp-ui .cs-search:focus-within { border-color: rgba(var(--ebr, 155,116,255),.55) !important; }
  body.erp-ui input, body.erp-ui select, body.erp-ui textarea, body.erp-ui button { outline: none; }
  body.erp-ui input:focus, body.erp-ui select:focus, body.erp-ui textarea:focus { transition: box-shadow .15s; }
  body.erp-ui input[type=search]::-webkit-search-cancel-button { -webkit-appearance: none; }
  body.erp-ui button:focus:not(:focus-visible) { outline: none; box-shadow: none; }
  body.erp-ui [data-ticon], body.erp-ui #nt-icon { display: none !important; }
  body.erp-ui .st-row > div[style*="grid-template-columns:56px 1fr;"] { grid-template-columns: 1fr !important; }
  body.erp-ui div[style*="grid-template-columns:56px 1fr auto"] { grid-template-columns: 1fr auto !important; }
  body.erp-ui .rp-bar i { background: var(--text) !important; }
  body.erp-ui .ei { display: inline-flex; width: 1.15em; height: 1.15em; vertical-align: -.2em; }
  body.erp-ui .ei svg { width: 100%; height: 100%; }
  /* ===== КАТАЛОГ (витрина Silver / Bronza, см. showcase.py) ===== */
  .cat-tabs{display:flex;gap:8px;margin:6px 0 10px}
  .cat-tab{flex:1;padding:10px 6px;border-radius:12px;border:1px solid rgba(127,127,127,.3);background:var(--card2);font-weight:600;font-size:14px}
  .cat-tab.on{background:linear-gradient(150deg,#a78bfa,#7c3aed);color:#fff;border-color:transparent}
  .cat-chips{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px}
  .cat-chip{padding:6px 12px;border-radius:999px;border:1px solid rgba(127,127,127,.3);background:var(--card2);font-size:13px}
  .cat-size{font-family:inherit;color:inherit;cursor:pointer;min-width:46px;font-weight:600}
  .cat-size.on{background:#7c3aed;border-color:#7c3aed;color:#fff}
  .cat-chip.on{background:var(--ea,#7c3aed);color:#fff;border-color:transparent}
  .cat-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
  .cat-item{background:var(--card2);border-radius:14px;overflow:hidden;padding-bottom:8px;display:flex;flex-direction:column}
  .cat-item img{width:100%;aspect-ratio:3/4;object-fit:cover;display:block;background:rgba(127,127,127,.12)}
  .cat-item b{display:block;padding:7px 9px 0;font-size:15px}
  .cat-item span{display:block;padding:2px 9px 0;font-size:12px;opacity:.75}
  .cat-row{display:flex;align-items:center;gap:10px;padding:8px 0;border-bottom:1px solid rgba(127,127,127,.15)}
  .cat-row.off{opacity:.5}
  .cat-row img{width:56px;height:56px;border-radius:10px;object-fit:cover;flex:none}
  .cat-tagrow{display:flex;gap:6px;margin-bottom:6px}
  .cat-tagrow input{flex:1;min-width:0}
  .cat-item{cursor:pointer;position:relative}
  .cat-stk{position:absolute!important;top:8px;right:8px;margin:0!important;z-index:2}
  .cat-item .stk{font-size:10px!important;min-width:72px;text-align:center;padding:2px 5px!important;letter-spacing:.6px}
  .prow{display:flex;align-items:center;justify-content:space-between;gap:6px;padding:7px 9px 0;white-space:nowrap}
  .prow b{padding:0!important}
  .sv-row{padding-bottom:9px;margin-top:auto}
  .sv-amt{display:inline!important;padding:0!important;font-size:15px;font-weight:700;letter-spacing:.5px;opacity:.95}
  .sv-blur{display:inline-block!important;padding:0!important;filter:blur(4px);user-select:none;opacity:1}
  .stk{display:inline-block!important;padding:2px 5px!important;border-radius:5px;font-size:9px;font-weight:800;letter-spacing:.6px;color:#16131f;white-space:nowrap;flex:none}
  .stk-s{background:linear-gradient(135deg,#f5f5f7,#b8bcc6 55%,#e8eaf0);position:relative;overflow:hidden}
  .stk-s::after{content:"";position:absolute;top:0;left:0;width:45%;height:100%;pointer-events:none;background:linear-gradient(100deg,transparent,rgba(255,255,255,.9),transparent);transform:translateX(-120%) skewX(-12deg);animation:stkShine 2.8s ease-in-out infinite}
  @keyframes stkShine { 0% { transform: translateX(-120%) skewX(-12deg); } 60%, 100% { transform: translateX(320%) skewX(-12deg); } }
  @media (prefers-reduced-motion: reduce) { .stk-s::after { animation: none; display: none; } }
  .stk-b{background:linear-gradient(135deg,#f3d2a6,#c58a4a 55%,#e9b98a);color:#2a1606}
  .cat-test{position:absolute;top:8px;left:8px;background:#f59e0b;color:#111;font-size:11px;font-weight:700;padding:3px 7px;border-radius:7px;letter-spacing:.3px}
  .ci-bar{position:fixed;left:0;right:0;bottom:0;z-index:20;padding:12px 16px calc(14px + env(safe-area-inset-bottom));background:rgba(12,10,24,.94);-webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px)}
  .ci-bar .btn:disabled{opacity:.4}
  .cat-up{display:block;margin:8px 9px 2px;padding:6px 10px;border-radius:999px;border:1px dashed rgba(167,139,250,.75);background:transparent;color:#c4b5fd;font-size:12.5px;font-weight:600;text-align:center}
  /* ===== RADI Team: шрифт как в RADI ERP (docs/ERP.md, «Шрифт ERP») — Inter с оптическим размером, меньше жирного, цифры ровно в суммах ===== */
  body.team-ui, body.team-ui button, body.team-ui input, body.team-ui select, body.team-ui textarea {
    font-family: "Inter ERP", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif !important;
    font-feature-settings: normal; font-optical-sizing: auto; -webkit-font-smoothing: antialiased; }
  body.team-ui { letter-spacing: -.009em; font-weight: 400; }
  body.team-ui h2, body.team-ui h3, body.team-ui .sh-title, body.team-ui .head h3 { font-weight: 700; letter-spacing: -.02em; }
  body.team-ui b, body.team-ui strong { font-weight: 590; }
  body.team-ui .dtile b, body.team-ui .goal, body.team-ui .big-sum, body.team-ui .pad-sum { font-weight: 700; }
  /* имена, значения, кнопки и аватарки — 590, а не 800 (главные цифры и заголовки выше — 700) */
  body.team-ui .pname, body.team-ui .kpi-row .k, body.team-ui .tx-a, body.team-ui .tx-date, body.team-ui .su-cta, body.team-ui .sh-ava,
  body.team-ui .cl-ava, body.team-ui .pf-ava, body.team-ui .f-badge, body.team-ui .kpi-sum input, body.team-ui .page-title { font-weight: 590; }
  body.team-ui .sh-title, body.team-ui .page-title { font-weight: 700; }
  body.team-ui .btn { font-weight: 590; letter-spacing: -.008em; }
  body.team-ui .tabbar, body.team-ui .tabbar * { font-weight: 500 !important; }
  body.team-ui .seg button, body.team-ui .pill, body.team-ui .chips button { font-weight: 550 !important; }
  body.team-ui .hint, body.team-ui .f-sub { font-weight: 400; letter-spacing: -.003em; }
  body.team-ui th { font-weight: 500; }
  /* суммы, таблицы и счётчики — цифры одинаковой ширины; в обычном тексте — обычные */
  body.team-ui .tbl td, body.team-ui .num, body.team-ui td.num, body.team-ui .dtile b, body.team-ui .big-sum, body.team-ui .kv b,
  body.team-ui .goal, body.team-ui .pad-sum, body.team-ui .bd-row { font-variant-numeric: tabular-nums; }
  /* ===== ERP: ровно и плавно — один шрифт (Inter, встроен) на всех устройствах, сетка по центру, лёгкие анимации ===== */
  body.erp-ui, body.erp-ui button, body.erp-ui input, body.erp-ui select, body.erp-ui textarea {
    font-family: "Inter ERP", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif !important;
    font-feature-settings: normal; font-variant-numeric: normal; font-optical-sizing: auto;
    -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale; text-rendering: optimizeLegibility; }
  /* Inter + Inter Display (оптический размер сам: крупный текст — тоньше и плотнее, как в Linear / Apple).
     Цифры одинаковой ширины — только в суммах и таблицах, в обычном тексте — обычные. */
  body.erp-ui { letter-spacing: -.009em; font-weight: 400; }
  body.erp-ui .sh-title { font-size: 32px; font-weight: 700; letter-spacing: -.022em; line-height: 1.12; }
  body.erp-ui #view-shop b, body.erp-ui #view-shop h3 { font-weight: 600; letter-spacing: -.012em; }
  body.erp-ui .sheet h3, body.erp-ui #inv-sheet h3 { font-weight: 650; letter-spacing: -.018em; }
  body.erp-ui .big-sum, body.erp-ui .pad-sum { font-weight: 600; letter-spacing: -.025em; font-variant-numeric: tabular-nums; }
  body.erp-ui .num, body.erp-ui td.num, body.erp-ui .tx-a, body.erp-ui .tbl td, body.erp-ui .cl-pills, body.erp-ui .inv-top b,
  body.erp-ui .pad-k, body.erp-ui .pad button { font-variant-numeric: tabular-nums; }
  body.erp-ui .hint { letter-spacing: -.003em; }
  body.erp-ui .btn { font-weight: 590; letter-spacing: -.008em; }
  /* меньше жирного: жирные — только заголовки и главные суммы; имена и значения — полужирные; подписи — обычные, серые */
  body.erp-ui #view-shop b, body.erp-ui #view-shop strong, body.erp-ui #inv-sheet b { font-weight: 590 !important; }
  body.erp-ui #view-shop .sh-title, body.erp-ui #view-shop .big-sum, body.erp-ui #view-shop .big-sum b { font-weight: 700 !important; }
  body.erp-ui #shop-nav button, body.erp-ui #shop-nav span { font-weight: 500 !important; letter-spacing: 0; }
  body.erp-ui .pill, body.erp-ui .cl-bd, body.erp-ui .chips button, body.erp-ui .seg button { font-weight: 550 !important; }
  body.erp-ui .tbl th { font-weight: 500 !important; }
  /* без размытия — оно и «тормозит» анимации */
  body.erp-ui *, body.erp-ui *::before, body.erp-ui *::after { -webkit-backdrop-filter: none !important; backdrop-filter: none !important; }
  body.erp-ui #shop-nav { background: var(--sheet) !important; }
  /* анимации — только сдвиг и прозрачность, мягкое замедление (как в iPhone) */
  body.erp-ui .btn, body.erp-ui button, body.erp-ui .card { transition: transform .22s cubic-bezier(.2,.8,.2,1), opacity .18s ease, background-color .18s ease, color .18s ease !important; }
  body.erp-ui .btn:active, body.erp-ui button:active { transform: scale(.975); }
  body.erp-ui .sheet { animation: erpSheet2 .34s cubic-bezier(.2,.9,.25,1) both !important; will-change: transform; }
  body.erp-ui .sheet-bg:not(.hidden) { animation: erpFade .22s ease both; }
  body.erp-desk .sheet { animation: erpPop .26s cubic-bezier(.2,.9,.25,1) both !important; }
  @keyframes erpSheet2 { from { transform: translate3d(0, 28%, 0); opacity: .6; } to { transform: none; opacity: 1; } }
  @keyframes erpPop { from { transform: translate3d(0, 14px, 0) scale(.985); opacity: 0; } to { transform: none; opacity: 1; } }
  @keyframes erpFade { from { opacity: 0; } to { opacity: 1; } }
  body.erp-ui #shop-body.anim > * { animation: erpIn .28s cubic-bezier(.2,.8,.2,1) both; }
  @keyframes erpIn { from { opacity: 0; transform: translate3d(0, 6px, 0); } to { opacity: 1; transform: none; } }
  .dk-drawer .dk-in { animation: dkIn2 .3s cubic-bezier(.2,.9,.25,1) both !important; will-change: transform; }
  @keyframes dkIn2 { from { transform: translate3d(48px, 0, 0); opacity: 0; } to { transform: none; opacity: 1; } }
  .dk-modal .dk-in { animation: erpPop .24s cubic-bezier(.2,.9,.25,1) both; }
  .dk-bg { animation: erpFade .2s ease both; }
  @media (prefers-reduced-motion: reduce) { body.erp-ui * { animation: none !important; transition: none !important; } }
  /* меню слева: раскрытие разделов — плавное, без полосы прокрутки */
  body.erp-desk #erp-side { scrollbar-width: none; } body.erp-desk #erp-side::-webkit-scrollbar { display: none; }
  .ds-items { display: grid !important; grid-template-rows: 0fr; transition: grid-template-rows .26s cubic-bezier(.2,.8,.2,1); padding: 0 !important; }
  .ds-g.open .ds-items { grid-template-rows: 1fr; }
  .ds-items > .ds-in { overflow: hidden; min-height: 0; } .ds-g.open .ds-items > .ds-in { padding: 2px 0 6px; }
  .ds-ch { transition: transform .26s cubic-bezier(.2,.8,.2,1) !important; }
  /* сетка на компьютере: содержимое по центру свободного места, одна ширина у заголовка и страницы */
  body.erp-desk .wrap { padding: 30px 40px 48px !important; }
  /* на компьютере — во всю ширину экрана (как в BILLZ), без пустых полей по краям */
  body.erp-desk #view-shop .sh-head, body.erp-desk #shop-body { max-width: none !important; margin-left: 0 !important; margin-right: 0 !important; }
  /* RADI Team: страницы на весь экран (раньше — узкая колонка 560px по центру). ERP не трогаем. */
  body:not(.erp-desk):not(.erp-ui) { min-height: 100vh; }
  body:not(.erp-desk):not(.erp-ui) #go-relay-team { grid-column: 1 / -1; }
  /* телефон: без боковых полей у страницы, нижнее меню — от края до края */
  @media (max-width: 899px) {
    body:not(.erp-desk):not(.erp-ui) .wrap { padding-left: 6px; padding-right: 6px; }
    body:not(.erp-desk) .tabbar { left: 0; right: 0; bottom: 0; border-radius: 22px 22px 0 0; }
  }
  body:not(.erp-desk):not(.erp-ui) .wrap { max-width: none; }
  body:not(.erp-desk) .tabbar { max-width: none; }
  @media (min-width: 900px) {
    body:not(.erp-desk):not(.erp-ui) .wrap { padding-left: 32px; padding-right: 32px; }
    body:not(.erp-desk):not(.erp-ui) .dash { grid-template-columns: repeat(3, 1fr); }
  }
  body.erp-desk[data-stab="sell"] #shop-body:not(:has(> .sell2)) { max-width: 680px !important; margin-left: auto !important; margin-right: auto !important; }
  body.erp-desk[data-stab="sell"]:not(:has(.sell2)) #view-shop .sh-head { max-width: 680px !important; margin-left: auto !important; margin-right: auto !important; }
  body.erp-desk #view-shop .card { margin-bottom: 12px; }
  body.erp-desk #shop-body .kv { padding: 13px 0; }
  /* «Новая продажа»: две колонки одной высоты, низ на одной линии */
  .sell2 { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) !important; gap: 0 24px !important; align-items: stretch !important; }
  #sell-l, #sell-r { display: flex; flex-direction: column; min-width: 0; }
  #sell-l > .card { flex: 1; display: flex; flex-direction: column; justify-content: center; margin-bottom: 12px; }
  #sell-r > .bottom-bar { margin-top: auto !important; padding-top: 0 !important; }
  body.erp-desk .sell2 #sell-r > .bottom-bar.dk-stick { position: sticky !important; bottom: 0; z-index: 6; padding: 12px 0 16px !important;
    background: linear-gradient(to top, var(--bg) 80%, transparent) !important; }
  #sell-r > .card:first-child, #sell-l > .seg { min-height: 0; }
  #sell-l > .seg { margin-bottom: 12px !important; }
  #sell-r > .card:first-child { padding: 18px !important; }
  body.erp-desk .numpad button { height: 72px; font-size: 26px; }
  #sell-l > .card { justify-content: flex-start !important; }
  #sell-l .numpad { flex: 1; grid-auto-rows: 1fr; } #sell-l .numpad button { height: auto !important; min-height: 64px; }
  #sell-l .pad-sum { margin-top: 8px; }
  body.erp-ui .dk-pq button { background: var(--card2) !important; color: var(--text) !important; }
  body.erp-ui .dk-pq button:hover { background: var(--on-bg) !important; color: var(--on-t) !important; }
  body.erp-ui .cat-add { background: var(--on-bg) !important; color: var(--on-t) !important; }

  /* карточка клиента как в BILLZ: шапка, вкладки, плитки (бонусы с карандашом) */
  .cc-head { display: flex; align-items: center; gap: 14px; margin: 2px 0 14px; flex-wrap: wrap; }
  .cc-head .cl-ava { width: 52px; height: 52px; font-size: 22px; margin: 0; flex: none; }
  .cc-hn { flex: 1; min-width: 180px; display: flex; flex-direction: column; gap: 3px; }
  .cc-hn b { font-size: 24px; font-weight: 700; letter-spacing: -.02em; line-height: 1.15; }
  .cc-hn span { font-size: 13px; opacity: .6; }
  .cc-hb { display: flex; gap: 8px; flex-wrap: wrap; }
  .cc-hb .btn { width: auto; padding: 10px 16px; font-size: 14px; }
  .cc-tabs { margin-bottom: 14px; overflow-x: auto; scrollbar-width: none; }
  .cc-tabs::-webkit-scrollbar { display: none; }
  .cc-tabs button { white-space: nowrap; flex: 1 0 auto; }
  .cc-two { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-bottom: 12px; }
  .cc-two > .card { margin: 0; }
  .cc-box b { font-size: 16px; }
  .cc-pills { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
  .cc-pill { border: 0; border-radius: 999px; padding: 7px 13px; font: inherit; font-size: 13px; font-weight: 600; cursor: pointer;
    background: rgba(var(--ebr, 124,58,237),.12); color: var(--ea, #a78bfa); }
  .cc-pill:disabled, .cc-pill.off { cursor: default; opacity: 1; background: rgba(var(--wr, 255,255,255),.07); color: inherit; }
  .cc-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(230px, 1fr)); gap: 12px; margin-bottom: 12px; }
  .cc-tile { position: relative; margin: 0 !important; padding: 14px 16px !important; min-height: 84px; display: flex; flex-direction: column; gap: 4px; }
  .cc-tile.click { cursor: pointer; }
  .cc-t { font-size: 13px; font-weight: 600; opacity: .65; padding-right: 36px; }
  .cc-v { font-size: 22px; font-weight: 700; letter-spacing: -.02em; color: var(--ea, #a78bfa); }
  .cc-s { font-size: 12px; opacity: .55; }
  .cc-tile.acc, body.erp-ui #view-shop .card.cc-tile.acc, body.erp-ui.erp-light #view-shop .card.cc-tile.acc { background: var(--eb, #7c3aed) !important; color: var(--on-t, #fff); border-color: transparent !important; }
  .cc-tile.acc .cc-v { color: var(--on-t, #fff); }
  .cc-tile.acc .cc-t { opacity: .85; }
  .cc-pen { position: absolute; top: 12px; right: 12px; width: 32px; height: 32px; border-radius: 50%; border: 0; cursor: pointer;
    display: grid; place-items: center; background: rgba(var(--ebr, 124,58,237),.12); color: var(--ea, #a78bfa); }
  .cc-pen svg { width: 17px; height: 17px; }
  .cc-tile.acc .cc-pen { background: rgba(255,255,255,.2); color: var(--on-t, #fff); }
  .cc-fbtn { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 8px; }
  .cc-fbtn .btn { width: auto; }
  .btn.cc-red, body.erp-ui #view-shop .btn.cc-red, body.erp-ui .sheet .btn.cc-red { color: var(--red) !important; }
  .btn.cc-redbg { background: var(--red) !important; box-shadow: none !important; color: #fff !important; }
  @media (max-width: 700px) { .cc-two { grid-template-columns: 1fr; } .cc-grid { grid-template-columns: 1fr 1fr; gap: 10px; }
    .cc-v { font-size: 18px; } .cc-hn b { font-size: 20px; } .cc-hb { width: 100%; } .cc-hb .btn { flex: 1; } }

  #inv-sheet-bg { z-index: 40; }  /* окно поверх карточки товара */
  /* товар: карточка справа на телефоне — во весь экран; страница «Редактирование товара» */
  @media (max-width: 760px) { .dk-drawer .dk-in { width: 100vw; border-radius: 0; padding: 18px 16px; }
    .dk-btns { flex-wrap: wrap; } .dk-btns .btn { flex: 1 1 45%; } .dk-drawer .dk-tbl { display: block; overflow-x: auto; } }
  .pe { display: grid; grid-template-columns: 170px 1fr; gap: 18px; align-items: start; }
  .pe-body { min-width: 0; }
  .pe .dk-wrap { overflow-x: auto; }
  .pe-nav { position: sticky; top: 76px; display: flex; flex-direction: column; gap: 4px; padding: 6px; border-radius: 16px; background: var(--card, rgba(255,255,255,.05)); }
  .pe-nav button { border: 0; background: none; color: inherit; font: inherit; font-size: 14px; text-align: left; padding: 10px 12px; border-radius: 11px; cursor: pointer; }
  .pe-nav button:hover { background: rgba(var(--ebr, 124,58,237),.1); color: var(--ea, #a78bfa); }
  .pe-h { display: flex; align-items: center; gap: 12px; margin-bottom: 8px; }
  .pe-h b { flex: 1; font-size: 22px; letter-spacing: -.02em; }
  .pe-h .btn { width: auto; padding: 11px 22px; }
  .pe-sec { font-weight: 700; font-size: 17px; margin: 18px 0 8px; scroll-margin-top: 80px; }
  .pe .card { margin-bottom: 0; }
  .pe-gen { display: flex; align-items: center; gap: 0; position: relative; }
  .pe-gen input { padding-right: 112px !important; margin: 0 !important; }
  .pe-gen button { position: absolute; right: 8px; border: 0; background: none; color: var(--ea, #a78bfa); font: inherit; font-size: 13px; font-weight: 600; cursor: pointer; }
  .pe-in { position: relative; display: block; min-width: 110px; }
  .pe-in input { margin: 0 !important; padding-right: 48px !important; }
  .pe-in i { position: absolute; right: 12px; top: 50%; transform: translateY(-50%); font-style: normal; font-size: 12px; opacity: .45; pointer-events: none; }
  .pe-all { position: absolute; left: 50%; bottom: calc(100% + 4px); transform: translateX(-50%); z-index: 3; white-space: nowrap; border: 0; border-radius: 9px;
    background: #7a55e0; color: #fff; font: 600 11.5px/1 inherit; padding: 6px 10px; cursor: pointer; box-shadow: 0 4px 14px rgba(0,0,0,.3); }
  .pe-tbl td { overflow: visible; }
  .dk-drawer .dk-btns { position: sticky; bottom: -26px; margin: 18px -30px -26px; padding: 14px 30px 22px; background: inherit; z-index: 2;
    border-top: .5px solid rgba(var(--wr, 255,255,255),.1); }
  @media (max-width: 760px) { .dk-drawer .dk-btns { bottom: -18px; margin: 18px -16px -18px; padding: 12px 16px calc(14px + env(safe-area-inset-bottom)); } }
  .pe-tbl td { padding-top: 6px !important; padding-bottom: 6px !important; }
  @media (max-width: 760px) { .pe { grid-template-columns: 1fr; } .pe-nav { position: static; flex-direction: row; overflow-x: auto; }
    .pe-nav button { white-space: nowrap; } .pe-h b { font-size: 18px; } .pe .two { grid-template-columns: 1fr; }
    .pe-tbl .pe-in { min-width: 96px; } }

  /* история покупок клиента: раскрытие покупки */
  .ch-det { margin-top: 10px; padding: 12px 14px; border-radius: 14px; background: rgba(var(--wr, 255,255,255),.05); cursor: default; }
  body.erp-light .ch-det { background: rgba(0,0,0,.035); }
  .ch-items > div { display: flex; justify-content: space-between; gap: 12px; padding: 5px 0; font-size: 14px; border-bottom: .5px solid rgba(var(--wr, 255,255,255),.08); }
  body.erp-light .ch-items > div { border-color: rgba(0,0,0,.06); }
  .ch-items i { font-style: normal; opacity: .5; font-size: 12px; }
  .ch-kv { display: flex; flex-wrap: wrap; gap: 6px 16px; margin-top: 8px; font-size: 13px; opacity: .9; }
  .ch-tbl tr.on td { background: rgba(var(--ebr, 124,58,237),.06); }
  .ch-tbl tr.ch-open td { padding-top: 0 !important; }
  .ch-tbl tr.ch-open .ch-det { margin-top: 0; }

  /* ERP: профиль (кружок сверху), настройки по разделам, статистика долгов */
  .sh-btns { display: flex; align-items: center; gap: 10px; }
  .sh-ava { width: 40px; height: 40px; border-radius: 50%; border: 0; background: var(--eb, #7c3aed); color: var(--on-t, #fff); font-weight: 800; font-size: 15px; flex: none; cursor: pointer; padding: 0; }
  body.erp-desk .sh-ava { display: none; }
  .sh-ava { overflow: hidden; } .sh-ava img, .pf-ava img { width: 100%; height: 100%; object-fit: cover; display: block; border-radius: 50%; }
  .pf-ava { overflow: hidden; }
  .pf-team { width: 100%; margin: 4px 0 10px; padding: 15px; font-size: 16px; }
  #to-erp { position: fixed; bottom: calc(92px + env(safe-area-inset-bottom)); right: 12px; z-index: 60; padding: 9px 14px; border-radius: 99px;
    background: #7c3aed; color: #fff; font-weight: 700; font-size: 14px; border: 0; box-shadow: 0 6px 18px rgba(124,58,237,.35); }
  /* переход RADI ERP ↔ RADI Team: без заставки с логотипом — экран уходит вглубь, фиолетовое свечение, кабинет проявляется */
  #xfade { position: fixed; inset: 0; z-index: 130; pointer-events: none; opacity: 0; transition: opacity .5s cubic-bezier(.4,0,.2,1);
    background: radial-gradient(520px 420px at 85% 0%, rgba(124,58,237,.42), transparent 70%),
                radial-gradient(460px 380px at 0% 100%, rgba(91,33,182,.32), transparent 70%), #06050c; overflow: hidden; }
  #xfade.on { opacity: 1; pointer-events: auto; }
  #xfade.to-light { background: #f5f5f7; } #xfade.to-dark { background: #000; }
  .xf-orb { position: absolute; left: 50%; top: 50%; width: 90px; height: 90px; margin: -45px 0 0 -45px; border-radius: 50%; opacity: 0;
    background: radial-gradient(circle, rgba(221,214,254,.95) 0%, rgba(167,139,250,.65) 28%, rgba(124,58,237,.25) 52%, transparent 72%); }
  #xfade.on .xf-orb { animation: xfBloom 1s cubic-bezier(.2,.8,.2,1) .05s both; }
  #xfade.to-light .xf-orb, #xfade.to-dark .xf-orb { background: radial-gradient(circle, rgba(167,139,250,.55), rgba(124,58,237,.18) 45%, transparent 70%); }
  @keyframes xfBloom { 0% { opacity: 0; transform: scale(.2); } 45% { opacity: 1; } 100% { opacity: 0; transform: scale(9); } }
  body.xf-out > *:not(#xfade):not(#splash) { transform: scale(.94); filter: blur(6px); opacity: .5; transform-origin: 50% 40%;
    transition: transform .55s cubic-bezier(.4,0,.2,1), filter .55s ease, opacity .55s ease; }
  #splash.tm-sp { transition: opacity .7s cubic-bezier(.4,0,.2,1), visibility .7s, transform .7s cubic-bezier(.4,0,.2,1); }
  #splash.tm-sp.out { transform: scale(1.06); }
  #splash.tm-sp .xf-orb { opacity: .9; animation: xfBreath 1.6s ease-in-out infinite; }
  #splash.erp-sp.xf-quick { background: #f5f5f7; transition: opacity .6s cubic-bezier(.4,0,.2,1), visibility .6s; }
  #splash.erp-sp.xf-quick.xf-dark { background: #000; }
  #splash.erp-sp.xf-quick.out { transform: none; }
  @keyframes xfBreath { 0%, 100% { transform: scale(.9); opacity: .55; } 50% { transform: scale(1.35); opacity: 1; } }
  body.xf-in #brand, body.xf-in [id^="view-"]:not(.hidden) > *, body.xf-in #shop-body > *, body.xf-in .sh-top {
    animation: xfRise .8s cubic-bezier(.16,1,.3,1) both; }
  body.xf-in [id^="view-"]:not(.hidden) > :nth-child(2), body.xf-in #shop-body > :nth-child(2) { animation-delay: .06s; }
  body.xf-in [id^="view-"]:not(.hidden) > :nth-child(3), body.xf-in #shop-body > :nth-child(3) { animation-delay: .12s; }
  body.xf-in [id^="view-"]:not(.hidden) > :nth-child(4), body.xf-in #shop-body > :nth-child(4) { animation-delay: .18s; }
  body.xf-in [id^="view-"]:not(.hidden) > :nth-child(5), body.xf-in #shop-body > :nth-child(5) { animation-delay: .24s; }
  body.xf-in [id^="view-"]:not(.hidden) > :nth-child(n+6), body.xf-in #shop-body > :nth-child(n+6) { animation-delay: .3s; }
  @keyframes xfRise { from { opacity: 0; transform: translateY(22px) scale(.985); filter: blur(6px); } to { opacity: 1; transform: none; filter: blur(0); } }
  .pf-top { text-align: center; padding: 8px 0 16px; }
  .pf-ava { width: 92px; height: 92px; border-radius: 50%; background: var(--eb, #7c3aed); color: var(--on-t, #fff); display: flex; align-items: center; justify-content: center; font-size: 34px; font-weight: 800; margin: 0 auto 12px; }
  .pf-top b { display: block; font-size: 21px; }
  .pf-top span { display: block; color: var(--hint); font-size: 14px; margin-top: 4px; }
  .pf-btn { width: 100%; border: 0; border-radius: 999px; padding: 16px; margin-top: 10px; font-size: 16px; font-weight: 700; background: rgba(118,118,128,.14); color: var(--text); cursor: pointer; }
  .pf-btn.red { color: var(--red); }
  .pf-btn small { display: block; font-weight: 500; color: var(--hint); font-size: 12.5px; margin-top: 2px; }
  .pt-opt { display: flex; justify-content: space-between; align-items: center; width: 100%; border: 0; background: transparent; color: var(--text); padding: 14px 4px; border-bottom: 1px solid var(--line); font-size: 15.5px; text-align: left; cursor: pointer; }
  .pt-opt.on b { color: var(--ea, #a78bfa); }
  .set-me { display: flex; align-items: center; gap: 14px; width: 100%; text-align: left; cursor: pointer; }
  .set-me .pf-ava { width: 60px; height: 60px; font-size: 22px; margin: 0; flex: none; }
  .set-me b { display: block; font-size: 17px; }
  .set-me span { color: var(--hint); font-size: 13.5px; }
  .set-list { padding: 2px 0 !important; overflow: hidden; }
  .set-list .row-btn { margin: 0; border-radius: 0; box-shadow: none !important; background: transparent !important; border: 0; border-bottom: 1px solid var(--line); }
  .set-list .row-btn:last-child { border-bottom: 0; }
  body.erp-ui #view-shop .set-list .row-btn, body.erp-ui #view-shop .set-me { background: transparent !important; box-shadow: none !important; border-radius: 0; }
  body.erp-ui #view-shop .set-me { border: 0; padding: 0; color: var(--text); }
  body.erp-ui #view-shop .set-me b { color: var(--text); }
  .dst-ic svg { width: 24px; height: 24px; }
  .set-list .row-btn .rt span { color: var(--hint); font-weight: 500; }
  .set-back { border: 0; background: none; color: var(--ea, #a78bfa); font-weight: 700; font-size: 15px; padding: 4px 4px 12px; cursor: pointer; }
  .db-top { display: flex; gap: 8px; align-items: center; margin-bottom: 10px; }
  .dbr.dbr-in { margin-bottom: 8px; cursor: pointer; } .dbr.dbr-in .dbr-pay { justify-self: end; }
  .dd-tiles { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; }
  .dd-tiles > div { background: rgba(118,118,128,.1); border-radius: 16px; padding: 12px 16px; display: flex; flex-direction: column; gap: 8px; }
  .dd-tiles span { font-size: 13.5px; font-weight: 600; opacity: .75; } .dd-tiles b { font-size: 16px; }
  .dd-empty { margin-top: 16px; border: 1.5px dashed var(--line); border-radius: 18px; padding: 70px 16px; text-align: center; display: flex; flex-direction: column; gap: 8px; }
  .dd-empty b { font-size: 20px; } .dd-empty span { opacity: .6; font-size: 14px; }
  .dd-kv { display: flex; justify-content: space-between; gap: 12px; padding: 12px 0; border-top: .5px solid var(--line); } .dd-kv:first-child { border-top: 0; }
  .dd-kv span { opacity: .65; } .dd-kv b { text-align: right; }
  .db-fl { display: flex; flex-wrap: wrap; gap: 6px; margin: -2px 0 12px; }
  .db-fl button { border: 1px solid var(--line); background: var(--card); color: inherit; border-radius: 99px; padding: 7px 12px; font-size: 13px; font-weight: 600; cursor: pointer; white-space: nowrap; }
  .db-fl button.on { background: rgba(var(--ebr, 124,58,237),.12); border-color: var(--ea, #7c3aed); color: var(--ea, #7c3aed); }
  .db-fl button.x { border-color: transparent; background: none; color: var(--red); }
  .db-top .seg { flex: 1; margin: 0 !important; }
  .db-stat { width: 46px; height: 46px; border-radius: 50%; border: 0; background: rgba(118,118,128,.16); color: var(--ea, #a78bfa); display: flex; align-items: center; justify-content: center; flex: none; cursor: pointer; }
  .dst-h { display: flex; align-items: center; gap: 14px; padding-bottom: 12px; border-bottom: 1px solid var(--line); margin-bottom: 4px; }
  .dst-ic { width: 52px; height: 52px; border-radius: 50%; background: rgba(var(--ebr, 124,58,237),.16); color: var(--ea, #a78bfa); display: flex; align-items: center; justify-content: center; font-size: 22px; flex: none; }
  .dst-h b { display: block; font-size: 16px; }
  .dst-h .big { font-size: 26px; font-weight: 800; color: var(--ea, #a78bfa); }
  .dst-h .big small { font-size: 14px; color: var(--hint); font-weight: 600; }
  .dst-r { display: flex; justify-content: space-between; align-items: center; width: 100%; border: 0; background: none; color: var(--text); padding: 13px 0; border-bottom: 1px solid var(--line); font-size: 15px; text-align: left; }
  .dst-r:last-child { border-bottom: 0; }
  .dst-r span { color: var(--hint); }
  button.dst-r { cursor: pointer; }
  .db-stat svg { width: 22px; height: 22px; stroke-width: 2.4; }

  /* ERP: список клиентов — таблица на компьютере, отдельные карточки на телефоне */
  /* ОБЩАЯ ТЕМА СПИСКОВ: все списки на компьютере — таблица (.tbl), строки через одну с фоном; меняется здесь — меняется везде */
  .cl-tw, .tbl-w { padding: 0 !important; overflow-x: auto; }
  .tbl { width: 100%; border-collapse: collapse; font-size: 14px; }
  .tbl th { text-align: left; font-size: 12.5px; font-weight: 600; color: var(--hint); padding: 14px 14px 10px; border-bottom: 1px solid var(--line); white-space: nowrap; }
  .tbl td { padding: 13px 14px; border-bottom: 1px solid var(--line); vertical-align: middle; }
  .tbl tbody tr { cursor: pointer; }
  .tbl tbody tr:nth-child(even) td { background: rgba(118,118,128,.06); }
  .tbl tbody tr:hover td { background: rgba(var(--ebr, 124,58,237),.10); }
  .tbl tbody tr:last-child td { border-bottom: 0; }
  .tbl .num { text-align: right; white-space: nowrap; }
  .tbl .nw { white-space: nowrap; }
  .tbl tbody tr.tbl-x td { background: rgba(var(--ebr, 124,58,237),.06) !important; cursor: default; }
  .tbl .sub { display: block; font-size: 12px; color: var(--hint); margin-top: 2px; font-weight: 400; }
  .tbl .tag { display: inline-block; font-size: 11.5px; padding: 2px 8px; border-radius: 8px; background: rgba(var(--ebr, 124,58,237),.12); margin: 1px 4px 1px 0; white-space: nowrap; }
  .tbl .red { color: var(--red); font-weight: 700; } .tbl .grn { color: var(--green); font-weight: 700; }
  .tbl-date td { font-weight: 700; background: transparent !important; padding-top: 18px !important; cursor: default; }
  .cl-cards { display: grid; gap: 10px; }
  .cl-card { margin: 0 !important; padding: 14px 16px !important; cursor: pointer; }
  .cl-pills { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 8px; }
  /* «Все клиенты»: пометки статуса и компании, фильтр */
  .cl-bds { display: flex; gap: 5px; flex-wrap: wrap; margin-top: 5px; }
  .cl-bds:empty { display: none; }
  .cl-bd { display: inline-block; font-size: 11px; font-weight: 700; line-height: 1; padding: 4px 8px; border-radius: 99px; letter-spacing: .02em;
    vertical-align: 2px; white-space: nowrap; background: rgba(127,127,140,.14); color: var(--hint); }
  td .cl-bd { margin-left: 4px; }
  .sd-tier.sd-m { display: none; } .rt .sd-tier.sd-m { margin: 6px 0 0; width: fit-content; }
  @media (max-width: 760px) { .sd-tier.sd-d { display: none; } .rt .sd-tier.sd-m { display: block; } }
  .sd-tier { margin-right: 12px; font-size: 12px; padding: 6px 10px; vertical-align: 1px; } .sd-tier.can { cursor: pointer; }
  .sd-tier.can:hover { filter: brightness(.95); box-shadow: 0 0 0 1.5px currentColor inset; }
  .cl-bd.t-bronza { background: rgba(184,115,51,.15); color: #b26a2c; }
  .cl-bd.t-silver { background: rgba(120,130,150,.18); color: #6b7385; }
  .cl-bd.t-gold { background: rgba(212,165,20,.18); color: #b8860b; }
  /* кнопка внизу (Новый клиент / Период) — вплотную к нижней панели, под ней ничего не просвечивает */
  body.erp-ui:not(.erp-desk) #shop-body > .bottom-bar { bottom: 81px; padding-bottom: 8px; box-shadow: 0 48px 0 var(--bg); }
  body.erp-ui .sd-stick .row-btn { margin: 0 !important; }
  /* кнопки-строки «Период» / «Дата … Выбрать ›» — прозрачно-фиолетовые */
  body.erp-ui .row-btn.tint-row, body.erp-ui #view-shop .row-btn.tint-row { background: rgba(var(--ebr, 124,58,237),.1) !important;
    box-shadow: inset 0 0 0 1px rgba(var(--ebr, 124,58,237),.3) !important; border: 0 !important; }
  body.erp-ui .sd-stick .row-btn.tint-row { background: color-mix(in srgb, rgb(var(--ebr, 124,58,237)) 10%, var(--bg)) !important; }
  body.erp-ui .row-btn.tint-row .ri, body.erp-ui .row-btn.tint-row .ri svg { color: var(--blue-t, #6d28d9) !important; }
  body.erp-ui .row-btn.tint-row .ri { background: rgba(var(--ebr, 124,58,237),.14) !important; }
  body.erp-ui .row-btn.tint-row .ra { color: var(--blue-t, #6d28d9) !important; font-weight: 600 !important; }
  body.erp-ui .row-btn.tint-row .rt b { color: var(--text) !important; }
  body.erp-ui #shop-body > .bottom-bar .btn-main { box-shadow: 0 8px 22px rgba(var(--ebr, 124,58,237),.32) !important; }
  /* значимые кнопки — свой цвет */
  body.erp-ui .btn.tone-del, body.erp-ui #view-shop .btn.tone-del { background: rgba(239,68,68,.12) !important; color: #e5484d !important; }
  body.erp-ui .btn.tone-pay, body.erp-ui #view-shop .btn.tone-pay { background: rgba(16,185,129,.14) !important; color: #0f9f6e !important; }
  body.erp-ui:not(.erp-light) .btn.tone-pay { color: #34d399 !important; } body.erp-ui:not(.erp-light) .btn.tone-del { color: #ff6b6b !important; }
  body.erp-ui .btn.tone-mute { color: var(--hint) !important; }
  body.erp-ui .row-btn.pick-on { background: rgba(var(--ebr, 124,58,237),.1) !important; box-shadow: inset 0 0 0 1.5px rgba(var(--ebr, 124,58,237),.55) !important; }
  body.erp-ui .row-btn.pick-on b, body.erp-ui .row-btn.pick-on .ra { color: var(--blue-t, #6d28d9) !important; }
  /* заметки клиента — прозрачно-красные карточки */
  .cn-list { display: flex; flex-direction: column; gap: 10px; margin-bottom: 12px; }
  .cn-note { background: rgba(239,68,68,.07); border: 1px solid rgba(239,68,68,.2); border-left: 4px solid #ef4444; border-radius: 16px; padding: 13px 15px 10px; }
  body.erp-ui:not(.erp-light) .cn-note { background: rgba(239,68,68,.1); border-color: rgba(239,68,68,.3); border-left-color: #f87171; }
  .cn-t { white-space: pre-line; font-size: 15px; line-height: 1.45; color: var(--text); }
  .cn-m { display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-top: 8px; font-size: 12.5px; color: var(--hint); }
  .cn-tag { display: inline-block; border: 0; margin: 0 0 7px; padding: 4px 10px; border-radius: 99px; font-size: 12px; font-weight: 600;
    background: rgba(239,68,68,.12); color: #d93d42; }
  body.erp-ui:not(.erp-light) .cn-tag { color: #ff8a8a; }
  .cn-del { border: 0; background: none; color: #e5484d; font-weight: 600; font-size: 13px; padding: 4px 0 4px 10px; }
  /* фильтр: строки с датами / магазин */
  .cf-sel { margin: 0 0 8px !important; width: 100%; }
  .cf-row { margin-bottom: 8px !important; padding: 13px 15px !important; }
  .cf-row .ra { font-weight: 600; font-size: 13.5px; }
  .cf-x { font-style: normal; margin-left: 6px; color: var(--hint); padding: 2px 4px; }
  .cl-bd.trial { background: rgba(16,185,129,.14); color: #0f9f6e; }
  .cl-bd.bot { background: rgba(34,158,217,.14); color: #1d8fc7; }
  .cl-bd.co { background: rgba(var(--ebr, 124,58,237),.13); color: var(--blue-t, #7c3aed); }
  /* Транзакции как в BILLZ: карточки, панель продажи сбоку, итоги справа (компьютер) */
  .txc { display: flex; gap: 14px; align-items: center; padding: 14px 16px; margin-bottom: 10px; cursor: pointer; border-radius: 20px;
    background: var(--card); border: 1px solid var(--line); transition: transform .15s, background .2s, border-color .2s; }
  .txc:active { transform: scale(.99); }
  .txc.on { background: rgba(var(--ebr, 124,58,237),.1); border-color: rgba(var(--ebr, 124,58,237),.5); }
  .txc-u { width: 52px; height: 52px; border-radius: 50%; flex: none; display: grid; place-items: center; font-size: 13px; font-weight: 600;
    background: var(--card2); color: var(--blue-t, #7c3aed); }
  .txc-m { flex: 1; min-width: 0; }
  .txc-row { display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-top: 8px; }
  .txc-row:first-child { margin-top: 0; align-items: flex-start; }
  .txc-t { font-size: 14px; color: var(--hint); }
  .txc-d { font-size: 14px; font-weight: 550; margin-top: 2px; font-variant-numeric: tabular-nums; }
  .txc-r { text-align: right; min-width: 0; }
  .txc-a { font-weight: 650; color: var(--blue-t, #7c3aed); font-variant-numeric: tabular-nums; white-space: nowrap; }
  .txc-a.red { color: var(--red); } .txc-a.grn { color: var(--green); }
  .txc-p { font-size: 13px; color: var(--hint); margin-top: 3px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .txc-cl { border: 0; background: var(--card2); border-radius: 99px; padding: 6px 12px; font-size: 13px; font-weight: 550; color: var(--text);
    min-width: 0; max-width: 62%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  button.txc-cl { color: var(--blue-t, #7c3aed); cursor: pointer; }
  .txc-bn { border-radius: 99px; padding: 5px 11px; font-size: 12.5px; font-weight: 650; background: var(--blue, #7c3aed); color: #fff; white-space: nowrap; flex: none; }
  .txc-bn.off { background: var(--card2); color: var(--hint); }
  .txc .tot { margin-top: 10px; }
  .tx-wrap { display: grid; grid-template-columns: minmax(0,1fr) 300px; gap: 16px; align-items: start; }
  .tx-sum { position: sticky; top: 12px; }
  .tx-bar { display: flex; gap: 10px; align-items: center; padding: 10px 12px; } .tx-bar input { margin: 0; flex: 1; min-width: 0; }
  .tx-bar .btn { white-space: nowrap; width: auto; padding: 12px 16px; } .tx-bar .btn.on { outline: 2px solid var(--accent, #8b5cf6); }
  .tx-flt { padding: 14px 16px; } .tx-fg { display: grid; grid-template-columns: 1fr 1fr; gap: 6px 16px; } .tx-fg select, .tx-fg input { margin: 0; }
  @media (max-width: 700px) { .tx-fg { grid-template-columns: 1fr; } .tx-fg > div:empty { display: none; } }
  .tx-sum .card { margin-bottom: 12px; }
  .ts-h { font-size: 13px; color: var(--hint); }
  .ts-v { font-size: 22px; font-weight: 650; margin-top: 2px; color: var(--blue-t, #7c3aed); font-variant-numeric: tabular-nums; }
  .ts-g { display: grid; grid-template-columns: 1fr 1fr; gap: 10px 12px; margin-top: 12px; padding-top: 12px; border-top: 1px dashed var(--line); font-size: 12.5px; }
  .ts-g b { display: block; font-weight: 600; color: var(--blue-t, #7c3aed); font-size: 13px; margin-top: 1px; }
  #sd-ov { position: fixed; inset: 0; z-index: 60; background: rgba(0,0,0,.45); opacity: 0; transition: opacity .32s; }
  #sd-ov.on { opacity: 1; }
  #sd-pan { position: fixed; top: 0; right: 0; bottom: 0; width: min(560px, 100vw); z-index: 61; background: var(--bg); overflow-y: auto;
    padding: calc(20px + env(safe-area-inset-top)) 20px calc(24px + env(safe-area-inset-bottom)); border-radius: 28px 0 0 28px;
    transform: translateX(104%); transition: transform .4s cubic-bezier(.2,.8,.2,1); box-shadow: -20px 0 60px rgba(0,0,0,.35); overscroll-behavior: contain; }
  #sd-pan.on { transform: none; }
  #sd-pan.drag { transition: none; }
  @media (max-width: 700px) { #sd-pan { border-radius: 0; } }
  .sd-h { display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; margin-bottom: 16px; }
  .sd-x { width: 40px; height: 40px; border-radius: 50%; background: var(--card2); font-size: 17px; flex: none; color: var(--text); }
  .sd-acts { display: grid; grid-auto-flow: column; grid-auto-columns: 1fr; gap: 8px; margin-top: 4px; }
  .sd-acts .btn { padding: 14px 8px; }
  body:not(.erp-light) .cl-bd.t-bronza { color: #e0a06a; } body:not(.erp-light) .cl-bd.t-silver { color: #c3c9d6; }
  body:not(.erp-light) .cl-bd.t-gold { color: #f1c94a; }
  .cl-srch { display: flex; gap: 8px; align-items: center; }
  .cl-srch input { flex: 1; min-width: 0; }
  .pt-row { display: grid; grid-template-columns: 52px 1fr minmax(200px, 300px) auto; gap: 8px; align-items: center; padding: 6px 0; border-top: .5px solid var(--line); }
  .pt-row:first-child { border-top: 0; } .pt-row input, .pt-row select { margin: 0 !important; } .pt-row .pt-ic { text-align: center; padding: 0 !important; height: 44px; border-radius: 12px; }
  .pt-row.off .pt-tt, .pt-row.off .pt-ic, .pt-row.off .pt-k { opacity: .5; }
  @media (max-width: 760px) { .pt-row { grid-template-columns: 46px 1fr auto; } .pt-row .pt-k { grid-column: 1 / -1; grid-row: 2; } }
  .cfu { padding: 10px 0; border-top: .5px solid var(--line); } .cfu:first-of-type { border-top: 0; }
  .cfu-b { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; } .cfu-b .btn { width: auto; margin: 0; }
  .cf-vals { display: flex; flex-wrap: wrap; gap: 6px; } .cf-v { display: inline-flex; align-items: center; gap: 6px; padding: 6px 6px 6px 12px; border-radius: 10px;
    background: rgba(var(--ebr, 139,92,246),.14); font-weight: 600; font-size: 14px; }
  .cf-v button { border: 0; background: none; color: inherit; opacity: .55; cursor: pointer; font-size: 13px; padding: 2px 4px; }
  .cl-bd.cf { background: rgba(var(--ebr, 139,92,246),.1); color: var(--ea, #7c3aed); }
  .cl-srch .cl-newb { flex: none; width: auto; margin: 0; padding: 0 20px; height: 48px; white-space: nowrap; }
  @media (max-width: 760px) { .cl-srch { flex-wrap: wrap; } .cl-srch .cl-newb { flex-basis: 100%; height: 46px; } }
  .cl-fbtn { position: relative; flex: none; width: 46px; height: 46px; border-radius: 14px; border: 0; display: grid; place-items: center;
    background: var(--card2, rgba(127,127,140,.12)); color: var(--text); }
  .cl-fbtn.on { background: var(--blue, #7c3aed); color: #fff; }
  .cl-fbtn i { position: absolute; top: -5px; right: -5px; min-width: 18px; height: 18px; border-radius: 9px; background: #ef4444; color: #fff;
    font: 700 11px/18px system-ui; font-style: normal; padding: 0 4px; }
  .cl-fsum { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; align-items: center; }
  .cl-fsum span { font-size: 12.5px; padding: 5px 10px; border-radius: 99px; background: rgba(var(--ebr, 124,58,237),.12); color: var(--blue-t, #7c3aed); font-weight: 600; }
  .cl-fsum button { border: 0; background: none; color: var(--red, #ef4444); font-weight: 700; font-size: 12.5px; padding: 5px 4px; }
  .cf-l { font-size: 12.5px; font-weight: 700; color: var(--hint); text-transform: uppercase; letter-spacing: .04em; margin: 14px 2px 7px; }
  .cf-chips { display: flex; flex-wrap: wrap; gap: 7px; }
  .cf-chips button { border: 1px solid var(--line); background: transparent; color: var(--text); border-radius: 99px; padding: 8px 13px; font-size: 13.5px; font-weight: 600; }
  .cf-chips button.on { background: var(--blue, #7c3aed); border-color: var(--blue, #7c3aed); color: #fff; }
  .cf-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
  .cf-2 input, #cf-mgr { margin: 0; width: 100%; }
  .cl-pills .pill { margin: 0; }
  .pill.cl-dt, body.erp-ui #view-shop .pill.cl-dt { color: var(--red) !important; }

  /* ERP: долги как в BILLZ — строки (сумма · клиент · «Погасить»), справа итоги, внизу страницы */
  .db-wrap { display: grid; grid-template-columns: minmax(0, 1fr) 320px; gap: 18px; align-items: start; }
  .db-side { position: sticky; top: 16px; display: grid; gap: 12px; }
  .db-sbtn { display: flex; justify-content: space-between; align-items: center; width: 100%; }
  .db-st { margin: 0 !important; }
  .db-st .dst-h { justify-content: space-between; }
  .db-st .big { font-size: 22px; }
  .dbr-list { display: grid; gap: 8px; margin-bottom: 12px; }
  .dbr { display: grid; grid-template-columns: 12px minmax(150px, 1fr) minmax(160px, 1.3fr) 120px 30px; gap: 16px; align-items: center;
    padding: 14px 16px; border-radius: 16px; background: var(--card, rgba(118,118,128,.08)); border: 1px solid var(--line); cursor: pointer; }
  .dbr:hover { background: rgba(var(--ebr, 124,58,237),.08); }
  .dbr .dot-c { width: 10px; height: 10px; border-radius: 50%; margin: 0; }
  .dbr-a b, .dbr-c b { display: block; font-size: 15px; }
  .dbr-a span, .dbr-c span { display: block; color: var(--hint); font-size: 13px; margin-top: 3px; }
  .dbr-a b { color: var(--ea, #a78bfa); }
  .dbr-pay { border: 0; border-radius: 10px; background: var(--eb, #7c3aed); color: var(--on-t, #fff); font-weight: 700; padding: 10px 18px; cursor: pointer; }
  .dbr-pay, .dbr-paid { width: 100%; text-align: center; box-sizing: border-box; }
  .dbr-paid { border: 1px solid var(--line); border-radius: 10px; color: var(--hint); padding: 9px 16px; font-weight: 600; }
  .dbr-go { width: 30px; height: 30px; border-radius: 50%; border: 0; background: rgba(118,118,128,.16); color: var(--text); font-size: 17px; cursor: pointer; padding: 0; }
  .db-pager { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; margin: 6px 0 14px; }
  .db-pg { display: flex; gap: 4px; align-items: center; flex-wrap: wrap; }
  .db-pg button { min-width: 36px; height: 36px; border-radius: 10px; border: 1px solid transparent; background: none; color: var(--text); cursor: pointer; font-weight: 600; }
  .db-pg button.on { border-color: var(--line); background: rgba(118,118,128,.14); }
  .db-pg span { color: var(--hint); padding: 0 4px; }
  .db-per { display: flex; align-items: center; gap: 8px; color: var(--hint); font-size: 13.5px; }
  .db-per select { margin: 0; width: auto; padding: 6px 10px; }
  /* ===== RADI ERP: фиолетовый акцент (цвет RADI; переменные --blue* исторически) и заметные линии. Цвет — в переменных: ночь / день ===== */
  body.erp-ui { --line: rgba(255,255,255,.15); --blue: #8b5cf6; --blue-t: #b49cff; --eb: #8b5cf6; --ebr: 139,92,246; --ea: #b49cff; --ear: 180,156,255;
    --on-bg: #8b5cf6; --on-t: #fff; }
  body.erp-ui.erp-light { --line: rgba(0,0,0,.12); --blue: #7c3aed; --blue-t: #6d28d9; --eb: #7c3aed; --ebr: 124,58,237; --ea: #6d28d9; --ear: 109,40,217;
    --on-bg: #7c3aed; --on-t: #fff; }
  body.erp-ui.erp-light #view-shop .card, body.erp-ui.erp-light .dk-in { border-color: rgba(0,0,0,.09) !important; }
  body.erp-ui .kv, body.erp-ui .tx, body.erp-ui .sale { border-top: 1px solid var(--line) !important; }
  body.erp-ui .mod-h, body.erp-ui .dk-dh, body.erp-ui .ch-items > div, body.erp-ui .dk-tbl th, body.erp-ui .dk-tbl td { border-bottom: 1px solid var(--line) !important; }
  body.erp-ui .kv:first-child, body.erp-ui .tx:first-child, body.erp-ui .sale:first-child { border-top: 0 !important; }  /* без линии над первой строкой */
  body.erp-ui .mod-c .mod-h { border-bottom: 0 !important; }  /* закрытый раздел меню — без лишней линии под заголовком */
  body.erp-ui:not(.sh-menu) .app-out { display: none !important; }
  /* быстрые клавиши продажи — подсказки только на компьютере */
  .hk { display: none; }
  body.erp-desk .hk { display: inline-grid; place-items: center; min-width: 22px; height: 22px; padding: 0 6px; margin-right: 10px; border-radius: 7px;
    font: 700 12px/1 -apple-system, system-ui, sans-serif; font-style: normal; color: var(--hint); background: rgba(var(--wr, 255,255,255),.06);
    border: 1px solid var(--line); flex: none; box-sizing: border-box; }
  body.erp-desk .hk-k { margin: 0 0 0 10px; font-size: 11px; }
  body.erp-desk .btn-main .hk-k { color: rgba(255,255,255,.85); background: rgba(255,255,255,.16); border-color: rgba(255,255,255,.25); }
  body.erp-desk .pay-tile { position: relative; }
  body.erp-desk .hk-t { position: absolute; top: 8px; left: 8px; margin: 0; }
  body.erp-desk .hk-on { outline: 2px solid var(--blue, #7c3aed) !important; outline-offset: -2px; }
  body.erp-desk .hk-on .hk { color: #fff; background: var(--blue, #7c3aed); border-color: transparent; }
  body.erp-ui .tx-a, body.erp-ui a.tx-a, body.erp-ui .kv b.tx-a { color: var(--blue-t); }  /* без !important — возвраты остаются красными */
  body.erp-ui .seg button.on, body.erp-ui .chips button.on { background: var(--blue) !important; color: #fff !important; }
  body.erp-ui #shop-nav button.on { color: var(--blue-t) !important; background: rgba(var(--ebr),.14) !important; }
  body.erp-ui .pay-tile.on { border-color: var(--blue) !important; background: rgba(var(--ebr),.12) !important; }
  body.erp-ui #view-shop input:focus, body.erp-ui .sheet input:focus, body.erp-ui .sheet textarea:focus, body.erp-ui .dk-in input:focus { box-shadow: 0 0 0 1.5px var(--blue) !important; }
  body.erp-ui .sh-icon { color: var(--blue-t); }
  /* телефон — во всю ширину, как в BILLZ: карточки от края до края, остальное (поиск, фильтры, заголовки) — с отступом */
  body.erp-ui:not(.erp-desk) .wrap { padding-left: 0; padding-right: 0; }
  body.erp-ui:not(.erp-desk) #view-shop .sh-head { padding-left: 18px; padding-right: 14px; }
  body.erp-ui:not(.erp-desk) #shop-body { padding-left: 12px; padding-right: 12px; box-sizing: border-box; }
  body.erp-ui:not(.erp-desk) #shop-body > .card { margin-left: -12px; margin-right: -12px; border-left: 0 !important; border-right: 0 !important; border-radius: 24px;
    padding-left: 20px; padding-right: 20px; }
  /* переход внутрь (продажа) — страница выезжает справа; назад — слева */
  body.erp-ui #shop-body.anim-push { animation: erpPush .42s cubic-bezier(.2,.85,.25,1) both; }
  body.erp-ui #shop-body.anim-pop { animation: erpPopBack .36s cubic-bezier(.2,.85,.25,1) both; }
  @keyframes erpPush { from { transform: translate3d(38%, 0, 0); opacity: 0; } 40% { opacity: 1; } to { transform: none; opacity: 1; } }
  @keyframes erpPopBack { from { transform: translate3d(-22%, 0, 0); opacity: 0; } to { transform: none; opacity: 1; } }
  #view-shop { overflow-x: clip; }
</style>
</head>
<body>
<div id="rec" class="hidden">
  <div class="rec-code"><span id="rec-say">Скажите вслух число</span><b id="rec-code">—</b></div>
  <div class="rec-ring"><svg viewBox="0 0 100 100"><circle cx="50" cy="50" r="48" id="rec-prog"/></svg>
    <video id="rec-v" playsinline muted autoplay></video><div class="rec-ph" id="rec-ph">📹</div></div>
  <div class="rec-hint" id="rec-hint">Включаю камеру…</div>
  <button class="btn btn-main rec-btn" id="rec-btn" disabled>● Записать</button>
  <label class="btn btn-soft rec-btn hidden" id="rec-file"><span id="rec-file-t">📹 Открыть камеру</span><input type="file" accept="video/*" capture="user" hidden id="rec-input"></label>
  <button class="rec-x" id="rec-x">Отмена</button>
</div>
<div id="splash"><img src="/static/radi-logo.png" alt="RADI &amp; CO."><div class="sp-line"><i></i></div></div>
<script>/* RADI ERP: своя заставка — белый фон, логотип RADI & CO. (анимация всегда целиком, не зависит от загрузки) */
(function () { var s = document.getElementById("splash"), bars = function (c, l) { try { window.RadiApp.setBars(c, l); } catch (e) {} };
  if (/[?&]app=team\b/.test(location.search)) {  // RADI Team из RADI ERP: без логотипа — только мягкое свечение и плавное появление
    s.className = "tm-sp"; s.innerHTML = '<i class="xf-orb"></i>'; bars("#06050c", false); return; }
  if (!/[?&]app=erp\b/.test(location.search)) return;
  var back = ""; try { back = sessionStorage.getItem("radi_xf") || ""; sessionStorage.removeItem("radi_xf"); } catch (e) {}
  if (back) {  // возврат из RADI Team в кассу — тоже без заставки
    var dark = back === "dark"; s.className = "erp-sp xf-quick" + (dark ? " xf-dark" : ""); s.innerHTML = "";
    bars(dark ? "#000000" : "#f5f5f7", !dark); return; }
  s.className = "erp-sp";
  s.innerHTML = '<div class="esp-logo"><img src="/static/radi-erp-logo.png" alt="RADI &amp; CO."><i class="esp-shine"></i></div><div class="sp-line esp-line"><i></i></div>'; })();</script>
<div class="wrap">
  <div class="brand brand-c hidden" id="brand">
    <img class="brand-logo" src="/static/radi-logo.png" alt="RADI &amp; CO.">
    <span id="br-sub">мини-приложение</span><b id="br-title" class="hidden"></b>
    <div class="logo-mark hidden"><svg viewBox="0 0 64 40"><defs><linearGradient id="lgR" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#ffffff"/><stop offset=".55" stop-color="#c9cbe0"/><stop offset="1" stop-color="#7d8199"/></linearGradient></defs><text x="31" y="31" text-anchor="middle" font-family="Didot,Georgia,serif" font-style="italic" font-weight="700" font-size="31" letter-spacing="-4" fill="url(#lgR)">RD</text></svg></div></div>
  <div id="loading" class="card empty"><img class="load-logo" src="/static/radi-logo.png" alt=""></div>
  <div id="error" class="card empty hidden"></div>

  <div id="seg" class="seg hidden">
    <button data-view="me" class="on">Мой кабинет</button>
    <button data-view="team">👥 Команда</button>
  </div>

  <!-- ЛИЧНЫЙ КАБИНЕТ -->
  <div id="view-me" class="hidden">
    <div class="profile">
      <label class="ava">
        <span id="me-ava" style="display:contents"></span>
        <span class="ava-edit">📷</span>
        <input type="file" id="ava-file" accept="image/*" hidden>
      </label>
      <div style="min-width:0">
        <div class="pname" id="p-name"></div>
        <div class="prole" id="p-role"></div>
        <div class="lvl-pill" id="p-lvl"></div>
        <div><div class="lang-switch" id="me-langsw"></div></div>
      </div>
    </div>

    <div class="goal"><span id="g-have"></span> <small>/ <span id="g-goal"></span> <span data-sx="h"></span></small></div>
    <div class="hint" id="g-to"></div>
    <div class="bar-row"><div class="bar"><div id="g-bar" style="width:0"></div></div><div class="pct" id="g-pct"></div></div>

    <div class="card hidden" id="my-team"></div>
    <div class="stats">
      <div class="stat s1"><div class="ic">📅</div><b id="s-month"></b><span data-sx="per_month"></span></div>
      <div class="stat s2"><div class="ic">🔥</div><b id="s-streak"></b><span data-sx="in_row"></span></div>
      <div class="stat s3"><div class="ic">📊</div><b id="s-level"></b><span data-sx="cur_rank"></span></div>
    </div>

    <button class="card folder" id="go-done" style="cursor:pointer">
      <div class="f-ic">✅</div>
      <div style="min-width:0;flex:1"><b data-sx="done_title"></b><div class="f-sub" data-sx="done_sub"></div></div>
      <div style="display:flex;gap:14px;text-align:center;flex:none">
        <div><b id="done-month" style="font-size:22px;color:var(--green)">0</b><div class="hint" style="font-size:11px" data-sx="done_month"></div></div>
        <div><b id="done-total" style="font-size:22px">0</b><div class="hint" style="font-size:11px" data-sx="done_total"></div></div>
      </div>
    </button>
    <button class="card folder hidden" id="go-posting-me">
      <div class="f-ic">📣</div>
      <div style="min-width:0"><b data-sx="posting_title"></b><div class="f-sub" data-sx="posting_sub"></div></div>
      <div class="f-arrow">›</div>
    </button>
    <button class="card folder hidden" id="go-relay-me">
      <div class="f-ic">📣</div>
      <div style="min-width:0"><b>ПЕРЕСЫЛКА · группы фото</b><div class="f-sub">вкл / выкл · задержка · шаблоны</div></div>
      <div class="f-arrow">›</div>
    </button>
    <button class="card folder hidden" id="go-catalog-me">
      <div class="f-ic">📚</div>
      <div style="min-width:0"><b>КАТАЛОГ · KATALOG</b><div class="f-sub">Silver · Bronza · фото с ценами</div></div>
      <div class="f-arrow">›</div>
    </button>
    <button class="card folder" id="go-receipts-me">
      <div class="f-ic">📦</div>
      <div style="min-width:0"><b data-sx="rc_title"></b><div class="f-sub" data-sx="rc_sub"></div></div>
      <div class="f-arrow">›</div>
    </button>
    <button class="card folder hidden" id="go-shop-me">
      <div class="f-ic">🧾</div>
      <div style="min-width:0"><b data-sx="shop_title"></b><div class="f-sub" data-sx="shop_sub"></div></div>
      <div class="f-arrow">›</div>
    </button>
    <button class="card folder" id="go-earn">
      <div class="f-ic" style="background:rgba(52,211,153,.16)">💵</div>
      <div style="min-width:0"><b data-sx="earn_title"></b><div class="f-sub" id="earn-folder-sub"></div></div>
      <div class="f-arrow">›</div>
    </button>
    <button class="card folder" id="go-inv">
      <div class="f-ic">💰</div>
      <div style="min-width:0"><b data-sx="invest">Инвестиции</b><div class="f-sub" id="inv-folder-sub"></div></div>
      <div class="f-arrow">›</div>
    </button>
    <div class="card status">
      <div>
        <div id="st-text"></div>
        <div class="hint" style="font-size:13px;margin-top:2px" id="st-sub"></div>
      </div>
      <button class="btn btn-main" id="btn-mark"></button>
    </div>
    <div class="card" style="padding:12px 14px">
      <div class="hint" style="font-size:13px" data-sx="my_week"></div>
      <div class="week" id="my-week"></div>
    </div>
    <div class="card hidden" id="pack-card"></div>
    <div class="card hidden" id="kpi-card"></div>
    <div class="card" id="pen-card"></div>

    <div class="card">
      <h3 data-sx="ranks"></h3>
      <div class="levels" id="levels"></div>
    </div>

    <div class="card hidden" id="assign-card">
      <div class="head"><h3 id="as-title"></h3></div>
      <div class="quick" id="as-users" style="margin:0 0 10px"></div>
      <div class="add-row"><input id="as-text" maxlength="500" placeholder="…">
        <button class="btn btn-main" id="as-add">＋</button></div>
    </div>
    <div class="card" id="my-tasks-card">
      <div class="head"><h3 data-sx="my_tasks"></h3></div>
      <div class="add-row" style="margin-bottom:6px"><input id="mt-title" maxlength="300" data-sxp="mt_ph">
        <button class="btn btn-main" id="mt-add">＋</button></div>
      <div class="quick" id="mt-day" style="margin:0 0 6px"><button data-day="today" class="on" data-sx="mt_today"></button>
        <button data-day="tomorrow" data-sx="mt_tomorrow"></button><button data-day="pick" data-sx="mt_pick"></button></div>
      <input type="date" id="mt-date" class="hidden" style="margin-bottom:6px">
      <div id="tasks"></div>
    </div>

    <div class="card">
      <div class="head">
        <h3><svg class="ico" style="width:22px;height:22px" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg><span data-sx="last_visits"></span></h3>
        <button class="link" id="all-btn" data-sx="all"></button>
      </div>
      <div id="visits"></div>
    </div>

    <div class="card motiv">
      <div class="cup">🏆</div>
      <div><b id="m-title"></b><span class="hint" id="m-sub"></span></div>
    </div>
  </div>

  <!-- ИНВЕСТИЦИИ (отдельная страница сотрудника) -->
  <div id="view-invest" class="hidden">
    <div class="page-title">💰 Мои инвестиции</div>
    <div class="page-sub" id="inv-page-sub"></div>
    <div class="card hidden" id="inv-access">
      <h3>🙋 Заявка на участие</h3>
      <div id="inv-access-body"></div>
      <div id="inv-access-form">
        <input id="ia-plan" inputmode="numeric" autocomplete="off" maxlength="20" placeholder="Планируемая сумма (необязательно)">
        <textarea id="ia-note" rows="3" maxlength="500" placeholder="Комментарий или вопрос руководителю (необязательно)"></textarea>
        <button class="btn btn-main" style="width:100%" id="ia-send">Подать заявку на участие</button>
      </div>
    </div>
    <div class="card" id="inv-main">
      <div id="inv-me"></div>
      <details class="inv-form" id="inv-form">
        <summary class="btn btn-main" style="display:block;text-align:center;margin-top:10px">➕ Инвестировать в товар</summary>
        <div style="margin-top:12px">
          <input id="inv-amount" inputmode="numeric" autocomplete="off" placeholder="Сумма">
          <div class="inv-calc" id="inv-calc"></div>
          <button class="btn btn-main" style="width:100%" id="inv-send">Подать заявку</button>
          <div class="hint" style="font-size:12.5px;margin-top:10px;line-height:1.45" id="inv-rules"></div>
        </div>
      </details>
    </div>
  </div>

  <!-- МОИ ПРОЕКТЫ (личное — только для руководителя) -->
  <div id="view-projects" class="hidden">
    <div class="page-title">📁 Мои проекты</div>
    <div class="page-sub">Личные проекты и задачи — видите только вы</div>
    <!-- «Мой день» показывается на главной — здесь скрыт, чтобы не дублировать -->
    <div class="card hidden" id="proj-day-card"><div class="head"><h3 id="day-title">☀️ Мой день</h3></div><div id="proj-day"></div></div>
    <div class="card">
      <div class="head"><h3>Проекты</h3><span class="hint" style="font-size:13px" id="proj-count"></span></div>
      <div class="add-row"><input id="np-title" placeholder="Название нового проекта" maxlength="100">
        <button class="btn btn-main" id="np-add">＋</button></div>
      <input id="proj-q" placeholder="🔍 Поиск проекта" style="margin:6px 0 4px"><div id="proj-list" style="margin-top:6px"></div>
    </div>
  </div>

  <!-- ЗАРАБОТОК (сотрудник видит свой) -->
  <div id="view-earn" class="hidden">
    <div class="page-title" data-sx="earn_page"></div>
    <div class="page-sub" data-sx="earn_sub"></div>
    <div class="card" id="earn-stages"></div>
    <div class="inv-tiles" id="earn-tiles"></div>
    <div class="card"><div id="earn-list"></div></div>
  </div>

  <!-- ЗАРАБОТОК СОТРУДНИКОВ (руководитель вводит вручную) -->
  <div id="view-earn-admin" class="hidden">
    <div class="page-title">💵 Foyda сотрудников</div>
    <div class="page-sub">Сколько прибыли получил каждый за всё время в компании. Пока вводится вручную — нажмите на сотрудника.</div>
    <div class="card"><div id="earn-team"></div></div>
  </div>

  <!-- КАРТОЧКА КЛИЕНТА -->
  <div id="view-ccard" class="hidden"><div id="cc-body"></div></div>

  <!-- CRM: переписки рабочих Telegram-аккаунтов -->
  <div id="view-crm" class="hidden">
    <div class="page-title">💬 Чаты · CRM</div>
    <div class="page-sub">Переписки рабочих Telegram-аккаунтов: удалённые и изменённые сообщения сохраняются.</div>
    <button class="btn btn-soft" id="crm-auto" style="width:100%;margin-bottom:10px">🤖 Автоответы</button>
    <select id="crm-acc" class="hidden" style="margin-bottom:10px"></select>
    <input id="crm-q" placeholder="🔎 Поиск: имя, @username или текст" style="margin-bottom:10px">
    <div class="quick" id="crm-only" style="margin:0 0 12px"><button data-o="" class="on">Все</button><button data-o="waiting">⏳ Ждут ответа</button>
      <button data-o="closing">⏰ Окно закрывается</button><button data-o="deleted">🗑 Удалённые</button></div>
    <div class="card" id="crm-list" style="padding:6px 14px"></div>
  </div>
  <div id="view-crmchat" class="hidden">
    <div class="crm-bar"><button class="crm-back" id="crm-back">‹</button><div id="crm-head" class="crm-head"></div>
      <button class="crm-ib" id="crm-notes" title="Заметки">📝</button><button class="crm-ib" id="crm-task" title="Задача">📌</button></div>
    <div class="crm-pin hidden" id="crm-pin"></div>
    <div id="crm-feed"></div>
    <div class="crm-foot" id="crm-foot">
      <div class="crm-sug hidden" id="crm-sug"></div>
      <div class="crm-photo hidden" id="crm-photo"><img id="crm-photo-img"><span>Фото будет отправлено с текстом как подпись</span><button id="crm-photo-x">✕</button></div>
      <div class="crm-note hidden" id="crm-note"></div>
      <div class="crm-comp" id="crm-comp">
        <button class="crm-ib" id="crm-tpl" title="Быстрые ответы">⚡</button>
        <label class="crm-ib" title="Фото">📷<input type="file" accept="image/*" id="crm-file" hidden></label>
        <button class="crm-ib" id="crm-circle" title="Кружок">⭕</button>
        <textarea id="crm-input" rows="1" placeholder="Сообщение"></textarea>
        <button class="crm-send" id="crm-send">🎤</button></div>
      <div class="crm-recbar hidden" id="crm-recbar"><span class="dot"></span><b id="crm-rect">0:00</b>
        <span class="hint" style="flex:1;font-size:13px">Запись голосового…</span>
        <button class="btn btn-soft btn-sm" id="crm-recx">✕</button><button class="crm-send" id="crm-recok">➤</button></div>
    </div>
  </div>

  <!-- КАРТОЧКА СОТРУДНИКА -->
  <div id="view-emp" class="hidden"><div id="emp-body"></div></div>

  <!-- ERP: ПРОДАЖИ -->
  <div id="view-shop" class="hidden">
    <div class="sh-head"><div><div class="sh-title" id="sh-title">Главная</div><div class="hint" style="font-size:12.5px" id="shop-sub"></div></div>
      <div class="sh-btns"><button class="sh-icon" id="sh-head-btn" style="visibility:hidden"></button><button class="sh-ava" id="sh-ava" title="Профиль"></button></div></div>
    <div id="shop-body"></div>
  </div>

  <!-- ПОСТИНГ -->
  <div id="view-appsec" class="hidden">
    <div class="page-title">📲 Разделы в приложении</div>
    <div class="page-sub">Что видно в приложении RADI Team (Android и iPhone). В Telegram-боте видно всё — редкие разделы можно оставить только там.</div>
    <div class="card"><div id="as-list"></div>
      <div style="display:flex;align-items:center;gap:10px;padding:12px 0 2px;border-top:1px solid var(--line);margin-top:6px">
        <span style="flex:1">👑 Скрывать и у руководителя<div class="hint" style="font-size:12px">выключено — вы видите в приложении всё</div></span>
        <label class="sw"><input type="checkbox" id="as-admin"><span></span></label></div>
    </div>
    <button class="btn btn-main" id="as-save" style="width:100%">💾 Сохранить</button>
  </div>


  <div id="view-msgr" class="hidden">
    <div class="page-title">📱 RADI Chat</div>
    <div class="page-sub">Telegram рабочего аккаунта на телефонах менеджеров</div>
    <div class="card"><b>Рабочие номера</b>
      <div class="hint" style="margin:6px 0 8px">Воронки компании (рабочие номера, SIM). Подключите номер один раз — менеджеры входят по логину и паролю. ✏️ — задать название воронки (напр. «Воронка 1 — Новые»): оно видно сотруднику в профиле приложения.</div>
      <div id="ms-nums"></div>
      <div id="ms-num-add" style="margin-top:8px">
        <input id="ms-num-phone" placeholder="+998 90 123 45 67" inputmode="tel" style="margin-bottom:8px">
        <button class="btn btn-soft" id="ms-num-go" style="width:100%">➕ Подключить номер</button></div>
      <div id="ms-num-step" class="hidden" style="margin-top:8px">
        <div class="hint" id="ms-num-hint" style="margin-bottom:6px"></div>
        <input id="ms-num-val" style="margin-bottom:8px">
        <button class="btn btn-main" id="ms-num-next" style="width:100%">Дальше</button></div>
      <div style="border-top:1px solid var(--line);margin-top:12px;padding-top:12px">
        <b style="font-size:14px">🔒 Код входа по номеру</b>
        <div class="hint" style="font-size:12px;margin:4px 0 8px">В приложении перед входом по номеру спросит этот код. Менеджеры входят по логину и код не видят. Пусто — вход по номеру без кода.</div>
        <div style="display:flex;gap:8px"><input id="ms-owner-code" placeholder="Придумайте код" style="flex:1">
          <button class="btn btn-soft" id="ms-owner-save" style="padding:10px 14px">Сохранить</button></div>
        <div class="hint" id="ms-owner-state" style="font-size:12px;margin-top:6px"></div>
      </div>
    </div>
    <div class="card">
      <b>Этапы воронки</b>
      <div class="hint" style="margin:6px 0 10px">У каждой воронки — свои этапы (до 10), общие для всех менеджеров. Выберите воронку и задайте её этапы. В приложении наверху у менеджера показываются этапы выбранной воронки; клиента двигают по этапам.</div>
      <select id="fs-funnel" style="margin-bottom:8px;width:100%"></select>
      <div id="fs-list"></div>
      <button class="btn btn-soft" id="fs-add" style="width:100%;margin-bottom:8px">➕ Добавить этап</button>
      <button class="btn btn-main" id="fs-save" style="width:100%">💾 Сохранить этапы воронки</button>
    </div>
    <div class="card">
      <b>Менеджер: вход по логину</b>
      <div class="hint" style="margin:6px 0 10px">Создайте менеджеру логин и пароль — он войдёт в приложение и в веб RADI Chat. Видит только свои чаты; клиенты распределяются по общим этапам сделки (см. карточку выше); менеджер переключает этапы наверху и перемещает в них клиентов.</div>
      <select id="ml-staff" style="margin-bottom:8px;width:100%"><option value="">— Выберите сотрудника —</option></select>
      <select id="ml-number" style="margin-bottom:8px;width:100%"></select>
      <input id="ml-login" placeholder="Логин (латиница, напр. manager_aziz)" autocomplete="off" autocapitalize="none" style="margin-bottom:8px">
      <input id="ml-pass" type="text" placeholder="Пароль (пусто — оставить прежний)" autocomplete="off" style="margin-bottom:10px">
      <button class="btn btn-main" id="ml-save" style="width:100%">💾 Сохранить менеджера</button>
      <div id="ml-list" style="margin-top:12px"></div>
    </div>
    <div class="card"><b>Активные сессии</b>
      <div class="hint" style="margin:6px 0 8px">Менеджеры в приложении сейчас. Внутри — их воронки (рабочий номер). «Выкинуть» завершает сессию: сотрудник выходит из аккаунта.</div>
      <div id="ms-sessions"></div></div>
    <div class="card"><b>Все телефоны</b><div class="hint" style="font-size:12px;margin:4px 0 8px">включая отключённые</div><div id="ms-devs" style="margin-top:4px"></div></div>
    <div class="card"><b>Доступы для всех (по умолчанию)</b>
      <div class="hint" style="margin:6px 0 4px">Удалять сообщения и чаты, выходить из аккаунта, менять номер и отключать бизнес-бота нельзя никогда.</div>
      <div id="ms-perms"></div>
      <div class="card row-btn" style="cursor:default;margin:8px 0 0;padding-left:0;padding-right:0;background:none;border:none">
        <span class="ri">🟢</span><span class="rt"><b>Постоянное подключение</b><span style="color:var(--hint);font-weight:500">всегда онлайн — ловит сообщения до удаления</span></span>
        <label class="sw"><input type="checkbox" id="ms-keep"><span></span></label></div>
    </div>
    <div class="card"><b>Назначение чатов</b>
      <div class="hint" style="margin:6px 0 8px">Как новый клиент закрепляется за менеджером. Телефон должен быть закреплён за сотрудником.</div>
      <select id="ms-mode" style="width:100%;margin-bottom:8px"></select>
      <div style="display:flex;align-items:center;gap:10px;padding:8px 0">
        <span style="flex:1">👀 Свободные чаты видны всем<div class="hint" style="font-size:12px">выключено — свободных видит только руководитель</div></span>
        <label class="sw"><input type="checkbox" id="ms-unass"><span></span></label></div>
      <div style="display:flex;align-items:center;gap:8px;padding:6px 0;flex-wrap:wrap">
        <span style="flex:1;min-width:150px">⏱ Нет ответа клиенту, мин<div class="hint" style="font-size:12px">0 — не следить</div></span>
        <input id="ms-tmin" type="number" min="0" max="1440" style="width:80px">
        <select id="ms-tact" style="width:100%"></select></div>
      <div class="hint" style="font-size:12px">Группы и каналы по умолчанию не видит никто — назначьте их ниже.</div>
    </div>
    <div class="card"><b>Сотрудники</b>
      <div class="hint" style="margin:6px 0 4px">Свои доступы для каждого; без своих — как «для всех» выше. «Чужие чаты» — например, стажёрам для обучения.</div>
      <div id="ms-staff-list"></div></div>
    <div class="card"><b>Чаты</b>
      <input id="ms-q" placeholder="Поиск клиента или группы" style="margin:8px 0">
      <div id="ms-chats"></div></div>
    <div class="card"><b>Белый список</b>
      <div class="hint" style="margin:6px 0 8px">Номера, @юзернеймы и ссылки компании, которые менеджерам можно отправлять клиентам. По одному в строке.</div>
      <textarea id="ms-wl" rows="5" placeholder="+998 71 200 00 00&#10;@radi_shop&#10;t.me/xuping_uz"></textarea>
    </div>
    <button class="btn btn-main" id="ms-save" style="width:100%;margin-bottom:12px">💾 Сохранить настройки, доступы и белый список</button>
    <div class="card"><b>Журнал нарушений</b><div class="hint" style="margin:4px 0 8px">Попытки удалить, отправить номер или ссылку (за 90 дней)</div><div id="ms-viol"></div></div>
  </div>

  <div id="view-posting" class="hidden">
    <div class="page-title">📣 Постинг</div>
    <div class="page-sub">Один пост — всем в боте XUPING Bonus, а также в группы и каналы</div>
    <div class="card">
      <div id="po-langs"></div>
      <div class="hint" style="font-size:12px;display:flex;justify-content:space-between;margin:-6px 0 8px">
        <span id="po-lang-hint"></span><span id="po-count"></span></div>
      <label class="btn btn-soft" style="display:block;text-align:center" id="po-photo-btn">📷 Добавить фото или видео
        <input type="file" id="po-file" accept="image/*,video/mp4" hidden></label>
      <div id="po-photo-box" class="hidden" style="position:relative;margin-top:10px">
        <img id="po-prev" style="width:100%;max-height:300px;object-fit:contain;border-radius:12px;background:var(--card2)">
        <video id="po-prev-v" controls playsinline style="display:none;width:100%;max-height:300px;border-radius:12px;background:var(--card2)"></video>
        <button class="btn btn-soft btn-sm" id="po-photo-del" style="position:absolute;top:8px;right:8px">✕ Убрать</button>
      </div>
      <details class="staff-act" style="padding:0;margin-top:12px">
        <summary><span style="font-size:14px">🔗 Кнопка-ссылка под постом</span><span class="hint">›</span></summary>
        <div style="margin-top:10px">
          <input id="po-btn-text" maxlength="60" placeholder="Текст кнопки, например: Заказать">
          <input id="po-btn-url" maxlength="500" placeholder="Ссылка: https://t.me/xupingSilver" inputmode="url">
          <button class="btn btn-soft btn-sm" style="width:100%" id="po-btn-channel">📢 Кнопка «Kanal» — личная ссылка в канал</button>
        </div>
      </details>
      <label class="chk"><input type="checkbox" id="po-mgr"><span>✍️ Кнопка «Написать менеджеру» — у каждого клиента своя
        <span class="hint" style="display:block;font-size:11.5px;margin-top:2px" id="po-mgr-hint">Только клиенты RADI ERP, у которых назначен менеджер</span></span></label>
      <div class="po-lbl">Где опубликовать <span style="font-size:11.5px">(можно несколько)</span></div>
      <div class="quick" id="po-aud" style="margin:0"></div>
      <div class="hint" style="font-size:12px;margin-top:8px">💡 Напишите в тексте <b>{name}</b> — каждый клиент увидит своё имя,
        <b>{bonus}</b> — сумму начисленного бонуса.</div>
      <div id="po-bonus-row" class="hidden" style="margin-top:12px">
        <div class="po-lbl" style="margin-top:0">🎁 Начислить бонус каждому получателю (необязательно)</div>
        <input id="po-bonus" inputmode="numeric" autocomplete="off" placeholder="Сумма бонуса, например 50 000" style="margin-bottom:0">
      </div>
      <label class="chk"><input type="checkbox" id="po-news">📰 Показать и в «Новостях» в панели клиентов</label>
      <div class="po-lbl">Когда</div>
      <div class="quick" id="po-when" style="margin:0"><button data-w="now" class="on">Сейчас</button><button data-w="later">🕒 Запланировать</button></div>
      <input type="datetime-local" id="po-at" class="hidden" style="margin-top:10px">
      <button class="btn btn-main" style="width:100%;margin-top:14px" id="po-send">📣 Опубликовать</button>
    </div>
    <div class="card"><h3>История постов</h3><div id="po-history"></div></div>
  </div>

  <!-- ОДИН ПРОЕКТ -->
  <div id="view-project" class="hidden">
    <div style="display:flex;align-items:flex-start;gap:10px">
      <div class="page-title" id="pj-title" style="flex:1;word-break:break-word"></div>
      <button class="btn btn-soft btn-sm" id="pj-rename" style="margin-top:4px">✏️</button>
    </div>
    <div class="page-sub" id="pj-sub"></div>
    <div class="card">
      <input id="nt-title" placeholder="Новая задача" maxlength="300">
      <div class="quick" id="nt-quick">
        <button data-q="">📝 Без даты</button><button data-q="0">Сегодня</button><button data-q="1">Завтра</button>
        <button data-q="pick">📅 Дата…</button>
      </div>
      <input type="date" id="nt-date" class="hidden" style="margin-top:10px">
      <button class="btn btn-main" style="width:100%;margin-top:10px" id="nt-add">Добавить задачу</button>
    </div>
    <div class="card" id="pj-tasks"></div>
    <button class="link" id="pj-delete" style="color:var(--red);display:block;margin:4px auto 0">Удалить проект</button>
  </div>

  <!-- КЛИЕНТЫ (отдельная страница руководителя: список клиентов и новости) -->
  <div id="view-clients" class="hidden">
    <div class="page-title">💎 Клиенты</div>
    <div class="page-sub">Список клиентов, статусы и новости для клиентов</div>
    <div class="card">
      <div class="head"><h3>💎 Клиенты</h3><span class="hint" style="font-size:13px" id="cl-total"></span></div>
      <div class="hint hidden" style="font-size:12.5px;margin:-2px 0 10px;display:flex;gap:8px;align-items:center" id="bz-status"></div>
      <details class="staff-act" style="padding:0;margin:0 0 10px">
        <summary><span style="font-size:14px">📥 Загрузить прежних подписчиков бота</span><span class="hint">›</span></summary>
        <div style="margin-top:10px">
          <div class="hint" style="font-size:12.5px;margin-bottom:8px">Файл .txt или .csv из прежней системы, или вставьте список:
            в каждой строке Telegram ID (можно с номером и именем). Повторы и уже известные пропускаются.</div>
          <label class="btn btn-soft" style="display:block;text-align:center;margin-bottom:8px">📎 Выбрать файл
            <input type="file" id="imp-file" accept=".txt,.csv,.xlsx,text/plain,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" hidden></label>
          <textarea id="imp-text" rows="4" placeholder="6834141071&#10;745848319, +998901234567, Aziza"></textarea>
          <button class="btn btn-main" style="width:100%" id="imp-go">Загрузить</button>
        </div>
      </details>
      <button class="btn btn-soft" style="width:100%;margin:0 0 10px" id="imp-log">📋 Журнал импортов (что загружено и отмена)</button>
      <button class="btn btn-soft" style="width:100%;margin:0 0 10px" id="exp-go">📤 Выгрузить ID клиентов бота (файл)</button>
      <input id="cl-search" placeholder="Поиск: имя или номер">
      <div id="cl-list"></div>
    </div>
    <div class="card">
      <div class="head"><h3>📰 Новости для клиентов</h3><span class="hint" style="font-size:13px" id="cl-count"></span></div>
      <div id="n-langs"></div>
      <button class="btn btn-main" style="width:100%" id="n-add">Опубликовать</button>
      <div id="n-list" style="margin-top:8px"></div>
    </div>
  </div>

  <!-- ИНВЕСТИЦИИ (отдельная страница руководителя) -->
  <div id="view-invest-admin" class="hidden">
    <div class="page-title">💰 Инвестиции сотрудников</div>
    <div class="page-sub">Заявки, итоги продаж за месяц и выплаты</div>
    <div class="card"><div id="inv-admin"></div></div>
  </div>

  <!-- ПАНЕЛЬ КЛИЕНТА -->
  <div id="view-client" class="hidden">
    <div class="profile">
      <label class="ava tier-ring" id="cl-ring">
        <span id="cl-ava" style="display:contents"></span>
        <span class="tier-badge" id="cl-badge"></span>
        <span class="ava-edit cl-edit">📷</span>
        <input type="file" id="cl-file" accept="image/*" hidden>
      </label>
      <div style="min-width:0">
        <div class="hint hidden" style="font-size:14px;margin-bottom:2px" id="cl-hello"></div>
        <div class="pname" id="cl-name"></div>
        <div class="prole" id="cl-phone"></div>
        <div class="hint hidden" style="font-size:13px;margin:-4px 0 8px" id="cl-birth"></div>
        <div class="tier-pill" id="cl-tier"></div>
        <div><div class="lang-switch" id="cl-langsw"></div></div>
      </div>
    </div>
    <div class="card hidden" id="cl-nophone" style="border-color:rgba(251,191,36,.4)" data-t="finish_reg"></div>
    <button class="silver-up hidden" id="cl-silver">
      <span class="su-shine"></span>
      <div class="su-top"><div class="su-medal">🥈</div>
        <div style="flex:1;min-width:0"><div class="su-kicker" data-t="su_kicker"></div><b class="su-title" data-t="su_title"></b></div></div>
      <div class="su-perks"><span data-t="su_p1"></span><span data-t="su_p2"></span><span data-t="su_p3"></span></div>
      <div class="su-cta" data-t="su_cta"></div></button>
    <div class="stats" style="grid-template-columns:minmax(0,1fr) minmax(0,1fr)">
      <div class="stat s1 soon-stat buy-card" id="cl-st-buy"><div class="ic">🛍</div><span data-t="total_buy"></span><b id="cl-buy">—</b><em data-t="soon"></em></div>
      <button class="stat s2 buy-card month-card hidden" id="cl-st-month"><div class="ic">📅</div><span data-t="this_month"></span><b id="cl-month">—</b>
        <i id="cl-month-cnt"></i><div class="mc-more" data-t="other_months"></div></button>
      <div class="card bm hidden" id="cl-bm" style="grid-column:1/-1;margin:0">
        <div class="bm-nav"><button id="bm-prev">‹</button><div id="bm-title"></div><button id="bm-next">›</button></div>
        <div class="bm-sum"><b id="bm-sum">—</b><span id="bm-cnt"></span></div>
        <div class="bm-list" id="bm-list"></div>
      </div>
      <div class="stat s3 soon-stat" id="cl-st-bonus" style="grid-column:1/-1"><div class="ic">🎁</div><b id="cl-bonus">—</b><div class="hint hidden" style="font-size:11.5px" id="cl-frozen"></div><span data-t="bonuses"></span><em data-t="soon"></em></div>
    </div>
    <div class="card hidden" id="cl-debt" style="border-color:rgba(248,113,113,.45);cursor:pointer">
      <div style="display:flex;align-items:center;gap:14px">
        <div class="f-ic" style="width:48px;height:48px;font-size:24px;display:flex;align-items:center;justify-content:center;flex:none;background:linear-gradient(150deg,#fca5a5,#ef4444 55%,#7f1d1d)!important">💳</div>
        <div style="flex:1"><div class="hint" style="font-size:13px" data-t="debt"></div><b id="cl-debt-sum" style="font-size:20px;color:var(--red)"></b></div>
        <div class="f-arrow" id="cl-debt-arrow" style="font-size:26px;color:var(--ea, #c4b5fd);transition:transform .2s">›</div></div>
      <div id="cl-debt-list" class="hidden" style="margin-top:12px"></div></div>
    <button class="card hidden" id="cl-channel" style="width:100%;text-align:left;display:flex;align-items:center;gap:14px">
      <div class="f-ic" style="width:48px;height:48px;font-size:24px;display:flex;align-items:center;justify-content:center;flex:none">📢</div>
      <div style="flex:1;min-width:0"><b id="cl-channel-t" style="font-size:17px"></b><div class="hint" style="font-size:13px" id="cl-channel-s"></div></div>
      <div class="f-arrow" style="font-size:26px;color:var(--ea, #c4b5fd)">›</div></button>
    <button class="card hidden" id="cl-rc-staff" style="width:100%;text-align:left;display:flex;align-items:center;gap:14px;border-color:rgba(var(--ebr, 124,92,255),.5)">
      <div class="f-ic" style="width:48px;height:48px;font-size:24px;display:flex;align-items:center;justify-content:center;flex:none">📦</div>
      <div style="flex:1;min-width:0"><b style="font-size:17px" data-sx="rc_title"></b><div class="hint" style="font-size:13px" data-sx="rc_staff_only"></div></div>
      <div class="f-arrow" style="font-size:26px;color:var(--ea, #c4b5fd)">›</div></button>
    <button class="card" id="cl-catalog" style="width:100%;text-align:left;display:flex;align-items:center;gap:14px">
      <div class="f-ic" style="width:48px;height:48px;font-size:24px;display:flex;align-items:center;justify-content:center;flex:none">📚</div>
      <div style="flex:1;min-width:0"><b style="font-size:17px">КАТАЛОГ · KATALOG</b><div class="hint" style="font-size:13px" id="cl-catalog-s"></div></div>
      <div class="f-arrow" style="font-size:26px;color:var(--ea, #c4b5fd)">›</div></button>
    <button class="card" id="cl-receipts" style="width:100%;text-align:left;display:flex;align-items:center;gap:14px">
      <div class="f-ic" style="width:48px;height:48px;font-size:24px;display:flex;align-items:center;justify-content:center;flex:none">🧾</div>
      <div style="flex:1;min-width:0"><b style="font-size:17px" data-t="rc_btn"></b><div class="hint" style="font-size:13px" id="cl-receipts-s"></div></div>
      <div class="f-arrow" style="font-size:26px;color:var(--ea, #c4b5fd)">›</div></button>
    <div class="hint hidden" style="font-size:12.5px;text-align:center;margin:-6px 0 12px" id="cl-billz-note"></div>
    <div style="text-align:center;margin:-6px 0 12px" class="hidden" id="cl-refresh-row">
      <button class="link" id="cl-refresh" style="font-size:13px"></button></div>
    <div style="display:none">
    </div>
    <!-- «Инвестиции» клиентам не показываем -->
    <div class="card"><h3 data-t="news"></h3><div id="cl-news"></div></div>
  </div>

  <!-- КАТАЛОГ: клиенты и сотрудники листают фото с ценами (Silver / Bronza) -->
  <div id="view-catalog" class="hidden">
    <div class="card">
      <h3>📚 КАТАЛОГ · KATALOG</h3>
      <div class="cat-tabs" id="cat-tabs"></div>
      <div class="cat-chips" id="cat-chips"></div>
      <div class="cat-grid" id="cat-grid"></div>
      <div class="hint" style="font-size:12px;text-align:center;margin-top:12px" id="cat-note"></div>
    </div>
  </div>
  <!-- КАТАЛОГ: карточка товара — внизу кнопка ведёт на пост в Telegram -->
  <div id="view-catalog-item" class="hidden">
    <div class="card" style="padding:0;overflow:hidden"><img id="ci-img" alt="" style="width:100%;max-height:62vh;object-fit:contain;display:block;background:rgba(127,127,127,.12)"></div>
    <div class="card"><b id="ci-price" style="font-size:24px;display:block"></b><div class="hint" id="ci-tier" style="font-size:13px;margin-top:4px"></div></div>
    <div class="card hidden" id="ci-up" style="padding:12px"><button class="cat-up" style="margin:0;width:100%"></button></div>
    <div class="card"><b id="ci-title" style="font-size:17px;line-height:1.35;display:block"></b><div class="cat-chips" id="ci-tags" style="margin:10px 0 0"></div></div>
    <div class="card hidden" id="ci-sizes-card"><div class="hint" id="ci-sizes-h" style="font-size:12.5px;margin-bottom:10px"></div><div class="cat-chips" id="ci-sizes" style="margin:0"></div></div>
    <div style="height:96px"></div>
    <div class="ci-bar"><button class="btn btn-main" id="ci-open" style="width:100%"></button><div class="hint" id="ci-hint" style="text-align:center;font-size:12px;margin-top:6px"></div></div>
  </div>
  <!-- КАТАЛОГ — руководитель: скрыть / удалить фото, настроить теги -->
  <div id="view-catalog-admin" class="hidden">
    <div class="card"><h3 id="cadm-h"></h3><div class="hint" id="cadm-hint" style="margin-bottom:8px"></div><div id="cadm-list"></div></div>
    <div class="card"><h3 id="cadm-ht"></h3><div class="hint" id="cadm-th" style="margin-bottom:10px"></div>
      <div id="cadm-tags"></div>
      <button class="btn btn-soft" id="cadm-add" style="width:100%;margin-top:6px"></button>
      <button class="btn btn-main" id="cadm-save" style="width:100%;margin-top:8px"></button></div>
  </div>

  <!-- ПЕРЕСЫЛКА ФОТО (только руководитель): группы, задержка, шаблоны -->
  <div id="view-relay" class="hidden">
    <div class="card"><h3>📣 Пересылка фото</h3>
      <div class="hint" style="margin-bottom:10px">Четыре раздела: пересылка с ценами, без записи, касса и BILLZ, каталог. Выберите раздел — внутри его настройки.</div>
      <div id="rl-list"></div>
    </div>
  </div>

  <!-- КВИТАНЦИИ О ДОСТАВКЕ (клиент — свои; сотрудник — добавить и последние) -->
  <div id="view-receipts" class="hidden">
    <div class="card hidden" id="rc-form">
      <h3 data-sx="rc_add"></h3>
      <input id="rc-q" autocomplete="off" style="width:100%">
      <div id="rc-found"></div>
      <div id="rc-picked" class="hidden" style="margin:10px 0"></div>
      <label class="btn btn-soft" style="display:block;text-align:center;margin:10px 0"><span data-sx="rc_photo"></span>
        <input type="file" id="rc-file" accept="image/*" hidden></label>
      <img id="rc-prev" class="hidden" style="width:100%;max-height:260px;object-fit:contain;border-radius:12px;margin-bottom:10px;background:var(--card2)">
      <input id="rc-note" maxlength="300" style="width:100%;margin-bottom:10px">
      <button class="btn btn-main" id="rc-send" style="width:100%" data-sx="rc_send"></button>
    </div>
    <div class="card"><h3 id="rc-h"></h3><div id="rc-list"></div></div>
  </div>

  <!-- ВСЯ ИСТОРИЯ -->
  <div id="view-history" class="hidden">
    <div class="card"><h3 data-sx="all_visits">Все посещения</h3><div id="history-all"></div></div>
  </div>

  <!-- КОМАНДА -->
  <div id="view-team" class="hidden">
    <div class="card welcome"><div class="f-ic" style="width:56px;height:56px;font-size:26px;display:flex;align-items:center;justify-content:center;flex:none">👥</div>
      <div style="flex:1;min-width:0"><b id="wl-title">Добро пожаловать!</b><div class="f-sub" id="wl-sub">Ваш личный кабинет команды RADI</div></div>
      <button class="sh-icon" id="wl-edit" title="Изменить надписи" style="width:40px;height:40px;font-size:16px;flex:none">✏️</button></div>
    <div class="dash">
      <button class="card dtile" data-dgo="projects"><div class="f-ic">📁</div><div><b id="d-proj">—</b><span>Мои проекты</span></div><i>›</i></button>
      <button class="card dtile" data-dgo="staff"><div class="f-ic">👥</div><div><b id="d-team">—</b><span>Команда</span></div><i>›</i></button>
      <button class="card dtile" data-dgo="earn-admin"><div class="f-ic">📈</div><div><b id="d-earn" style="font-size:17px">—</b><span>Foyda сотрудников</span></div><i>›</i></button>
      <button class="card dtile" data-dgo="clients"><div class="f-ic">💎</div><div><b id="d-cl">—</b><span>Клиенты</span></div><i>›</i></button>
      <button class="card dtile" id="d-shop-tile"><div class="f-ic">🧾</div><div><b style="font-size:16px">Продажи</b><span>ERP · касса</span></div><i>›</i></button>
      <button class="card dtile" data-dgo="posting"><div class="f-ic">📣</div><div><b style="font-size:16px">Постинг</b><span id="d-post">посты</span></div><i>›</i></button>
      <button class="card dtile hidden" id="go-relay-team" data-dgo="relay"><div class="f-ic">📣</div><div><b style="font-size:16px">Пересылка фото</b><span>группы · задержка · шаблоны</span></div><i>›</i></button>
      <button class="card dtile" data-dgo="receipts" style="grid-column:1/-1"><div class="f-ic">📦</div><div><b style="font-size:16px">Квитанции о доставке</b><span>фото квитанции → клиенту в XUPING Bonus</span></div><i>›</i></button>
      <button class="card dtile" data-dgo="crm" style="grid-column:1/-1"><div class="f-ic">💬</div><div><b style="font-size:16px">Чаты · CRM</b><span id="d-crm">переписки рабочих аккаунтов</span></div><i>›</i></button>
      <button class="card dtile" data-dgo="msgr" style="grid-column:1/-1"><div class="f-ic">📱</div><div><b style="font-size:16px">RADI Chat — настройки</b><span>телефоны, доступы, белый список</span></div><i>›</i></button>
      <button class="card dtile" id="go-appsec" style="grid-column:1/-1"><div class="f-ic">📲</div><div><b style="font-size:16px">Разделы в приложении</b><span>что видно сотрудникам в RADI Team</span></div><i>›</i></button>
    </div>
    <div class="card bday hidden" id="bday">
      <div class="bd-top"><div class="f-ic">🕘</div><div style="flex:1;min-width:0"><span id="bd-lbl">Мой рабочий день</span>
        <b id="bd-state">—</b></div><button class="btn btn-main" id="bd-btn">Пришёл</button></div>
      <div class="bd-goal"><i id="bd-bar"></i></div><div class="bd-goal-t" id="bd-goal-t"></div>
      <div class="bd-stats"><div><b id="bd-week">0</b><span>неделя</span></div><div><b id="bd-month">0</b><span>месяц</span></div>
        <div><b id="bd-avg">0</b><span>в среднем</span></div></div>
      <details class="bd-hist"><summary>История смен</summary><div id="bd-list"></div></details>
    </div>
    <div class="card dayc" style="cursor:default">
      <div class="top"><div class="f-ic">📅</div><div><span>Мои задачи на сегодня</span><b id="d-date"></b></div>
        <button class="day-pill" data-dgo="projects">📁 Все проекты ›</button></div>
      <div id="d-tasks" style="margin-top:10px"></div>
      <div class="add-row" id="d-add-row" style="margin-top:10px"><input id="d-add" placeholder="Быстрая задача на сегодня…" maxlength="300" style="margin:0">
        <button class="btn btn-main" id="d-add-btn">＋</button></div>
      <select id="d-add-proj" style="margin:8px 0 0"></select>
    </div>
    <div class="hidden" id="old-sections">
    <button class="card folder" id="go-shop">
      <div class="f-ic">🧾</div>
      <div style="min-width:0"><b>Продажи (ERP)</b><div class="f-sub">Новая продажа, баллы, бонусы, настройки</div></div>
      <div class="f-arrow">›</div>
    </button>
    <button class="card folder" id="go-projects">
      <div class="f-ic" style="background:rgba(251,191,36,.16)">📁</div>
      <div style="min-width:0"><b>Мои проекты<span id="proj-badge"></span></b><div class="f-sub" id="proj-folder-sub"></div></div>
      <div class="f-arrow">›</div>
    </button>
    <button class="card folder" id="go-staff">
      <div class="f-ic" style="background:rgba(var(--ebr, 124,92,255),.2)">👥</div>
      <div style="min-width:0"><b>Команда<span id="staff-badge"></span></b><div class="f-sub" id="staff-folder-sub"></div></div>
      <div class="f-arrow">›</div>
    </button>
    <button class="card folder" id="go-earn-admin">
      <div class="f-ic" style="background:rgba(52,211,153,.16)">💵</div>
      <div style="min-width:0"><b>Foyda сотрудников</b><div class="f-sub" id="earn-admin-sub"></div></div>
      <div class="f-arrow">›</div>
    </button>
    <button class="card folder" id="go-posting">
      <div class="f-ic" style="background:rgba(52,211,153,.16)">📣</div>
      <div style="min-width:0"><b>Постинг</b><div class="f-sub" id="posting-folder-sub"></div></div>
      <div class="f-arrow">›</div>
    </button>
    <button class="card folder" id="go-clients">
      <div class="f-ic" style="background:rgba(91,140,255,.18)">💎</div>
      <div style="min-width:0"><b>Клиенты</b><div class="f-sub" id="clients-folder-sub"></div></div>
      <div class="f-arrow">›</div>
    </button>
    <button class="card folder hidden" id="go-inv-own">
      <div class="f-ic">💼</div>
      <div style="min-width:0"><b>Мои инвестиции</b><div class="f-sub" id="inv-folder-sub-own"></div></div>
      <div class="f-arrow">›</div>
    </button>
    <button class="card folder" id="go-inv-admin">
      <div class="f-ic">💰</div>
      <div style="min-width:0"><b>Инвестиции сотрудников<span id="inv-admin-badge"></span></b>
        <div class="f-sub" id="inv-admin-folder-sub"></div></div>
      <div class="f-arrow">›</div>
    </button>
  </div></div>

  <!-- КОМАНДА: сотрудники, задачи и штрафы (отдельная страница руководителя) -->
  <div id="view-staff" class="hidden">
    <div class="page-title">👥 Команда</div>
    <div class="page-sub" id="staff-page-sub"></div>
    <div class="staff-actions">
      <button class="card" id="go-followup" style="width:100%;text-align:left;font-size:14.5px">📞 Обратная связь после покупки
        <div class="hint" style="font-size:12.5px;margin-top:2px" id="fu-sub">На следующий день — задача продавцу связаться с клиентом</div></button>
      <button class="card" id="go-sellers" style="width:100%;text-align:left;font-size:14.5px">🔗 Продавцы BILLZ ↔ сотрудники
        <div class="hint" style="font-size:12.5px;margin-top:2px">Махира в BILLZ = Moxira в команде — для отчётов и задач по клиентам</div></button>
      <button class="card" id="cancel-late" style="width:100%;text-align:left;font-size:14.5px">🚫 Отменить сегодняшние штрафы за опоздание
        <div class="hint" style="font-size:12.5px;margin-top:2px">Если бот не работал — отменит выписанные и не даст выписать новые до конца дня</div></button>
      <details class="card staff-act">
        <summary><b>📌 Новая задача</b><span class="hint">›</span></summary>
        <div style="margin-top:12px">
          <div class="hint" style="font-size:13px;margin-bottom:6px">Кому (можно несколько):</div>
          <div class="quick" id="t-users" style="margin:0 0 10px"></div>
          <input id="t-title" placeholder="Что нужно сделать?" maxlength="500">
          <div class="quick" id="t-repeat" style="margin:0 0 10px">
            <button data-rep="once" class="on">Один раз</button><button data-rep="daily">🔁 Каждый день</button>
            <button data-rep="weekly">🔁 Каждую неделю</button></div>
          <select id="t-wd" class="hidden">
            <option value="0">по понедельникам</option><option value="1">по вторникам</option><option value="2">по средам</option>
            <option value="3">по четвергам</option><option value="4">по пятницам</option><option value="5">по субботам</option>
            <option value="6">по воскресеньям</option></select>
          <div class="hint hidden" style="font-size:12.5px;margin:-4px 0 10px" id="t-rep-hint"></div>
          <button class="btn btn-main" style="width:100%" id="t-add">Поставить задачу</button>
        </div>
      </details>
      <details class="card staff-act">
        <summary><b>🔴 Выписать штраф</b><span class="hint">›</span></summary>
        <div style="margin-top:12px">
          <select id="f-user"></select>
          <input id="f-amount" placeholder="Сумма, например 50 000 сум (можно пусто)" maxlength="50">
          <input id="f-reason" placeholder="Причина" maxlength="300">
          <button class="btn btn-danger" style="width:100%" id="f-add">Выписать штраф</button>
        </div>
      </details>
    </div>
    <div id="team"></div>
  </div>
</div>
<div class="app-only app-out" style="text-align:center;padding:4px 0 130px"><button class="link" style="color:var(--hint);font-size:13px" onclick="appLogout()">🚪 Ilovadan chiqish / Выйти из приложения</button></div>
<nav class="tabbar hidden" id="tabbar">
  <button data-tab="team"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 3 2.5 11h2.7v9h5.3v-6h3v6h5.3v-9h2.7z"/></svg>Главная</button>
  <button data-tab="projects"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M3 6.5A1.5 1.5 0 0 1 4.5 5h5l2 2h8A1.5 1.5 0 0 1 21 8.5v10a1.5 1.5 0 0 1-1.5 1.5h-15A1.5 1.5 0 0 1 3 18.5z"/></svg>Проекты</button>
  <button data-tab="staff"><svg viewBox="0 0 24 24" fill="currentColor"><circle cx="9" cy="8" r="3.5"/><circle cx="17" cy="9" r="2.8"/><path d="M2.5 19c0-3.6 2.9-6 6.5-6s6.5 2.4 6.5 6zM15.5 19c0-1.9-.6-3.6-1.7-4.8 3.6-.6 7.7 1.2 7.7 4.8z"/></svg>Команда</button>
  <button data-tab="clients"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M7 3h10l4 6-9 12L3 9zm-1.2 6h12.4L15.7 5H8.3z"/></svg>Клиенты</button>
</nav>
<nav class="tabbar hidden" id="shop-nav" style="grid-template-columns:repeat(4,1fr)">
  <button data-snav="home"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 3 2.5 11h2.7v9h5.3v-6h3v6h5.3v-9h2.7z"/></svg>Главная</button>
  <button data-snav="catalog"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M2 4h2.6l2.3 10.2a1.6 1.6 0 0 0 1.6 1.3h8.8a1.6 1.6 0 0 0 1.6-1.2L21 7H6.2" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><circle cx="9" cy="19.5" r="1.7"/><circle cx="17" cy="19.5" r="1.7"/></svg>Каталог</button>
  <button data-snav="sell"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 7V5a1 1 0 0 1 1-1h2M17 4h2a1 1 0 0 1 1 1v2M20 17v2a1 1 0 0 1-1 1h-2M7 20H5a1 1 0 0 1-1-1v-2"/><rect x="6" y="9" width="12" height="7" rx="2" fill="currentColor" stroke="none"/></svg>Продажа</button>
  <button data-snav="list"><svg viewBox="0 0 24 24" fill="currentColor"><rect x="4" y="3" width="16" height="18" rx="3"/><path d="M8 9h8M8 13h8M8 17h5" stroke="#15112a" stroke-width="2"/></svg>Транзакции</button>
  <button data-snav="menu"><svg viewBox="0 0 24 24" fill="currentColor"><rect x="3" y="3" width="8" height="8" rx="2.5"/><rect x="13" y="3" width="8" height="8" rx="2.5" opacity=".55"/><rect x="3" y="13" width="8" height="8" rx="2.5"/><rect x="13" y="13" width="8" height="8" rx="2.5"/></svg>Меню</button>
</nav>
<div class="sheet-bg hidden" id="sheet-bg">
  <div class="sheet">
    <h3 id="sheet-title">График</h3>
    <div class="hint" style="font-size:13px;margin:-8px 0 12px">Выберите график на каждый день недели</div>
    <div class="row-day"><b style="font-size:13px">Все</b><select id="sheet-all"><option value="">Заполнить все дни…</option></select></div>
    <div id="sheet-days"></div>
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:14px">
      <button class="btn btn-soft" id="sheet-cancel">Отмена</button>
      <button class="btn btn-main" id="sheet-save">Сохранить</button>
    </div>
  </div>
</div>
<div class="sheet-bg hidden" id="inv-sheet-bg"><div class="sheet" id="inv-sheet"></div></div>
<div class="toast" id="toast"></div>

<script>
/* ---------- мобильное приложение RADI Team (Android / iPhone) ----------
   В приложении библиотека Telegram не работает (и её свойства нельзя подменить) — используем свою замену. */
const APP = new URLSearchParams(location.search).get("app") || (window.RadiApp ? "android" : "");
const realTg = window.Telegram && window.Telegram.WebApp;
const IS_APP = !!APP && !(realTg && realTg.initData);
const ERP_APP = IS_APP && APP === "erp";  // приложение RADI ERP — только раздел «Продажи» (ERP)
// ?app=team — кабинет RADI Team, открытый из приложения RADI ERP (свой вход, выданный по входу в ERP)
const TOK_KEY = APP === "team" ? "radi_team_token" : "radi_app_token";
const appToken = { get: () => { try { return localStorage.getItem(TOK_KEY) || ""; } catch (e) { return ""; } },
  set: v => { try { v ? localStorage.setItem(TOK_KEY, v) : localStorage.removeItem(TOK_KEY); } catch (e) {} } };
const appBackState = {on: false, cb: null};
const vib = ms => { try { navigator.vibrate && navigator.vibrate(ms); } catch (e) {} };
/* Windows-приложение (Electron): системные окна confirm / alert «отключают» клавиатуру от полей ввода
   (известная ошибка Electron на Windows) — там вопросы показываем окном внутри страницы. */
const IS_ELECTRON = /Electron/i.test(navigator.userAgent || "");
function pageAsk(text, cb, alertOnly) {
  const old = document.getElementById("pa-bg"); if (old) old.remove();
  const bg = document.createElement("div"); bg.id = "pa-bg";
  bg.style.cssText = "position:fixed;inset:0;z-index:99999;background:rgba(0,0,0,.45);display:flex;align-items:center;justify-content:center;padding:20px";
  bg.innerHTML = `<div style="background:var(--card-bg, var(--bg, #fff));color:var(--text, #111);border-radius:20px;border:1px solid rgba(127,127,127,.28);max-width:420px;width:100%;padding:22px 22px 16px;box-shadow:0 20px 60px rgba(0,0,0,.35)">
    <div style="font-size:16px;line-height:1.45;white-space:pre-wrap;margin-bottom:18px">${esc(String(text == null ? "" : text))}</div>
    <div style="display:flex;gap:10px;justify-content:flex-end">${alertOnly ? "" : `<button id="pa-no" class="btn btn-soft" style="min-width:110px">Отмена</button>`}
    <button id="pa-ok" class="btn btn-main" style="min-width:110px">OK</button></div></div>`;
  document.body.appendChild(bg);
  const prev = document.activeElement;
  const done = v => { document.removeEventListener("keydown", key, true); bg.remove();
    try { prev && prev.focus && prev.focus(); } catch (e) {} cb && cb(v); };
  const key = e => { if (e.key === "Enter") { e.preventDefault(); e.stopImmediatePropagation(); done(true); }
    else if (e.key === "Escape") { e.preventDefault(); e.stopImmediatePropagation(); done(alertOnly ? true : false); }
    else e.stopImmediatePropagation(); };
  document.addEventListener("keydown", key, true);
  bg.querySelector("#pa-ok").onclick = () => done(true);
  if (!alertOnly) bg.querySelector("#pa-no").onclick = () => done(false);
  bg.onclick = e => { if (e.target === bg && !alertOnly) done(false); };
  setTimeout(() => bg.querySelector("#pa-ok").focus(), 30);
}
if (IS_ELECTRON) {  // поле не принимает клавиатуру — щелчок по нему просит программу заново отдать окну фокус
  document.addEventListener("mousedown", e => { if (e.target.closest && e.target.closest("input, textarea, [contenteditable]") && window.RadiApp && window.RadiApp.refocus)
    try { window.RadiApp.refocus(); } catch (z) {} }, true);
}
const tg = IS_APP ? {
  initData: "", ready() {}, expand() {}, close() {}, setHeaderColor() {}, setBackgroundColor() {},
  showConfirm: (t, cb) => IS_ELECTRON ? pageAsk(t, cb) : cb(window.confirm(t)),
  showAlert: (t, cb) => IS_ELECTRON ? pageAsk(t, () => cb && cb(), true) : (window.alert(t), cb && cb()),
  HapticFeedback: {notificationOccurred: () => vib(30), selectionChanged: () => vib(8), impactOccurred: () => vib(15)},
  BackButton: {show() { appBackState.on = true; }, hide() { appBackState.on = false; }, onClick(cb) { appBackState.cb = cb; }},
} : realTg;
/* «Назад» — одно действие для кнопки Telegram, кнопки Android и свайпа от левого края.
   true — обработали (закрыли окно / шаг назад / вышли из раздела), false — назад некуда. */
function radiBack() {
  try {
    if (!document.getElementById("rec").classList.contains("hidden")) { recClose(); return true; }
    const bg = document.getElementById("inv-sheet-bg");
    if (bg && !bg.classList.contains("hidden")) { invSheetClose(); return true; }
    const sb = document.getElementById("sheet-bg");
    if (sb && !sb.classList.contains("hidden")) { sb.classList.add("hidden"); return true; }
    const dk = document.querySelector(".dk-modal, .dk-drawer");
    if (dk) { dk.remove(); return true; }
    if (view === "shop") {
      if (shopTab === "catalog" && catEdit) { catEdit = null; renderShop(); return true; }
      if (shopTab === "sell" && cart.step !== "amount" && !(cart.step === "details" && sellDeskOn())) { cart.step = cart.step === "details" ? "amount" : "details"; shopSell(); return true; }
      if (shopTab === "menu" && shopSub) { menuBack(); return true; }
      if (shopTab === "list" && shopOpenTx && !isDesk()) { shopOpenTx = null; shopDir = "pop"; renderShop(); return true; }
      if (shopTab !== "home" && data && (data.is_admin || ERP_APP)) { shopTab = "home"; shopSub = null; loadShop(); return true; }
      if (ERP_APP) return false;  // RADI ERP: с главной — свернуть приложение
    }
    if (view in SUBPAGES) { show(SUBPAGES[view] || "me"); return true; }
  } catch (e) {}
  return false;
}

/* Можно ли сделать шаг «назад» внутри кабинета (то же, что radiBack, но ничего не меняет). */
function radiCanBack() {
  try {
    if (!document.getElementById("rec").classList.contains("hidden")) return true;
    const bg = document.getElementById("inv-sheet-bg"), sb = document.getElementById("sheet-bg");
    if ((bg && !bg.classList.contains("hidden")) || (sb && !sb.classList.contains("hidden"))) return true;
    if (document.querySelector(".dk-modal, .dk-drawer")) return true;
    if (view === "shop") {
      if (shopTab === "catalog" && catEdit) return true;
      if (shopTab === "sell" && cart.step !== "amount" && !(cart.step === "details" && sellDeskOn())) return true;
      if (shopTab === "menu" && shopSub) return true;
      if (shopTab !== "home" && data && (data.is_admin || ERP_APP)) return true;
      if (ERP_APP) return false;
    }
    return view in SUBPAGES;
  } catch (e) { return false; }
}
/* Кнопка «Назад» браузера (мышь, Android, Alt+←): шаг назад внутри кабинета, а не уход с сайта.
   Пока есть куда вернуться — держим одну «запасную» запись в истории; «Назад» её снимает → radiBack() → ставим снова.
   На самом первом экране записи нет — «Назад» уходит с сайта как обычно. В Telegram и в приложении не нужно. */
const backTrap = (function () {
  const on = IS_APP && !!(window.history && history.pushState);
  let armed = false;
  function sync() {
    if (!on || armed || !radiCanBack()) return;
    try { history.pushState({radiBack: 1}, ""); armed = true; } catch (e) {}
  }
  if (on) {
    window.addEventListener("popstate", () => { armed = false; if (radiBack()) setTimeout(sync, 0); else history.back(); });
    ["click", "keyup", "change"].forEach(ev => document.addEventListener(ev, () => setTimeout(sync, 60), true));
  }
  return {sync};
})();

/* Свайп от левого края вправо = «назад» (как в мини-приложении BotFather) */
(function edgeSwipeBack() {
  const EDGE = 28, NEED = 70;
  let sx = 0, sy = 0, active = false, dx = 0;
  const arrow = document.createElement("div");
  arrow.id = "swipe-back";
  arrow.textContent = "‹";
  if (document.body) document.body.appendChild(arrow);
  else document.addEventListener("DOMContentLoaded", () => document.body.appendChild(arrow));
  const paint = () => {
    const p = Math.min(1, dx / NEED);
    arrow.style.opacity = String(p);
    arrow.style.transform = `translate(${Math.min(dx, NEED) * 0.6 - 40}px, -50%) scale(${0.7 + 0.3 * p})`;
    arrow.classList.toggle("ready", p >= 1);
  };
  document.addEventListener("touchstart", e => {
    const t = e.touches[0];
    active = e.touches.length === 1 && t.clientX <= EDGE;
    if (!active) return;
    sx = t.clientX; sy = t.clientY; dx = 0;
    arrow.style.top = t.clientY + "px";
  }, {passive: true});
  document.addEventListener("touchmove", e => {
    if (!active) return;
    const t = e.touches[0];
    dx = t.clientX - sx;
    if (Math.abs(t.clientY - sy) > Math.max(40, dx)) { active = false; dx = 0; }  // это вертикальная прокрутка
    paint();
  }, {passive: true});
  const end = () => {
    if (active && dx >= NEED && radiBack()) {
      if (tg.HapticFeedback) tg.HapticFeedback.impactOccurred("light");
    }
    active = false; dx = 0; paint();
  };
  document.addEventListener("touchend", end, {passive: true});
  document.addEventListener("touchcancel", end, {passive: true});
})();

/* Старое Android-приложение (до 1.2): камера в кабинете не работает, «Открыть камеру» открывает галерею —
   просим обновить. */
const APP_MIN_VERSION = "1.2";
function appOutdated() {
  try {
    const m = navigator.userAgent.match(/RadiTeamApp\/([\d.]+)/);  // версия приложения — в User-Agent (с 1.0)
    const v = m ? m[1] : "";
    if (!v) return false;
    const a = v.split(".").map(Number), b = APP_MIN_VERSION.split(".").map(Number);
    for (let i = 0; i < 3; i++) { if ((a[i] || 0) !== (b[i] || 0)) return (a[i] || 0) < (b[i] || 0); }
  } catch (e) {}
  return false;
}
function appUpdatePrompt() {
  const url = location.origin + "/app/radi-team.apk";
  tg.showConfirm("Обновите приложение RADI Team — в старой версии не работает камера.\nIlovani yangilang — eski versiyada kamera ishlamaydi.\n\nСкачать новую версию?",
    ok => { if (ok) { try { window.RadiApp.openExternal(url); } catch (e) { location.href = url; } } });
}

/* выделили текст мышкой (чтобы скопировать) — это не нажатие: строка не открывается / не закрывается */
let selDown = null;
document.addEventListener("mousedown", e => { selDown = [e.clientX, e.clientY]; }, true);
document.addEventListener("click", e => {
  const moved = selDown && Math.hypot(e.clientX - selDown[0], e.clientY - selDown[1]) > 4;
  const sel = window.getSelection && String(window.getSelection() || "");
  if ((moved || e.detail > 1) && sel && sel.trim() && !e.target.closest("button, a, input, select, textarea, label")) { e.stopPropagation(); e.preventDefault(); }
}, true);
if (IS_APP) {
  document.documentElement.classList.add("app");
  window.appBack = () => radiBack() || (APP === "team" ? (xfGo("/?app=erp", true), true) : false);  // RADI Team из ERP: «назад» — в кассу
  if (appOutdated()) setTimeout(appUpdatePrompt, 1500);  // кнопка «Назад» Android: true — обработали, false — свернуть приложение
  const erpCopy = () => ERP_APP || document.body.classList.contains("erp-ui");  // в RADI ERP копировать можно
  document.addEventListener("contextmenu", e => { if (!erpCopy() && !/INPUT|TEXTAREA/.test(e.target.tagName)) e.preventDefault(); });
  document.addEventListener("copy", e => { if (!erpCopy() && !/INPUT|TEXTAREA/.test((e.target || {}).tagName || "")) e.preventDefault(); });
}
tg.ready(); tg.expand();
try { tg.setHeaderColor("#0d0e1c"); tg.setBackgroundColor("#0d0e1c"); } catch (e) {}

let data = null, view = "me";
const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const num = n => Number(n).toLocaleString("ru-RU", {maximumFractionDigits: 1});
const plural = (n, a, b, c) => { n = Math.abs(n) % 100; const d = n % 10;
  return n > 10 && n < 20 ? c : d > 1 && d < 5 ? b : d === 1 ? a : c; };

/* ---------- звания (бейджи) ---------- */
function starPts(cx, cy, R) {
  const pts = [];
  for (let i = 0; i < 10; i++) {
    const r = i % 2 ? R * 0.45 : R, a = Math.PI / 2 * -1 + i * Math.PI / 5;
    pts.push((cx + r * Math.cos(a)).toFixed(1) + "," + (cy + r * Math.sin(a)).toFixed(1));
  }
  return pts.join(" ");
}
const grad = (id, c1, c2) => `<defs><linearGradient id="${id}" x1="0" y1="0" x2="1" y2="1">
  <stop offset="0" stop-color="${c1}"/><stop offset="1" stop-color="${c2}"/></linearGradient></defs>`;
const SHIELD = "M32 4 L56 12 V31 C56 46 45 56 32 61 C19 56 8 46 8 31 V12 Z";
const BOARD = '<rect x="15" y="3" width="34" height="58" rx="9"';
function chevrons(n) {
  return Array.from({length: n}, (_, i) => `<polyline points="18,${44 - i * 9} 32,${34 - i * 9} 46,${44 - i * 9}"
    fill="none" stroke="#fff" stroke-width="5" stroke-linecap="round" stroke-linejoin="round" opacity=".92"/>`).join("");
}
const RANK_ICONS = [
  // 0 Солдат: щит, одна лычка
  () => `<svg viewBox="0 0 64 64">${grad("r0", "#c9a66b", "#6b5330")}
    <path d="${SHIELD}" fill="url(#r0)" stroke="#e9d3a4" stroke-width="2"/>${chevrons(1)}</svg>`,
  // 1 Сержант: щит, три лычки
  () => `<svg viewBox="0 0 64 64">${grad("r1", "#dfe4ee", "#6f7a8c")}
    <path d="${SHIELD}" fill="url(#r1)" stroke="#f4f6fb" stroke-width="2"/>${chevrons(3)}</svg>`,
  // 2 Лейтенант: погон, две звезды
  () => `<svg viewBox="0 0 64 64">${grad("r2", "#3a4a7a", "#1c2547")}
    ${BOARD} fill="url(#r2)" stroke="#8fa2d8" stroke-width="2"/>
    <line x1="32" y1="6" x2="32" y2="58" stroke="#ffd35c" stroke-width="2.5"/>
    <polygon points="${starPts(23, 40, 7)}" fill="#ffd35c"/><polygon points="${starPts(41, 40, 7)}" fill="#ffd35c"/></svg>`,
  // 3 Полковник: погон с двумя просветами, три звезды
  () => `<svg viewBox="0 0 64 64">${grad("r3", "#4b2f86", "#241447")}
    ${BOARD} fill="url(#r3)" stroke="#b49cff" stroke-width="2"/>
    <line x1="26" y1="6" x2="26" y2="58" stroke="#ffd35c" stroke-width="2.5"/>
    <line x1="38" y1="6" x2="38" y2="58" stroke="#ffd35c" stroke-width="2.5"/>
    <polygon points="${starPts(32, 18, 7)}" fill="#ffe08a"/><polygon points="${starPts(22, 36, 7)}" fill="#ffe08a"/>
    <polygon points="${starPts(42, 36, 7)}" fill="#ffe08a"/></svg>`,
  // 4 Генерал: золотой погон с большой звездой
  () => `<svg viewBox="0 0 64 64">${grad("r4", "#ffe58a", "#c98a12")}
    ${BOARD} fill="url(#r4)" stroke="#fff3c4" stroke-width="2"/>
    <path d="M18 12 L24 18 L30 12 L36 18 L42 12 L46 16" fill="none" stroke="#a8700c" stroke-width="2" opacity=".6"/>
    <polygon points="${starPts(32, 38, 14)}" fill="#fff6d6" stroke="#a8700c" stroke-width="1.5"/></svg>`,
];
const DEFAULT_RANKS = ["Солдат", "Сержант", "Лейтенант", "Полковник", "Генерал"];
function levels(goal) {
  const names = (data && data.ranks) || DEFAULT_RANKS;
  const q = goal / 4;
  const bounds = [[0, q - 1], [q, 2 * q - 1], [2 * q, 3 * q - 1], [3 * q, goal - 1], [goal, null]];
  return bounds.map(([from, to], i) => ({name: names[i] || DEFAULT_RANKS[i], from, to, icon: RANK_ICONS[i]}));
}
const levelOf = (h, goal) => { const L = levels(goal); let i = 0; L.forEach((l, k) => { if (h >= l.from) i = k; }); return [L[i], i, L]; };

/* ---------- иконки и аватар ---------- */
const icCal = `<svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="5" width="18" height="16" rx="3"/><path d="M8 3v4M16 3v4M3 10h18"/></svg>`;
const icClock = `<svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>`;
function avatar(uid, name, v) {
  const init = esc((name || "?").trim().split(/\s+/).map(w => w[0]).slice(0, 2).join("").toUpperCase());
  if (!v) return `<div>${init}</div>`;
  return `<img src="/avatar/${uid}.jpg?v=${v}" onerror="this.outerHTML='<div>${init}</div>'">`;
}

/* Сжать фото в квадрат 512×512 JPEG прямо на телефоне */
function squareJpeg(file) {
  return new Promise((ok, fail) => {
    const img = new Image();
    img.onload = () => {
      const s = Math.min(img.width, img.height), size = Math.min(512, s);
      const c = document.createElement("canvas"); c.width = c.height = size;
      c.getContext("2d").drawImage(img, (img.width - s) / 2, (img.height - s) / 2, s, s, 0, 0, size, size);
      URL.revokeObjectURL(img.src);
      ok(c.toDataURL("image/jpeg", 0.85));
    };
    img.onerror = () => fail(new Error("Не удалось открыть фото"));
    img.src = URL.createObjectURL(file);
  });
}

/* ---------- запросы ---------- */
function toast(t) { const el = $("toast"); el.textContent = t; el.style.display = "block";
  clearTimeout(el._h); el._h = setTimeout(() => el.style.display = "none", 3000); }

async function apiNet(path, body = {}, co = 0) {
  co = co || (() => { try { return shopCo; } catch (e) { return 0; } })();
  const r = await fetch(path, {method: "POST", headers: Object.assign({"Content-Type": "application/json"}, co ? {"X-Co": String(co)} : {}),
    body: JSON.stringify(Object.assign({initData: tg.initData}, IS_APP ? {appToken: appToken.get()} : {}, body))});
  const j = await r.json();
  if (!r.ok) throw new Error(j.error || "Ошибка");
  return j;
}
/* ===== R-Kassa офлайн (docs/ERP.md, «R-Kassa офлайн»): копия базы на устройстве, работа без интернета =====
   Пока есть интернет — ответы сервера и «пакет базы» (товары, клиенты, долги) сохраняются в IndexedDB.
   Нет интернета (или включён «Офлайн» вручную) — экраны берут данные отсюда; действия, которым нужен сервер, — с объяснением. */
const RK_NO_NET = "Нет интернета — это действие доступно только онлайн.";
const RK = {off: false, forced: (() => { try { return localStorage.getItem("rk_off") === "1"; } catch (e) { return false; } })(), pack: null, ping: null, loading: false};
const rkIdb = (() => { let p = null;
  const open = () => p || (p = new Promise((ok, no) => { const r = indexedDB.open("rkassa", 1);
    r.onupgradeneeded = () => r.result.createObjectStore("kv"); r.onsuccess = () => ok(r.result); r.onerror = () => { p = null; no(r.error); }; }));
  const tx = (mode, f) => open().then(db => new Promise((ok, no) => { const t = db.transaction("kv", mode), q = f(t.objectStore("kv"));
    t.oncomplete = () => ok(q ? q.result : undefined); t.onerror = () => no(t.error); }));
  return {get: k => tx("readonly", st => st.get(k)).catch(() => null), put: (k, v) => tx("readwrite", st => st.put(v, k)).catch(() => null)}; })();
const rkCo = () => { try { return shopCo || 0; } catch (e) { return +(localStorage.getItem("radi_erp_co") || 0); } };
const rkKey = (path, body) => { const b = {}; Object.keys(body || {}).sort().forEach(k => { if (k !== "initData" && k !== "appToken") b[k] = body[k]; });
  return "r:" + rkCo() + ":" + path + ":" + JSON.stringify(b); };
function rkReadable(path, body) {
  const a = (body || {}).action;
  if (["/api/me", "/api/shop/state", "/api/shop/client"].includes(path)) return true;
  if (path === "/api/shop/catalog") return !a || a === "full";
  if (path === "/api/shop/clients") return ["list", "get", "debts", "debt_stats", "debt_card", "repayments", "report", "frozen"].includes(a);
  return false;
}
const rkNetErr = e => e instanceof TypeError || e instanceof SyntaxError;
async function api(path, body = {}) {
  if (!ERP_APP || path === "/api/shop/offline_pack") return apiNet(path, body);
  const read = rkReadable(path, body), key = read ? rkKey(path, body) : "";
  const sale = path === "/api/shop/sale";
  if (RK.off && !RK.forced && Date.now() - (RK.probed || 0) > 8000) await rkProbe();  // «офлайн» мог быть случайным — сначала быстро проверить связь
  if (RK.forced || RK.off) { if (read) return rkLocal(path, body, key); if (sale) return rkSaleOffline(body); throw new Error(RK_NO_NET); }
  try { const j = await apiNet(path, body); if (read) rkIdb.put(key, j); return j; }
  catch (e) {
    if (!rkNetErr(e)) throw e;
    rkSetOff(true);
    if (read) return rkLocal(path, body, key);
    if (sale) return rkSaleOffline(body);  // ответа нет — продажа сохраняется на устройстве (повтор на сервере не задвоит: offline_id)
    throw new Error(RK_NO_NET);
  }
}
async function rkPackGet() {
  if (RK.pack && RK.pack.company === rkCo()) return RK.pack;
  const p = await rkIdb.get("pack:" + rkCo()); if (p) RK.pack = p; return p;
}
async function rkPackRefresh(manual) {
  if (!ERP_APP || RK.loading || RK.forced || RK.off || typeof shopS === "undefined" || !shopS) return;
  RK.loading = true; rkBadge();
  try { const p = await apiNet("/api/shop/offline_pack", {}); p.saved = Date.now(); await rkIdb.put("pack:" + (p.company || rkCo()), p); RK.pack = p;
    if (manual) toast(`✅ База сохранена на устройстве: ${sm(p.products.length)} товаров, ${sm(p.clients.length)} клиентов, ${sm(p.debts.length)} долгов`); }
  catch (e) { if (rkNetErr(e)) rkSetOff(true); else if (manual) toast(e.message); }
  RK.loading = false; rkBadge();
}
const rkTail = p => String(p || "").replace(/\D/g, "").slice(-9);
function rkCatSearch(p, b) {
  const q = String(b.q || "").trim().toLowerCase(), ws = q.split(/\s+/).filter(Boolean).slice(0, 4), lim = b.desk ? 50 : 30, off = +b.offset || 0;
  let rows = p.products;
  if (b.only === "stock") rows = rows.filter(x => x.stock > 0); else if (b.only === "empty") rows = rows.filter(x => !(x.stock > 0));
  const exact = q ? rows.filter(x => String(x.barcode || "").toLowerCase() === q || String(x.sku || "").toLowerCase() === q).slice(0, 5) : [];
  if (ws.length) rows = rows.filter(x => { const h = `${x.name} ${x.sku || ""} ${x.barcode || ""} ${x.category || ""}`.toLowerCase(); return ws.every(w => h.includes(w)); });
  rows = rows.slice().sort((a, z) => (z.stock > 0) - (a.stock > 0));
  const page = rows.slice(off, off + lim);
  return {items: off ? page : exact.concat(page.filter(x => !exact.includes(x))), more: rows.length > off + lim, exact: !!exact.length, status: {}, offline: true,
    counts: !q && !off ? {all: p.products.length, stock: p.products.filter(x => x.stock > 0).length} : {}};
}
function rkCliFind(p, q) {
  q = String(q || "").trim(); const d = q.replace(/\D/g, ""), ws = q.toLowerCase().replace(/[\d+()\-]/g, " ").split(/\s+/).filter(w => w.length >= 2);
  if (d.length < 3 && !ws.length) return [];
  return p.clients.filter(o => d.length >= 3 && !ws.length ? (String(o.phone).replace(/\D/g, "") + " " + String(o.phone2 || "").replace(/\D/g, "")).includes(d.slice(-9))
    : ws.every(w => String(o.name || "").toLowerCase().includes(w)));
}
const rkCliShort = o => ({phone: o.phone, tail: rkTail(o.phone), name: o.name || "", src: ["erp"], points: o.points || 0});
function rkCliDebt(p, cid) {
  const ds = p.debts.filter(x => x.client_id === cid && x.state !== "paid");
  if (!ds.length) return null;
  const due = ds.map(x => x.due_iso).sort()[0] || "", late = due ? Math.floor((Date.now() - new Date(due + "T00:00:00")) / 864e5) : 0;
  return {left: ds.reduce((a, x) => a + x.left, 0), n: ds.length, due: due ? due.split("-").reverse().join(".") : "", overdue_days: Math.max(0, late)};
}
function rkFindClient(p, phone) {
  const t = rkTail(phone);
  if (t.length < 9) return {found: false, error: "Введите номер полностью"};
  const o = p.clients.find(x => rkTail(x.phone) === t || (x.phone2 && rkTail(x.phone2) === t));
  if (!o) return {found: false, id: null, phone: "+998" + t, name: "", points: 0, frozen: 0, frozen_until: null, offline: true};
  return {found: true, id: o.id, phone: o.phone, name: o.name || "", in_bot: !!o.in_bot, tier: null, note: o.note || "", phone2: o.phone2 || "",
    birth: "", gender: "", points: o.points || 0, frozen: 0, frozen_until: null, debt: rkCliDebt(p, o.id), last_note: null, offline: true};
}
function rkCliList(p, b) {
  const q = String(b.q || "").trim().toLowerCase(), d = q.replace(/\D/g, ""), off = +b.offset || 0;
  const rows = q ? p.clients.filter(o => (d.length >= 3 && (String(o.phone).replace(/\D/g, "") + String(o.phone2 || "").replace(/\D/g, "")).includes(d))
    || `${o.name || ""} ${o.note || ""}`.toLowerCase().includes(q)) : p.clients;
  return Object.assign({items: rows.slice(off, off + 50), total: rows.length, more: rows.length > off + 50, offline: true}, p.clients_meta || {});
}
function rkDebtRows(p, b) {
  const q = String(b.q || "").trim().toLowerCase(), f = b.f || {}, cl = {}; p.clients.forEach(o => cl[o.id] = o);
  const soon = new Date(Date.now() + 7 * 864e5).toISOString().slice(0, 10), today = new Date().toISOString().slice(0, 10);
  return p.debts.filter(r => {
    if (q && !`${r.name} ${r.phone} ${r.point} ${r.sale_id}`.toLowerCase().includes(q)) return false;
    if (f.point && String(r.point_id || "") !== String(f.point)) return false;
    for (const k of ["owner", "city", "shop"]) { const v = f[k], cv = ((cl[r.client_id] || {}).cf || {})[k] || ""; if (v && (v === "-" ? cv : cv !== v)) return false; }
    if (f.due === "nodue" && r.has_due) return false;
    if (f.due === "soon" && !(r.state !== "paid" && r.has_due && r.due_iso >= today && r.due_iso <= soon)) return false;
    const v = r.state === "paid" ? r.amount : r.left;
    return !(f.min && v < f.min) && !(f.max && v > f.max);
  });
}
function rkDebts(p, b) {
  let rows = rkDebtRows(p, b); const flt = b.filter || "all";
  if (flt === "overdue") rows = rows.filter(r => r.state === "overdue"); else if (flt === "open") rows = rows.filter(r => r.state !== "paid");
  else if (flt === "partial") rows = rows.filter(r => r.state !== "paid" && r.paid > 0.5); else if (flt === "paid") rows = rows.filter(r => r.state === "paid");
  rows = rows.slice().sort((a, z) => (z.created || "").localeCompare(a.created || "") || z.sale_id - a.sale_id);
  const open = rows.filter(r => r.state !== "paid"), off = +b.offset || 0, lim = +b.limit || 300;
  return {items: rows.slice(off, off + lim), n: rows.length, offset: off, limit: lim, left: open.reduce((a, r) => a + r.left, 0), count: open.length,
    overdue: open.filter(r => r.state === "overdue").reduce((a, r) => a + r.left, 0), offline: true};
}
function rkDebtStats(p, b) {
  const rows = rkDebtRows(p, b), open = rows.filter(r => r.state !== "paid");
  return {total: rows.reduce((a, r) => a + r.amount, 0), repaid: rows.reduce((a, r) => a + r.paid, 0), left: open.reduce((a, r) => a + r.left, 0),
    debtors: new Set(open.map(r => r.client_id)).size, paid_n: rows.length - open.length, open_n: open.length,
    overdue_n: open.filter(r => r.state === "overdue").length, overdue: open.filter(r => r.state === "overdue").reduce((a, r) => a + r.left, 0)};
}
async function rkLocal(path, body, key) {
  const p = await rkPackGet(), a = body.action;
  if (p && path === "/api/shop/catalog" && !a && !body.id) return rkCatSearch(p, body);
  if (p && path === "/api/shop/client") {
    if (body.recent) return {items: p.clients.slice(0, 30).map(o => Object.assign(rkCliShort(o), o))};
    if (body.q !== undefined && body.q !== null) return {items: rkCliFind(p, body.q).slice(0, 20).map(rkCliShort)};
  }
  if (p && path === "/api/shop/clients" && a === "list") return rkCliList(p, body);
  if (p && path === "/api/shop/clients" && a === "debts") return rkDebts(p, body);
  if (p && path === "/api/shop/clients" && a === "debt_stats") return rkDebtStats(p, body);
  const c = await rkIdb.get(key); if (c) return c;
  if (p && path === "/api/shop/client") return rkFindClient(p, body.phone);
  if (p && path === "/api/shop/clients" && a === "debt_card") { const d = p.debts.find(x => x.sale_id === +body.sale_id);
    if (d) return Object.assign({}, d, {ok: true, history: [], sale_amount: d.amount, created_time: "", seller: "", cashier: "", note: "", can_pay: false, can_edit: false, offline: true}); }
  throw new Error("Нет интернета — эти данные ещё не сохранены на этом устройстве.");
}
/* --- R-Kassa офлайн, шаг 2–3: продажа без интернета → очередь на устройстве → отправка, когда появится интернет --- */
const rkQ = {get: async () => (await rkIdb.get("queue")) || [], put: q => rkIdb.put("queue", q)};
const rkNowStr = () => { const d = new Date(), z = n => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${z(d.getMonth() + 1)}-${z(d.getDate())} ${z(d.getHours())}:${z(d.getMinutes())}:${z(d.getSeconds())}`; };
async function rkSaleOffline(body) {
  if (+body.points_spent > 0) throw new Error("Без интернета оплата баллами недоступна — уберите баллы или дождитесь интернета.");
  if (body.promo) throw new Error("Без интернета промокод недоступен — уберите промокод или дождитесь интернета.");
  // те же проверки, что на сервере (shop.create_sale), — чтобы продажа не застряла при отправке
  const amt = +body.amount || 0, disc = body.discount_mode === "pct" ? Math.round(amt * (+body.discount_value || 0)) / 100 : +body.discount_value || 0;
  const types = {}; ((shopS && shopS.pay_types) || []).forEach(t => types[t.id] = t);
  if (rkTail(body.phone).length < 9) throw new Error("Введите номер клиента.");
  if (amt <= 0) throw new Error("Введите сумму покупки.");
  if (!+body.seller_id) throw new Error("Выберите продавца.");
  if (disc > amt) throw new Error("Скидка не может быть больше суммы.");
  const paid = (body.payments || []).reduce((a, x) => a + (+x.amount || 0), 0);
  if (Math.abs(paid - (amt - disc)) > 0.5) throw new Error(`Оплата не сходится: к оплате ${sm(amt - disc)}, оплачено ${sm(paid)}.`);
  if ((body.payments || []).some(x => (types[x.type_id] || {}).kind === "debt") && !/^\d{4}-\d{2}-\d{2}$/.test(body.debt_due || "")) throw new Error("Продажа в долг: выберите дату, когда клиент оплатит.");
  const pk = await rkPackGet();
  const lid = "rk" + Date.now().toString(36) + Math.random().toString(36).slice(2, 6), short = lid.slice(-5).toUpperCase();
  const item = {lid, short, co: rkCo(), at: rkNowStr(), ts: Date.now(), body: Object.assign({}, body), sent: false, err: ""};
  const q = await rkQ.get(); q.push(item); await rkQ.put(q);
  const p = await rkPackGet();  // остаток на устройстве — сразу меньше
  if (p) { (body.items || []).forEach(it => { const x = p.products.find(y => y.id === it.id); if (x) x.stock = (x.stock || 0) - (it.qty || 1); }); rkIdb.put("pack:" + p.company, p); }
  rkBadge();
  return {ok: true, offline: true, id: "офлайн-" + short, lid, msg: "Продажа сохранена на устройстве — отправится, когда появится интернет"};
}
async function rkSync(manual) {
  if (RK.syncing || RK.forced || RK.off) { if (manual) toast(RK.forced || RK.off ? "Нет интернета — отправлю, когда появится" : "Уже отправляю…"); return; }
  let q = await rkQ.get(); const todo = q.filter(x => !x.sent);
  if (!todo.length) { if (manual) toast("Все продажи уже отправлены ✅"); return; }
  RK.syncing = true; rkBadge(); let sent = 0, bad = 0;
  for (const it of todo) {
    try { const r = await apiNet("/api/shop/sale", Object.assign({}, it.body, {offline_id: it.lid, offline_ts: it.ts}), it.co);
      if (r.ok) { it.sent = true; it.sale_id = r.id; it.err = ""; it.sent_at = rkNowStr(); sent++; } else { it.err = r.msg || "Сервер не принял"; bad++; } }
    catch (e) { if (rkNetErr(e)) { rkSetOff(true); break; } it.err = e.message; bad++; }
    q = (await rkQ.get()).map(x => x.lid === it.lid ? it : x); await rkQ.put(q);
  }
  q = await rkQ.get(); const keep = q.filter(x => !x.sent).concat(q.filter(x => x.sent).slice(-50)); await rkQ.put(keep);  // отправленные — последние 50 для истории
  RK.syncing = false; rkBadge();
  if (sent) { toast(`✅ Отправлено продаж с устройства: ${sent}` + (bad ? ` · не принято: ${bad} (Меню → Онлайн / Офлайн)` : "")); if (shopS) loadShop(true); }
  else if (bad) toast(`⚠️ Сервер не принял продаж: ${bad} — Меню → «Онлайн / Офлайн»`);
}
function rkReceipt(it) {  // чек офлайн-продажи — печать с устройства (номер чека присвоится после отправки)
  const b = it.body, m = v => Math.round(+v || 0).toLocaleString("ru-RU").replace(/ /g, " "), e = s => esc(String(s || ""));
  const pt = ((shopS && shopS.points) || []).find(x => x.id === +b.point_id) || {}, sel = ((shopS && shopS.sellers) || []).find(x => x.id === +b.seller_id);
  const types = {}; ((shopS && shopS.pay_types) || []).forEach(t => types[t.id] = t.title);
  const disc = b.discount_mode === "pct" ? Math.round(+b.amount * +b.discount_value / 100) : +b.discount_value || 0;
  const items = (b.items || []).map(i => `<tr><td>${e(i.name)}<br><small>${e(i.sku)} ${e(i.barcode)}</small></td><td class=r>${m(i.qty)} × ${m(i.price)}</td></tr>`).join("");
  const free = +b.amount - (b.items || []).reduce((a, i) => a + i.price * i.qty, 0);
  return `<!DOCTYPE html><html lang=ru><head><meta charset=utf-8><title>Чек офлайн ${e(it.short)}</title><style>
body{margin:0;font-family:-apple-system,Segoe UI,Roboto,sans-serif;color:#111} .c{max-width:380px;margin:0 auto;padding:16px 14px}
h1{text-align:center;font-size:22px;letter-spacing:4px;margin:0} .s{text-align:center;color:#555;font-size:13px;margin:4px 0 12px}
table{width:100%;border-collapse:collapse;font-size:14px} td{padding:6px 0;border-top:1px dashed #bbb;vertical-align:top}
.r{text-align:right;white-space:nowrap;padding-left:10px} small{color:#777} .t{font-size:20px;font-weight:800}</style></head><body><div class=c>
<h1>RADI &amp; CO.</h1><div class=s>${e(pt.title)}${pt.address ? " · " + e(pt.address) : ""}</div><table>
<tr><td>Чек (офлайн) ${e(it.short)}</td><td class=r>${e(it.at.slice(8, 10) + "." + it.at.slice(5, 7) + "." + it.at.slice(0, 4) + " " + it.at.slice(11, 16))}</td></tr>
${b.phone || b.name ? `<tr><td>Клиент</td><td class=r>${e(b.name)} ${e(String(b.phone || "").replace(/^(.*)(\d{4})$/, (x, a, z) => a.slice(0, -3) + "***" + z))}</td></tr>` : ""}
${sel ? `<tr><td>Продавец</td><td class=r>${e(sel.name)}</td></tr>` : ""}${items}
${free > 0.5 ? `<tr><td>${(b.items || []).length ? "Произвольная сумма" : "Покупка"}</td><td class=r>${m(free)}</td></tr>` : ""}
<tr><td class=t>Итого</td><td class="r t">${m(+b.amount - disc)} UZS</td></tr>
${disc ? `<tr><td>Скидка</td><td class=r>−${m(disc)}</td></tr>` : ""}
${(b.payments || []).map(p => `<tr><td>${e(types[p.type_id] || "Оплата")}</td><td class=r>${m(p.amount)}</td></tr>`).join("")}
</table><div class=s style="margin-top:12px">Спасибо за покупку! · Xaridingiz uchun rahmat!<br><small>Номер чека присвоится, когда касса выйдет в интернет</small></div></div></body></html>`;
}
function rkPrint(it) {
  let f = $("rk-print"); if (f) f.remove();
  f = document.createElement("iframe"); f.id = "rk-print"; f.style.cssText = "position:fixed;width:0;height:0;border:0;right:0;bottom:0";
  document.body.appendChild(f); f.onload = () => setTimeout(() => { try { f.contentWindow.focus(); f.contentWindow.print(); } catch (e) { toast("Не удалось открыть печать"); } }, 150);
  f.srcdoc = rkReceipt(it);
}
function rkSetOff(v) {
  if (RK.off === v) return;
  RK.off = v; rkBadge();
  if (v) rkPing();  // без всплывающих сообщений — только кольцо вокруг профиля
}
/* Есть ли связь с сервером: /health не дольше 5 с (зависший запрос раньше оставлял кольцо красным навсегда) */
function rkProbe() {
  RK.probed = Date.now();
  const ac = typeof AbortController === "function" ? new AbortController() : null, t = setTimeout(() => ac && ac.abort(), 5000);
  return fetch("/health?t=" + Date.now(), {cache: "no-store", signal: ac ? ac.signal : undefined})
    .then(r => { clearTimeout(t); if (!r.ok) return false; rkOnline(); return true; })
    .catch(() => { clearTimeout(t); return false; });
}
function rkOnline() {
  if (!RK.off) return;
  RK.off = false; clearTimeout(RK.ping); rkBadge();
  if (!RK.forced) rkSync().then(() => { if (typeof loadShop === "function" && shopS) loadShop(true); rkPackRefresh(); });
}
function rkPing() {
  clearTimeout(RK.ping); if (!RK.off) return;
  RK.ping = setTimeout(() => rkProbe().then(ok => { if (!ok) rkPing(); }), 6000);
}
const rkTime = t => { if (!t) return "—"; const d = new Date(t); return d.toLocaleDateString("ru-RU", {day: "2-digit", month: "2-digit"}) + " " + d.toTimeString().slice(0, 5); };
function rkBadge() {
  if (!ERP_APP) return;
  const off = RK.forced || RK.off;
  if (!document.body) return;
  document.body.classList.add("rk-app"); document.body.classList.toggle("rk-off", off);
  const at = RK.pack ? rkTime(RK.pack.saved) : "";
  rkQ.get().then(q => { const n = q.filter(x => !x.sent).length; document.body.classList.toggle("rk-pend", n > 0);
    document.querySelectorAll(".ds-ava, .sh-ava").forEach(a => a.title = (off ? "Офлайн" : "Онлайн") + (n ? ` · ждут отправки: ${n}` : ""));
    document.querySelectorAll(".rk-net").forEach(b => { let s = b.querySelector("u");
    if (!n) { if (s) s.remove(); return; } if (!s) { s = document.createElement("u"); b.appendChild(s); } s.textContent = `ждут отправки: ${n}`; }); });
  document.querySelectorAll(".rk-net").forEach(b => { b.classList.toggle("off", off);
    b.innerHTML = `<i></i>${off ? "Офлайн" + (at ? " · база " + at : "") : RK.loading ? "Онлайн · сохраняю базу…" : "Онлайн"}`; });
}
async function rkSheet() {
  const p = await rkPackGet(), off = RK.forced || RK.off, q = await rkQ.get();
  invSheet(`<h3>${off ? "🔴 Офлайн" : "🟢 Онлайн"}</h3>
    <div class="hint" style="font-size:13px;line-height:1.5;margin:-4px 0 12px">${off ? (RK.forced ? "Вы включили офлайн вручную." : "Нет связи с сервером.") + " Программа работает с базой на этом устройстве: товары, клиенты, долги — на момент сохранения. Изменения (продажи, погашения) — когда появится интернет."
      : "Пока есть интернет, программа сама сохраняет базу на устройстве (каждые 20 минут) — чтобы работать, если интернет пропадёт."}</div>
    <div class="card" style="padding:4px 16px">${p ? `<div class="dd-kv"><span>Сохранено</span><b>${rkTime(p.saved)}</b></div><div class="dd-kv"><span>Товаров</span><b>${sm(p.products.length)}</b></div>
      <div class="dd-kv"><span>Клиентов</span><b>${sm(p.clients.length)}</b></div><div class="dd-kv"><span>Долгов</span><b>${sm(p.debts.length)}</b></div>`
      : `<div class="empty">База ещё не сохранена на этом устройстве</div>`}</div>
    ${q.length ? `<div class="f-lbl">Продажи с устройства</div><div class="card" style="padding:4px 16px">${q.slice().reverse().slice(0, 30).map(it => `<div class="dd-kv" style="align-items:center">
        <span style="opacity:1"><b>${sm(it.body.amount)} UZS</b> <span class="hint" style="font-size:12px">· ${esc(it.at.slice(8, 10) + "." + it.at.slice(5, 7) + " " + it.at.slice(11, 16))}${it.body.name || it.body.phone ? " · " + esc(it.body.name || it.body.phone) : ""}</span>
        <br><span style="font-size:12.5px;color:${it.sent ? "var(--green)" : it.err ? "var(--red)" : "#d97706"}">${it.sent ? "✅ отправлена · чек №" + esc(String(it.sale_id)) : it.err ? "⚠️ " + esc(it.err) : "⏳ ждёт отправки"}</span></span>
        <span style="display:flex;gap:6px"><button class="btn btn-soft btn-sm" data-rkp="${it.lid}">🖨</button>${!it.sent && it.err ? `<button class="btn btn-soft btn-sm" data-rkdel="${it.lid}">🗑</button>` : ""}</span></div>`).join("")}</div>
      ${q.some(x => !x.sent) && !off ? `<button class="btn btn-main" style="width:100%;margin-bottom:8px" id="rk-send">⇪ Отправить сейчас</button>` : ""}` : ""}
    ${!off ? `<button class="btn btn-soft" style="width:100%;margin-bottom:8px" id="rk-save">⟳ Сохранить базу сейчас</button>` : ""}
    <button class="btn ${RK.forced ? "btn-main" : "btn-soft"}" style="width:100%;margin-bottom:8px" id="rk-tog">${RK.forced ? "🟢 Вернуться в онлайн" : "🔴 Работать офлайн"}</button>
    <button class="btn btn-soft" style="width:100%" id="is-cancel">Закрыть</button>`);
  $("is-cancel").onclick = invSheetClose;
  if ($("rk-save")) $("rk-save").onclick = () => { invSheetClose(); rkPackRefresh(true); };
  $("rk-tog").onclick = () => { RK.forced = !RK.forced; try { RK.forced ? localStorage.setItem("rk_off", "1") : localStorage.removeItem("rk_off"); } catch (e) {}
    invSheetClose(); rkBadge();
    if (!RK.forced) { RK.off = false; toast("🟢 Онлайн"); rkSync().then(() => { if (shopS) loadShop(true); rkPackRefresh(); }); } else toast("🔴 Офлайн — работаю с базой на устройстве"); };
  if ($("rk-send")) $("rk-send").onclick = () => { invSheetClose(); rkSync(true); };
  document.querySelectorAll("[data-rkp]").forEach(b => b.onclick = async () => { const it = (await rkQ.get()).find(x => x.lid === b.dataset.rkp); if (it) rkPrint(it); });
  document.querySelectorAll("[data-rkdel]").forEach(b => b.onclick = () => tg.showConfirm("Удалить эту продажу с устройства? На сервер она не попадёт.", async ok => {
    if (!ok) return; await rkQ.put((await rkQ.get()).filter(x => x.lid !== b.dataset.rkdel)); invSheetClose(); rkBadge(); toast("Удалено"); }));
}
if (ERP_APP) {
  if ("serviceWorker" in navigator) try { navigator.serviceWorker.register("/sw-erp.js", {scope: "/"}).catch(() => {}); } catch (e) {}
  document.addEventListener("DOMContentLoaded", rkBadge); setTimeout(rkBadge, 0);
  rkPackGet().then(rkBadge);
  setTimeout(() => rkPackRefresh(), 15000); setInterval(() => rkPackRefresh(), 20 * 60000);
  setTimeout(() => rkSync(), 5000); setInterval(() => rkSync(), 60000);
  window.addEventListener("offline", () => rkSetOff(true));
  window.addEventListener("online", () => { if (RK.off) rkProbe(); });
  document.addEventListener("visibilitychange", () => { if (!document.hidden && RK.off) rkProbe(); });  // вернулись в программу — сразу проверить
  document.addEventListener("click", e => { if (e.target.closest && e.target.closest("[data-rknet]")) rkSheet(); });
}
/* Геолокация при «Пришёл / Ушёл»: Telegram (LocationManager) или браузер. Не дольше 7 с; нет доступа — отмечаем без неё */
function getGeo() {
  return new Promise(resolve => {
    let done = false;
    const fin = g => { if (!done) { done = true; resolve(g); } };
    setTimeout(() => fin({err: "нет ответа"}), 7000);
    const browser = () => {
      if (!navigator.geolocation) return fin({err: "не поддерживается"});
      navigator.geolocation.getCurrentPosition(
        p => fin({lat: p.coords.latitude, lon: p.coords.longitude, acc: Math.round(p.coords.accuracy || 0)}),
        e => fin({err: e.code === 1 ? "доступ запрещён" : "не определилась"}),
        {enableHighAccuracy: true, timeout: 6500, maximumAge: 60000});
    };
    const lm = tg && tg.LocationManager;
    if (lm && lm.init && !window.RadiApp) {
      try {
        lm.init(() => {
          if (!lm.isLocationAvailable) return browser();
          lm.getLocation(loc => loc ? fin({lat: loc.latitude, lon: loc.longitude, acc: Math.round(loc.horizontal_accuracy || 0)})
                                    : fin({err: lm.isAccessGranted === false ? "доступ запрещён" : "не определилась"}));
        });
      } catch (e) { browser(); }
    } else browser();
  });
}
async function action(path, body) {
  try { const r = await api(path, body);
    if (r.video) return openRecorder(r);
    toast(r.msg);
    if (r.close) { setTimeout(() => tg.close(), 1800); }
    if (tg.HapticFeedback) tg.HapticFeedback.notificationOccurred(r.ok ? "success" : "warning");
    await load();
  } catch (e) { toast(e.message); }
}

/* ---------- экраны ---------- */
/* ===== КАТАЛОГ: витрина Silver / Bronza (showcase.py). Клиенты листают, руководитель скрывает фото и ведёт теги ===== */
const CG_T = {
  ru: {silver_mask: "Silver — ****** so'm", open_post: "Открыть пост в Telegram", open_hint: "Откроется пост с этим фото и ценой", no_post: "Пост пока не опубликован", sub: "Silver и Bronza · фото с ценами", all: "Все", silver: "🥈 Silver", bronza: "🥉 Bronza", empty: "В этом разделе пока нет фото", note: "Цены в so'm · фото добавляются автоматически", adm_h: "Товары", adm_hint: "Фото приходят сами из постов фотографа с ценами. Здесь можно скрыть или удалить.", adm_none: "Пока нет фото", hide: "👁 Скрыть", show: "Показать", del: "🗑", del_q: "Удалить фото из каталога?", tags_t: "Настройки · теги", tags_h: "Тег пишется в подписи фото, например #soat. #Toplam — общий, виден во всех разделах.", tag_ph: "тег, например soat", label_ph: "название", add_tag: "+ Тег", save_tags: "Сохранить теги", hidden: "скрыто", size_h: "Размер", soon_btn: "Silver — скоро ⏳"},
  uz: {silver_mask: "Silver — ****** so'm", open_post: "Telegram'da postni ochish", open_hint: "Shu rasm va narxli post ochiladi", no_post: "Post hali chop etilmagan", sub: "Silver va Bronza · narxli rasmlar", all: "Hammasi", silver: "🥈 Silver", bronza: "🥉 Bronza", empty: "Bu bo'limda hozircha rasm yo'q", note: "Narxlar so'mda · rasmlar avtomatik qo'shiladi", adm_h: "Mahsulotlar", adm_hint: "Rasmlar fotografning narxli postlaridan o'zi keladi. Bu yerda yashirish yoki o'chirish mumkin.", adm_none: "Hozircha rasm yo'q", hide: "👁 Yashirish", show: "Ko'rsatish", del: "🗑", del_q: "Rasm katalogdan o'chirilsinmi?", tags_t: "Sozlamalar · teglar", tags_h: "Teg rasm izohiga yoziladi, masalan #soat. #Toplam — umumiy, barcha bo'limlarda ko'rinadi.", tag_ph: "teg, masalan soat", label_ph: "nomi", add_tag: "+ Teg", save_tags: "Teglarni saqlash", hidden: "yashirilgan", size_h: "O'lcham", soon_btn: "Silver — tez orada ⏳"},
};
const cgS = k => ((CG_T[meLang()] || CG_T.ru)[k] || CG_T.ru[k] || k);
const cgMoney = n => String(n).replace(/\B(?=(\d{3})+(?!\d))/g, ".") + " so'm";
let cgData = null, cgTier = null, cgTag = "all", cgAdmTags = [], cgOpenedOnce = false;
let cgAllowed = ["silver", "bronza"], cgCur = null, cgUpgradeUrl = "";
/* Строка «Silver — ******» у Bronza: цену Silver сервер не отдаёт, по нажатию — бот оплаты Silver */
function cgUpgrade() {
  if (!cgUpgradeUrl) return;
  if (typeof tg.openTelegramLink === "function") tg.openTelegramLink(cgUpgradeUrl); else window.open(cgUpgradeUrl, "_blank");
}

/* Ссылка из закреплённого поста (?open=catalog) — сразу в каталог; только при первом открытии */
function cgStartNow() {
  if (window.KATALOG_ONLY) return "catalog";  // отдельная ссылка /katalog — только каталог
  if (cgOpenedOnce) return "client";
  cgOpenedOnce = true;
  return new URLSearchParams(location.search).get("open") === "catalog" ? "catalog" : "client";
}
function cgLabels() {
  $("cadm-h").textContent = cgS("adm_h");
  $("cadm-hint").textContent = cgS("adm_hint");
  $("cadm-ht").textContent = cgS("tags_t");
  $("cadm-th").textContent = cgS("tags_h");
  $("cadm-add").textContent = cgS("add_tag");
  $("cadm-save").textContent = cgS("save_tags");
}
async function loadCatalog() {
  try { cgData = await api("/api/catalog", {}); } catch (e) { toast(e.message); return; }
  cgAllowed = cgData.allowed || ["silver", "bronza"];  // клиент — один свой раздел, сотрудник — оба
  if (!cgAllowed.includes(cgTier)) cgTier = cgAllowed[0];
  cgUpgradeUrl = cgData.upgrade_url || "";
  renderCatalog();
}
function renderCatalog() {
  if (!cgData) return;
  $("cat-tabs").innerHTML = cgAllowed.length < 2 ? "" : cgAllowed.map(t => `<button class="cat-tab${t === cgTier ? " on" : ""}" data-tier="${t}">${cgS(t)}</button>`).join("");
  $("cat-tabs").querySelectorAll("[data-tier]").forEach(b => b.onclick = () => { cgTier = b.dataset.tier; cgTag = "all"; renderCatalog(); });
  const chips = [{tag: "all", label: cgS("all")}].concat(cgData.tags.filter(t => t.tag !== "toplam"));
  $("cat-chips").innerHTML = chips.map(t => `<button class="cat-chip${t.tag === cgTag ? " on" : ""}" data-tag="${esc(t.tag)}">${esc(t.label)}</button>`).join("");
  $("cat-chips").querySelectorAll("[data-tag]").forEach(b => b.onclick = () => { cgTag = b.dataset.tag; renderCatalog(); });
  const items = (cgData.tiers[cgTier] || []).filter(it => cgTag === "all" || it.tags.includes(cgTag) || it.tags.includes("toplam"));
  // Bronza: под каждым фото строка Silver. Пока оплата Silver закрыта — «Silver — tez orada» (не кликается)
  const upLine = it => {
    if (it.tier !== "bronza") return "";
    if (cgUpgradeUrl) return it.upgrade ? `<button class="cat-up" data-up>${cgS("silver_mask")}</button>` : "";
    return `<div class="prow sv-row"><span class="sv-amt"><span class="sv-blur">••••</span> so'm</span><span class="stk stk-s">🔒 Silver</span></div>`;
  };
  $("cat-grid").innerHTML = items.length
    ? items.map(it => `<div class="cat-item" data-id="${it.id}"><img loading="lazy" src="${esc(it.url)}" alt="">${it.tier === "bronza" ? '<span class="stk stk-b cat-stk">🥉 Bronza</span>' : it.tier === "silver" ? '<span class="stk stk-s cat-stk">🥈 Silver</span>' : ""}${it.test ? '<span class="cat-test">ТЕСТ</span>' : ""}<b>${cgMoney(it.price)}</b>${it.title ? `<span>${esc(it.title)}</span>` : ""}${upLine(it)}</div>`).join("")
    : `<div class="empty" style="grid-column:1/-1">${cgS("empty")}</div>`;
  $("cat-grid").querySelectorAll("[data-id]").forEach(el => el.onclick = () => {
    cgCur = items.find(x => String(x.id) === el.dataset.id) || null;
    show("catalog-item");
  });
  $("cat-grid").querySelectorAll("[data-up]").forEach(el => el.onclick = e => { e.stopPropagation(); cgUpgrade(); });
  $("cat-note").textContent = cgS("note");
}
/* Карточка товара: кнопка открывает пост в Telegram (без ссылки — пояснение) */
function renderCatalogItem() {
  const it = cgCur;
  if (!it) { show("catalog"); return; }
  $("ci-img").src = it.url;
  $("ci-price").textContent = cgMoney(it.price);
  $("ci-tier").textContent = (it.tier === "silver" ? "🥈 Silver" : "🥉 Bronza") + (it.test ? " · ТЕСТ" : "");
  $("ci-title").textContent = it.title || "";
  $("ci-tags").innerHTML = it.tags.filter(t => t !== "toplam").map(t => `<span class="cat-chip">#${esc(t)}</span>`).join("");
  // Размеры из подписи (razmer 16 17 18) — кнопки выбора; выбор только показывает, заказ не оформляет
  const sizes = it.sizes || [];
  const szBox = $("ci-sizes");
  szBox.innerHTML = sizes.map(s => `<button type="button" class="cat-chip cat-size" data-sz="${esc(s)}">${esc(s)}</button>`).join("");
  szBox.querySelectorAll("[data-sz]").forEach(b => b.onclick = () => {
    const on = b.classList.contains("on");
    szBox.querySelectorAll("[data-sz]").forEach(x => x.classList.remove("on"));
    if (!on) b.classList.add("on");
  });
  $("ci-sizes-h").textContent = cgS("size_h");
  $("ci-sizes-card").classList.toggle("hidden", !sizes.length);
  const btn = $("ci-open");
  btn.textContent = cgS("open_post");
  btn.disabled = !it.link;
  $("ci-hint").textContent = it.link ? cgS("open_hint") : cgS("no_post");
  const up = $("ci-up");
  up.classList.toggle("hidden", !(it.upgrade && cgUpgradeUrl));
  up.querySelector("button").textContent = cgS("silver_mask");
  up.querySelector("button").onclick = cgUpgrade;
  btn.onclick = () => {
    if (!it.link) return;
    if (typeof tg.openTelegramLink === "function") tg.openTelegramLink(it.link); else window.open(it.link, "_blank");
  };
}
async function loadCatalogAdmin(withTags = true) {
  let r; try { r = await api("/api/catalog_admin", {}); } catch (e) { toast(e.message); return; }
  if (withTags) { cgAdmTags = r.tags.map(t => ({...t})); renderCgTags(); }
  $("cadm-list").innerHTML = r.items.length ? r.items.map(it => `<div class="cat-row${it.hidden ? " off" : ""}">
      <img src="${esc(it.url)}" alt=""><div style="flex:1;min-width:0"><b style="font-size:15px">${cgMoney(it.price)} · ${it.tier === "silver" ? "🥈 Silver" : "🥉 Bronza"}</b>
      <div class="hint" style="font-size:12px">${esc(it.tags.map(t => "#" + t).join(" ") || "—")}${it.test ? " · ТЕСТ" : ""}${it.hidden ? " · " + cgS("hidden") : ""}</div></div>
      <button class="btn btn-soft" data-hide="${it.id}" data-h="${it.hidden ? 0 : 1}">${it.hidden ? cgS("show") : cgS("hide")}</button>
      <button class="btn btn-soft" data-del="${it.id}">${cgS("del")}</button></div>`).join("") : `<div class="empty">${cgS("adm_none")}</div>`;
  $("cadm-list").querySelectorAll("[data-hide]").forEach(b => b.onclick = () => cgAction({id: +b.dataset.hide, hidden: b.dataset.h === "1"}));
  $("cadm-list").querySelectorAll("[data-del]").forEach(b => b.onclick = () => { if (confirm(cgS("del_q"))) cgAction({id: +b.dataset.del, delete: true}); });
}
async function cgAction(body) {
  try { const r = await api("/api/catalog_item", body); toast(r.msg); } catch (e) { toast(e.message); }
  loadCatalogAdmin(false);
}
function renderCgTags() {
  $("cadm-tags").innerHTML = cgAdmTags.map((t, i) => `<div class="cat-tagrow"><input data-k="${i}" data-f="tag" value="${esc(t.tag)}" placeholder="${cgS("tag_ph")}"><input data-k="${i}" data-f="label" value="${esc(t.label)}" placeholder="${cgS("label_ph")}"><button class="btn btn-soft" data-rm="${i}">✕</button></div>`).join("");
  $("cadm-tags").querySelectorAll("input").forEach(inp => inp.oninput = () => { cgAdmTags[+inp.dataset.k][inp.dataset.f] = inp.value; });
  $("cadm-tags").querySelectorAll("[data-rm]").forEach(b => b.onclick = () => { cgAdmTags.splice(+b.dataset.rm, 1); renderCgTags(); });
}
$("cadm-add").onclick = () => { cgAdmTags.push({tag: "", label: ""}); renderCgTags(); };
$("cadm-save").onclick = async () => {
  try { const r = await api("/api/catalog_tags", {tags: cgAdmTags}); cgAdmTags = r.tags.map(t => ({...t})); renderCgTags(); toast(r.msg); }
  catch (e) { toast(e.message); }
};
$("cl-catalog").onclick = () => show("catalog");
$("go-catalog-me").onclick = () => show("catalog-admin");
$("go-relay-me").onclick = () => show("relay");

// ===== Пересылка фото (панель руководителя) =====
async function loadRelay(msg) {
  let r; try { r = await api("/api/relay", {}); } catch (e) { toast(e.message); return; }
  renderRelay(r, msg);
}
let rlSec = null;   // открытый раздел панели «Пересылка»: priced | copy | sales | catalog | null (список разделов)
let rlLast = null;  // последнее состояние панели
function rlPlaceVal(id) {
  return {chat_id: (document.getElementById(id + "-chat")?.value || "").trim(), thread_id: (document.getElementById(id + "-th")?.value || "").trim()};
}
function renderRelay(r, msg) {
  if (r) rlLast = r;
  r = rlLast || {};
  const box = $("rl-list");
  const S = r.sections || {};
  const sw = (sec, on) => `<button class="btn ${on ? "btn-main" : "btn-soft"}" data-sec="${sec}" data-on="${on ? 0 : 1}">${on ? "✅ Вкл" : "⏸ Выкл"}</button>`;
  const head = (title, sec, on) => `<div style="display:flex;justify-content:space-between;align-items:center;gap:8px"><b style="font-size:15px">${title}</b>${sw(sec, on)}</div>`;
  const pf = (id, label, btn, attrs, extra = "") => `<div class="hint" style="font-size:12px;margin:8px 0 4px">${label}</div>
    <div style="display:flex;gap:6px;flex-wrap:wrap"><input id="${id}-chat" placeholder="ID группы (-100…)" style="flex:2;min-width:140px">
    <input id="${id}-th" placeholder="тема № (необяз.)" style="flex:1;min-width:110px">${extra}
    <button class="btn btn-soft" ${attrs}>${btn}</button></div>`;
  const chatBlock = (c, name) => `<div style="border-top:1px solid #8883;margin-top:12px;padding-top:10px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
        <b style="font-size:14px;min-width:0;overflow:hidden;text-overflow:ellipsis">${esc(c.label)}</b>
        <div style="display:flex;gap:6px">
          <button class="btn ${c.on ? "btn-main" : "btn-soft"}" data-chat="${esc(c.chat_id)}" data-on="${c.on ? 0 : 1}">${c.on ? "✅ Вкл" : "⏸ Выкл"}</button>
          ${c.extra ? `<button class="btn btn-soft" data-xdel="${esc(name)}|${esc(c.chat_id)}|${esc(c.thread_id || "")}">✕</button>` : ""}
        </div></div>
      <div class="hint" style="font-size:12px;margin:8px 0 4px">Шаблон внизу поста${c.custom ? " · свой" : " · по умолчанию"}</div>
      <textarea rows="4" style="width:100%" data-ft="${esc(c.chat_id)}" maxlength="500">${esc(c.footer)}</textarea>
      <div style="display:flex;gap:8px;margin-top:6px">
        <button class="btn btn-main" style="flex:1" data-save-ft="${esc(c.chat_id)}">Сохранить шаблон</button>
        ${c.custom ? `<button class="btn btn-soft" data-reset-ft="${esc(c.chat_id)}">По умолчанию</button>` : ""}
      </div></div>`;
  const targetBlock = t => `<div style="margin-top:14px">
      <b style="font-size:15px">${t.name === "silver" ? "🥈 Silver" : "🥉 Bronza"}</b>
      <div class="hint" style="font-size:12px;margin:6px 0">Задержка, сек (0 — сразу)</div>
      <div style="display:flex;gap:8px"><input type="number" min="0" max="3600" value="${t.delay}" data-delay="${t.name}" style="flex:1">
        <button class="btn btn-soft" data-save-delay="${t.name}">Сохранить</button></div>
      ${t.chats.map(c => chatBlock(c, t.name)).join("")}
      ${pf("add-" + t.name, "Добавить группу по ID (бот должен быть админом)", "Добавить", `data-xadd="${t.name}"`)}
    </div>`;
  const copyRows = (r.copy_dests || []).map(d => `<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin:6px 0">
      <span style="min-width:0;overflow:hidden;text-overflow:ellipsis;font-size:13px">${esc(d.label)} · ${d.delay || 0} сек</span>
      <button class="btn btn-soft" data-cdel="${esc(d.chat_id)}|${esc(d.thread_id || "")}">✕</button></div>`).join("")
    || `<div class="hint">Групп пока нет</div>`;
  const seenRows = (r.seen || []).map(p => `<div style="display:flex;justify-content:space-between;align-items:center;gap:6px;margin:8px 0">
      <span style="min-width:0;overflow:hidden;text-overflow:ellipsis;font-size:13px">${esc(p.title)}${p.thread_id ? " · тема " + esc(p.thread_id) : ""} <span class="hint">(${esc(p.chat_id)})</span></span>
      <select data-seen="${esc(p.key)}" style="max-width:160px"><option value="">Действие…</option>
        <option value="src_priced">Откуда: цены</option><option value="src_copy">Откуда: без записи</option>
        <option value="src_sales">Откуда: касса</option><option value="src_erp">Откуда: RADI ERP</option>
        <option value="to_copy">В без записи</option><option value="to_silver">В Silver</option><option value="to_bronza">В Bronza</option></select></div>`).join("")
    || `<div class="hint">Пока пусто — бот запомнит группы и темы, когда в них придут сообщения.</div>`;
  const secs = [
    {k: "priced", t: "1. Пересылка с ценами", on: S.priced?.on, sum: "Откуда: " + (S.priced?.source || "—")},
    {k: "copy", t: "2. Пересылка без записи", on: S.copy?.on, sum: "Откуда: " + (S.copy?.source || "—") + " · групп: " + (r.copy_dests || []).length},
    {k: "sales", t: "3. Касса и BILLZ", on: S.sales?.on, sum: "Дата по умолчанию: " + (S.sales?.date_mode === "command" ? "день команды" : "день подтверждения")},
    {k: "catalog", t: "4. Каталог", on: S.catalog?.on, sum: "Ценовые альбомы → мини-приложение клиентов"},
  ];
  let body;
  if (!rlSec) {
    body = secs.map(c => `<button class="card" data-open="${c.k}" style="display:block;width:100%;text-align:left;margin:10px 0 0;padding:14px 16px;cursor:pointer">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px"><b style="font-size:15px">${c.t}</b><span class="hint" style="font-size:12px">${c.on ? "✅ Вкл" : "⏸ Выкл"}</span></div>
        <div class="hint" style="font-size:12px;margin-top:6px">${esc(c.sum)}</div></button>`).join("") +
      `<div class="card" style="margin:10px 0 0"><b style="font-size:15px">Места, где бот уже видел сообщения</b><div style="margin-top:6px">${seenRows}</div></div>`;
  } else {
    const back = `<button class="btn btn-soft" data-back="1" style="margin:6px 0 2px">‹ Все разделы</button>`;
    const cur = secs.find(c => c.k === rlSec) || secs[0];
    let inner = "";
    if (rlSec === "priced") {
      inner = `<div class="card" style="margin:6px 0 0">${head(cur.t, "priced", cur.on)}
        <div class="hint" style="font-size:12px;margin-top:6px">Откуда: <b>${esc(S.priced?.source || "")}</b></div>
        ${pf("src-priced", "Изменить откуда (ID группы и тема)", "Сохранить откуда", `data-src="priced"`)}
        ${(r.targets || []).map(targetBlock).join("")}</div>`;
    } else if (rlSec === "copy") {
      inner = `<div class="card" style="margin:6px 0 0">${head(cur.t, "copy", cur.on)}
        <div class="hint" style="font-size:12px;margin-top:6px">Откуда: <b>${esc(S.copy?.source || "")}</b></div>
        ${pf("src-copy", "Изменить откуда (ID группы и тема)", "Сохранить откуда", `data-src="copy"`)}
        <div style="margin-top:12px">${copyRows}</div>
        ${pf("copy-add", "Добавить группу без записи (ID, тема, задержка сек)", "Добавить", `id="copy-add-btn"`,
          `<input id="copy-add-delay" type="number" min="0" max="3600" value="0" style="width:90px">`)}</div>`;
    } else if (rlSec === "sales") {
      inner = `<div class="card" style="margin:6px 0 0">${head(cur.t, "sales", cur.on)}
        <div class="hint" style="font-size:12px;margin-top:6px">Тема продаж (BILLZ · 3 в 1): <b>${esc(S.sales?.source || "")}</b></div>
        ${pf("src-sales", "Изменить тему продаж", "Сохранить", `data-src="sales"`)}
        <div class="hint" style="font-size:12px;margin-top:10px">Дата пробития по умолчанию (при подтверждении её всё равно выбирают):</div>
        <div style="display:flex;gap:6px;margin-top:6px"><button class="btn ${S.sales?.date_mode === "confirm" ? "btn-main" : "btn-soft"}" style="flex:1" data-sdm="confirm">День подтверждения</button><button class="btn ${S.sales?.date_mode === "command" ? "btn-main" : "btn-soft"}" style="flex:1" data-sdm="command">День команды</button></div>
        <div class="hint" style="font-size:12px;margin-top:10px">Тема RADI ERP: <b>${esc(S.sales?.erp || "")}</b></div>
        ${pf("src-erp", "Изменить тему RADI ERP", "Сохранить", `data-src="erp"`)}</div>`;
    } else {
      inner = `<div class="card" style="margin:6px 0 0">${head(cur.t, "catalog", cur.on)}
        <div class="hint" style="font-size:12px;margin-top:8px">Ценовые альбомы из раздела 1 попадают в каталог Silver и Bronza. Альбом со словом Test — только руководителю.</div></div>`;
    }
    body = back + inner;
  }
  box.innerHTML = (r.enabled ? "" : `<div class="hint" style="color:#c0392b;margin-top:8px">Пересылка с ценами сейчас не работает: не указан источник или группы.</div>`) + body;
  box.querySelectorAll("[data-open]").forEach(b => b.onclick = () => { rlSec = b.dataset.open; renderRelay(); });
  box.querySelectorAll("[data-back]").forEach(b => b.onclick = () => { rlSec = null; renderRelay(); });
  box.querySelectorAll("[data-sec]").forEach(b => b.onclick = () => relayAct({action: "section", section: b.dataset.sec, on: b.dataset.on === "1"}));
  box.querySelectorAll("[data-src]").forEach(b => b.onclick = () => relayAct({action: "source", section: b.dataset.src, ...rlPlaceVal("src-" + b.dataset.src)}));
  box.querySelectorAll("[data-sdm]").forEach(b => b.onclick = () => relayAct({action: "sale_date", mode: b.dataset.sdm}));
  box.querySelectorAll("[data-xadd]").forEach(b => b.onclick = () => relayAct({action: "extra_add", name: b.dataset.xadd, ...rlPlaceVal("add-" + b.dataset.xadd)}));
  box.querySelectorAll("[data-xdel]").forEach(b => b.onclick = () => { const [n, c, t] = b.dataset.xdel.split("|"); relayAct({action: "extra_del", name: n, chat_id: c, thread_id: t}); });
  const cadd = document.getElementById("copy-add-btn");
  if (cadd) cadd.onclick = () => relayAct({action: "copy_add", ...rlPlaceVal("copy-add"), delay: document.getElementById("copy-add-delay").value});
  box.querySelectorAll("[data-cdel]").forEach(b => b.onclick = () => { const [c, t] = b.dataset.cdel.split("|"); relayAct({action: "copy_del", chat_id: c, thread_id: t}); });
  box.querySelectorAll("[data-seen]").forEach(s => s.onchange = () => { if (s.value) relayAct({action: "seen", key: s.dataset.seen, do: s.value}); });
  box.querySelectorAll("[data-chat]").forEach(b => b.onclick = () => relayAct({action: "chat", chat_id: b.dataset.chat, on: b.dataset.on === "1"}));
  box.querySelectorAll("[data-save-delay]").forEach(b => b.onclick = () => {
    const inp = box.querySelector(`[data-delay="${b.dataset.saveDelay}"]`);
    relayAct({action: "delay", name: b.dataset.saveDelay, seconds: inp.value});
  });
  box.querySelectorAll("[data-save-ft]").forEach(b => b.onclick = () => {
    const ta = box.querySelector(`[data-ft="${b.dataset.saveFt}"]`);
    relayAct({action: "footer", chat_id: b.dataset.saveFt, text: ta.value});
  });
  box.querySelectorAll("[data-reset-ft]").forEach(b => b.onclick = () => relayAct({action: "footer", chat_id: b.dataset.resetFt, text: ""}));
  if (msg) toast(msg);
}
async function relayAct(body) {
  try { const r = await api("/api/relay", body); renderRelay(r, r.msg); }
  catch (e) { toast(e.message); loadRelay(); }
}

const SUBPAGES = {crm: "team", crmchat: "crm", history: "me", invest: "me", "invest-admin": "team", clients: "team", staff: "team", shop: "team", emp: "staff", ccard: "clients",
                  projects: "team", project: "projects", posting: "team", earn: "me", "earn-admin": "team", msgr: "team", appsec: "team"};  // страница → куда ведёт «назад»
/* Разделы, скрытые руководителем в приложении RADI Team (в Telegram-боте видно всё) */
const APP_SEC_OF = {project: "projects", emp: "staff", ccard: "clients", crmchat: "crm", "invest-admin": "invest"};
const APP_SEC_BTN = {"go-shop": "shop", "d-shop-tile": "shop", "go-clients": "clients", "go-staff": "staff",
  "go-projects": "projects", "go-posting": "posting", "go-posting-me": "posting", "go-earn": "earn",
  "go-earn-admin": "earn-admin", "go-inv": "invest", "go-inv-own": "invest", "go-inv-admin": "invest", "all-btn": "history"};
const appHiddenSec = sec => IS_APP && !!data && (data.app_hidden || []).includes(sec);
function applyAppSections() {
  if (!IS_APP) return;
  document.querySelectorAll("[data-dgo], #tabbar [data-tab]").forEach(b =>
    b.classList.toggle("app-hide", appHiddenSec(APP_SEC_OF[b.dataset.dgo || b.dataset.tab] || b.dataset.dgo || b.dataset.tab)));
  Object.entries(APP_SEC_BTN).forEach(([id, sec]) => { const el = $(id); if (el) el.classList.toggle("app-hide", appHiddenSec(sec)); });
}
function show(v, refresh = false) {
  if (window.KATALOG_ONLY && !["catalog", "catalog-item"].includes(v)) v = "catalog";  // /katalog — только каталог
  if (ERP_APP && v !== "shop") v = "shop";  // в приложении RADI ERP — только ERP
  if (appHiddenSec(APP_SEC_OF[v] || v)) { toast("Этот раздел открывается в Telegram-боте\nBu bo'lim Telegram-botda ochiladi"); return; }
  const same = refresh && v === view;  // обновление того же экрана после действия — без прокрутки наверх
  view = v;
  teamRender(v);
  ["me", "history", "team", "client", "invest", "invest-admin", "clients", "staff", "projects", "project", "posting", "earn", "earn-admin", "shop", "emp", "ccard", "crm", "crmchat", "msgr", "appsec", "receipts", "catalog", "catalog-admin", "catalog-item", "relay"].forEach(n => $("view-" + n).classList.toggle("hidden", n !== v));
  $("seg").classList.toggle("hidden", !(data && data.is_admin && data.is_employee) || v in SUBPAGES);
  document.querySelectorAll("#seg button").forEach(b => b.classList.toggle("on", b.dataset.view === v));
  if (v === "catalog") { if (window.KATALOG_ONLY) delete SUBPAGES.catalog; else SUBPAGES.catalog = data.is_client ? "client" : "me"; cgLabels(); loadCatalog(); }
  if (v === "catalog-item") { SUBPAGES["catalog-item"] = "catalog"; renderCatalogItem(); }
  if (v === "catalog-admin") { SUBPAGES["catalog-admin"] = "me"; cgLabels(); loadCatalogAdmin(); }
  if (v === "relay") { SUBPAGES.relay = data.is_employee ? "me" : "team"; rlSec = null; loadRelay(); }
  if (v === "receipts") { if (!data.is_client) rcStaff = true; SUBPAGES.receipts = data.is_client ? "client" : data.is_employee ? "me" : "team"; }
  if (v in SUBPAGES) tg.BackButton.show(); else tg.BackButton.hide();
  $("brand").classList.toggle("hidden", v === "client" || v === "crmchat" || !data || ERP_APP);
  document.body.classList.toggle("crm-open", v === "crmchat");
  const tabs = !!(data && data.is_admin) && ["team", "projects", "staff", "clients"].includes(v);
  $("tabbar").classList.toggle("hidden", !tabs);
  $("shop-nav").classList.toggle("hidden", v !== "shop");
  document.body.classList.toggle("erp-ui", v === "shop");  // стиль Apple — только в разделе ERP
  if (v !== "shop") document.body.classList.remove("erp-desk");
  erpTheme(); if (v === "shop") try { erpClean(document.body); } catch (e) {}
  document.body.classList.toggle("has-tabs", tabs || v === "shop");
  document.querySelectorAll("#tabbar [data-tab]").forEach(b => b.classList.toggle("on", b.dataset.tab === v));
  if (!same) {
    window.scrollTo(0, 0);
    crmOnShow(v);
    if (v === "msgr") msgrLoad();
    if (v === "appsec") appSecLoad();
    if (v === "receipts") { renderRcForm(); loadReceipts(); }
  }
  applyAppSections();
  setTimeout(backTrap.sync, 0);
}
tg.BackButton.onClick(() => { if (!radiBack()) show(SUBPAGES[view] || "me"); });

/* ---------- тексты кабинета сотрудника (uz / ru) ---------- */
const SX = {
  ru: {h: "ч", rc_title: "Квитанции о доставке", rc_sub: "Фото квитанции → клиенту в XUPING Bonus", rc_add: "📦 Добавить квитанцию", rc_q: "🔍 Клиент: номер или имя", rc_photo: "📷 Фото квитанции", rc_note: "Комментарий (необязательно): трек-номер, служба доставки…", rc_send: "Отправить клиенту", rc_recent: "Последние квитанции", rc_pick: "Выберите клиента", rc_need_photo: "Прикрепите фото квитанции", rc_bot: "в боте", rc_nobot: "нет в боте — увидит после регистрации", rc_del: "🗑 Удалить", rc_del_q: "Удалить квитанцию?", rc_none: "Пока нет квитанций", rc_nf: "Никого не нашли", rc_change: "изменить", rc_close: "Нажмите, чтобы закрыть", rc_staff_only: "Для сотрудников · клиенты эту кнопку не видят", per_month: "за месяц", in_row: "подряд", cur_rank: "текущее звание", invest: "Инвестиции",
       my_week: "🗓 Мой график на неделю", ranks: "Звания", my_tasks: "📋 Мои задачи", posting_title: "Постинг", posting_sub: "Посты в бот, группы и каналы", shop_title: "Продажи", shop_sub: "Новая продажа и мои продажи", done_title: "Выполненные задачи", done_sub: "Так держать! 💪",
       done_month: "в этом месяце", done_total: "за всё время", mt_ph: "Добавить себе задачу…", mt_today: "Сегодня", mt_tomorrow: "Завтра", mt_pick: "📅 Дата…", mt_mine: "моя", last_visits: "Последние посещения",
       all: "Все →", all_visits: "Все посещения", now: "сейчас", late: "опоздание", early: "ранний уход",
       auto: "уход закрыт автоматически", by_boss: "уход отметил руководитель", here_since: "На месте с {t}", not_here: "Не на месте",
       close_tasks: "⛔ Сначала закройте задачи ({n})", free_here: "Свободный график · отметьте уход, когда закончите",
       free_any: "Свободный график · отмечайтесь в любое время", day_off: "Сегодня выходной", out_at: "Уход: {w}",
       rec_say: "Скажите вслух число", rec_cam: "Включаю камеру…", rec_btn: "● Записать", rec_again: "● Записать ещё раз", rec_done: "■ Готово", rec_open: "📹 Открыть камеру", rec_cancel: "Отмена", rec_send: "Отправляю…", rec_go: "Нажмите «Записать» и назовите число. {a}–{b} сек.", rec_sys: "Запишите видео {a}–{b} сек и назовите число. У вас {m} мин.", rec_rec: "Запись… {s}", rec_can: "Можно нажать «Готово»", rec_short: "Не короче {s} сек",
       shift_done: "Смена завершена · график {s}", in_at: "Приход: {w}", late_now: "⚠️ Вы опаздываете — отметьте приход", btn_out: "🚪 Ушёл", btn_in: "✅ Пришёл",
       kpi_soon: "⏳ Ожидаемый доход — скоро оплатим 🙌", kpi_title: "Мой доход · KPI", kpi_exp: "ожидаемый доход", kpi_paidm: "выплачено за месяц", kpi_sales: "продажи за месяц", kpi_paid: "✅ выплачено", kpi_wait: "⏳ ожидается", kpi_empty: "Продаж в этом месяце пока нет",
       fines: "🔴 Штрафы", fines_active: "активные", fine_paid: "✅ оплачен {d}", total: "всего", this_month: "за этот месяц", no_fines_month: "В этом месяце штрафов нет 👍",
       no_fines: "Штрафов нет — так держать! 👍", due: "📅 на {d}", review: "⏳ на проверке", done: "Готово",
       no_tasks: "Задач нет 🎉", no_visits: "Посещений пока нет", to_rank: "до звания «{r}»",
       keep_going: "Продолжайте в том же духе!", you_are: "Вы — {r}! 🏆", left_to: "До звания «{r}» осталось {h} ч 💪",
       goal_done: "Цель {h} часов достигнута", soon: "Раздел скоро появится", soon_pill: "Скоро ⏳",
       invest_soon: "💰 Раздел «Инвестиции» скоро появится ⏳", lang_btn: "🌐 O'zbekchaga o'tish", photo: "Загружаю фото…",
       earn_title: "Foydam", earn_page: "Foydam", earn_sub: "Ваша прибыль в компании",
       team_my: "👥 Моя команда", team_lead: "Мой лидер", team_ppl: "чел.", team_in: "в команде",
       earn_by_month: "По месяцам", earn_total: "за всё время", earn_year: "в этом году", earn_empty: "Пока нет записей",
       earn_folder: "За всё время: {s}", cur: "сум"},
  uz: {h: "soat", rc_title: "Yetkazib berish kvitansiyalari", rc_sub: "Kvitansiya rasmi → mijozga XUPING Bonus botida", rc_add: "📦 Kvitansiya qo'shish", rc_q: "🔍 Mijoz: raqam yoki ism", rc_photo: "📷 Kvitansiya rasmi", rc_note: "Izoh (ixtiyoriy): trek-raqam, yetkazib berish xizmati…", rc_send: "Mijozga yuborish", rc_recent: "Oxirgi kvitansiyalar", rc_pick: "Mijozni tanlang", rc_need_photo: "Kvitansiya rasmini biriktiring", rc_bot: "botda", rc_nobot: "botda yo'q — ro'yxatdan o'tgach ko'radi", rc_del: "🗑 O'chirish", rc_del_q: "Kvitansiyani o'chirasizmi?", rc_none: "Hozircha kvitansiyalar yo'q", rc_nf: "Hech kim topilmadi", rc_change: "o'zgartirish", rc_close: "Yopish uchun bosing", rc_staff_only: "Xodimlar uchun · mijozlar bu tugmani ko'rmaydi", per_month: "shu oyda", in_row: "ketma-ket", cur_rank: "joriy unvon", invest: "Investitsiyalar",
       my_week: "🗓 Haftalik grafigim", ranks: "Unvonlar", my_tasks: "📋 Vazifalarim", posting_title: "Posting", posting_sub: "Bot, guruh va kanallarga postlar", shop_title: "Savdo", shop_sub: "Yangi savdo va savdolarim", done_title: "Bajarilgan vazifalar", done_sub: "Shunday davom eting! 💪",
       done_month: "shu oyda", done_total: "jami", mt_ph: "O'zingizga vazifa qo'shing…", mt_today: "Bugun", mt_tomorrow: "Ertaga", mt_pick: "📅 Sana…", mt_mine: "o'zimniki", last_visits: "Oxirgi tashriflar",
       all: "Hammasi →", all_visits: "Barcha tashriflar", now: "hozir", late: "kechikish", early: "erta ketish",
       auto: "ketish avtomatik yopildi", by_boss: "ketishni rahbar belgiladi", here_since: "{t} dan beri ishda", not_here: "Ishda emas",
       close_tasks: "⛔ Avval vazifalarni yoping ({n})", free_here: "Erkin grafik · tugatganingizda ketishni belgilang",
       free_any: "Erkin grafik · istalgan vaqtda belgilang", day_off: "Bugun dam olish kuni", out_at: "Ketish: {w}",
       rec_say: "Raqamni ovoz chiqarib ayting", rec_cam: "Kamera yoqilmoqda…", rec_btn: "● Yozish", rec_again: "● Qayta yozish", rec_done: "■ Tayyor", rec_open: "📹 Kamerani ochish", rec_cancel: "Bekor qilish", rec_send: "Yuborilmoqda…", rec_go: "«Yozish»ni bosing va raqamni ayting. {a}–{b} soniya.", rec_sys: "{a}–{b} soniyalik video yozing va raqamni ayting. {m} daqiqa vaqtingiz bor.", rec_rec: "Yozilmoqda… {s}", rec_can: "«Tayyor»ni bosish mumkin", rec_short: "Kamida {s} soniya",
       shift_done: "Smena tugadi · grafik {s}", in_at: "Kelish: {w}", late_now: "⚠️ Kechikyapsiz — kelganingizni belgilang", btn_out: "🚪 Ketdim", btn_in: "✅ Keldim",
       kpi_soon: "⏳ Kutilayotgan daromad — tez orada to'laymiz 🙌", kpi_title: "Daromadim · KPI", kpi_exp: "kutilayotgan daromad", kpi_paidm: "shu oy to'langan", kpi_sales: "shu oy savdo", kpi_paid: "✅ to'langan", kpi_wait: "⏳ kutilmoqda", kpi_empty: "Bu oyda hali savdo yo'q",
       fines: "🔴 Jarimalar", fines_active: "faol", fine_paid: "✅ to'langan {d}", total: "jami", this_month: "shu oyda", no_fines_month: "Bu oyda jarima yo'q 👍",
       no_fines: "Jarima yo'q — shunday davom eting! 👍", due: "📅 {d} ga", review: "⏳ tekshiruvda", done: "Bajarildi",
       no_tasks: "Vazifa yo'q 🎉", no_visits: "Hozircha tashriflar yo'q", to_rank: "«{r}» unvonigacha",
       keep_going: "Shunday davom eting!", you_are: "Siz — {r}! 🏆", left_to: "«{r}» unvonigacha {h} soat qoldi 💪",
       goal_done: "{h} soatlik maqsadga erishildi", soon: "Bo'lim tez orada ochiladi", soon_pill: "Tez orada ⏳",
       invest_soon: "💰 «Investitsiyalar» bo'limi tez orada ochiladi ⏳", lang_btn: "🌐 Перейти на русский", photo: "Rasm yuklanmoqda…",
       earn_title: "Foydam", earn_page: "Foydam", earn_sub: "Kompaniyada olgan foydangiz",
       team_my: "👥 Mening jamoam", team_lead: "Mening liderim", team_ppl: "kishi", team_in: "jamoada",
       earn_by_month: "Oylar bo'yicha", earn_total: "butun vaqt davomida", earn_year: "shu yili", earn_empty: "Hozircha yozuvlar yo'q",
       earn_folder: "Jami: {s}", cur: "so'm"},
};
const meLang = () => (data && data.profile ? data.profile.lang : data && data.client && data.client.lang) === "uz" ? "uz" : "ru";
const sx = (k, v = {}) => (SX[meLang()][k] || SX.ru[k] || k).replace(/\{(\w+)\}/g, (_, n) => v[n] ?? "");
const daysSx = n => meLang() === "uz" ? `${n} kun` : n + " " + plural(n, "день", "дня", "дней");

function visitRow(h, full) {
  return `<div class="visit ${full ? "" : "short"}">
    <div class="t">
      <span>${icCal}${h.date.slice(0, 5)}<span class="yr">${h.date.slice(5)}</span>${full ? ` <span class="hint">${h.wd}</span>` : ""}</span>
      <span>${icClock}${h.in} – ${h.out || sx("now")}</span>
      ${full && (h.late || h.early || h.auto || h.by_boss) ? `<div class="tag" style="width:100%">
        ${h.late ? `<span style="color:var(--orange)">${sx("late")} ${h.late}</span> ` : ""}
        ${h.early ? `<span style="color:var(--orange)">${sx("early")} ${h.early}</span> ` : ""}
        ${h.auto ? `<span class="hint">${sx("auto")}</span>` : ""}${h.by_boss ? `<span class="hint">${sx("by_boss")}</span>` : ""}</div>` : ""}
    </div>
    <div class="dur">${h.worked}</div></div>`;
}

/* Команды: лидер → старшие → менеджеры (распределяет CEO в карточке сотрудника) */
function teamRows(list, depth = 0) {
  return list.map(n => `<div class="tm-row" style="margin-left:${depth * 16}px">
      <div class="ava ava-xs">${avatar(n.id, n.name, n.ava_v)}</div>
      <div style="flex:1;min-width:0"><b style="font-size:14px">${esc(n.name)}</b>
        <div class="hint" style="font-size:12px">${esc(n.role)}${n.size ? ` · ${sx("team_in")}: ${n.size}` : ""}</div></div>
      ${n.icon ? `<span title="${esc(n.status || "")}">${n.icon}</span>` : ""}</div>${n.team && n.team.length ? teamRows(n.team, depth + 1) : ""}`).join("");
}
function renderMyTeam() {
  const t = data.my_team, el = $("my-team"); if (!el) return;
  if (!t || (!t.lead && !t.members.length)) { el.classList.add("hidden"); return; }
  const total = t.members.reduce((a, n) => a + 1 + n.size, 0);
  el.classList.remove("hidden");
  el.innerHTML = (t.lead ? `<div class="tm-row" style="padding-top:0"><div class="ava ava-xs">${avatar(t.lead.id, t.lead.name, t.lead.ava_v)}</div>
      <div style="flex:1;min-width:0"><div class="hint" style="font-size:12px">⭐ ${sx("team_lead")}</div><b style="font-size:14px">${esc(t.lead.name)}</b></div></div>` : "")
    + (t.members.length ? `<div class="head" style="margin-top:${t.lead ? 8 : 0}px"><h3>${sx("team_my")}</h3><span class="hint" style="font-size:13px">${total} ${sx("team_ppl")}</span></div>${teamRows(t.members)}` : "");
}
function renderMe() {
  const p = data.profile;
  renderMyTeam();
  document.querySelectorAll("[data-sx]").forEach(el => el.textContent = sx(el.dataset.sx));
  langSwitch("me-langsw", [["uz", "🇺🇿 UZ"], ["ru", "🇷🇺 RU"]], meLang(), l => action("/api/staff_lang", {lang: l}));
  const [lvl, idx, L] = levelOf(p.total_hours, p.goal);
  $("me-ava").innerHTML = avatar(p.id, p.name, p.ava_v);
  $("p-name").textContent = p.name;
  $("p-role").textContent = p.role;
  $("p-lvl").innerHTML = lvl.icon() + esc(lvl.name);
  $("g-have").textContent = num(p.total_hours);
  $("g-goal").textContent = num(p.goal);
  const pct = Math.min(100, p.total_hours / p.goal * 100);
  $("g-bar").style.width = pct + "%";
  $("g-pct").textContent = (pct < 1 && pct > 0 ? pct.toFixed(1) : Math.floor(pct)) + "%";
  $("s-month").textContent = num(p.month_hours) + " " + sx("h");
  $("s-streak").textContent = daysSx(p.streak);
  $("s-level").textContent = lvl.name;
  $("done-month").textContent = num(p.tasks_done_month || 0);
  $("done-total").textContent = num(p.tasks_done_total || 0);

  $("my-week").innerHTML = weekCells(p.week, p.today_wd);
  $("st-text").innerHTML = p.on_site
    ? `<span class="dot" style="background:var(--green)"></span>${sx("here_since", {t: p.since})}`
    : `<span class="dot" style="background:var(--hint)"></span>${sx("not_here")}`;
  const can = p.on_site ? p.can_out : p.can_in;
  $("st-sub").textContent = p.on_site && p.unfinished ? sx("close_tasks", {n: p.unfinished})
    : !p.has_schedule ? (p.on_site ? sx("free_here") : sx("free_any"))
    : !p.workday ? sx("day_off")
    : p.on_site ? sx("out_at", {w: p.out_window})
    : p.came_today ? sx("shift_done", {s: p.schedule})
    : p.late_now ? sx("late_now")
    : sx("in_at", {w: p.in_window});
  $("btn-mark").textContent = p.on_site ? sx("btn_out") : sx("btn_in");
  $("btn-mark").className = "btn " + (p.on_site ? "btn-soft" : "btn-main");
  $("btn-mark").disabled = !can;
  $("pen-card").style.borderColor = p.penalties_active ? "rgba(248,113,113,.35)" : "";
  $("pen-card").innerHTML = `
    <div class="head"><h3>${sx("fines")}</h3></div>
    <div class="pen-stats three">
      <div><b style="color:${p.penalties_active ? "var(--red)" : "var(--green)"}">${p.penalties_active || 0}</b><span>${sx("fines_active")}</span></div>
      <div><b>${p.penalties_month}</b><span>${sx("this_month")}</span></div>
      <div><b>${p.penalties_total}</b><span>${sx("total")}</span></div>
    </div>` + (p.penalties.length ? p.penalties.map(x => `
    <div class="pen ${x.paid ? "paid" : ""}"><div class="tt">${x.date} · ${esc(x.reason)}</div>
    ${x.paid ? `<span class="pen-tag">${sx("fine_paid", {d: x.paid_at})}</span>` : ""}
    ${x.amount ? `<b style="color:${x.paid ? "var(--hint)" : "var(--red)"}">${esc(x.amount)}</b>` : ""}</div>`).join("")
    : `<div class="empty">${p.penalties_total ? sx("no_fines_month") : sx("no_fines")}</div>`);

  $("levels").innerHTML = L.map((l, k) => (k ? `<div class="arrow">›</div>` : "") + `
    <div class="lv ${k > idx ? "locked" : ""} ${k === idx ? "cur" : ""}">${l.icon()}<b>${l.name}</b>
    <span>${l.to === null ? num(l.from) + "+" : num(l.from) + " – " + num(l.to)}</span></div>`).join("");

  const open = data.tasks.filter(t => !t.done), done = data.tasks.filter(t => t.done).slice(0, 3);
  $("tasks").innerHTML = (open.length || done.length) ? [...open, ...done].map(t => `
    <div class="task ${t.done ? "done" : ""}"><div class="tt">${t.repeat ? "🔁 " : t.self ? "✍️ " : ""}${esc(t.title)}<div class="hint" style="font-size:12px">${t.self ? sx("mt_mine") + " · " : ""}${t.created}</div></div>

    ${t.done ? "✔️" : t.due ? `<span class="hint" style="font-size:13px;white-space:nowrap">${sx("due", {d: t.due})}</span>`
      : t.status === "review" ? `<span class="hint" style="font-size:13px;white-space:nowrap">${sx("review")}</span>`
      : `<button class="btn btn-main btn-sm" data-done="${t.id}">${sx("done")}</button>`}</div>`).join("")
    : `<div class="empty">${sx("no_tasks")}</div>`;
  document.querySelectorAll("[data-done]").forEach(b => b.onclick = () => action("/api/task_done", {id: +b.dataset.done}));
  document.querySelectorAll("[data-mtdel]").forEach(b => b.onclick = () => action("/api/my_task", {action: "delete", id: +b.dataset.mtdel}));
  $("mt-title").placeholder = sx("mt_ph");

  $("visits").innerHTML = data.history.length ? data.history.slice(0, 4).map(h => visitRow(h, false)).join("")
    : `<div class="empty">${sx("no_visits")}</div>`;
  $("history-all").innerHTML = data.history.length ? data.history.map(h => visitRow(h, true)).join("")
    : `<div class="empty">${sx("no_visits")}</div>`;

  const next = L[idx + 1];
  const top = L[L.length - 1];
  $("g-to").textContent = sx("to_rank", {r: top.name});
  $("m-title").textContent = next ? sx("keep_going") : sx("you_are", {r: top.name});
  $("m-sub").textContent = next ? sx("left_to", {r: next.name, h: num(Math.max(0, next.from - p.total_hours))})
                                : sx("goal_done", {h: num(p.goal)});
}

function weekCells(week, todayWd) {
  const t = todayWd ?? data.today_wd;
  return (week || []).map((d, i) =>
    `<div class="${d.key === "off" ? "off" : ""} ${i === t ? "today" : ""}"><b>${d.day}</b>${esc(d.short)}</div>`).join("");
}
function weekChips(week, todayWd) {
  return week ? `<div class="week">${weekCells(week, todayWd)}</div>` : "";
}

let sheetUser = null;
function openWeek(uid) {
  const e = data.team.find(x => x.id === uid);
  if (!e) return;
  sheetUser = uid;
  const opts = Object.entries(data.shifts || {});
  $("sheet-title").textContent = "🗓 " + e.name;
  $("sheet-all").innerHTML = `<option value="">Заполнить все дни…</option>` +
    opts.map(([k, t]) => `<option value="${k}">${esc(t)}</option>`).join("");
  $("sheet-days").innerHTML = e.week.map((d, i) => `
    <div class="row-day"><b>${d.day}</b><select data-day="${i}">${opts.map(([k, t]) =>
      `<option value="${k}" ${k === d.key ? "selected" : ""}>${esc(t)}</option>`).join("")}
      ${opts.some(([k]) => k === d.key) ? "" : `<option value="" selected disabled>${esc(d.short)}</option>`}</select></div>`).join("");
  $("sheet-bg").classList.remove("hidden");
}
function closeWeek() { $("sheet-bg").classList.add("hidden"); sheetUser = null; }
$("sheet-cancel").onclick = closeWeek;
$("sheet-bg").onclick = ev => { if (ev.target.id === "sheet-bg") closeWeek(); };
$("sheet-all").onchange = ev => {
  if (!ev.target.value) return;
  document.querySelectorAll("#sheet-days select").forEach(s => s.value = ev.target.value);
  ev.target.value = "";
};
$("sheet-save").onclick = async () => {
  const week = {};
  for (const s of document.querySelectorAll("#sheet-days select")) {
    if (!s.value) return toast(`Выберите график на ${s.closest(".row-day").querySelector("b").textContent}`);
    week[s.dataset.day] = s.value;
  }
  const uid = sheetUser;
  closeWeek();
  await action("/api/set_week", {user_id: uid, week});
};

function renderStaffFolder() {
  const t = data.team, here = t.filter(e => e.icon === "🟢").length, absent = t.filter(e => e.icon === "🔴").length;
  const review = t.reduce((n, e) => n + e.tasks.filter(x => x.status === "review" && !x.due).length, 0);
  const txt = `${t.length} ${plural(t.length, "сотрудник", "сотрудника", "сотрудников")} · на месте: ${here}` +
    (absent ? ` · не пришли: ${absent}` : "") + (review ? ` · на проверке: ${review}` : "");
  $("staff-folder-sub").textContent = txt;
  $("staff-page-sub").textContent = txt;
  $("staff-badge").innerHTML = review ? `<span class="f-badge">${review}</span>` : "";
}
let empId = null, teamRole = "";
function renderTeam() {
  renderStaffFolder();
  $("f-user").innerHTML = data.team.map(e => `<option value="${e.id}">${esc(e.name)}</option>`).join("");
  renderTaskUsers();
  // фильтр по должностям (продавцы, упаковщики…) — если должностей больше одной
  const roles = [...new Set(data.team.map(e => e.role))];
  if (teamRole && !roles.includes(teamRole)) teamRole = "";
  const chips = roles.length > 1 ? `<div class="quick" style="margin:0 0 10px">${[["", "Все", data.team.length], ...roles.map(r => [r, r, data.team.filter(e => e.role === r).length])]
    .map(([k, t, n]) => `<button data-trole="${esc(k)}" class="${k === teamRole ? "on" : ""}">${k ? roleIc(k) + " " : ""}${esc(t)} · ${n}</button>`).join("")}</div>` : "";
  const tq = teamQ.trim().toLowerCase();
  const list = data.team.filter(e => (!teamRole || e.role === teamRole) && (!tq || (e.name + " " + e.role).toLowerCase().includes(tq)))
    .sort((a, b) => (isPin("emp", a.id) ? 0 : 1) - (isPin("emp", b.id) ? 0 : 1));
  // компактный список: нажатие — карточка сотрудника
  const search = `<input id="team-q" placeholder="🔍 Поиск сотрудника" value="${esc(teamQ)}" style="margin-bottom:10px">`;
  $("team").innerHTML = search + chips + `<div class="card" style="padding:4px 14px">${list.map(e => {
    const review = e.tasks.filter(t => t.status === "review" && !t.due).length, open = e.tasks.filter(t => !t.due).length;
    return `<button class="emp-row" data-emp="${e.id}"><div class="ava">${avatar(e.id, e.name, e.ava_v)}</div>
      <div style="flex:1;min-width:0;text-align:left"><b>${isPin("emp", e.id) ? "📍 " : ""}${esc(e.name)}</b> <span class="hint" style="font-size:12px">· ${esc(e.role)}</span>
        <div class="hint" style="font-size:12.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(e.status)}${e.late ? ` · <span style="color:var(--red)">опоздание ${e.late}</span>` : ""}</div>
        <div class="emp-badges">${review ? `<span class="badge" style="color:var(--orange)">⏳ ${review} на проверке</span>` : ""}${open ? `<span class="badge">📌 ${open}</span>` : ""}${e.penalties_active ? `<span class="badge" style="color:var(--red)">🔴 ${e.penalties_active}</span>` : ""}</div></div>
      <span style="font-size:18px">${e.icon}</span><span class="f-arrow" style="font-size:22px;color:var(--ea, #c4b5fd)">›</span></button>`; }).join("")}</div>`;
  document.querySelectorAll("[data-emp]").forEach(b => b.onclick = () => { empId = +b.dataset.emp; show("emp"); renderEmp(); });
  document.querySelectorAll("[data-trole]").forEach(b => b.onclick = () => { teamRole = b.dataset.trole; renderTeam(); });
  $("team-q").oninput = ev => { teamQ = ev.target.value; renderTeam(); const el = $("team-q"); el.focus(); el.setSelectionRange(el.value.length, el.value.length); };
  if (view === "emp") renderEmp();
}
/* Карточка сотрудника: всё о нём и все действия */
/* Касса и KPI сотрудника (руководитель): типы продаж с процентом, продажи за день, «Оплачено» → в Foyda */
const pctT = p => String(p).replace(".", ",");
function kpiRowsHtml(k, admin, T) {
  return k.items.length ? k.items.map(x => `<div class="kpi-row ${x.paid ? "paid" : ""}">
    <div class="tt">${x.day} · ${esc(x.type)}${admin && x.pct ? `<div class="hint" style="font-size:12.5px">${money0(x.amount, T.cur)} × ${pctT(x.pct)}%</div>` : ""}</div>
    <span class="k">+${money0(x.kpi, T.cur)}</span>
    ${x.paid ? `<span class="pen-tag">${T.paid} ${x.paid_at}</span>` : admin ? `<span style="display:flex;gap:6px;width:100%">
      <button class="btn btn-main btn-sm" style="flex:1" data-kpay="${x.id}">💸 Оплачено</button>
      <button class="btn btn-soft btn-sm" data-kdel="${x.id}">✕</button></span>` : `<span class="hint" style="font-size:12.5px">${T.wait}</span>`}
    </div>`).join("") : `<div class="empty">${T.empty}</div>`;
}
function kpiTiles(k, T) {
  const sales = k.sales_month !== undefined;  // выручку видит только руководитель
  return `<div class="pen-stats ${sales ? "three" : ""}">
    <div><b style="color:#fbbf24;font-size:18px">${money0(k.expected, "")}</b><span>${T.exp}</span></div>
    <div><b style="color:var(--green);font-size:18px">${money0(k.paid_month, "")}</b><span>${T.paidm}</span></div>
    ${sales ? `<div><b style="font-size:18px">${money0(k.sales_month, "")}</b><span>${T.sales}</span></div>` : ""}</div>`;
}
const KPI_T_RU = {cur: "сум", paid: "✅ выплачено", wait: "⏳ ожидается", empty: "Продаж в этом месяце пока нет",
                  exp: "ожидаемый доход", paidm: "выплачено за месяц", sales: "продажи за месяц"};
function kpiShift(iso, days) {
  const d = new Date(iso + "T12:00:00"); d.setDate(d.getDate() + days); return d.toISOString().slice(0, 10);
}
function kpiCardAdmin(e) {
  const k = (data.kpi || {})[e.id]; if (!k) return "";
  const today = new Date(Date.now() - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  return `<div class="card" id="kpi-admin"><div class="head"><h3>🧾 Касса · KPI</h3>
      <span style="display:flex;gap:6px">${k.expected ? `<button class="btn btn-main btn-sm" id="kpi-payall">💸 Оплатить всё</button>` : ""}
      <button class="btn btn-soft btn-sm" id="kpi-settings" title="Виды продаж и проценты">⚙️</button></span></div>
    ${kpiTiles(k, KPI_T_RU)}
    ${k.types.length ? `<div class="kpi-form">
      <div class="f-lbl">1. Вид продаж</div>
      <div class="kpi-seg" id="kpi-type">${k.types.map((t, i) => `<button data-kt="${t.id}" class="${i ? "" : "on"}">${esc(t.name)}<b>${pctT(t.pct)}%</b></button>`).join("")}</div>
      <div class="f-lbl">2. Дата</div>
      <div class="kpi-seg kpi-days" id="kpi-days"><button data-d="${today}" class="on">Сегодня</button>
        <button data-d="${kpiShift(today, -1)}">Вчера</button>
        <label class="kpi-other"><span id="kpi-other-t">Другая дата</span><input type="date" id="kpi-day-pick" max="${today}"></label></div>
      <input type="hidden" id="kpi-day" value="${today}">
      <div class="f-lbl">3. Сумма продаж за день</div>
      <div class="kpi-sum"><input id="kpi-amount" inputmode="numeric" placeholder="0"><span>сум</span></div>
      <div class="kpi-res" id="kpi-preview">KPI сотрудника: <b>0 сум</b></div>
      <button class="btn btn-main" id="kpi-addbtn" style="width:100%">＋ Записать продажи</button></div>`
      : `<button class="btn btn-main" style="width:100%" id="kpi-first">⚙️ Добавить вид продаж и процент KPI</button>`}
    <div style="margin-top:6px">${kpiRowsHtml(k, true, KPI_T_RU)}</div></div>`;
}
function kpiTypeSheet(e, t) {
  invSheet(`<h3>${t ? "✏️ Тип продаж" : "＋ Тип продаж"} — ${esc(e.name)}</h3>
    <input id="kt-name" maxlength="40" placeholder="Название, например Optom / Chakana" value="${t ? esc(t.name) : ""}">
    <input id="kt-pct" inputmode="decimal" maxlength="6" placeholder="Процент KPI, например 5" value="${t ? pctT(t.pct) : ""}">
    <div class="quick" style="margin:-4px 0 10px">${[3, 5, 8, 10, 15, 18].map(p => `<button data-kp="${p}">${p}%</button>`).join("")}</div>
    ${sheetBtns(t ? "Сохранить" : "Добавить")}
    ${t ? `<button class="btn btn-soft" style="width:100%;margin-top:8px" id="kt-del">Убрать этот тип</button>` : ""}`);
  document.querySelectorAll("[data-kp]").forEach(b => b.onclick = () => { $("kt-pct").value = b.dataset.kp; });
  $("is-cancel").onclick = invSheetClose;
  $("is-ok").onclick = () => { const body = {action: "save_type", user_id: e.id, name: $("kt-name").value, pct: $("kt-pct").value};
    if (t) body.id = t.id; invSheetClose(); action("/api/kpi", body); };
  if (t) $("kt-del").onclick = () => tg.showConfirm("Убрать тип продаж? Записанные продажи останутся.", ok => {
    if (ok) { invSheetClose(); action("/api/kpi", {action: "delete_type", id: t.id}); } });
}
function kpiSettings(e) {
  const k = (data.kpi || {})[e.id] || {types: []};
  invSheet(`<h3>⚙️ Виды продаж — ${esc(e.name)}</h3>
    <div class="hint" style="font-size:12.5px;margin:-6px 0 10px">Вид продаж и процент KPI. Настраивается один раз; новый процент
      действует на новые продажи.</div>
    ${k.types.length ? k.types.map(t => `<div class="kpi-row" style="cursor:pointer" data-ktype="${t.id}">
      <div class="tt"><b>${esc(t.name)}</b></div><b style="color:var(--ea, #c4b5fd)">${pctT(t.pct)}%</b><span>✏️</span></div>`).join("")
      : `<div class="empty">Видов продаж пока нет</div>`}
    <button class="btn btn-main" style="width:100%;margin-top:12px" id="kpi-newtype">＋ Вид продаж</button>
    <button class="btn btn-soft" style="width:100%;margin-top:8px" id="kpi-close">Готово</button>`);
  $("kpi-close").onclick = invSheetClose;
  $("kpi-newtype").onclick = () => kpiTypeSheet(e, null);
  document.querySelectorAll("[data-ktype]").forEach(b => b.onclick = () => kpiTypeSheet(e, k.types.find(t => t.id === +b.dataset.ktype)));
}
/* Отдых сотрудника: отметка дня; в этот день штрафы отменяются. Внутри — статистика */
function restSheet(e) {
  const list = e.rests || [], st = e.rest_stats || {}, dmy = d => String(d).split("-").reverse().join(".");
  const today = new Date(Date.now() - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  invSheet(`<h3>🌴 Отдых — ${esc(e.name)}</h3>
    <div class="menu-grid" style="grid-template-columns:1fr 1fr;gap:8px;margin:0 0 12px">
      <div class="card" style="padding:10px;text-align:center"><b style="font-size:20px">${st.month_days || 0}</b><div class="hint" style="font-size:12px">отдыхов в месяце</div></div>
      <div class="card" style="padding:10px;text-align:center"><b style="font-size:20px">${st.month_fines || 0}</b><div class="hint" style="font-size:12px">штрафов отменено в месяце</div></div>
      <div class="card" style="padding:10px;text-align:center"><b style="font-size:20px">${st.total_days || 0}</b><div class="hint" style="font-size:12px">отдыхов всего</div></div>
      <div class="card" style="padding:10px;text-align:center"><b style="font-size:20px">${st.total_fines || 0}</b><div class="hint" style="font-size:12px">штрафов отменено всего</div></div>
    </div>
    <div class="hint" style="font-size:13px;margin:0 0 10px">В день отдыха все неоплаченные штрафы за этот день отменяются, и новые не выписываются. Бонусов нет.</div>
    <div class="f-lbl">Дата отдыха</div><input type="date" id="rs-day" value="${today}" max="${today}">
    ${sheetBtns("Отметить отдых")}
    ${list.length ? `<div class="f-lbl" style="margin-top:14px">Отдыхи за этот месяц</div>` + list.map(x => `<div class="prow" style="justify-content:space-between"><span>🌴 ${dmy(x.day)}${x.fines ? ` · штрафов отменено: ${x.fines}` : ""}</span><button class="btn btn-soft btn-sm" data-restdel="${x.id}">Снять</button></div>`).join("") : ""}`);
  $("is-cancel").onclick = invSheetClose;
  $("is-ok").onclick = async () => {
    try { const r = await api("/api/rest", {action: "mark", user_id: e.id, day: $("rs-day").value});
      toast(r.msg); if (r.ok) { invSheetClose(); load(); } }
    catch (err) { toast(err.message); }
  };
  document.querySelectorAll("[data-restdel]").forEach(b => b.onclick = async () => {
    try { const r = await api("/api/rest", {action: "undo", id: +b.dataset.restdel}); toast(r.msg); invSheetClose(); load(); }
    catch (err) { toast(err.message); }
  });
}
/* 🔗 Ссылка менеджера для клиентов (XUPING Bonus → «👤 Мой менеджер» → кнопка «Написать») */
function linkSheet(e) {
  invSheet(`<h3>🔗 Ссылка для клиентов — ${esc(e.name)}</h3>
    <div class="hint" style="font-size:13px;margin:-6px 0 10px">Клиенты Silver / Gold, у которых он личный менеджер, в боте XUPING Bonus
      нажимают «👤 Мой менеджер» → «Написать» и попадают по этой ссылке. Вставьте @ник или ссылку t.me/…</div>
    <input id="lk-in" maxlength="200" placeholder="@xuping_manager или https://t.me/…" value="${esc(e.client_link || "")}" autocomplete="off">
    ${e.client_link ? `<button class="link" id="lk-clear" style="font-size:13px;margin:8px 0 0">Убрать ссылку</button>` : ""}
    ${sheetBtns("Сохранить")}`);
  $("is-cancel").onclick = invSheetClose;
  if ($("lk-clear")) $("lk-clear").onclick = () => { invSheetClose(); action("/api/emp_link", {user_id: e.id, link: ""}); };
  $("is-ok").onclick = () => { const link = $("lk-in").value; invSheetClose(); action("/api/emp_link", {user_id: e.id, link}); };
}
/* Должность сотрудника */
const ROLE_IC = {"Менеджер по продажам": "💼", "Старший менеджер": "🎖", "Лидер менеджер": "👑", "Упаковщик": "📦", "Блогер": "🎥", "Фотограф": "📸", "Кассир": "🧾", "Админ": "🛡", "Курьер": "🚚"};
const roleIc = r => ROLE_IC[r] || "👤";
function roleSheet(e) {
  const ch = data.role_choices || [], cnt = r => data.team.filter(x => x.role === r).length;
  let pick = e.role;
  const tiles = () => ch.map(r => `<button class="role-tile ${r === pick ? "on" : ""}" data-role="${esc(r)}">
      <span class="ri">${roleIc(r)}</span><span class="rn">${esc(r)}</span><span class="rc">${cnt(r) ? cnt(r) + " сотр." : "—"}</span></button>`).join("");
  invSheet(`<h3>💼 Должность — ${esc(e.name)}</h3>
    <div class="role-grid" id="role-grid">${tiles()}</div>
    <div class="role-new"><input id="role-in" maxlength="40" placeholder="＋ Новая должность, например Курьер"></div>
    ${sheetBtns("Сохранить")}
    <details style="margin-top:12px"><summary class="hint" style="font-size:13px;cursor:pointer">⚙️ Убрать лишнюю должность</summary>
      ${ch.filter(r => !cnt(r)).map(r => `<div class="kpi-row"><div class="tt">${roleIc(r)} ${esc(r)}</div>
        <button class="btn btn-soft btn-sm" data-rolerm="${esc(r)}">Убрать</button></div>`).join("") || '<div class="hint" style="font-size:12.5px;padding:8px 0">Все должности заняты сотрудниками</div>'}</details>`);
  const bind = () => document.querySelectorAll("#role-grid [data-role]").forEach(b => b.onclick = () => {
    pick = b.dataset.role; $("role-in").value = ""; $("role-grid").innerHTML = tiles(); bind(); });
  bind();
  $("role-in").oninput = () => { if ($("role-in").value.trim()) { pick = ""; $("role-grid").innerHTML = tiles(); bind(); } };
  document.querySelectorAll("[data-rolerm]").forEach(b => b.onclick = () => { invSheetClose(); action("/api/emp_role", {remove: b.dataset.rolerm}); });
  $("is-cancel").onclick = invSheetClose;
  $("is-ok").onclick = () => { const role = $("role-in").value.trim() || pick; if (!role) return toast("Выберите должность");
    invSheetClose(); action("/api/emp_role", {user_id: e.id, role}); };
}
/* 👥 Команда в карточке сотрудника (CEO): его лидер, его команда, «Изменить состав» */
function teamTreeAdmin(uid, depth = 0) {
  const leads = data.team_leads || {}, byId = Object.fromEntries(data.team.map(x => [x.id, x]));
  return data.team.filter(x => leads[x.id] === uid).map(x => `<div class="tm-row" style="margin-left:${depth * 16}px;cursor:pointer" data-emp="${x.id}">
      <div class="ava ava-xs">${avatar(x.id, x.name, x.ava_v)}</div>
      <div style="flex:1;min-width:0"><b style="font-size:14px">${esc(x.name)}</b><div class="hint" style="font-size:12px">${roleIc(x.role)} ${esc(x.role)}</div></div>
      <span>${x.icon || ""}</span></div>${depth < 3 ? teamTreeAdmin(x.id, depth + 1) : ""}`).join("");
}
function teamCardAdmin(e) {
  const leads = data.team_leads || {}, lead = data.team.find(x => x.id === leads[e.id]);
  const n = data.team.filter(x => leads[x.id] === e.id).length;
  return `<div class="card"><div class="head"><h3>👥 Команда${n ? ` <span class="hint" style="font-size:13px">· ${n}</span>` : ""}</h3>
      <button class="link" id="ec-team">✏️ Состав</button></div>
    <div class="hint" style="font-size:13px;margin:-4px 0 6px">⭐ Лидер: ${lead ? `<button class="link" style="font-size:13px;padding:0" data-emp="${lead.id}">${esc(lead.name)}</button>` : "нет"}</div>
    ${teamTreeAdmin(e.id) || '<div class="hint" style="font-size:13px">В команде пока никого — нажмите «✏️ Состав»</div>'}</div>`;
}
function teamSheet(e) {
  const leads = data.team_leads || {};
  const up = new Set(); let u = e.id; while (u && !up.has(u)) { up.add(u); u = leads[u]; }  // свой лидер и выше — нельзя
  const pick = new Set(data.team.filter(x => leads[x.id] === e.id).map(x => x.id));
  const others = data.team.filter(x => x.id !== e.id).sort((a, b) => (pick.has(b.id) - pick.has(a.id)) || a.name.localeCompare(b.name));
  const rows = () => others.map(x => { const cur = data.team.find(y => y.id === leads[x.id]); const dis = up.has(x.id);
    return `<button class="tm-pick ${pick.has(x.id) ? "on" : ""}" data-tp="${x.id}" ${dis ? "disabled" : ""}><span class="ck">${pick.has(x.id) ? "✓" : ""}</span>
      <div class="ava ava-xs">${avatar(x.id, x.name, x.ava_v)}</div>
      <div style="flex:1;min-width:0"><b style="font-size:14px">${esc(x.name)}</b><div class="hint" style="font-size:12px">${roleIc(x.role)} ${esc(x.role)}${
        dis ? " · лидер выше" : cur && cur.id !== e.id ? ` · сейчас у ${esc(cur.name)}` : ""}</div></div></button>`; }).join("");
  invSheet(`<h3>👥 Команда — ${esc(e.name)}</h3>
    <div class="hint" style="font-size:12.5px;margin:-6px 0 10px">Отметьте, кто в его команде. Если человек был у другого лидера — перейдёт сюда.</div>
    <div id="tp-list">${rows()}</div>${sheetBtns("Сохранить")}`);
  const bind = () => document.querySelectorAll("#tp-list [data-tp]").forEach(b => b.onclick = () => {
    const id = +b.dataset.tp; pick.has(id) ? pick.delete(id) : pick.add(id); $("tp-list").innerHTML = rows(); bind(); });
  bind();
  $("is-cancel").onclick = invSheetClose;
  $("is-ok").onclick = () => { invSheetClose(); action("/api/team_set", {leader: e.id, members: [...pick]}); };
}
/* Упаковка (ТЗ): выдал (по 150 / по 75) → доставлено → упаковал + брак с фото → отдал доставщику → проверка → оплата */
const PACK_ST = {given: "🚚 в пути к сотруднику", couriered: "📬 доставлено — ждём «Получено»", delivered: "⏳ упаковывает", reported: "📥 сдано — проверьте", diff: "⚠️ есть разница", ok: "✅ проверено, начислено"};
const pkPair = (hi, lo, r) => [hi ? `${num(hi)} × ${r[0]}` : "", lo ? `${num(lo)} × ${r[1]}` : ""].filter(Boolean).join(" + ") || "0";
function pkShrink(file) {  // фото брака: до 1280 px, JPEG
  return new Promise((ok, fail) => { const img = new Image();
    img.onload = () => { const k = Math.min(1, 1280 / Math.max(img.width, img.height)); const c = document.createElement("canvas");
      c.width = Math.round(img.width * k); c.height = Math.round(img.height * k); c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
      URL.revokeObjectURL(img.src); ok(c.toDataURL("image/jpeg", 0.8)); };
    img.onerror = () => fail(new Error("Фото не открылось")); img.src = URL.createObjectURL(file); });
}
function pkTimeline(b, r) {
  return `<div class="hint" style="font-size:12.5px;line-height:1.5">
    📦 выдано ${b.given_at}: <b>${pkPair(b.g_hi, b.g_lo, r)}</b>${b.note ? " · " + esc(b.note) : ""}<br>
    ${b.courier_at ? `🚚 доставлено ${b.courier_at}<br>` : ""}
    ${b.delivered_at ? `📬 получено ${b.delivered_at}: ${pkPair(b.r_hi, b.r_lo, r)}<br>` : ""}
    ${b.done_at ? `✅ отдано доставщику ${b.done_at} · ⏱ <b>${b.dur}</b><br>упаковано: ${pkPair(b.p_hi, b.p_lo, r)}${b.defects ? ` · <span style="color:var(--red)">брак ${b.defects}</span>` : ""}<br>` : ""}
    ${b.checked ? `🔎 пересчитано: ${num(b.checked)}<br>` : ""}${PACK_ST[b.status === "given" && b.courier_at ? "couriered" : b.status] || b.status}</div>`;
}
function packCardAdmin(e) {
  const P = data.packing; if (!P || !(P.packers || []).includes(e.id)) return "";
  const rows = (P.by_emp || {})[e.id] || [], r = P.rates;
  return `<div class="card" id="pack-admin"><div class="head"><h3>📦 Упаковка</h3></div>
    <div class="kpi-form"><div class="f-lbl">Выдаю товар</div>
      <div style="display:flex;gap:8px"><div class="kpi-sum" style="flex:1"><input id="pk-hi" inputmode="numeric" placeholder="0"><span>× ${r[0]}</span></div>
        <div class="kpi-sum" style="flex:1"><input id="pk-lo" inputmode="numeric" placeholder="0"><span>× ${r[1]}</span></div></div>
      <input id="pk-note" maxlength="200" placeholder="Комментарий (необязательно)" style="margin-top:8px">
      <div class="kpi-res" id="pk-prev">К оплате при разнице 0: <b>0 сум</b></div>
      <button class="btn btn-main" style="width:100%" id="pk-give">📦 Выдать</button></div>
    ${rows.map(b => `<div class="kpi-row ${b.status === "ok" ? "paid" : ""}" style="display:block">
      ${pkTimeline(b, r)}
      ${b.photos ? `<button class="btn btn-soft btn-sm" style="margin-top:6px" data-pkph="${b.id}">📷 Фото брака (${b.photos})</button>` : ""}
      ${b.status === "ok" ? `<div class="k" style="margin-top:4px">+${money0(b.pay, "сум")}</div>`
        : b.status === "reported" || b.status === "diff" ? `<span style="display:flex;gap:6px;margin-top:8px">
          <input data-pkcnt="${b.id}" inputmode="numeric" placeholder="Пересчитал упакованных, шт" style="flex:1;margin:0">
          <button class="btn btn-main btn-sm" data-pkchk="${b.id}">✔️ Проверить</button>
          <button class="btn btn-soft btn-sm" data-pkdel="${b.id}">✕</button></span>`
        : `<span style="display:flex;gap:6px;margin-top:8px">${b.status === "given" && !b.courier_at
            ? `<button class="btn btn-main btn-sm" style="flex:1" data-pkdlv="${b.id}">🚚 Доставлено</button>` : ""}
          <button class="btn btn-soft btn-sm" data-pkdel="${b.id}">✕ Удалить</button></span>`}</div>`).join("")}</div>`;
}
function bindPackAdmin(e) {
  if (!$("pack-admin")) return;
  const r = data.packing.rates;
  const val = id => +($(id).value || "").replace(/\D/g, "");
  const prev = () => $("pk-prev").innerHTML = `К оплате при разнице 0: <b>${money0(val("pk-hi") * r[0] + val("pk-lo") * r[1], "сум")}</b>`;
  ["pk-hi", "pk-lo"].forEach(id => $(id).oninput = () => { const n = $(id).value.replace(/\D/g, "").slice(0, 7);
    $(id).value = n ? (+n).toLocaleString("ru-RU") : ""; prev(); });
  prev();
  $("pk-give").onclick = () => { if (!val("pk-hi") && !val("pk-lo")) return toast(`Сколько штук по ${r[0]} и по ${r[1]}?`);
    action("/api/pack", {action: "give", user_id: e.id, hi: val("pk-hi"), lo: val("pk-lo"), note: $("pk-note").value}); };
  document.querySelectorAll("[data-pkchk]").forEach(b => b.onclick = () => {
    const v = (document.querySelector(`[data-pkcnt="${b.dataset.pkchk}"]`).value || "").replace(/\D/g, "");
    if (!+v) return toast("Сколько упакованных штук насчитали?");
    action("/api/pack", {action: "check", id: +b.dataset.pkchk, counted: v}); });
  document.querySelectorAll("[data-pkdlv]").forEach(b => b.onclick = () => action("/api/pack", {action: "delivered", id: +b.dataset.pkdlv}));
  document.querySelectorAll("[data-pkdel]").forEach(b => b.onclick = () => tg.showConfirm("Удалить эту выдачу?",
    ok => ok && action("/api/pack", {action: "delete", id: +b.dataset.pkdel})));
  document.querySelectorAll("[data-pkph]").forEach(b => b.onclick = async () => {
    try { const res = await api("/api/pack", {action: "photos", id: +b.dataset.pkph});
      invSheet(`<h3>📷 Фото брака</h3>${res.photos.map(u => `<img src="${u}" style="width:100%;border-radius:12px;margin-bottom:8px">`).join("") || '<div class="empty">Фото нет</div>'}
        <button class="btn btn-soft" style="width:100%" id="pkph-close">Закрыть</button>`);
      $("pkph-close").onclick = invSheetClose; } catch (er) { toast(er.message); } });
}
const pkPhotos = {}, pkDraft = {};  // фото брака и введённые числа — не теряются при автообновлении
function renderPackMe() {
  const rows = data.pack_me || [], box = $("pack-card");
  box.classList.toggle("hidden", !rows.length); if (!rows.length) return;
  const uz = meLang() === "uz", R = [150, 75];
  const T = uz ? {title: "Qadoqlash", got: "Qabul qilindi", gotq: "Qancha keldi", pack: "Qadoqlandi", def: "Brak, dona", photo: "📷 Brak rasmi",
                  send: "Kuryerga topshirdim", wait: "⏳ rahbar tekshiryapti", ok: "✅ tekshirildi", diff: "⚠️ farq bor — rahbar bilan aniqlang",
                  way: "🚚 yo'lda — kelganda «Qabul qilindi»", came: "📬 yetkazildi — sonini tekshirib «Qabul qilindi»", work: "⏱ vaqt ketyapti"}
             : {title: "Упаковка", got: "Получено", gotq: "Сколько пришло", pack: "Упаковано", def: "Брак, шт", photo: "📷 Фото брака",
                  send: "Отдал(а) доставщику", wait: "⏳ руководитель проверяет", ok: "✅ проверено", diff: "⚠️ есть разница — уточните с руководителем",
                  way: "🚚 в пути — когда привезут, «Получено»", came: "📬 доставлено — проверьте количество и нажмите «Получено»", work: "⏱ время идёт"};
  const inp = (attr, id, v, ph) => { const d = (pkDraft[id] || {})[attr]; v = d !== undefined ? d : v;
    return `<div class="kpi-sum" style="flex:1"><input ${attr}="${id}" inputmode="numeric" value="${v || ""}" placeholder="0"><span>${ph}</span></div>`; };
  box.innerHTML = `<div class="head"><h3>📦 ${T.title}</h3></div>` + rows.map(b => `<div class="kpi-row ${b.status === "ok" ? "paid" : ""}" style="display:block">
    <div class="tt"><b>${pkPair(b.g_hi, b.g_lo, R)}</b> <span class="hint" style="font-size:12.5px">· ${b.given_at}</span>
      <div class="hint" style="font-size:12.5px">${b.status === "given" ? (b.courier_at ? T.came + " · " + b.courier_at : T.way) : b.status === "delivered" ? T.work + " · " + b.delivered_at
        : b.status === "reported" ? T.wait + (b.dur ? " · ⏱ " + b.dur : "") : b.status === "diff" ? T.diff : T.ok + (b.dur ? " · ⏱ " + b.dur : "")}</div></div>
    ${b.status === "ok" ? `<div class="k">+${money0(b.pay, uz ? "so'm" : "сум")}</div>` : ""}
    ${b.status === "given" ? `<div class="f-lbl" style="margin-top:8px">${T.gotq}</div><div style="display:flex;gap:8px">
        ${inp("data-rhi", b.id, b.g_hi, "× 150")}${inp("data-rlo", b.id, b.g_lo, "× 75")}</div>
        <button class="btn btn-main" style="width:100%;margin-top:8px" data-pkgot="${b.id}">📬 ${T.got}</button>` : ""}
    ${b.status === "delivered" || b.status === "diff" ? `<div class="f-lbl" style="margin-top:8px">${T.pack}</div><div style="display:flex;gap:8px">
        ${inp("data-phi", b.id, b.p_hi ?? (b.r_hi ?? b.g_hi), "× 150")}${inp("data-plo", b.id, b.p_lo ?? (b.r_lo ?? b.g_lo), "× 75")}</div>
        <div style="display:flex;gap:8px;margin-top:8px">${inp("data-pdef", b.id, b.defects || "", T.def)}
          <label class="btn btn-soft" style="flex:1;display:flex;align-items:center;justify-content:center">${T.photo}${(pkPhotos[b.id] || []).length ? " · " + pkPhotos[b.id].length : ""}
          <input type="file" accept="image/*" multiple data-pphoto="${b.id}" style="display:none"></label></div>
        <button class="btn btn-main" style="width:100%;margin-top:8px" data-pkfin="${b.id}">✅ ${T.send}</button>` : ""}</div>`).join("");
  const v = sel => +((document.querySelector(sel) || {}).value || "").replace(/\D/g, "");
  box.querySelectorAll("input[inputmode=numeric]").forEach(el => el.oninput = () => {
    const attr = [...el.attributes].find(a => a.name.startsWith("data-")); if (!attr) return;
    (pkDraft[attr.value] = pkDraft[attr.value] || {})[attr.name] = el.value; });
  document.querySelectorAll("[data-pkgot]").forEach(b => b.onclick = () => { const i = b.dataset.pkgot;
    action("/api/pack", {action: "receive", id: +i, hi: v(`[data-rhi="${i}"]`), lo: v(`[data-rlo="${i}"]`)}); });
  document.querySelectorAll("[data-pphoto]").forEach(f => f.onchange = async () => { const i = f.dataset.pphoto;
    try { for (const file of f.files) (pkPhotos[i] = pkPhotos[i] || []).push(await pkShrink(file)); } catch (er) { toast(er.message); }
    renderPackMe(); });
  document.querySelectorAll("[data-pkfin]").forEach(b => b.onclick = async () => { const i = b.dataset.pkfin;
    const def = v(`[data-pdef="${i}"]`);
    if (def && !(pkPhotos[i] || []).length) return toast(uz ? "Brak bo'lsa — rasmini yuklang 📷" : "Есть брак — приложите фото 📷");
    b.disabled = true;
    try { await action("/api/pack", {action: "finish", id: +i, hi: v(`[data-phi="${i}"]`), lo: v(`[data-plo="${i}"]`), defects: def, photos: pkPhotos[i] || []});
    } finally { b.disabled = false; } });
}
function bindKpiAdmin(e) {
  const k = (data.kpi || {})[e.id]; if (!k || !$("kpi-admin")) return;
  $("kpi-settings").onclick = () => kpiSettings(e);
  if ($("kpi-first")) $("kpi-first").onclick = () => kpiTypeSheet(e, null);
  if ($("kpi-addbtn")) {
    let typeId = k.types[0].id;
    const prev = () => {
      const t = k.types.find(x => x.id === typeId), a = +$("kpi-amount").value.replace(/\D/g, "");
      $("kpi-preview").innerHTML = `KPI сотрудника: <b>+${money0(t && a ? a * t.pct / 100 : 0, "сум")}</b>` +
        (t && a ? `<span>${money0(a, "").trim()} × ${pctT(t.pct)}%</span>` : "");
      $("kpi-addbtn").textContent = a ? `＋ Записать: ${money0(a, "сум")}` : "＋ Записать продажи";
    };
    document.querySelectorAll("#kpi-type [data-kt]").forEach(b => b.onclick = () => {
      typeId = +b.dataset.kt; document.querySelectorAll("#kpi-type [data-kt]").forEach(x => x.classList.toggle("on", x === b)); prev(); });
    const setDay = (d, el) => { $("kpi-day").value = d; document.querySelectorAll("#kpi-days > *").forEach(x => x.classList.toggle("on", x === el)); };
    document.querySelectorAll("#kpi-days [data-d]").forEach(b => b.onclick = () => { setDay(b.dataset.d, b); $("kpi-other-t").textContent = "Другая дата"; });
    $("kpi-day-pick").onchange = () => { const v = $("kpi-day-pick").value; if (!v) return;
      setDay(v, $("kpi-day-pick").parentElement); $("kpi-other-t").textContent = v.split("-").reverse().slice(0, 2).join("."); };
    $("kpi-amount").oninput = () => {  // 100000 → 100 000
      const n = $("kpi-amount").value.replace(/\D/g, "").slice(0, 13);
      $("kpi-amount").value = n ? (+n).toLocaleString("ru-RU") : ""; prev(); };
    prev();
    $("kpi-addbtn").onclick = () => {
      const amount = $("kpi-amount").value.replace(/\D/g, ""); if (!+amount) return toast("Введите сумму продаж");
      action("/api/kpi", {action: "add", user_id: e.id, type_id: typeId, amount, day: $("kpi-day").value});
    };
  }
  if ($("kpi-payall")) $("kpi-payall").onclick = () => tg.showConfirm(
    `Выплатить весь ожидаемый KPI: ${money0(k.expected, "сум")}? Сумма перейдёт в «Foyda».`,
    ok => ok && action("/api/kpi", {action: "pay", user_id: e.id}));
  document.querySelectorAll("#kpi-admin [data-kpay]").forEach(b => b.onclick = () => tg.showConfirm("Отметить KPI как оплаченный?",
    ok => ok && action("/api/kpi", {action: "pay", user_id: e.id, id: +b.dataset.kpay})));
  document.querySelectorAll("#kpi-admin [data-kdel]").forEach(b => b.onclick = () => tg.showConfirm("Удалить эту продажу?",
    ok => ok && action("/api/kpi", {action: "delete", id: +b.dataset.kdel})));
}
function renderKpiMe() {
  const k = data.kpi_me, box = $("kpi-card");
  const show = !!(k && (k.types.length || k.items.length));
  box.classList.toggle("hidden", !show); if (!show) return;
  const T = {cur: sx("cur"), paid: sx("kpi_paid"), wait: sx("kpi_wait"), empty: sx("kpi_empty"), exp: sx("kpi_exp"),
             paidm: sx("kpi_paidm"), sales: sx("kpi_sales")};
  box.innerHTML = `<div class="head"><h3>📈 ${sx("kpi_title")}</h3></div>${kpiTiles(k, T)}
    ${k.expected ? `<div class="hint" style="font-size:13px;margin:-2px 0 8px">${sx("kpi_soon")}</div>` : ""}
    ${kpiRowsHtml(k, false, T)}`;
}
/* Сотрудник с правом ставить задачи всем (TASK_ASSIGNERS) */
let asSel = new Set();
function renderAssign() {
  const list = data.assign_team, box = $("assign-card");
  box.classList.toggle("hidden", !list); if (!list) return;
  const uz = meLang() === "uz";
  $("as-title").textContent = uz ? "📌 Xodimlarga vazifa berish" : "📌 Поставить задачу сотрудникам";
  $("as-text").placeholder = uz ? "Vazifa matni…" : "Что нужно сделать?";
  const all = list.length && list.every(e => asSel.has(e.id));
  $("as-users").innerHTML = `<button data-asu="all" class="${all ? "on" : ""}">${uz ? "Hammaga" : "Всем"}</button>` +
    list.map(e => `<button data-asu="${e.id}" class="${asSel.has(e.id) ? "on" : ""}">${esc(e.name)}</button>`).join("");
  document.querySelectorAll("[data-asu]").forEach(b => b.onclick = () => {
    if (b.dataset.asu === "all") { if (all) asSel.clear(); else list.forEach(e => asSel.add(e.id)); }
    else { const id = +b.dataset.asu; asSel.has(id) ? asSel.delete(id) : asSel.add(id); }
    renderAssign();
  });
}
$("as-add").onclick = () => {
  const title = $("as-text").value.trim(), uz = meLang() === "uz";
  if (!asSel.size) return toast(uz ? "Kimga — xodimni tanlang" : "Выберите, кому");
  if (!title) return toast(uz ? "Vazifani yozing" : "Напишите задачу");
  action("/api/add_task", {user_ids: [...asSel], title}).then(() => { $("as-text").value = ""; asSel.clear(); renderAssign(); });
};
/* Штрафы: одна строка на день (опоздания по часам — внутри), пеня — с количеством дней */
function penLine(x) {
  const peni = x.peni ? ` <span style="color:var(--red);font-size:12px">⚡ с пеней · ${x.peni_days} дн. пени</span>` : "";
  return `<div class="pen pen-act"><div class="tt"><span style="color:var(--red)">🔴 ${x.date}</span> · ${esc(x.reason)}${x.amount ? ` · <b>${esc(x.amount)}</b>` : ""}${peni}</div>
    <div class="pen-btns"><button class="btn btn-main btn-sm" data-paypen="${x.id}">💸 Оплачено</button>
    <button class="btn btn-soft btn-sm" data-delpen="${x.id}">Отменить</button></div></div>`;
}
function penGroups(list) {
  if (!list.length) return `<div class="empty">Активных штрафов нет 👍</div>`;
  const days = {};
  list.forEach(x => { (days[x.day_iso || x.date] = days[x.day_iso || x.date] || []).push(x); });
  return Object.keys(days).sort().reverse().map(k => {
    const g = days[k];
    if (g.length === 1) return penLine(g[0]);
    const sum = g.reduce((a, x) => a + (parseInt(String(x.amount).replace(/\D/g, ""), 10) || 0), 0);
    return `<details class="pen-day"><summary><span style="color:var(--red)">🔴 ${g[0].date}</span> · ${g.length} шт. · <b>${sum.toLocaleString("ru-RU")} сум</b></summary>
      ${g.map(penLine).join("")}</details>`;
  }).join("");
}
/* Свёрнутый блок в карточке сотрудника: заголовок — в строке, содержимое — по нажатию */
function secBox(title, html, open = false) {
  if (!html) return "";
  return `<details class="emp-sec" ${open ? "open" : ""}><summary>${title}</summary>${html}</details>`;
}
/* Ключ блока карточки: дата (для группы штрафов за день) или заголовок — чтобы открытое осталось открытым после обновления */
const detKey = d => { const t = (d.querySelector("summary") || {}).textContent || ""; return (t.match(/\d{2}\.\d{2}/) || [t.trim().slice(0, 60)])[0]; };
let renderedEmp = null;
function renderEmp() {
  const e = data.team.find(x => x.id === empId);
  // та же карточка после действия (отмена штрафа и т.п.) — не сворачивать открытое и не прыгать по экрану
  const sameCard = renderedEmp === empId, prevOpen = new Map([...document.querySelectorAll("#emp-body details")].map(d => [detKey(d), d.open])), y = window.scrollY;
  renderedEmp = empId;
  if (!e) { $("emp-body").innerHTML = `<div class="card empty">Сотрудник не найден</div>`; return; }
  const [lvl] = levelOf(e.total_hours, data.goal), pct = Math.min(100, e.total_hours / data.goal * 100);
  const earn = (data.earnings_team || []).find(x => x.id === e.id);
  if (empTqFor !== empId) { empTq = ""; empTqFor = empId; }
  const tq = empTq.trim().toLowerCase();
  const tasksView = e.tasks.filter(t => !tq || t.title.toLowerCase().includes(tq)).sort((a, b) => (isPin("task", a.id) ? 0 : 1) - (isPin("task", b.id) ? 0 : 1));
  $("emp-body").innerHTML = `
    <div class="card"><div class="member"><div class="ava" style="width:72px;height:72px">${avatar(e.id, e.name, e.ava_v)}</div>
      <div style="flex:1;min-width:0"><div style="display:flex;justify-content:space-between;gap:8px"><b style="font-size:20px">${esc(e.name)}</b><span style="display:flex;gap:8px;align-items:center">${pinBtn("emp", e.id)}<span style="font-size:20px">${e.icon}</span></span></div>
        <div class="hint" style="font-size:13px"><button class="link" id="ec-role" style="font-size:13px;padding:0">${roleIc(e.role)} ${esc(e.role)} ✏️</button> · сегодня: ${esc(e.schedule)}</div>
        <button class="link" id="ec-billz" style="font-size:12.5px;padding:2px 0">🔗 ${(e.billz || []).length ? "В BILLZ: " + e.billz.map(esc).join(", ") + " ✏️" : "Связать с продавцом BILLZ"}</button>
        <div style="font-size:14px;margin-top:2px">${esc(e.status)}${e.late ? ` <span style="color:var(--red)">· опоздание ${e.late}</span>` : ""}</div></div></div>
      <button class="kpi-row" id="ec-role2" style="width:100%;background:none;border:0;border-top:1px solid var(--line);margin-top:10px;color:inherit;cursor:pointer">
        <div class="tt" style="text-align:left">${roleIc(e.role)} Должность: <b>${esc(e.role)}</b></div><span class="link" style="font-size:13px">Изменить ›</span></button>
      <button class="kpi-row" id="ec-link" style="width:100%;background:none;border:0;border-top:1px solid var(--line);color:inherit;cursor:pointer">
        <div class="tt" style="text-align:left;min-width:0">🔗 Ссылка для клиентов: ${e.client_link ? `<b style="word-break:break-all">${esc(e.client_link.replace(/^https:\/\//, ""))}</b>` : `<span class="hint">не указана</span>`}</div>
        <span class="link" style="font-size:13px;flex:none">${e.client_link ? "Изменить" : "Добавить"} ›</span></button>
      ${e.on_site_since ? `<button class="btn btn-soft" style="width:100%;margin-top:12px" id="ec-out">🚪 Закончить смену за сотрудника</button>` : ""}
      <div class="bar mini-bar" style="margin-top:12px"><div style="width:${pct}%"></div></div>
      <div class="hint" style="font-size:13px;margin-top:6px"><span class="rank-sm">${lvl.icon()}</span> ${esc(lvl.name)} · ${num(e.total_hours)} / ${num(data.goal)} ч</div></div>
    <div class="menu-grid" style="margin-bottom:14px">
      <button class="card" id="ec-task"><span>📌</span>Задача</button>
      <button class="card" id="ec-week"><span>🗓</span>График</button>
      <button class="card" id="ec-fine"><span>🔴</span>Штраф</button>
      <button class="card" id="ec-earn"><span>💵</span>Foyda${earn ? `<div class="hint" style="font-size:12px;font-weight:600">${money0(earn.total, "сум")}</div>` : ""}</button>
      <button class="card" id="ec-rest" style="grid-column:1/-1"><span>🌴</span>Отдых<div class="hint" style="font-size:12px;font-weight:600">${(e.rest_stats || {}).month_days || 0} в этом месяце · штрафов отменено: ${(e.rest_stats || {}).month_fines || 0}</div></button></div>
    ${secBox("🗓 График на неделю", `<div class="card"><div class="head"><h3>🗓 График на неделю</h3><button class="link" id="ec-week2">Изменить</button></div>${weekChips(e.week, data.today_wd)}</div>`)}
    ${secBox("👥 Команда", teamCardAdmin(e))}
    ${secBox("📦 Упаковка", packCardAdmin(e))}
    ${secBox("🧾 Касса · KPI", kpiCardAdmin(e))}
    ${secBox("✉️ Сообщение в бот", dmCard("staff", e.id, ""))}
    ${secBox("📋 Задачи", `<div class="card"><div class="head"><h3>📋 Задачи</h3><span class="hint" style="font-size:13px">${e.tasks.length}</span></div>
      <input id="ec-tq" placeholder="🔍 Поиск задачи" value="${esc(empTq)}" style="margin-bottom:8px">
      ${tasksView.length ? tasksView.map(t => `<div class="task"><div class="tt">${t.repeat ? "🔁" : t.self ? "✍️" : "📌"} ${esc(t.title)}${t.self ? ` <span class="hint" style="font-size:11.5px">(сам себе)</span>` : ""}${t.due
          ? `<div style="font-size:12px" class="hint">📅 на ${t.due}</div>`
          : t.status === "review" ? `<div style="font-size:12px;color:var(--orange)">⏳ ждёт вашей проверки</div>` : ""}${t.pen && !t.pen_done ? `<div style="font-size:12px;color:var(--red)">🔴 штраф ${t.pen === "peni" ? "с пени" : "без пени"}${t.pen_amount ? " · " + esc(t.pen_amount) : ""}</div>` : ""}</div>
        ${t.status === "review" && !t.due ? `<button class="btn btn-main btn-sm" data-review="${t.id}" data-act="ok">✅</button>
        <button class="btn btn-soft btn-sm" data-review="${t.id}" data-act="back">↩️</button>` : ""}
        ${pinBtn("task", t.id)}
        ${t.pen_done ? "" : `<button class="btn btn-soft btn-sm" data-tpen="${t.id}" data-tk="${t.pen || ""}" data-ta="${esc(t.pen_amount || "")}" title="Штраф за задачу">⚠️</button>`}
        ${t.due ? "" : `<button class="btn btn-soft btn-sm" data-review="${t.id}" data-act="later" title="На завтра">📅</button>`}
        ${t.status === "review" ? "" : `<button class="btn btn-soft btn-sm" data-del="${t.id}">✕</button>`}</div>`).join("") : `<div class="empty">Открытых задач нет</div>`}
      ${(e.recurring || []).length ? `<div class="hint" style="font-size:12.5px;margin-top:8px">🔁 Повторяющиеся:</div>` +
        e.recurring.map(r => `<div class="task"><div class="tt">🔁 ${esc(r.title)}<div style="font-size:12px" class="hint">${esc(r.when)}</div></div>
          <button class="btn btn-soft btn-sm" data-stoprep="${r.id}" title="Остановить повтор">✕</button></div>`).join("") : ""}</div>`, true)}
    ${secBox("🔴 Штрафы", `<div class="card"><div class="head"><h3>🔴 Штрафы</h3></div>
      <div class="pen-stats three">
        <div><b style="color:${e.penalties_active ? "var(--red)" : "var(--green)"}">${e.penalties_active || 0}</b><span>активные</span></div>
        <div><b>${e.penalties_month}</b><span>за месяц</span></div><div><b>${e.penalties_total}</b><span>за всё время</span></div></div>
      ${penGroups(e.penalties.filter(x => !x.paid))}
      ${(e.penalties_history || []).length ? `<details class="pen-hist"><summary>📜 История штрафов (${e.penalties_history.length}) ›</summary>
        ${e.penalties_history.map(x => `<div class="pen ${x.paid ? "paid" : ""}"><div class="tt">${x.paid ? "✅" : "🔴"} ${x.date} · ${esc(x.reason)}${x.amount ? ` · <b>${esc(x.amount)}</b>` : ""}</div>
          ${x.paid ? `<span class="pen-tag">оплачен ${x.paid_at}</span>` : `<span class="pen-tag" style="color:var(--red)">не оплачен</span>`}</div>`).join("")}</details>` : ""}</div>`)}`;
  $("ec-week").onclick = $("ec-week2").onclick = () => openWeek(e.id);
  bindKpiAdmin(e);
  bindPackAdmin(e);
  $("ec-role").onclick = $("ec-role2").onclick = () => roleSheet(e);
  $("ec-link").onclick = () => linkSheet(e);
  $("ec-team").onclick = () => teamSheet(e);
  document.querySelectorAll("#emp-body [data-emp]").forEach(b => b.onclick = () => { empId = +b.dataset.emp; renderEmp(); window.scrollTo(0, 0); });
  $("ec-billz").onclick = () => billzPick(e.id, e.name);
  bindDm("staff");
  if ($("ec-out")) $("ec-out").onclick = () => {
    const now = new Date(), p2 = n => String(n).padStart(2, "0"), cur = `${p2(now.getHours())}:${p2(now.getMinutes())}`;
    invSheet(`<h3>🚪 Закончить смену — ${esc(e.name)}</h3>
      <div class="hint" style="font-size:13px;margin:-6px 0 10px">На месте с ${e.on_site_since.slice(11, 16)}. Забыл(а) нажать «Ушёл» — отметьте уход сами.
        Задачи не проверяются, штраф за ранний уход не ставится. Сотруднику придёт уведомление.</div>
      <div class="kpi-seg" id="eo-q"><button data-t="" class="on">Сейчас</button>${["18:00", "19:00", "20:00"].filter(t => t > e.on_site_since.slice(11, 16) && t <= cur)
        .map(t => `<button data-t="${t}">${t}</button>`).join("")}</div>
      <div class="f-lbl">или своё время ухода</div><input type="time" id="eo-time" max="${cur}">
      ${sheetBtns("Закончить смену")}`);
    let tm = "";
    document.querySelectorAll("#eo-q [data-t]").forEach(b => b.onclick = () => { tm = b.dataset.t; $("eo-time").value = "";
      document.querySelectorAll("#eo-q [data-t]").forEach(x => x.classList.toggle("on", x === b)); });
    $("eo-time").onchange = () => { tm = $("eo-time").value; document.querySelectorAll("#eo-q [data-t]").forEach(x => x.classList.remove("on")); };
    $("is-cancel").onclick = invSheetClose;
    $("is-ok").onclick = () => { const time = tm; invSheetClose(); action("/api/admin_checkout", {user_id: e.id, time}); };
  };
  $("ec-earn").onclick = () => earnSheet(e.id);
  $("ec-rest").onclick = () => restSheet(e);
  $("ec-task").onclick = () => {
    invSheet(`<h3>📌 Задача — ${esc(e.name)}</h3><input id="ek-t" maxlength="500" placeholder="Что нужно сделать?">
      <div class="quick" id="ek-rep" style="margin:0 0 10px"><button data-r="once" class="on">Один раз</button><button data-r="daily">🔁 Каждый день</button><button data-r="weekly">🔁 Каждую неделю</button></div>
      <select id="ek-wd" class="hidden">${["понедельникам", "вторникам", "средам", "четвергам", "пятницам", "субботам", "воскресеньям"].map((d, i) => `<option value="${i}">по ${d}</option>`).join("")}</select>
      ${penBlock("ek-pen", "", "")}${sheetBtns("Поставить")}`);
    let rep = "once"; const pb = penBind("ek-pen");
    document.querySelectorAll("#ek-rep [data-r]").forEach(b => b.onclick = () => { rep = b.dataset.r;
      document.querySelectorAll("#ek-rep [data-r]").forEach(x => x.classList.toggle("on", x === b)); $("ek-wd").classList.toggle("hidden", rep !== "weekly"); });
    $("is-cancel").onclick = invSheetClose;
    $("is-ok").onclick = () => { const title = $("ek-t").value.trim(); if (!title) return toast("Введите задачу");
      const body = {user_ids: [e.id], title, repeat: rep, pen: pb()}; if (rep === "weekly") body.weekday = +$("ek-wd").value;
      invSheetClose(); action("/api/add_task", body); };
  };
  $("ec-fine").onclick = () => {
    invSheet(`<h3>🔴 Штраф — ${esc(e.name)}</h3>
      <div class="kpi-seg" id="efn-kind" style="margin-bottom:10px"><button data-k="0" class="on">Без пени</button><button data-k="1">С пеней</button></div>
      <div class="hint" id="efn-hint" style="font-size:12.5px;margin:-4px 0 10px">Без пени: сумма фиксирована.</div>
      <input id="efn-amount" maxlength="50" placeholder="Сумма, например 50 000 сум (можно пусто)">
      <input id="efn-reason" maxlength="300" placeholder="Причина">${sheetBtns("Выписать")}`);
    let peni = false;
    document.querySelectorAll("#efn-kind [data-k]").forEach(b => b.onclick = () => {
      peni = b.dataset.k === "1";
      document.querySelectorAll("#efn-kind [data-k]").forEach(x => x.classList.toggle("on", x === b));
      $("efn-hint").textContent = peni ? "С пеней: со следующего дня сумма растёт на 10% в сутки (сложный процент), пока не оплачен." : "Без пени: сумма фиксирована.";
    });
    $("is-cancel").onclick = invSheetClose;
    $("is-ok").onclick = () => { const reason = $("efn-reason").value.trim(); if (!reason) return toast("Укажите причину");
      const amount = $("efn-amount").value.trim(); invSheetClose(); action("/api/add_penalty", {user_id: e.id, reason, amount, peni}); };
  };
  document.querySelectorAll("#emp-body [data-review]").forEach(b => b.onclick = () =>
    action("/api/task_review", {id: +b.dataset.review, action: b.dataset.act}));
  document.querySelectorAll("#emp-body [data-paypen]").forEach(b => b.onclick = () =>
    tg.showConfirm("Отметить штраф как оплаченный?", ok => ok && action("/api/pay_penalty", {id: +b.dataset.paypen})));
  document.querySelectorAll("#emp-body [data-delpen]").forEach(b => b.onclick = () =>
    tg.showConfirm("Отменить штраф?", ok => ok && action("/api/delete_penalty", {id: +b.dataset.delpen})));
  document.querySelectorAll("#emp-body [data-tpen]").forEach(b => b.onclick = () => taskPenSheet(+b.dataset.tpen, b.dataset.tk, b.dataset.ta));
  bindPins($("emp-body"));
  if ($("ec-tq")) $("ec-tq").oninput = ev => { empTq = ev.target.value; renderEmp(); const el = $("ec-tq"); el.focus(); el.setSelectionRange(el.value.length, el.value.length); };
  if (sameCard) {
    document.querySelectorAll("#emp-body details").forEach(d => { const k = detKey(d); if (prevOpen.has(k)) d.open = prevOpen.get(k); });
    window.scrollTo(0, y);
  }
  document.querySelectorAll("#emp-body [data-del]").forEach(b => b.onclick = () =>
    tg.showConfirm("Удалить задачу?", ok => ok && action("/api/delete_task", {id: +b.dataset.del})));
  document.querySelectorAll("#emp-body [data-stoprep]").forEach(b => b.onclick = () =>
    tg.showConfirm("Остановить повтор? Новые задачи перестанут появляться (уже созданные останутся).",
      ok => ok && action("/api/stop_recurring", {id: +b.dataset.stoprep})));
}

/* ---------- инвестиции ---------- */
const INV_STATUS = {pending: "⏳ ждёт", active: "📈 работает", rating: "⏳ ждёт оценки", matured: "🎉 к выплате",
                    paid: "✔️ выплачена", withdrawn: "↩️ капитал возвращён", rejected: "отклонена"};
const sum = n => Math.round(Number(n || 0)).toLocaleString("ru-RU") + " " + ((data && data.invest_cfg && data.invest_cfg.currency) || "");
const pc = x => (Math.round(x * 100) / 100).toLocaleString("ru-RU") + "%";
const daysWord = n => n + " " + plural(n, "день", "дня", "дней");
const LVL = () => Object.fromEntries(data.invest_cfg.levels.map(l => [l.key, l]));
const lvlTag = k => { const l = LVL()[k]; return l ? `${l.emoji} ${l.title.toLowerCase()}` : "—"; };
function invTiles(items) {
  return `<div class="inv-tiles">${items.map(([v, label, color]) =>
    `<div><b style="${color ? "color:" + color : ""}">${typeof v === "string" ? v : sum(v)}</b><span>${label}</span></div>`).join("")}</div>`;
}
function invItem(r, admin) {
  let sub = "", act = "", months = "";
  if (r.status === "pending") {
    sub = `<span>подана ${r.created} · на ${r.months} мес.</span><span>ожидаемая прибыль ${sum(r.min_total)} – ${sum(r.max_total)}</span>`;
    act = admin ? `<div class="inv-act"><button class="btn btn-main btn-sm" data-inv-ok="${r.id}">✅ Деньги получил</button>
                   <button class="btn btn-soft btn-sm" data-inv-no="${r.id}">✕ Отклонить</button></div>`
                : `<div class="inv-act"><button class="btn btn-soft btn-sm" data-inv-cancel="${r.id}">Отменить заявку</button></div>`;
  } else if (["active", "rating", "matured"].includes(r.status)) {
    sub = `<span>${r.start} → ${r.end}</span><span style="color:var(--green)">прибыль +${sum(r.accrued)}</span>`;
    if (r.status === "active") sub += `<span style="width:100%">ещё ${daysWord(r.days_left)} · ожидается в конце: ${sum(r.amount + r.min_total)} – ${sum(r.amount + r.max_total)}</span>`;
    else if (r.status === "rating") sub += `<span style="width:100%;color:var(--orange)">Срок закончился — ждём оценку последнего месяца</span>`;
    else sub += `<span style="width:100%;color:var(--green)">Срок закончился — к выплате <b>${sum(r.payout)}</b></span>`;
    if (admin && r.status === "matured")
      act = `<div class="inv-act"><button class="btn btn-main btn-sm" data-inv-paid="${r.id}">💸 Выплачено ${sum(r.payout)}</button></div>`;
    if (r.early) {
      sub += `<span style="width:100%;color:var(--orange)">↩️ Заявка на досрочный выход: вернуть капитал ${sum(r.amount)}, доля прибыли +${sum(r.accrued)} не выплачивается</span>`;
      if (r.early_info) sub += `<span style="width:100%;color:var(--text);line-height:1.5">👤 ${esc(r.early_info.name)}<br>📞 ${esc(r.early_info.phone)}<br>💳 ${esc(r.early_info.requisites)}</span>`;
      act = admin ? `<div class="inv-act"><button class="btn btn-main btn-sm" data-early-ok="${r.id}" data-amount="${r.amount}" data-name="${esc(r.name)}">✅ Вернуть капитал ${sum(r.amount)}</button>
                     <button class="btn btn-soft btn-sm" data-early-no="${r.id}">✕ Отклонить</button></div>`
                  : `<div class="inv-act"><button class="btn btn-soft btn-sm" data-early-cancel="${r.id}">Передумал — оставить инвестицию</button></div>`;
    } else if (!admin && r.status === "active") {
      act = `<div class="inv-act"><button class="btn btn-soft btn-sm" data-early="${r.id}" data-amount="${r.amount}" data-accrued="${r.accrued}">↩️ Досрочный выход</button></div>`;
    }
    if (r.months_list.length) months = `<details class="inv-months"><summary>Доля прибыли по месяцам</summary><div class="mchips">${
      r.months_list.map(m => `<span>${esc(m.title.split(" ")[0].slice(0, 3).toLowerCase())}${m.share < 100 ? " (неполн.)" : ""} ${
        m.level ? LVL()[m.level].emoji + " +" + sum(m.earned) : "⏳"}</span>`).join("")}</div></details>`;
  } else if (r.status === "withdrawn") {
    sub = `<span>${r.start} → ${r.end}</span><span>досрочный выход · возвращено ${sum(r.payout)}${r.pay_method_title ? " · " + r.pay_method_title : ""}</span>`;
  } else if (r.status === "paid") {
    sub = `<span>${r.start} → ${r.end}</span><span>доля прибыли ${sum(r.accrued)}</span>`;
  } else {
    sub = `<span>${r.created}</span>`;
  }
  const bar = ["active", "rating", "matured"].includes(r.status)
    ? `<div class="bar mini-bar"><div style="width:${r.progress}%"></div></div>` : "";
  return `<div class="inv"><div class="inv-top"><b>${admin ? esc(r.name) + " · " : ""}${sum(r.amount)}</b>
    <span class="chip ${r.status}">${INV_STATUS[r.status] || r.status}</span></div>
    ${bar}<div class="inv-sub hint">${sub}</div>${months}${act}</div>`;
}
function bindInvest() {
  document.querySelectorAll("[data-inv-ok]").forEach(b => b.onclick = () =>
    tg.showConfirm("Подтвердить, что деньги получены? С сегодняшнего дня капитал работает в товаре.",
      ok => ok && action("/api/invest_decide", {id: +b.dataset.invOk, approve: true})));
  document.querySelectorAll("[data-inv-no]").forEach(b => b.onclick = () =>
    tg.showConfirm("Отклонить заявку?", ok => ok && action("/api/invest_decide", {id: +b.dataset.invNo, approve: false})));
  document.querySelectorAll("[data-inv-paid]").forEach(b => b.onclick = () =>
    tg.showConfirm("Отметить инвестицию как выплаченную?", ok => ok && action("/api/invest_paid", {id: +b.dataset.invPaid})));
  document.querySelectorAll("[data-inv-cancel]").forEach(b => b.onclick = () =>
    tg.showConfirm("Отменить заявку на инвестицию?", ok => ok && action("/api/invest_cancel", {id: +b.dataset.invCancel})));
  document.querySelectorAll("[data-early]").forEach(b => b.onclick = () => earlyForm(b.dataset));
  document.querySelectorAll("[data-acc-ok]").forEach(b => b.onclick = () =>
    tg.showConfirm("Открыть сотруднику доступ к инвестициям?", ok => ok && action("/api/invest_access_decide", {user_id: +b.dataset.accOk, approve: true})));
  document.querySelectorAll("[data-acc-no]").forEach(b => b.onclick = () =>
    tg.showConfirm("Отклонить заявку на участие?", ok => ok && action("/api/invest_access_decide", {user_id: +b.dataset.accNo, approve: false})));
  document.querySelectorAll("[data-early-cancel]").forEach(b => b.onclick = () =>
    action("/api/invest_early", {id: +b.dataset.earlyCancel, cancel: true}));
  document.querySelectorAll("[data-early-ok]").forEach(b => b.onclick = () => payForm(b.dataset));
  document.querySelectorAll("[data-early-no]").forEach(b => b.onclick = () =>
    tg.showConfirm("Отклонить досрочный выход? Инвестиция продолжит работать.",
      ok => ok && action("/api/invest_early_decide", {id: +b.dataset.earlyNo, approve: false})));
  document.querySelectorAll("[data-lvl]").forEach(b => b.onclick = () => {
    const [month, level] = b.dataset.lvl.split("|");
    if (b.classList.contains("on")) return;
    tg.showConfirm(`${b.dataset.title}: ${lvlTag(level)} месяц?`, ok => ok && action("/api/invest_rate", {month, level}));
  });
}

/* ---------- формы досрочного выхода ---------- */
/* Фоновое обновление (раз в 30 с) — только когда человек ничего не делает: не открыто окно, не печатает,
   и последнюю минуту не было нажатий — иначе формы сбрасывались и кабинет «перескакивал». */
let lastTouch = Date.now();
["pointerdown", "keydown", "input", "touchstart", "scroll"].forEach(ev => document.addEventListener(ev, () => { lastTouch = Date.now(); }, true));
function bgLoad() {
  const a = document.activeElement, typing = a && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName);
  const sheet = !$("inv-sheet-bg").classList.contains("hidden");
  const unsaved = [...document.querySelectorAll("textarea, input[type=text], input:not([type])")].some(el => el.offsetParent && el.value && !el.readOnly && el.defaultValue !== el.value);
  if (typing || sheet || unsaved || Date.now() - lastTouch < 60000 || document.hidden) return;
  load();
}
function invSheet(html) { $("inv-sheet").innerHTML = html; $("inv-sheet-bg").classList.remove("hidden"); }
function invSheetClose() { $("inv-sheet-bg").classList.add("hidden"); $("inv-sheet").innerHTML = ""; if (typeof earnOpen !== "undefined") earnOpen = null; }
$("inv-sheet-bg").onclick = ev => { if (ev.target.id === "inv-sheet-bg") invSheetClose(); };
/* Штраф, привязанный к задаче: «без пени» / «с пени» — выпишется, если задачу вернули как невыполненную */
const penBlock = (id, kind, amount) => `<div class="quick" id="${id}-k" style="margin:0 0 8px">
  <button data-k="" class="${!kind ? "on" : ""}">Без штрафа</button><button data-k="nopeni" class="${kind === "nopeni" ? "on" : ""}">Без пени</button><button data-k="peni" class="${kind === "peni" ? "on" : ""}">С пени</button></div>
  <input id="${id}-a" inputmode="numeric" placeholder="Сумма штрафа, сум" value="${esc(amount || "")}" class="${kind ? "" : "hidden"}" style="margin-bottom:10px">`;
function penBind(id) {
  const on = document.querySelector(`#${id}-k .on`); let kind = on ? on.dataset.k : "";
  document.querySelectorAll(`#${id}-k [data-k]`).forEach(b => b.onclick = () => { kind = b.dataset.k;
    document.querySelectorAll(`#${id}-k [data-k]`).forEach(x => x.classList.toggle("on", x === b)); $(`${id}-a`).classList.toggle("hidden", !kind); });
  return () => ({kind, amount: kind ? $(`${id}-a`).value.trim() : ""});
}
function taskPenSheet(id, kind, amount) {
  invSheet(`<h3>⚠️ Штраф за задачу</h3><div class="hint" style="font-size:12.5px;margin:-6px 0 10px">Выпишется, если задачу вернуть как невыполненную. Один раз.</div>${penBlock("tp", kind, amount)}${sheetBtns("Сохранить")}`);
  const pb = penBind("tp");
  $("is-cancel").onclick = invSheetClose;
  $("is-ok").onclick = () => { const p = pb(); invSheetClose(); action("/api/task_penalty", {id, kind: p.kind, amount: p.amount}); };
}
/* Закрепить сверху — личное для руководителя (📌 — закрепить, 📍 — уже закреплено) */
const isPin = (k, id) => !!(data && data.pins && (data.pins[k] || []).includes(id));
const pinBtn = (k, id) => `<button class="btn btn-soft btn-sm" data-pin="${k}:${id}" title="${isPin(k, id) ? "Открепить" : "Закрепить сверху"}">${isPin(k, id) ? "📍" : "📌"}</button>`;
function bindPins(root) { (root || document).querySelectorAll("[data-pin]").forEach(b => b.onclick = ev => {
  ev.stopPropagation(); ev.preventDefault(); const [k, id] = b.dataset.pin.split(":"); action("/api/pin", {kind: k, id: +id}); }); }
let teamQ = "", empTq = "", empTqFor = null, projQ = "";
const sheetBtns = ok => `<div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:6px">
  <button class="btn btn-soft" id="is-cancel">Отмена</button><button class="btn btn-main" id="is-ok">${ok}</button></div>`;

function earlyForm(d) {
  invSheet(`<h3>↩️ Досрочный выход из инвестиции</h3>
    <div class="inv-calc">Вам вернут капитал <b>${sum(d.amount)}</b>.<br>
      <span style="color:var(--orange)">Доля прибыли +${sum(d.accrued)} не выплачивается.</span></div>
    <input id="ef-name" placeholder="ФИО полностью" maxlength="100" value="${esc((data.profile && data.profile.name) || "")}">
    <input id="ef-phone" placeholder="Телефон, например +998 90 123 45 67" inputmode="tel" maxlength="30">
    <textarea id="ef-req" rows="3" maxlength="300" placeholder="Реквизиты: номер карты (Uzcard / Humo) или банк и счёт"></textarea>
    ${sheetBtns("Отправить заявку")}`);
  $("is-cancel").onclick = invSheetClose;
  $("is-ok").onclick = () => {
    const name = $("ef-name").value.trim(), phone = $("ef-phone").value.trim(), requisites = $("ef-req").value.trim();
    if (name.length < 3) return toast("Укажите ФИО полностью");
    const digits = phone.replace(/\D/g, "");
    if (digits.length < 9 || digits.length > 15) return toast("Укажите номер телефона");
    if (requisites.length < 4) return toast("Укажите реквизиты");
    invSheetClose();
    action("/api/invest_early", {id: +d.early, name, phone, requisites});
  };
}

/* Сжать фото-отчёт (чек) до 1600 px по большей стороне, JPEG */
function reportJpeg(file) {
  return new Promise((ok, fail) => {
    const img = new Image();
    img.onload = () => {
      const k = Math.min(1, 1600 / Math.max(img.width, img.height));
      const c = document.createElement("canvas"); c.width = Math.round(img.width * k); c.height = Math.round(img.height * k);
      c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
      URL.revokeObjectURL(img.src);
      ok(c.toDataURL("image/jpeg", 0.85));
    };
    img.onerror = () => fail(new Error("Не удалось открыть фото"));
    img.src = URL.createObjectURL(file);
  });
}
function payForm(d) {
  let method = null, photo = null;
  invSheet(`<h3>💸 Возврат капитала (досрочный выход)</h3>
    <div class="hint" style="margin:-8px 0 12px">${d.name} · ${sum(d.amount)}</div>
    <div class="hint" style="font-size:13px;margin-bottom:6px">1. Как оплатили?</div>
    <div class="lvl-btns" style="margin:0 0 14px;grid-template-columns:1fr 1fr"><button data-m="online">💳 Онлайн<span>перевод на карту</span></button>
      <button data-m="offline">💵 Офлайн<span>наличными</span></button></div>
    <div class="hint" style="font-size:13px;margin-bottom:6px">2. Фото-отчёт <span id="pf-hint"></span></div>
    <label class="btn btn-soft" style="display:block;text-align:center;margin-bottom:10px">📷 Выбрать фото
      <input type="file" id="pf-file" accept="image/*" hidden></label>
    <img id="pf-prev" class="hidden" style="width:100%;max-height:260px;object-fit:contain;border-radius:12px;margin-bottom:10px;background:var(--card2)">
    ${sheetBtns("Подтвердить выплату")}`);
  document.querySelectorAll("#inv-sheet [data-m]").forEach(b => b.onclick = () => {
    method = b.dataset.m;
    document.querySelectorAll("#inv-sheet [data-m]").forEach(x => x.classList.toggle("on", x === b));
    $("pf-hint").textContent = method === "online" ? "— чек / скриншот перевода" : "— фото передачи денег";
  });
  $("pf-file").onchange = async ev => {
    const f = ev.target.files[0]; if (!f) return;
    try { photo = await reportJpeg(f); $("pf-prev").src = photo; $("pf-prev").classList.remove("hidden"); }
    catch (e) { toast(e.message); }
  };
  $("is-cancel").onclick = invSheetClose;
  $("is-ok").onclick = () => {
    if (!method) return toast("Выберите: онлайн или офлайн");
    if (!photo) return toast("Прикрепите фото-отчёт");
    invSheetClose();
    toast("Отправляю…");
    action("/api/invest_early_decide", {id: +d.earlyOk, approve: true, method, image: photo});
  };
}

const invAmount = () => +($("inv-amount").value.replace(/\D/g, "")) || 0;
function addMonths(d, m) {
  const r = new Date(d.getFullYear(), d.getMonth() + m, 1);
  r.setDate(Math.min(d.getDate(), new Date(r.getFullYear(), r.getMonth() + 1, 0).getDate()));
  return r;
}
function renderInvCalc() {
  const cfg = data.invest_cfg, a = invAmount();
  if (!a) { $("inv-calc").innerHTML = `Сумма от ${sum(cfg.min)} до ${sum(cfg.max)}`; return; }
  const lo = a * cfg.annual_min / 100 * cfg.term / 12, hi = a * cfg.annual_max / 100 * cfg.term / 12;
  const end = addMonths(new Date(), cfg.term).toLocaleDateString("ru-RU");
  $("inv-calc").innerHTML = `Ожидаемая доля прибыли за ${cfg.term} мес.: <b>+${sum(lo)} – ${sum(hi)}</b><br>
    Ожидается к выплате: <b>${sum(a + lo)} – ${sum(a + hi)}</b> · примерно ${end}<br>
    <span class="hint" style="font-size:12.5px">Прибыль зависит от продаж и не гарантируется</span>` +
    (a < cfg.min ? `<br><span style="color:var(--orange)">Мин. сумма — ${sum(cfg.min)}</span>` : "") +
    (a > cfg.max ? `<br><span style="color:var(--orange)">Макс. сумма — ${sum(cfg.max)}</span>` : "");
}
function setFolderSub(html) { $("inv-folder-sub").innerHTML = html; $("inv-folder-sub-own").innerHTML = html; }
function renderInvestMe() {
  const m = data.invest, cfg = data.invest_cfg;
  const has = m.access === "approved";
  $("inv-access").classList.toggle("hidden", has);
  $("inv-main").classList.toggle("hidden", !has);
  if (!has) {
    $("inv-access-body").innerHTML = `<div class="hint" style="font-size:13.5px;line-height:1.5;margin-bottom:12px">
      Инвестиции в товар компании открываются по заявке. Ваш капитал работает в товаре, а вы получаете долю прибыли от продаж
      (это не вклад и не проценты). Оставьте заявку — руководитель рассмотрит её и откроет доступ.</div>` +
      (m.access === "pending" ? `<div class="inv-calc" style="color:var(--orange)">⏳ Заявка на рассмотрении у руководителя</div>`
       : m.access === "rejected" ? `<div class="inv-calc">Прошлая заявка отклонена — можно подать снова.</div>` : "");
    $("inv-access-form").classList.toggle("hidden", m.access === "pending");
    setFolderSub(m.access === "pending" ? "⏳ Заявка на участие на рассмотрении" : "🙋 Участие по заявке — подайте заявку");
    $("inv-page-sub").textContent = `Инвестиции в товар · по заявке`;
    return;
  }
  const live = m.items.filter(r => ["active", "rating", "matured"].includes(r.status));
  const hist = cfg.history.slice(0, 6);
  $("inv-me").innerHTML = (live.length ? invTiles([[m.invested, "вложено"], ["+" + sum(m.accrued), "доля прибыли", "var(--green)"],
      [m.payout, "капитал + прибыль"]]) : "")
    + (m.items.length ? m.items.slice(0, 10).map(r => invItem(r, false)).join("")
       : `<div class="empty">Инвестируйте в товар компании на ${cfg.term} мес. и получайте долю прибыли от продаж 📈</div>`)
    + (hist.length ? `<div class="inv-h">Как прошли месяцы</div><div class="mchips">${hist.map(h =>
        `<span>${esc(h.title.toLowerCase())} ${lvlTag(h.level)}</span>`).join("")}</div>` : "")
    + (m.earned ? `<div class="hint" style="font-size:13px;margin-top:8px">Всего получено прибыли: <b style="color:var(--green)">${sum(m.earned)}</b></div>` : "");
  $("inv-rules").innerHTML = `Это не вклад и не проценты: ваш капитал работает в товаре компании, а вы получаете долю прибыли от продаж. ` +
    `Каждый месяц руководитель подводит итог продаж — ${cfg.levels.map(l => `${l.emoji} ${l.title.toLowerCase()}`).join(", ")} месяц — от него зависит ваша доля прибыли.<br>` +
    `Деньги передаются руководителю лично, капитал начинает работать со дня подтверждения. Через ${cfg.term} мес. вы получаете капитал и долю прибыли. ` +
    `Досрочный выход — по заявке: возвращается только капитал, доля прибыли не выплачивается.`;
  const pend = m.items.some(r => r.status === "pending"), ready = m.items.some(r => r.status === "matured");
  setFolderSub(live.length
    ? `Вложено ${sum(m.invested)} · <span style="color:var(--green)">+${sum(m.accrued)}</span>${ready ? " · 🎉 к выплате" : ""}`
    : pend ? "⏳ Заявка ждёт руководителя" : `Инвестиции в товар · доля прибыли от продаж`);
  $("inv-page-sub").textContent = `Инвестиция в товар на ${cfg.term} мес. · доля прибыли зависит от итогов продаж каждого месяца`;
  renderInvCalc();
  bindInvest();
}
$("inv-amount").oninput = () => {
  const a = invAmount();
  $("inv-amount").value = a ? a.toLocaleString("ru-RU") : "";
  renderInvCalc();
};
$("ia-plan").oninput = () => { const a = +$("ia-plan").value.replace(/\D/g, "") || 0; $("ia-plan").value = a ? a.toLocaleString("ru-RU") : ""; };
$("ia-send").onclick = () => {
  const plan = $("ia-plan").value.trim(), note = $("ia-note").value.trim();
  tg.showConfirm("Отправить заявку на участие в инвестициях?", ok => ok &&
    action("/api/invest_access", {plan: plan ? plan + " " + data.invest_cfg.currency : "", note})
      .then(() => { $("ia-plan").value = ""; $("ia-note").value = ""; }));
};
$("inv-send").onclick = () => {
  const a = invAmount(), cfg = data.invest_cfg;
  if (!a) return toast("Введите сумму");
  tg.showConfirm(`Инвестировать ${sum(a)} в товар на ${cfg.term} мес.?`, ok => ok &&
    action("/api/invest_request", {amount: a}).then(() => {
      if (data.invest.items.some(r => r.status === "pending")) { $("inv-amount").value = ""; $("inv-form").open = false; }
    }));
};
function lvlButtons(month, title, current) {
  return `<div class="lvl-btns">${data.invest_cfg.levels.map(l => `<button class="${l.key === current ? "on" : ""}"
    data-lvl="${month}|${l.key}" data-title="${esc(title)}">${l.emoji} ${esc(l.title)}<span>месяц</span></button>`).join("")}</div>`;
}
function renderInvestAdmin() {
  const o = data.invest_admin;
  const block = (title, rows) => rows.length ? `<div class="inv-h">${title}</div>` + rows.map(r => invItem(r, true)).join("") : "";
  const any = o.pending.length + o.matured.length + o.active.length + o.paid.length + o.access.length;
  let rate = "";
  if (o.to_rate.length) {
    rate = o.to_rate.map(t => `<div class="lvl-row"><b style="color:var(--orange)">⚠️ Оцените: ${esc(t.title.toLowerCase())}</b>
      ${lvlButtons(t.month, t.title, null)}</div>`).join("");
  } else if (o.last_rated) {
    rate = `<div class="lvl-row"><b>${esc(o.last_rated.title)}</b> <span class="hint" style="font-size:12.5px">· можно изменить</span>
      ${lvlButtons(o.last_rated.month, o.last_rated.title, o.last_rated.level)}</div>`;
  }
  if (!o.current.level && !o.to_rate.some(t => t.month === o.current.month))
    rate += `<div class="hint" style="font-size:12.5px;margin-top:6px">📅 ${esc(o.current.title)} можно будет оценить ${o.current.opens}</div>`;
  $("inv-admin").innerHTML = `<div class="inv-calc" style="margin-bottom:12px"><b style="color:var(--text)">📊 Итог месяца</b>${rate}</div>`
    + invTiles([[o.invested, "вложено"], ["+" + sum(o.accrued), "доля прибыли", "var(--green)"],
      [`${sum(o.obligations_min)} –<br>${sum(o.obligations_max)}`, "ожидается к выплате", "var(--orange)"]])
    + (o.access.length ? `<div class="inv-h">🙋 Заявки на участие (${o.access.length})</div>` + o.access.map(x => `
      <div class="inv"><div class="inv-top"><b>${esc(x.name)}</b><span class="chip pending">⏳ ждёт</span></div>
        <div class="inv-sub hint"><span>подана ${x.created}</span>${x.plan_amount ? `<span>планирует: ${esc(x.plan_amount)}</span>` : ""}
          ${x.note ? `<span style="width:100%;color:var(--text)">💬 ${esc(x.note)}</span>` : ""}</div>
        <div class="inv-act"><button class="btn btn-main btn-sm" data-acc-ok="${x.user_id}">✅ Открыть доступ</button>
          <button class="btn btn-soft btn-sm" data-acc-no="${x.user_id}">✕ Отклонить</button></div></div>`).join("") : "")
    + block(`⏳ Ждут подтверждения (${o.pending.length})`, o.pending)
    + block(`↩️ Досрочный выход (${o.early.length})`, o.early)
    + block(`🎉 Пора выплатить — ${sum(o.to_pay_now)}`, o.matured)
    + block(`📈 Работают (${o.active.filter(r => !r.early).length})`, o.active.filter(r => !r.early))
    + block("✔️ Выплачены", o.paid)
    + (any ? "" : `<div class="empty">Инвестиций пока нет</div>`);
  const todo = o.pending.length + o.matured.length + o.to_rate.length + o.early.length + o.access.length;
  $("inv-admin-badge").innerHTML = todo ? `<span class="f-badge">${todo}</span>` : "";
  $("inv-admin-folder-sub").textContent = [
    o.to_rate.length ? "⚠️ оцените месяц" : "",
    o.access.length ? `на участие: ${o.access.length}` : "",
    o.pending.length ? `заявок: ${o.pending.length}` : "",
    o.early.length ? `досрочно: ${o.early.length}` : "",
    o.matured.length ? `к выплате: ${o.matured.length}` : "",
    `вложено ${sum(o.invested)}`].filter(Boolean).join(" · ");
  bindInvest();
}

/* ---------- мои проекты (руководитель) ---------- */
let curProject = null, ntDue = "";
const P = () => data.projects;
const isoDay = add => { const d = new Date(); d.setDate(d.getDate() + add);
  return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0"); };
const projAct = body => action("/api/proj", body);

function ptaskRow(x, withProject) {
  const meta = [];
  if (withProject) meta.push(`📁 ${esc(x.project)}`);
  // 🔁 повторяющаяся: в «Мой день» галочка — только за сегодня; в проекте — выполнить полностью
  const dayMode = x.daily && withProject && !x.done;
  if (x.daily && !x.done) meta.push(`<span class="dl">🔁 каждый день${x.today_done ? " · сегодня ✅" : ""}</span>`);
  if (x.daily && !x.done) {}
  else if (x.due_label) meta.push(`<span class="${x.overdue ? "late" : "dl"}">${x.overdue ? "⏰ просрочено · " : "📅 "}${esc(x.due_label)}</span>`);
  else if (!x.done) meta.push("без даты");
  if (x.note) meta.push("📝 заметка");
  if (dayMode) return `<div class="ptask ${x.today_done ? "done" : ""}">
    <button class="pcheck" data-pday="${x.id}" data-v="${x.today_done ? 0 : 1}">${x.today_done ? "✓" : ""}</button>
    <div class="pbody" data-pedit="${x.id}"><div class="pt">${esc(x.title)}</div>
      <div class="pmeta">${meta.map(m => `<span>${m}</span>`).join("")}</div></div></div>`;
  return `<div class="ptask ${x.done ? "done" : ""}">
    <button class="pcheck" data-pdone="${x.id}" data-v="${x.done ? 0 : 1}">${x.done ? "✓" : ""}</button>
    <div class="pbody" data-pedit="${x.id}"><div class="pt">${esc(x.title)}</div>
      ${meta.length ? `<div class="pmeta">${meta.map(m => `<span>${m}</span>`).join("")}</div>` : ""}</div>
    ${!x.done && !x.daily ? `<div class="pt-acts">${x.due_date !== P().today_iso ? `<button class="btn btn-soft btn-sm take-today" data-ptoday="${x.id}">☀️ На сегодня</button>` : ""}
      <button class="btn btn-soft btn-sm take-today" data-pdaily="${x.id}">🔁 Каждый день</button></div>` : ""}</div>`;
}
function bindPtasks() {
  document.querySelectorAll("[data-pdone]").forEach(b => b.onclick = () => projAct({action: "done", id: +b.dataset.pdone, done: b.dataset.v === "1"}));
  document.querySelectorAll("[data-pedit]").forEach(b => b.onclick = () => editPtask(+b.dataset.pedit));
  document.querySelectorAll("[data-ptoday]").forEach(b => b.onclick = () => projAct({action: "plan", id: +b.dataset.ptoday, when: "today"}));
  document.querySelectorAll("[data-pdaily]").forEach(b => b.onclick = () => projAct({action: "daily", id: +b.dataset.pdaily, on: true}));
  document.querySelectorAll("[data-pday]").forEach(b => b.onclick = () => projAct({action: "day_done", id: +b.dataset.pday, done: b.dataset.v === "1"}));
}
function renderProjects() {
  const o = P(), d = o.day;
  const todo = d.today.length + d.overdue.length;
  $("proj-badge").innerHTML = todo ? `<span class="f-badge">${todo}</span>` : "";
  $("proj-folder-sub").textContent = `${o.projects.length} ${plural(o.projects.length, "проект", "проекта", "проектов")}` +
    ` · на сегодня: ${d.today.length}` + (d.overdue.length ? ` · просрочено: ${d.overdue.length}` : "");
  $("day-title").textContent = `☀️ Мой день · ${o.today}`;
  const sec = (title, rows) => rows.length ? `<div class="day-h">${title}</div>` + rows.map(x => ptaskRow(x, true)).join("") : "";
  $("proj-day").innerHTML = (todo || d.done_today.length || d.upcoming.length)
    ? sec(`<span style="color:var(--red)">🔴 Просрочено (${d.overdue.length})</span>`, d.overdue)
      + sec(`📅 Сегодня (${d.today.length})`, d.today)
      + sec(`✅ Сделано сегодня`, d.done_today)
      + sec(`🗓 Ближайшие 7 дней`, d.upcoming)
    : `<div class="empty">На сегодня задач нет. Поставьте дату задаче в проекте — она появится здесь.</div>`;
  $("proj-count").textContent = o.projects.length ? `всего: ${o.projects.length}` : "";
  const pq = projQ.trim().toLowerCase();
  const projView = o.projects.filter(p => !pq || p.title.toLowerCase().includes(pq)).sort((a, b) => (isPin("proj", a.id) ? 0 : 1) - (isPin("proj", b.id) ? 0 : 1));
  if (!$("proj-q").dataset.b) { $("proj-q").dataset.b = "1"; $("proj-q").oninput = ev => { projQ = ev.target.value; renderProjects(); const el = $("proj-q"); el.focus(); el.setSelectionRange(el.value.length, el.value.length); }; }
  $("proj-q").value = projQ;
  $("proj-list").innerHTML = o.projects.length ? (projView.length ? projView.map(p => `
    <div class="prow" data-popen="${p.id}"><div class="f-ic">📁</div>
      <div style="flex:1;min-width:0"><b style="word-break:break-word">${esc(p.title)}</b>
        <div class="pmeta"><span>задач: ${p.open}</span>${p.undated ? `<span>без даты: ${p.undated}</span>` : ""}
          ${p.overdue ? `<span class="late">просрочено: ${p.overdue}</span>` : ""}${p.done ? `<span>сделано: ${p.done}</span>` : ""}</div></div>
      ${pinBtn("proj", p.id)}<div class="f-arrow" style="font-size:24px;color:var(--hint)">›</div></div>`).join("") : `<div class="empty">Ничего не найдено</div>`)
    : `<div class="empty">Проектов пока нет — создайте первый</div>`;
  bindPins($("proj-list"));
  document.querySelectorAll("[data-popen]").forEach(r => r.onclick = () => { curProject = +r.dataset.popen; renderProject(); show("project"); });
  if (curProject && !o.projects.some(p => p.id === curProject)) { curProject = null; if (view === "project") view = "projects"; }
  if (curProject) renderProject();
  bindPtasks();
}
function renderProject() {
  const p = P().projects.find(x => x.id === curProject);
  if (!p) return;
  const all = P().tasks.filter(x => x.project_id === p.id);
  const daily = all.filter(x => !x.done && x.daily);
  const dated = all.filter(x => !x.done && !x.daily && x.due_date).sort((a, b) => a.due_date < b.due_date ? -1 : 1);
  const undated = all.filter(x => !x.done && !x.daily && !x.due_date), done = all.filter(x => x.done);
  $("pj-title").textContent = "📁 " + p.title;
  $("pj-sub").textContent = `Задач: ${p.open} · с датой: ${dated.length} · без даты: ${undated.length}`;
  $("pj-tasks").innerHTML = (daily.length ? `<div class="day-h">🔁 Каждый день (${daily.length})</div>`
      + `<div class="hint" style="font-size:12px;margin:-4px 0 6px">Галочка здесь — задача выполнена полностью. Отметка «на сегодня» — в «☀️ Мой день».</div>`
      + daily.map(x => ptaskRow(x)).join("") : "")
    + (dated.length ? `<div class="day-h">📅 С датой (${dated.length})</div>` + dated.map(x => ptaskRow(x)).join("") : "")
    + (undated.length ? `<div class="day-h">📝 Без даты — в работе (${undated.length})</div>` + undated.map(x => ptaskRow(x)).join("") : "")
    + (done.length ? `<details class="inv-months"><summary>✅ Выполнено (${done.length})</summary>${done.map(x => ptaskRow(x)).join("")}</details>` : "")
    + (all.length ? "" : `<div class="empty">Задач пока нет</div>`);
  bindPtasks();
}
function setQuick(q) {
  document.querySelectorAll("#nt-quick button").forEach(b => b.classList.toggle("on", b.dataset.q === q));
  $("nt-date").classList.toggle("hidden", q !== "pick");
  ntDue = q === "" ? "" : q === "pick" ? ($("nt-date").value || "") : isoDay(+q);
}
document.querySelectorAll("#nt-quick button").forEach(b => b.onclick = () => setQuick(b.dataset.q));
$("nt-date").onchange = () => { ntDue = $("nt-date").value; };
setQuick("");
$("nt-add").onclick = () => {
  const title = $("nt-title").value.trim();
  if (!title) return toast("Введите задачу");
  projAct({action: "add_task", id: curProject, title, due: ntDue}).then(() => { $("nt-title").value = ""; });
};
$("np-add").onclick = () => {
  const title = $("np-title").value.trim();
  if (!title) return toast("Введите название проекта");
  projAct({action: "add_project", title}).then(() => { $("np-title").value = ""; });
};
$("pj-rename").onclick = () => {
  const p = P().projects.find(x => x.id === curProject); if (!p) return;
  invSheet(`<h3>✏️ Название проекта</h3><input id="pr-title" maxlength="100" value="${esc(p.title)}">${sheetBtns("Сохранить")}`);
  $("is-cancel").onclick = invSheetClose;
  $("is-ok").onclick = () => { const title = $("pr-title").value.trim(); if (!title) return toast("Введите название");
    invSheetClose(); projAct({action: "rename_project", id: p.id, title}); };
};
$("pj-delete").onclick = () => {
  const p = P().projects.find(x => x.id === curProject); if (!p) return;
  tg.showConfirm(`Удалить проект «${p.title}» со всеми задачами?`, ok => ok &&
    projAct({action: "delete_project", id: p.id}).then(() => show("projects")));
};
function editPtask(id) {
  const x = P().tasks.find(t => t.id === id); if (!x) return;
  invSheet(`<h3>📝 Задача</h3>
    <div class="hint" style="font-size:12.5px;margin:-8px 0 10px">📁 ${esc(x.project)}</div>
    <input id="et-title" maxlength="300" value="${esc(x.title)}">
    <textarea id="et-note" rows="5" maxlength="3000" placeholder="Заметки, детали, идеи…">${esc(x.note || "")}</textarea>
    <div class="hint" style="font-size:13px;margin-bottom:6px">Дедлайн</div>
    <div class="quick" id="et-quick" style="margin:0 0 10px">
      <button data-d="${P().today_iso}">☀️ Сегодня</button><button data-d="${P().tomorrow_iso}">Завтра</button>
      <button data-d="">📝 Без даты</button></div>
    <input type="date" id="et-due" value="${x.due_date || ""}">
    ${x.done ? "" : `<button class="btn btn-soft" style="width:100%;margin:0 0 10px" id="et-daily">${x.daily ? "✖️ Больше не повторять каждый день" : "🔁 Повторять каждый день"}</button>`}
    ${sheetBtns("Сохранить")}
    <button class="link" id="et-del" style="color:var(--red);display:block;margin:14px auto 0">Удалить задачу</button>`);
  const qd = () => document.querySelectorAll("#et-quick [data-d]").forEach(b => b.classList.toggle("on", b.dataset.d === $("et-due").value));
  document.querySelectorAll("#et-quick [data-d]").forEach(b => b.onclick = () => { $("et-due").value = b.dataset.d; qd(); });
  $("et-due").oninput = qd; qd();
  $("is-cancel").onclick = invSheetClose;
  $("is-ok").onclick = () => { const title = $("et-title").value.trim(); if (!title) return toast("Введите задачу");
    const body = {action: "update_task", id, title, note: $("et-note").value, due: $("et-due").value};
    invSheetClose(); projAct(body); };
  if ($("et-daily")) $("et-daily").onclick = () => { invSheetClose(); projAct({action: "daily", id, on: !x.daily}); };
  $("et-del").onclick = () => tg.showConfirm("Удалить задачу?", ok => { if (ok) { invSheetClose(); projAct({action: "delete_task", id}); } });
}

/* ---------- текст на трёх языках (uz / ru / en) ---------- */
const LANG_TABS = [["uz", "🇺🇿 UZ"], ["ru", "🇷🇺 RU"], ["en", "🇬🇧 EN"]];
function langEditor(boxId, rows, max, ph, onInput) {
  const box = $(boxId); let cur = "uz";
  box.innerHTML = `<div class="ltabs">${LANG_TABS.map(([k, t]) => `<button data-lt="${k}">${t}</button>`).join("")}</div>` +
    LANG_TABS.map(([k]) => `<textarea data-lta="${k}" rows="${rows}" maxlength="${max}" placeholder="${esc(ph[k])}"></textarea>`).join("");
  const ta = k => box.querySelector(`[data-lta="${k}"]`);
  const paint = () => {
    box.querySelectorAll("[data-lt]").forEach(b => {
      const k = b.dataset.lt; b.classList.toggle("on", k === cur);
      b.innerHTML = LANG_TABS.find(x => x[0] === k)[1] + (ta(k).value.trim() ? `<span class="ok">✓</span>` : "");
    });
    box.querySelectorAll("[data-lta]").forEach(t => t.classList.toggle("hidden", t.dataset.lta !== cur));
  };
  box.querySelectorAll("[data-lt]").forEach(b => b.onclick = () => { cur = b.dataset.lt; paint(); ta(cur).focus(); onInput && onInput(); });
  box.querySelectorAll("[data-lta]").forEach(t => t.oninput = () => { paint(); onInput && onInput(); });
  paint();
  return {
    texts: () => Object.fromEntries(LANG_TABS.map(([k]) => [k, ta(k).value.trim()]).filter(([, v]) => v)),
    current: () => ta(cur),
    clear: () => { box.querySelectorAll("[data-lta]").forEach(t => t.value = ""); cur = "uz"; paint(); },
  };
}

/* ---------- постинг ---------- */
let poPhoto = null, poWhen = "now";
const poAud = new Set(["clients"]);  // по умолчанию — все в боте
let poBotOpen = false;
/* «Где опубликовать»: бот — раскрывающийся список (все или группа клиентов), ниже — группы и каналы */
function renderAud() {
  const a = data.posting.audience;
  const botOpts = [["clients", "🤖 Все в боте", a.clients], ...(a.segments || []).map(s => [s.key, s.title, s.count])];
  const cur = botOpts.find(o => poAud.has(o[0]));
  $("po-aud").innerHTML = `<div class="po-bot">
      <button class="po-bot-head ${cur ? "on" : ""}" id="po-bot-head"><span>🤖 Бот XUPING Bonus</span>
        <span class="po-bot-cur">${cur ? esc(cur[1].replace("🤖 ", "")) + " · " + cur[2] : "не отправлять"}
          <span class="po-caret" style="transform:rotate(${poBotOpen ? 180 : 0}deg)">▾</span></span></button>
      <div class="po-bot-list ${poBotOpen ? "" : "hidden"}">
        ${botOpts.map(([k, t, n]) => `<button data-bot="${k}" class="${poAud.has(k) ? "on" : ""}"><span>${poAud.has(k) ? "✓ " : ""}${esc(t)}</span><span class="hint">${n}</span></button>`).join("")}
        <button data-bot="" class="${cur ? "" : "on"}"><span>✕ Не отправлять в бот</span></button></div></div>` +
    a.chats.map(c => `<button data-aud="chat:${c.id}" class="${poAud.has("chat:" + c.id) ? "on" : ""}">📢 ${esc(c.title)}</button>`).join("");
  $("po-bot-head").onclick = () => { poBotOpen = !poBotOpen; renderAud(); };
  document.querySelectorAll("[data-bot]").forEach(b => b.onclick = () => {
    botOpts.forEach(o => poAud.delete(o[0]));
    if (b.dataset.bot) poAud.add(b.dataset.bot);
    poBotOpen = false; renderAud();
  });
  document.querySelectorAll("#po-aud [data-aud]").forEach(b => b.onclick = () => {
    poAud.has(b.dataset.aud) ? poAud.delete(b.dataset.aud) : poAud.add(b.dataset.aud);
    b.classList.toggle("on", poAud.has(b.dataset.aud));
  });
}
function renderPosting() {
  const a = data.posting.audience, h = data.posting.history;
  $("po-bonus-row").classList.toggle("hidden", !a.bonus_on);
  $("po-mgr-hint").textContent = `Только клиенты RADI ERP, у которых назначен менеджер и есть ссылка — сейчас ${a.mgr_count || 0} чел.`;
  renderAud();
  const cl = a.client_langs || {};
  $("po-lang-hint").textContent = `Клиенты по языкам: UZ ${cl.uz || 0} · RU ${cl.ru || 0} · EN ${cl.en || 0}`;
  const planned = h.filter(p => p.status === "scheduled").length;
  $("posting-folder-sub").textContent = `клиентов: ${a.clients} · групп: ${a.chats.length}` +
    (planned ? ` · запланировано: ${planned}` : h.length ? ` · постов: ${h.length}` : "");
  $("po-history").innerHTML = h.length ? h.map(p => {
    const st = p.status === "scheduled" ? `<span class="chip pending">🕒 ${p.when}</span>`
      : p.queued ? `<span class="chip active">📤 отправляется</span>`
      : p.failed && !p.delivered ? `<span class="chip pending" style="color:var(--red)">⚠️ не доставлен</span>`
      : `<span class="chip matured">✅ доставлен${p.failed ? " частично" : ""}</span>`;
    const stats = p.status === "scheduled" ? "" : `<span>доставлено: ${p.delivered} из ${p.total}</span>` +
      (p.failed ? `<span class="late">не доставлено: ${p.failed}</span>` : "") + (p.queued ? `<span>в очереди: ${p.queued}</span>` : "");
    return `<div class="po-post"><div class="inv-top"><span class="hint" style="font-size:12.5px">${p.status === "scheduled" ? "Запланирован" : p.when}${p.has_photo ? " · 📷" : ""}${p.has_video ? " · 🎬" : ""}${p.button_text ? " · 🔗" : ""}<span class="lang-badges">${(p.langs || []).map(l => `<span>${l.toUpperCase()}</span>`).join("")}</span></span>${st}</div>
      <div class="pt">${esc(p.text || "(только фото)")}</div>
      <div class="pmeta"><span>→ ${esc(p.audience_titles.join(", "))}</span>${stats}</div>
      ${p.bonus ? `<div class="pmeta"><span style="color:var(--green)">🎁 бонус ${Math.round(p.bonus).toLocaleString("ru-RU")} сум · начислено ${p.bonus_ok} из ${p.bonus_total}</span>${p.bonus_wait ? `<span>в процессе: ${p.bonus_wait}</span>` : ""}${p.bonus_fail ? `<span class="late">не удалось: ${p.bonus_fail}</span>` : ""}</div>` : ""}
      ${p.status === "scheduled" ? `<div class="inv-act"><button class="btn btn-soft btn-sm" data-pocancel="${p.id}">Отменить</button></div>` : ""}</div>`;
  }).join("") : `<div class="empty">Постов пока нет</div>`;
  document.querySelectorAll("[data-pocancel]").forEach(b => b.onclick = () =>
    tg.showConfirm("Отменить запланированный пост?", ok => ok && action("/api/post", {action: "cancel", id: +b.dataset.pocancel})));
}
const poBonus = () => +($("po-bonus").value || "").replace(/[^\d]/g, "") || 0;
$("po-bonus").oninput = () => { const v = poBonus(); $("po-bonus").value = v ? v.toLocaleString("ru-RU") : ""; };
const poCount = () => { const n = poEd.current().value.length, max = poPhoto ? 1024 : 4000;
  $("po-count").innerHTML = `<span style="color:${n > max ? "var(--red)" : "inherit"}">${n} / ${max}</span>`; };
const poEd = langEditor("po-langs", 6, 4000, {uz: "Post matni (o'zbekcha)…", ru: "Текст поста (по-русски)…",
  en: "Post text (English)…"}, () => poCount());
$("po-file").onchange = async ev => {
  const f = ev.target.files[0]; ev.target.value = ""; if (!f) return;
  const isVideo = (f.type || "").startsWith("video/") || /\.mp4$/i.test(f.name || "");
  try {
    if (isVideo) {  // видео поста: только MP4, до 20 МБ — отправим файлом как есть
      if (!/mp4/i.test(f.type || "") && !/\.mp4$/i.test(f.name || "")) throw new Error("Видео: только формат MP4.");
      if (f.size > 20000000) throw new Error("Видео: не больше 20 МБ.");
      poPhoto = await new Promise((ok, fail) => { const r = new FileReader();
        r.onload = () => ok("data:video/mp4;base64," + String(r.result).split(",")[1]); r.onerror = () => fail(new Error("Не удалось прочитать видео."));
        r.readAsDataURL(f); });
      $("po-prev").style.display = "none"; $("po-prev-v").style.display = "block";
      $("po-prev-v").src = URL.createObjectURL(f);
    } else {
      poPhoto = await reportJpeg(f);
      $("po-prev-v").style.display = "none"; $("po-prev-v").removeAttribute("src"); $("po-prev").style.display = "";
      $("po-prev").src = poPhoto;
    }
    $("po-photo-box").classList.remove("hidden"); $("po-photo-btn").classList.add("hidden"); poCount();
  } catch (e) { toast(e.message); }
};
$("po-photo-del").onclick = () => { poPhoto = null; $("po-photo-box").classList.add("hidden"); $("po-photo-btn").classList.remove("hidden");
  $("po-prev-v").pause(); $("po-prev-v").removeAttribute("src"); $("po-prev-v").style.display = "none"; $("po-prev").style.display = ""; poCount(); };
document.querySelectorAll("#po-when button").forEach(b => b.onclick = () => {
  poWhen = b.dataset.w;
  document.querySelectorAll("#po-when button").forEach(x => x.classList.toggle("on", x === b));
  $("po-at").classList.toggle("hidden", poWhen !== "later");
});
$("po-btn-channel").onclick = () => {
  const u = data.client_bot || (data.posting && data.posting.client_bot);
  if (!u) return toast("Бот клиентов ещё не запущен — кнопка недоступна");
  $("po-btn-text").value = "📢 Kanal"; $("po-btn-url").value = `https://t.me/${u}?start=channel`;
  toast("Кнопка «Kanal» добавлена: клиент получит личную ссылку-заявку в канал");
};
function poBody() {
  return {texts: poEd.texts(), image: poPhoto || "", button_text: $("po-btn-text").value.trim(),
          button_url: $("po-btn-url").value.trim(), mgr_btn: $("po-mgr").checked};
}
function poReset() {
  poEd.clear(); $("po-btn-text").value = ""; $("po-btn-url").value = ""; $("po-at").value = "";
  $("po-news").checked = false; $("po-mgr").checked = false; poAud.clear(); poAud.add("clients"); poBotOpen = false; renderAud(); $("po-bonus").value = ""; $("po-photo-del").onclick(); poCount();
}
$("po-send").onclick = () => {
  const b = poBody();
  if (!Object.keys(b.texts).length && !b.image) return toast("Напишите текст или добавьте фото");
  if (!poAud.size) return toast("Выберите, кому отправить");
  if (poWhen === "later" && !$("po-at").value) return toast("Выберите дату и время");
  const names = [$("po-bot-head").classList.contains("on") ? "🤖 " + $("po-bot-head").querySelector(".po-bot-cur").textContent.replace("▾", "").trim() : "",
    ...[...document.querySelectorAll("#po-aud [data-aud].on")].map(x => x.textContent)].filter(Boolean).join(", ");
  const when = poWhen === "later" ? `\nКогда: ${$("po-at").value.replace("T", " ")}` : "\nОтправить сейчас.";
  const filled = Object.keys(b.texts), missing = LANG_TABS.map(x => x[0]).filter(k => !filled.includes(k));
  const langs = `\nЯзыки: ${filled.map(k => k.toUpperCase()).join(", ") || "—"}` +
    (missing.length && filled.length ? ` (без ${missing.map(k => k.toUpperCase()).join(", ")} — получат на ${filled.includes("uz") ? "UZ" : filled[0].toUpperCase()})` : "");
  const bonus = poBonus(), aud = data.posting.audience;
  const reach = [...poAud].reduce((n, k) => n + (k === "clients" ? aud.clients : ((aud.segments || []).find(s => s.key === k) || {}).count || 0), 0);
  const mgrLine = b.mgr_btn ? `\n✍️ Кнопка «Написать менеджеру»: клиенты RADI ERP с менеджером (${data.posting.audience.mgr_count || 0} чел.)` : "";
  const bonusLine = bonus ? `\n🎁 Бонус: ${bonus.toLocaleString("ru-RU")} сум каждому клиенту (до ${reach} чел., итого до ${(bonus * reach).toLocaleString("ru-RU")} сум)` : "";
  if (bonus > aud.bonus_max) return toast(`Бонус — не больше ${aud.bonus_max.toLocaleString("ru-RU")} сум`);
  tg.showConfirm(`Опубликовать пост?\nКому: ${names}${when}${langs}${bonusLine}${mgrLine}`, ok => {
    if (!ok) return;
    toast("Отправляю…");
    api("/api/post", Object.assign({action: "create", audience: [...poAud], to_news: $("po-news").checked, bonus: poBonus(),
        send_at: poWhen === "later" ? $("po-at").value : ""}, b))
      .then(r => { toast(r.msg); if (r.ok) poReset(); return load(); }).catch(e => toast(e.message));
  });
};
poCount();

/* ---------- заработок ---------- */
const money0 = (n, cur) => Math.round(n || 0).toLocaleString("ru-RU") + " " + cur;
/* Foyda по периодам сотрудника (с N по N−1): общий заработок = прибыль от продаж + бонусы этого периода */
function earnParts(m, cur, t, admin) {
  return `<div class="pmeta" style="justify-content:space-between;margin:4px 0"><span>• 💰 ${t.sales}</span><b>${money0(m.sales, cur)}</b></div>
    <div class="pmeta" style="justify-content:space-between;margin:4px 0 8px"><span>• 🎁 ${t.bonus}</span><b>${money0(m.bonus, cur)}</b></div>
    ${m.parts.map(p => `<div class="pmeta" style="justify-content:space-between;align-items:center;gap:6px;margin:4px 0;font-size:12.5px">
      <span style="flex:1;min-width:0">${p.bonus ? "🎁" : "💰"} ${esc(p.title)}${p.note ? " · " + esc(p.note) : ""}</span>
      <span style="white-space:nowrap">+${money0(p.amount, cur)}</span>
      ${admin ? `<button class="btn btn-soft btn-sm" style="padding:2px 8px" data-delearn="${p.id}">✕</button>` : ""}</div>`).join("")}`;
}
function earnSlots(months, cur, t, admin) {
  return months.length ? months.map(m => `<details class="emonth"><summary class="pen" style="cursor:pointer;list-style:none">
      <div class="tt"><b>${esc(m.title)}</b><div class="hint" style="font-size:12.5px">${t.total}</div></div>
      <b style="color:var(--green);white-space:nowrap">${money0(m.amount, cur)}</b></summary>
      <div style="padding:0 0 8px 12px;border-left:2px solid var(--line);margin-left:4px">${earnParts(m, cur, t, admin)}</div></details>`).join("") : "";
}
/* Этапы текущего месяца сотрудника: 1 ячейка — сплошной месяц, 2 — два этапа, 3 — три. Нажатие — подробности этапа. */
const earnStageSel = {};
function earnStages(e, cur, t, key, admin) {
  const c = e.cycle || [];
  if (!c.length) return "";
  const sel = c.find(x => x.month === earnStageSel[key]) || c.find(x => x.current) || c[0];
  return `<div class="estages" style="grid-template-columns:repeat(${c.length},minmax(0,1fr))">${c.map(x => `
      <button class="estage ${x === sel ? "on" : ""} ${x.future ? "future" : ""}" data-stage="${x.month}" data-skey="${key}">
        <span class="es-d">${esc(x.short)}</span>
        <b>${money0(x.amount, "")}</b>
        <span class="es-t">${x.current ? "● " + t.now : x.future ? t.soon : "&nbsp;"}</span></button>`).join("")}</div>
    <div class="estage-box"><div class="pen" style="border:0;padding-top:0"><div class="tt"><b>${esc(sel.title)}</b>
      <div class="hint" style="font-size:12.5px">${t.total}</div></div>
      <b style="color:var(--green);white-space:nowrap">${money0(sel.amount, cur)}</b></div>${earnParts(sel, cur, t, admin)}</div>`;
}
function bindStages(redraw) {
  document.querySelectorAll("[data-stage]").forEach(b => b.onclick = () => { earnStageSel[b.dataset.skey] = b.dataset.stage; redraw(); });
}
const EARN_T = {
  ru: {total: "Общий заработок", sales: "прибыль от продаж", bonus: "бонусы", now: "сейчас", soon: "впереди", history: "История периодов", month: "этот месяц", prev: "прошлый месяц"},
  uz: {total: "Umumiy daromad", sales: "savdodan foyda", bonus: "bonuslar", now: "hozir", soon: "oldinda", history: "Davrlar tarixi", month: "shu oy", prev: "o'tgan oy"},
};
function renderEarn() {
  const e = data.earnings, cur = sx("cur"), T = EARN_T[meLang()];
  $("earn-folder-sub").textContent = sx("earn_folder", {s: money0(e.total, cur)});
  $("earn-stages").innerHTML = earnStages(e, cur, T, "me", false);
  $("earn-tiles").innerHTML = `<div><b style="color:var(--green)">${money0(e.month_sum, "")}</b><span>${T.month}<br>${esc(e.month_title)}</span></div>
    <div><b>${money0(e.prev_sum, "")}</b><span>${T.prev}<br>${esc(e.prev_title)}</span></div>
    <div><b>${money0(e.total, "")}</b><span>${sx("earn_total")}</span></div>`;
  $("earn-list").innerHTML = e.months.length ? `<div class="f-lbl" style="margin-top:0">${T.history}</div>` + earnSlots(e.months, cur, T, false)
    : `<div class="empty">${sx("earn_empty")}</div>`;
  bindStages(renderEarn);
}
function renderEarnAdmin() {
  const t = data.earnings_team, total = t.reduce((a, x) => a + x.total, 0);
  $("earn-admin-sub").textContent = `всего выплачено: ${money0(total, "сум")}`;
  $("earn-team").innerHTML = t.map(x => `<div class="prow" data-earnemp="${x.id}">
      <div class="f-ic" style="background:rgba(52,211,153,.14)">💵</div>
      <div style="flex:1;min-width:0"><b>${esc(x.name)}</b><div class="pmeta"><span>${esc(x.slot_words)}</span>
        <span>сейчас: ${money0(x.cur, "сум")}</span></div></div>
      <b style="color:var(--green);white-space:nowrap">${money0(x.total, "сум")}</b></div>`).join("");
  document.querySelectorAll("[data-earnemp]").forEach(r => r.onclick = () => earnSheet(+r.dataset.earnemp));
  if (earnOpen && !$("inv-sheet-bg").classList.contains("hidden") && $("ea-add")) earnSheet(earnOpen, true);  // только если открыто именно окно Foyda
}
let earnOpen = null, earnKind = "", earnModeOpen = false, earnPerN = 1, earnPerDays = [1], earnPerUid = null;
const PER_DEF = {1: [1], 2: [10, 26], 3: [1, 11, 21]};  // что подставить, когда выбрали число этапов
const perWords = d => d.length === 1 ? (d[0] === 1 ? "с 1 по конец месяца" : `с ${d[0]} по ${d[0] - 1} число след. месяца · 30–31 дн.`) : d.map((a, i) => {
  const n = d[(i + 1) % d.length]; return `${a}–${n === 1 ? "конец" : n - 1}`; }).join(" · ");
/* Отчёт «ISH NATIJALARI» в конце каждого этапа (и всего месяца у 2- и 3-этапных): руководитель вписывает дни и прибыль,
   бот считает средний в день и сравнение по шаблону и отправляет в личку + группу Atchet */
const tgHtml = t => esc(t).replace(/&lt;(\/?b)&gt;/g, "<$1>");
const RP_FIELDS = [["days", "📆 Ish kunlari — дни периода (сразу стоят все дни, можно поправить)", "дней"], ["sales", "💎 Asosiy daromad (прибыль от продаж)", "сум"],
                   ["bonus", "🎁 Bonus", "сум"], ["prev_total", "Прошлый период: общая прибыль", "сум"],
                   ["prev_days", "Прошлый период: рабочие дни", "дней"]];
function reportSheet(uid, key) {
  const x = data.earnings_team.find(e => e.id === uid); if (!x) return;
  api("/api/earning", {action: "report", user_id: uid, key: key || ""}).then(res => {
    const r = res.report; if (!r) return toast(res.error || "Ошибка");
    const fmt = v => { const n = +String(v || "").replace(/\D/g, ""); return n ? n.toLocaleString("ru-RU") : ""; };
    invSheet(`<h3>📊 Отчёт · ${esc(x.name)}</h3>
      <div class="f-lbl" style="margin-top:0">Период</div>
      <select id="rp-key" style="margin-bottom:10px">${r.periods.map(p =>
        `<option value="${p.key}" ${p.key === r.key ? "selected" : ""}>${p.sent ? "✅ " : ""}${esc(p.title)}</option>`).join("")}</select>
      ${r.sent ? `<div class="hint" style="font-size:12.5px;margin:-4px 0 8px">✅ Уже отправлен ${esc(r.sent)} — можно отправить ещё раз</div>` : ""}
      ${RP_FIELDS.map(([k, t, u]) => `${k === "prev_total" ? `<div class="f-lbl">📊 Сравнение — ${esc(r.prev_title)}</div>` : ""}
        <label class="hint" style="font-size:12.5px;display:block;margin-bottom:6px">${t}
          <input id="rp-${k}" inputmode="numeric" maxlength="15" style="margin:4px 0 0" value="${k.endsWith("days") ? (r.fields[k] || "") : fmt(r.fields[k])}" placeholder="0 ${u}"></label>`).join("")}
      <div class="f-lbl">Так увидят сотрудник и группа</div>
      <div id="rp-text" style="white-space:pre-wrap;font-size:13.5px;line-height:1.45;background:rgba(var(--wr, 255,255,255),.04);border:1px solid var(--line);border-radius:14px;padding:12px;margin:0 0 10px">${tgHtml(r.text)}</div>
      <button class="btn btn-main" style="width:100%" id="rp-send">📤 Отправить — в личку${r.group ? " + группа Atchet" : ""}</button>
      <button class="btn btn-soft" style="width:100%;margin-top:8px" id="is-cancel">← Назад</button>`);
    const vals = () => Object.fromEntries(RP_FIELDS.map(([k]) => [k, $("rp-" + k).value.replace(/\D/g, "")]));
    let tm;
    RP_FIELDS.forEach(([k]) => $("rp-" + k).oninput = () => {
      if (!k.endsWith("days")) $("rp-" + k).value = fmt($("rp-" + k).value);
      clearTimeout(tm); tm = setTimeout(() => api("/api/earning", Object.assign({action: "report", user_id: uid, key: r.key}, vals()))
        .then(q => { if (q.report) $("rp-text").innerHTML = tgHtml(q.report.text); }), 350);
    });
    $("rp-key").onchange = () => reportSheet(uid, $("rp-key").value);
    $("is-cancel").onclick = () => earnSheet(uid);
    $("rp-send").onclick = () => tg.showConfirm("Отправить отчёт сотруднику и в группу?", ok => ok &&
      action("/api/earning", Object.assign({action: "report", send: 1, user_id: uid, key: r.key}, vals()))
        .then(() => reportSheet(uid, r.key)));
  }).catch(e => toast(e.message));
}
function earnSheet(uid, keep) {
  const x = data.earnings_team.find(e => e.id === uid); if (!x) return;
  earnOpen = uid;
  if (!keep || earnPerUid !== uid) { earnPerUid = uid; earnPerN = x.slot.length; earnPerDays = [...x.slot]; }
  const prev = keep ? {a: $("ea-amount") && $("ea-amount").value, f: $("ea-from") && $("ea-from").value,
                       t: $("ea-to") && $("ea-to").value, d: $("ea-day") && $("ea-day").value,
                       n: $("ea-note") && $("ea-note").value} : {};
  if (!keep) earnKind = "";
  const today = new Date(Date.now() - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  const bonus = earnKind === "bonus";
  invSheet(`<h3>💵 ${esc(x.name)}</h3>
    <details class="emode" ${earnModeOpen ? "open" : ""}><summary>
      <span class="es-ic">📅</span><span style="flex:1;min-width:0">Период: <b>${x.slot.length === 1 ? "1 этап" : x.slot.length + " этапа"}</b>
        <div class="hint" style="font-size:12px">${esc(perWords(x.slot))}</div></span><span class="es-arr">▾</span></summary>
      <div style="padding-top:10px">
        <div class="f-lbl" style="margin-top:0">1. Сколько этапов в месяце</div>
        <div class="seg" style="margin:0 0 10px" id="ea-pn">${[1, 2, 3].map(n => `<button data-pn="${n}" class="${earnPerN === n ? "on" : ""}">${n === 1 ? "1 этап" : n + " этапа"}</button>`).join("")}</div>
        <div class="f-lbl">2. С какого числа начинается ${earnPerN === 1 ? "период" : "каждый этап"}</div>
        <div id="ea-prows">${Array.from({length: earnPerN}, (_, i) => `<div class="per-row"><span>${earnPerN === 1 ? "Период" : i + 1 + "-й этап"}</span>
          <label>с<input id="ea-p${i}" inputmode="numeric" maxlength="2" value="${earnPerDays[i] || ""}"></label>
          <span class="per-to" id="ea-pto${i}"></span></div>`).join("")}</div>
        <div class="hint" id="ea-pwarn" style="font-size:12.5px;margin:4px 0 8px"></div>
        <button class="btn btn-main" style="width:100%" id="ea-psave">Сохранить период</button>
        <div class="hint" style="font-size:12px;margin-top:6px">Число — от 1 до 28. «По» считается само: до дня перед началом следующего этапа.</div>
      </div></details>
    ${earnStages(x, "сум", EARN_T.ru, "a" + uid, true)}
    <div class="inv-tiles" style="margin-top:10px">
      <div><b style="color:var(--green)">${money0(x.month_sum, "")}</b><span>этот месяц<br>${esc(x.month_title)}</span></div>
      <div><b>${money0(x.prev_sum, "")}</b><span>прошлый месяц<br>${esc(x.prev_title)}</span></div>
      <div><b>${money0(x.total, "")}</b><span>за всё время</span></div></div>
    <div class="seg" style="margin:0 0 10px" id="ea-kind"><button data-kind="" class="${bonus ? "" : "on"}">💰 Прибыль от продаж</button>
      <button data-kind="bonus" class="${bonus ? "on" : ""}">🎁 Бонус</button></div>
    <input id="ea-amount" inputmode="numeric" placeholder="${bonus ? "Сумма бонуса, сум" : "Прибыль за период, сум"}" maxlength="15">
    ${bonus ? `<label class="hint" style="font-size:12.5px">дата бонуса<input type="date" id="ea-day" value="${today}"></label>`
      : `<div class="edates">
      <label class="hint" style="font-size:12.5px">с<input type="date" id="ea-from" value="${x.cur_from}"></label>
      <label class="hint" style="font-size:12.5px">по<input type="date" id="ea-to" value="${x.cur_to}"></label></div>`}
    <input id="ea-note" maxlength="200" placeholder="${bonus ? "За что бонус (необязательно)" : "Комментарий (необязательно)"}">
    <button class="btn btn-main" style="width:100%" id="ea-add">Добавить</button>
    ${(x.outside || []).length ? `<details class="emode" style="margin-top:12px;border-color:rgba(251,191,36,.5)" open><summary><span class="es-ic">⚠️</span>
      <span style="flex:1;min-width:0">Не входят в периоды: ${x.outside.length}<div class="hint" style="font-size:12px">Даты выходят за границы периода — в прибыль месяца не считаются, сотрудник их не видит. Удалите и внесите заново по периодам.</div></span>
      <span class="es-arr">▾</span></summary><div style="padding-top:6px">${x.outside.map(p => `<div class="pmeta" style="justify-content:space-between;align-items:center;gap:6px;margin:4px 0;font-size:12.5px">
        <span style="flex:1;min-width:0">${p.bonus ? "🎁" : "💰"} ${esc(p.title)}${p.note ? " · " + esc(p.note) : ""}</span>
        <span style="white-space:nowrap">+${money0(p.amount, "сум")}</span>
        <button class="btn btn-soft btn-sm" style="padding:2px 8px" data-delearn="${p.id}">✕</button></div>`).join("")}</div></details>` : ""}
    <button class="btn btn-main" style="width:100%;margin-top:12px" id="ea-report">📊 Отчёт «ISH NATIJALARI» — пост в группу и личку</button>
    <details class="emode" style="margin-top:12px"><summary><span class="es-ic">🗂</span><span style="flex:1">История периодов</span><span class="es-arr">▾</span></summary>
      <div style="padding-top:6px">${earnSlots(x.months, "сум", EARN_T.ru, true) || '<div class="empty">Записей пока нет</div>'}</div></details>
    <button class="btn btn-soft" style="width:100%;margin-top:10px" id="is-cancel">Закрыть</button>`);
  if (keep) { $("ea-amount").value = prev.a || ""; $("ea-note").value = prev.n || "";
              if (prev.f && $("ea-from")) $("ea-from").value = prev.f; if (prev.t && $("ea-to")) $("ea-to").value = prev.t;
              if (prev.d && $("ea-day")) $("ea-day").value = prev.d; }
  document.querySelectorAll("#ea-kind [data-kind]").forEach(b => b.onclick = () => {
    if (b.dataset.kind === earnKind) return;
    earnKind = b.dataset.kind; earnSheet(uid, true);
  });
  $("ea-amount").oninput = () => { const v = +$("ea-amount").value.replace(/\D/g, "") || 0; $("ea-amount").value = v ? v.toLocaleString("ru-RU") : ""; };
  $("is-cancel").onclick = () => { earnOpen = null; invSheetClose(); };
  document.querySelector("#inv-sheet .emode").ontoggle = ev => { earnModeOpen = ev.target.open; };
  document.querySelectorAll("#ea-pn [data-pn]").forEach(b => b.onclick = () => {
    const n = +b.dataset.pn; if (n === earnPerN) return;
    earnPerN = n; earnPerDays = x.slot.length === n ? [...x.slot] : PER_DEF[n].slice(); earnSheet(uid, true); });
  const perRead = () => Array.from({length: earnPerN}, (_, i) => $("ea-p" + i).value.replace(/\D/g, ""));
  const perShow = () => {
    earnPerDays = perRead().map(v => v ? +v : "");
    const d = earnPerDays, ok = d.every(v => v >= 1 && v <= 28), uniq = new Set(d).size === d.length;
    const srt = [...d].sort((a, b) => a - b);
    d.forEach((v, i) => { const j = srt.indexOf(v), nx = srt[(j + 1) % srt.length];
      $("ea-pto" + i).textContent = !(v >= 1 && v <= 28) || !uniq ? "" : nx === 1 ? "по конец месяца" : nx <= v ? `по ${nx - 1} число след. месяца` : `по ${nx - 1} число`; });
    $("ea-pwarn").textContent = !ok ? "⚠️ Впишите числа от 1 до 28" : !uniq ? "⚠️ Числа этапов не должны повторяться" : "";
    return ok && uniq ? srt : null; };
  for (let i = 0; i < earnPerN; i++) $("ea-p" + i).oninput = perShow;
  perShow();
  $("ea-psave").onclick = () => { const d = perShow(); if (!d) return toast("Проверьте числа");
    earnModeOpen = false; action("/api/earning", {action: "slot", user_id: uid, slot: d.join(",")}).then(() => earnSheet(uid)); };
  bindStages(() => earnSheet(uid, true));
  $("ea-report").onclick = () => reportSheet(uid);
  $("ea-add").onclick = () => {
    const amount = $("ea-amount").value.replace(/\D/g, "");
    if (!amount) return toast("Введите сумму");
    const date_from = bonus ? $("ea-day").value : $("ea-from").value, date_to = bonus ? $("ea-day").value : $("ea-to").value;
    if (!date_from || !date_to) return toast(bonus ? "Выберите дату бонуса" : "Выберите период: с … по …");
    if (date_from > date_to) return toast("Дата «с» позже даты «по»");
    action("/api/earning", {user_id: uid, amount, date_from, date_to, kind: earnKind, note: $("ea-note").value.trim()})
      .then(() => { earnSheet(uid, true); $("ea-amount").value = ""; $("ea-note").value = ""; });
  };
  document.querySelectorAll("#inv-sheet [data-delearn]").forEach(b => b.onclick = () =>
    tg.showConfirm("Удалить запись?", ok => ok && action("/api/earning", {action: "delete", id: +b.dataset.delearn})
      .then(() => earnSheet(uid, true))));
}

let openedShop = false;
const splashT0 = Date.now();
function hideSplash(fast = false) {
  const s = document.getElementById("splash"); if (!s || s.classList.contains("out")) return;
  if (s.classList.contains("tm-sp") || s.classList.contains("xf-quick")) {  // переход ERP ↔ Team: свечение уходит, экран проявляется
    if (s._t) return; s._t = 1; if (s.classList.contains("xf-quick")) try { erpTheme(); } catch (e) {}
    requestAnimationFrame(() => { document.body.classList.add("xf-in"); s.classList.add("out"); setTimeout(() => document.body.classList.remove("xf-in"), 1300); });
    return; }
  if (s.classList.contains("erp-sp")) {  // RADI ERP: анимация логотипа всегда целиком (~1.9 с), потом плавный уход
    if (s._t) return; s._t = setTimeout(() => { s.classList.add("out"); try { erpTheme(); } catch (e) {} }, Math.max(0, 1900 - (Date.now() - splashT0))); return; }
  if (fast) { s.style.transition = "opacity .25s ease, visibility .25s"; s.classList.add("out"); return; }  // клиентам — сразу
  setTimeout(() => s.classList.add("out"), Math.max(0, 700 - (Date.now() - splashT0)));  // сотрудникам — минимум ~0.7 с
}
setTimeout(hideSplash, 6000);  // на всякий случай: не держать заставку дольше 8 секунд
/* Надписи кабинета (руководитель меняет кнопкой ✏️ на главной) */
const BRAND_DEF = {title: "RADI TEAM", sub: () => IS_APP ? "приложение" : "мини-приложение", welcome: "Добро пожаловать!",
                   welcome_sub: "Ваш личный кабинет команды RADI"};
function applyBranding() {
  const b = (data && data.branding) || {};
  $("br-title").textContent = b.title || BRAND_DEF.title;
  $("br-sub").textContent = b.sub || BRAND_DEF.sub();
  $("wl-title").textContent = b.welcome || BRAND_DEF.welcome;
  $("wl-sub").textContent = b.welcome_sub || BRAND_DEF.welcome_sub;
  $("wl-edit").classList.toggle("hidden", !(data && data.is_admin));
}
function brandSheet() {
  const b = data.branding || {};
  invSheet(`<h3>✏️ Надписи кабинета</h3><div class="hint" style="font-size:12.5px;margin:-6px 0 10px">Пустое поле — вернуть как было. Видят все сотрудники.</div>
    <input id="bs-title" type="hidden" value="${esc(b.title || "")}">
    <div class="f-lbl" style="margin-top:0">Подпись под логотипом</div><input id="bs-sub" maxlength="60" value="${esc(b.sub || "")}" placeholder="${BRAND_DEF.sub()}">
    <div class="f-lbl">Приветствие на главной</div><input id="bs-wl" maxlength="60" value="${esc(b.welcome || "")}" placeholder="${BRAND_DEF.welcome}">
    <div class="f-lbl">Текст под приветствием</div><input id="bs-wls" maxlength="120" value="${esc(b.welcome_sub || "")}" placeholder="${BRAND_DEF.welcome_sub}">
    ${sheetBtns("Сохранить")}`);
  $("is-cancel").onclick = invSheetClose;
  $("is-ok").onclick = () => { const body = {title: $("bs-title").value, sub: $("bs-sub").value, welcome: $("bs-wl").value, welcome_sub: $("bs-wls").value};
    invSheetClose(); action("/api/branding", body); };
}
/* RADI Team (приложение): последние данные /api/me хранятся в телефоне — экран рисуется сразу, свежие приходят тихо (docs/APP_SPEED.md) */
const TEAM_CACHE_KEY = "radi_team_state";
let teamSig = "", teamFresh = false, teamDirty = new Set();
// разделы: какие функции рисуют, и в каких экранах они видны; нарисованные — не трогаем, пока раздел не открыт
const TEAM_GROUPS = [
  {views: ["me", "history", "earn"], fn: () => { if (data.is_employee) { renderMe(); renderEarn(); renderPackMe(); renderKpiMe(); renderAssign(); } }},
  {views: ["invest"], fn: () => { if (data.invest) renderInvestMe(); }},
  {views: ["team", "staff", "clients", "projects", "project", "earn-admin", "invest-admin", "posting"], fn: () => {
    if (!data.is_admin) return;
    renderTeam(); renderNewsAdmin(); renderClientsAdmin(); if (data.invest_admin) renderInvestAdmin();
    if (data.projects) renderProjects(); if (data.earnings_team) renderEarnAdmin(); renderDash(); }},
  {views: ["posting", "team"], fn: () => { if (data.posting) renderPosting(); }},
  // карточка сотрудника: после отмены штрафа / оплаты / задачи перерисовываем на том же месте (прокрутка — в applyMe)
  {views: ["emp"], fn: () => { if (data.is_admin) renderEmp(); }},
];
function teamRender(v) {  // нарисовать непрорисованные разделы, которые нужны открытому экрану v
  TEAM_GROUPS.forEach((g, i) => { if (teamDirty.has(i) && g.views.includes(v)) { teamDirty.delete(i); g.fn(); } });
}
// старт из памяти телефона: экран сразу, потом свежие данные с сервера
function teamFastStart() {
  let raw = null; try { raw = localStorage.getItem(TEAM_CACHE_KEY); } catch (e) {}
  let st = null; try { st = raw && JSON.parse(raw); } catch (e) {}
  if (!st || st.is_client || !(st.is_employee || st.is_admin)) return;
  load(false, st); hideSplash(true);
}
async function load(fresh = false, cached = null) {
  try {
    const d = cached || await api("/api/me", fresh ? {fresh: true} : {});
    data = d; if (!cached) teamFresh = true;  // teamFresh — данные с сервера в этом запуске (для отметки прихода)
    if (data.erp_trial && !IS_APP) { location.replace("/erptest?bot=main" + location.hash); return; }  // XUPING Bonus пробно из ERP: прежние возможности, дизайн XUPING Bonus
    $("loading").classList.add("hidden");
    $("error").classList.add("hidden");  // прошлая ошибка больше не актуальна
    if (data.is_client) { renderClient(); if (view !== "receipts") show(cgStartNow()); hideSplash(true); return; }
    const sig = JSON.stringify(d);
    if (!ERP_APP) {
      if (!cached && sig === teamSig) { hideSplash(); return; }  // ничего не изменилось — экран не трогаем
      teamSig = sig;
      if (IS_APP && !cached && sig.length < 1500000) { try { localStorage.setItem(TEAM_CACHE_KEY, sig); } catch (e) {} }
    }
    document.body.classList.toggle("team-ui", !ERP_APP && !data.is_client);  // кабинет RADI Team — шрифт как в ERP (см. docs/ERP.md)
    applyBranding(); hideSplash(ERP_APP);
    if (ERP_APP && data.shop_access) {  // RADI ERP: только продажи — остальные разделы не рисуем (быстрее)
      if (!openedShop) { openedShop = true; view = "shop"; if (!shopS) shopTab = data.is_admin ? "home" : "sell"; show(view); if (!shopS) loadShop(); }
      else if (view !== "shop") { view = "shop"; show(view); }
      return;
    }
    teamDirty = new Set(TEAM_GROUPS.map((_, i) => i));  // разделы нарисуются при открытии (teamRender в show)
    $("go-shop-me").classList.toggle("hidden", !(data.shop_access && data.is_employee));
    $("go-shop").classList.toggle("hidden", !data.is_admin);
    SUBPAGES.shop = data.is_admin && !data.is_employee ? "team" : (view === "shop" && SUBPAGES.shop) || (data.is_employee ? "me" : "team");
    // руководитель без кабинета сотрудника открывает свои инвестиции с вкладки «Команда»
    $("go-inv-own").classList.toggle("hidden", !(data.invest_enabled && data.is_admin && !data.is_employee));
    if (!data.invest_enabled) investSoon();
    SUBPAGES.invest = data.is_employee ? "me" : "team";
    $("go-posting-me").classList.toggle("hidden", !(data.posting && !data.is_admin));
    $("go-catalog-me").classList.toggle("hidden", !data.is_admin);
    $("go-relay-me").classList.toggle("hidden", !data.is_admin);
    $("go-relay-team").classList.toggle("hidden", !data.is_admin);
    SUBPAGES.posting = data.is_admin ? "team" : "me";
    if (!data.is_employee && view === "me") view = "team";
    if (ERP_APP && !data.shop_access) { show("shop"); $("view-shop").classList.add("hidden"); $("shop-nav").classList.add("hidden");
      $("error").classList.remove("hidden");
      $("error").innerHTML = `🔒 Доступ к ERP закрыт · ERP ga kirish yopiq<br><br><button class="btn btn-soft" onclick="appLogout()">Выйти · Chiqish</button>`; return; }
    if (ERP_APP && openedShop) { if (view !== "shop") { view = "shop"; show(view); } return; }
    if (!openedShop && (ERP_APP || new URLSearchParams(location.search).get("open") === "shop") && data.shop_access) {
      openedShop = true; view = "shop"; shopTab = data.is_admin ? "home" : "sell"; erpRestoreView(); show(view); loadShop(); return;
    }
    openedShop = true;
    if (appHiddenSec(APP_SEC_OF[view] || view)) view = data.is_employee ? "me" : "team";  // раздел скрыли в приложении
    const y = window.scrollY;
    show(view, true);  // тот же экран после действия / автообновления — страница остаётся на месте
    window.scrollTo(0, y);
  } catch (e) {
    hideSplash();
    if (IS_APP && /Telegram|сотрудник|Только/.test(e.message)) { appToken.set(""); erpCacheClear(); document.querySelectorAll('[id^="view-"]').forEach(el => el.classList.add("hidden")); return appLogin(); }  // сессия кончилась
    $("loading").classList.add("hidden");
    $("error").classList.remove("hidden");
    $("error").textContent = e.message;
  }
}

/* Вход в приложение через бот сотрудников */
async function appLogin() {
  hideSplash();
  $("loading").classList.remove("hidden");
  $("loading").innerHTML = `<div style="text-align:center;padding:30px 10px">
    <img src="/static/radi-logo.png" alt="RADI &amp; CO." style="width:78%;max-width:320px;margin:10px auto 18px;display:block;animation:spIn 1s ease both">
    <div class="hint" style="margin:6px 0 22px">Kirish / Вход</div>
    <button class="btn btn-main" style="width:100%;padding:16px;font-size:16px" id="al-go">✈️ Telegram orqali kirish / Войти через Telegram</button>
    <div class="hint" id="al-st" style="font-size:13px;margin-top:14px;line-height:1.5">Bot ochiladi — «Start»ni bosing va ilovaga qayting.<br>Откроется бот — нажмите «Start» и вернитесь в приложение.</div></div>`;
  if (ERP_APP) {  // RADI ERP: ещё вход по логину и паролю (их задаёт владелец)
    $("al-go").insertAdjacentHTML("beforebegin", `<div class="card" style="text-align:left;margin-bottom:14px">
      <input id="al-login" placeholder="Login / Логин" autocomplete="username" autocapitalize="none" style="margin-bottom:8px">
      <input id="al-pass" type="password" placeholder="Parol / Пароль" autocomplete="current-password" style="margin-bottom:10px">
      <button class="btn btn-main" style="width:100%;padding:14px;font-size:16px" id="al-pw">🔑 Kirish / Войти</button></div>
      <div class="hint" style="margin:0 0 14px">— yoki / или —</div>`);
    $("al-go").classList.replace("btn-main", "btn-soft");
    $("al-go").style.cssText += ";white-space:normal;font-size:14px";
    $("al-go").textContent = "✈️ Telegram orqali · Через Telegram-бот";
    const pw = async () => {
      let s; try { s = await (await fetch("/api/app/login_password", {method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({login: $("al-login").value, password: $("al-pass").value})})).json(); }
      catch (e) { return toast("Нет связи с сервером"); }
      if (s.status !== "ok") return toast(s.msg || "Ошибка");
      appToken.set(s.token); $("loading").innerHTML = "Загрузка…"; load(true); setInterval(bgLoad, 30000);
    };
    $("al-pw").onclick = pw;
    $("al-pass").onkeydown = e => { if (e.key === "Enter") pw(); };
  }
  $("al-go").onclick = async () => {
    let r; try { r = await (await fetch("/api/app/login_start", {method: "POST", headers: {"Content-Type": "application/json"}, body: "{}"})).json(); }
    catch (e) { return toast("Нет связи с сервером"); }
    if (!r.link) return toast("Бот ещё не запущен — попробуйте через минуту");
    if (window.RadiApp && window.RadiApp.openExternal) window.RadiApp.openExternal(r.link); else window.location.href = r.link;
    $("al-st").innerHTML = "⏳ Telegramda tasdiqlashni kutyapman… / Жду подтверждения в Telegram…";
    const started = Date.now();
    const poll = async () => {
      let s; try { s = await (await fetch("/api/app/login_check", {method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({code: r.code, platform: APP})})).json(); } catch (e) { s = {status: "wait"}; }
      if (s.status === "ok") { appToken.set(s.token); $("loading").innerHTML = "Загрузка…"; load(true); setInterval(bgLoad, 30000); return; }
      if (s.status === "denied") { $("al-st").textContent = s.msg; return; }
      if (s.status === "expired" || Date.now() - started > 9 * 60000) { $("al-st").textContent = "Kod eskirdi — qayta bosing / Код устарел — нажмите ещё раз"; return; }
      setTimeout(poll, 2000);
    };
    setTimeout(poll, 2000);
  };
}
function appLogout() {
  tg.showConfirm("Ilovadan chiqish? / Выйти из приложения?", ok => { if (!ok) return;
    fetch("/api/app/logout", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({appToken: appToken.get()})});
    let tt = ""; try { tt = localStorage.getItem("radi_team_token") || ""; localStorage.removeItem("radi_team_token"); } catch (e) {}
    if (tt && APP !== "team") fetch("/api/app/logout", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({appToken: tt})});
    if (APP === "team") return location.replace("/?app=erp");
    appToken.set(""); erpCacheClear(); location.reload(); });
}

function newsHtml(items, admin) {
  return items.length ? items.map(n => `<div class="news-item"><div class="hint" style="font-size:12px;display:flex;justify-content:space-between">
      <span>🗓 ${n.date}${admin && n.langs && n.langs.length ? `<span class="lang-badges">${n.langs.map(l => `<span>${l.toUpperCase()}</span>`).join("")}</span>` : ""}</span>${admin ? `<button class="link" data-delnews="${n.id}">удалить</button>` : ""}</div>${esc(n.text)}</div>`).join("")
    : `<div class="empty">Новостей пока нет</div>`;
}
const TIER_EMOJI = {bronza: "🥉", silver: "🥈", gold: "🥇"};
const CL_T = {
  uz: {hello: "Salom, {n}! 👋", this_month: "Shu oy", other_months: "Boshqa oylar ›", bm_close: "Yopish ˄", total_buy: "Jami xaridlar", bm_cnt: "{n} ta xarid", bm_ret: "qaytarish", bm_buy: "Xarid", bm_ret_t: "Qaytarish", bm_list: "Xaridlar ›", bm_none: "Bu oyda xaridlar yo'q", bm_more: "Barcha xaridlar ({n})", bm_months: ["Yanvar","Fevral","Mart","Aprel","May","Iyun","Iyul","Avgust","Sentabr","Oktabr","Noyabr","Dekabr"], bm_since: "Oylar bo'yicha tarix {d} dan", rc_title: "🧾 Kvitansiyalar", rc_btn: "Kvitansiyalar", rc_sub: "Yetkazib berish kvitansiyalari", rc_n: "ta kvitansiya", rc_empty: "Hozircha kvitansiyalar yo'q — buyurtmangiz yuborilganda bu yerda paydo bo'ladi", rc_close: "Yopish uchun bosing", debt: "Qarzingiz · batafsil", debt_order: "Buyurtma", debt_one: "Qarz", debt_sum: "summa", debt_paid_lbl: "to'langan",
       debt_due: "muddat", debt_no_list: "Tafsilotlar hozircha mavjud emas — umumiy qarz yuqorida ko'rsatilgan", purchases: "xaridlar summasi", bonuses: "bonuslar", soon: "tez orada", invest: "Investitsiyalar",
       invest_soon: "Bo'lim tez orada paydo bo'ladi", soon_pill: "Tez orada ⏳", news: "📰 Yangiliklar",
       no_news: "Hozircha yangiliklar yo'q", no_phone: "raqam ko'rsatilmagan", client: "Mijoz",
       finish_reg: "📱 Ro'yxatdan o'tishni bot bilan chatda yakunlang — shunda xaridlaringiz va bonuslaringizni topamiz.",
       birth: "🎂 Tug'ilgan kun", photo: "Rasm yuklanmoqda…",
       billz_not_found: "Raqamingiz hali do'kon bazasida yo'q — birinchi xariddan keyin bu yerda xaridlar va bonuslar paydo bo'ladi",
       billz_error: "Ma'lumotni hozir olib bo'lmadi, keyinroq yangilanadi", refresh: "🔄 Yangilash", refreshing: "⏳ Yangilanmoqda…",
       su_kicker: "Bronza → Silver", su_title: "Silver darajasiga ko'tariling ✨", su_p1: "🏷 Maxsus Silver narxlar",
       su_p2: "👤 Shaxsiy menejer — tanlash va buyurtmada yordam", su_p3: "🔒 Yopiq takliflar va yangi kolleksiyalar birinchi bo'lib",
       su_cta: "🥈 Silver bo'lish →",
       channel_open: "Kanal ochiladi — «Qo'shilish so'rovi»ni bosing, bot darhol tasdiqlaydi ✅",
       channel_sub: "Xaridorlar uchun yopiq kanal — shaxsiy havola"},
  ru: {hello: "Здравствуйте, {n}! 👋", this_month: "Этот месяц", other_months: "Другие месяцы ›", bm_close: "Свернуть ˄", total_buy: "Всего покупок", bm_cnt: "покупок: {n}", bm_ret: "возврат", bm_buy: "Покупка", bm_ret_t: "Возврат", bm_list: "Покупки ›", bm_none: "В этом месяце покупок нет", bm_more: "Все покупки ({n})", bm_months: ["Январь","Февраль","Март","Апрель","Май","Июнь","Июль","Август","Сентябрь","Октябрь","Ноябрь","Декабрь"], bm_since: "История по месяцам — с {d}", rc_title: "🧾 Квитанции", rc_btn: "Квитанции", rc_sub: "Квитанции о доставке", rc_n: "шт.", rc_empty: "Квитанций пока нет — появятся здесь, когда ваш заказ отправят", rc_close: "Нажмите, чтобы закрыть", debt: "Ваш долг · подробнее", debt_order: "Заказ", debt_one: "Долг", debt_sum: "сумма", debt_paid_lbl: "оплачено",
       debt_due: "до", debt_no_list: "Подробности пока недоступны — общий долг указан выше", purchases: "сумма покупок", bonuses: "бонусы", soon: "скоро", invest: "Инвестиции",
       invest_soon: "Раздел скоро появится", soon_pill: "Скоро ⏳", news: "📰 Новости",
       no_news: "Новостей пока нет", no_phone: "номер не указан", client: "Клиент",
       finish_reg: "📱 Завершите регистрацию в чате с ботом — так мы найдём ваши покупки и бонусы.",
       birth: "🎂 День рождения", photo: "Загружаю фото…",
       billz_not_found: "Вашего номера пока нет в базе магазина — после первой покупки здесь появятся покупки и бонусы",
       billz_error: "Сейчас не удалось получить данные, обновится позже", refresh: "🔄 Обновить", refreshing: "⏳ Обновляю…",
       su_kicker: "Bronza → Silver", su_title: "Повысьте уровень до Silver ✨", su_p1: "🏷 Специальные цены Silver",
       su_p2: "👤 Личный менеджер — поможет с выбором и заказом", su_p3: "🔒 Закрытые предложения и новые коллекции первыми",
       su_cta: "🥈 Стать Silver →",
       channel_open: "Откроется канал — нажмите «Подать заявку», бот сразу одобрит ✅",
       channel_sub: "Закрытый канал для покупателей — личная ссылка"},
  en: {hello: "Hello, {n}! 👋", this_month: "This month", other_months: "Other months ›", bm_close: "Collapse ˄", total_buy: "Total purchases", bm_cnt: "{n} purchases", bm_ret: "return", bm_buy: "Purchase", bm_ret_t: "Return", bm_list: "Purchases ›", bm_none: "No purchases this month", bm_more: "All purchases ({n})", bm_months: ["January","February","March","April","May","June","July","August","September","October","November","December"], bm_since: "Monthly history since {d}", rc_title: "🧾 Receipts", rc_btn: "Receipts", rc_sub: "Delivery receipts", rc_n: "receipts", rc_empty: "No receipts yet — they will appear here when your order is shipped", rc_close: "Tap to close", debt: "Your debt · details", debt_order: "Order", debt_one: "Debt", debt_sum: "amount", debt_paid_lbl: "paid",
       debt_due: "due", debt_no_list: "Details are not available yet — the total debt is shown above", purchases: "total purchases", bonuses: "bonuses", soon: "soon", invest: "Investments",
       invest_soon: "This section is coming soon", soon_pill: "Soon ⏳", news: "📰 News",
       no_news: "No news yet", no_phone: "no phone number", client: "Client",
       finish_reg: "📱 Please finish registration in the bot chat so we can find your purchases and bonuses.",
       birth: "🎂 Birthday", photo: "Uploading photo…",
       billz_not_found: "Your number isn't in the store database yet — purchases and bonuses will appear after your first purchase",
       billz_error: "Couldn't get the data right now, it will update later", refresh: "🔄 Refresh", refreshing: "⏳ Refreshing…",
       su_kicker: "Bronza → Silver", su_title: "Upgrade to Silver ✨", su_p1: "🏷 Special Silver prices",
       su_p2: "👤 A personal manager to help you choose and order", su_p3: "🔒 Private offers and new collections first",
       su_cta: "🥈 Become Silver →",
       channel_open: "The channel will open — tap «Request to join», the bot approves it right away ✅",
       channel_sub: "Private channel for our customers — personal link"},
};
const ct = k => (CL_T[(data && data.client && data.client.lang) || "uz"] || CL_T.uz)[k];
function renderClient() {
  const c = data.client;
  langSwitch("cl-langsw", [["uz", "🇺🇿 UZ"], ["ru", "🇷🇺 RU"], ["en", "🇬🇧 EN"]], c.lang,
             l => action("/api/client_lang", {lang: l}));
  $("cl-ava").innerHTML = avatar(c.id, c.name || "?", c.ava_v);
  $("cl-ring").className = "ava tier-ring " + c.tier;
  $("cl-badge").textContent = TIER_EMOJI[c.tier] || "💎";
  $("cl-tier").className = "tier-pill " + c.tier;
  $("cl-tier").textContent = (TIER_EMOJI[c.tier] || "") + " " + c.tier_title;
  document.querySelectorAll("#view-client [data-t]").forEach(el => el.textContent = ct(el.dataset.t));
  $("cl-name").textContent = c.name || ct("client");
  $("cl-hello").textContent = c.first ? ct("hello").replace("{n}", c.first) : "";
  $("cl-hello").classList.toggle("hidden", !c.first);
  $("cl-phone").textContent = c.phone || ct("no_phone");
  $("cl-birth").textContent = c.birth ? `${ct("birth")}: ${c.birth}` : "";
  $("cl-birth").classList.toggle("hidden", !c.birth);
  $("cl-nophone").classList.toggle("hidden", !!(c.phone && c.registered));
  // покупки и бонусы из BILLZ
  const bz = c.billz || {}, cur = {uz: "so'm", ru: "сум", en: "UZS"}[c.lang] || "";
  const money = v => v === null || v === undefined ? "—" : Math.floor(v).toLocaleString("ru-RU") + " " + cur;
  ["cl-st-buy", "cl-st-bonus"].forEach(id => $(id).classList.toggle("soon-stat", !bz.enabled));
  document.querySelectorAll("#cl-st-buy em, #cl-st-bonus em").forEach(e => e.classList.toggle("hidden", !!bz.enabled));
  $("cl-buy").textContent = bz.enabled && bz.linked ? money(bz.purchases) : "—";
  $("cl-st-month").classList.toggle("hidden", !(bz.enabled && bz.linked));
  $("cl-bm").classList.toggle("hidden", !(bz.enabled && bz.linked && bmOpen));
  $("cl-st-buy").style.gridColumn = bz.enabled && bz.linked ? "" : "1/-1";
  if (bz.enabled && bz.linked) loadBuyMonths(money, bz.synced);
  $("cl-bonus").textContent = bz.enabled && bz.linked ? money(bz.balance) : "—";
  if (c.erp) {  // ERP — основной: баллы и замороженный бонус из своего учёта
    $("cl-st-bonus").classList.remove("soon-stat");
    $("cl-bonus").textContent = money(c.erp.points);
  }
  const fr = c.erp && c.erp.frozen;
  $("cl-frozen").textContent = fr ? `🧊 ${money(c.erp.frozen)} → ${c.erp.frozen_until.split("-").reverse().join(".")}` : "";
  $("cl-frozen").classList.toggle("hidden", !fr);
  const debt = bz.enabled && bz.linked ? +(bz.debt || 0) : 0;
  $("cl-debt").classList.toggle("hidden", !(debt > 0));
  $("cl-debt-sum").textContent = debt > 0 ? money(debt) : "";
  $("cl-debt").onclick = () => toggleDebts(money);
  if (debtOpen && debt > 0) loadDebts(money);
  const note = !bz.enabled ? "" : bz.error && !bz.linked ? ct("billz_error") : !bz.linked ? ct("billz_not_found") : "";
  $("cl-billz-note").textContent = note; $("cl-billz-note").classList.toggle("hidden", !note);
  $("cl-refresh-row").classList.toggle("hidden", !bz.enabled);
  $("cl-refresh").textContent = ct("refresh") + (bz.synced ? " · " + bz.synced.slice(11, 16) : "");
  $("cl-news").innerHTML = data.news.length ? newsHtml(data.news, false) : `<div class="empty">${ct("no_news")}</div>`;
  $("cl-silver").classList.toggle("hidden", !c.upgrade);
  $("cl-silver").dataset.url = c.upgrade_soon ? "" : (c.upgrade || "");
  $("cl-silver").classList.toggle("su-off", !!c.upgrade_soon);
  $("cl-silver").querySelector(".su-cta").textContent = c.upgrade_soon ? ct("soon_pill") : ct("su_cta");
  $("cl-rc-staff").classList.toggle("hidden", !c.staff);
  document.querySelectorAll("#view-client [data-sx]").forEach(el => el.textContent = sx(el.dataset.sx));
  $("cl-catalog-s").textContent = cgS("sub");
  $("cl-receipts-s").textContent = c.receipts ? `${c.receipts} ${ct("rc_n")}` : ct("rc_sub");
  $("cl-channel").classList.toggle("hidden", !c.channel);
  $("cl-channel-t").textContent = (c.channel || "").replace(/^[^\p{L}]+/u, "");
  $("cl-channel-s").textContent = ct("channel_sub");
}
$("cl-silver").onclick = () => {
  const url = $("cl-silver").dataset.url;
  if (!url) return toast(ct("soon_pill"));
  if (tg.HapticFeedback) tg.HapticFeedback.impactOccurred && tg.HapticFeedback.impactOccurred("medium");
  if (/^https:\/\/t\.me\//.test(url) && tg.openTelegramLink) tg.openTelegramLink(url);
  else if (tg.openLink) tg.openLink(url); else location.href = url;
};
$("cl-channel").onclick = async () => {
  const b = $("cl-channel"); if (b.disabled) return; b.disabled = true;
  try {
    const r = await api("/api/client_channel");
    if (tg.HapticFeedback) tg.HapticFeedback.notificationOccurred(r.ok ? "success" : "warning");
    if (r.status === "already" && r.link) {  // уже в канале — просто открыть его
      toast(r.msg);
      setTimeout(() => { if (tg.openTelegramLink) tg.openTelegramLink(r.link); else location.href = r.link; }, 400);
    } else if (r.status === "link" && r.link) {
      toast(ct("channel_open"));
      setTimeout(() => { if (tg.openTelegramLink) tg.openTelegramLink(r.link); else location.href = r.link; }, 600);
    } else if (r.status === "no_purchase") chNoBuy(r);
    else toast(r.msg);
  } catch (e) { toast(e.message); }
  b.disabled = false;
};
/* «📢 Канал» без покупок — заметное окно с кнопкой «Написать менеджеру» (свой менеджер или общий) */
function chNoBuy(r) {
  const [head, ...rest] = String(r.msg || "").replace(/^📢\s*/, "").split(". ");
  invSheet(`<div style="text-align:center;padding:6px 4px 2px">
    <div style="font-size:54px;line-height:1">📢</div>
    <div style="font-size:19px;font-weight:800;margin:12px 0 6px">${esc(head)}${rest.length ? "." : ""}</div>
    <div style="font-size:15px;line-height:1.45;opacity:.85">${esc(rest.join(". "))}</div>
    ${r.mgr && r.mgr.url ? `<button class="btn btn-main" id="ch-mgr" style="width:100%;margin-top:18px;font-size:16px">${esc(r.mgr_btn || "✍️")}</button>
      <div class="hint" style="font-size:12.5px;margin-top:6px">👤 ${esc(r.mgr.name)}</div>` : ""}
    <button class="btn btn-soft" id="ch-close" style="width:100%;margin-top:10px">${esc(r.close || "OK")}</button></div>`);
  $("ch-close").onclick = invSheetClose;
  if ($("ch-mgr")) $("ch-mgr").onclick = () => { const u = r.mgr.url; invSheetClose();
    if (u.startsWith("https://t.me/") && tg.openTelegramLink) tg.openTelegramLink(u); else if (tg.openLink) tg.openLink(u); else location.href = u; };
}

/* ---------- квитанции о доставке ---------- */
let rcPicked = null, rcPhoto = null, rcFindT = null, rcStaff = false;  // rcStaff — раздел сотрудника (добавить квитанцию)
const rcT = k => rcStaff ? sx(k) : ct(k);
function openReceipts(staff) { rcStaff = staff; show("receipts"); }
$("cl-receipts").onclick = () => openReceipts(false);
$("cl-rc-staff").onclick = () => openReceipts(true);  // сотрудник в XUPING Bonus
$("go-receipts-me").onclick = () => openReceipts(true);
function renderRcForm() {
  const staff = rcStaff;
  document.querySelectorAll("#view-receipts [data-sx]").forEach(el => el.textContent = sx(el.dataset.sx));
  $("rc-form").classList.toggle("hidden", !staff);
  $("rc-h").textContent = staff ? sx("rc_recent") : ct("rc_title");
  if (!staff) return;
  $("rc-q").placeholder = sx("rc_q"); $("rc-note").placeholder = sx("rc_note");
  $("rc-q").classList.toggle("hidden", !!rcPicked);
  $("rc-picked").classList.toggle("hidden", !rcPicked);
  if (rcPicked) $("rc-picked").innerHTML = `<div class="rc-cl on"><div style="font-size:20px">👤</div><div style="flex:1;min-width:0">
      <b>${esc(rcPicked.name || rcPicked.phone)}</b><div class="hint" style="font-size:12px">${esc(rcPicked.phone)} · ${rcPicked.src.includes("bot") ? "🤖 " + sx("rc_bot") : sx("rc_nobot")}</div></div>
      <button class="link" id="rc-unpick">${sx("rc_change")}</button></div>`;
  if ($("rc-unpick")) $("rc-unpick").onclick = () => { rcPicked = null; $("rc-q").value = ""; $("rc-found").innerHTML = ""; renderRcForm(); $("rc-q").focus(); };
}
$("rc-q").oninput = () => {
  clearTimeout(rcFindT);
  const q = $("rc-q").value.trim();
  if (q.length < 3) { $("rc-found").innerHTML = ""; return; }
  rcFindT = setTimeout(async () => {
    let r; try { r = await api("/api/receipt_find", {q}); } catch (e) { $("rc-found").innerHTML = `<div class="empty">${esc(e.message)}</div>`; return; }
    if ($("rc-q").value.trim() !== q) return;
    const items = r.items || [];
    $("rc-found").innerHTML = items.length ? items.slice(0, 8).map((c, i) => `<div class="rc-cl" data-i="${i}"><div style="font-size:20px">${c.src.includes("bot") ? "🤖" : "👤"}</div>
        <div style="flex:1;min-width:0"><b>${esc(c.name || "—")}</b><div class="hint" style="font-size:12px">${esc(c.phone)}${c.src.includes("bot") ? " · " + sx("rc_bot") : ""}</div></div></div>`).join("")
      : `<div class="empty">${sx("rc_nf")}</div>`;
    document.querySelectorAll("#rc-found [data-i]").forEach(el => el.onclick = () => {
      rcPicked = items[+el.dataset.i]; $("rc-found").innerHTML = ""; renderRcForm();
    });
  }, 300);
};
$("rc-file").onchange = async ev => {
  const f = ev.target.files[0]; if (!f) return;
  try { rcPhoto = await reportJpeg(f); $("rc-prev").src = rcPhoto; $("rc-prev").classList.remove("hidden"); }
  catch (e) { toast(e.message); }
  ev.target.value = "";
};
$("rc-send").onclick = async () => {
  if (!rcPicked) return toast(sx("rc_pick"));
  if (!rcPhoto) return toast(sx("rc_need_photo"));
  const b = $("rc-send"); if (b.disabled) return; b.disabled = true;
  try {
    const r = await api("/api/receipt_add", {phone: rcPicked.phone, name: rcPicked.name, image: rcPhoto, note: $("rc-note").value});
    toast(r.msg);
    if (r.ok) {
      if (tg.HapticFeedback) tg.HapticFeedback.notificationOccurred("success");
      rcPicked = null; rcPhoto = null; $("rc-q").value = ""; $("rc-note").value = "";
      $("rc-prev").classList.add("hidden"); $("rc-prev").removeAttribute("src");
      renderRcForm(); loadReceipts();
    }
  } catch (e) { toast(e.message); }
  b.disabled = false;
};
async function loadReceipts() {
  const box = $("rc-list");
  if (!box.innerHTML) box.innerHTML = `<div class="empty">⏳</div>`;
  let r; try { r = await api("/api/receipts", {staff: rcStaff}); } catch (e) { box.innerHTML = `<div class="empty">${esc(e.message)}</div>`; return; }
  const items = r.items || [], staff = rcStaff;
  const dt = d => d.slice(8, 10) + "." + d.slice(5, 7) + "." + d.slice(0, 4) + " " + d.slice(11, 16);
  box.innerHTML = items.length ? `<div class="rc-grid">${items.map((x, i) => `<button class="rc-item" data-i="${i}">
      <img src="${x.url}" loading="lazy" alt="">
      <div>${staff ? `<b>${esc(x.client || x.phone)}</b>` : ""}<span class="hint">📅 ${dt(x.date)}</span>
        ${x.note ? `<div style="padding:2px 0 0;font-size:12px">💬 ${esc(x.note)}</div>` : ""}
        ${staff && x.by ? `<div class="hint" style="padding:2px 0 0;font-size:11px">👤 ${esc(x.by)}${x.in_bot ? "" : " · ⚠️ " + sx("rc_nobot")}</div>` : ""}</div></button>`).join("")}</div>`
    : `<div class="empty">${staff ? sx("rc_none") : ct("rc_empty")}</div>`;
  document.querySelectorAll("#rc-list [data-i]").forEach(el => el.onclick = () => rcView(items[+el.dataset.i], staff && (r.admin || items[+el.dataset.i].mine)));
}
function rcView(x, canDel) {
  const v = document.createElement("div"); v.id = "rc-viewer";
  v.innerHTML = `<img src="${x.url}" alt="">${x.note ? `<div class="hint">💬 ${esc(x.note)}</div>` : ""}
    <div class="hint" style="font-size:12px">${rcT("rc_close")}</div>
    ${canDel ? `<button class="btn btn-soft" id="rc-del" style="margin-top:12px">${sx("rc_del")}</button>` : ""}`;
  v.onclick = e => { if (e.target.id !== "rc-del") v.remove(); };
  document.body.appendChild(v);
  if (canDel) $("rc-del").onclick = async () => {
    if (!confirm(sx("rc_del_q"))) return;
    v.remove();
    try { const r = await api("/api/receipt_delete", {id: x.id}); toast(r.msg); } catch (e) { toast(e.message); }
    loadReceipts();
  };
}

/* ---------- покупки по месяцам (клиент) ---------- */
const BM_PAST = false;  // «Другие месяцы» (прошлые месяцы) — пока выключено по просьбе владельца, только «Этот месяц»
let bmData = null, bmMonth = null, bmKey = null, bmAll = false, bmOpen = false;
const bmSign = x => x.type === "RETURN" ? -Math.abs(x.total) : x.total;
const curYm = () => { const n = new Date(); return n.getFullYear() + "-" + String(n.getMonth() + 1).padStart(2, "0"); };
const bmOn = () => BM_PAST || !!data.erp_trial;  // пробно из ERP: список покупок этого месяца
$("cl-st-month").onclick = () => {
  if (!bmOn()) return;
  bmOpen = !bmOpen; bmMonth = curYm(); bmAll = false;
  $("cl-bm").classList.toggle("hidden", !bmOpen);
  $("cl-st-month").classList.toggle("open", bmOpen);
  $("cl-st-month").querySelector(".mc-more").textContent = ct(bmOpen ? "bm_close" : "other_months");
  if (tg.HapticFeedback) tg.HapticFeedback.selectionChanged && tg.HapticFeedback.selectionChanged();
  const cur = (data.client.lang && {uz: "so'm", ru: "сум", en: "UZS"}[data.client.lang]) || "";
  renderBuyMonth(v => v === null || v === undefined ? "—" : Math.floor(v).toLocaleString("ru-RU") + " " + cur);
};
const ymOf = d => d.slice(0, 7);
const ymShift = (ym, k) => { const [y, m] = ym.split("-").map(Number), t = new Date(y, m - 1 + k, 1);
  return t.getFullYear() + "-" + String(t.getMonth() + 1).padStart(2, "0"); };
async function loadBuyMonths(money, synced) {
  const key = (synced || "") + "|" + data.client.id;
  if (bmData && bmKey === key) return renderBuyMonth(money);
  bmKey = key;
  try { bmData = await api("/api/client_purchases"); } catch (e) { bmData = {items: []}; }
  renderBuyMonth(money);
}
function renderBuyMonth(money) {
  const items = (bmData && bmData.items) || [];
  const cur = curYm();
  const first = items.length ? ymOf(items[items.length - 1].date) : cur;
  // плитка «Этот месяц»
  const mine = items.filter(x => ymOf(x.date) === cur);
  $("cl-month").textContent = money(mine.reduce((a, x) => a + bmSign(x), 0));
  $("cl-month-cnt").textContent = mine.length ? ct("bm_cnt").replace("{n}", mine.filter(x => x.type !== "RETURN").length) : ct("bm_none");
  $("cl-st-month").querySelector(".mc-more").textContent = ct(bmOpen ? "bm_close" : BM_PAST ? "other_months" : "bm_list");
  $("cl-st-month").querySelector(".mc-more").classList.toggle("hidden", !bmOn());
  $("cl-st-month").style.cursor = bmOn() ? "" : "default";
  if (!bmMonth) bmMonth = cur;
  const [y, m] = bmMonth.split("-").map(Number);
  $("bm-title").textContent = ct("bm_months")[m - 1] + " " + y;
  const list = items.filter(x => ymOf(x.date) === bmMonth);
  const sum = list.reduce((a, x) => a + bmSign(x), 0), cnt = list.filter(x => x.type !== "RETURN").length;
  $("bm-sum").textContent = list.length ? money(sum) : "—";
  $("bm-cnt").textContent = list.length ? ct("bm_cnt").replace("{n}", cnt) : ct("bm_none");
  const dt = d => d.slice(8, 10) + "." + d.slice(5, 7) + " " + d.slice(11, 16);
  const show = bmAll ? list : list.slice(0, 5);
  $("bm-list").innerHTML = show.map(x => `<div class="bm-row"><span>${x.type === "RETURN" ? "↩️ " + ct("bm_ret_t") : "🛍 " + ct("bm_buy")} · ${dt(x.date)}${x.shop ? ` <span class="hint">· ${esc(x.shop)}</span>` : ""}</span>
      <b style="${x.type === "RETURN" ? "color:var(--red)" : ""}">${x.type === "RETURN" ? "−" : ""}${money(Math.abs(x.total))}</b></div>`).join("")
    + (list.length > 5 && !bmAll ? `<button class="link" id="bm-more" style="display:block;margin:8px auto 0;font-size:13px">${ct("bm_more").replace("{n}", list.length)}</button>` : "")
    + (bmData && bmData.since && bmMonth <= ymOf(bmData.since) ? `<div class="hint" style="font-size:11.5px;text-align:center;margin-top:6px">${ct("bm_since").replace("{d}", bmData.since.split("-").reverse().join("."))}</div>` : "");
  if ($("bm-more")) $("bm-more").onclick = e => { e.stopPropagation(); bmAll = true; renderBuyMonth(money); };
  $("bm-prev").disabled = bmMonth <= first || !BM_PAST;
  $("bm-next").disabled = bmMonth >= cur || !BM_PAST;
  $("bm-prev").onclick = e => { e.stopPropagation(); bmMonth = ymShift(bmMonth, -1); bmAll = false; renderBuyMonth(money); };
  $("bm-next").onclick = e => { e.stopPropagation(); bmMonth = ymShift(bmMonth, 1); bmAll = false; renderBuyMonth(money); };
}
let debtOpen = false;
function toggleDebts(money) {
  debtOpen = !debtOpen;
  $("cl-debt-list").classList.toggle("hidden", !debtOpen);
  $("cl-debt-arrow").style.transform = debtOpen ? "rotate(90deg)" : "";
  if (debtOpen) loadDebts(money);
}
async function loadDebts(money) {
  const box = $("cl-debt-list");
  if (!box.innerHTML) box.innerHTML = `<div class="empty">⏳</div>`;
  let r; try { r = await api("/api/client_debts"); } catch (e) { box.innerHTML = `<div class="empty">${esc(e.message)}</div>`; return; }
  const items = r.items || [];
  const dt = d => d ? d.split("-").reverse().join(".") : "";
  box.innerHTML = items.length ? items.map(d => `
    <div class="inv" style="padding:10px 0">
      <div class="inv-top"><b>${d.order ? ct("debt_order") + " №" + esc(String(d.order)) : ct("debt_one")}</b>
        <b style="color:var(--red);white-space:nowrap">${money(d.left)}</b></div>
      <div class="inv-sub hint"><span>${ct("debt_sum")}: ${money(d.amount)}${d.paid ? " · " + ct("debt_paid_lbl") + ": " + money(d.paid) : ""}</span>
        ${d.due ? `<span style="${d.overdue ? "color:var(--red);font-weight:700" : ""}">${d.overdue ? "⏰ " : "📅 "}${ct("debt_due")} ${dt(d.due)}</span>` : ""}</div>
    </div>`).join("") : `<div class="hint" style="font-size:13px">${ct("debt_no_list")}</div>`;
}
let bzTimer = null, bzItems = [], bzPoll = null;
async function loadClients(more = false) {
  let r;
  try { r = await api("/api/billz_base", {q: $("cl-search").value, offset: more ? bzLoaded : 0}); }
  catch (e) { $("cl-list").innerHTML = `<div class="empty">${esc(e.message)}</div>`; return; }
  bzItems = more ? bzItems.concat(r.items) : r.items;
  bzLoaded = r.loaded_store;
  const st = r.status || {};
  $("cl-total").textContent = `всего: ${r.total}`;
  const line = !r.enabled ? "" : st.running
    ? `⏳ Загружается база магазина… ${st.loaded || 0}${st.total ? " из " + st.total : ""}`
    : st.error ? `⚠️ База магазина не загрузилась: ${esc(st.error)}`
    : st.at ? `🤖 в боте: ${r.in_bot} · база магазина: ${st.at}` : "База магазина ещё не загружалась";
  $("bz-status").innerHTML = line ? `<span style="flex:1">${line}</span>` +
    (!st.running ? `<button class="btn btn-soft btn-sm" id="bz-refresh">🔄</button>` : "") : "";
  $("bz-status").classList.toggle("hidden", !line);
  if ($("bz-refresh")) $("bz-refresh").onclick = async () => { await action("/api/billz_base", {action: "refresh"}); loadClients(); };
  clearTimeout(bzPoll);
  if (st.running) bzPoll = setTimeout(() => view === "clients" && loadClients(), 3000);
  const money = v => Math.round(v || 0).toLocaleString("ru-RU");
  const tiers = data.tiers || {};
  $("cl-list").innerHTML = bzItems.length ? bzItems.map(c => {
    const meta = [esc(c.phone || "номер не указан")];
    if (c.birth) meta.push("🎂 " + c.birth);
    if (c.last_tx) meta.push("🛍 " + c.last_tx.split("-").reverse().join("."));
    if (c.imported) meta.push("📥 из прежнего бота");
    else if (c.bot_id) meta.push((c.lang || "—").toUpperCase() + " · с " + c.since);
    // статус — только по подписке на каналы (subs.py): здесь только показ
    const right = `<span class="badge" style="white-space:nowrap">${esc(tiers[c.tier] || tiers.bronza || "")}</span>`;
    const bonus = c.balance ? `<span style="color:var(--green);font-weight:700">🎁 ${money(c.balance)}</span>` : "";
    return `<div class="cl-row" data-cc="${c.bot_id ? "b:" + c.bot_id : "s:" + esc(c.store_id || "")}" style="cursor:pointer"><div style="font-size:20px">${TIER_EMOJI[c.tier] || (c.bot_id ? "🤖" : "👤")}</div>
      <div style="flex:1;min-width:0"><b>${esc(c.name)}</b>${c.bot_id ? ` <span class="chip active" style="font-size:10.5px;padding:2px 7px">в боте</span>` : ""}
        <div class="hint" style="font-size:12px">${meta.join(" · ")}</div>${bonus ? `<div style="font-size:12.5px;margin-top:2px">${bonus}</div>` : ""}</div>
      ${right}</div>`;
  }).join("") + (r.more ? `<button class="btn btn-soft" style="width:100%;margin-top:10px" id="bz-more">Показать ещё (${r.more})</button>` : "")
    : `<div class="empty">${$("cl-search").value.trim() ? "Никого не нашли" : "Клиентов пока нет"}</div>`;
  if ($("bz-more")) $("bz-more").onclick = () => loadClients(true);
  document.querySelectorAll("#cl-list [data-cc]").forEach(r => r.onclick = e => {
    if (e.target.closest("select")) return;
    const [k, v] = r.dataset.cc.split(":"); ccKey = k === "b" ? {bot_id: +v} : {store_id: v}; show("ccard"); loadCard();
  });
}
let bzLoaded = 0;
let impName = "";
let impXlsx = null;  // Excel-файл (.xlsx) читает сервер
$("imp-file").onchange = async e => {
  const f = e.target.files[0]; if (!f) return;
  if (f.size > 3_000_000) return toast("Файл слишком большой");
  if (/\.xlsx$/i.test(f.name)) {
    impXlsx = await new Promise(ok => { const fr = new FileReader(); fr.onload = () => ok(fr.result); fr.readAsDataURL(f); });
    $("imp-text").value = `📊 Excel: ${f.name} — нажмите «Загрузить»`;
  } else { impXlsx = null; $("imp-text").value = await f.text(); }
  impName = f.name;
  e.target.value = "";
  toast(`Файл «${f.name}» выбран — нажмите «Загрузить»`);
};
$("imp-text").oninput = () => { impXlsx = null; };
function fmtDT(v) { return v ? String(v).slice(0, 16).split(" ").join(" ").replace(/^(\d{4})-(\d{2})-(\d{2})/, "$3.$2.$1") : "—"; }
async function openImports() {
  invSheet(`<h3>📋 Журнал импортов</h3><div class="hint" style="font-size:12.5px;margin-bottom:10px">Каждый загруженный файл — отдельной строкой. «Отменить» убирает только тех клиентов, которых добавил этот файл и которые ещё не пользуются ботом.</div><div id="imp-list"><div class="hint">⏳ Загружаю…</div></div>`);
  let r; try { r = await api("/api/import_list", {}); } catch (e) { $("imp-list").innerHTML = `<div class="hint">${esc(e.message)}</div>`; return; }
  if (!r.items.length) { $("imp-list").innerHTML = `<div class="hint">Импортов пока не было.</div>`; return; }
  $("imp-list").innerHTML = r.items.map(x => `<div class="card" style="padding:12px;margin-bottom:8px">
    <div style="display:flex;justify-content:space-between;gap:8px"><b style="font-size:14px;word-break:break-all">${esc(x.filename)}</b><span class="hint" style="font-size:12px;white-space:nowrap">${esc(fmtDT(x.at))}</span></div>
    <div class="hint" style="font-size:12.5px;margin:6px 0">Строк: ${x.total} · добавлено: ${x.added}${x.updated ? " · номер дополнен: " + x.updated : ""} · уже были: ${x.existing}${x.bad ? " · не понято: " + x.bad : ""}</div>
    ${x.undone_at ? `<div class="hint" style="font-size:12.5px;color:#e57373">↩️ Отменён ${esc(fmtDT(x.undone_at))}</div>`
      : x.live ? `<button class="btn btn-soft" style="width:100%;margin-top:4px" data-undo="${x.id}">↩️ Отменить импорт (удалить ${x.live})</button>`
      : `<div class="hint" style="font-size:12.5px">Удалять нечего: все клиенты уже пользуются ботом или связаны с BILLZ.</div>`}
  </div>`).join("");
  document.querySelectorAll("[data-undo]").forEach(b => b.onclick = async () => {
    const id = +b.dataset.undo;
    let d; try { d = await api("/api/import_undo", {id, dry: true}); } catch (e) { return toast(e.message); }
    tg.showConfirm(`Удалить ${d.remove} клиентов из этого импорта?\nОставим: ${d.kept} (уже пользуются ботом или связаны с BILLZ).`, async ok => {
      if (!ok) return;
      try { const r2 = await api("/api/import_undo", {id}); toast(r2.msg || "Готово"); if (r2.ok) { loadClients(); openImports(); } }
      catch (e) { toast(e.message); }
    });
  });
}
$("imp-log").onclick = () => openImports();
$("imp-go").onclick = async () => {
  const text = $("imp-text").value.trim(); if (!text && !impXlsx) return toast("Выберите файл или вставьте список ID");
  try { const r = await api("/api/import_clients", Object.assign(impXlsx ? {xlsx: impXlsx} : {text}, {name: impName})); toast(r.msg);
    if (r.ok) { $("imp-text").value = ""; impXlsx = null; impName = ""; loadClients(); load(); } }
  catch (e) { toast(e.message); }
};
/* ---------- карточка клиента ---------- */
let ccKey = null, ccData = null;
async function loadCard() {
  $("cc-body").innerHTML = `<div class="card empty">⏳ Загружаю данные клиента…</div>`;
  try { ccData = await api("/api/client_card", ccKey); } catch (e) { $("cc-body").innerHTML = `<div class="card empty">${esc(e.message)}</div>`; return; }
  renderCard();
}
function renderCard() {
  const c = ccData, k = c.card || {}, m = v => v === null || v === undefined ? "—" : Math.round(v).toLocaleString("ru-RU");
  const dt = v => v ? String(v).slice(0, 10).split("-").reverse().join(".") : "—";
  const tiers = data.tiers || {};
  const hist = c.history || {}, h = c.purchases || [];
  const sales = h.filter(x => x.type === "SALE"), ret = h.filter(x => x.type === "RETURN");
  const initials = (c.name || "?").split(" ").map(x => x[0] || "").join("").slice(0, 2).toUpperCase();
  $("cc-body").innerHTML = `
    <div class="card"><div class="member"><div class="ava tier-ring ${c.tier}" style="width:72px;height:72px;padding:3px"><div style="font-size:24px">${esc(initials)}</div></div>
      <div style="flex:1;min-width:0"><b style="font-size:20px">${esc(c.name)}</b>
        <div class="hint" style="font-size:13.5px">${c.phone ? `<a href="tel:${esc(c.phone)}" style="color:var(--ea, #b9a2ff)">${esc(c.phone)}</a>` : "номер не указан"}${c.birth ? " · 🎂 " + dt(c.birth) : ""}</div>
        <div style="margin-top:6px">${c.in_bot ? '<span class="badge">🤖 в боте</span>' : ""}${c.lang ? `<span class="badge">${c.lang.toUpperCase()}</span>` : ""}${c.since ? `<span class="badge">с ${dt(c.since)}</span>` : ""}
          ${(k.group_names || []).map(g => `<span class="badge">👥 ${esc(g)}</span>`).join("")}${(k.tag_names || []).map(g => `<span class="badge">🏷 ${esc(g)}</span>`).join("")}</div></div></div>
      <div id="cc-tier" style="margin:12px 0 0;padding:11px 14px;border-radius:12px;background:var(--card2);font-weight:700">${esc(tiers[c.tier] || c.tier)}
        <div class="hint" style="font-size:12px;font-weight:400;margin-top:2px">Статус — только по подписке (каналы Silver / Gold)</div></div>
      <div class="hint" style="font-size:12.5px;margin:10px 0 4px">👤 Личный менеджер — клиент видит его в боте (Silver и Gold)</div>
      <select id="cc-manager"><option value="0">— не назначен —</option>${(c.managers || []).map(e => `<option value="${e.id}" ${e.id === c.manager ? "selected" : ""}>${esc(e.name)}</option>`).join("")}</select></div>
    ${c.card_error ? `<div class="card hint" style="font-size:13px">⚠️ BILLZ: ${esc(c.card_error)}</div>` : ""}
    ${c.card ? `<div class="card"><b style="font-size:18px">📊 Статистика (BILLZ)</b>
      <div class="inv-tiles" style="grid-template-columns:1fr 1fr;margin-top:10px">
        <div><b>${m(k.purchase_amount)}</b><span>сумма покупок</span></div><div><b style="color:var(--green)">${m(k.balance)}</b><span>бонусы</span></div>
        <div><b>${m(k.visits_count)}</b><span>визитов</span></div><div><b>${m(k.average_purchase_amount)}</b><span>средний чек</span></div>
        <div><b>${m(k.top_transaction)}</b><span>крупнейшая покупка</span></div><div><b style="${k.debt_amount ? "color:var(--red)" : ""}">${m(k.debt_amount)}</b><span>долг</span></div></div>
      <div class="kv"><span>Первая покупка</span><b>${dt(k.first_purchase_date)}</b></div>
      <div class="kv"><span>Последняя покупка</span><b>${dt(k.last_purchase_date)}</b></div>
      ${k.average_discount ? `<div class="kv"><span>Средняя скидка</span><b>${Math.round(k.average_discount * 10) / 10}%</b></div>` : ""}
      ${k.registered_shop_name ? `<div class="kv"><span>Магазин регистрации</span><b>${esc(k.registered_shop_name)}</b></div>` : ""}
      ${(k.cards || []).length ? `<div class="kv"><span>Карты</span><b>${k.cards.map(esc).join(", ")}</b></div>` : ""}
      ${c.erp_points ? `<div class="kv"><span>🧾 Баллы ERP</span><b>${m(c.erp_points)}</b></div>` : ""}</div>` : ""}
    ${dmCard(c.bot_id ? "client" : "", c.bot_id, "Клиент ещё не в боте — написать ему нельзя (нужно, чтобы он хоть раз нажал /start).")}
    <div class="card"><b style="font-size:18px">📝 Заметки</b>
      ${(k.notes || []).map(n => `<div class="pen"><div class="tt">${esc(n.text)}<div class="hint" style="font-size:11.5px">BILLZ · ${esc(n.at)}</div></div></div>`).join("")}
      <textarea id="cc-note" rows="3" maxlength="1000" placeholder="Ваша заметка о клиенте…" style="margin-top:10px">${esc(c.note)}</textarea>
      <button class="btn btn-soft" style="width:100%" id="cc-note-save">Сохранить заметку</button></div>
    ${c.debts.length ? `<div class="card"><b style="font-size:18px">💳 Долги</b>${c.debts.map(d => `<div class="inv" style="padding:10px 0">
      <div class="inv-top"><b>${d.order ? "Заказ №" + esc(String(d.order)) : "Долг"}</b><b style="color:var(--red)">${m(d.left)}</b></div>
      <div class="inv-sub hint"><span>сумма ${m(d.amount)}${d.paid ? " · оплачено " + m(d.paid) : ""}</span>${d.due ? `<span style="${d.overdue ? "color:var(--red);font-weight:700" : ""}">${d.overdue ? "⏰" : "📅"} до ${dt(d.due)}</span>` : ""}</div></div>`).join("")}</div>` : ""}
    <div class="card"><div class="head"><b style="font-size:18px">🛍 История покупок</b><span class="hint" style="font-size:12.5px">${sales.length} покупок${ret.length ? ` · ${ret.length} возвр.` : ""}</span></div>
      <div class="hint" style="font-size:12px;margin-bottom:6px">${hist.from ? `Из BILLZ с ${dt(hist.from)}${hist.running ? " · загружается…" : ""}` : "История из BILLZ ещё не загружена"}
        <button class="link" id="cc-hist" style="font-size:12px">🔄 ${hist.from ? "Обновить за год" : "Загрузить за год"}</button></div>
      ${h.length ? h.map(x => `<div class="sale"><div class="inv-top"><b style="${x.type === "RETURN" ? "color:var(--red)" : ""}">${x.type === "RETURN" ? "↩️ Возврат" : x.type === "EXCHANGE" ? "🔁 Обмен" : "🛍 Покупка"} · ${dt(x.date)} ${x.date.slice(11, 16)}</b>
        <b style="${x.type === "RETURN" ? "color:var(--red)" : ""}">${m(x.total)}</b></div>
        <div class="pmeta"><span>📍 ${esc(x.shop)}</span>${x.seller ? `<span>👤 ${esc(x.seller)}</span>` : ""}${x.units ? `<span>${x.units} ед.</span>` : ""}${x.receipt ? `<span>#${esc(x.receipt)}</span>` : ""}</div>
        <div class="pmeta">${x.pays.map(p => `<span>${p.icon} ${esc(p.name)} ${m(p.sum)}</span>`).join("")}</div></div>`).join("")
      : `<div class="empty">Покупок не найдено</div>`}
      ${c.erp_sales.length ? `<div class="hint" style="font-size:12.5px;margin-top:8px">🧾 В нашем учёте: ${c.erp_sales.map(x => `№${x.id} ${dt(x.date)} — ${m(x.amount)}`).join(" · ")}</div>` : ""}</div>`;
  $("cc-manager").onchange = e => action("/api/client_manager", {user_id: c.bot_id || 0, store_id: c.store_id || "", manager: +e.target.value});
  $("cc-note-save").onclick = () => api("/api/client_card", {action: "note", phone: c.phone, name: c.name, note: $("cc-note").value})
    .then(r => toast(r.msg)).catch(e => toast(e.message));
  bindDm("client");
  $("cc-hist").onclick = () => api("/api/client_card", {action: "history"}).then(r => { toast(r.msg); setTimeout(loadCard, 8000); }).catch(e => toast(e.message));
}
/* Личное сообщение в бот (карточка клиента / сотрудника) */
const dmDraft = {};  // черновик не теряется при автообновлении кабинета
function dmCard(kind, to, noText) {
  if (!kind) return noText ? `<div class="card hint" style="font-size:13px">✉️ ${esc(noText)}</div>` : "";
  return `<div class="card" id="dm-card-${kind}" data-kind="${kind}" data-to="${to}"><b style="font-size:18px">✉️ Сообщение в бот</b>
    <div class="hint" style="font-size:12.5px;margin:2px 0 8px">Придёт ${kind === "client" ? "клиенту в бот клиентов" : "сотруднику в бот RADI TEAM"} от имени бота. {name} — имя.</div>
    <textarea id="dm-text-${kind}" rows="3" maxlength="4000" placeholder="Например: {name}, ваш заказ готов — ждём вас в магазине 💎">${esc(dmDraft[kind + to] || "")}</textarea>
    <button class="btn btn-main" style="width:100%" id="dm-send-${kind}">Отправить</button></div>`;
}
function bindDm(kind) {
  const card = $("dm-card-" + kind); if (!card) return;
  const key = kind + card.dataset.to, ta = $("dm-text-" + kind), btn = $("dm-send-" + kind);
  ta.oninput = () => { dmDraft[key] = ta.value; };
  btn.onclick = async () => {
    const text = ta.value.trim(); if (!text) return toast("Напишите сообщение");
    btn.disabled = true;
    try { const r = await api("/api/direct_message", {to: +card.dataset.to, kind, text});
      toast(r.msg); if (r.ok) { ta.value = ""; delete dmDraft[key]; } } catch (e) { toast(e.message); }
    btn.disabled = false;
  };
}
function renderClientsAdmin(user = false) {
  if (!user && bzItems.length) return;  // автообновление кабинета не сбрасывает открытый список
  clearTimeout(bzTimer); bzTimer = setTimeout(() => loadClients(), user ? 250 : 0);
}
$("cl-search").oninput = () => renderClientsAdmin(true);
$("exp-go").onclick = () => action("/api/export_clients");

function renderNewsAdmin() {
  $("cl-count").textContent = `клиентов: ${data.clients.total} (с номером: ${data.clients.with_phone})`;
  const all = data.clients.all != null ? data.clients.all : data.clients.total;
  $("clients-folder-sub").textContent = `${all} ${plural(all, "клиент", "клиента", "клиентов")} · в боте: ${data.clients.total}` +
    (data.news.length ? ` · новостей: ${data.news.length}` : "");
  $("n-list").innerHTML = newsHtml(data.news, true);
  document.querySelectorAll("[data-delnews]").forEach(b => b.onclick = () =>
    tg.showConfirm("Удалить новость?", ok => ok && action("/api/delete_news", {id: +b.dataset.delnews})));
}
const newsEd = langEditor("n-langs", 3, 2000, {uz: "Yangilik matni (o'zbekcha)…", ru: "Текст новости (по-русски)…",
  en: "News text (English)…"});
$("n-add").onclick = () => {
  const texts = newsEd.texts();
  if (!Object.keys(texts).length) return toast("Напишите текст новости хотя бы на одном языке");
  action("/api/add_news", {texts}).then(() => newsEd.clear());
};

document.querySelectorAll("#seg button").forEach(b => b.onclick = () => show(b.dataset.view));
$("all-btn").onclick = () => show("history");
/* Переключатель языка: кнопки, текущий язык подсвечен */
function langSwitch(id, langs, cur, onPick) {
  const box = $(id);
  box.innerHTML = langs.map(([k, t]) => `<button data-lng="${k}" class="${k === cur ? "on" : ""}">${t}</button>`).join("");
  box.querySelectorAll("[data-lng]").forEach(b => b.onclick = () => { if (b.dataset.lng !== cur) onPick(b.dataset.lng); });
}
/* ================= ERP: продажи ================= */
let shopDir = "";  // направление перехода: push — внутрь (продажа), pop — назад
let shopS = null, shopTab = "home", shopSub = null, shopDay = null, shopQ = "", shopOpenTx = null, shopSource = "erp";
let shopPoint = (() => { try { return +(localStorage.getItem("radi_erp_pt") || 0) || null; } catch (e) { return null; } })();  // выбранный магазин («Сменить магазин»)
function setPoint(v) { shopPoint = v ? +v : null; try { shopPoint ? localStorage.setItem("radi_erp_pt", shopPoint) : localStorage.removeItem("radi_erp_pt"); } catch (e) {} }
const sm = v => Math.round(v || 0).toLocaleString("ru-RU");
const snum = v => +String(v || "").replace(/[^\d.,]/g, "").replace(",", ".") || 0;
const todayISO = () => { const t = new Date(); return new Date(t.getTime() - t.getTimezoneOffset() * 60000).toISOString().slice(0, 10); };
const POINT_COLORS = ["#60a5fa", "#a855f7", "#f59e0b", "#f97316", "#34d399", "#f472b6", "#22d3ee"];
const newCart = () => ({amount: "", parts: [], step: "amount", client: null, name: "", seller_id: "", discount_mode: "sum", discount_value: 0,
  loyalty_on: true, loyalty_mode: "pct", loyalty_value: null, spend: 0, bonus_mode: "sum", bonus_value: 0, frozen_bonus: 0, contract: "", exch_n: 0, bonus_got: false, debt_due: "", sale_date: "", sale_time: "", exchange: false, note: "",
  mixed: false, single: null, pays: {}, draft_id: null, point_id: null, items: [], view: "pad", promo: null});
let cart = newCart();
const cartItemsSum = () => (cart.items || []).reduce((a, x) => a + x.price * x.qty, 0);
const cartCount = () => (cart.items || []).reduce((a, x) => a + x.qty, 0) + cart.parts.length + (snum(cart.amount) ? 1 : 0);
const cartTotal = () => cart.parts.reduce((a, x) => a + x, 0) + snum(cart.amount) + cartItemsSum();
const cartDiscount = () => cart.discount_mode === "pct" ? cartTotal() * snum(cart.discount_value) / 100 : snum(cart.discount_value);
const cartToPay = () => Math.max(0, cartTotal() - cartDiscount());
/* RADI ERP: тонкие линейные иконки (как SF Symbols на iPhone) вместо смайликов — в строках, плитках, меню, оплатах */
const _sv = d => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${d}</svg>`;
const ERP_ICONS = {
  half: _sv('<circle cx="12" cy="12" r="8.5"/><path d="M12 3.5v17a8.5 8.5 0 0 0 0-17z" fill="currentColor"/>'),
  person: _sv('<circle cx="12" cy="8" r="3.6"/><path d="M4.8 20c.9-3.7 3.7-5.6 7.2-5.6s6.3 1.9 7.2 5.6"/>'),
  pin: _sv('<path d="M12 21s-6.5-5.6-6.5-11A6.5 6.5 0 0 1 18.5 10c0 5.4-6.5 11-6.5 11z"/><circle cx="12" cy="10" r="2.3"/>'),
  seller: _sv('<circle cx="12" cy="7.5" r="3.3"/><path d="M5 20c.8-3.4 3.6-5.3 7-5.3s6.2 1.9 7 5.3"/><path d="M12 14.7l-1.3 2.3 1.3 3 1.3-3z"/>'),
  percent: _sv('<path d="M18.5 5.5l-13 13"/><circle cx="7" cy="7" r="2.3"/><circle cx="17" cy="17" r="2.3"/>'),
  tag: _sv('<path d="M3.5 12.2V4.5a1 1 0 0 1 1-1h7.7l8.3 8.3a1.4 1.4 0 0 1 0 2l-6.2 6.2a1.4 1.4 0 0 1-2 0z"/><circle cx="8" cy="8" r="1.4"/>'),
  gift: _sv('<rect x="3.5" y="8.5" width="17" height="4" rx="1"/><path d="M5 12.5V20h14v-7.5M12 8.5V20M12 8.5C10.2 4.6 6.6 5 7.2 7.3c.3 1 2 1.2 4.8 1.2zm0 0c1.8-3.9 5.4-3.5 4.8-1.2-.3 1-2 1.2-4.8 1.2z"/>'),
  star: _sv('<path d="M12 3.6l2.5 5.3 5.8.7-4.3 4 1.1 5.7L12 16.5l-5.1 2.8L8 13.6l-4.3-4 5.8-.7z"/>'),
  sparkles: _sv('<path d="M10 3.5l1.6 4.6 4.6 1.6-4.6 1.6L10 16l-1.6-4.7-4.6-1.6 4.6-1.6zM17.5 13.5l.8 2.2 2.2.8-2.2.8-.8 2.2-.8-2.2-2.2-.8 2.2-.8z"/>'),
  swap: _sv('<path d="M4 8h14l-3.5-3.5M20 16H6l3.5 3.5"/>'),
  note: _sv('<path d="M14.5 4.5l5 5L9 20H4v-5z"/><path d="M12.5 6.5l5 5"/>'),
  chart: _sv('<path d="M4 20h16"/><rect x="5.5" y="11" width="3" height="6.5" rx="1"/><rect x="10.5" y="6.5" width="3" height="11" rx="1"/><rect x="15.5" y="9" width="3" height="8.5" rx="1"/>'),
  cash: _sv('<rect x="2.8" y="6.5" width="18.4" height="11" rx="2.2"/><circle cx="12" cy="12" r="2.6"/><path d="M6.3 9.5v.01M17.7 14.5v.01"/>'),
  receipt: _sv('<path d="M6 3.5h12v17l-2.5-1.6L13 20.5l-2.5-1.6L8 20.5 6 19.2z"/><path d="M9 8.5h6M9 12h6M9 15.5h3.5"/>'),
  cart: _sv('<path d="M3 4h2.4l2.1 10.2a1.6 1.6 0 0 0 1.6 1.3h8.3a1.6 1.6 0 0 0 1.6-1.2L20.5 7.5H6.2"/><circle cx="9.5" cy="19.5" r="1.3"/><circle cx="17" cy="19.5" r="1.3"/>'),
  gear: _sv('<circle cx="12" cy="12" r="3"/><path d="M19.4 13.5a7.6 7.6 0 0 0 0-3l2-1.5-2-3.4-2.3.9a7.7 7.7 0 0 0-2.6-1.5L14 2.5h-4l-.5 2.5a7.7 7.7 0 0 0-2.6 1.5l-2.3-.9-2 3.4 2 1.5a7.6 7.6 0 0 0 0 3l-2 1.5 2 3.4 2.3-.9a7.7 7.7 0 0 0 2.6 1.5l.5 2.5h4l.5-2.5a7.7 7.7 0 0 0 2.6-1.5l2.3.9 2-3.4z"/>'),
  card: _sv('<rect x="2.8" y="5.5" width="18.4" height="13" rx="2.4"/><path d="M2.8 10h18.4M6.5 14.5h3.5"/>'),
  phone: _sv('<rect x="6.5" y="2.8" width="11" height="18.4" rx="2.6"/><path d="M10.5 18h3"/>'),
  arrows: _sv('<path d="M7 4.5L3.5 8 7 11.5M3.5 8h13M17 12.5l3.5 3.5-3.5 3.5M20.5 16h-13"/>'),
  installment: _sv('<circle cx="12" cy="12" r="8.5"/><path d="M12 7v5l3.2 2"/>'),
  doc: _sv('<path d="M7 3.5h7l4 4v13H7z"/><path d="M14 3.5v4h4M9.5 12.5h5M9.5 16h5"/>'),
  cake: _sv('<path d="M4.5 20.5h15v-6.3a2 2 0 0 0-2-2h-11a2 2 0 0 0-2 2z"/><path d="M4.5 16c2.5 1.6 5 1.6 7.5 0s5-1.6 7.5 0M12 12.2V9M12 6.2v.3"/>'),
  snow: _sv('<path d="M12 3v18M4.2 7.5l15.6 9M4.2 16.5l15.6-9M9.5 4.5L12 6.5l2.5-2M9.5 19.5L12 17.5l2.5 2"/>'),
  grid: _sv('<rect x="4" y="4" width="6.5" height="6.5" rx="1.8"/><rect x="13.5" y="4" width="6.5" height="6.5" rx="1.8"/><rect x="4" y="13.5" width="6.5" height="6.5" rx="1.8"/><rect x="13.5" y="13.5" width="6.5" height="6.5" rx="1.8"/>'),
  cal: _sv('<rect x="3.5" y="5" width="17" height="15.5" rx="2.6"/><path d="M3.5 10h17M8 3v4M16 3v4"/>'),
  people: _sv('<circle cx="9" cy="8.5" r="3.2"/><path d="M3.5 19.5c.7-3.1 2.8-4.8 5.5-4.8s4.8 1.7 5.5 4.8"/><circle cx="16.5" cy="9.5" r="2.6"/><path d="M16 14.6c2.4 0 4 1.4 4.6 4.1"/>'),
};
const ERP_EMOJI = {"👤": "person", "📍": "pin", "🧑‍💼": "seller", "％": "percent", "%": "percent", "🏷": "tag", "🏷️": "tag", "🎁": "gift", "⭐": "star",
  "🎀": "sparkles", "🔁": "swap", "📝": "note", "📊": "chart", "💵": "cash", "🧾": "receipt", "🛒": "cart", "⚙️": "gear", "💳": "card", "📱": "phone",
  "🟣": "installment", "🎂": "cake", "🧊": "snow", "📈": "chart", "🏪": "pin", "👥": "people", "🔄": "arrows", "⏳": "installment"};
function erpIcons(root) {
  if (!document.body.classList.contains("erp-ui") || !root || !root.querySelectorAll) return;
  root.querySelectorAll(".ri, .f-ic, .mod-h span, .pay-tile .pi").forEach(el => {
    if (el.firstElementChild) return;
    const k = ERP_EMOJI[el.textContent.trim()]; if (k) el.innerHTML = ERP_ICONS[k];
  });
}
/* RADI ERP без смайликов: в разделе ERP любые эмодзи убираются из текста (то, что было только значком, — тонкая линейная иконка) */
Object.assign(ERP_ICONS, {
  wifi: _sv('<path d="M3.5 9.5a12 12 0 0 1 17 0M6.5 12.8a7.6 7.6 0 0 1 11 0M9.5 16a3.3 3.3 0 0 1 5 0"/><circle cx="12" cy="19" r=".9" fill="currentColor"/>'),
  print: _sv('<path d="M7 8.5V3.5h10v5M7 17.5H4.5v-7a2 2 0 0 1 2-2h11a2 2 0 0 1 2 2v7H17"/><rect x="7" y="14" width="10" height="6.5" rx="1"/>'),
  trash: _sv('<path d="M4.5 6.5h15M9.5 6.5V4h5v2.5M6.5 6.5l1 13.5h9l1-13.5M10 10.5v6M14 10.5v6"/>'),
  check: _sv('<path d="M5 12.5l4.5 4.5L19 7.5"/>'),
  pause: _sv('<path d="M9 5.5v13M15 5.5v13"/>'),
  camera: _sv('<path d="M4 8h3l1.6-2.5h6.8L17 8h3v11H4z"/><circle cx="12" cy="13" r="3.4"/>'),
  search: _sv('<circle cx="11" cy="11" r="6"/><path d="M20 20l-4.5-4.5"/>'),
  warn: _sv('<path d="M12 4l9 16H3z"/><path d="M12 10v4.5M12 17.2v.01"/>'),
  folder: _sv('<path d="M3.5 6.5a1 1 0 0 1 1-1h5l2 2.5h8a1 1 0 0 1 1 1v9.5a1 1 0 0 1-1 1h-15a1 1 0 0 1-1-1z"/>'),
  building: _sv('<path d="M5 20.5V4.5h9v16M14 9.5h5v11M3.5 20.5h17M8 8h3M8 11.5h3M8 15h3"/>'),
  gem: _sv('<path d="M6.5 4.5h11l3 4.5-8.5 11L3.5 9z"/><path d="M3.5 9h17M9.5 4.5 12 9l2.5-4.5M12 9v11"/>'),
  undo: _sv('<path d="M9 7.5 5 11.5l4 4"/><path d="M5 11.5h9.5a4.5 4.5 0 0 1 0 9H12"/>'),
  bell: _sv('<path d="M6.5 16.5V11a5.5 5.5 0 0 1 11 0v5.5l1.5 2h-14z"/><path d="M10 20.5h4"/>'),
  box: _sv('<path d="M3.5 7.5 12 3.5l8.5 4v9L12 20.5l-8.5-4z"/><path d="M3.5 7.5 12 11.5l8.5-4M12 11.5v9"/>'),
  download: _sv('<path d="M12 4v11M7.5 10.5 12 15l4.5-4.5M4.5 19.5h15"/>'),
  link: _sv('<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1"/><path d="M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>'),
  mic: _sv('<rect x="9" y="3.5" width="6" height="11" rx="3"/><path d="M5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v2.5"/>'),
  truck: _sv('<path d="M3 6.5h11v10H3zM14 10h4l3 3v3.5h-7"/><circle cx="7" cy="18" r="1.6"/><circle cx="17.5" cy="18" r="1.6"/>'),
  lock: _sv('<rect x="5" y="10.5" width="14" height="10" rx="2"/><path d="M8 10.5V8a4 4 0 0 1 8 0v2.5"/>'),
  dot: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="5" fill="currentColor"/></svg>',
});
Object.assign(ERP_EMOJI, {"🖨": "print", "🗑": "trash", "💾": "check", "✅": "check", "✔": "check", "☑": "check", "⏸": "pause", "📷": "camera", "📸": "camera",
  "🎥": "camera", "🔍": "search", "🔎": "search", "⚠": "warn", "❗": "warn", "📁": "folder", "🗂": "folder", "🏢": "building", "💍": "gem", "💎": "gem",
  "↩": "undo", "🔔": "bell", "🔕": "bell", "📦": "box", "📥": "download", "🔗": "link", "🎤": "mic", "🚚": "truck", "🔒": "lock", "🛡": "lock", "✏": "note",
  "✍": "note", "📅": "cal", "🗓": "cal", "⏰": "installment", "📌": "pin", "📞": "phone", "💰": "cash", "🛍": "cart", "💼": "seller",
  "🌗": "half", "❄︎": "snow", "❄": "snow", "📡": "wifi", "🔴": "dot", "🟢": "dot", "🟡": "dot", "🟠": "dot", "⚪": "dot", "🥉": "dot", "🥈": "dot", "🥇": "dot"});
const EMO_DOT = {"🔴": "var(--red)", "🟢": "var(--green)", "🟡": "var(--orange)", "🟠": "var(--orange)", "🥉": "#c08457", "🥈": "#a1a1aa", "🥇": "#d4a017"};
const EMO_RE = /(?:(?![©®™◀▶])\p{Extended_Pictographic}|[\u{1F1E6}-\u{1F1FF}])(?:[\u{FE0F}\u{20E3}\u{1F3FB}-\u{1F3FF}]|‍\p{Extended_Pictographic})*\s?/gu;
const EMO_HAS = /(?:(?![©®™◀▶])\p{Extended_Pictographic}|[\u{1F1E6}-\u{1F1FF}])/u;
function erpCleanText(n) {
  const p = n.parentElement; if (!p || p.closest("script, style, textarea, .no-emo")) return;
  const t = n.data; if (!EMO_HAS.test(t)) return;
  const rest = t.replace(EMO_RE, "");
  if (!rest.trim()) {  // был только значок — линейная иконка (или ничего)
    const k = t.trim().replace(/[\u{FE0F}\u{20E3}]/gu, ""), ic = ERP_EMOJI[k] && ERP_ICONS[ERP_EMOJI[k]];
    if (ic) { const sp = document.createElement("span"); sp.className = "ei"; sp.innerHTML = ic; if (EMO_DOT[k]) sp.style.color = EMO_DOT[k]; n.replaceWith(sp); return; }
  }
  n.data = rest;
}
const TONE = [[/^\s*Удалить(?![а-яё])/i, "tone-del"], [/^\s*(＋\s*)?(Погасить|Массовое погашение)/, "tone-pay"],
              [/^\s*(Отмена|Отменить|Назад|Закрыть)\s*$/, "tone-mute"]];
function erpTone(root) {
  const list = root.matches && root.matches(".btn") ? [root] : [];
  list.push(...root.querySelectorAll(".btn"));
  list.forEach(b => { if (b.classList.contains("btn-main")) return; const t = b.textContent || "";
    TONE.forEach(([re, c]) => b.classList.toggle(c, re.test(t))); });
}
function erpClean(root) {
  if (!document.body.classList.contains("erp-ui") || !root) return;
  if (root.nodeType === 3) return erpCleanText(root);
  if (!root.querySelectorAll) return;
  erpIcons(root); erpTone(root);
  const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT), list = []; let n;
  while ((n = w.nextNode())) if (EMO_HAS.test(n.data)) list.push(n);
  list.forEach(erpCleanText);
  [root, ...root.querySelectorAll("[placeholder], [title]")].forEach(el => ["placeholder", "title"].forEach(a => {
    const v = el.getAttribute && el.getAttribute(a); if (v && EMO_HAS.test(v)) el.setAttribute(a, v.replace(EMO_RE, "").trim()); }));
}
new MutationObserver(ms => { if (!document.body.classList.contains("erp-ui")) return;
  ms.forEach(m => { if (m.type === "characterData") erpClean(m.target); else m.addedNodes.forEach(erpClean); }); })
  .observe(document.body, {childList: true, subtree: true, characterData: true});
/* тема ERP: «день» (светлая, Apple / Dior) и «ночь» (тёмная, Tesla) — выбор хранится в телефоне / браузере */
function erpThemeGet() { try { return localStorage.getItem("radi_erp_theme") || "light"; } catch (e) { return "light"; } }
function erpTheme(v) {
  if (v) try { localStorage.setItem("radi_erp_theme", v); } catch (e) {}
  const on = document.body.classList.contains("erp-ui"), light = erpThemeGet() === "light";
  document.body.classList.toggle("erp-light", on && light);
  try { const c = on ? (light ? "#f5f5f7" : "#000000") : "#0d0e1c"; tg.setHeaderColor(c); tg.setBackgroundColor(c); } catch (e) {}
  try { if (on && window.RadiApp && window.RadiApp.setBars) {  // полосы Android — цвета приложения; пока идёт белая заставка — белые
    const sp = document.getElementById("splash"), white = sp && sp.classList.contains("erp-sp") && !sp.classList.contains("xf-quick") && !sp.classList.contains("out");
    window.RadiApp.setBars(white ? "#ffffff" : light ? "#f5f5f7" : "#000000", white || light); } } catch (e) {}
  document.querySelectorAll("[data-theme]").forEach(b => b.classList.toggle("on", b.dataset.theme === (light ? "light" : "dark")));
  if (on && v) erpClean(document.body);
}
function themeSwitch() {
  const l = erpThemeGet() === "light";
  return `<div class="ds-theme"><button data-theme="light" class="${l ? "on" : ""}">${_sv('<circle cx="12" cy="12" r="4"/><path d="M12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.3 5.3l1.4 1.4M17.3 17.3l1.4 1.4M5.3 18.7l1.4-1.4M17.3 6.7l1.4-1.4"/>')}День</button>`
    + `<button data-theme="dark" class="${l ? "" : "on"}">${_sv('<path d="M19.5 14.5A8 8 0 0 1 9.5 4.5a8 8 0 1 0 10 10z"/>')}Ночь</button></div>`;
}
document.addEventListener("click", e => { const b = e.target.closest("[data-theme]"); if (b) { e.stopPropagation(); erpTheme(b.dataset.theme); } }, true);
/* лёгкая вибрация на нажатия — как на iPhone */
document.addEventListener("click", e => { if (!document.body.classList.contains("erp-ui")) return;
  if (e.target.closest("button, .tx, [data-cid], [data-debt], [data-tile], label.sw")) try { tg.HapticFeedback.impactOccurred("light"); } catch (x) {} }, true);
/* Скорость (как в BILLZ): экран сразу рисуется из уже загруженного, свежие данные приходят тихо в фоне;
   в приложении RADI ERP последние данные хранятся в телефоне — при запуске экран появляется мгновенно. */
const ERP_CACHE_BASE = "radi_erp_state";
let shopCo = +(localStorage.getItem("radi_erp_co") || 0);  // выбранная компания (RADI / XUPING …)
const erpCacheKey = () => ERP_CACHE_BASE + (shopCo ? ":" + shopCo : "");
const erpCacheClear = () => { try { Object.keys(localStorage).filter(k => k.startsWith(ERP_CACHE_BASE)).forEach(k => localStorage.removeItem(k)); localStorage.removeItem("radi_erp_co_chosen"); localStorage.removeItem("radi_team_state"); } catch (e) {} };
let shopSig = "", shopSeq = 0;
const shopBusy = () => (typeof cfOpen !== "undefined" && cfOpen) || !$("inv-sheet-bg").classList.contains("hidden") || ["INPUT", "TEXTAREA", "SELECT"].includes((document.activeElement || {}).tagName);
/* RADI ERP (приложение и браузер, не Telegram): потянуть экран вниз — обновить данные; остаёмся на том же экране
   (вкладка, карточка клиента, продажа — renderShop по текущему состоянию). Не срабатывает, когда открыто окно / ввод. */
(function () {
  if (!ERP_APP) return;
  document.documentElement.style.overscrollBehaviorY = "contain";  // без перезагрузки страницы браузером (вернула бы на Главную)
  const ind = document.createElement("div"); ind.id = "ptr"; ind.innerHTML = "<i></i>";
  document.addEventListener("DOMContentLoaded", () => document.body.appendChild(ind)); if (document.body) document.body.appendChild(ind);
  let y0 = null, d = 0, busy = false;
  const atTop = () => (window.scrollY || document.documentElement.scrollTop || 0) <= 0;
  const reset = () => { ind.classList.remove("ready", "spin"); ind.style.transform = ""; ind.style.opacity = "0"; };
  document.addEventListener("touchstart", e => {
    y0 = null;
    if (busy || e.touches.length !== 1 || !atTop() || shopBusy() || $("sd-pan") || $("view-shop").classList.contains("hidden")) return;
    if (e.target.closest && e.target.closest("input, textarea, select, .wcol, [data-noptr]")) return;
    y0 = e.touches[0].clientY; d = 0;
  }, {passive: true});
  document.addEventListener("touchmove", e => {
    if (y0 === null) return;
    const dy = e.touches[0].clientY - y0;
    if (dy <= 0 || !atTop()) { d = 0; reset(); if (dy < -6) y0 = null; return; }
    d = Math.min(dy * 0.5, 96);
    ind.style.transform = `translate(-50%, ${d - 46}px)`; ind.style.opacity = String(Math.min(1, d / 50));
    ind.firstChild.style.transform = `rotate(${d * 5}deg)`; ind.classList.toggle("ready", d >= 64);
  }, {passive: true});
  document.addEventListener("touchend", async () => {
    if (y0 === null) return; y0 = null;
    if (d < 64) { reset(); return; }
    busy = true; ind.classList.add("spin"); ind.style.transform = "translate(-50%, 22px)";
    try { tg.HapticFeedback.impactOccurred("light"); } catch (e) {}
    const t0 = Date.now();
    try { shopSig = ""; await loadShop(); } catch (e) {}
    setTimeout(() => { busy = false; reset(); }, Math.max(0, 450 - (Date.now() - t0)));
  });
})();
async function loadShop(quiet) {
  const my = ++shopSeq;
  let st; try { st = await api("/api/shop/state", Object.assign(shopDay ? {from: shopDay.from, to: shopDay.to} : {}, {q: shopQ, point_id: shopPoint, source: shopSource})); }
  catch (e) { if (!quiet) $("shop-body").innerHTML = `<div class="card empty">${esc(e.message)}</div>`; return; }
  if (my !== shopSeq) return;  // пока ждали — открыли другой экран / период
  if (st.company !== shopCo && st.companies.length) { shopCo = st.company; try { localStorage.setItem("radi_erp_co", shopCo); } catch (e) {} }
  if (st.companies.length > 1 && !localStorage.getItem("radi_erp_co_chosen")) setTimeout(() => companyPicker(true), 0);  // после входа — выбрать компанию
  const sig = JSON.stringify(st), same = sig === shopSig;
  shopS = st; shopSig = sig;
  if (ERP_APP && !shopDay && !shopQ && !shopPoint && shopSource === "erp" && sig.length < 1500000) {
    try { localStorage.setItem(erpCacheKey(), sig); } catch (e) {}
  }
  shopNav();
  if (quiet && (same || shopBusy() || shopTab === "sell" || shopTab === "catalog")) return;  // ничего не сбрасываем под руками
  renderShop();
}
function shopNav() {
  const p = shopS.me.perms;
  document.body.classList.toggle("erp-desk", document.body.classList.contains("erp-ui") && window.innerWidth >= 1100);
  if (shopTab === "sell" && !p.includes("sell")) shopTab = "home";
  document.querySelectorAll("#shop-nav [data-snav]").forEach(b => {
    b.classList.toggle("on", b.dataset.snav === shopTab);
    b.style.display = b.dataset.snav === "sell" && !p.includes("sell") ? "none" : "";
  });
  $("shop-nav").style.gridTemplateColumns = `repeat(${p.includes("sell") ? 5 : 4},1fr)`;
  if (cart.loyalty_value === null) cart.loyalty_value = shopS.settings.loyalty_pct;
  if (!cart.seller_id && shopS.me.role !== "owner" && shopS.sellers.find(x => x.id === shopS.me.id)) cart.seller_id = shopS.me.id;
}
/* Открыть вкладку: сразу из загруженного, обновить — в фоне */
function shopGo() { window.scrollTo(0, 0); if (shopS) { shopNav(); renderShop(); loadShop(true); } else loadShop(); }
/* Выбор компании — после входа (как в BILLZ) и по нажатию на название компании сверху */
function companyPicker(first) {
  const list = (shopS && shopS.companies) || [];
  if (!list.length) return;
  let el = $("co-pick"); if (!el) { el = document.createElement("div"); el.id = "co-pick"; document.body.appendChild(el); }
  el.innerHTML = `<div class="co-in"><div class="co-h">Выберите компанию</div><div class="co-s">${first ? "Дальше — с доступами этой компании" : "Сменить компанию"}</div>
    ${list.map(c => `<button class="co-card ${!first && c.id === shopS.company ? "on" : ""}" data-co="${c.id}"><span class="co-logo">${esc(c.title.trim().slice(0, 1).toUpperCase())}</span>
      <span class="co-t"><b>${esc(c.title)}</b><span>${!first && c.id === shopS.company ? "открыта сейчас" : "открыть"}</span></span><span class="co-chev">›</span></button>`).join("")}
    ${first ? "" : `<button class="btn btn-soft" style="width:100%;margin-top:6px" id="co-x">Отмена</button>`}</div>`;
  el.classList.remove("hidden");
  if ($("co-x")) $("co-x").onclick = () => el.classList.add("hidden");
  el.querySelectorAll("[data-co]").forEach(b => b.onclick = () => {
    const id = +b.dataset.co; el.classList.add("hidden");
    try { localStorage.setItem("radi_erp_co_chosen", "1"); localStorage.setItem("radi_erp_co", id); } catch (e) {}
    try { tg.HapticFeedback.impactOccurred("medium"); } catch (e) {}
    if (id === shopS.company) { shopCo = id; return; }
    shopCo = id; cart = newCart(); csRecent = null; setPoint(null); shopSub = null; shopQ = ""; cfOpen = false;
    shopTab = shopS.me.role === "owner" ? "home" : shopTab;
    let st = null; try { st = JSON.parse(localStorage.getItem(erpCacheKey()) || "null"); } catch (e) {}
    if (st && st.me) { shopS = st; shopSig = JSON.stringify(st); shopNav(); renderShop(); loadShop(true); }
    else { $("shop-body").innerHTML = `<div class="card empty">Загрузка…</div>`; shopSig = ""; loadShop(); }
    window.scrollTo(0, 0);
  });
}
let shopScreen = "";
/* RADI ERP: какой экран открыт — в памяти вкладки браузера; обновили страницу (F5 / ⟳ на компьютере) — тот же экран, не Главная */
function erpSaveView() {
  if (!ERP_APP) return;
  try { sessionStorage.setItem("radi_erp_view", JSON.stringify({t: shopTab, s: shopSub, c: shopCid, ct: cliTab, ss: setSec})); } catch (e) {}
}
function erpRestoreView() {
  if (!ERP_APP) return;
  let v = null; try { v = JSON.parse(sessionStorage.getItem("radi_erp_view") || "null"); } catch (e) {}
  if (!v || !v.t) return;
  shopTab = v.t; shopSub = v.s || null; shopCid = v.c || null; cliTab = v.ct || "dash"; setSec = v.ss || null;
  if (shopSub === "client" && !shopCid) shopSub = null;
}
function renderShop() {
  setTimeout(rkBadge, 0);
  document.body.classList.toggle("sh-menu", shopTab === "menu" && !shopSub);  // «Выйти из приложения» — только в «Меню», не посреди экранов
  if (shopSub !== "set" || setSec !== "money") ptGuard = null;
  erpSaveView();
  document.body.dataset.stab = shopTab === "menu" ? (shopSub || "menu") : shopTab;
  const scr = document.body.dataset.stab + ":" + (shopSub === "client" ? shopCid : "") + ":" + (shopTab === "sell" ? cart.step : "") + ":" + (shopTab === "catalog" && catEdit ? catEdit.id : "") + ":" + (shopSub === "set" ? setSec || "" : "") + ":" + (shopTab === "list" && !isDesk() ? shopOpenTx || "" : "");
  if (scr !== shopScreen) {  // новый экран — мягкое появление; обновление того же экрана — без анимации
    shopScreen = scr; const sb = $("shop-body"), cls = shopDir ? "anim-" + shopDir : "anim"; shopDir = "";
    sb.classList.remove("anim", "anim-push", "anim-pop"); void sb.offsetWidth; sb.classList.add(cls);
    clearTimeout(sb._an); sb._an = setTimeout(() => sb.classList.remove(cls), 460);
  }
  shopDir = "";
  if (isDesk()) erpSide();
  const head = $("sh-head-btn"); head.style.visibility = "hidden"; head.onclick = null;
  const coT = ((shopS.companies || []).find(x => x.id === shopS.company) || {}).title;
  $("shop-sub").innerHTML = (coT ? `<b class="co-sw">${esc(coT)}${shopS.companies.length > 1 ? " ▾" : ""}</b> · ` : "")
    + esc(`${shopS.me.role_title} · ${((shopS.points.find(x => x.id === shopS.me.point_id) || {}).title) || "все филиалы"}`);
  $("shop-sub").onclick = shopS.companies && shopS.companies.length > 1 ? () => companyPicker(false) : null;
  if (shopS.points && shopPoint && !shopS.points.some(p => p.id === shopPoint)) setPoint(null);  // магазин другой компании
  $("sh-ava").innerHTML = shopS.me.ava_v ? `<img src="/avatar/${shopS.me.id}.jpg?v=${shopS.me.ava_v}" alt="" onerror="this.outerHTML='${esc(erpInit(shopS.me.name))}'">` : esc(erpInit(shopS.me.name));
  $("sh-ava").onclick = profileSheet;
  setTimeout(backTrap.sync, 0);
  if (shopTab === "home") return shopHome();
  if (shopTab === "sell") return shopSell();
  if (shopTab === "list") return shopList();
  if (shopTab === "catalog") return catEdit ? catEditPage() : shopCatalog();
  return shopMenu();
}
document.querySelectorAll("#shop-nav [data-snav]").forEach(b => b.onclick = () => leaveOk(() => {
  shopTab = b.dataset.snav; shopSub = null; setSec = null; cfOpen = false; if (!isDesk()) shopOpenTx = null; catEdit = null; if (cart.step === "client") cart.step = "details"; shopGo();
}));
function sourceSwitch(id) {
  if (!shopS.owner_view || !shopS.billz_on) return "";
  return `<div class="seg" id="${id}" style="margin-bottom:10px"><button data-src="erp" class="${shopS.source === "erp" ? "on" : ""}">🧾 Наш учёт</button>
    <button data-src="billz" class="${shopS.source === "billz" ? "on" : ""}">🅱️ BILLZ</button></div>`;
}
function bindSourceSwitch(id) {
  document.querySelectorAll(`#${id} [data-src]`).forEach(b => b.onclick = () => { shopSource = b.dataset.src; loadShop(); });
}
function reconCard() {
  const r = shopS.recon; if (!r) return "";
  const diff = r.billz_total - r.erp_total, dc = r.billz_count - r.erp_count;
  const d = shopDay || {from: todayISO(), to: todayISO()};
  return `<div class="card"><div style="display:flex;justify-content:space-between;align-items:center"><b style="font-size:19px">⚖️ Сверка с BILLZ</b>
      <button class="btn btn-soft btn-sm" id="rc-sync">🔄 Обновить</button></div>
    <div class="kv"><span>🅱️ BILLZ</span><b>${r.billz_count} · ${sm(r.billz_total)}</b></div>
    <div class="kv"><span>🧾 Наш учёт</span><b>${r.erp_count} · ${sm(r.erp_total)}</b></div>
    <div class="kv"><span>Разница</span><b style="color:${Math.abs(diff) < 1 && !dc ? "var(--green)" : "var(--red)"}">${Math.abs(diff) < 1 && !dc ? "✅ совпадает" : `${dc > 0 ? "+" : ""}${dc} продаж · ${diff > 0 ? "+" : ""}${sm(diff)}`}</b></div>
    <div class="hint" style="font-size:11.5px">BILLZ копируется каждые ~2 минуты за сегодня${r.mirror.at ? ` · последний раз ${r.mirror.at}` : ""}. За прошлые дни — кнопкой «Обновить» (период: ${d.from.split("-").reverse().join(".")} — ${d.to.split("-").reverse().join(".")}).</div></div>`;
}
function bindRecon() {
  if (!$("rc-sync")) return;
  $("rc-sync").onclick = () => { const d = shopDay || {from: todayISO(), to: todayISO()}; toast("Загружаю продажи из BILLZ…");
    api("/api/shop/settings", {action: "mirror_billz", from: d.from, to: d.to}).then(r => { toast(r.msg); loadShop(); }).catch(e => toast(e.message)); };
}
function pointChips(id) {
  const pts = shopS.points.filter(p => p.active);
  return `<div class="chips" id="${id}"><button data-pt="" class="${!shopPoint ? "on" : ""}">Все точки</button>${pts.map(p =>
    `<button data-pt="${p.id}" class="${+shopPoint === p.id ? "on" : ""}">${esc(p.title)}</button>`).join("")}</div>`;
}
function bindPointChips(id) {
  document.querySelectorAll(`#${id} [data-pt]`).forEach(b => b.onclick = () => { setPoint(b.dataset.pt); loadShop(); });
}
/* Период «от — до»: кнопка с периодом → окно снизу «Выбрать дату» (Вчера / Сегодня / Неделя / Месяц…, календарь, «Применить») */
const dmy = v => v ? v.split("-").reverse().join(".") : "";
function dateBar() {
  const d = shopDay || {from: todayISO(), to: todayISO()}, t = todayISO();
  const txt = d.from === t && d.to === t ? "Сегодня" : d.from === d.to ? dmy(d.from) : `${dmy(d.from)} — ${dmy(d.to)}`;
  const btn = `<button class="card row-btn tint-row" id="sd-range"><span class="ri">${ERP_ICONS.cal}</span><span class="rt"><b>Период</b></span><span class="ra">${txt} ›</span></button>`;
  return isDesk() ? btn : `<div class="bottom-bar sd-stick" style="grid-template-columns:1fr">${btn}</div>`;  // телефон — закреплён внизу
}
function bindDateBar() {
  $("sd-range").onclick = () => rangePicker(shopDay || {from: todayISO(), to: todayISO()}, v => { shopDay = v; loadShop(); });
}
function rangePicker(cur, cb, opt) {
  opt = opt || {};
  const iso = x => `${x.getFullYear()}-${String(x.getMonth() + 1).padStart(2, "0")}-${String(x.getDate()).padStart(2, "0")}`;
  const now = new Date(), T = iso(now), add = (x, n) => { const y = new Date(x); y.setDate(y.getDate() + n); return y; };
  const mon = add(now, -((now.getDay() + 6) % 7)), m0 = new Date(now.getFullYear(), now.getMonth(), 1);
  const presets = [["Вчера", iso(add(now, -1)), iso(add(now, -1))], ["Сегодня", T, T], ["Эта неделя", iso(mon), T],
    ["Прошлая неделя", iso(add(mon, -7)), iso(add(mon, -1))], ["Этот месяц", iso(m0), T],
    ["Прошлый месяц", iso(new Date(now.getFullYear(), now.getMonth() - 1, 1)), iso(new Date(now.getFullYear(), now.getMonth(), 0))],
    ["Этот год", `${now.getFullYear()}-01-01`, T]];
  if (opt.presets) presets.splice(0, presets.length, ...opt.presets);
  let a = cur.from, b = cur.to;
  const MN = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"];
  let months = "";
  for (let k = opt.back != null ? opt.back : 24; k >= -(opt.ahead || 0); k--) {
    const f = new Date(now.getFullYear(), now.getMonth() - k, 1), days = new Date(f.getFullYear(), f.getMonth() + 1, 0).getDate(), off = (f.getDay() + 6) % 7;
    let cells = "<i></i>".repeat(off);
    for (let dd = 1; dd <= days; dd++) { const v = iso(new Date(f.getFullYear(), f.getMonth(), dd));
      cells += `<button data-rd="${v}" ${v > T && !opt.future ? "disabled" : ""} class="${v === T ? "rt-today" : ""}">${dd}</button>`; }
    months += `<div class="rg-m"><div class="rg-mt">${MN[f.getMonth()]} ${f.getFullYear()}</div><div class="rg-grid">${cells}</div></div>`;
  }
  invSheet(`<div class="rg-head"><button id="rg-cancel">Отменить</button><b>${esc(opt.title || "Выбрать дату")}</b><span></span></div>
    <div class="rg-chips">${presets.map((p, i) => `<button data-rp="${i}">${p[0]}</button>`).join("")}</div>
    <div class="rg-wd">${["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"].map(x => `<span>${x}</span>`).join("")}</div>
    <div class="rg-scroll" id="rg-scroll">${months}</div>
    <div class="rg-sel" id="rg-sel"></div>
    <button class="btn btn-main" style="width:100%;padding:17px;font-size:17px" id="rg-ok">Применить</button>`);
  const paint = () => {
    document.querySelectorAll("[data-rd]").forEach(x => { const v = x.dataset.rd, e = b || a;
      x.classList.toggle("rs", v === a); x.classList.toggle("re", v === e); x.classList.toggle("rin", !!a && v > a && v < e); });
    $("rg-sel").textContent = !a ? "Выберите день" : !b || a === b ? dmy(a) : `${dmy(a)} — ${dmy(b)}`;
    document.querySelectorAll("[data-rp]").forEach(x => { const p = presets[+x.dataset.rp]; x.classList.toggle("on", p[1] === a && p[2] === (b || a)); });
  };
  const show = v => { const el = document.querySelector(`[data-rd="${v}"]`); if (el) $("rg-scroll").scrollTop = el.closest(".rg-m").offsetTop - $("rg-scroll").offsetTop; };
  $("rg-scroll").onclick = e => { const x = e.target.closest("[data-rd]"); if (!x || x.disabled) return; const v = x.dataset.rd;
    if (!a || b) { a = v; b = null; } else if (v < a) { a = v; } else b = v;
    try { tg.HapticFeedback.selectionChanged(); } catch (z) {} paint(); };
  document.querySelectorAll("[data-rp]").forEach(x => x.onclick = () => { const p = presets[+x.dataset.rp]; a = p[1]; b = p[2]; paint(); show(a); });
  $("rg-cancel").onclick = () => { invSheetClose(); if (opt.onCancel) opt.onCancel(); };
  $("rg-ok").onclick = () => { if (!a) return toast("Выберите день"); invSheetClose(); cb({from: a, to: b && b >= a ? b : a}); };
  paint(); setTimeout(() => show(a || T), 20);
}
/* --- главная --- */
function shopHome() {
  $("sh-title").textContent = "Главная";
  const S = shopS.summary, max = Math.max(1, ...S.by_hour.slice(8, 24));
  const pts = shopS.points.filter(p => p.active);
  const byPt = Object.fromEntries(S.by_point);
  $("shop-body").innerHTML = sourceSwitch("hs") + pointChips("hp") + hmKpi(S) + `
    <div class="card" id="hm-sales"><div class="hm-ch-h"><span class="hm-ic">${HM_IC.bars}</span><b style="font-size:19px;flex:1">Продажи</b>
      ${hmSpan() > 1 ? `<div class="hm-seg">${[["d", "Дни"], ["w", "Недели"], ["m", "Месяцы"]].map(([k, t]) => `<button data-hmg="${k}" class="${hmGroup === k ? "on" : ""}">${t}</button>`).join("")}</div>` : ""}
      <button class="hm-dl" id="hm-dl" title="Скачать (Excel / CSV)">${HM_IC.dl}</button></div>
      ${S.discount || S.repaid || S.debt_new ? `<div class="hint" style="font-size:12.5px;margin-top:4px">${[S.discount ? "скидки " + sm(S.discount) : "",
        S.repaid ? `<span style="color:var(--green)">в том числе 💳 погашения долгов ${sm(S.repaid)}</span>` : "",
        S.debt_new ? `<span style="color:var(--red)">не входит: 📝 выдано в долг ${sm(S.debt_new)}</span>` : ""].filter(Boolean).join(" · ")}</div>` : ""}
      ${hmChart(S)}
      <div style="margin-top:10px">${pts.map((p, i) => `<div class="kv"><span><span class="dot-c" style="background:${POINT_COLORS[i % POINT_COLORS.length]}"></span>${esc(p.title)}</span><b>${sm(byPt[p.title] || 0)} UZS</b></div>`).join("")}
      ${S.by_point.filter(([k, v]) => v && !pts.some(p => p.title === k)).map(([k, v]) => `<div class="kv"><span><span class="dot-c" style="background:#64748b"></span>${esc(k)} <small class="hint">(нет филиала)</small></span><b>${sm(v)} UZS</b></div>`).join("")}</div></div>
    <div class="card"><div style="display:flex;justify-content:space-between;align-items:center"><div><b style="font-size:19px">Платежи</b>
      <div class="big-sum" style="font-size:28px">${sm(Object.values(S.by_pay).reduce((a, v) => a + v, 0) + S.points_spent)} <small>UZS</small></div></div>
      <div class="f-ic" style="width:52px;height:52px;display:flex;align-items:center;justify-content:center;font-size:22px">💵</div></div>
      ${Object.entries(S.by_pay).map(([k, v]) => `<div class="kv"><span>${esc(k)}</span><b>${sm(v)}</b></div>`).join("")}
      ${S.points_spent ? `<div class="kv"><span>🎁 Баллами</span><b>${sm(S.points_spent)}</b></div>` : ""}</div>
    <div class="card"><div style="display:flex;justify-content:space-between;align-items:center"><div><b style="font-size:19px">Транзакции</b>
      <div class="big-sum" style="font-size:28px">${S.tx_total} <small>шт.</small></div></div>
      <div class="f-ic" style="width:52px;height:52px;display:flex;align-items:center;justify-content:center;font-size:22px">🧾</div></div>
      <div class="kv"><span>Продажи</span><b>${S.tx.sale} шт.</b></div>
      <div class="kv"><span>Возвраты</span><b>${S.tx.return} шт.</b></div>
      <div class="kv"><span>Обмены</span><b>${S.tx.exchange} шт.</b></div>
      ${S.tx.repay ? `<div class="kv"><span>Погашения долгов</span><b>${S.tx.repay} шт.</b></div>` : ""}</div>
    ${shopS.debt_left ? `<button class="card row-btn" id="hm-debts"><span class="ri">⏳</span><span class="rt"><b>Ожидается из долгов</b><span>ещё не получено — в продажи войдёт после оплаты</span></span><span class="ra" style="color:var(--red);font-weight:700">${sm(shopS.debt_left)} ›</span></button>` : ""}
    <div class="card"><b style="font-size:19px">Топ продавцов</b><div class="hint" style="font-size:12.5px;margin-bottom:4px">по сумме продаж</div>
      ${S.by_seller.length ? S.by_seller.slice(0, 10).map(([n, v], i) => `<div class="kv"><span><span class="pill" style="padding:3px 9px;margin-right:6px">${i + 1}</span>${esc(n)}</span><b>${sm(v)}</b></div>`).join("") : `<div class="empty">Продаж пока нет</div>`}</div>
    <div class="card"><b style="font-size:19px">Баллы и бонусы</b>
      <div class="kv"><span>➕ Начислено баллов</span><b>${sm(S.loyalty)}</b></div>
      <div class="kv"><span>➖ Оплачено баллами</span><b>${sm(S.points_spent)}</b></div>
      <div class="kv"><span>🎁 Бонусы</span><b>${sm(S.bonus)}</b></div></div>` + reconCard() + dateBar();
  bindPointChips("hp"); bindDateBar(); bindSourceSwitch("hs"); bindRecon(); bindHm(S);
  if ($("hm-debts")) $("hm-debts").onclick = () => { debtF = shopPoint ? {point: String(shopPoint)} : {}; debtPage = 0;  // выбран магазин — долги этого магазина
    shopTab = "menu"; shopSub = "debts"; shopNav(); renderShop(); window.scrollTo(0, 0); };
}
/* --- главная: плитки (продажи, чеки, средний чек, нал / безнал) и большой график --- */
let hmGroup = "d";  // график за период: d — по дням, w — по неделям, m — по месяцам
const HM_IC = {
  bag: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M6 7h12l1 13H5z"/><path d="M9 10V6a3 3 0 0 1 6 0v4"/></svg>',
  rcpt: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M6 3h12v18l-3-2-3 2-3-2-3 2z"/><path d="M9 8h6M9 12h6"/></svg>',
  ppl: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="9" cy="8" r="3.2"/><path d="M3.5 19c.7-3 3-4.6 5.5-4.6s4.8 1.6 5.5 4.6"/><circle cx="17" cy="9" r="2.4"/><path d="M16 14.5c2.2.1 3.8 1.5 4.5 4"/></svg>',
  wal: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="6" width="18" height="13" rx="3"/><path d="M16 12.5h2M3 9h15"/></svg>',
  bars: '<svg viewBox="0 0 24 24" fill="currentColor"><rect x="4" y="12" width="4" height="8" rx="1.2"/><rect x="10" y="7" width="4" height="13" rx="1.2"/><rect x="16" y="3" width="4" height="17" rx="1.2"/></svg>',
  dl: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v11M7 10l5 5 5-5M5 20h14"/></svg>'};
const hmSpan = () => { const d = shopDay || {from: todayISO(), to: todayISO()}; return Math.round((new Date(d.to) - new Date(d.from)) / 864e5) + 1; };
function hmDelta(cur, prev) {
  if (!shopS.prev || !(prev > 0.5)) return `<div class="hm-d hint">${shopS.prev && cur > 0.5 ? "новое" : "&nbsp;"}</div>`;
  const p = (cur - prev) / prev * 100, up = p >= 0;
  return `<div class="hm-d" title="к прошлому периоду ${dmy(shopS.prev.from)} — ${dmy(shopS.prev.to)}"><b class="${up ? "up" : "dn"}">${up ? "↑ +" : "↓ "}${Math.abs(p) >= 100 ? Math.round(p) : p.toFixed(1).replace(".0", "")}%</b> <span class="hint hm-dt">к прошлому периоду</span></div>`;
}
function hmSpark(vals) {  // маленькая линия-тренд в плитке
  const v = vals.length > 1 ? vals : [0, 0], mx = Math.max(1, ...v), w = 80, h = 30;
  const pts = v.map((x, i) => `${(i / (v.length - 1) * w).toFixed(1)},${(h - 3 - x / mx * (h - 6)).toFixed(1)}`).join(" ");
  return `<svg class="hm-sp" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none"><polyline points="${pts}" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
}
function hmCashSplit(S) {  // нал / безнал — из способов оплаты (без «в долг» и баллов)
  let cash = 0, card = 0;
  Object.entries(S.by_pay || {}).forEach(([k, v]) => { if (/(налич|naqd|naxt|cash)/i.test(k) && !/(без|beznal)/i.test(k) || /^💵/.test(k)) cash += v; else card += v; });
  const t = cash + card; return t > 0.5 ? [Math.round(cash / t * 100), 100 - Math.round(cash / t * 100)] : null;
}
function hmKpi(S) {
  const P = shopS.prev || {}, many = S.by_day.length > 1, sp = hmCashSplit(S);
  const series = many ? S.by_day.map(d => d[1]) : S.by_hour.slice(8, 24);
  const cnt = (many ? S.by_day_n : (S.by_hour_n || []).slice(8, 24)) || [];
  const avgs = series.map((v, i) => cnt[i] ? v / cnt[i] : 0).filter(v => v > 0);
  let end = cnt.length; while (end > 1 && !cnt[end - 1]) end--;  // без пустого «хвоста» (вечер сегодняшнего дня)
  const last = cnt.slice(0, end).slice(-6), lm = Math.max(1, ...last);  // последние 6 дней / часов с продажами
  const mini = `<div class="hm-mb">${last.map(h => `<i style="height:${Math.max(6, h / lm * 100)}%"></i>`).join("")}</div>`;
  const tile = (ic, title, val, unit, delta, art) => `<div class="card hm-t"><div class="hm-th"><span class="hm-ic">${ic}</span><span>${title}</span></div>
    <div class="hm-tv"><div><div class="hm-n">${val}${unit ? ` <small>${unit}</small>` : ""}</div>${delta}</div>${art}</div></div>`;
  return `<div class="hm-k">${tile(HM_IC.bag, "Продажи", sm(S.total), "UZS", hmDelta(S.total, P.total), hmSpark(series))}
    ${tile(HM_IC.rcpt, "Количество чеков", S.count, "", hmDelta(S.count, P.count), mini)}
    ${tile(HM_IC.ppl, "Средний чек", sm(Math.round(S.avg)), "UZS", hmDelta(S.avg, P.avg), hmSpark(avgs))}
    ${tile(HM_IC.wal, "Нал / безнал", sp ? `${sp[0]}% / ${sp[1]}%` : "—", "", `<div class="hm-d hint">${sp ? "наличные / карта, перевод и др." : "оплат пока нет"}</div>`,
      `<div class="hm-dn" style="--p:${sp ? sp[0] : 0}"></div>`)}</div>`;
}
function hmData(S) {  // [подпись оси, подпись подсказки, сумма]
  if (hmSpan() <= 1 || S.by_day.length <= 1 && hmSpan() <= 1) return S.by_hour.slice(8, 24).map((v, i) => [`${i + 8}:00`, `${i + 8}:00–${i + 9}:00`, v]);
  const d = shopDay, out = [], m = {}, iso = x => `${x.getFullYear()}-${String(x.getMonth() + 1).padStart(2, "0")}-${String(x.getDate()).padStart(2, "0")}`;
  S.by_day.forEach(([k, v]) => m[k.slice(6) + "-" + k.slice(3, 5) + "-" + k.slice(0, 2)] = v);
  const MN = ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"];
  for (let x = new Date(d.from + "T00:00"); iso(x) <= d.to; x.setDate(x.getDate() + 1)) {
    const k = iso(x), v = m[k] || 0;
    if (hmGroup === "m") { const g = k.slice(0, 7), lb = MN[x.getMonth()] + " " + String(x.getFullYear()).slice(2);
      if (out.length && out[out.length - 1].g === g) out[out.length - 1][2] += v; else out.push(Object.assign([lb, MN[x.getMonth()] + " " + x.getFullYear(), v], {g})); }
    else if (hmGroup === "w") { const mon = new Date(x); mon.setDate(mon.getDate() - (mon.getDay() + 6) % 7); const g = iso(mon);
      if (out.length && out[out.length - 1].g === g) { out[out.length - 1][2] += v; out[out.length - 1][1] = out[out.length - 1].s + " — " + dmy(k).slice(0, 5); }
      else out.push(Object.assign([dmy(k).slice(0, 5), dmy(k).slice(0, 5), v], {g, s: dmy(k).slice(0, 5)})); }
    else out.push([dmy(k).slice(0, 5), ["вс", "пн", "вт", "ср", "чт", "пт", "сб"][x.getDay()] + ", " + dmy(k), v]);
  }
  return out;
}
function hmChart(S) {
  const D = hmData(S), mx = Math.max(1, ...D.map(x => x[2])), nice = (() => { const q = mx / 4, p = Math.pow(10, Math.floor(Math.log10(q))), r = q / p;
    return [1, 2, 2.5, 3, 4, 5, 6, 8, 10].find(k => r <= k + 1e-9) * p * 4; })();  // шаг сетки — «круглый»: 6M, 12M, 18M, 24M
  const yl = v => v >= 1e6 ? +(v / 1e6).toFixed(1) + "M" : v >= 1e3 ? Math.round(v / 1e3) + "K" : Math.round(v);
  const step = Math.max(1, Math.ceil(D.length / (isDesk() ? 12 : 6)));
  return `<div class="hm-ch"><div class="hm-y">${[4, 3, 2, 1, 0].map(i => `<span>${yl(nice * i / 4)}</span>`).join("")}</div>
    <div class="hm-pl"><div class="hm-gr">${[0, 1, 2, 3, 4].map(() => "<i></i>").join("")}</div>
    <div class="hm-bs" id="hm-bs" style="gap:${D.length > 20 ? 2 : D.length > 10 ? 4 : 8}px">${D.map((x, i) => `<div data-hb="${i}"><i style="height:${Math.max(x[2] > 0 ? 1.5 : .6, x[2] / nice * 100)}%"></i></div>`).join("")}</div>
    <div class="hm-tip hidden" id="hm-tip"></div></div></div>
    <div class="hm-x">${D.map((x, i) => `<span>${i % step === 0 || i === D.length - 1 && D.length <= 16 ? esc(x[0]) : ""}</span>`).join("")}</div>`;
}
function bindHm(S) {
  document.querySelectorAll("[data-hmg]").forEach(b => b.onclick = () => { hmGroup = b.dataset.hmg; shopHome(); });
  const D = hmData(S), tip = $("hm-tip"), bs = $("hm-bs");
  if (bs) { const show = el => { const x = D[+el.dataset.hb]; if (!x) return;
      bs.querySelectorAll(".on").forEach(z => z.classList.remove("on")); el.classList.add("on");
      tip.innerHTML = `<b>${sm(x[2])} UZS</b><span>${esc(x[1])}</span>`; tip.classList.remove("hidden");
      const r = el.getBoundingClientRect(), p = bs.getBoundingClientRect(), bar = el.firstElementChild.getBoundingClientRect();
      tip.style.left = Math.min(Math.max(0, r.left - p.left + r.width / 2 - tip.offsetWidth / 2), p.width - tip.offsetWidth) + "px";
      tip.style.top = Math.max(0, bar.top - p.top - tip.offsetHeight - 8) + "px"; };
    bs.querySelectorAll("[data-hb]").forEach(el => { el.onmouseenter = () => show(el); el.onclick = () => show(el); });
    bs.onmouseleave = () => { tip.classList.add("hidden"); bs.querySelectorAll(".on").forEach(z => z.classList.remove("on")); }; }
  $("hm-dl").onclick = () => {  // выгрузка того, что на графике + по магазинам
    const rows = [["Период", "Сумма, UZS"], ...D.map(x => [x[1], Math.round(x[2])]), [], ["Магазин", "Сумма, UZS"], ...S.by_point.map(([k, v]) => [k, Math.round(v)])];
    const csv = "\ufeff" + rows.map(r => r.map(v => `"${String(v == null ? "" : v).replace(/"/g, '""')}"`).join(";")).join("\r\n");
    const d = shopDay || {from: todayISO(), to: todayISO()}, a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([csv], {type: "text/csv;charset=utf-8"})); a.download = `prodazhi_${d.from}_${d.to}.csv`;
    document.body.appendChild(a); a.click(); setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 500); };
}
/* График продаж по дням (если выбран период) — столбики с датами */
function shopDayChart(days) {
  const max = Math.max(1, ...days.map(d => d[1])), wd = ["вс", "пн", "вт", "ср", "чт", "пт", "сб"];
  const show = days.length > 14 ? days.filter((d, i) => i % Math.ceil(days.length / 10) === 0 || i === days.length - 1) : days;
  return `<div class="bars" style="gap:${days.length > 14 ? 2 : 6}px">${days.map(([d, v]) => `<div title="${d}: ${sm(v)}" style="height:${Math.round(v / max * 100)}%"></div>`).join("")}</div>
    <div class="bars-x">${show.map(([d]) => { const t = new Date(d.slice(6) + "-" + d.slice(3, 5) + "-" + d.slice(0, 2));
      return `<span style="text-align:center">${days.length <= 14 ? wd[t.getDay()] + "<br>" : ""}${d.slice(0, 5)}</span>`; }).join("")}</div>`;
}
/* --- продажа: 1) сумма --- */
/* на компьютере: ввод суммы (слева) и «Продажа» (справа) — на одном экране; цифры — и с клавиатуры */
let sellBox = "shop-body";
function sellDesk2() {
  if (cart.step === "amount") cart.step = "details";
  if (!$("sell-l")) $("shop-body").innerHTML = `<div class="sell2"><div id="sell-l"></div><div id="sell-r"></div></div>`;
  try { sellBox = "sell-l"; sellPad(); sellBox = "sell-r"; sellDetails(); } finally { sellBox = "shop-body"; }
  sellDeskHead();
}
function sellDeskHead() {
  $("sh-title").textContent = "Новая продажа";
  const head = $("sh-head-btn"); head.style.visibility = shopS.drafts.length ? "visible" : "hidden";
  head.textContent = "⏸"; head.title = "Отложенные"; head.onclick = () => { shopTab = "menu"; shopSub = "drafts"; loadShop(); };
  if ($("pad-next")) $("pad-next").style.display = "none";
  if ($("pad-find")) $("pad-find").parentElement.style.gridTemplateColumns = "1fr";
  if ($("sd-pay")) $("sd-pay").disabled = !cartTotal();
}
const padPartsHTML = total => cart.parts.length ? cart.parts.map(sm).join(" + ") + " + … = " + sm(total) : (shopS.drafts.length ? `⏸ отложенных: ${shopS.drafts.length}` : "&nbsp;");
function padRefresh() {  // ввод цифр: меняются только суммы, экран не перерисовывается (плавно)
  const sum = document.querySelector(".pad-sum"), parts = document.querySelector(".pad-parts");
  if (!sum || !parts || cart.view === "cart") return shopSell();
  const total = cartTotal();
  sum.innerHTML = `${sm(snum(cart.amount))} <small>UZS</small>`; parts.innerHTML = padPartsHTML(total);
  const cv = document.querySelector('[data-cv="cart"]'); if (cv) cv.textContent = "Корзина" + (cartCount() ? " · " + cartCount() : "");
  const nx = $("pad-next"); if (nx) { nx.disabled = !total; nx.textContent = total ? "Далее · " + sm(total) + " UZS" : "Введите сумму"; }
  if ($("sell-r")) { try { sellBox = "sell-r"; sellDetails(); } finally { sellBox = "shop-body"; } sellDeskHead(); }
}
const sellDeskOn = () => isDesk() && sellBox === "shop-body" && (cart.step === "amount" || cart.step === "details");
function padKey(k) {
  if (k === "⌫") { if (cart.amount) cart.amount = cart.amount.slice(0, -1); else if (cart.parts.length) cart.amount = String(cart.parts.pop()); }
  else if (k === "+") { if (snum(cart.amount)) { cart.parts.push(snum(cart.amount)); cart.amount = ""; } }
  else if (cart.amount.length < 11) cart.amount = (cart.amount === "0" ? "" : cart.amount) + k;
}
/* Быстрые клавиши продажи (docs/ERP.md, «Быстрые клавиши продажи»): F1 — продавец; в открытом списке продавцов 1–9 — отметить,
   Enter — выбрать; на оплате 1–9 — тип оплаты, Enter — «Оплатить». Пока список не открыт — цифры вводят сумму (обработчик ниже). */
let hkSel = 0;
function hkMark(sel) { document.querySelectorAll(sel).forEach((b, i) => b.classList.toggle("hk-on", i === hkSel)); }
document.addEventListener("keydown", e => {
  if (typeof shopTab === "undefined" || shopTab !== "sell" || !document.body.classList.contains("erp-ui") || e.ctrlKey || e.metaKey || e.altKey) return;
  const sheet = !$("inv-sheet-bg").classList.contains("hidden"), typing = /INPUT|TEXTAREA|SELECT/.test((document.activeElement || {}).tagName || "");
  const pk = sheet ? [...document.querySelectorAll("#inv-sheet [data-pk]")] : [];
  if (pk.length) {  // открыт список (продавцы): цифра — отметить, Enter — выбрать, Esc — закрыть
    if (/^[1-9]$/.test(e.key) && +e.key <= pk.length) { e.preventDefault(); e.stopImmediatePropagation(); hkSel = +e.key - 1; hkMark("#inv-sheet [data-pk]"); return; }
    if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); hkSel = (hkSel + (e.key === "ArrowDown" ? 1 : pk.length - 1)) % pk.length; hkMark("#inv-sheet [data-pk]"); return; }
    if (e.key === "Enter") { e.preventDefault(); e.stopImmediatePropagation(); const b = document.querySelector("#inv-sheet [data-pk].hk-on"); if (b) b.click(); return; }
    if (e.key === "Escape") { e.preventDefault(); invSheetClose(); return; }
    return;
  }
  if (e.key === "F1") {  // продавец — с любого шага до оплаты
    if (sheet || !$("sd-seller")) return;
    e.preventDefault(); $("sd-seller").click();
    return;
  }
  if (cart.step === "pay" && !sheet && !typing && !document.querySelector(".dk-modal, .dk-drawer")) {  // оплата: цифра — тип оплаты, Enter — оплатить
    const tiles = [...document.querySelectorAll("[data-tile]")];
    if (/^[1-9]$/.test(e.key) && +e.key <= tiles.length) { e.preventDefault(); tiles[+e.key - 1].click(); return; }
    if (e.key === "Enter") { e.preventDefault(); const b = $("sp-pay"); if (b && !b.disabled) b.click(); else toast("Выберите тип оплаты (цифра 1–" + Math.min(9, tiles.length) + ")"); }
  }
});
document.addEventListener("keydown", e => {  // цифры, Backspace, «+», Enter — сумма продажи с клавиатуры
  if (typeof shopTab === "undefined" || shopTab !== "sell" || !document.body.classList.contains("erp-ui") || e.ctrlKey || e.metaKey || e.altKey) return;
  if (!(cart.step === "amount" || (isDesk() && cart.step === "details")) || (isDesk() && !$("sell-l")) || cart.view === "cart") return;
  if (/INPUT|TEXTAREA|SELECT/.test((document.activeElement || {}).tagName || "") || !$("inv-sheet-bg").classList.contains("hidden") || document.querySelector(".dk-modal, .dk-drawer")) return;
  const k = /^[0-9]$/.test(e.key) ? e.key : e.key === "Backspace" ? "⌫" : e.key === "+" ? "+" : e.key === "Enter" ? "enter" : "";
  if (!k) return;
  e.preventDefault();
  if (k === "enter") { const b = $("sd-pay") || $("pad-next"); if (b && !b.disabled) b.click(); return; }
  padKey(k); padRefresh();
});
function shopSell() {
  if (sellDeskOn()) return sellDesk2();
  if (cart.step === "details") return sellDetails();
  if (cart.step === "pay") return sellPay();
  if (cart.step === "client") return sellClient();
  sellPad();
}
function sellPad() {
  $("sh-title").textContent = "Корзина";
  const head = $("sh-head-btn"); head.style.visibility = shopS.drafts.length ? "visible" : "hidden";
  head.textContent = "⏸"; head.title = "Отложенные"; head.onclick = () => { shopTab = "menu"; shopSub = "drafts"; loadShop(); };
  const total = cartTotal();
  if (!cart.items) cart.items = [];
  const tabs = `<div class="seg" style="margin-bottom:10px"><button data-cv="pad" class="${cart.view !== "cart" ? "on" : ""}">Ввод суммы</button>
    <button data-cv="cart" class="${cart.view === "cart" ? "on" : ""}">Корзина${cartCount() ? " · " + cartCount() : ""}</button></div>`;
  const foot = `<div style="display:grid;grid-template-columns:64px 1fr;gap:8px">
    <button class="btn btn-soft" style="border-radius:20px;font-size:22px" id="pad-find" title="Каталог">🔍</button>
    <button class="btn btn-main" style="padding:18px;border-radius:20px;font-size:17px" id="pad-next" ${total ? "" : "disabled"}>
      ${total ? "Далее · " + sm(total) + " UZS" : "Введите сумму"}</button></div>`;
  const bindFoot = () => {
    document.querySelectorAll("[data-cv]").forEach(b => b.onclick = () => { cart.view = b.dataset.cv; shopSell(); });
    $("pad-find").onclick = () => { shopTab = "catalog"; loadShop(); };
    $("pad-next").onclick = () => { cart.step = "details"; shopSell(); window.scrollTo(0, 0); };
  };
  if (cart.view === "cart") {
    const free = [...cart.parts, ...(snum(cart.amount) ? [snum(cart.amount)] : [])];
    $(sellBox).innerHTML = tabs + `<div class="card">${cart.items.length || free.length ? `
      ${cart.items.map((x, i) => `<div class="cat-row">${catImg(x)}<div class="cat-info"><b>${esc(x.name)}</b>
          <div class="cat-price">${sm(x.price)} UZS${x.qty > 1 ? ` × ${x.qty} = ${sm(x.price * x.qty)}` : ""}</div>
          <div class="hint" style="font-size:12px">${esc([x.sku, x.barcode].filter(Boolean).join(" / "))}</div></div>
        <div class="qty"><button data-qm="${i}">−</button><span>${x.qty}</span><button data-qp="${i}">+</button></div></div>`).join("")}
      ${free.map(v => `<div class="cat-row"><div class="cat-img">💵</div><div class="cat-info"><b>Произвольная сумма</b><div class="cat-price">${sm(v)} UZS</div></div></div>`).join("")}
      <button class="link" style="margin-top:10px;color:#f87171" id="cart-clear">🗑 Очистить корзину</button>`
      : `<div class="empty" style="padding:40px 10px"><div style="font-size:44px;opacity:.5">▥</div><b>В корзине ничего нет</b>
        <div class="hint" style="margin-top:6px">Найдите товар в каталоге (🔍) или введите сумму</div></div>`}</div>` + foot;
    document.querySelectorAll("[data-qp]").forEach(b => b.onclick = () => { cart.items[+b.dataset.qp].qty++; shopSell(); });
    document.querySelectorAll("[data-qm]").forEach(b => b.onclick = () => { const it = cart.items[+b.dataset.qm];
      if (it.qty > 1) it.qty--; else cart.items.splice(+b.dataset.qm, 1); shopSell(); });
    if ($("cart-clear")) $("cart-clear").onclick = () => tg.showConfirm("Очистить корзину?", ok => { if (ok) { cart.items = []; cart.parts = []; cart.amount = ""; shopSell(); } });
    return bindFoot();
  }
  $(sellBox).innerHTML = tabs + `<div class="card">
      <div class="pad-sum">${sm(snum(cart.amount))} <small>UZS</small></div>
      <div class="pad-parts">${padPartsHTML(total)}</div>
      <div class="numpad">${["1", "2", "3", "4", "5", "6", "7", "8", "9", "+", "0", "⌫"].map(k =>
        `<button data-k="${k}" class="${k === "+" || k === "⌫" ? "fn" : ""}">${k}</button>`).join("")}</div>
      ${cart.items.length ? `<div class="hint" style="text-align:center;font-size:13px;margin-top:10px">🛒 товары: ${cart.items.length} на ${sm(cartItemsSum())} UZS</div>` : ""}</div>` + foot;
  document.querySelectorAll("[data-k]").forEach(b => b.onclick = () => {
    padKey(b.dataset.k);
    if (tg.HapticFeedback && tg.HapticFeedback.selectionChanged) tg.HapticFeedback.selectionChanged();
    padRefresh();
  });
  bindFoot();
}
/* ===== RADI ERP на компьютере (широкий экран): меню слева и таблицы — как в BILLZ. На телефоне всё как было. ===== */
var DESK_W = 1100;  // var / function — могут понадобиться до этой строки (запуск из кэша)
function isDesk() { return document.body.classList.contains("erp-desk"); }
window.addEventListener("resize", () => { clearTimeout(window._dkT); window._dkT = setTimeout(() => {
  const on = document.body.classList.contains("erp-ui") && window.innerWidth >= DESK_W;
  if (on === isDesk()) return;
  document.body.classList.toggle("erp-desk", on);
  if (shopS) renderShop();
}, 150); });
let sideOpen = {};  // разделы бокового меню, открытые / закрытые вручную (до перехода на другой экран)
function erpSide() {
  let el = $("erp-side");
  if (!el) { el = document.createElement("aside"); el.id = "erp-side"; document.body.appendChild(el); el.onclick = deskNav; }
  const p = shopS.me.perms, own = shopS.me.role === "owner", set = p.includes("settings");
  const cur = shopTab === "menu" ? ({client: "clients", company: "companies", "debt-stats": "debts"}[shopSub] || shopSub || "menu") : shopTab;
  const it = (k, t) => `<button data-dk="${k}" class="${cur === k ? "on" : ""}">${t}</button>`;
  const grp = (ic, t, items) => {  // разделы свёрнуты; нажатие — открыть / закрыть; раздел текущего экрана — открыт
    items = items.filter(Boolean); if (!items.length) return "";
    const here = items.some(x => x.includes('class="on"')), on = t in sideOpen ? sideOpen[t] : here;
    return `<div class="ds-g ${on ? "open" : ""}"><button class="ds-h ${here ? "here" : ""}" data-dg="${t}"><span class="ds-i">${ERP_ICONS[ic]}</span><span class="ds-t">${t}</span><span class="ds-ch">›</span></button>
      <div class="ds-items"><div class="ds-in">${items.join("")}</div></div></div>`; };
  const coT = ((shopS.companies || []).find(x => x.id === shopS.company) || {}).title || "";
  el.innerHTML = `<div class="ds-logo"><img class="ds-rk" src="/static/r-kassa-192.png" alt=""><b>R-Kassa</b></div>
    <div class="ds-nav"><button data-dk="home" class="ds-home ${cur === "home" ? "on" : ""}"><span class="ds-i">${_sv('<path d="M4 10.5 12 4l8 6.5V20h-5.5v-5.5h-5V20H4z"/>')}</span><span class="ds-t">Главная</span></button>
      ${grp("cart", "Товары", [it("catalog", "Каталог")])}
      ${grp("receipt", "Продажи", [p.includes("sell") && it("sell", "Новая продажа"), it("list", "Все продажи"),
        p.includes("sell") && it("drafts", `Отложенные${shopS.drafts.length ? " · " + shopS.drafts.length : ""}`), p.includes("delete") && it("deleted", "Удалённые")])}
      ${grp("people", "Клиенты", [it("clients", "Все клиенты"), it("debts", "Долги клиентов"), `<button data-xscan="1">Обмен по QR</button>`])}
      ${grp("chart", "Отчёты", [it("rep-svod", "Сводный"), it("rep-clients", "Клиенты"), it("rep-items", "Продажи по товарам"), it("rep-sellers", "Продавцы")])}
      ${grp("gear", "Управление", [own && it("bonus", "Бонусы"), it("set", "Настройки"), set && it("slides", "Слайдер рекламы"), own && it("companies", "Компании и доступы"), own && it("bximport", "Перенос из BILLZ")])}
    </div>
    ${themeSwitch()}
    <div class="ds-me" id="ds-me" title="Профиль"><span class="ds-ava">${esc((shopS.me.name || "?").trim().slice(0, 1).toUpperCase())}</span>
      <div><b>${esc(shopS.me.name || "")}</b><span>${esc(coT)}${(shopS.companies || []).length > 1 ? " ▾" : ""} · ${esc(shopS.me.role_title)}</span></div></div>
    ${IS_APP ? `<button class="ds-out" onclick="appLogout()">🚪 Выйти</button>` : ""}`;
}
function deskNav(e) {
  if (e.target.closest("#ds-me")) { profileSheet(); return; }
  const g = e.target.closest("[data-dg]");
  if (g) { const box = g.parentElement; box.classList.toggle("open"); sideOpen[g.dataset.dg] = box.classList.contains("open"); return; }
  if (e.target.closest("[data-xscan]")) { exchScan(); return; }
  const b = e.target.closest("[data-dk]"); if (!b) return;
  sideOpen = {};  // перешли на другой экран — открыт только его раздел
  const k = b.dataset.dk;
  if (["home", "catalog", "sell", "list"].includes(k)) { shopTab = k; shopSub = null; } else { shopTab = "menu"; shopSub = k; shopSubPrev = null; }
  setSec = null;
  cfOpen = false; catEdit = null; if (cart.step === "client") cart.step = "details";
  shopGo();
}
document.addEventListener("keydown", e => {  // «/» — поиск товара (как в BILLZ)
  if (!isDesk() || e.key !== "/" || /INPUT|TEXTAREA|SELECT/.test((document.activeElement || {}).tagName || "")) return;
  const q = $("cat-q"); if (q) { e.preventDefault(); q.focus(); }
});

/* Поиск без «прыжков» клавиатуры: экран ERP перерисовывается целиком, а поле, в котором сейчас печатают, остаётся тем же
   (иначе телефон прячет клавиатуру и показывает снова на каждой букве). Меняется всё вокруг поля. */
function morphKeep(live, fresh, a) {
  const ft = fresh.querySelector("#" + CSS.escape(a.id));
  let lc = a; while (lc.parentNode !== live) lc = lc.parentNode;
  let fc = ft; while (fc.parentNode !== fresh) fc = fc.parentNode;
  [...live.childNodes].forEach(n => { if (n !== lc) n.remove(); });
  const kids = [...fresh.childNodes], i = kids.indexOf(fc);
  kids.slice(0, i).forEach(n => live.insertBefore(n, lc));
  kids.slice(i + 1).forEach(n => live.appendChild(n));
  if (lc === a) { [...fc.attributes].forEach(at => { if (at.name !== "value") a.setAttribute(at.name, at.value); }); return; }
  [...lc.attributes].forEach(at => lc.removeAttribute(at.name)); [...fc.attributes].forEach(at => lc.setAttribute(at.name, at.value));
  morphKeep(lc, fc, a);
}
function guardHTML(el) {
  const d = Object.getOwnPropertyDescriptor(Element.prototype, "innerHTML");
  if (!el || !d || el._guarded) return; el._guarded = true;
  Object.defineProperty(el, "innerHTML", {configurable: true, get() { return d.get.call(this); }, set(html) {
    const a = document.activeElement;
    if (a && a.id && /^(INPUT|TEXTAREA)$/.test(a.tagName) && this.contains(a) && !/^(checkbox|radio|file)$/i.test(a.type || "")) {
      const tmp = document.createElement("div"); d.set.call(tmp, html);
      if (tmp.querySelector("#" + CSS.escape(a.id))) { try { morphKeep(this, tmp, a); return; } catch (e) {} }
    }
    d.set.call(this, html);
  }});
}
guardHTML(document.getElementById("shop-body"));

/* --- каталог на компьютере: таблица, быстрая печать ценника в строке, панель товара справа --- */
let catSel = {}, catQty = {};
function catDesk() {
  $("sh-title").textContent = "Каталог";
  const S = catRes, st = S.status || {}, cnt = S.counts || {}, canSell = shopS.me.perms.includes("sell");
  const sel = Object.values(catSel);
  const zero = cnt.all !== undefined && cnt.stock !== undefined ? cnt.all - cnt.stock : undefined;
  $("shop-body").innerHTML = (st.running ? `<div class="card"><b>📦 Загрузка каталога из BILLZ…</b> <span class="hint">${sm(st.loaded)}${st.total ? " из " + sm(st.total) : ""} товаров, идёт в фоне</span></div>` : "") + `
    <div class="dk-tabs">${[["all", "Все", cnt.all], ["stock", "В наличии", cnt.stock], ["empty", "Нулевой остаток", zero]]
      .map(([k, t, n]) => `<button data-co="${k}" class="${catOnly === k ? "on" : ""}">${t}${n !== undefined ? ` (${sm(n)})` : ""}</button>`).join("")}</div>
    <div class="dk-bar"><input id="cat-q" placeholder="🔎 Артикул, баркод, наименование   ( / )" value="${esc(catQ)}" autocomplete="off">
      ${sel.length ? `<button class="btn btn-soft" id="dk-unsel">✕ Снять выбор</button>` : ""}
      <button class="btn btn-main" id="dk-print" ${sel.length ? "" : "disabled"}>🖨 Печать ценников${sel.length ? " · " + sel.length : ""}</button>
      ${canSell && cartCount() ? `<button class="btn btn-soft" id="cat-cart">🛒 Корзина · ${sm(cartTotal())}</button>` : ""}</div>
    <div class="card dk-wrap"><table class="dk-tbl"><thead><tr><th style="width:34px"><input type="checkbox" id="dk-all" title="Выбрать все на странице"></th><th style="width:56px">Фото</th>
      <th>Наименование</th><th>Артикул</th><th>Баркод</th><th>Категория</th><th class="r">Остаток</th><th class="r">Цена продажи</th><th>Печать ценника</th>${canSell ? "<th></th>" : ""}</tr></thead>
    <tbody>${S.items.map((x, i) => `<tr data-ci="${i}"><td><input type="checkbox" data-cs="${i}" ${catSel[x.id] ? "checked" : ""}></td><td>${catImg(x)}</td>
      <td class="nm">${esc(x.name)}</td><td>${esc(x.sku || "")}</td><td>${esc(x.barcode || "")}</td><td class="hint">${esc(x.category || "—")}</td>
      <td class="r">${x.stock > 0 ? sm(x.stock) + " " + esc(x.unit) : '<span class="hint">0</span>'}</td><td class="r"><b>${sm(x.price)}</b> UZS</td>
      <td><span class="dk-pq"><input data-pq="${i}" inputmode="numeric" value="${catQty[x.id] || 1}" title="Сколько ценников"><button data-pp="${i}" title="Печать ценника">🖨</button></span></td>
      ${canSell ? `<td><button class="cat-add" data-ca="${i}" title="В корзину">＋</button></td>` : ""}</tr>`).join("")
      || `<tr><td colspan="10"><div class="empty">Ничего не найдено</div></td></tr>`}</tbody></table>
    ${S.more ? `<button class="btn btn-soft" style="width:calc(100% - 24px);margin:12px" id="cat-more">Показать ещё</button>` : ""}</div>`;
  document.querySelectorAll("[data-co]").forEach(b => b.onclick = () => { catOnly = b.dataset.co; shopCatalog(); });
  const q = $("cat-q");
  q.oninput = () => { clearTimeout(catTimer); catTimer = setTimeout(() => { catQ = q.value.trim(); catLoad().then(() => { catDesk(); const n = $("cat-q"); n.focus(); n.setSelectionRange(n.value.length, n.value.length); }); }, 400); };
  q.onkeydown = e => { if (e.key !== "Enter") return;  // сканер штрихкода: код + Enter → товар в корзину
    clearTimeout(catTimer); catQ = q.value.trim();
    catLoad().then(r => { if (r.exact && r.items.length && canSell) { catAdd(r.items[0]); catQ = ""; } catDesk(); $("cat-q").focus(); }); };
  const item = el => S.items[+el.dataset.cs];
  document.querySelectorAll("[data-cs]").forEach(b => b.onchange = () => { const x = item(b); if (b.checked) catSel[x.id] = x; else delete catSel[x.id]; catDesk(); });
  $("dk-all").checked = S.items.length > 0 && S.items.every(x => catSel[x.id]);
  $("dk-all").onchange = e => { S.items.forEach(x => { if (e.target.checked) catSel[x.id] = x; else delete catSel[x.id]; }); catDesk(); };
  document.querySelectorAll("[data-pq]").forEach(i => { i.onclick = e => e.stopPropagation();
    i.oninput = () => { catQty[S.items[+i.dataset.pq].id] = Math.max(1, Math.min(999, parseInt(i.value) || 1)); };
    i.onkeydown = e => { if (e.key === "Enter") { e.preventDefault(); const x = S.items[+i.dataset.pq]; printTags([{x, n: catQty[x.id] || 1}]); } }; });
  document.querySelectorAll("[data-pp]").forEach(b => b.onclick = e => { e.stopPropagation(); const x = S.items[+b.dataset.pp]; printTags([{x, n: catQty[x.id] || 1}]); });
  document.querySelectorAll("[data-ca]").forEach(b => b.onclick = e => { e.stopPropagation(); catAdd(S.items[+b.dataset.ca]); catDesk(); });
  document.querySelectorAll("[data-ci]").forEach(r => r.onclick = e => { if (e.target.closest("input, button")) return; catDrawer(S.items[+r.dataset.ci]); });
  $("dk-print").onclick = () => { const s = Object.values(catSel); if (s.length) tagDialog(s); };
  if ($("dk-unsel")) $("dk-unsel").onclick = () => { catSel = {}; catDesk(); };
  if ($("cat-more")) $("cat-more").onclick = () => catLoad(true).then(catDesk);
  if ($("cat-cart")) $("cat-cart").onclick = () => { shopTab = "sell"; cart.view = "cart"; cart.step = "amount"; shopGo(); };
}
function dkPanel(id, html, cls) {
  let el = $(id);
  if (!el) { el = document.createElement("div"); el.id = id; document.body.appendChild(el); }
  el.className = cls; el.innerHTML = `<div class="dk-bg"></div><div class="dk-in">${html}</div>`;
  el.querySelector(".dk-bg").onclick = () => el.remove();
  el.querySelectorAll("[data-x]").forEach(b => b.onclick = () => el.remove());
  return el;
}
async function catDrawer(x) {  // карточка товара справа (как в BILLZ): история, цены, остатки; «Добавить остатки» / «Печать ценников» / «Изменить»
  const canSell = shopS.me.perms.includes("sell");
  const head = d => `<div class="dk-dh">${catImg(d)}<div style="flex:1;min-width:0"><b style="font-size:20px">${esc(d.name)}</b>
      <div class="hint" style="font-size:13px">${esc([d.sku, d.barcode, d.category].filter(Boolean).join(" / "))} / ${sm(d.price)} UZS</div></div><button class="sh-icon" data-x>✕</button></div>`;
  const el = dkPanel("dk-drawer", head(x) + `<div class="empty">Загрузка…</div>`, "dk-drawer");
  let d; try { d = await api("/api/shop/catalog", {action: "full", id: x.id}); } catch (e) { toast(e.message); return; }
  if (!document.body.contains(el)) return;
  const sup = d.shops.length && d.shops[0].supply !== undefined, cur = d.cur || "UZS";
  const mk = s => { const base = s.supply * (cur === "UZS" ? 1 : (d.fx || {})[cur] || 0); return base > 0 ? sm(Math.round((s.price / base - 1) * 10000) / 100) + " %" : "—"; };
  const hist = d.history || [];
  el.querySelector(".dk-in").innerHTML = head(d) + `
    <div class="dk-sec">История товара</div>
    ${hist.length ? `<table class="dk-tbl"><thead><tr><th>Дата</th><th>Действие</th><th class="r">Кол-во</th><th>Магазин</th></tr></thead>
      <tbody>${hist.slice(0, 30).map(h => `<tr style="cursor:default"><td class="hint" style="white-space:nowrap">${esc(h.date)}</td><td>${esc(h.text)}${h.by ? `<div class="hint" style="font-size:12px">${esc(h.by)}</div>` : ""}</td>
        <td class="r">${h.qty !== null && h.qty !== undefined ? (h.qty > 0 ? "+" : "") + sm(h.qty) : ""}</td><td>${esc(h.shop || "")}</td></tr>`).join("")}</tbody></table>`
      : `<div class="hint" style="font-size:13px">Пока пусто: здесь будут продажи, изменения и добавленные остатки.</div>`}
    <div class="dk-sec">Цены</div>
    <table class="dk-tbl"><thead><tr><th>Магазин</th>${sup ? '<th class="r">Цена прихода</th><th class="r">Наценка</th>' : ""}<th class="r">Цена продажи</th><th class="r">Оптовая цена</th></tr></thead>
      <tbody>${d.shops.map(s => `<tr style="cursor:default"><td>${esc(s.name)}</td>${sup ? `<td class="r">${s.supply ? sm(s.supply) + " " + cur : "—"}</td><td class="r">${mk(s)}</td>` : ""}
        <td class="r"><b>${sm(s.price)}</b> UZS</td><td class="r">${s.whole ? sm(s.whole) + " UZS" : "—"}</td></tr>`).join("")}</tbody></table>
    <div class="dk-sec">Остатки · всего ${sm(d.stock_all)} ${esc(d.unit)}</div>
    <table class="dk-tbl"><thead><tr><th>Магазин</th><th class="r">Активные</th><th class="r">Малый остаток</th></tr></thead>
      <tbody>${d.shops.map(s => `<tr style="cursor:default"><td>${esc(s.name)}</td><td class="r">${s.stock ? `<b>${sm(s.stock)}</b>` : '<span class="hint">0</span>'}</td>
        <td class="r">${s.low ? `<span style="${s.stock <= s.low ? "color:var(--red)" : ""}">${sm(s.low)}</span>` : '<span class="hint">0</span>'}</td></tr>`).join("")}</tbody></table>
    ${d.desc ? `<div class="dk-sec">Описание</div><div style="white-space:pre-line;font-size:14px;line-height:1.45">${esc(d.desc)}</div>` : ""}
    <div style="flex:1"></div>
    <div class="dk-btns">${d.can_edit ? `<button class="btn btn-main" id="dd-stock">＋ Добавить остатки</button>` : ""}<button class="btn btn-main" id="dd-print">Печать ценников</button>
      ${d.can_edit ? `<button class="btn btn-main" id="dd-edit">Изменить</button>` : ""}${canSell ? `<button class="btn btn-soft" id="dd-cart">＋ В корзину</button>` : ""}</div>`;
  el.querySelectorAll("[data-x]").forEach(b => b.onclick = () => el.remove());
  $("dd-print").onclick = () => tagDialog([Object.assign({}, x, d)]);
  if ($("dd-cart")) $("dd-cart").onclick = () => { catAdd(x); el.remove(); if (shopTab === "catalog") shopCatalog(false); };
  if ($("dd-edit")) $("dd-edit").onclick = () => { el.remove(); catEdit = {id: d.id, d: JSON.parse(JSON.stringify(d))}; renderShop(); window.scrollTo(0, 0); };
  if ($("dd-stock")) $("dd-stock").onclick = () => stockSheet(d, () => { el.remove(); catDrawer(x); });
}
function stockSheet(d, after) {
  invSheet(`<h3>Добавить остатки</h3><div class="hint" style="font-size:13px;margin:-6px 0 10px">${esc(d.name)}. Только в нашем ERP — BILLZ не меняется. Минус — убрать.</div>
    <div class="f-lbl">Магазин</div><select id="sk-shop">${d.shops.map(s => `<option value="${s.idx}">${esc(s.name)} · сейчас ${sm(s.stock)}</option>`).join("")}</select>
    <div class="f-lbl">Количество</div><input id="sk-q" inputmode="decimal" placeholder="10">
    <div class="two" style="margin-top:12px"><button class="btn btn-soft" id="sk-x">Отмена</button><button class="btn btn-main" id="sk-ok">Добавить</button></div>`);
  setTimeout(() => $("sk-q").focus(), 80);
  $("sk-x").onclick = invSheetClose;
  $("sk-ok").onclick = () => api("/api/shop/catalog", {action: "add_stock", id: d.id, shop: +$("sk-shop").value, qty: $("sk-q").value.trim()})
    .then(r => { toast(r.msg); if (r.ok) { invSheetClose(); catRes = null; after && after(); } }).catch(e => toast(e.message));
}
/* --- «Редактирование товара» (как в BILLZ): Основные · Цены · Остатки · Характеристики; меняется только у нас --- */
let catEdit = null;
const ean13 = body12 => { let s = 0; for (let i = 0; i < 12; i++) s += +body12[i] * (i % 2 ? 3 : 1); return body12 + ((10 - s % 10) % 10); };
function catEditPage() {
  const E = catEdit, d = E.d, cur = d.cur || "UZS";
  $("sh-title").textContent = "Редактирование товара";
  const head = $("sh-head-btn"); head.style.visibility = "visible"; head.textContent = "‹"; head.onclick = () => { catEdit = null; renderShop(); };
  const num = v => v || v === 0 ? String(Math.round((+v || 0) * 100) / 100).replace(/\B(?=(\d{3})+(?!\d))/g, " ") : "";
  const rate = () => cur === "UZS" ? 1 : +(d.fx || {})[cur] || 0;
  const mkp = s => { const b = (+s.supply || 0) * rate(); return b > 0 && s.price ? Math.round((s.price / b - 1) * 10000) / 100 : ""; };
  const inp = (sh, f, i, unit) => `<label class="pe-in"><input data-pf="${f}" data-pi="${i}" inputmode="decimal" value="${f === "mk" ? mkp(sh) : num(sh[f])}"><i>${unit}</i></label>`;
  $("shop-body").innerHTML = `<div class="pe">
    <div class="pe-nav">${[["pe-main", "Основные"], ["pe-price", "Цены"], ["pe-stock", "Остатки"], ["pe-attr", "Характеристики"]]
      .map(([k, t]) => `<button data-pn="${k}">${t}</button>`).join("")}</div>
    <div class="pe-body">
      <div class="pe-h"><b>${esc(d.name)}</b><button class="btn btn-main" id="pe-save">Применить</button></div>
      <div class="hint" style="font-size:12.5px;margin:-4px 0 6px">Изменения — только в нашем ERP. BILLZ не меняется, обновления из BILLZ наши правки не сотрут.</div>
      <div class="pe-sec" id="pe-main">Основные</div>
      <div class="card"><div class="f-lbl">Наименование *</div><input id="pe-name" maxlength="200" value="${esc(d.name)}">
        <div class="two"><div><div class="f-lbl">Артикул *</div><label class="pe-gen"><input id="pe-sku" maxlength="64" value="${esc(d.sku || "")}"><button id="pe-gsku">Генерировать</button></label></div>
          <div><div class="f-lbl">Штрихкод *</div><label class="pe-gen"><input id="pe-bar" maxlength="64" value="${esc(d.barcode || "")}"><button id="pe-gbar">Генерировать</button></label></div></div>
        <div class="two"><div><div class="f-lbl">Единица измерения</div><select id="pe-unit">${["шт", "пара", "комплект", "г", "кг", "м"].concat(["шт", "пара", "комплект", "г", "кг", "м"].includes(d.unit) ? [] : [d.unit])
          .map(u => `<option ${u === d.unit ? "selected" : ""}>${esc(u)}</option>`).join("")}</select></div><div></div></div></div>
      <div class="pe-sec" id="pe-price">Цены</div>
      <div class="card"><div class="two" style="margin-bottom:8px"><div><div class="f-lbl" style="margin-top:0">Валюта цены прихода</div><select id="pe-cur">${["UZS", "CNY", "USD"].map(c => `<option ${c === cur ? "selected" : ""}>${c}</option>`).join("")}</select></div>
        <div>${cur !== "UZS" ? `<div class="f-lbl" style="margin-top:0">Курс: 1 ${cur} = … UZS</div><input id="pe-fx" inputmode="decimal" value="${(d.fx || {})[cur] || ""}">` : ""}</div></div>
        <div class="dk-wrap"><table class="dk-tbl pe-tbl"><thead><tr><th>Магазин</th><th>Цена прихода *</th><th>Наценка</th><th>Цена продажи *</th><th>Оптовая цена</th></tr></thead>
        <tbody>${d.shops.map((s, i) => `<tr style="cursor:default"><td>${esc(s.name)}</td><td>${inp(s, "supply", i, cur)}</td><td>${inp(s, "mk", i, "%")}</td><td>${inp(s, "price", i, "UZS")}</td><td>${inp(s, "whole", i, "UZS")}</td></tr>`).join("")}</tbody></table></div>
        ${d.shops.length > 1 ? `<button class="btn btn-soft btn-sm" id="pe-same" style="margin-top:8px">Цены первого магазина — во все</button>` : ""}</div>
      <div class="pe-sec" id="pe-stock">Остатки</div>
      <div class="card"><div class="dk-wrap"><table class="dk-tbl pe-tbl"><thead><tr><th>Магазин</th><th>Кол-во *</th><th>Малый остаток</th></tr></thead>
        <tbody>${d.shops.map((s, i) => `<tr style="cursor:default"><td>${esc(s.name)}</td><td>${inp(s, "stock", i, d.unit || "шт")}</td><td>${inp(s, "low", i, d.unit || "шт")}</td></tr>`).join("")}</tbody></table></div></div>
      <div class="pe-sec" id="pe-attr">Характеристики</div>
      <div class="card"><div class="two"><div><div class="f-lbl">Бренд</div><input id="pe-brand" maxlength="80" value="${esc(d.brand || "")}" placeholder="Введите бренд"></div>
        <div><div class="f-lbl">Категория</div><input id="pe-cat" maxlength="80" value="${esc(d.category || "")}" placeholder="Название категории"></div></div>
        <div class="f-lbl">Описание</div><textarea id="pe-desc" rows="4" maxlength="2000" placeholder="Металл, проба, размер, вставки…">${esc(d.desc || "")}</textarea></div>
    </div></div>`;
  const val = el => +String(el.value).replace(/\s/g, "").replace(",", ".") || 0;
  const read = () => { d.name = $("pe-name").value.trim(); d.sku = $("pe-sku").value.trim(); d.barcode = $("pe-bar").value.trim(); d.unit = $("pe-unit").value;
    d.brand = $("pe-brand").value.trim(); d.category = $("pe-cat").value.trim(); d.desc = $("pe-desc").value; };
  document.querySelectorAll("[data-pf]").forEach(el => el.oninput = () => {
    const s = d.shops[+el.dataset.pi], f = el.dataset.pf, b = (+s.supply || 0) * rate();
    if (f === "mk") { if (b > 0) { s.price = Math.round(b * (1 + val(el) / 100)); const p = document.querySelector(`[data-pf="price"][data-pi="${el.dataset.pi}"]`); p.value = num(s.price); } return; }
    s[f] = val(el);
    const m = document.querySelector(`[data-pf="mk"][data-pi="${el.dataset.pi}"]`); if (m && (f === "price" || f === "supply")) m.value = mkp(s);
  });
  if (d.shops.length > 1) document.querySelectorAll('[data-pf="price"], [data-pf="supply"], [data-pf="whole"]').forEach(el => {  // «Применить ко всем» над полем цены (как в BILLZ)
    el.onfocus = () => { document.querySelectorAll(".pe-all").forEach(x => x.remove());
      const b = document.createElement("button"); b.className = "pe-all"; b.type = "button"; b.textContent = "Применить ко всем";
      b.onmousedown = e => e.preventDefault();
      b.onclick = e => { e.preventDefault(); const f = el.dataset.pf, v = val(el);
        d.shops.forEach((s, i) => { s[f] = v; const o = document.querySelector(`[data-pf="${f}"][data-pi="${i}"]`); if (o && o !== el) o.value = num(v);
          const m = document.querySelector(`[data-pf="mk"][data-pi="${i}"]`); if (m) m.value = mkp(s); });
        b.remove(); toast("✅ Во все магазины: " + num(v)); };
      el.parentNode.appendChild(b); };
    el.addEventListener("blur", () => setTimeout(() => { const b = el.parentNode.querySelector(".pe-all"); if (b && document.activeElement !== el) b.remove(); }, 150));
  });
  document.querySelectorAll("[data-pn]").forEach(b => b.onclick = () => $(b.dataset.pn).scrollIntoView({behavior: "smooth", block: "start"}));
  $("pe-gsku").onclick = e => { e.preventDefault(); $("pe-sku").value = "RD" + String(Date.now()).slice(-7); };
  $("pe-gbar").onclick = e => { e.preventDefault(); $("pe-bar").value = ean13("20" + String(Date.now()).slice(-10)); };
  $("pe-cur").onchange = () => { read(); d.cur = $("pe-cur").value; catEditPage(); };
  if ($("pe-fx")) $("pe-fx").oninput = () => { d.fx = Object.assign({}, d.fx, {[cur]: val($("pe-fx"))}); d.shops.forEach((s, i) => { const m = document.querySelector(`[data-pf="mk"][data-pi="${i}"]`); if (m) m.value = mkp(s); }); };
  if ($("pe-same")) $("pe-same").onclick = () => { read(); const f = d.shops[0]; d.shops.forEach(s => { s.supply = f.supply; s.price = f.price; s.whole = f.whole; }); catEditPage(); };
  $("pe-save").onclick = () => { read();
    if (!d.name) return toast("Введите наименование");
    if (d.shops.some(s => !(+s.price > 0))) return toast("Укажите цену продажи во всех магазинах");
    const btn = $("pe-save"); btn.disabled = true;
    api("/api/shop/catalog", {action: "save", id: d.id, name: d.name, sku: d.sku, barcode: d.barcode, unit: d.unit, brand: d.brand, category: d.category,
      desc: d.desc, cur: d.cur || "UZS", fx: d.fx, shops: d.shops.map(s => ({idx: s.idx, supply: s.supply, price: s.price, whole: s.whole, stock: s.stock, low: s.low}))})
      .then(r => { btn.disabled = false; toast(r.msg); if (r.ok) { catEdit = null; catRes = null; renderShop(); setTimeout(() => catDrawer(r.item), 300); } })
      .catch(e => { btn.disabled = false; toast(e.message); }); };
}

/* --- ценники: термоэтикетка (по умолчанию 30×20 мм), штрихкод EAN-13 / Code 128, печать через окно печати браузера --- */
const TAG_SIZES = [[30, 20], [20, 30], [40, 30], [58, 40]];
const tagSize = () => { try { const v = JSON.parse(localStorage.getItem("radi_tag_size") || "null"); if (v && v[0]) return v; } catch (e) {} return [30, 20]; };
const C128 = ("212222 222122 222221 121223 121322 131222 122213 122312 132212 221213 221312 231212 112232 122132 122231 113222 123122 123221 223211 221132 "
  + "221231 213212 223112 312131 311222 321122 321221 312212 322112 322211 212123 212321 232121 111323 131123 131321 112313 132113 132311 211313 "
  + "231113 231311 112133 112331 132131 113123 113321 133121 313121 211331 231131 213113 213311 213131 311123 311321 331121 312113 312311 332111 "
  + "314111 221411 431111 111224 111422 121124 121421 141122 141221 112214 112412 122114 122411 142112 142211 241211 221114 413111 241112 134111 "
  + "111242 121142 121241 114212 124112 124211 411212 421112 421211 212141 214121 412121 111143 111341 131141 114113 114311 411113 411311 113141 "
  + "114131 311141 411131 211412 211214 211232 2331112").split(" ");
const EAN_L = ["0001101", "0011001", "0010011", "0111101", "0100011", "0110001", "0101111", "0111011", "0110111", "0001011"];
const EAN_P = ["LLLLLL", "LLGLGG", "LLGGLG", "LLGGGL", "LGLLGG", "LGGLLG", "LGGGLL", "LGLGLG", "LGLGGL", "LGGLGL"];
function eanOk(s) {
  if (!/^\d{13}$/.test(s)) return false;
  let t = 0; for (let i = 0; i < 12; i++) t += +s[i] * (i % 2 ? 3 : 1);
  return (10 - t % 10) % 10 === +s[12];
}
function barModules(s) {  // строка из 0/1 — модули штрихкода
  s = String(s || "").trim();
  if (eanOk(s)) {
    const R = d => EAN_L[d].replace(/./g, c => c === "0" ? "1" : "0"), G = d => R(d).split("").reverse().join("");
    let m = "101";
    for (let i = 1; i <= 6; i++) m += EAN_P[+s[0]][i - 1] === "L" ? EAN_L[+s[i]] : G(+s[i]);
    m += "01010";
    for (let i = 7; i <= 12; i++) m += R(+s[i]);
    return {m: m + "101", ean: true};
  }
  let codes;
  if (/^\d+$/.test(s) && s.length % 2 === 0 && s.length >= 4) { codes = [105]; for (let i = 0; i < s.length; i += 2) codes.push(+s.substr(i, 2)); }
  else { codes = [104]; for (const ch of s) { const c = ch.charCodeAt(0); codes.push(c >= 32 && c < 128 ? c - 32 : 0); } }
  let sum = codes[0]; for (let i = 1; i < codes.length; i++) sum += codes[i] * i;
  codes.push(sum % 103, 106);
  let m = "", bar = true;
  for (const w of codes.map(c => C128[c]).join("")) { m += (bar ? "1" : "0").repeat(+w); bar = !bar; }
  return {m, ean: false};
}
function barSVG(s) {
  if (!s) return "";
  const {m, ean} = barModules(s), q = ean ? 9 : 10, W = m.length + q * 2;
  let r = "", i = 0;
  while (i < m.length) { if (m[i] === "1") { let j = i; while (m[j] === "1") j++; r += `<rect x="${i + q}" y="0" width="${j - i}" height="40"/>`; i = j; } else i++; }
  return `<svg viewBox="0 0 ${W} 40" preserveAspectRatio="none" xmlns="http://www.w3.org/2000/svg">${r}</svg>`;
}
/* Шаблон этикетки (Настройки → «🏷 Этикетка», один для всех): порядок строк, показ, выравнивание, размер, жирность, курсив, сдвиг */
const TAG_ROWS = {n: "Название товара", p: "Цена", s: "Артикул", b: "Штрихкод", d: "Цифры штрихкода"};
const TAG_DEF = () => ({fit: "space-between", rows: [
  {k: "n", show: false, al: "c", size: 100, w: 600, it: false, dy: 0},
  {k: "p", show: true, al: "c", size: 100, w: 800, it: false, dy: 0},
  {k: "s", show: true, al: "c", size: 100, w: 700, it: true, dy: 0},
  {k: "b", show: true, h: 0, dy: 0},
  {k: "d", show: true, al: "c", size: 100, w: 400, it: false, dy: 0}]});
function tagLayout(L) {
  L = L || (shopS && shopS.settings && shopS.settings.tag_layout);
  const D = TAG_DEF(); if (!L || !Array.isArray(L.rows)) return D;
  const rows = L.rows.filter(r => r && TAG_ROWS[r.k]).map(r => Object.assign({}, D.rows.find(d => d.k === r.k), r));
  D.rows.forEach(d => { if (!rows.some(r => r.k === d.k)) rows.push(d); });
  return {fit: L.fit || D.fit, rows};
}
function tagHTML(x, L) {
  L = tagLayout(L);
  const code = x.barcode || x.sku || "", bm = code ? barModules(code) : null;
  const txt = {n: esc(x.name || ""), p: sm(x.price) + " UZS", s: esc(x.sku || ""),
    d: !code ? "" : bm.ean ? `${code[0]}&nbsp;&nbsp;${code.slice(1, 7)}&nbsp;&nbsp;${code.slice(7)}` : esc(code)};
  return `<div class="lbl" style="justify-content:${L.fit}">${L.rows.filter(r => r.show).map(r => {
    const mt = r.dy ? `margin-top:${r.dy}mm;` : "";
    if (r.k === "b") return code ? `<div class="b" style="${mt}${r.h ? `flex:none;height:${r.h}%;` : ""}">${barSVG(code)}</div>` : "";
    if (!txt[r.k]) return "";
    return `<div class="${r.k}" style="${mt}width:100%;text-align:${{l: "left", c: "center", r: "right"}[r.al] || "center"};font-size:calc(var(--f${r.k}) * ${(+r.size || 100) / 100});font-weight:${+r.w || 400};font-style:${r.it ? "italic" : "normal"}">${txt[r.k]}</div>`;
  }).join("")}</div>`;
}
function tagCSS(w, h) {
  const f = Math.min(w, h * 1.5);
  return `@page{size:${w}mm ${h}mm;margin:0}html,body{margin:0;padding:0;background:#fff}
    .lbl{--fn:${f * .16}pt;--fp:${f * .3}pt;--fs:${f * .21}pt;--fd:${f * .17}pt}
    .n{line-height:1.05;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
    .lbl{width:${w}mm;height:${h}mm;box-sizing:border-box;padding:${h * .05}mm ${w * .05}mm ${h * .03}mm;display:flex;flex-direction:column;align-items:center;justify-content:space-between;
      overflow:hidden;page-break-after:always;break-after:page;font-family:Arial,Helvetica,sans-serif;color:#000;text-align:center}
    .lbl:last-child{page-break-after:auto;break-after:auto}
    .p{font-weight:800;font-size:${Math.min(w, h * 1.5) * .3}pt;line-height:1;white-space:nowrap}.s{font-weight:700;font-style:italic;font-size:${Math.min(w, h * 1.5) * .21}pt;line-height:1.05}
    .b{width:100%;flex:1;display:flex;flex-direction:column;min-height:0;justify-content:flex-end}.b svg{width:100%;flex:1;min-height:0;display:block;fill:#000}
    .d{font-size:${Math.min(w, h * 1.5) * .17}pt;line-height:1.1;letter-spacing:.04em;white-space:nowrap}`;
}
function printTags(list, L) {
  const total = list.reduce((a, t) => a + t.n, 0);
  if (!total) return toast("Нечего печатать");
  if (total > 300 && !confirm(`Напечатать ${total} ценников?`)) return;
  const [w, h] = tagSize();
  const html = `<!doctype html><html><head><meta charset="utf-8"><title>Ценники</title><style>${tagCSS(w, h)}</style></head><body>`
    + list.map(t => tagHTML(t.x, L).repeat(t.n)).join("") + "</body></html>";  // шаблон — из настроек (L — из редактора)
  const old = $("tag-print"); if (old) old.remove();
  const f = document.createElement("iframe"); f.id = "tag-print";
  f.style.cssText = "position:fixed;right:0;bottom:0;width:0;height:0;border:0;visibility:hidden";
  f.onload = () => { try { f.contentWindow.focus(); f.contentWindow.print(); } catch (e) { toast("Печать не открылась: " + e.message); } };
  f.srcdoc = html; document.body.appendChild(f);
  toast(`🖨 Ценников: ${total} — выберите принтер (Xprinter) и нажмите «Печать»`);
}
function tagDialog(items) {
  let mode = "manual", skip = true, size = tagSize();
  const one = items.length === 1;
  const draw = () => {
    const [w, h] = size, x = items[0], sc = Math.min(260 / w, 200 / h);
    const el = dkPanel("dk-modal", `<div class="dk-mh"><b style="font-size:19px">🖨 Печать ценников</b><span class="hint">${one ? esc(x.name) : items.length + " товаров"}</span><button class="sh-icon" data-x>✕</button></div>
      <div class="dk-mg"><div>
        <div class="f-lbl">Размер этикетки, мм</div>
        <div class="seg" style="margin-bottom:12px">${TAG_SIZES.map(s => `<button data-ts="${s.join("x")}" class="${s.join("x") === size.join("x") ? "on" : ""}">${s[0]}×${s[1]}</button>`).join("")}</div>
        <div class="f-lbl">Количество ценников</div>
        <div class="seg" style="margin-bottom:10px"><button data-tm="manual" class="${mode === "manual" ? "on" : ""}">Ручной ввод</button><button data-tm="stock" class="${mode === "stock" ? "on" : ""}">По остаткам</button></div>
        ${mode === "manual" ? (one ? `<input id="tg-n" inputmode="numeric" value="${catQty[x.id] || 1}" style="margin:0">`
          : `<div class="hint" style="font-size:13px">По количеству в строках таблицы (сейчас: ${items.reduce((a, y) => a + (catQty[y.id] || 1), 0)} шт.)</div>`)
          : `<label style="display:flex;gap:8px;align-items:center;font-size:14px"><input type="checkbox" id="tg-skip" ${skip ? "checked" : ""} style="width:17px;height:17px;margin:0"> Пропускать нулевые остатки</label>
            <div class="hint" style="font-size:13px;margin-top:6px">Всего: ${items.reduce((a, y) => a + Math.max(0, Math.round(y.stock || 0)), 0)} шт.</div>`}
        <div class="hint" style="font-size:12px;margin-top:14px">В окне печати выберите принтер Xprinter. В первый раз в «Дополнительных настройках» поставьте размер бумаги ${w}×${h} мм и поля «Нет».</div>
      </div>
      <div class="dk-prev"><style>${tagCSS(w, h).replace(/@page[^}]*}|html,body[^}]*}/g, "").replace(/\.(lbl|n|p|s|b|d)\b/g, ".dk-prev .$1")}</style>
        <div style="transform:scale(${sc / 3.78});transform-origin:center">${tagHTML(x)}</div></div></div>
      ${shopS.me.perms.includes("settings") ? `<button class="link" id="tg-set" style="display:block;margin:0 auto 10px;font-size:14px">⚙️ Настроить этикетку</button>` : ""}
      <div class="dk-btns"><button class="btn btn-soft" id="tg-test">Тестовая печать</button><button class="btn btn-main" id="tg-all">Печатать все</button></div>`, "dk-modal");
    el.querySelectorAll("[data-ts]").forEach(b => b.onclick = () => { size = b.dataset.ts.split("x").map(Number); try { localStorage.setItem("radi_tag_size", JSON.stringify(size)); } catch (e) {} draw(); });
    el.querySelectorAll("[data-tm]").forEach(b => b.onclick = () => { mode = b.dataset.tm; draw(); });
    if ($("tg-skip")) $("tg-skip").onchange = e => { skip = e.target.checked; };
    if ($("tg-n")) $("tg-n").oninput = e => { catQty[x.id] = Math.max(1, Math.min(999, parseInt(e.target.value) || 1)); };
    $("tg-test").onclick = () => printTags([{x, n: 1}]);
    if ($("tg-set")) $("tg-set").onclick = () => { el.remove(); document.querySelectorAll(".dk-drawer, #dk-drawer").forEach(d => d.remove());
      shopTab = "menu"; shopSub = "set"; shopSubPrev = null; setSec = "tags"; renderShop(); window.scrollTo(0, 0); };
    $("tg-all").onclick = () => {
      const list = items.map(y => ({x: y, n: mode === "stock" ? Math.max(skip ? 0 : 1, Math.round(y.stock || 0)) : (catQty[y.id] || 1)})).filter(t => t.n > 0);
      el.remove(); printTags(list);
    };
  };
  draw();
}

/* --- каталог товаров (копия BILLZ) --- */
let catQ = "", catOnly = "all", catRes = null, catTimer = null;
const catImg = x => x.image ? `<img class="cat-img" src="${esc(x.image)}" loading="lazy" onerror="this.outerHTML='<div class=cat-img>💍</div>'">` : `<div class="cat-img">💍</div>`;
async function catLoad(more = false) {
  const r = await api("/api/shop/catalog", {q: catQ, only: catOnly, offset: more && catRes ? catRes.items.length : 0, desk: isDesk()});
  const counts = r.counts && r.counts.all !== undefined ? r.counts : (catRes || {}).counts || {};  // счётчики — только без поиска
  if (more && catRes) { catRes.items = catRes.items.concat(r.items); catRes.more = r.more; } else catRes = Object.assign({}, r, {counts});
  return r;
}
function shopCatalog(fresh = true) {
  $("sh-title").textContent = "Каталог";
  if (fresh) { $("shop-body").innerHTML = `<div class="card empty">Загрузка…</div>`; catLoad().then(() => shopCatalog(false)).catch(e => toast(e.message)); return; }
  const S = catRes, st = S.status || {}, owner = shopS.me.role === "owner", canSell = shopS.me.perms.includes("sell"), cnt = S.counts || {};
  const sync = st.running ? `<div class="card"><b>📦 Загрузка каталога из BILLZ…</b><div class="hint" style="font-size:13px;margin-top:4px">
      ${sm(st.loaded)}${st.total ? " из " + sm(st.total) : ""} товаров. Идёт в фоне — можно работать.</div></div>`
    : st.error ? `<div class="card"><b>⚠️ Загрузка каталога остановилась</b><div class="hint" style="font-size:12.5px;margin-top:4px">${esc(st.error)}</div>
      ${owner ? `<button class="btn btn-soft" style="width:100%;margin-top:8px" id="cat-sync">Продолжить загрузку</button>` : ""}</div>` : "";
  const empty = !S.items.length && !catQ && catOnly === "all";
  if (isDesk() && !(empty && !st.running) && !st.error) return catDesk();
  $("shop-body").innerHTML = sync + (empty && !st.running ? `<div class="card"><b>📦 Каталог пока пуст</b>
      <div class="hint" style="font-size:13px;margin:6px 0 10px">Товары копируются из BILLZ к нам — один раз полностью (долго: товаров много, идёт в фоне), потом раз в час только изменения.</div>
      ${owner ? `<button class="btn btn-main" style="width:100%" id="cat-sync">Загрузить каталог из BILLZ</button>` : `<div class="hint">Загрузку запускает владелец.</div>`}</div>` : `
    <div class="chips" style="margin-bottom:10px">${[["all", "Все" + (cnt.all !== undefined ? " (" + sm(cnt.all) + ")" : "")], ["stock", "В наличии" + (cnt.stock !== undefined ? " (" + sm(cnt.stock) + ")" : "")], ["empty", "Нет в наличии"]]
      .map(([k, t]) => `<button class="${catOnly === k ? "on" : ""}" data-co="${k}">${t}</button>`).join("")}</div>
    <input id="cat-q" placeholder="🔎 Поиск: название, артикул, штрихкод" value="${esc(catQ)}" autocomplete="off" style="margin-bottom:10px">
    <div class="card">${S.items.length ? S.items.map((x, i) => `<div class="cat-row" data-ci="${i}">${catImg(x)}<div class="cat-info"><b>${esc(x.name)}</b>
        <div class="cat-price">${sm(x.price)} UZS</div>
        <div class="hint" style="font-size:12px">${x.stock > 0 ? sm(x.stock) + " " + esc(x.unit) : "нет в наличии"}${x.sku ? " / " + esc(x.sku) : ""}${x.barcode ? " / " + esc(x.barcode) : ""}</div></div>
        ${canSell ? `<button class="cat-add" data-ca="${i}">＋</button>` : ""}</div>`).join("")
      : `<div class="empty">Ничего не найдено</div>`}
      ${S.more ? `<button class="btn btn-soft" style="width:100%;margin-top:10px" id="cat-more">Показать ещё</button>` : ""}</div>
    ${cartCount() && canSell ? `<button class="btn btn-main cat-cart" id="cat-cart">🛒 Корзина · ${sm(cartTotal())} UZS</button>` : ""}`);
  if ($("cat-sync")) $("cat-sync").onclick = () => api("/api/shop/settings", {action: "catalog_sync"}).then(r => { toast(r.msg); setTimeout(() => shopCatalog(), 1500); }).catch(e => toast(e.message));
  document.querySelectorAll("[data-co]").forEach(b => b.onclick = () => { catOnly = b.dataset.co; shopCatalog(); });
  const q = $("cat-q");
  if (q) {
    q.oninput = () => { clearTimeout(catTimer); catTimer = setTimeout(() => { catQ = q.value.trim(); catLoad().then(() => { shopCatalog(false); const n = $("cat-q"); n.focus(); n.setSelectionRange(n.value.length, n.value.length); }); }, 400); };
    q.onkeydown = e => { if (e.key !== "Enter") return;  // сканер штрихкода «печатает» код и жмёт Enter — сразу в корзину
      clearTimeout(catTimer); catQ = q.value.trim();
      catLoad().then(r => { if (r.exact && r.items.length && canSell) { catAdd(r.items[0]); catQ = ""; } shopCatalog(false); const n = $("cat-q"); n.focus(); }); };
  }
  document.querySelectorAll("[data-ca]").forEach(b => b.onclick = e => { e.stopPropagation(); catAdd(S.items[+b.dataset.ca]); shopCatalog(false); });
  document.querySelectorAll(".cat-row[data-ci]").forEach(r => r.onclick = e => { if (e.target.closest("button")) return; catDrawer(S.items[+r.dataset.ci]); });
  if ($("cat-more")) $("cat-more").onclick = () => catLoad(true).then(() => shopCatalog(false));
  if ($("cat-cart")) $("cat-cart").onclick = () => { shopTab = "sell"; cart.view = "cart"; cart.step = "amount"; loadShop(); };
}
function catAdd(x) {
  if (!cart.items) cart.items = [];
  const it = cart.items.find(y => y.id === x.id);
  if (it) it.qty++; else cart.items.push({id: x.id, name: x.name, sku: x.sku, barcode: x.barcode, price: x.price, qty: 1, image: x.image});
  if (tg.HapticFeedback) tg.HapticFeedback.notificationOccurred("success");
  toast(`🛒 ${x.name} — в корзине`);
}
/* --- продажа: 2) детали --- */
function sellDetails() {
  if (sellDeskOn()) return sellDesk2();
  $("sh-title").textContent = "Продажа";
  const head = $("sh-head-btn"); head.style.visibility = "visible"; head.textContent = "‹"; head.onclick = () => { cart.step = "amount"; shopSell(); };
  const S = shopS, c = cart.client, seller = S.sellers.find(x => x.id === +cart.seller_id);
  if (c && c.id && cart._pctFor !== c.id) {  // свой % баллов клиента (карточка клиента → «Процент баллов»)
    cart._pctFor = c.id;
    if (c.loyalty_pct !== null && c.loyalty_pct !== undefined && cart.loyalty_mode === "pct") cart.loyalty_value = c.loyalty_pct;
  }
  const disc = cartDiscount(), toPay = cartToPay();
  const loy = !cart.loyalty_on ? 0 : cart.loyalty_mode === "pct" ? (toPay - snum(cart.spend)) * snum(cart.loyalty_value) / 100 : snum(cart.loyalty_value);
  const bon = cart.bonus_mode === "pct" ? toPay * snum(cart.bonus_value) / 100 : snum(cart.bonus_value);
  const row = (id, icon, title, val, act, ok) => `<button class="card row-btn${ok ? " sel-ok" : ""}" id="${id}"><span class="ri">${icon}</span>
    <span class="rt"><b>${title}</b>${val ? `<span>${val}</span>` : ""}</span><span class="ra">${act || "Добавить ›"}</span></button>`;
  $(sellBox).innerHTML = `
    <div class="card" style="text-align:center;padding:14px"><div class="hint" style="font-size:13px">Сумма покупки</div>
      <div style="font-size:30px;font-weight:800">${sm(cartTotal())} <small class="hint" style="font-size:16px">UZS</small></div>
      ${disc ? `<div style="color:var(--green);font-weight:700">скидка −${sm(disc)} → к оплате ${sm(toPay)}</div>` : ""}</div>
    ${row("sd-client", "👤", "Клиент", c ? `${esc(c.name || "Новый клиент")} · ${phFlag(c.phone)}${esc(c.phone)}${c.points ? " · 🎁 " + sm(c.points) : ""}${sdTier(c, "m")}` : "",
      c ? sdTier(c, "d") + "Изменить ›" : "", !!c)}
    ${c && c.debt ? `<div class="card" id="sd-debt" style="border:1px solid rgba(255,69,58,.55);background:rgba(255,69,58,.12)">
      <div style="display:flex;gap:12px;align-items:flex-start"><span style="font-size:24px">⚠️</span><div style="flex:1">
      <b style="color:var(--red)">У клиента долг ${sm(c.debt.left)} UZS</b>
      <div class="hint" style="font-size:13px;margin-top:3px">${c.debt.n} ${c.debt.n === 1 ? "покупка" : c.debt.n < 5 ? "покупки" : "покупок"} в долг · ${c.debt.overdue_days ? `<b style="color:var(--red)">просрочен на ${c.debt.overdue_days} дн.</b> (срок ${c.debt.due})` : "срок " + c.debt.due}</div></div></div>
      ${shopS.me.perms.includes("debts") ? `<button class="btn btn-soft btn-sm" style="width:100%;margin-top:10px" id="sd-repay">💵 Сначала погасить долг</button>` : ""}</div>` : ""}
    ${c && c.last_note ? `<div class="card" style="padding:12px 16px"><div class="hint" style="font-size:12px;margin-bottom:3px">Заметка о клиенте · ${esc(c.last_note.date)}${c.last_note.by ? " · " + esc(c.last_note.by) : ""}</div>
      <div style="white-space:pre-line;font-size:14.5px">${esc(c.last_note.text)}</div></div>` : ""}
    ${row("sd-seller", "🧑‍💼", "Продавец", seller ? esc(seller.name) : "", (seller ? "Изменить ›" : "Выбрать ›") + '<i class="hk hk-k">F1</i>', !!seller)}
    ${cart.promo ? "" : row("sd-disc", "％", "Скидка", disc ? `−${sm(disc)}${cart.discount_mode === "pct" ? ` (${cart.discount_value}%)` : ""}` : "")}
    ${row("sd-promo", "🏷", "Промокод", cart.promo ? `${esc(cart.promo.code)} · −${sm(disc)}${cart.promo.mode === "pct" ? ` (${cart.promo.value}%)` : ""}` : "", cart.promo ? "Убрать ✕" : "")}
    <div class="card row-btn" style="cursor:default"><span class="ri">⭐</span><span class="rt"><b>Баллы лояльности</b>
      <span id="sd-loy-v">${cart.loyalty_on ? `+${sm(loy)}${cart.loyalty_mode === "pct" ? ` (${cart.loyalty_value}%)` : ""} — изменить` : "не начислять"}</span></span>
      <label class="sw"><input type="checkbox" id="sd-loy" ${cart.loyalty_on ? "checked" : ""}><span></span></label></div>
    ${row("sd-bonus", "🎀", "Бонус", bon ? `+${sm(bon)}` : "")}
    <div class="card row-btn" style="cursor:default"><span class="ri">🔁</span><span class="rt"><b>Обмен разрешён</b><span style="color:var(--hint);font-weight:500">1 раз в течение месяца</span></span>
      <label class="sw"><input type="checkbox" id="sd-exch" ${cart.exchange ? "checked" : ""}><span></span></label></div>
    ${row("sd-note", "📝", "Заметка", cart.note ? esc(cart.note.slice(0, 40)) : "")}
    <div class="bottom-bar dk-stick"><button class="btn btn-soft" id="sd-later">Отложить</button><button class="btn btn-main" id="sd-pay">${!cart.client ? "Выбрать клиента" : !cart.seller_id ? "Выбрать продавца" : "Перейти к оплате"}<i class="hk hk-k">Enter</i></button></div>`;
  $("sd-client").onclick = clientSheet;
  if ($("sd-repay")) $("sd-repay").onclick = () => repaySheet({client_id: c.id, left: c.debt.left, title: c.name || c.phone}, async () => {
    try { const k = await api("/api/shop/client", {phone: c.phone}); cart.client = k; } catch (e) {}
    if (cart.step === "details") sellDetails(); });
  $("sd-seller").onclick = () => pickSheet("🧑‍💼 Продавец", S.sellers.filter(x => !S.me.point_id || !x.point_id || x.point_id === S.me.point_id).map(x => [x.id, x.name]), v => { cart.seller_id = +v; });
  if ($("sd-disc")) $("sd-disc").onclick = () => valueSheet("％ Скидка", "discount_mode", "discount_value", true);
  $("sd-promo").onclick = () => {
    if (cart.promo) { cart.promo = null; cart.discount_mode = "sum"; cart.discount_value = 0; return sellDetails(); }
    invSheet(`<div style="text-align:center;font-size:40px">🏷</div><h3 style="text-align:center">Промокод</h3>
      <input id="pr-code" placeholder="Введите промокод" autocomplete="off" autocapitalize="characters" style="text-transform:uppercase">${sheetBtns("Применить")}`);
    setTimeout(() => $("pr-code").focus(), 100);
    $("is-cancel").onclick = invSheetClose;
    $("is-ok").onclick = async () => {
      let r; try { r = await api("/api/shop/promo", {action: "check", code: $("pr-code").value}); } catch (e) { return toast(e.message); }
      if (!r.ok) return toast(r.msg);
      cart.promo = r.promo; cart.discount_mode = r.promo.mode; cart.discount_value = r.promo.value;
      invSheetClose(); toast(`🏷 Промокод ${r.promo.code} применён`); sellDetails();
    };
  };
  $("sd-loy").onchange = e => { cart.loyalty_on = e.target.checked; sellDetails(); };
  $("sd-loy-v").onclick = () => cart.loyalty_on && valueSheet("⭐ Баллы лояльности", "loyalty_mode", "loyalty_value", true);
  $("sd-bonus").onclick = () => valueSheet("🎀 Бонус", "bonus_mode", "bonus_value", true,
    "Обычный бонус сразу становится баллами. Замороженный бонус вводится на экране оплаты при Uzum Nasiya, Variant, Iman, Anor Bank.");
  $("sd-exch").onchange = e => { cart.exchange = e.target.checked; };
  $("sd-note").onclick = () => { invSheet(`<h3>📝 Заметка</h3><textarea id="sv-note" rows="4" maxlength="300">${esc(cart.note)}</textarea>${sheetBtns("Готово")}`);
    $("is-cancel").onclick = invSheetClose; $("is-ok").onclick = () => { cart.note = $("sv-note").value.trim(); invSheetClose(); sellDetails(); }; };
  $("sd-later").onclick = postpone;
  $("sd-pay").onclick = () => {
    if (!cart.client) return clientSheet();
    if (!cart.seller_id) return $("sd-seller").click();  // сразу список продавцов (цифра + Enter)
    cart.step = "pay"; shopSell(); window.scrollTo(0, 0);
  };
}
function pickSheet(title, list, onPick) {
  invSheet(`<h3>${title}</h3>${list.map(([v, t], i) => `<button class="card row-btn" data-pk="${v}" style="padding:14px 16px !important">${i < 9 ? `<i class="hk">${i + 1}</i>` : ""}<span class="rt"><b style="font-size:15px">${esc(t)}</b></span><span class="ra">›</span></button>`).join("") || '<div class="empty">Пусто</div>'}
    <button class="btn btn-soft" style="width:100%" id="is-cancel">Отмена</button>`);
  $("is-cancel").onclick = invSheetClose;
  document.querySelectorAll("[data-pk]").forEach(b => b.onclick = () => { onPick(b.dataset.pk); invSheetClose(); sellDetails(); });
  hkSel = [...document.querySelectorAll("#inv-sheet [data-pk]")].findIndex(b => title.includes("Продавец") && +b.dataset.pk === +cart.seller_id);
  hkMark("#inv-sheet [data-pk]");  // уже выбранный продавец отмечен: Enter оставит его
}
function valueSheet(title, modeKey, valKey, allowPct, hint) {
  invSheet(`<h3>${title}</h3>${hint ? `<div class="hint" style="font-size:12.5px;margin:-6px 0 10px">${hint}</div>` : ""}
    <div class="seg" style="margin-bottom:10px"><button data-vm="sum" class="${cart[modeKey] !== "pct" ? "on" : ""}">Сумма</button>${allowPct ? `<button data-vm="pct" class="${cart[modeKey] === "pct" ? "on" : ""}">% от покупки</button>` : ""}</div>
    <input id="sv-v" inputmode="decimal" value="${snum(cart[valKey]) || ""}" placeholder="0">
    ${modeKey === "discount_mode" ? `<div class="quick" style="margin:0 0 10px">${[15, 30, 50, 75].map(v => `<button data-qd="${v}">${v}%</button>`).join("")}</div>` : ""}${sheetBtns("Готово")}`);
  let mode = cart[modeKey] === "pct" ? "pct" : "sum";
  document.querySelectorAll("[data-qd]").forEach(b => b.onclick = () => { mode = "pct"; $("sv-v").value = b.dataset.qd;
    document.querySelectorAll("[data-vm]").forEach(x => x.classList.toggle("on", x.dataset.vm === "pct")); });
  document.querySelectorAll("[data-vm]").forEach(b => b.onclick = () => { mode = b.dataset.vm; document.querySelectorAll("[data-vm]").forEach(x => x.classList.toggle("on", x === b)); });
  $("is-cancel").onclick = invSheetClose;
  $("is-ok").onclick = () => { const v = snum($("sv-v").value); if (mode === "pct" && v > 100) return toast("Не больше 100%");
    cart[modeKey] = mode; cart[valKey] = v; invSheetClose(); sellDetails(); };
}
/* Выбор клиента в продаже — отдельный экран, как в iPhone: поиск, «Добавить нового клиента», последние клиенты */
let csRecent = null;
function clientSheet() { cart.step = "client"; window.scrollTo(0, 0); sellClient(); }
function sellClient() {
  $("sh-title").textContent = "Клиент";
  const head = $("sh-head-btn"); head.style.visibility = "visible"; head.textContent = "‹"; head.onclick = () => { cart.step = "details"; shopSell(); };
  $("shop-body").innerHTML = `<div class="cs-search"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="10.5" cy="10.5" r="6.5"/><path d="M15.5 15.5L20 20"/></svg>
      <input id="cs-q" placeholder="Имя или номер клиента" autocomplete="off" inputmode="search"></div>
    <button class="cs-add" id="cs-add"><span>＋</span>Добавить нового клиента</button>
    <div class="cs-cap" id="cs-cap">Недавние клиенты</div>
    <div class="card cs-list" id="cs-res"><div class="empty">Загрузка...</div></div>`;
  const draw = (items, q) => {
    const digits = (q || "").replace(/\D/g, "");
    $("cs-cap").textContent = q ? (items.length ? "Найдено" : "") : "Недавние клиенты";
    $("cs-res").innerHTML = items.length ? items.map(x => `<button class="cs-row" data-cpick="${esc(x.phone)}">
        <span class="cl-ava">${esc((x.name || "?").trim().slice(0, 1).toUpperCase())}</span>
        <span class="cs-t"><b>${esc(x.name || "Без имени")}</b><span>${phFlag(x.phone)}${esc(x.phone)}</span></span>
        ${x.points ? `<span class="cs-p">${sm(x.points)}</span>` : ""}<span class="cs-chev">›</span></button>`).join("")
      : `<div class="empty">${q ? (digits.length >= 9 ? "Такого клиента ещё нет — нажмите «Добавить нового клиента»" : "Никого не нашли") : "Клиентов пока нет"}</div>`;
    document.querySelectorAll("[data-cpick]").forEach(b => b.onclick = () => pick(b.dataset.cpick));
    hkSel = 0; hkMark("[data-cpick]");
  };
  const pick = async phone => {
    let c; try { c = await api("/api/shop/client", {phone}); } catch (e) { return toast(e.message); }
    if (c.error) return toast(c.error);
    if (!c.found) return clientEdit(Object.assign(c, {id: null}), {sale: true});  // есть в боте / в магазине, в ERP ещё нет
    choose(c);
  };
  const choose = c => { cart.client = c; if (snum(cart.spend) > c.points) cart.spend = 0; cart.step = "details"; shopSell(); window.scrollTo(0, 0); };
  let t = null, seq = 0;
  const search = async () => {
    const q = $("cs-q").value.trim(), digits = q.replace(/\D/g, ""), my = ++seq;
    if (digits.length < 3 && q.replace(/[\d\s+()-]/g, "").length < 2) return draw(csRecent || [], "");
    let r; try { r = await api("/api/shop/client", {q}); } catch (e) { return toast(e.message); }
    if (my === seq && cart.step === "client") { draw(r.items || [], q); $("cs-q").dataset.q = q; }
  };
  $("cs-q").oninput = () => { clearTimeout(t); t = setTimeout(() => { t = null; search(); }, 250); };
  $("cs-q").onkeydown = async e => {  // Enter — выбрать клиента (первого или отмеченного стрелками), ↑ ↓ — выбор в списке
    const rows = () => [...document.querySelectorAll("[data-cpick]")];
    if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); const n = rows().length; if (!n) return;
      hkSel = (hkSel + (e.key === "ArrowDown" ? 1 : n - 1)) % n; hkMark("[data-cpick]"); return; }
    if (e.key !== "Enter") return;
    e.preventDefault();
    if (t || $("cs-q").dataset.q !== $("cs-q").value.trim()) { clearTimeout(t); t = null; await search(); }
    const r = rows()[hkSel] || rows()[0];
    if (r) return r.click();
    if ($("cs-q").value.replace(/\D/g, "").length >= 9) $("cs-add").click();  // такого клиента нет — сразу «Новый клиент»
  };
  $("cs-add").onclick = () => { const q = $("cs-q").value.trim(), d = q.replace(/\D/g, "");
    clientEdit({id: null, phone: d.length >= 9 ? d : "", name: d ? "" : q}, {sale: true}); };
  if (csRecent) draw(csRecent, "");
  api("/api/shop/client", {recent: 1}).then(r => { csRecent = r.items || []; if (cart.step === "client" && !$("cs-q").value.trim()) draw(csRecent, ""); }).catch(() => {});
  if (!IS_APP || !/iPhone|iPad/.test(navigator.userAgent)) setTimeout(() => $("cs-q") && $("cs-q").focus(), 150);
}
/* «🎁 Оплатить баллами» — плитка в способах оплаты: списать баллы клиента (до spend_limit_pct покупки), остаток — другой оплатой */
function spendSheet(done) {
  const c = cart.client, max = Math.min(c.points, Math.floor(cartToPay() * shopS.settings.spend_limit_pct / 100));
  invSheet(`<h3>🎁 Оплатить баллами</h3><div class="hint" style="font-size:13px;margin:-6px 0 10px">Доступно ${sm(c.points)} · максимум ${sm(max)} (${shopS.settings.spend_limit_pct}% покупки)</div>
    <input id="sv-v" inputmode="numeric" value="${snum(cart.spend) || max || ""}" placeholder="0"><div class="quick" style="margin:0 0 10px"><button id="sv-max">Максимум ${sm(max)}</button><button id="sv-0">Не списывать</button></div>${sheetBtns("Готово")}`);
  $("sv-max").onclick = () => { $("sv-v").value = max; }; $("sv-0").onclick = () => { $("sv-v").value = ""; };
  $("is-cancel").onclick = invSheetClose;
  $("is-ok").onclick = () => { const v = snum($("sv-v").value); if (v > max) return toast("Не больше " + sm(max)); cart.spend = v; invSheetClose(); done(); };
}
/* --- продажа: 3) оплата --- */
function sellPay() {
  $("sh-title").textContent = "Оплата";
  const head = $("sh-head-btn"); head.style.visibility = "visible"; head.textContent = "‹"; head.onclick = () => { cart.step = "details"; shopSell(); };
  const nsSingle = !cart.mixed && cart.single && (shopS.pay_types.find(t => t.id === cart.single) || {}).kind === "nasiya";
  if (snum(cart.spend) && (nsSingle || cartNasiya() || !shopS.me.perms.includes("points"))) cart.spend = 0;  // рассрочка / нет доступа — без баллов
  const types = shopS.pay_types.filter(t => t.active), need = Math.max(0, cartToPay() - snum(cart.spend));
  if (!cart.mixed) { cart.pays = cart.single ? {[cart.single]: need} : {}; }
  const paid = Object.values(cart.pays).reduce((a, v) => a + snum(v), 0), left = need - paid;
  $("shop-body").innerHTML = `<div class="card" style="text-align:center;padding:18px 14px">
      <div style="font-size:40px;font-weight:800">${sm(need)} <small class="hint" style="font-size:18px">UZS</small></div>
      ${snum(cart.spend) ? `<div class="hint" style="font-size:13px">ещё ${sm(cart.spend)} баллами</div>` : ""}</div>
    <div class="card row-btn" style="cursor:default"><span class="rt"><b>Смешанная оплата</b></span>
      <label class="sw"><input type="checkbox" id="sp-mixed" ${cart.mixed ? "checked" : ""}><span></span></label></div>
    ${cartNasiya() ? `<div class="hint" style="font-size:12.5px;margin:0 4px 8px">❄︎ Рассрочка: баллы (2%) не начисляются, оплата баллами недоступна — только замороженный бонус.</div>` : ""}
    <div class="pay-tiles">${cart.client && cart.client.points && shopS.me.perms.includes("points") && !cartNasiya() && !(RK.forced || RK.off) ? `<button class="card pay-tile ${snum(cart.spend) ? "on" : ""}" id="sp-pts"><span class="pi">🎁</span><b>Оплатить баллами</b>
      <div class="hint" style="font-size:11px">${snum(cart.spend) ? "−" + sm(cart.spend) + " из " + sm(cart.client.points) : "доступно " + sm(cart.client.points)}</div></button>` : ""}${types.map((t, i) => { const on = t.id in cart.pays; return `<button class="card pay-tile ${on ? "on" : ""}" data-tile="${t.id}">${i < 9 ? `<i class="hk hk-t">${i + 1}</i>` : ""}
      <span class="pi">${esc(t.icon)}</span><b>${esc(t.title)}</b>${t.kind === "nasiya" ? '<div class="hint" style="font-size:11px">❄︎ замороженный бонус</div>' : t.kind === "debt" ? '<div class="hint" style="font-size:11px">📝 в долг</div>' : ""}
      ${cart.mixed && on ? `<input data-tamt="${t.id}" inputmode="numeric" value="${cart.pays[t.id] || ""}" placeholder="сумма">` : ""}</button>`; }).join("")}</div>
    ${cartNasiya() ? `<div class="card row-btn" style="cursor:default;display:block"><div style="display:flex;align-items:center;gap:14px"><span class="ri">❄︎</span>
      <span class="rt"><b>Замороженный бонус</b><span>станет баллами через 7 месяцев (210 дней), клиенту придёт сообщение</span></span></div>
      <input id="sp-frz" inputmode="numeric" value="${snum(cart.frozen_bonus) || ""}" placeholder="сумма бонуса, 0 — без бонуса" style="margin:10px 0 0">
      <div class="f-lbl" style="margin-top:10px">📄 Номер договора</div>
      <input id="sp-contract" value="${esc(cart.contract || "")}" placeholder="необязательно" autocomplete="off" maxlength="40" style="margin:0">
      <div class="f-lbl" style="margin-top:10px">🔁 Обменов по договору</div>${exnChips("sp-exn", cart.exch_n || 0)}
      <div style="display:flex;align-items:center;gap:10px;margin-top:12px"><span class="rt" style="flex:1"><b>✅ Бонус уже выдан клиенту</b><span>замороженный бонус не перейдёт в баллы</span></span>
      <label class="sw"><input type="checkbox" id="sp-bgot" ${cart.bonus_got ? "checked" : ""}><span></span></label></div></div>` : ""}
    ${cartKind("debt") ? `<div class="card row-btn" style="cursor:default;display:block"><div style="display:flex;align-items:center;gap:14px"><span class="ri">📅</span>
      <span class="rt"><b>Когда клиент оплатит долг</b><span>клиенту придут напоминания: за 3 дня, за 1 день, в день оплаты и через 5 дней просрочки</span></span></div>
      <input id="sp-due" type="date" min="${new Date(Date.now() + 5 * 3600e3).toISOString().slice(0, 10)}" value="${esc(cart.debt_due || "")}" style="margin:10px 0 0"></div>` : ""}
    ${shopS.me.perms.includes("backdate") ? `<div class="card row-btn" style="cursor:default;display:block"><div style="display:flex;align-items:center;gap:14px"><span class="ri">🗓</span>
      <span class="rt"><b>Дата продажи</b><span>${cart.sale_date && cart.sale_date !== todayISO() ? "⚠️ задним числом — продажа встанет в этот день" : "сегодня — или выберите прошлый день"}</span></span></div>
      <div class="two" style="margin-top:10px"><input id="sp-date" type="date" max="${todayISO()}" value="${esc(cart.sale_date || todayISO())}" style="margin:0">
      <input id="sp-time" type="time" value="${esc(cart.sale_time || "")}" style="margin:0" ${cart.sale_date && cart.sale_date !== todayISO() ? "" : "disabled"}></div></div>` : ""}
    <div class="to-pay" style="color:${Math.abs(left) < 0.5 && need ? "var(--green)" : "var(--red)"}">${Math.abs(left) < 0.5 ? (need ? "✅ Всё оплачено" : "Оплата баллами") : left > 0 ? "К оплате: " + sm(left) + " UZS" : "Лишние: " + sm(-left) + " UZS"}</div>
    <div class="bottom-bar dk-stick"><button class="btn btn-soft" id="sp-later">Отложить</button><button class="btn btn-main" id="sp-pay" ${Math.abs(left) < 0.5 ? "" : "disabled"}>Оплатить<i class="hk hk-k">Enter</i></button></div>`;
  $("sp-mixed").onchange = e => { cart.mixed = e.target.checked; if (cart.mixed && cart.single) cart.pays = {[cart.single]: need}; if (!cart.mixed) cart.pays = {}; sellPay(); };
  document.querySelectorAll("[data-tile]").forEach(b => b.onclick = e => {
    if (e.target.tagName === "INPUT") return;
    const id = +b.dataset.tile;
    if (!cart.mixed) { cart.single = cart.single === id ? null : id; }
    else if (id in cart.pays) delete cart.pays[id];
    else { const rest = need - Object.values(cart.pays).reduce((a, v) => a + snum(v), 0); cart.pays[id] = rest > 0 ? rest : ""; }
    sellPay();
  });
  document.querySelectorAll("[data-tamt]").forEach(i => { i.onclick = e => e.stopPropagation(); i.onchange = () => { cart.pays[+i.dataset.tamt] = snum(i.value); sellPay(); }; });
  if ($("sp-pts")) $("sp-pts").onclick = () => spendSheet(sellPay);
  if ($("sp-frz")) $("sp-frz").oninput = e => { cart.frozen_bonus = snum(e.target.value); };
  if ($("sp-contract")) $("sp-contract").oninput = e => { cart.contract = e.target.value; };
  exnBind("sp-exn", n => { cart.exch_n = n; });
  if ($("sp-bgot")) $("sp-bgot").onchange = e => { cart.bonus_got = e.target.checked; };
  if ($("sp-due")) $("sp-due").onchange = e => { cart.debt_due = e.target.value; };
  if ($("sp-date")) $("sp-date").onchange = e => { const v = e.target.value; if (v && v > todayISO()) { toast("Дата не может быть в будущем"); }
    cart.sale_date = v && v < todayISO() ? v : ""; if (!cart.sale_date) cart.sale_time = ""; sellPay(); };
  if ($("sp-time")) $("sp-time").onchange = e => { cart.sale_time = e.target.value; };
  $("sp-later").onclick = postpone;
  $("sp-pay").onclick = async () => { const b = $("sp-pay"); if (b.disabled) return;
    if (cartKind("debt") && !cart.debt_due) { toast("📅 Выберите дату, когда клиент оплатит долг"); if ($("sp-due")) $("sp-due").focus(); return; }
    if (cart.sale_date && !await new Promise(res => tg.showConfirm(`🗓 Пробить продажу задним числом — ${cart.sale_date.split("-").reverse().join(".")}${cart.sale_time ? " " + cart.sale_time : ""}?`, res))) return;
    const dbt = cart.client && cart.client.debt;
    if (dbt && dbt.overdue_days && !await new Promise(res => tg.showConfirm(`⚠️ У клиента просроченный долг ${sm(dbt.left)} UZS (просрочен на ${dbt.overdue_days} дн.). Всё равно провести продажу?`, res))) return;
    b.disabled = true; b.textContent = "Провожу…";
    await submitSale(); if ($("sp-pay")) { $("sp-pay").disabled = false; $("sp-pay").innerHTML = 'Оплатить<i class="hk hk-k">Enter</i>'; } };
}
const cartKind = kind => Object.entries(cart.pays || {}).some(([k, v]) => v !== undefined && ((shopS.pay_types.find(t => t.id === +k) || {}).kind === kind));
const cartNasiya = () => Object.entries(cart.pays || {}).some(([k, v]) => (v !== undefined) && ((shopS.pay_types.find(t => t.id === +k) || {}).kind === "nasiya"));
function cartBody() {
  return {phone: cart.client ? cart.client.phone : "", name: cart.client ? cart.client.name || "" : "", birth: cart.client ? cart.client.birth || "" : "", amount: cartTotal(),
    discount_mode: cart.discount_mode, discount_value: snum(cart.discount_value), seller_id: +cart.seller_id || null,
    point_id: +cart.point_id || shopPoint || null, points_spent: snum(cart.spend),
    payments: Object.entries(cart.pays).filter(([, v]) => snum(v)).map(([k, v]) => ({type_id: +k, amount: snum(v)})),
    loyalty_on: cart.loyalty_on && !cartNasiya(), loyalty_mode: cart.loyalty_mode, loyalty_value: snum(cart.loyalty_value),
    bonus_mode: cart.bonus_mode, bonus_value: snum(cart.bonus_value), frozen_bonus: cartNasiya() ? snum(cart.frozen_bonus) : 0, contract: cartNasiya() ? cart.contract || "" : "", exch_n: cartNasiya() ? cart.exch_n || 0 : 0, bonus_got: cartNasiya() && !!cart.bonus_got, debt_due: cartKind("debt") ? cart.debt_due || "" : "", date: cart.sale_date || "", time: cart.sale_date ? cart.sale_time || "" : "", exchange: cart.exchange, note: cart.note, draft_id: cart.draft_id,
    promo: cart.promo ? cart.promo.code : "",
    items: (cart.items || []).map(x => ({id: x.id, name: x.name, sku: x.sku, barcode: x.barcode, price: x.price, qty: x.qty}))};
}
let saleBusy = false;
async function submitSale() {
  if (saleBusy) return; saleBusy = true;  // двойное нажатие не создаст две продажи
  const info = {amount: cartToPay(), client: cart.client ? (cart.client.name || cart.client.phone) : ""};
  try { const r = await api("/api/shop/sale", cartBody());
    if (r.ok) { try { tg.HapticFeedback.notificationOccurred("success"); } catch (e) {} cart = newCart(); loadShop(); saleDone(Object.assign(r, info)); }
    else toast(r.msg);
  } catch (e) { toast(e.message); } finally { saleBusy = false; }
}
/* Продажа проведена — экран «Готово» как в Apple Store: галочка рисуется, чек скачать / поделиться, «Продолжить» */
function saleDone(r) {
  if (r.offline) {  // R-Kassa офлайн: продажа на устройстве — печать чека с устройства
    invSheet(`<div class="ok-wrap"><div class="ok-halo"></div><svg class="ok-anim" viewBox="0 0 120 120"><circle class="okc" cx="60" cy="60" r="52" fill="#f59e0b"/>
        <path class="okp" d="M38 62l15 15 30-32" fill="none" stroke="#fff" stroke-width="8" stroke-linecap="round" stroke-linejoin="round"/></svg></div>
      <div class="ok-title">Продажа сохранена<br>на устройстве (офлайн)</div>
      <div class="ok-sum">${sm(r.amount)} <small>UZS</small></div>${r.client ? `<div class="ok-cl">${esc(r.client)}</div>` : ""}
      <div class="hint" style="text-align:center;font-size:13px;margin:-4px 0 12px">Отправится на сервер сама, когда появится интернет. Номер чека присвоится тогда же.</div>
      <div class="ok-tiles" style="grid-template-columns:1fr"><button class="ok-tile" id="dn-print">${_sv('<path d="M7 9V4h10v5M7 17H5a1 1 0 0 1-1-1v-5a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v5a1 1 0 0 1-1 1h-2M7 14h10v6H7z"/>')}<span>Печать чека</span></button></div>
      <button class="btn btn-main" style="width:100%;padding:17px;font-size:17px" id="dn-ok">Продолжить</button>`);
    $("dn-ok").onclick = () => { invSheetClose(); cart.step = "amount"; if (shopTab === "sell") shopSell(); };
    $("dn-print").onclick = async () => { const it = (await rkQ.get()).find(x => x.lid === r.lid); if (it) rkPrint(it); };
    return;
  }
  const open = u => { try { if (window.RadiApp && window.RadiApp.openExternal) return window.RadiApp.openExternal(u); } catch (e) {}
    try { if (tg.openLink) return tg.openLink(u); } catch (e) {} window.open(u, "_blank"); };
  invSheet(`<div class="ok-wrap"><div class="ok-halo"></div>
      <svg class="ok-anim" viewBox="0 0 120 120"><defs><linearGradient id="okg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#b79bff"/><stop offset="1" stop-color="#6d28d9"/></linearGradient></defs>
        <circle class="okc" cx="60" cy="60" r="52" fill="url(#okg)"/><circle class="okr" cx="60" cy="60" r="56" fill="none" stroke="#c4b5fd" stroke-width="3"/>
        <path class="okp" d="M38 62l15 15 30-32" fill="none" stroke="#fff" stroke-width="8" stroke-linecap="round" stroke-linejoin="round"/></svg></div>
    <div class="ok-title">Продажа №${r.id}<br>проведена успешно!</div>
    <div class="ok-sum">${sm(r.amount)} <small>UZS</small></div>${r.client ? `<div class="ok-cl">${esc(r.client)}</div>` : ""}
    <div class="ok-tiles"><button class="ok-tile" id="dn-open">${_sv('<path d="M12 4v11m-5-5l5 5 5-5M5 20h14"/>')}<span>Скачать чек</span></button>
      <button class="ok-tile" id="dn-share">${_sv('<path d="M12 15V4m-4.5 4.5L12 4l4.5 4.5M6 11v8a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1v-8"/>')}<span>Поделиться чеком</span></button></div>
    <button class="btn btn-main" style="width:100%;padding:17px;font-size:17px" id="dn-ok">Продолжить</button>`);
  $("dn-ok").onclick = () => { invSheetClose(); cart.step = "amount"; if (shopTab === "sell") shopSell(); };
  $("dn-open").onclick = () => r.receipt && open(r.receipt);
  $("dn-share").onclick = () => r.receipt && open("https://t.me/share/url?url=" + encodeURIComponent(r.receipt) + "&text=" + encodeURIComponent("🧾 Ваш чек RADI & CO. · Chekingiz"));
}
async function postpone() {
  if (!cartTotal()) return toast("Введите сумму");
  try { const r = await api("/api/shop/draft", {id: cart.draft_id, data: Object.assign(cartBody(), {_cart: cart})}); toast(r.msg);
    if (r.ok) { cart = newCart(); loadShop(); } } catch (e) { toast(e.message); }
}
/* --- транзакции --- */
const txType = x => x.status === "return" ? "Возврат" : x.status === "exchange" ? "Обмен" : x.status === "repay" ? "💳 Погашение долга" : "Продажа";
const txNet = x => x.status === "return" ? -(x.amount - (x.discount || 0)) : x.status === "exchange" ? 0 : x.net !== undefined ? x.net : x.amount - (x.discount || 0);
const txDot = x => `<span class="dot-c" style="background:${POINT_COLORS[(shopS.points.findIndex(p => p.id === x.point_id) + POINT_COLORS.length) % POINT_COLORS.length]}"></span>`;
function txDetail(x) { return `<div class="tot">${(x.items || []).map(it => `🛍 ${esc(it.name)}${it.sku ? " · " + esc(it.sku) : ""}: <b>${sm(it.price)}${it.qty > 1 ? " × " + it.qty : ""}</b>`).join("<br>")}${(x.items || []).length ? "<br>" : ""}${x.pays.map(p => `${p.icon} ${esc(p.title)}: <b>${sm(p.amount)}</b>`).join("<br>")}
        ${x.points_spent ? `<br>🎁 Баллами: <b>${sm(x.points_spent)}</b>` : ""}${x.discount ? `<br>％ Скидка: <b>${sm(x.discount)}</b> (сумма ${sm(x.amount)})` : ""}
        <br>🧑‍💼 Продавец: <b>${esc(x.seller)}</b> · касса: ${esc(x.cashier)}
        ${x.bonus_amount ? `<br>${x.bonus_frozen ? "🧊" : "🎀"} Бонус: <b>${sm(x.bonus_amount)}</b>` : ""}${x.contract ? `<br>📄 Договор: <b>${esc(x.contract)}</b>` : ""}${x.exchange ? "<br>🔁 Обмен разрешён" : ""}${x.debt_amount ? `<br>📝 В долг: <b>${sm(x.debt_amount)}</b>` : ""}
        ${x.note ? `<br>📝 ${esc(x.note)}` : ""}
        ${shopS.source !== "billz" && x.status === "ok" ? `<div class="sv-acts">${shopS.me.edit_sale ? `<button class="btn btn-soft btn-sm" data-txact="edit:${x.id}">✏️ Редактировать</button>` : ""}<button class="btn btn-soft btn-sm" data-txact="print:${x.id}">🖨 Печать чека</button><button class="btn btn-soft btn-sm" data-txact="open:${x.id}">↓ Скачать чек</button><button class="btn btn-soft btn-sm" data-txact="share:${x.id}">↗ Поделиться чеком</button>${shopS.me.perms.includes("delete") ? `<button class="btn btn-soft btn-sm cc-red" data-txdel="${x.id}" data-am="${x.amount - (x.discount || 0)}">Удалить продажу</button>` : ""}</div>` : ""}</div>`; }
/* «Все продажи» на компьютере — одна таблица как в BILLZ (нажатие на строку — подробности) */
function txTable(list) {
  return `<div class="card tbl-w"><table class="tbl"><thead><tr><th>№</th><th>Дата</th><th>Время</th><th>Тип</th><th>Филиал</th><th>Клиент</th><th>Продавец</th><th>Оплата</th><th class="num">Сумма</th><th></th></tr></thead><tbody>
    ${list.map(x => `<tr data-tx="${esc(String(x.id))}"><td class="nw"><b>${x.status === "repay" ? "№" + esc(String(x.sale_id)) : "#" + esc(String(x.id))}</b></td><td class="nw">${esc(x.date)}</td><td class="nw">${esc(x.time)}</td>
      <td class="nw${x.status === "return" ? " red" : x.status === "repay" ? " grn" : ""}">${txType(x)}</td><td class="nw">${txDot(x)}${esc(x.point || "—")}</td>
      <td>${esc(x.client_name || x.client_phone || "—")}${x.client_name && x.client_phone ? `<span class="sub">${esc(x.client_phone)}</span>` : ""}</td>
      <td>${esc(x.seller || "—")}</td><td>${(x.pays || []).map(p => esc(p.title)).join(", ") || "—"}</td>
      <td class="num${x.status === "return" ? " red" : ""}"><b>${sm(x.amount - (x.discount || 0))}</b></td>
      <td class="nw">${x.billz_order ? `<span class="tag" title="Перенесено из BILLZ">BILLZ</span>` : ""}${x.bonus_frozen && x.bonus_amount ? `<span class="tag">🧊 ${sm(x.bonus_amount)}</span>` : ""}</td></tr>
      ${String(shopOpenTx) === String(x.id) ? `<tr class="tbl-x"><td colspan="10">${txDetail(x)}</td></tr>` : ""}`).join("")}</tbody></table></div>`;
}
/* карточка продажи как в BILLZ: «N ед.», номер, дата | время, сумма, филиал, клиент (нажимается), кэшбек */
const txDrawerOk = x => shopS.source !== "billz" && x.status !== "repay";
function txCard(x) {
  const net = x.amount - (x.discount || 0), units = x.units || (x.items || []).reduce((a, i) => a + (+i.qty || 0), 0) || 1;
  const cls = x.status === "return" ? "red" : x.status === "repay" ? "grn" : "";
  const title = x.status === "repay" ? "💳 Погашение долга · продажа №" + esc(String(x.sale_id)) : txType(x) + " #" + esc(String(x.id));
  const tm = x.created_at && x.created_at.length >= 19 ? x.created_at.slice(11, 19) : x.time;
  const cb = x.status === "repay" ? "" : x.loyalty_amount ? `<span class="txc-bn">+ ${sm(x.loyalty_amount)} UZS</span>`
    : x.bonus_amount ? `<span class="txc-bn">${x.bonus_frozen ? "❄︎ " : ""}+ ${sm(x.bonus_amount)} UZS</span>` : `<span class="txc-bn off">Без кэшбека</span>`;
  const nm = esc(x.client_name || x.client_phone || "");
  const cl = !nm ? "<span></span>" : shopS.source !== "billz" && x.client_id ? `<button class="txc-cl" data-txcl="${x.client_id}">👤 ${nm}</button>` : `<span class="txc-cl">👤 ${nm}</span>`;
  const open = String(shopOpenTx) === String(x.id);
  return `<div class="txc${open ? " on" : ""}" data-tx="${esc(String(x.id))}"><div class="txc-u">${units} ед.</div><div class="txc-m">
    <div class="txc-row"><div style="min-width:0"><div class="txc-t">${title}</div><div class="txc-d">${esc(x.date)} | ${esc(tm)}</div></div>
      <div class="txc-r"><div class="txc-a ${cls}">${x.status === "return" ? "−" : ""}${sm(net)} UZS</div><div class="txc-p">${txDot(x)}${esc(x.point || "—")}</div></div></div>
    <div class="txc-row">${cl}${x.billz_order ? `<span class="txc-bn off" title="Перенесено из BILLZ">BILLZ</span>` : ""}${cb}</div>
    ${open && !txDrawerOk(x) ? txDetail(x) : ""}</div></div>`;
}
/* итоги справа (компьютер), как в BILLZ */
let txF = {pay: "", min: "", max: "", seller: "", cashier: ""}, txFOpen = false;
const txFN = () => ["pay", "seller", "cashier"].filter(k => txF[k]).length + (txF.min !== "" || txF.max !== "" ? 1 : 0);
const txFOn = () => txFN() > 0;
function txFiltered(list) {
  return list.filter(x => { const net = x.amount - (x.discount || 0);
    if (txF.pay && !(x.pays || []).some(p => (p.title || "") === txF.pay)) return false;
    if (txF.min !== "" && net < +txF.min) return false;
    if (txF.max !== "" && net > +txF.max) return false;
    if (txF.seller && (x.seller || "") !== txF.seller) return false;
    if (txF.cashier && (x.cashier || "") !== txF.cashier) return false;
    return true; });
}
/* «Все продажи», как в BILLZ: поиск · дата · «Фильтры» (магазин, тип оплаты, сумма чека, продавец, кассир) */
function txBar() {
  const d = shopDay || {from: todayISO(), to: todayISO()}, t = todayISO();
  const txt = d.from === t && d.to === t ? "Сегодня " + dmy(t) : d.from === d.to ? dmy(d.from) : `${dmy(d.from)} — ${dmy(d.to)}`;
  const uniq = f => [...new Set(shopS.sales.flatMap(f).filter(v => v && v !== "—"))].sort((a, b) => a.localeCompare(b));
  const opt = (id, lbl, vals, cur) => `<div><div class="f-lbl">${lbl}</div><select id="${id}"><option value="">Все</option>${vals.map(v => `<option value="${esc(v)}" ${v === cur ? "selected" : ""}>${esc(v)}</option>`).join("")}</select></div>`;
  const pts = shopS.points.filter(p => p.active), n = txFN() + (shopPoint ? 1 : 0);
  return `<div class="card tx-bar"><input id="tx-q" placeholder="🔍 ID транзакции, клиент, продавец" value="${esc(shopQ)}">
      ${isDesk() ? `<button class="btn btn-soft" id="tx-date">📅 ${txt}</button>` : ""}
      <button class="btn btn-soft ${n || txFOpen ? "on" : ""}" id="tx-fb">⚙ Фильтры${n ? " · " + n : ""}</button></div>
    ${txFOpen ? `<div class="card tx-flt"><div class="tx-fg">
      <div><div class="f-lbl">Магазин</div><select id="tf-pt"><option value="">Все</option>${pts.map(p => `<option value="${p.id}" ${+shopPoint === p.id ? "selected" : ""}>${esc(p.title)}</option>`).join("")}</select></div>
      ${opt("tf-pay", "Тип оплаты", uniq(x => (x.pays || []).map(p => p.title || "")), txF.pay)}
      <div><div class="f-lbl">Сумма чека</div><div class="two"><input id="tf-min" inputmode="numeric" placeholder="от" value="${txF.min !== "" ? sm(txF.min) : ""}"><input id="tf-max" inputmode="numeric" placeholder="до" value="${txF.max !== "" ? sm(txF.max) : ""}"></div></div>
      <div></div>
      ${opt("tf-sel", "Продавец", uniq(x => [x.seller || ""]), txF.seller)}
      ${opt("tf-cas", "Кассир", uniq(x => [x.cashier || ""]), txF.cashier)}</div>
      <div class="two" style="margin-top:12px"><button class="btn btn-soft" id="tf-reset">Сбросить</button><button class="btn btn-main" id="tf-ok">Применить</button></div></div>` : ""}`;
}
function bindTxBar(list) {
  if ($("tx-date")) $("tx-date").onclick = () => rangePicker(shopDay || {from: todayISO(), to: todayISO()}, v => { shopDay = v; loadShop(); });
  $("tx-fb").onclick = () => { txFOpen = !txFOpen; shopList(); };
  if ($("tx-print")) $("tx-print").onclick = () => txPrint(list);
  if (!$("tf-ok")) return;
  const n = v => { const x = String(v || "").replace(/[^\d]/g, ""); return x === "" ? "" : +x; };
  $("tf-ok").onclick = () => {
    txF = {pay: $("tf-pay").value, seller: $("tf-sel").value, cashier: $("tf-cas").value, min: n($("tf-min").value), max: n($("tf-max").value)};
    if (txF.min !== "" && txF.max !== "" && txF.min > txF.max) return toast("Сумма «от» больше, чем «до»");
    txFOpen = false;
    if (String($("tf-pt").value) !== String(shopPoint || "")) { setPoint($("tf-pt").value); loadShop(); } else shopList();
  };
  $("tf-reset").onclick = () => { txF = {pay: "", min: "", max: "", seller: "", cashier: ""}; txFOpen = false;
    if (shopPoint) { setPoint(""); loadShop(); } else shopList(); };
}
/* «Распечатать отчёт»: период, итоги и все транзакции (с учётом фильтров) */
function txPrint(list) {
  const d = shopDay || {from: todayISO(), to: todayISO()}, per = d.from === d.to ? dmy(d.from) : dmy(d.from) + " — " + dmy(d.to);
  const co = ((shopS.companies || []).find(x => x.id === shopS.company) || {}).title || "";
  const ok = list.filter(x => x.status === "ok"), ret = list.filter(x => x.status === "return"), pays = {};
  list.forEach(x => { if (x.status === "exchange") return; (x.pays || []).forEach(p => { const k = p.title || "—"; pays[k] = (pays[k] || 0) + (x.status === "return" ? -1 : 1) * (+p.amount || 0); }); });
  const e = v => String(v == null ? "" : v).replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
  const tp = x => x.status === "return" ? "Возврат" : x.status === "repay" ? "Погашение долга" : x.status === "exchange" ? "Обмен" : "Продажа";
  const html = `<!doctype html><html><head><meta charset="utf-8"><title>Отчёт ${e(per)}</title><style>body{font:12px Arial,sans-serif;margin:18px;color:#000}
    h2{margin:0 0 4px}table{width:100%;border-collapse:collapse;margin-top:12px}td,th{border:1px solid #999;padding:4px 6px;text-align:left}th{background:#eee}
    .r{text-align:right;white-space:nowrap}.g{display:flex;gap:28px;flex-wrap:wrap;margin-top:10px}.g div b{display:block;font-size:14px}</style></head><body>
    <h2>Отчёт по продажам · ${e(co)}</h2><div>Период: <b>${e(per)}</b>${shopPoint ? " · " + e((shopS.points.find(p => p.id === +shopPoint) || {}).title || "") : ""}${txFOn() ? " · с фильтрами" : ""} · напечатано ${e(new Date().toLocaleString("ru-RU"))}</div>
    <div class="g"><div>Транзакции<b>${list.length} шт</b></div><div>Продажи<b>${ok.length} шт</b></div><div>Возвраты<b>${ret.length} шт · ${sm(ret.reduce((a, x) => a + x.amount - (x.discount || 0), 0))}</b></div>
      <div>Сумма транзакций<b>${sm(list.reduce((a, x) => a + txNet(x), 0))} UZS</b></div>${Object.entries(pays).map(([k, v]) => `<div>${e(k)}<b>${sm(v)} UZS</b></div>`).join("")}</div>
    <table><tr><th>№</th><th>Дата</th><th>Тип</th><th>Магазин</th><th>Клиент</th><th>Продавец</th><th>Оплата</th><th class="r">Сумма</th></tr>
    ${list.map(x => `<tr><td>${e(x.status === "repay" ? "№" + x.sale_id : x.id)}</td><td class="r">${e(x.date)} ${e((x.created_at || "").slice(11, 16) || x.time)}</td><td>${tp(x)}</td><td>${e(x.point || "")}</td>
      <td>${e(x.client_name || x.client_phone || "")}</td><td>${e(x.seller || "")}</td><td>${(x.pays || []).map(p => e(p.title) + " " + sm(p.amount)).join(", ")}</td>
      <td class="r">${x.status === "return" ? "−" : ""}${sm(x.amount - (x.discount || 0))}</td></tr>`).join("")}</table></body></html>`;
  let f = $("tx-pf"); if (f) f.remove();
  f = document.createElement("iframe"); f.id = "tx-pf"; f.style.cssText = "position:fixed;width:0;height:0;border:0;right:0;bottom:0";
  document.body.appendChild(f); f.contentDocument.open(); f.contentDocument.write(html); f.contentDocument.close();
  setTimeout(() => { try { f.contentWindow.focus(); f.contentWindow.print(); } catch (er) { toast("Не удалось открыть печать"); } }, 300);
}
function txSummary(list) {
  const cnt = s => list.filter(x => x.status === s).length, pays = {};
  const sumOf = s => list.filter(x => x.status === s).reduce((a, x) => a + x.amount - (x.discount || 0), 0);
  const units = list.filter(x => x.status === "ok").reduce((a, x) => a + (x.units || (x.items || []).reduce((b, i) => b + (+i.qty || 0), 0) || 1), 0);
  list.forEach(x => { if (x.status === "exchange") return; (x.pays || []).forEach(p => { const k = ((p.icon || "") + " " + (p.title || "")).trim() || "—";
    pays[k] = (pays[k] || 0) + (x.status === "return" ? -1 : 1) * (+p.amount || 0); }); });
  const earn = list.reduce((a, x) => a + (x.status === "ok" ? (+x.loyalty_amount || 0) : 0), 0), spent = list.reduce((a, x) => a + (+x.points_spent || 0), 0);
  const frz = list.reduce((a, x) => a + (x.status === "ok" && x.bonus_frozen ? (+x.bonus_amount || 0) : 0), 0);
  return `<div class="tx-sum"><button class="btn btn-main" style="width:100%;margin-bottom:12px" id="tx-print">🖨 Распечатать отчёт →</button><div class="card"><div class="ts-h">Транзакции</div><div class="ts-v">${list.length} шт</div>
      <div class="ts-g"><div>Продажи<b>${cnt("ok")} шт</b></div><div>Товары<b>${sm(units)} шт</b></div><div>Возвраты<b>${cnt("return")} шт</b></div><div>Сумма возвратов<b>${sm(sumOf("return"))} UZS</b></div>
        <div>Обмены<b>${cnt("exchange")} шт</b></div><div>Сумма обменов<b>${sm(sumOf("exchange"))} UZS</b></div><div>Погашения долга<b>${cnt("repay")} шт</b></div><div>Сумма погашений<b>${sm(sumOf("repay"))} UZS</b></div></div></div>
    <div class="card"><div class="ts-h">Сумма транзакций</div><div class="ts-v">${sm(list.reduce((a, x) => a + txNet(x), 0))} UZS</div>
      ${Object.keys(pays).length ? `<div class="ts-g">${Object.entries(pays).map(([k, v]) => `<div>${esc(k)}<b>${sm(v)} UZS</b></div>`).join("")}</div>` : ""}</div>
    <div class="card"><div class="ts-h">Баллы клиентов</div><div class="ts-v">${earn - spent < 0 ? "−" : "+"}${sm(Math.abs(earn - spent))} UZS</div>
      <div class="ts-g"><div>Начислено<b>${sm(earn)} UZS</b></div><div>Потрачено<b>${sm(spent)} UZS</b></div>${frz ? `<div>❄︎ Заморожено<b>${sm(frz)} UZS</b></div>` : ""}</div></div></div>`;
}
function shopList() {
  $("sh-title").textContent = "Транзакции";
  const head = $("sh-head-btn"); head.style.visibility = "visible"; head.textContent = shopS.summary.count; head.onclick = null;
  const groups = {}, LIST = txFiltered(shopS.sales);
  head.textContent = LIST.length;
  LIST.forEach(x => { (groups[x.date] = groups[x.date] || []).push(x); });
  $("shop-body").innerHTML = sourceSwitch("ts") + txBar()
    + pointChips("tp") + (Object.keys(groups).length ? (isDesk() ? `<div class="tx-wrap"><div>` : "")
      + Object.entries(groups).map(([d, list]) => `<div class="tx-date"><span>${d}</span><span class="hint" style="font-size:13px">${list.length} · ${sm(list.reduce((a, x) => a + txNet(x), 0))} UZS</span></div>
        ${list.map(txCard).join("")}`).join("") + (isDesk() ? `</div>${txSummary(LIST)}</div>` : "")
    : `<div class="card empty">${txFOn() && shopS.sales.length ? "По фильтрам ничего не найдено — нажмите «Сбросить»" : shopS.source === "billz" ? "В копии BILLZ за этот период продаж нет — нажмите «🔄 Обновить» в сверке на Главной" : "Продаж за этот период нет"}</div>`) + (isDesk() ? "" : dateBar());
  bindPointChips("tp"); if ($("sd-range")) bindDateBar(); bindSourceSwitch("ts"); bindTxBar(LIST);
  let t = null; $("tx-q").oninput = e => { clearTimeout(t); t = setTimeout(() => { shopQ = e.target.value; loadShop().then(() => { const q = $("tx-q"); if (q) { q.focus(); q.setSelectionRange(q.value.length, q.value.length); } }); }, 350); };
  document.querySelectorAll("[data-tx]").forEach(r => r.onclick = e => {
    if (e.target.closest(".tot")) return;
    const x = shopS.sales.find(s => String(s.id) === r.dataset.tx);
    if (x && txDrawerOk(x)) { shopOpenTx = x.id; document.querySelectorAll(".txc.on").forEach(c => c.classList.remove("on")); r.classList.add("on"); return saleDrawer(x); }
    shopOpenTx = String(shopOpenTx) === r.dataset.tx ? null : r.dataset.tx; shopList(); });
  document.querySelectorAll("[data-txcl]").forEach(b => b.onclick = e => { e.stopPropagation(); txOpenClient(+b.dataset.txcl); });
  document.querySelectorAll("[data-txdel]").forEach(b => b.onclick = e => { e.stopPropagation(); saleDelete(+b.dataset.txdel, +b.dataset.am, () => { shopOpenTx = null; if (shopTab === "list") shopList(); }); });
  bindSaleActs();
}
/* --- продажа: страница (телефон), меню «⋯», чек, редактирование (как в BILLZ) --- */
function bindSaleActs() {
  document.querySelectorAll("[data-txact]").forEach(b => b.onclick = e => { e.stopPropagation();
    const [a, id] = b.dataset.txact.split(":"), x = shopS.sales.find(s => String(s.id) === id); if (x) saleAct(a, x); });
}
async function saleReceipt(x) {
  if (x._rc) return x._rc;
  const r = await api("/api/shop/sale_edit", {action: "receipt", id: x.id});
  if (!r.ok) throw new Error(r.msg || "Чек не найден");
  return (x._rc = r.url);
}
async function saleAct(a, x) {
  if (a === "edit") return saleEdit(x);
  if (a === "del") return saleDelete(x.id, x.amount - (x.discount || 0), () => { shopOpenTx = null; if (shopTab === "list") shopList(); });
  let url; try { url = await saleReceipt(x); } catch (e) { return toast(e.message); }
  if (a === "print") open(url + "?print=1");
  else if (a === "open") open(url);
  else if (a === "share") {
    const text = "🧾 Ваш чек RADI & CO. · Chekingiz";
    if (navigator.share && !IS_APP) navigator.share({title: "Чек №" + x.id, text, url}).catch(() => {});
    else open("https://t.me/share/url?url=" + encodeURIComponent(url) + "&text=" + encodeURIComponent(text));
  }
}
function saleMenu(x) {
  const it = (a, ic, t, red) => `<button class="sv-mi" style="${red ? "color:var(--red)" : ""}" data-sm="${a}"><span>${ic}</span>${t}</button>`;
  invSheet(`<h3 style="text-align:center">Выберите действие</h3>
    ${x.status === "ok" && shopS.me.edit_sale ? it("edit", "✏️", "Редактировать") : ""}${it("print", "🖨", "Печать чека")}${it("open", "↓", "Скачать чек")}${it("share", "↗", "Поделиться чеком")}
    ${x.status === "ok" && shopS.me.perms.includes("delete") ? it("del", "🗑", "Удалить транзакцию", 1) : ""}
    <button class="btn btn-soft" style="width:100%;margin-top:10px" id="sm-x">Отменить</button>`);
  $("sm-x").onclick = invSheetClose;
  document.querySelectorAll("[data-sm]").forEach(b => b.onclick = () => { invSheetClose(); saleAct(b.dataset.sm, x); });
}
/* открыть карточку клиента из транзакций */
function txOpenClient(id) { closeSaleDrawer(true); shopOpenTx = null; shopTab = "menu"; shopSub = null; openClient(id); }
/* панель продажи — плавно выезжает справа (на телефоне — на весь экран), как в BILLZ */
function closeSaleDrawer(now) {
  const ov = $("sd-ov"), p = $("sd-pan"); if (!p) return;
  document.querySelectorAll(".txc.on").forEach(c => c.classList.remove("on")); shopOpenTx = null;
  if (now) { if (ov) ov.remove(); p.remove(); return; }
  if (ov) ov.classList.remove("on"); p.classList.remove("on"); setTimeout(() => { if (ov) ov.remove(); p.remove(); }, 400);
}
document.addEventListener("keydown", e => { if (e.key === "Escape" && $("sd-pan")) closeSaleDrawer(); });
function saleDrawer(x) {
  closeSaleDrawer(true); shopOpenTx = x.id;
  const net = x.amount - (x.discount || 0), ok = x.status === "ok";
  const ov = document.createElement("div"), p = document.createElement("div"); ov.id = "sd-ov"; p.id = "sd-pan";
  p.innerHTML = `<div class="sd-h"><div style="min-width:0"><div class="hint" style="font-size:15px">${txType(x)} #${esc(String(x.id))}</div>
      <b class="tx-a" style="font-size:28px;${x.status === "return" ? "color:var(--red)" : "color:var(--blue-t, #7c3aed)"}">${sm(net)} UZS</b></div>
      <div style="display:flex;gap:8px"><button class="sd-x" id="sd-more" title="Ещё">⋯</button><button class="sd-x" id="sd-x" title="Закрыть">✕</button></div></div>
    ${saleCards(x)}
    <div class="sd-acts"><button class="btn btn-main" id="sd-print">🖨 Печать чека</button>${ok && shopS.me.edit_sale ? `<button class="btn btn-main" id="sd-edit">✏️ Изменить</button>` : ""}
      ${ok && shopS.me.perms.includes("delete") ? `<button class="btn btn-soft tone-del" id="sd-del">🗑 Удалить</button>` : ""}</div>`;
  document.body.append(ov, p);
  requestAnimationFrame(() => requestAnimationFrame(() => { ov.classList.add("on"); p.classList.add("on"); }));
  ov.onclick = () => closeSaleDrawer(); $("sd-x").onclick = () => closeSaleDrawer();
  $("sd-more").onclick = () => saleMenu(x);
  $("sd-print").onclick = () => saleAct("print", x);
  if ($("sd-edit")) $("sd-edit").onclick = () => { closeSaleDrawer(); saleEdit(x); };
  if ($("sd-del")) $("sd-del").onclick = () => saleDelete(x.id, net, () => { closeSaleDrawer(); if (shopTab === "list") shopList(); });
  if ($("sv-cli")) $("sv-cli").onclick = () => txOpenClient(x.client_id);
  let x0 = null, y0 = 0, dx = 0;  // свайп вправо — закрыть
  p.addEventListener("touchstart", e => { x0 = e.touches[0].clientX; y0 = e.touches[0].clientY; dx = 0; }, {passive: true});
  p.addEventListener("touchmove", e => { if (x0 === null) return; dx = e.touches[0].clientX - x0;
    if (Math.abs(e.touches[0].clientY - y0) > Math.abs(dx) && !p.classList.contains("drag")) { x0 = null; return; }
    if (dx > 8) { p.classList.add("drag"); p.style.transform = `translateX(${dx}px)`; } }, {passive: true});
  p.addEventListener("touchend", () => { if (x0 === null) return; x0 = null; p.classList.remove("drag"); p.style.transform = "";
    if (dx > 90) closeSaleDrawer(); });
}
/* оплата, корзина, детали продажи — для панели и страницы */
function saleCards(x) {
  const net = x.amount - (x.discount || 0);
  const kv = (k, v) => v === "" || v == null ? "" : `<div class="kv"><span class="hint">${k}</span><b style="text-align:right">${v}</b></div>`;
  const items = x.items || [];
  return `<div class="card"><div class="mod-h"><b>Оплата</b></div>
      ${(x.pays || []).map(p => kv(`${p.icon || ""} ${esc(p.title || "")}`, sm(p.amount) + " UZS")).join("")}${!(x.pays || []).length && x.debt_amount ? kv("📝 В долг", sm(x.debt_amount) + " UZS") : ""}
      ${x.points_spent ? kv("🎁 Баллами", sm(x.points_spent) + " UZS") : ""}${x.discount ? kv("％ Скидка", sm(x.discount) + " UZS") : ""}
      <div class="kv"><b class="tx-a">ВСЕГО</b><b class="tx-a">${sm(net)} UZS</b></div></div>
    ${items.length ? `<div class="card"><div class="mod-h"><b>Корзина</b>${x.cashier ? `<span class="hint" style="font-size:13px">Кассир: ${esc(x.cashier)}</span>` : ""}</div>${items.map(it => `<div class="kv"><div><b>${it.qty} шт × ${esc(it.name)}</b>
      <div class="hint" style="font-size:12.5px">${esc([it.sku, it.barcode].filter(Boolean).join(" / "))}</div></div>
      <div style="text-align:right"><div class="tx-a" style="font-size:14px">${sm(it.price)} UZS</div>${x.seller ? `<div class="hint" style="font-size:12.5px">${esc(x.seller)}</div>` : ""}</div></div>`).join("")}</div>` : ""}
    <div class="card"><div class="mod-h"><b>Детали</b></div>
      ${kv("Дата и время", esc(x.date) + " | " + esc((x.created_at || "").slice(11, 19) || x.time))}${kv("Магазин", esc(x.point || "—"))}
      ${kv("Клиент", x.client_id ? `<a class="tx-a" id="sv-cli" style="cursor:pointer;color:var(--blue-t, #7c3aed)">${esc(x.client_name || x.client_phone || "—")}</a>${x.client_name && x.client_phone ? `<div class="hint" style="font-size:12.5px;font-weight:400">${esc(x.client_phone)}</div>` : ""}` : "—")}
      ${kv("Кэшбек", x.loyalty_amount ? "+" + sm(x.loyalty_amount) + " UZS" : "Без кэшбека")}
      ${kv("Продавец", esc(x.seller || "—"))}${kv("Кассир", esc(x.cashier || "—"))}
      ${x.bonus_amount ? kv(x.bonus_frozen ? "🧊 Бонус (заморожен)" : "🎀 Бонус", sm(x.bonus_amount)) : ""}
      ${x.contract ? kv("📄 Договор", esc(x.contract)) : ""}${x.debt_amount ? kv("📝 В долг", sm(x.debt_amount) + (x.debt_due ? " · до " + esc(x.debt_due.split("-").reverse().join(".")) : "")) : ""}
      ${x.exchange ? kv("🔁 Обмен", "разрешён") : ""}${x.billz_order ? kv("Источник", "перенесено из BILLZ") : ""}
      ${x.note ? `<div class="kv"><span class="hint">Описание</span><span style="text-align:right;white-space:pre-wrap">${esc(x.note)}</span></div>` : ""}</div>`;
}
function saleView(x) {
  const net = x.amount - (x.discount || 0);
  $("sh-title").textContent = txType(x) + " #" + x.id;
  const head = $("sh-head-btn"); head.style.visibility = "visible"; head.textContent = "‹"; head.onclick = () => { shopOpenTx = null; shopDir = "pop"; renderShop(); window.scrollTo(0, 0); };
  const kv = (k, v) => v === "" || v == null ? "" : `<div class="kv"><span class="hint">${k}</span><b style="text-align:right">${v}</b></div>`;
  const items = x.items || [];
  $("shop-body").innerHTML = `<div class="card sv-top"><div><div class="hint" style="font-size:13px">${esc(x.date)} · ${esc(x.time)}</div>
      <b class="tx-a" style="font-size:22px;${x.status === "return" ? "color:var(--red)" : ""}">${sm(net)} UZS</b></div>
      <button class="sh-icon" id="sv-more" title="Действия">⋯</button></div>
    <div class="card"><div class="mod-h"><b>Оплата</b></div>
      ${(x.pays || []).map(p => kv(`${p.icon || ""} ${esc(p.title || "")}`, sm(p.amount) + " UZS")).join("")}${!(x.pays || []).length && x.debt_amount ? kv("📝 В долг", sm(x.debt_amount) + " UZS") : ""}
      ${x.points_spent ? kv("🎁 Баллами", sm(x.points_spent) + " UZS") : ""}${x.discount ? kv("％ Скидка", sm(x.discount) + " UZS") : ""}
      <div class="kv"><b class="tx-a">ВСЕГО</b><b class="tx-a">${sm(net)} UZS</b></div></div>
    ${items.length ? `<div class="card"><div class="mod-h"><b>Корзина</b></div>${items.map(it => `<div class="kv"><div><b>${esc(it.name)}</b>
      <div class="hint" style="font-size:12.5px">${esc([it.sku, it.barcode].filter(Boolean).join(" / "))}</div><div class="tx-a" style="font-size:14px">${sm(it.price)} UZS</div></div>
      <span class="pill">${it.qty} шт</span></div>`).join("")}</div>` : ""}
    <div class="card"><div class="mod-h"><b>Детали</b></div>
      ${kv("Дата и время", esc(x.date) + " | " + esc(x.created_at.slice(11, 19)))}${kv("Филиал", esc(x.point || "—"))}
      ${kv("Клиент", x.client_id ? `<a class="tx-a" id="sv-cli">${esc(x.client_name || x.client_phone || "—")}</a>${x.client_name && x.client_phone ? `<div class="hint" style="font-size:12.5px;font-weight:400">${esc(x.client_phone)}</div>` : ""}` : "—")}
      ${kv("Продавец", esc(x.seller || "—"))}${kv("Кассир", esc(x.cashier || "—"))}
      ${x.loyalty_amount ? kv("Начислено баллов", "+" + sm(x.loyalty_amount)) : ""}
      ${x.bonus_amount ? kv(x.bonus_frozen ? "🧊 Бонус (заморожен)" : "🎀 Бонус", sm(x.bonus_amount)) : ""}
      ${x.contract ? kv("📄 Договор", esc(x.contract)) : ""}${x.debt_amount ? kv("📝 В долг", sm(x.debt_amount) + (x.debt_due ? " · до " + esc(x.debt_due.split("-").reverse().join(".")) : "")) : ""}
      ${x.exchange ? kv("🔁 Обмен", "разрешён") : ""}${x.billz_order ? kv("Источник", "перенесено из BILLZ") : ""}
      ${x.note ? `<div class="kv"><span class="hint">Заметка</span><span style="text-align:right;white-space:pre-wrap">${esc(x.note)}</span></div>` : ""}</div>
    ${x.status === "ok" && shopS.me.edit_sale ? `<button class="btn btn-main" style="width:100%" id="sv-edit">Редактировать</button>` : ""}`;
  $("sv-more").onclick = () => saleMenu(x);
  if ($("sv-edit")) $("sv-edit").onclick = () => saleEdit(x);
  if ($("sv-cli")) $("sv-cli").onclick = () => { shopTab = "menu"; shopSub = null; openClient(x.client_id); };
}
function saleEdit(x) {
  const total = Math.round((x.amount - (x.discount || 0) - (x.points_spent || 0)) * 100) / 100;
  const types = shopS.pay_types.filter(t => t.active || (x.pays || []).some(p => p.type_id === t.id));
  const E = {tab: "det", date: x.created_at.slice(0, 10), time: x.created_at.slice(11, 19), client_id: x.client_id,
    client: x.client_name || x.client_phone || "", seller_id: x.seller_id, note: x.note || "", debt_due: x.debt_due || "",
    pays: (x.pays || []).filter(p => p.type_id).map(p => ({type_id: p.type_id, amount: p.amount}))};
  const dT = types.find(t => t.kind === "debt");  // перенесённая продажа в долг без строк оплаты — долг как строка оплаты
  if (!E.pays.length && x.debt_amount && dT) E.pays.push({type_id: dT.id, amount: x.debt_amount});
  let payTouched = false;
  const tTitle = id => { const t = types.find(t => t.id === id) || {}; return `${t.icon || ""} ${esc(t.title || "")}`; };
  const left = () => Math.round((total - E.pays.reduce((a, p) => a + (+p.amount || 0), 0)) * 100) / 100;
  const hasDebt = () => E.pays.some(p => (types.find(t => t.id === p.type_id) || {}).kind === "debt" && +p.amount);
  const draw = () => {
    const sellers = (E.seller_id ? [] : [{id: "", name: x.seller && x.seller !== "—" ? `— ${x.seller} (не из команды) —` : "— не указан —"}]).concat(shopS.sellers.some(s => s.id === E.seller_id) || !E.seller_id ? shopS.sellers : [{id: E.seller_id, name: x.seller || "—"}].concat(shopS.sellers));
    invSheet(`<div class="sv-eh"><button class="btn btn-soft btn-sm" id="se-x">Отмена</button><b>Редактирование</b><button class="btn btn-main btn-sm" id="se-ok">Применить</button></div>
      <div class="seg" style="margin:10px 0 12px"><button data-st="det" class="${E.tab === "det" ? "on" : ""}">Детали</button><button data-st="pay" class="${E.tab === "pay" ? "on" : ""}">Оплата</button></div>
      ${E.tab === "det" ? `<div class="f-lbl">Дата и время</div><div class="two"><input type="date" id="se-d" value="${E.date}"><input type="time" step="1" id="se-t" value="${E.time}"></div>
        <div class="f-lbl">Клиент</div><input id="se-cq" placeholder="🔍 номер или имя" value="${esc(E.client)}" autocomplete="off"><div id="se-cst"></div><div id="se-cl"></div>
        <div class="f-lbl">Продавец</div><select id="se-sel">${sellers.map(s => `<option value="${s.id}" ${s.id === (E.seller_id || "") ? "selected" : ""}>${esc(s.name)}</option>`).join("")}</select>
        <div class="f-lbl">Заметка</div><textarea id="se-note" rows="3" maxlength="300" placeholder="Заметка">${esc(E.note)}</textarea>`
      : `<div class="kv" style="border:0"><span class="hint">Итого${x.points_spent ? " (без баллов)" : ""}</span><b style="font-size:20px">${sm(total)} UZS</b></div>
        <div class="kv"><span style="color:${Math.abs(left()) < 0.5 ? "var(--green)" : "var(--red)"};font-weight:700">${left() < -0.5 ? "Лишнее" : "К оплате"}</span><b style="font-size:20px;color:${Math.abs(left()) < 0.5 ? "var(--green)" : "var(--red)"}">${sm(Math.abs(left()))} UZS</b></div>
        <div class="f-lbl">Выберите тип оплаты</div><div class="chips">${types.filter(t => t.active).map(t => `<button data-pa="${t.id}">＋ ${t.icon || ""} ${esc(t.title)}</button>`).join("")}</div>
        ${E.pays.map((p, i) => `<div class="sv-pr"><span>${tTitle(p.type_id)}</span><input inputmode="decimal" data-pi="${i}" value="${p.amount ? sm(p.amount) : ""}" placeholder="0"><button class="sv-px" data-pd="${i}">✕</button></div>`).join("") || `<div class="hint" style="font-size:13px">Добавьте тип оплаты</div>`}
        ${hasDebt() ? `<div class="f-lbl">📝 Когда клиент оплатит долг</div><input type="date" id="se-due" value="${E.debt_due}">` : ""}`}`);
    $("se-x").onclick = invSheetClose;
    document.querySelectorAll("[data-st]").forEach(b => b.onclick = () => { keep(); E.tab = b.dataset.st; draw(); });
    $("se-ok").onclick = save;
    if (E.tab === "det") {
      // клиент: только выбор из списка; вписан текст без выбора — подсказка и «↩ Вернуть прежнего клиента»
      const cst = (mode) => { const el = $("se-cst"); if (!el) return;
        el.innerHTML = mode === "busy" ? `<div class="hint" style="font-size:13px;margin:6px 2px">⏳ Ищу клиента…</div>`
          : E.client_id ? `<div style="font-size:13px;margin:6px 2px;color:#30d158;font-weight:600">✓ ${esc(E.client || "клиент выбран")}${E.client_id !== x.client_id ? " — новый клиент продажи" : ""}</div>`
          : E.client.trim() ? `<div style="font-size:13px;margin:6px 2px;color:var(--red)">Нажмите на клиента в списке ниже или верните прежнего</div>${x.client_id ? `<button class="btn btn-soft btn-sm" id="se-crb" style="margin:2px 0 6px">↩ Вернуть прежнего клиента</button>` : ""}` : "";
        if ($("se-crb")) $("se-crb").onclick = () => { E.client_id = x.client_id; E.client = x.client_name || x.client_phone || ""; $("se-cq").value = E.client; $("se-cl").innerHTML = ""; cst(); }; };
      cst();
      let t = null; $("se-cq").oninput = e => { clearTimeout(t); const q = e.target.value.trim(); E.client_id = null; E.client = q;
        if (q.length < 2) { $("se-cl").innerHTML = ""; cst(); return; }
        cst("busy");
        t = setTimeout(() => api("/api/shop/client", {q}).then(r => { if (!$("se-cl")) return;
          $("se-cl").innerHTML = (r.items || []).slice(0, 8).map(c => `<button class="sv-mi" data-ci="${c.id}" data-cn="${esc(c.name || c.phone || "")}">👤 ${esc(c.name || "—")} <span class="hint" style="margin-left:auto">${esc(c.phone || "")}</span></button>`).join("") || `<div class="hint" style="font-size:13px;padding:6px 2px">Не найдено — проверьте номер или имя</div>`;
          cst();
          document.querySelectorAll("[data-ci]").forEach(b => b.onclick = () => { E.client_id = +b.dataset.ci; E.client = b.dataset.cn; $("se-cq").value = E.client; $("se-cl").innerHTML = ""; cst(); }); }).catch(() => cst()), 300); };
    } else {
      document.querySelectorAll("[data-pa]").forEach(b => b.onclick = () => { keep(); payTouched = true; const l = left(), ex = E.pays.find(p => p.type_id === +b.dataset.pa);
        if (ex) ex.amount = (+ex.amount || 0) + (l > 0 ? l : 0); else E.pays.push({type_id: +b.dataset.pa, amount: l > 0 ? l : 0}); draw(); });
      document.querySelectorAll("[data-pd]").forEach(b => b.onclick = () => { keep(); payTouched = true; E.pays.splice(+b.dataset.pd, 1); draw(); });
      document.querySelectorAll("[data-pi]").forEach(inp => inp.onchange = () => { keep(); payTouched = true; draw(); });
    }
  };
  const num = v => +String(v || "").replace(/[^\d.,]/g, "").replace(",", ".") || 0;
  const keep = () => {
    if ($("se-d")) { E.date = $("se-d").value; E.time = $("se-t").value; E.seller_id = +$("se-sel").value || null; E.note = $("se-note").value; }
    document.querySelectorAll("[data-pi]").forEach(inp => { E.pays[+inp.dataset.pi].amount = num(inp.value); });
    if ($("se-due")) E.debt_due = $("se-due").value;
  };
  const save = () => {
    keep();
    if (!E.client_id && E.client.trim()) { if (E.tab !== "det") { E.tab = "det"; draw(); } return toast("Клиент не выбран: нажмите на клиента в списке или «↩ Вернуть прежнего клиента»"); }
    if (payTouched && Math.abs(left()) > 0.5) { E.tab = "pay"; draw(); return toast("Оплата не сходится с суммой продажи"); }
    const body = {id: x.id, date: E.date, time: E.time.length === 5 ? E.time + ":00" : E.time, note: E.note, debt_due: E.debt_due};
    if (E.seller_id && E.seller_id !== x.seller_id) body.seller_id = E.seller_id;
    if (payTouched) body.payments = E.pays.filter(p => +p.amount).map(p => ({type_id: p.type_id, amount: +p.amount}));
    if (E.client_id && E.client_id !== x.client_id) body.client_id = E.client_id;
    $("se-ok").disabled = true;
    api("/api/shop/sale_edit", body).then(r => { toast(r.msg); if (r.ok) { invSheetClose(); loadShop(true).then(() => { if (shopTab === "list") shopList(); }); } else $("se-ok").disabled = false; })
      .catch(e => { toast(e.message); $("se-ok").disabled = false; });
  };
  draw();
}
/* --- меню «Все модули» (как в BILLZ) --- */
let debtF = {};  // «Долги клиентов»: магазин, чей клиент, город, тип магазина, срок, сумма от–до
let shopCid = null, shopSubPrev = null, debtTab = "debts", debtFlt = "all", debtQ = "", cliQ = "", cliTab = "dash", cliPayF = "";
const DEBT_PER = [20, 50, 100];
let debtPage = 0, debtPer = (() => { try { return DEBT_PER.includes(+localStorage.getItem("radi_debt_per")) ? +localStorage.getItem("radi_debt_per") : 20; } catch (e) { return 20; } })();
const MOD_SOON = "скоро";
let modOpen = {};  // «Все модули»: какие разделы открыты (по умолчанию все свёрнуты)
function shopMenu() {
  const p = shopS.me.perms, owner = shopS.me.role === "owner" || p.includes("settings");
  const subs = {bonus: ["Бонусы", shopBonus], set: ["Настройки", shopSettings], drafts: ["Отложенные", shopDrafts],
    clients: ["Все клиенты", shopClients], client: ["Клиент", shopClient], debts: ["Долги клиентов", shopDebts], "debt-stats": ["Статистика", shopDebtStats],
    "rep-svod": ["Сводный отчёт", () => shopReport("svod")], "rep-clients": ["Отчёт: клиенты", () => shopReport("clients")],
    "rep-items": ["Продажи по товарам", () => shopReport("items")], "rep-sellers": ["Отчёт: продавцы", () => shopReport("sellers")],
    slides: ["Слайдер рекламы", shopSlides], deleted: ["Удалённые продажи", shopDeleted], companies: ["Компании", shopCompanies], company: ["Компания", shopCompanyPage], bximport: ["Перенос из BILLZ", shopBxImport]};
  if (shopSub && subs[shopSub]) { $("sh-title").textContent = shopSub === "set" && setSec && SET_SECS[setSec] ? SET_SECS[setSec] : subs[shopSub][0]; backToMenu(); return subs[shopSub][1](); }
  $("sh-title").textContent = "Все модули";
  const btn = (k, t, off) => `<button class="card ${off ? "mod-off" : ""}" data-mi="${k}" ${off ? "disabled" : ""}>${t}${off ? `<small>${MOD_SOON}</small>` : ""}</button>`;
  const sec = (icon, title, btns) => `<div class="card mod-c ${modOpen[title] ? "open" : ""}"><div class="mod-h" data-mo="${title}"><span>${icon}</span><b>${title}</b></div><div class="menu-grid mod-grid">${btns.join("")}</div></div>`;
  $("shop-body").innerHTML =
    sec("🛒", "Товары", [btn("go:catalog", "Каталог"), btn("x", "Заказы", 1), btn("x", "Инвентаризация", 1), btn("x", "Трансфер", 1),
      btn("x", "Переоценка", 1), btn("x", "Списание", 1), btn("x", "Поставщики", 1)])
    + sec("🧾", "Продажи", [p.includes("sell") ? btn("go:sell", "Новая продажа") : "", btn("go:list", "Транзакции"),
      p.includes("sell") ? btn("drafts", `Отложенные${shopS.drafts.length ? " (" + shopS.drafts.length + ")" : ""}`) : "",
      p.includes("delete") ? btn("deleted", "Удалённые") : ""].filter(Boolean))
    + sec("👤", "Клиенты", [btn("clients", "Все клиенты"), btn("debts", "Долги клиентов"), `<button class="card" data-xscan="1">🔁 Обмен по QR</button>`])
    + sec("📊", "Отчёт", [btn("rep-svod", "Сводный"), btn("rep-clients", "Клиенты"), btn("rep-items", "Продажи по товарам"), btn("rep-sellers", "Продавцы")])
    + sec("⚙️", "Управление", [shopS.me.role === "owner" ? btn("bonus", `Бонусы${(shopS.bonuses || []).length ? " (" + shopS.bonuses.length + ")" : ""}`) : "",
      btn("set", "Настройки"), p.includes("settings") ? btn("slides", "Слайдер рекламы") : "",
      shopS.me.role === "owner" ? btn("companies", "Компании и доступы") : "", shopS.me.role === "owner" ? btn("bximport", "Перенос из BILLZ") : ""].filter(Boolean))
    + (p.includes("settings") && shopS.billz_on ? `<div class="card"><b>🔄 Из BILLZ</b><div class="hint" style="font-size:12.5px;margin:4px 0 10px">Загрузить точки (магазины) и типы оплаты из BILLZ — чтобы всё совпадало.</div>
      <button class="btn btn-soft" style="width:100%" id="mi-import">Загрузить точки и типы оплаты</button></div>` : "");
  $("shop-body").insertAdjacentHTML("beforeend", `<div class="card"><b>Оформление</b><div class="hint" style="font-size:12.5px;margin:4px 0 8px">День — светлая тема, ночь — тёмная.</div>${themeSwitch()}</div>`);
  if (ERP_APP) $("shop-body").insertAdjacentHTML("beforeend", `<button class="card row-btn" data-rknet><span class="ri">📡</span><span class="rt"><b>Онлайн / Офлайн</b>
    <span>${RK.forced || RK.off ? "Сейчас офлайн — база на устройстве" : "Сейчас онлайн · база сохраняется на устройстве"}</span></span><span class="ra">›</span></button>`);
  if (shopS.me.role === "owner") $("shop-body").insertAdjacentHTML("beforeend", `<div class="card"><b>📲 Приложение R-Kassa (Android)</b>
    <div class="hint" style="font-size:12.5px;margin:4px 0 10px">Ссылка для сотрудников: скачать и установить. Вход — через бот сотрудников или по логину и паролю (Настройки → Сотрудники).</div>
    <button class="btn btn-soft" style="width:100%" id="mi-apk">Скопировать ссылку</button></div>`);
  if ($("mi-apk")) $("mi-apk").onclick = () => { const u = location.origin + "/app/radi-erp.apk";
    try { navigator.clipboard.writeText(u).then(() => toast("Ссылка скопирована:\n" + u), () => toast(u)); } catch (e) { toast(u); } };
  document.querySelectorAll("[data-mo]").forEach(hh => hh.onclick = () => { const c = hh.parentElement; c.classList.toggle("open"); modOpen[hh.dataset.mo] = c.classList.contains("open"); });
  document.querySelectorAll("[data-xscan]").forEach(b => b.onclick = exchScan);
  document.querySelectorAll("[data-mi]").forEach(b => b.onclick = () => {
    const k = b.dataset.mi; if (k === "x") return;
    if (k.startsWith("go:")) { shopTab = k.slice(3); shopSub = null; shopGo(); return; }
    shopSub = k; shopSubPrev = null; setSec = null; renderShop(); window.scrollTo(0, 0); });
  if ($("mi-import")) $("mi-import").onclick = () => { toast("Загружаю из BILLZ…");
    api("/api/shop/settings", {action: "import_billz"}).then(r => { toast(r.msg); loadShop(); }).catch(e => toast(e.message)); };
}
function backToMenu() { const h = $("sh-head-btn"); h.style.visibility = "visible"; h.textContent = "‹"; h.onclick = menuBack; }
/* «Назад» внутри меню: раздел настроек → список настроек; компания → откуда пришли; статистика долгов → долги; клиент → список */
let ptGuard = null;  // Настройки → «💳 Типы оплаты»: есть несохранённое — спросить при уходе
function leaveOk(go) { const g = ptGuard; if (!g) return go(); g(go); }
function menuBack() { leaveOk(menuBackGo); }
function menuBackGo() {
  if (shopSub === "set" && setSec) setSec = null;
  else if (shopSub === "company" && shopSubPrev === "set") { shopSub = "set"; shopSubPrev = null; }
  else { const back = {company: "companies", "debt-stats": "debts"}[shopSub];
    shopSub = back || ((shopSub === "client" || shopSub === "companies") && shopSubPrev ? shopSubPrev : null); if (!back) shopSubPrev = null; }
  renderShop(); window.scrollTo(0, 0);
}
const cpost = body => api("/api/shop/clients", body);
const openClient = id => { shopSubPrev = shopSub; shopSub = "client"; shopCid = id; cliTab = "dash"; cliPayF = ""; renderShop(); window.scrollTo(0, 0); };
/* --- Компании (только владелец): список → страница компании: BILLZ, филиалы, сотрудники из RADI TEAM с доступами --- */
let shopCoPage = null;
function shopCompanies() {
  const list = shopS.all_companies || shopS.companies || [];
  $("shop-body").innerHTML = `<div class="hint" style="font-size:13px;margin:0 4px 10px">У каждой компании свои филиалы, сотрудники с доступами и продажи. Доступы выдаёте только вы.</div>
    <div class="card cs-list">${list.map(c => `<button class="cs-row" data-cop="${c.id}"><span class="cl-ava">${esc(c.title.trim().slice(0, 1).toUpperCase())}</span>
      <span class="cs-t"><b>${esc(c.title)}</b><span>${c.id === shopS.company ? "открыта сейчас" : "настроить"}</span></span><span class="cs-chev">›</span></button>`).join("")}</div>
    <div class="add-row" style="margin-top:12px"><input id="nco" placeholder="Новая компания" style="margin:0"><button class="btn btn-main" id="nco-add">＋</button></div>`;
  document.querySelectorAll("[data-cop]").forEach(b => b.onclick = () => { shopCoPage = +b.dataset.cop; shopSub = "company"; renderShop(); window.scrollTo(0, 0); });
  $("nco-add").onclick = () => api("/api/shop/settings", {action: "company", title: $("nco").value})
    .then(r => { toast(r.msg); if (r.ok) loadShop(); }).catch(e => toast(e.message));
}
async function shopCompanyPage() {
  const cid = shopCoPage, P = body => api("/api/shop/settings", Object.assign({company_id: cid}, body));
  let d; try { d = await P({action: "company_get"}); } catch (e) { $("shop-body").innerHTML = `<div class="card empty">${esc(e.message)}</div>`; return; }
  if (shopSub !== "company" || shopCoPage !== cid) return;
  $("sh-title").textContent = d.company.title;
  const opt = (list, cur, empty) => (empty ? `<option value="">${empty}</option>` : "") + list.map(([v, t]) => `<option value="${v}" ${String(v) === String(cur) ? "selected" : ""}>${esc(t)}</option>`).join("");
  const done = r => { toast(r.msg); if (r.ok) { shopCompanyPage(); loadShop(true); } };
  const fail = e => toast(e.message);
  const ptT = id => (d.points.find(p => p.id === id) || {}).title || "все филиалы";
  $("shop-body").innerHTML = `
    <div class="nc-cap">Компания</div>
    <div class="card nc-sec"><div class="add-row"><input id="cp-title" value="${esc(d.company.title)}" style="margin:0"><button class="btn btn-soft btn-sm" id="cp-save">Сохранить</button></div>
      ${d.billz_on ? `<div class="card row-btn" style="cursor:default;margin:0;box-shadow:none"><span class="ri">🔄</span><span class="rt"><b>BILLZ подключён</b><span>${d.company.billz ? "копия продаж, точек и каталога идёт сюда" : "сейчас подключён к другой компании"}</span></span>
        <label class="sw"><input type="checkbox" id="cp-billz" ${d.company.billz ? "checked" : ""}><span></span></label></div>` : ""}</div>
    <div class="nc-cap">Филиалы</div>
    <div class="card cs-list">${d.points.map(p => `<button class="cs-row" data-pe="${p.id}"><span class="cs-t"><b>${esc(p.title)}</b><span>${esc(p.address || "")}${p.active ? "" : " · не работает"}</span></span><span class="cs-chev">›</span></button>`).join("")}
      <button class="cs-row" id="cp-padd"><span class="cs-t"><b style="color:var(--ea, #a78bfa)">＋ Добавить филиал</b></span></button></div>
    <div class="nc-cap">Сотрудники · ${d.staff.length}</div>
    <div class="card cs-list">${d.staff.map(x => `<button class="cs-row" data-se="${x.id}"><span class="cl-ava">${esc((x.name || "?").trim().slice(0, 1).toUpperCase())}</span>
        <span class="cs-t"><b>${esc(x.name)}</b><span>${esc(d.roles[x.role] || x.role)} · ${esc(ptT(x.point_id))}${x.login ? " · 🔑 " + esc(x.login) : ""}</span></span><span class="cs-chev">›</span></button>`).join("")
      || `<div class="empty">Сотрудников пока нет</div>`}
      <button class="cs-row" id="cp-sadd"><span class="cs-t"><b style="color:var(--ea, #a78bfa)">＋ Добавить сотрудника из RADI TEAM</b></span></button></div>`;
  $("cp-save").onclick = () => api("/api/shop/settings", {action: "company", id: cid, title: $("cp-title").value}).then(r => { done(r); }).catch(fail);
  if ($("cp-billz")) $("cp-billz").onchange = e => tg.showConfirm(e.target.checked ? `Подключить BILLZ к «${d.company.title}»? Копия продаж, точек и каталога пойдёт в эту компанию.` : "Отключить BILLZ от этой компании?",
    ok => ok ? api("/api/shop/settings", {action: "billz_company", id: e.target.checked ? cid : 0}).then(done).catch(fail) : shopCompanyPage());
  const pointSheet = p => { invSheet(`<h3>${p ? "Филиал" : "Новый филиал"}</h3><div class="f-lbl">Название</div><input id="pe-t" value="${esc(p ? p.title : "")}">
      <div class="f-lbl">Адрес</div><input id="pe-a" value="${esc(p ? p.address || "" : "")}">
      ${p ? `<label class="chk"><input type="checkbox" id="pe-on" ${p.active ? "checked" : ""}>работает</label>` : ""}${sheetBtns("Сохранить")}`);
    $("is-cancel").onclick = invSheetClose;
    $("is-ok").onclick = () => P({action: "point", id: p ? p.id : null, title: $("pe-t").value, address: $("pe-a").value, active: p ? $("pe-on").checked : true})
      .then(r => { if (r.ok) invSheetClose(); done(r); }).catch(fail); };
  document.querySelectorAll("[data-pe]").forEach(b => b.onclick = () => pointSheet(d.points.find(p => p.id === +b.dataset.pe)));
  $("cp-padd").onclick = () => pointSheet(null);
  const staffSheet = x => {
    invSheet(`<h3>${esc(x.name)}</h3>
      <div class="f-lbl">Роль</div><select id="se-role">${opt(Object.entries(d.roles).filter(([k]) => k !== "owner"), x.role === "none" ? "cashier" : x.role)}</select>
      <div class="f-lbl">Филиал</div><select id="se-point">${opt(d.points.filter(p => p.active).map(p => [p.id, p.title]), x.point_id, "— все филиалы —")}</select>
      <div class="two"><div><div class="f-lbl">KPI, %</div><input id="se-kpi" inputmode="decimal" value="${x.kpi_pct || 0}"></div>
        <div><div class="f-lbl">KPI старшего, %</div><input id="se-spct" inputmode="decimal" value="${x.senior_pct || 0}"></div></div>
      <div class="f-lbl">Старший</div><select id="se-sen">${opt(d.staff.filter(y => y.id !== x.id).map(y => [y.id, y.name]), x.senior_id, "— без старшего —")}</select>
      <div class="f-lbl">Доступы</div><div class="perm-chk">${Object.entries(d.perm_titles).map(([k, t]) => `<label><input type="checkbox" data-sp value="${k}" ${(x.perms || []).includes(k) ? "checked" : ""}>${esc(t)}</label>`).join("")}</div>
      <div class="f-lbl">🔑 Вход в R-Kassa по логину и паролю${x.login ? " · сейчас: " + esc(x.login) : ""}</div>
      <div class="two"><input id="se-login" value="${esc(x.login || "")}" placeholder="логин" autocapitalize="none" style="margin:0"><input id="se-pass" placeholder="${x.login ? "новый пароль" : "пароль (от 6)"}" autocomplete="off" style="margin:0"></div>
      ${sheetBtns("Сохранить")}
      ${x.role !== "none" ? `<button class="btn btn-soft" style="width:100%;margin-top:8px;color:var(--red)" id="se-del">Убрать из компании</button>` : ""}`);
    $("is-cancel").onclick = invSheetClose;
    $("is-ok").onclick = async () => {
      try {
        const r = await P({action: "staff", user_id: x.id, role: $("se-role").value, point_id: $("se-point").value, kpi_pct: $("se-kpi").value,
          senior_id: $("se-sen").value, senior_pct: $("se-spct").value, perms: [...document.querySelectorAll("[data-sp]:checked")].map(i => i.value)});
        if (!r.ok) return toast(r.msg);
        const lg = $("se-login").value.trim(), pw = $("se-pass").value;
        if (lg !== (x.login || "") || pw) { const l = await api("/api/shop/settings", {action: "login", user_id: x.id, login: lg, password: pw}); if (!l.ok) return toast(l.msg); }
        invSheetClose(); done(r);
      } catch (e) { fail(e); } };
    if ($("se-del")) $("se-del").onclick = () => tg.showConfirm(`Убрать ${x.name} из «${d.company.title}»? Доступ к этой компании закроется.`, ok => ok &&
      P({action: "staff", user_id: x.id, role: "none"}).then(r => { invSheetClose(); done(r); }).catch(fail));
  };
  document.querySelectorAll("[data-se]").forEach(b => b.onclick = () => staffSheet(d.staff.find(x => x.id === +b.dataset.se)));
  $("cp-sadd").onclick = () => { const have = new Set(d.staff.map(x => x.id)), free = d.team.filter(t => !have.has(t.id));
    if (!free.length) return toast("Все сотрудники RADI TEAM уже в этой компании");
    invSheet(`<h3>👥 Сотрудник из RADI TEAM</h3>${free.map(t => `<button class="card row-btn" data-tm="${t.id}" style="padding:14px 16px !important"><span class="rt"><b style="font-size:15px">${esc(t.name)}</b><span>${esc(t.role || "")}</span></span></button>`).join("")}
      <button class="btn btn-soft" style="width:100%" id="is-cancel">Отмена</button>`);
    $("is-cancel").onclick = invSheetClose;
    document.querySelectorAll("[data-tm]").forEach(b => b.onclick = () => { const t = d.team.find(y => y.id === +b.dataset.tm);
      staffSheet({id: t.id, name: t.name, role: "none", perms: [], kpi_pct: 0, senior_pct: 0}); }); };
}
/* --- все клиенты --- */
let cliMine = false, cliF = {}, cliFacets = {managers: [], companies: [], shops: []};
const CLI_TIERS = [["bronza", "Bronza"], ["silver", "Silver"], ["gold", "Gold"]];
const CLI_LAST = [["", "Любая"], ["in30", "Покупали за 30 дней"], ["90", "Не покупали 3+ мес."], ["180", "Не покупали 6+ мес."],
                  ["365", "Не покупали год+"], ["never", "Без покупок"]];
const cliBadges = x => (x.tier ? `<span class="cl-bd t-${x.tier}">${(CLI_TIERS.find(t => t[0] === x.tier) || [, x.tier])[1]}</span>` : "")
  + (x.cos || []).map(c => `<span class="cl-bd co">${esc(c)}</span>`).join("") + (x.in_bot ? `<span class="cl-bd bot">В боте</span>` : "")
  + (x.erp_trial ? `<span class="cl-bd trial">Пробно ERP</span>` : "");
function cliFList() {  // выбранные условия — короткими подписями
  const f = cliF, out = [], fmt = v => sm(+String(v).replace(/\s/g, "") || 0);
  if ((f.tier || []).length) out.push(f.tier.map(t => (CLI_TIERS.find(x => x[0] === t) || [, t])[1]).join(", "));
  if (f.co) out.push((cliFacets.companies.find(c => String(c.id) === String(f.co)) || {}).title || "Компания");
  if (f.manager) out.push(f.manager === "none" ? "Без менеджера" : "Менеджер: " + ((cliFacets.managers.find(m => String(m.id) === String(f.manager)) || {}).name || ""));
  if (f.n_min || f.n_max) out.push("Покупок " + (f.n_min ? "от " + f.n_min + " " : "") + (f.n_max ? "до " + f.n_max : ""));
  if (f.sum_min || f.sum_max) out.push("Сумма " + (f.sum_min ? "от " + fmt(f.sum_min) + " " : "") + (f.sum_max ? "до " + fmt(f.sum_max) : ""));
  if (f.debt) out.push(f.debt === "yes" ? "Есть долг" : "Без долга");
  if (f.last) out.push((CLI_LAST.find(x => x[0] === f.last) || [, ""])[1]);
  if (f.bot) out.push(f.bot === "yes" ? "В боте" : "Не в боте");
  if (f.bday) out.push("День рождения в этом месяце");
  if (f.shop) out.push("Магазин: " + f.shop);
  CF().keys.forEach(([k, t]) => { if (f["cf_" + k]) out.push(t + ": " + (f["cf_" + k] === "-" ? "не указано" : f["cf_" + k])); });
  const rg = (a, b) => a === b ? dmy(a) : `${dmy(a)} — ${dmy(b)}`, md = v => v ? v.split("-").reverse().join(".") : "";
  if (f.reg_from) out.push("Регистрация " + rg(f.reg_from, f.reg_to));
  if (f.last_from) out.push("Покупка " + rg(f.last_from, f.last_to));
  if (f.bd_from) out.push("ДР " + (f.bd_from === f.bd_to ? md(f.bd_from) : md(f.bd_from) + " — " + md(f.bd_to)));
  return out;
}
function cliFilterSheet(draft) {
  const f = draft || JSON.parse(JSON.stringify(cliF)); f.tier = f.tier || [];
  const keep = () => { ["n_min", "n_max", "sum_min", "sum_max"].forEach(k => f[k] = $("cf-" + k).value.replace(/\D/g, "")); f.manager = $("cf-mgr").value; };
  const rgTxt = (a, b) => !a ? "" : a === b ? dmy(a) : `${dmy(a)} — ${dmy(b)}`;
  const bdTxt = (a, b) => { const m = v => v.split("-").reverse().join("."); return !a ? "" : a === b ? m(a) : `${m(a)} — ${m(b)}`; };
  const pickRow = (id, label, val) => `<button class="card row-btn cf-row tint-row" id="${id}"><span class="rt"><b>${label}</b></span><span class="ra">${val ? esc(val) + ' <i class="cf-x" data-x="' + id + '">✕</i>' : "Выбрать ›"}</span></button>`;
  const chips = (name, list, cur) => `<div class="cf-chips" data-f="${name}">${list.map(([v, t]) => `<button data-v="${esc(String(v))}" class="${(Array.isArray(cur) ? cur.includes(v) : String(cur || "") === String(v)) ? "on" : ""}">${esc(t)}</button>`).join("")}</div>`;
  const inp = (k, ph) => `<input id="cf-${k}" inputmode="numeric" placeholder="${ph}" value="${esc(f[k] || "")}">`;
  invSheet(`<h3>Фильтр клиентов</h3>
    <div class="cf-l">Статус</div>${chips("tier", CLI_TIERS, f.tier)}
    ${cliFacets.companies.length > 1 ? `<div class="cf-l">Компания (где покупал)</div>${chips("co", [["", "Все"], ...cliFacets.companies.map(c => [String(c.id), c.title])], f.co)}` : ""}
    <div class="cf-l">Менеджер</div><select id="cf-mgr"><option value="">Все</option><option value="none" ${f.manager === "none" ? "selected" : ""}>Без менеджера</option>
      ${cliFacets.managers.map(m => `<option value="${m.id}" ${String(f.manager) === String(m.id) ? "selected" : ""}>${esc(m.name)}</option>`).join("")}</select>
    <div class="cf-l">Количество покупок</div><div class="cf-2">${inp("n_min", "от")}${inp("n_max", "до")}</div>
    <div class="cf-l">Сумма покупок, UZS</div><div class="cf-2">${inp("sum_min", "от")}${inp("sum_max", "до")}</div>
    ${CF().keys.map(([k, t, ic]) => `<div class="cf-l">${ic} ${t}</div>${chips("cf_" + k, [["", "Все"], ...(CF().opts[k] || []).map(v => [v, v]), ["-", "Не указано"]], f["cf_" + k])}`).join("")}
    <div class="cf-l">Бот XUPING Bonus</div>${chips("bot", [["", "Все"], ["yes", "В боте"], ["no", "Не в боте"]], f.bot)}
    <div class="cf-l">Долг</div>${chips("debt", [["", "Все"], ["yes", "Есть долг"], ["no", "Без долга"]], f.debt)}
    <div class="cf-l">Последняя покупка</div>${chips("last", CLI_LAST, f.last)}
    <div class="cf-l">День рождения</div>${chips("bday", [["", "Любой"], ["1", "В этом месяце"]], f.bday ? "1" : "")}
    <div class="cf-l">Даты и магазин</div>
    ${cliFacets.shops.length ? `<select id="cf-shop" class="cf-sel"><option value="">Магазин регистрации — любой</option>${cliFacets.shops.map(x => `<option ${f.shop === x ? "selected" : ""}>${esc(x)}</option>`).join("")}</select>` : ""}
    ${pickRow("cf-reg", "Дата регистрации", rgTxt(f.reg_from, f.reg_to))}
    ${pickRow("cf-last", "Дата последней покупки", rgTxt(f.last_from, f.last_to))}
    ${pickRow("cf-bd", "День рождения (период)", bdTxt(f.bd_from, f.bd_to))}
    <div style="display:grid;grid-template-columns:1fr 1.4fr;gap:10px;margin-top:16px"><button class="btn btn-soft" id="cf-reset">Сбросить</button><button class="btn btn-main" id="cf-go">Показать</button></div>`);
  document.querySelectorAll(".cf-chips button").forEach(b => b.onclick = () => {
    const k = b.parentElement.dataset.f, v = b.dataset.v;
    if (k === "tier") { b.classList.toggle("on"); f.tier = [...b.parentElement.querySelectorAll(".on")].map(x => x.dataset.v); return; }
    b.parentElement.querySelectorAll("button").forEach(x => x.classList.toggle("on", x === b)); f[k] = v;
  });
  if ($("cf-shop")) $("cf-shop").onchange = e => f.shop = e.target.value;
  const back = () => cliFilterSheet(f);
  const rng = (key, title) => { keep(); rangePicker({from: f[key + "_from"] || "", to: f[key + "_to"] || ""}, v => { f[key + "_from"] = v.from; f[key + "_to"] = v.to; back(); },
    {title, onCancel: back}); };
  $("cf-reg").onclick = () => rng("reg", "Дата регистрации");
  $("cf-last").onclick = () => rng("last", "Дата последней покупки");
  $("cf-bd").onclick = () => { keep();
    const Y = new Date().getFullYear(), now = new Date(), iso = x => `${x.getFullYear()}-${String(x.getMonth() + 1).padStart(2, "0")}-${String(x.getDate()).padStart(2, "0")}`;
    const mon = new Date(now); mon.setDate(now.getDate() - (now.getDay() + 6) % 7); const sun = new Date(mon); sun.setDate(mon.getDate() + 6);
    const ns = new Date(now); ns.setDate(now.getDate() + 7); const m1 = new Date(Y, now.getMonth() + 1, 1), m1e = new Date(Y, now.getMonth() + 2, 0);
    const cur = f.bd_from ? {from: `${f.bd_from > f.bd_to ? Y - 1 : Y}-${f.bd_from}`, to: `${Y}-${f.bd_to}`} : {from: "", to: ""};
    rangePicker(cur, v => { f.bd_from = v.from.slice(5); f.bd_to = v.to.slice(5); f.bday = false; back(); },
      {title: "День рождения", onCancel: back, future: true, back: 1, ahead: 12,
       presets: [["Сегодня", iso(now), iso(now)], ["Эта неделя", iso(mon), iso(sun)], ["Ближайшие 7 дней", iso(now), iso(ns)],
                 ["Этот месяц", iso(new Date(Y, now.getMonth(), 1)), iso(new Date(Y, now.getMonth() + 1, 0))], ["Следующий месяц", iso(m1), iso(m1e)]]}); };
  document.querySelectorAll(".cf-x").forEach(x => x.onclick = e => { e.stopPropagation(); keep();
    const k = {"cf-reg": "reg", "cf-last": "last", "cf-bd": "bd"}[x.dataset.x]; delete f[k + "_from"]; delete f[k + "_to"]; back(); });
  ["n_min", "n_max", "sum_min", "sum_max"].forEach(k => $("cf-" + k).oninput = e => {
    const d = e.target.value.replace(/\D/g, ""); e.target.value = k.startsWith("sum") && d ? (+d).toLocaleString("ru-RU") : d; });
  $("cf-reset").onclick = () => { cliF = {}; invSheetClose(); shopClients(); };
  $("cf-go").onclick = () => {
    keep(); f.bday = f.bday === "1" || f.bday === true;
    const nf = {}; Object.keys(f).forEach(k => { const v = f[k]; if (Array.isArray(v) ? v.length : v) nf[k] = v; });
    cliF = nf; invSheetClose(); shopClients();
  };
}
let cliSeq = 0, cliOpenH = null;
async function shopClients(more) {
  const can = shopS.me.perms.includes("sell") || shopS.me.perms.includes("settings");
  const typing = !more && $("cl-q") && document.activeElement === $("cl-q") && $("cl-list");
  const my = ++cliSeq;
  const fl = cliFList();
  if (!more && !typing) $("shop-body").innerHTML = `<div class="card" style="padding:10px 12px"><div class="cl-srch"><input id="cl-q" placeholder="🔍 Поиск: имя, номер, заметка, № чека, менеджер…" value="${esc(cliQ)}" style="margin:0">
      <button class="cl-fbtn${fl.length ? " on" : ""}" id="cl-flt" title="Фильтр"><svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 6h16M7 12h10M10 18h4"/></svg>${fl.length ? `<i>${fl.length}</i>` : ""}</button>
      ${can ? `<button class="btn btn-main cl-newb" id="cl-new">＋ Новый клиент</button>` : ""}</div>
      ${fl.length ? `<div class="cl-fsum">${fl.map(t => `<span>${esc(t)}</span>`).join("")}<button id="cl-fx">✕ Сбросить</button></div>` : ""}</div>
    <div id="cl-list"><div class="card empty">Загрузка…</div></div>`;
  let r; try { r = await cpost({action: "list", q: cliQ, mine: cliMine, flt: cliF, offset: more ? document.querySelectorAll("[data-cid]").length : 0}); } catch (e) { return toast(e.message); }
  if (shopSub !== "clients" || my !== cliSeq) return;  // пока ждали — набрали ещё буквы: этот ответ уже не нужен
  cliFacets = {managers: r.managers || [], companies: r.companies || [], shops: r.shops || []};
  if (!more && (r.mine_n || cliMine) && !$("cl-mine")) $("cl-list").insertAdjacentHTML("beforebegin", `<div class="seg" id="cl-mine" style="margin-bottom:10px">
    <button data-cm="0" class="${cliMine ? "" : "on"}">Все</button><button data-cm="1" class="${cliMine ? "on" : ""}">👤 Мои клиенты · ${r.mine_n}</button></div>`);
  document.querySelectorAll("[data-cm]").forEach(b => b.onclick = () => { cliMine = b.dataset.cm === "1"; shopClients(); });
  const desk = isDesk();  // компьютер — таблица с колонками; телефон — каждый клиент отдельной карточкой
  const pills = x => (x.points ? `<span class="pill cl-pt">Баллы ${sm(x.points)}</span>` : "") + (x.debt ? `<span class="pill cl-dt">Долг ${sm(x.debt)}</span>` : "");
  const tags = l => (l || []).map(t => `<span class="tag">${esc(t)}</span>`).join("") || "—";
  const html = desk ? r.items.map(x => `<tr data-cid="${x.id}"><td class="hint nw">${x.id}</td><td class="nw"><b>${esc(x.name || "Без имени")}</b>${cliBadges(x)}</td><td class="nw">${phFlag(x.phone)}${esc(x.phone)}</td>
      ${CF().keys.map(([k]) => `<td class="nw">${(x.cf || {})[k] ? `<span class="tag">${esc(x.cf[k])}</span>` : "—"}</td>`).join("")}<td>${tags(x.tags)}</td><td class="nw">${x.gender || "—"}</td>
      <td class="num">${x.count ? sm(x.total) + " UZS" : "—"}</td><td class="nw">${x.last || "—"}</td><td class="nw">${x.birth || "—"}</td><td class="nw">${x.reg || "—"}</td>
      <td class="nw">${esc(x.shop || "—")}</td><td class="num">${x.count || "—"}</td><td class="num">${x.points ? sm(x.points) : "—"}</td>
      <td class="num${x.debt ? " red" : ""}">${x.debt ? sm(x.debt) : "—"}</td><td class="nw">${esc(x.manager || "—")}</td></tr>`).join("")
    : r.items.map(x => `<div class="card cl-card" data-cid="${x.id}"><div class="inv-top"><b style="font-size:16px">${esc(x.name || "Без имени")}</b><span class="tx-a">›</span></div>
      <div class="cl-bds">${cliBadges(x)}${CF().keys.filter(([k]) => (x.cf || {})[k]).map(([k]) => `<span class="cl-bd cf">${esc(x.cf[k])}</span>`).join("")}</div>
      <div class="inv-top" style="margin-top:4px"><span class="hint" style="font-size:13.5px">${phFlag(x.phone)}${esc(x.phone)}</span>
        <span class="hint" style="font-size:12.5px">${x.count ? `${x.count} пок. · ${sm(x.total)}` : "без покупок"}</span></div>
      ${x.manager && !cliMine ? `<div class="hint" style="font-size:12.5px;margin-top:3px">Менеджер: ${esc(x.manager)}</div>` : ""}
      ${x.points || x.debt ? `<div class="cl-pills">${pills(x)}</div>` : ""}</div>`).join("");
  const list = $("cl-list");
  if (!more) list.innerHTML = `<div class="hint" style="margin:0 4px 8px;font-size:13px">Клиентов: ${r.total}</div>` + (!html ? `<div class="card empty">Никого не нашли</div>`
    : desk ? `<div class="card tbl-w"><table class="tbl"><thead><tr><th>№</th><th>ФИО</th><th>Телефон</th>${CF().keys.map(([, t]) => `<th>${t}</th>`).join("")}<th>Теги</th><th>Пол</th><th class="num">Сумма покупок</th>
        <th>Последняя покупка</th><th>День рождения</th><th>Дата регистрации</th><th>Магазин</th><th class="num">Покупок</th><th class="num">Баллы</th><th class="num">Долг</th><th>Менеджер</th></tr></thead><tbody id="cl-rows">${html}</tbody></table></div>`
    : `<div class="cl-cards" id="cl-rows">${html}</div>`);
  else if ($("cl-rows")) $("cl-rows").insertAdjacentHTML("beforeend", html);
  if ($("cl-more")) $("cl-more").remove();
  if (r.more) list.insertAdjacentHTML("beforeend", `<button class="btn btn-soft" style="width:100%" id="cl-more">Показать ещё</button>`);
  if ($("cl-more")) $("cl-more").onclick = () => shopClients(true);
  document.querySelectorAll("[data-cid]").forEach(b => b.onclick = () => openClient(+b.dataset.cid));
  if (!more) {
    let t = null; $("cl-q").oninput = e => { clearTimeout(t); t = setTimeout(() => { cliQ = e.target.value.trim(); shopClients(); }, 300); };
    if ($("cl-new")) $("cl-new").onclick = () => clientForm(null);
    if ($("cl-flt")) $("cl-flt").onclick = cliFilterSheet;
    if ($("cl-fx")) $("cl-fx").onclick = () => { cliF = {}; shopClients(); };
  }
}
/* Дата рождения — колёсики как на iPhone: день · месяц · год */
const WMONTHS = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"];
const birthText = v => v ? v.split("-").reverse().join(".") : "";
function wheelDate(cur, cb) {
  const Y = new Date().getFullYear(), years = []; for (let y = Y - 5; y >= 1930; y--) years.push(y);
  const p = /^\d{4}-\d{2}-\d{2}$/.test(cur || "") ? cur.split("-").map(Number) : [2000, 1, 1];
  const cols = [[...Array(31)].map((_, i) => i + 1), WMONTHS, years];
  const init = [p[2] - 1, p[1] - 1, Math.max(0, years.indexOf(p[0]))];
  invSheet(`<h3 style="text-align:center">🎂 Дата рождения</h3>
    <div class="wheel">${cols.map((list, k) => `<div class="wcol" data-w="${k}"><div class="wpad"></div>${list.map(x => `<div class="wit">${x}</div>`).join("")}<div class="wpad"></div></div>`).join("")}<div class="wsel"></div></div>
    <div class="hint" style="text-align:center;font-size:12.5px;margin:8px 0 4px" id="w-txt"></div>${sheetBtns("Готово")}`);
  const H = 44, el = [...document.querySelectorAll(".wcol")], idx = k => Math.max(0, Math.min(cols[k].length - 1, Math.round(el[k].scrollTop / H)));
  const val = () => { const y = years[idx(2)], mo = idx(1) + 1, dim = new Date(y, mo, 0).getDate(), d = Math.min(idx(0) + 1, dim);
    return `${y}-${String(mo).padStart(2, "0")}-${String(d).padStart(2, "0")}`; };
  const paint = () => { el.forEach((c, k) => { const i = idx(k); [...c.querySelectorAll(".wit")].forEach((x, j) => x.classList.toggle("on", j === i)); });
    $("w-txt").textContent = birthText(val()); };
  el.forEach((c, k) => { c.scrollTop = init[k] * H; let t = null;
    c.onscroll = () => { paint(); clearTimeout(t); t = setTimeout(() => { if (tg.HapticFeedback) tg.HapticFeedback.selectionChanged(); }, 80); }; });
  setTimeout(() => { el.forEach((c, k) => c.scrollTop = init[k] * H); paint(); }, 30);
  $("is-cancel").onclick = invSheetClose;
  $("is-ok").onclick = () => { const v = val(); invSheetClose(); cb(v); };
}
/* Новый клиент / данные клиента — отдельный экран: Основные (имя, фамилия, номер, ещё один номер) и Дополнительно
   (день рождения — обязательно, пол, заметка). opt.sale — из продажи: после сохранения клиент сразу выбран. */
let cfOpen = false;
function clientForm(c) { clientEdit(c, {}); }
const TIER_E = {bronza: "🥉", silver: "🥈", gold: "🥇"};
const sdTier = (c, w) => !c || !c.tier_erp ? "" : `<span class="cl-bd t-${c.tier_erp.key} sd-tier sd-${w}" title="Статус клиента — по подписке на каналы">${c.tier_erp.emoji} ${esc(c.tier_erp.title)}</span>`;
function tierSheet(c, after) {  // статус клиента: меняется сразу и в боте XUPING Bonus, и в кабинете → Клиенты
  invSheet(`<h3>🏅 Статус клиента</h3><div class="hint" style="font-size:12.5px;margin:-6px 0 10px">Тот же статус — в боте XUPING Bonus и в кабинете → Клиенты. Клиенту придёт сообщение.</div>
    ${c.tiers.map(t => `<button class="card row-btn" data-tr="${t.key}" style="padding:14px 16px !important">
      <span class="rt"><b style="font-size:15px">${t.emoji} ${esc(t.title)}</b></span>${t.key === c.tier.key ? '<span class="ra">✓</span>' : ""}</button>`).join("")}
    <button class="btn btn-soft" style="width:100%" id="is-cancel">Отмена</button>`);
  $("is-cancel").onclick = invSheetClose;
  document.querySelectorAll("[data-tr]").forEach(b => b.onclick = () => { invSheetClose(); if (b.dataset.tr === c.tier.key) return;
    cpost({action: "tier", id: c.id, tier: b.dataset.tr}).then(r => { toast(r.msg); if (r.ok) (after ? after(b.dataset.tr) : shopClient()); }).catch(e => toast(e.message)); });
}
function managerSheet(cur, onPick) {
  const list = (shopS.staff || []).filter(x => x.role && x.role !== "none");
  invSheet(`<h3>👤 Менеджер клиента</h3><div class="hint" style="font-size:12.5px;margin:-6px 0 10px">Менеджер видит всех своих клиентов в «Клиенты → Мои клиенты».</div>
    ${[[0, "— без менеджера —"], ...list.map(x => [x.id, x.name])].map(([v, t]) => `<button class="card row-btn${+v === +(cur || 0) ? " pick-on" : ""}" data-mg="${v}" style="padding:14px 16px !important">
      <span class="rt"><b style="font-size:15px">${esc(t)}</b></span>${+v === +(cur || 0) ? '<span class="ra">✓</span>' : ""}</button>`).join("")}
    <button class="btn btn-soft" style="width:100%" id="is-cancel">Отмена</button>`);
  $("is-cancel").onclick = invSheetClose;
  document.querySelectorAll("[data-mg]").forEach(b => b.onclick = () => { invSheetClose(); onPick(+b.dataset.mg); });
}
/* страна номера клиента: Узбекистан (по умолчанию), Казахстан, Киргизия, Таджикистан, Россия */
const PH_CC = [["uz", "🇺🇿", "998", 9, "Узбекистан"], ["kz", "🇰🇿", "7", 10, "Казахстан"], ["kg", "🇰🇬", "996", 9, "Киргизия"],
  ["tj", "🇹🇯", "992", 9, "Таджикистан"], ["ru", "🇷🇺", "7", 10, "Россия"]];
const phCC = p => { const d = String(p || "").replace(/\D/g, "");  // +7 6xx / 7xx — Казахстан, остальные +7 — Россия
  if (d.length === 11 && d[0] === "7") return /^7[67]/.test(d) ? "kz" : "ru";
  const x = PH_CC.find(c => c[2].length === 3 && d.length === 12 && d.startsWith(c[2])); return x ? x[0] : "uz"; };
/* флаги — картинками (на Windows флаги-эмодзи не показываются) */
const PH_SVG = {
  uz: '<rect width="30" height="20" fill="#fff"/><rect width="30" height="6.4" fill="#0099b5"/><rect y="13.6" width="30" height="6.4" fill="#1eb53a"/><rect y="6.1" width="30" height=".6" fill="#ce1126"/><rect y="13.3" width="30" height=".6" fill="#ce1126"/><circle cx="5.5" cy="3.2" r="2.2" fill="#fff"/><circle cx="6.4" cy="3.2" r="2" fill="#0099b5"/>',
  kz: '<rect width="30" height="20" fill="#00afca"/><circle cx="15" cy="9" r="3.6" fill="#fec50c"/><path d="M9 14.5q6 3 12 0" stroke="#fec50c" stroke-width="1.2" fill="none"/><rect x="2" y="2" width="1.3" height="16" fill="#fec50c" opacity=".85"/>',
  kg: '<rect width="30" height="20" fill="#e8112d"/><circle cx="15" cy="10" r="5.2" fill="#ffef00"/><circle cx="15" cy="10" r="2.9" fill="#e8112d"/><circle cx="15" cy="10" r="2.1" fill="#ffef00"/>',
  tj: '<rect width="30" height="20" fill="#fff"/><rect width="30" height="5.7" fill="#cc0000"/><rect y="14.3" width="30" height="5.7" fill="#006600"/><path d="M12.5 11.2h5l-.6-2.4-1.9 1-1.9-1z" fill="#f8c300"/><circle cx="15" cy="7.4" r=".7" fill="#f8c300"/>',
  ru: '<rect width="30" height="20" fill="#fff"/><rect y="6.67" width="30" height="6.67" fill="#0039a6"/><rect y="13.33" width="30" height="6.67" fill="#d52b1e"/>'};
const phFlagImg = k => `<svg class="ph-fl" viewBox="0 0 30 20" width="21" height="14">${PH_SVG[k] || ""}</svg>`;
const phFlag = p => { const k = phCC(p); return k === "uz" ? "" : phFlagImg(k); };
const CF = () => shopS.client_cf || {keys: [], opts: {}};
function cfPick(k, cur, onPick) {  // выбор значения поля клиента (город, тип магазина, чей клиент, тип оплаты)
  const [, t, ic] = CF().keys.find(x => x[0] === k) || [k, k, ""], list = CF().opts[k] || [];
  invSheet(`<h3>${ic} ${t}</h3>${list.length ? "" : `<div class="hint" style="font-size:13px;margin:-6px 0 10px">Список пуст — владелец добавляет значения в Настройки → «Поля клиента».</div>`}
    ${[["", "— не выбрано —"], ...list.map(v => [v, v])].concat(cur && !list.includes(cur) ? [[cur, cur]] : []).map(([v, tt]) => `<button class="card row-btn${v === (cur || "") ? " pick-on" : ""}" data-cfp="${esc(v)}" style="padding:14px 16px !important">
      <span class="rt"><b style="font-size:15px">${esc(tt)}</b></span>${v === (cur || "") ? '<span class="ra">✓</span>' : ""}</button>`).join("")}
    <button class="btn btn-soft" style="width:100%" id="is-cancel">Отмена</button>`);
  $("is-cancel").onclick = invSheetClose;
  document.querySelectorAll("[data-cfp]").forEach(b => b.onclick = () => { invSheetClose(); onPick(b.dataset.cfp); });
}
function clientEdit(c, opt, f) {
  c = c || {id: null}; opt = opt || {}; cfOpen = true;
  const CC = k => PH_CC.find(x => x[0] === k) || PH_CC[0];
  const loc = p => { const d = String(p || "").replace(/\D/g, ""), k = CC(phCC(d));
    return d.length === k[2].length + k[3] && d.startsWith(k[2]) ? d.slice(k[2].length) : d; };
  if (!f) { const nm = (c.name || "").trim(), i = nm.indexOf(" ");
    f = {first: i > 0 ? nm.slice(0, i) : nm, last: i > 0 ? nm.slice(i + 1).trim() : "", phone: loc(c.phone), phone2: loc(c.phone2),
      cc: phCC(c.phone), cc2: phCC(c.phone2),
      more: !!c.phone2, birth: c.birth || "", gender: c.gender || "", note: c.note || "", manager_id: c.manager_id || 0, cf: Object.assign({}, c.cf || {})}; }
  const fmt = (d, k) => { d = String(d || "").replace(/\D/g, ""); const n = CC(k)[3]; if (d.length > n) return "+" + d;
    return (n === 10 ? [d.slice(0, 3), d.slice(3, 6), d.slice(6, 8), d.slice(8, 10)] : [d.slice(0, 2), d.slice(2, 5), d.slice(5, 7), d.slice(7, 9)]).filter(Boolean).join(" "); };
  const full = (d, k) => { d = String(d || "").replace(/\D/g, ""); const x = CC(k); return d.length === x[3] ? "+" + x[2] + d : d ? "+" + d : ""; };
  const isNew = !c.id;
  window.scrollTo(0, 0);
  $("sh-title").textContent = isNew ? "Новый клиент" : "Данные клиента";
  const head = $("sh-head-btn"); head.style.visibility = "visible"; head.textContent = "‹";
  const back = () => { cfOpen = false; if (opt.sale) { cart.step = "client"; sellClient(); } else renderShop(); window.scrollTo(0, 0); };
  head.onclick = back;
  const ph = (id, v, k) => `<div class="nc-phone"><button type="button" class="nc-cc nc-ccb" id="${id}-cc" title="Страна">${phFlagImg(k)} +${CC(k)[2]} <span class="nc-ar">▾</span></button>
    <input id="${id}" inputmode="tel" value="${esc(fmt(v, k))}" placeholder="${CC(k)[3] === 10 ? "XXX XXX XX XX" : "(XX) XXX XX XX"}"></div>`;
  $("shop-body").innerHTML = `
    <div class="nc-cap">Основные</div>
    <div class="card nc-sec">
      <div class="nc-grid"><input id="nc-first" maxlength="40" value="${esc(f.first)}" placeholder="Имя *"><input id="nc-last" maxlength="40" value="${esc(f.last)}" placeholder="Фамилия"></div>
      ${ph("nc-phone", f.phone, f.cc)}
      ${f.more ? `<div class="nc-two">${ph("nc-phone2", f.phone2, f.cc2)}<button class="nc-x" id="nc-rm" aria-label="Убрать">✕</button></div>`
        : `<button class="nc-more" id="nc-more"><span>＋</span>Добавить ещё один номер</button>`}
    </div>
    ${CF().keys.length ? `<div class="nc-cap">О клиенте</div><div class="card nc-sec">${CF().keys.map(([k, t, ic]) => `<button class="nc-field" data-ncf="${k}">
      <span class="${f.cf[k] ? "" : "nc-ph"}">${ic} ${f.cf[k] ? `<span class="hint" style="font-size:13px">${t}:</span> ${esc(f.cf[k])}` : t + (k === "city" ? " <i>*</i>" : "")}</span><span class="nc-cal">▾</span></button>`).join("")}</div>` : ""}
    <div class="nc-cap">Дополнительно</div>
    <div class="card nc-sec">
      <button class="nc-field" id="nc-birth"><span class="${f.birth ? "" : "nc-ph"}">${f.birth ? birthText(f.birth) : "День рождения (необязательно)"}</span>
        <span class="nc-cal">${ERP_ICONS.cake}</span></button>
      <div class="seg nc-seg"><button data-g="m" class="${f.gender === "m" ? "on" : ""}">Мужчина</button><button data-g="f" class="${f.gender === "f" ? "on" : ""}">Женщина</button></div>
      ${f.id ? "" : `<textarea id="nc-note" rows="2" placeholder="Заметка: любит серебро, размер 17">${esc(f.note)}</textarea>`}
    </div>
    ${shopS.me.role === "owner" ? `<div class="nc-cap">Менеджер</div><div class="card nc-sec"><button class="nc-field" id="nc-mgr">
      <span class="${f.manager_id ? "" : "nc-ph"}">👤 ${f.manager_id ? esc(((shopS.staff || []).find(x => x.id === f.manager_id) || {}).name || "—") : "Менеджер (если не выбрать — продавец первой покупки)"}</span><span class="nc-cal">›</span></button></div>` : ""}
    <div class="bottom-bar"><button class="btn btn-soft" id="nc-cancel">Отменить</button><button class="btn btn-main" id="nc-save">Сохранить</button></div>`;
  const read = () => Object.assign(f, {first: $("nc-first").value.trim(), last: $("nc-last").value.trim(), phone: $("nc-phone").value.replace(/\D/g, ""),
    phone2: $("nc-phone2") ? $("nc-phone2").value.replace(/\D/g, "") : f.phone2, note: $("nc-note") ? $("nc-note").value : f.note});
  ["nc-phone", "nc-phone2"].forEach(id => { const el = $(id), ck = id === "nc-phone" ? "cc" : "cc2"; if (!el) return;
    el.oninput = () => { const d = el.value.replace(/\D/g, "").slice(0, 12); el.value = fmt(d, f[ck]); };
    $(id + "-cc").onclick = e => { e.preventDefault(); read(); const old = document.querySelector(".nc-ccm"); if (old) { old.remove(); return; }
      const m = document.createElement("div"); m.className = "nc-ccm";
      m.innerHTML = PH_CC.map(x => `<button type="button" data-ccp="${x[0]}" class="${x[0] === f[ck] ? "on" : ""}">${phFlagImg(x[0])}<span>${x[4]}</span><b>+${x[2]}</b></button>`).join("");
      $(id + "-cc").parentNode.appendChild(m);
      m.querySelectorAll("[data-ccp]").forEach(b => b.onclick = ev => { ev.preventDefault(); f[ck] = b.dataset.ccp; clientEdit(c, opt, f); setTimeout(() => $(id) && $(id).focus(), 50); });
      setTimeout(() => document.addEventListener("click", function cl(ev) { if (!ev.target.closest(".nc-ccm, .nc-ccb")) { m.remove(); } document.removeEventListener("click", cl); }), 0); }; });
  if ($("nc-more")) $("nc-more").onclick = () => { read(); f.more = true; clientEdit(c, opt, f); setTimeout(() => $("nc-phone2").focus(), 50); };
  if ($("nc-rm")) $("nc-rm").onclick = () => { read(); f.more = false; f.phone2 = ""; clientEdit(c, opt, f); };
  document.querySelectorAll("[data-g]").forEach(b => b.onclick = () => { f.gender = f.gender === b.dataset.g ? "" : b.dataset.g;
    document.querySelectorAll("[data-g]").forEach(x => x.classList.toggle("on", x.dataset.g === f.gender)); });
  $("nc-birth").onclick = () => { read(); wheelDate(f.birth, v => { f.birth = v; clientEdit(c, opt, f); }); };
  if ($("nc-mgr")) $("nc-mgr").onclick = () => { read(); managerSheet(f.manager_id, v => { f.manager_id = v; clientEdit(c, opt, f); }); };
  document.querySelectorAll("[data-ncf]").forEach(b => b.onclick = () => { read(); const k = b.dataset.ncf; cfPick(k, f.cf[k], v => { f.cf[k] = v; clientEdit(c, opt, f); }); });
  $("nc-cancel").onclick = back;
  $("nc-save").onclick = async () => {
    read();
    if (!f.first) return toast("Введите имя");
    const okLen = (d, k) => d.length === CC(k)[3] || (d.length > CC(k)[3] && d.length <= 12);
    if (!okLen(f.phone, f.cc)) return toast(`Введите номер полностью (${CC(f.cc)[4]}: ${CC(f.cc)[3]} цифр после +${CC(f.cc)[2]})`);
    if (f.more && f.phone2 && !okLen(f.phone2, f.cc2)) return toast("Второй номер введите полностью");
    if (!String(f.cf.city || "").trim()) return toast("Выберите город");
    const btn = $("nc-save"); btn.disabled = true;
    let r; try { r = await cpost({action: "save", id: c.id || null, name: [f.first, f.last].filter(Boolean).join(" "), phone: full(f.phone, f.cc),
      phone2: f.more ? full(f.phone2, f.cc2) : "", birth: f.birth, gender: f.gender, note: f.note, cf: f.cf,
      ...(shopS.me.role === "owner" && f.manager_id ? {manager_id: f.manager_id} : {})}); } catch (e) { btn.disabled = false; return toast(e.message); }
    btn.disabled = false; toast(r.msg);
    if (!r.ok && !(r.id && isNew)) return;  // ошибка; «уже есть» — просто откроем этого клиента
    cfOpen = false; csRecent = null;
    if (opt.sale) { let k; try { k = await api("/api/shop/client", {phone: full(f.phone, f.cc)}); } catch (e) { return toast(e.message); }
      cart.client = k; if (snum(cart.spend) > k.points) cart.spend = 0; cart.step = "details"; shopSell(); window.scrollTo(0, 0); return; }
    if (c.id) renderShop(); else openClient(r.id);
  };
}
/* --- карточка клиента (как в BILLZ): шапка с кнопками, вкладки, плитки; бонусы меняет владелец (или право «Менять бонусы») --- */
async function shopClient() {
  let c; try { c = await cpost({action: "get", id: shopCid}); } catch (e) { $("shop-body").innerHTML = `<div class="card empty">${esc(e.message)}</div>`; return; }
  if (shopSub !== "client") return;
  const P = shopS.me.perms, owner = shopS.me.role === "owner", canB = P.includes("bonus_edit"), canUnf = canB || P.includes("unfreeze");
  const tabs = [["dash", "Дашборд"], ["data", "Данные"], ["notes", "Заметки" + ((c.all_notes || c.notes || []).length ? " · " + (c.all_notes || c.notes).length : "")],
    ["hist", "История"], ["bonus", "Бонусы"], ["inst", "Рассрочки" + ((c.inst || []).length ? " · " + c.inst.length : "")], ["debt", "Долги" + (c.debt ? " · 1" : "")]];
  const IN = c.inst || [], inSum = IN.reduce((a, x) => a + x.amount, 0), inFrz = IN.filter(x => x.bst === "frozen").reduce((a, x) => a + x.bonus, 0);
  const plD = n => n % 10 === 1 && n % 100 !== 11 ? "договор" : [2, 3, 4].includes(n % 10) && ![12, 13, 14].includes(n % 100) ? "договора" : "договоров";
  if (!tabs.some(t => t[0] === cliTab)) cliTab = "dash";
  const kv = (k, v) => `<div class="kv"><span>${k}</span><b>${v}</b></div>`;
  const pen = id => `<button class="cc-pen" id="${id}" title="Изменить">${ERP_ICONS.note}</button>`;
  const tile = (t, v, opt = {}) => `<div class="card cc-tile${opt.acc ? " acc" : ""}${opt.click ? " click" : ""}" ${opt.click ? `id="${opt.click}"` : ""}>
      <div class="cc-t">${t}</div><div class="cc-v" ${opt.color ? `style="color:${opt.color}"` : ""}>${v}</div>${opt.sub ? `<div class="cc-s">${opt.sub}</div>` : ""}${opt.pen || ""}</div>`;
  const pct = c.loyalty_pct !== null && c.loyalty_pct !== undefined ? c.loyalty_pct : null;
  const frozenRows = () => (c.frozen_list || []).map(b => `<div class="sale"><div class="inv-top"><b>${b.contract ? "Договор №" + esc(b.contract) : "Продажа №" + b.sale_id}</b><b>${sm(b.amount)}</b></div>
      <div class="pmeta"><span>${b.sale_id ? "продажа №" + b.sale_id : "по договору"}</span><span style="${b.due ? "color:var(--green);font-weight:700" : ""}">${b.due ? "✅ срок наступил" : "❄︎ до"} ${b.until}</span></div>
      ${canUnf || canB ? `<div class="cc-fbtn">${canUnf ? (b.due ? `<button class="btn btn-main btn-sm" data-cunf="${b.id}">🔓 Разморозить</button>` : `<button class="btn btn-soft btn-sm" disabled style="opacity:.55;cursor:not-allowed">🔒 Разморозить с ${b.until}</button>`) : ""}
        ${canB ? `<button class="btn btn-soft btn-sm" data-cfa="${b.id}" data-am="${b.amount}">Изменить сумму</button><button class="btn btn-soft btn-sm cc-red" data-cfc="${b.id}" data-am="${b.amount}">Отменить</button>` : ""}</div>` : ""}</div>`).join("");
  let body = "";
  if (cliTab === "dash") body = `<div class="cc-two">
      <div class="card cc-box"><b>Статус и менеджер</b><div class="cc-pills">
        <button class="cc-pill tier-${c.tier.key}" id="cc-tier" disabled title="Статус меняется сам — по подписке на каналы Silver / Gold">${c.tier.emoji} ${esc(c.tier.title)}</button>
        <button class="cc-pill" id="cc-mgr" ${owner ? "" : "disabled"}>👤 ${c.manager ? esc(c.manager) : "менеджер не назначен"}</button></div></div>
      <div class="card cc-box"><b>Метки</b><div class="cc-pills">${(c.tags || []).map(t => `<span class="cc-pill off">${esc(t)}</span>`).join("") || '<span class="hint">нет</span>'}</div></div></div>
    <div class="cc-grid">
      ${tile("Баланс баллов", sm(c.points) + " UZS", {acc: 1, sub: "история ›", click: "cc-ptsh", pen: canB ? pen("cc-pts") : ""})}
      ${tile("Замороженный бонус", sm(c.frozen) + " UZS", {sub: (c.frozen_list || []).length ? c.frozen_list.length + " шт · ближайший до " + c.frozen_list[0].until : "нет", click: "cc-frz", pen: canB || canUnf ? pen("cc-frz-p") : ""})}
      ${tile("Процент баллов", (pct !== null ? pct : c.pct_default) + " %", {sub: pct !== null ? "свой процент клиента" : "как у всех", pen: canB ? pen("cc-pct") : ""})}
      ${tile("Сумма покупок", sm(c.total) + " UZS")}
      ${tile("Самая крупная покупка", sm(c.top) + " UZS")}
      ${tile("Средний чек", sm(c.avg) + " UZS")}
      ${tile("Кол-во визитов", c.count, {sub: c.last ? "последний " + c.last : ""})}
      ${tile("Рассрочки", sm(inSum) + " UZS", {sub: IN.length ? IN.length + " " + plD(IN.length) + (inFrz ? " · ❄︎ " + sm(inFrz) : "") : "нет — добавить ›", click: "cc-inst"})}
      ${tile("Долг", c.debt ? sm(c.debt) + " UZS" : "нет", {color: c.debt ? "var(--red)" : "", click: c.debt ? "cc-debt" : ""})}
      ${tile("В боте XUPING Bonus", c.in_bot ? "да" : "нет", {sub: c.first ? "первая покупка " + c.first : ""})}</div>
    ${canB ? `<button class="btn btn-soft" style="width:100%;margin-top:4px" id="cc-bfix">🧊 Исправить бонус</button>` : ""}`;
  if (cliTab === "data") body = `<div class="card">${kv("Имя", esc(c.name || "—"))}${kv("Телефон", phFlag(c.phone) + esc(c.phone))}${c.phone2 ? kv("Второй номер", phFlag(c.phone2) + esc(c.phone2)) : ""}${c.gender ? kv("Пол", c.gender === "f" ? "Женщина" : "Мужчина") : ""}${kv("Дата рождения", c.birth ? "🎂 " + birthText(c.birth) : '<span style="color:var(--red)">не указана</span>')}${CF().keys.map(([k, t, ic]) => kv(ic + " " + t, (c.cf || {})[k] ? esc(c.cf[k]) : '<span class="hint">—</span>')).join("")}${kv("Клиент с", c.since || "—")}${kv("Статус", esc(c.tier.title))}${kv("Менеджер", esc(c.manager || "—"))}${kv("В боте XUPING Bonus", c.in_bot ? '<span style="color:var(--green)">да</span>' : "нет")}${owner ? kv("XUPING Bonus из ERP (пробно)", `<label class="sw"><input type="checkbox" id="cc-trial" ${c.erp_trial ? "checked" : ""}><span></span></label>`) : ""}</div>`;
  if (cliTab === "hist") {
    const payT = h => (h.pays || []).filter(pp => pp.amount).map(pp => pp.title);
    const allPay = [...new Set((c.history || []).flatMap(payT))];  // Карта, Наличные, Uzum Nasiya, Anor, IMANUM, Alif …
    if (cliPayF && !allPay.includes(cliPayF)) cliPayF = "";
    const H = (c.history || []).filter(h => !cliPayF || payT(h).includes(cliPayF)), key = h => h.src + ":" + h.id;
    const payChips = allPay.length > 1 ? `<div class="chips" id="ch-payf">
      ${["", ...allPay].map(t => `<button class="${cliPayF === t ? "on" : ""}" data-chpay="${esc(t)}">${t ? esc(t) : "Все оплаты"}</button>`).join("")}</div>` : "";
    const typ = h => h.status === "return" ? "Возврат" : h.status === "exchange" ? "Обмен" : "Продажа";
    const amt = h => `<b style="${h.status === "return" ? "color:var(--red)" : ""}">${h.status === "return" ? "−" : ""}${sm(h.amount)}</b>`;
    const tag = h => h.src !== "erp" ? '<span class="pill" style="font-size:11px;padding:2px 7px">BILLZ</span>' : "";
    const det = h => `<div class="ch-det">
        ${h.items.length ? `<div class="ch-items">${h.items.map(it => `<div><span>${esc(it.name || "Товар")}${it.sku ? ` <i>${esc(it.sku)}</i>` : ""}</span>
          <b>${sm(it.price)}${it.qty !== 1 ? " × " + sm(it.qty) : ""}</b></div>`).join("")}</div>` : `<div class="hint" style="font-size:12.5px">${h.units ? sm(h.units) + " ед. товара" : "Товары не указаны"}${h.src === "billz" ? " · список товаров появится после «Перенос из BILLZ → Скачать»" : ""}</div>`}
        <div class="ch-kv">${h.pays.map(pp => `<span>${esc(pp.title)}: <b>${sm(pp.amount)}</b></span>`).join("")}
          ${h.discount ? `<span>Скидка: <b>${sm(h.discount)}</b></span>` : ""}${h.loyalty ? `<span>Баллы: <b>+${sm(h.loyalty)}</b></span>` : ""}
          ${h.bonus ? `<span>Бонус: <b>${sm(h.bonus)}</b></span>` : ""}${h.debt ? `<span style="color:var(--red)">В долг: <b>${sm(h.debt)}</b></span>` : ""}
          ${h.contract ? `<span>Договор: <b>${esc(h.contract)}</b></span>` : ""}</div>
        <div class="ch-kv"><span>Магазин: <b>${esc(h.point || "—")}</b></span><span>Продавец: <b>${esc(h.seller || "—")}</b></span></div>
        ${h.note ? `<div class="hint" style="font-size:12.5px;margin-top:4px">${esc(h.note)}</div>` : ""}
        <div class="cc-fbtn">${h.token ? `<button class="btn btn-soft btn-sm" data-chk="${esc(h.token)}">Чек</button>` : ""}
          ${h.src === "erp" && h.status === "ok" && P.includes("delete") ? `<button class="btn btn-soft btn-sm cc-red" data-sdel="${h.id}" data-am="${h.amount}">Удалить продажу</button>` : ""}</div></div>`;
    const sum = `<div class="cc-grid" style="grid-template-columns:repeat(auto-fill,minmax(170px,1fr))">${tile("Покупок", c.count)}${tile("На сумму", sm(c.total) + " UZS")}
      ${tile("Возвратов", c.returns && c.returns.n ? c.returns.n : "нет", {sub: c.returns && c.returns.n ? "на " + sm(c.returns.sum) + " UZS" : "", color: c.returns && c.returns.n ? "var(--red)" : ""})}</div>
      ${c.billz_n ? `<div class="hint" style="font-size:12.5px;margin:-4px 4px 10px">Покупки с меткой BILLZ — из BILLZ, ещё не перенесены в ERP.</div>` : ""}`;
    body = sum + payChips + (!H.length ? `<div class="card empty">${cliPayF ? "Покупок с оплатой «" + esc(cliPayF) + "» нет" : "Покупок пока нет"}</div>` : isDesk()
      ? `<div class="card dk-wrap"><table class="dk-tbl ch-tbl"><thead><tr><th>Дата</th><th>№</th><th>Магазин</th><th>Продавец</th><th>Оплата</th><th>Товары</th><th class="r">Сумма</th></tr></thead>
        <tbody>${H.map(h => `<tr data-ch="${esc(key(h))}" class="${cliOpenH === key(h) ? "on" : ""}"><td style="white-space:nowrap">${h.date} <span class="hint">${h.time}</span></td>
          <td style="white-space:nowrap">${typ(h)} ${esc(String(h.id))} ${tag(h)}</td><td>${esc(h.point || "—")}</td><td>${esc(h.seller || "—")}</td><td>${esc(payT(h).join(", ") || "—")}</td>
          <td class="hint">${h.items.length ? esc(h.items.map(i => i.name).join(", ")).slice(0, 80) : h.units ? sm(h.units) + " ед." : "—"}</td><td class="r">${amt(h)}</td></tr>
          ${cliOpenH === key(h) ? `<tr class="ch-open"><td colspan="7">${det(h)}</td></tr>` : ""}`).join("")}</tbody></table></div>`
      : `<div class="card" style="padding:4px 16px">${H.map(h => `<div class="tx" data-ch="${esc(key(h))}">
        <div class="inv-top"><span class="tx-a" style="${h.status === "return" ? "color:var(--red)" : ""}">${typ(h)} №${esc(String(h.id))} ${tag(h)}</span>${amt(h)}</div>
        <div class="inv-top" style="margin-top:4px"><span class="hint" style="font-size:13px">${h.date} ${h.time}</span><span class="hint" style="font-size:12.5px">${esc(h.point || "")}</span></div>
        ${payT(h).length ? `<div class="hint" style="font-size:12.5px;margin-top:2px">💳 ${esc(payT(h).join(", "))}</div>` : ""}
        ${cliOpenH === key(h) ? det(h) : ""}</div>`).join("")}</div>`);
  }
  if (cliTab === "notes") body = `<div class="card"><textarea id="cn-text" rows="3" maxlength="1000" placeholder="Новая заметка: размер 17, любит серебро, звонить после 18:00" style="margin:0 0 10px"></textarea>
      <button class="btn btn-main" style="width:100%" id="cn-add">Добавить заметку</button></div>
    ${(c.all_notes || c.notes || []).length ? `<div class="cn-list">${(c.all_notes || c.notes).map(n => n.sale ? `<div class="cn-note cn-sale">
      <button class="cn-tag" data-cns="${esc(n.src + ":" + n.sale_id)}">${n.status === "return" ? "Заметка возврата" : "Заметка продажи"} №${esc(n.sale_id)}${n.src !== "erp" ? " · BILLZ" : ""} ›</button>
      <div class="cn-t">${esc(n.text)}</div>
      <div class="cn-m"><span>${esc(n.date)}${n.time && n.time !== "00:00" ? " " + esc(n.time) : ""}${n.point ? " · " + esc(n.point) : ""}${n.seller ? " · " + esc(n.seller) : ""}</span></div></div>`
    : `<div class="cn-note"><div class="cn-t">${esc(n.text)}</div>
      <div class="cn-m"><span>${esc(n.date)}${n.time && n.time !== "00:00" ? " " + esc(n.time) : ""}${n.by ? " · " + esc(n.by) : ""}${n.billz ? " · BILLZ" : ""}</span>
        ${n.by_uid === shopS.me.id || owner ? `<button class="cn-del" data-cnd="${n.id}">Удалить</button>` : ""}</div></div>`).join("")}</div>`
      : `<div class="card empty">Заметок пока нет</div>`}`;
  if (cliTab === "bonus") body = `<div class="cc-grid">
      ${tile("Баланс баллов", sm(c.points) + " UZS", {acc: 1, sub: "история ›", click: "cc-ptsh", pen: canB ? pen("cc-pts") : ""})}
      ${tile("Замороженный бонус", sm(c.frozen) + " UZS", {sub: (c.frozen_list || []).length + " шт"})}
      ${tile("Процент баллов", (pct !== null ? pct : c.pct_default) + " %", {sub: pct !== null ? "свой процент клиента" : "как у всех", pen: canB ? pen("cc-pct") : ""})}</div>
    ${canB ? `<button class="btn btn-main" style="width:100%;margin:0 0 12px" id="cc-bfix">🧊 Исправить бонус</button>` : ""}
    ${(c.frozen_list || []).length ? `<div class="tx-date"><span>❄︎ Замороженные бонусы</span><span class="hint" style="font-size:13px">${sm(c.frozen)}</span></div>
      <div class="card" style="padding:4px 16px">${frozenRows()}</div>` : ""}
    <div class="tx-date"><span>История бонусов</span><span class="hint" style="font-size:13px">${(c.bonus_hist || []).length}</span></div>
    <div class="card" style="padding:4px 16px">${(c.bonus_hist || []).length ? c.bonus_hist.map(h => `<div class="sale"><div class="inv-top"><b>${esc(h.title)}</b>
        ${h.amount !== null ? `<b style="color:${h.amount >= 0 ? "var(--green)" : "var(--red)"}">${h.amount >= 0 ? "+" : ""}${sm(h.amount)}</b>` : ""}</div>
      <div class="pmeta"><span>${h.date} ${h.time}${h.sale_id ? " · продажа №" + h.sale_id : ""}${h.by ? " · " + esc(h.by) : ""}</span></div>
      ${h.note ? `<div class="hint" style="font-size:12.5px;margin-top:3px">${esc(h.note)}</div>` : ""}</div>`).join("") : '<div class="empty">Движений пока нет</div>'}</div>`;
  if (cliTab === "inst") body = `<div class="cc-grid" style="grid-template-columns:repeat(auto-fill,minmax(170px,1fr))">
      ${tile("Рассрочки", sm(inSum) + " UZS", {acc: 1, sub: IN.length + " " + plD(IN.length)})}
      ${tile("Замороженный бонус", sm(inFrz) + " UZS", {sub: "станет баллами в срок"})}</div>
    ${P.includes("sell") ? `<button class="btn btn-main" style="width:100%;margin:0 0 12px" id="cc-inst-add">➕ Добавить рассрочку вручную</button>` : ""}
    ${IN.length ? `<div class="cc-inst">${IN.map(x => `<div class="card cc-ic">
      <div class="inv-top"><b>📄 ${x.contract ? "Договор №" + esc(x.contract) : '<span class="hint">Без номера договора</span>'}</b><b>${sm(x.amount)} UZS</b></div>
      <div class="pmeta"><span>${esc(x.date)} · ${esc(x.pay)}</span><span>продажа №${x.id}</span></div>
      <div class="pmeta"><span>🧑‍💼 ${esc(x.seller || "—")}</span><span style="${x.bst === "frozen" ? "color:#60a5fa" : x.bonus ? "color:var(--green)" : ""}">${!x.bonus ? "без бонуса"
        : x.bst === "frozen" ? "❄︎ " + sm(x.bonus) + " до " + esc(x.until) : x.bst === "given" ? "🎁 " + sm(x.bonus) + " — выдан" : x.bst === "cancelled" ? "отменён" : "✅ " + sm(x.bonus) + " — в баллах"}</span></div>
      <div class="ic-tg"><button data-ixe="${x.id}" ${owner ? "" : "disabled"}>🔁 Обмены: ${x.ext ? "осталось " + (x.ext - x.exu) + " из " + x.ext : "нет"}</button>
        <button data-ibg="${x.id}" class="${x.bgot ? "ok" : ""}" ${owner ? "" : "disabled"}>${x.bgot ? "✅ Бонус получен" : "☐ Бонус получен"}</button></div>
      ${owner ? `<div class="ic-tg"><button data-ifz="${x.id}" ${x.bst === "released" ? "disabled" : ""}>❄︎ ${x.bonus && x.bst !== "cancelled" ? "Бонус: изменить" : "Добавить бонус"}</button>
        <button data-icn="${x.id}">📄 ${x.contract ? "Номер договора" : "Указать договор"}</button></div>` : ""}</div>`).join("")}</div>`
      : `<div class="card empty">Рассрочек пока нет</div>`}`;
  if (cliTab === "debt") body = (c.debts.length ? `<div class="card" style="padding:4px 16px">${c.debts.map(debtRow).join("")}</div>` : `<div class="card empty">Долгов нет</div>`)
    + (c.pays.length ? `<div class="tx-date"><span>Погашения</span><span class="hint" style="font-size:13px">${sm(c.pays.reduce((a, x) => a + x.amount, 0))}</span></div>
      <div class="card" style="padding:4px 16px">${c.pays.map(p => `<div class="sale"><div class="inv-top"><b>${p.date} ${p.time}</b><b style="color:var(--green)">+${sm(p.amount)}</b></div>
        <div class="pmeta"><span>продажа №${p.sale_id} · ${esc(p.type)}</span><span>${esc(p.by)}</span></div></div>`).join("")}</div>` : "");
  const canEdit = P.includes("sell") || P.includes("settings");
  $("sh-title").textContent = "Карточка клиента";
  $("shop-body").innerHTML = `<div class="cc-head"><div class="cl-ava">${esc((c.name || "?").trim().slice(0, 1).toUpperCase())}</div>
      <div class="cc-hn"><b>${esc(c.name || "Без имени")}</b><span>${phFlag(c.phone)}${esc(c.phone)} · добавлен ${esc(c.added || c.since || "—")}${c.hidden ? " · скрыт" : ""}</span></div>
      <div class="cc-hb">${owner ? `<button class="btn btn-soft cc-red" id="cc-del">Удалить</button>` : ""}
        ${c.debt && P.includes("debts") ? `<button class="btn btn-soft" id="cc-repay">Погасить долг · ${sm(c.debt)}</button>` : ""}
        ${canEdit ? `<button class="btn btn-main" id="cc-edit">Редактировать</button>` : ""}</div></div>
    <div class="seg cc-tabs">${tabs.map(([k, t]) => `<button data-ct="${k}" class="${cliTab === k ? "on" : ""}">${t}</button>`).join("")}</div>` + body;
  document.querySelectorAll("[data-ct]").forEach(b => b.onclick = () => { cliTab = b.dataset.ct; shopClient(); });
  if ($("cc-edit")) $("cc-edit").onclick = () => clientForm(c);
  if ($("cc-del")) $("cc-del").onclick = () => tg.showConfirm(`Удалить клиента «${c.name || c.phone}»? Если у него есть продажи — он только скроется из списка.`, ok => ok &&
    cpost({action: "delete", id: c.id}).then(r => { toast(r.msg); if (r.ok) { shopSub = shopSubPrev || "clients"; shopSubPrev = null; renderShop(); } }).catch(e => toast(e.message)));
  if ($("cn-add")) $("cn-add").onclick = () => { const t = $("cn-text").value.trim(); if (!t) return toast("Напишите заметку");
    cpost({action: "note_add", id: c.id, text: t}).then(r => { toast(r.msg); if (r.ok) shopClient(); }).catch(e => toast(e.message)); };
  if ($("cc-trial")) $("cc-trial").onchange = e => cpost({action: "trial", id: c.id, on: e.target.checked})
    .then(r => { toast(r.msg); if (!r.ok) e.target.checked = !e.target.checked; }).catch(x => { toast(x.message); e.target.checked = !e.target.checked; });
  document.querySelectorAll("[data-cns]").forEach(b => b.onclick = () => {  // заметка продажи → открыть эту продажу в «Истории»
    const k = b.dataset.cns; cliTab = "hist"; cliPayF = ""; cliOpenH = k;
    shopClient().then(() => { const el = [...document.querySelectorAll("[data-ch]")].find(x => x.dataset.ch === k); if (el) el.scrollIntoView({block: "center", behavior: "smooth"}); }); });
  document.querySelectorAll("[data-cnd]").forEach(b => b.onclick = () => tg.showConfirm("Удалить заметку?", ok => ok &&
    cpost({action: "note_del", nid: +b.dataset.cnd}).then(r => { toast(r.msg); if (r.ok) shopClient(); }).catch(e => toast(e.message))));
  if ($("cc-mgr") && owner) $("cc-mgr").onclick = () => managerSheet(c.manager_id, v =>
    cpost({action: "save", id: c.id, name: c.name, phone: c.phone, phone2: c.phone2, birth: c.birth, gender: c.gender, note: c.note, manager_id: v})
      .then(r => { toast(r.ok ? "Менеджер сохранён" : r.msg); if (r.ok) shopClient(); }).catch(e => toast(e.message)));
  if ($("cc-pts")) $("cc-pts").onclick = e => { e.stopPropagation(); pointsSheet(c); };
  if ($("cc-ptsh")) $("cc-ptsh").onclick = () => ptsHistSheet(c);
  if ($("cc-pct")) $("cc-pct").onclick = () => pctSheet(c);
  ["cc-frz", "cc-frz-p"].forEach(id => { if ($(id)) $(id).onclick = e => { e.stopPropagation(); cliTab = "bonus"; shopClient(); }; });
  if ($("cc-debt")) $("cc-debt").onclick = () => { cliTab = "debt"; shopClient(); };
  if ($("cc-inst")) $("cc-inst").onclick = () => { cliTab = "inst"; shopClient(); };
  if ($("cc-inst-add")) $("cc-inst-add").onclick = () => instSheet(c);
  document.querySelectorAll("[data-ibg]").forEach(b => b.onclick = async () => {
    const x = (c.inst || []).find(i => i.id === +b.dataset.ibg); if (!x) return;
    const on = !x.bgot, ok = await new Promise(res => tg.showConfirm(on ? `Отметить «Бонус получен» по договору ${x.contract || "№" + x.id}?${x.bst === "frozen" ? " Замороженный бонус не перейдёт в баллы." : ""}` : "Снять отметку «Бонус получен»?", res));
    if (!ok) return;
    try { const r = await cpost({action: "inst_bonus", sale_id: x.id, on}); toast(r.msg); if (r.ok) shopClient(); } catch (e) { toast(e.message); }
  });
  document.querySelectorAll("[data-ifz]").forEach(b => b.onclick = () => {
    const x = (c.inst || []).find(i => i.id === +b.dataset.ifz); if (!x) return;
    const has = x.bonus && x.bst !== "cancelled", pct = c.bonus_pct_default || 29, def = Math.round(x.amount * pct / 100);
    invSheet(`<h3>❄︎ Замороженный бонус · ${x.contract ? "договор №" + esc(x.contract) : "продажа №" + x.id}</h3>
      <div class="hint" style="font-size:13px;margin-bottom:8px">Сумма договора ${sm(x.amount)} UZS. Бонус заморожен на 210 дней от даты продажи (${esc(x.date)}), потом сам станет баллами.${x.bst === "given" ? " Отмечено «Бонус получен» — в баллы не перейдёт." : ""}</div>
      <div class="f-lbl">Сумма бонуса</div><input id="fz-a" inputmode="numeric" value="${has ? sm(x.bonus) : ""}" placeholder="пусто — ${pct}% = ${sm(def)}">
      ${has ? `<button class="btn btn-soft cc-red" style="width:100%;margin:6px 0 4px" id="fz-del">Убрать бонус</button>` : ""}${sheetBtns("Сохранить")}`);
    const send = amount => cpost({action: "inst_frozen", sale_id: x.id, amount}).then(r => { toast(r.msg); if (r.ok) { invSheetClose(); shopClient(); } }).catch(e => toast(e.message));
    $("is-cancel").onclick = invSheetClose;
    $("is-ok").onclick = () => { const v = $("fz-a").value.trim(), a = v === "" ? def : snum(v); if (!a) return toast("Введите сумму или нажмите «Убрать бонус»"); send(a); };
    if ($("fz-del")) $("fz-del").onclick = () => tg.showConfirm("Убрать замороженный бонус у этого договора?", ok => ok && send(0));
  });
  document.querySelectorAll("[data-icn]").forEach(b => b.onclick = () => {
    const x = (c.inst || []).find(i => i.id === +b.dataset.icn); if (!x) return;
    invSheet(`<h3>📄 Номер договора · продажа №${x.id}</h3><div class="f-lbl">Номер договора</div><input id="cn-v" maxlength="40" autocomplete="off" value="${esc(x.contract || "")}" placeholder="например 128834">${sheetBtns("Сохранить")}`);
    $("is-cancel").onclick = invSheetClose;
    $("is-ok").onclick = () => cpost({action: "inst_contract", sale_id: x.id, contract: $("cn-v").value.trim()}).then(r => { toast(r.msg); if (r.ok) { invSheetClose(); shopClient(); } }).catch(e => toast(e.message));
  });
  document.querySelectorAll("[data-ixe]").forEach(b => b.onclick = () => {
    const x = (c.inst || []).find(i => i.id === +b.dataset.ixe); if (!x) return;
    let tot = x.ext || 0, used = x.exu || 0;
    invSheet(`<h3>🔁 Обмены · ${x.contract ? "договор №" + esc(x.contract) : "продажа №" + x.id}</h3>
      <div class="f-lbl">Обменов всего</div><div id="ex-t"></div><div class="f-lbl" style="margin-top:12px">Использовано</div><div id="ex-u"></div>
      <div class="hint" style="font-size:12.5px;margin:10px 0 12px">Клиент обменивает в дни обмена (Настройки → «Дни обмена»): в кабинете берёт QR-код, продавец сканирует (Клиенты → «🔁 Обмен по QR»).</div>${sheetBtns("Сохранить")}`);
    const draw = () => { $("ex-t").innerHTML = exnChips("ex-tc", tot); $("ex-u").innerHTML = exnChips("ex-uc", used, tot);
      exnBind("ex-tc", n => { tot = n; if (used > tot) used = tot; draw(); }); exnBind("ex-uc", n => { used = n; draw(); }); };
    draw();
    $("is-cancel").onclick = invSheetClose;
    $("is-ok").onclick = async () => { try { const r = await cpost({action: "inst_exch", sale_id: x.id, total: tot, used}); toast(r.msg); if (r.ok) { invSheetClose(); shopClient(); } } catch (e) { toast(e.message); } };
  });
  document.querySelectorAll("[data-cunf]").forEach(b => b.onclick = () => tg.showConfirm("Разморозить бонус и перевести в активные баллы клиента? Клиенту придёт сообщение.", ok => ok &&
    api("/api/shop/unfreeze", {id: +b.dataset.cunf}).then(r => { toast(r.msg); if (r.ok) { shopClient(); loadShop(true); } }).catch(e => toast(e.message))));
  if ($("cc-bfix")) $("cc-bfix").onclick = () => bfixSheet(c);
  document.querySelectorAll("[data-cfa]").forEach(b => b.onclick = () => amountSheet("Замороженный бонус", "Новая сумма бонуса", +b.dataset.am, (v, why) =>
    cpost({action: "frozen", bonus_id: +b.dataset.cfa, op: "amount", amount: v, reason: why})));
  document.querySelectorAll("[data-cfc]").forEach(b => b.onclick = () => tg.showConfirm(`Отменить замороженный бонус ${sm(+b.dataset.am)}? Клиент его не получит.`, ok => ok &&
    cpost({action: "frozen", bonus_id: +b.dataset.cfc, op: "cancel"}).then(r => { toast(r.msg); if (r.ok) shopClient(); }).catch(e => toast(e.message))));
  document.querySelectorAll("[data-sdel]").forEach(b => b.onclick = e => { e.stopPropagation(); saleDelete(+b.dataset.sdel, +b.dataset.am, shopClient); });
  document.querySelectorAll("[data-chpay]").forEach(b => b.onclick = () => { cliPayF = b.dataset.chpay; cliOpenH = null; shopClient(); });
  document.querySelectorAll("[data-ch]").forEach(b => b.onclick = e => { if (e.target.closest("button")) return; cliOpenH = cliOpenH === b.dataset.ch ? null : b.dataset.ch; shopClient(); });
  if ($("cc-repay")) $("cc-repay").onclick = () => repaySheet({client_id: c.id, left: c.debt, title: c.name || c.phone}, shopClient);
  bindDebtRows(shopClient);
  document.querySelectorAll("[data-chk]").forEach(b => b.onclick = e => { e.stopPropagation(); const u = location.origin + "/check/" + b.dataset.chk;
    try { if (window.RadiApp && window.RadiApp.openExternal) return window.RadiApp.openExternal(u); } catch (e) {}
    try { if (tg.openLink) return tg.openLink(u); } catch (e) {} window.open(u, "_blank"); });
}
/* сумма + причина (баланс, замороженный бонус) */
/* «Баланс баллов» → история: начисления (+, зелёным) и списания (−, красным), фильтр Все / Начисления / Списания */
function ptsHistSheet(c, f = "all") {
  const all = (c.bonus_hist || []).filter(h => h.amount !== null && h.amount !== 0);
  const L = all.filter(h => f === "all" || (f === "in" ? h.amount > 0 : h.amount < 0));
  const sIn = all.filter(h => h.amount > 0).reduce((a, h) => a + h.amount, 0), sOut = all.filter(h => h.amount < 0).reduce((a, h) => a + h.amount, 0);
  invSheet(`<h3>⭐ Баллы · ${esc(c.name || c.phone)}</h3>
    <div class="hint" style="font-size:13px;margin:-6px 0 10px">Баланс <b>${sm(c.points)} UZS</b> · начислено <b style="color:var(--green)">+${sm(sIn)}</b> · списано <b style="color:var(--red)">${sm(sOut)}</b></div>
    <div class="seg" style="margin:0 0 10px">${[["all", "Все"], ["in", "Начисления"], ["out", "Списания"]].map(([k, t]) => `<button data-phf="${k}" class="${k === f ? "on" : ""}">${t}</button>`).join("")}</div>
    <div style="max-height:58vh;overflow:auto">${L.length ? L.map(h => `<div class="sale"><div class="inv-top"><b>${esc(h.title)}</b>
      <b style="color:${h.amount > 0 ? "var(--green)" : "var(--red)"}">${h.amount > 0 ? "+" : "−"}${sm(Math.abs(h.amount))}</b></div>
      <div class="pmeta"><span>${h.date} ${h.time}${h.sale_id ? " · продажа №" + h.sale_id : ""}${h.by ? " · " + esc(h.by) : ""}</span></div>
      ${h.note ? `<div class="hint" style="font-size:12.5px;margin-top:3px">${esc(h.note)}</div>` : ""}</div>`).join("") : '<div class="empty">Движений нет</div>'}</div>
    <button class="btn btn-soft" style="width:100%;margin-top:12px" id="phs-x">Закрыть</button>`);
  document.querySelectorAll("[data-phf]").forEach(b => b.onclick = () => ptsHistSheet(c, b.dataset.phf));
  $("phs-x").onclick = invSheetClose;
}
/* «Рассрочки» → «➕ Добавить вручную»: договор, сумма, способ, дата (задним числом — право backdate), продавец; бонус пусто = 29% */
/* обмены по договору: 0–4 (max — не больше этого) */
function exnChips(id, val, max) { return `<div class="exn" id="${id}">${[0, 1, 2, 3, 4].filter(n => max === undefined || n <= max).map(n => `<button type="button" data-n="${n}" class="${n === val ? "on" : ""}">${n}</button>`).join("")}</div>`; }
function exnBind(id, cb) { const el = $(id); if (!el) return; el.querySelectorAll("button").forEach(b => b.onclick = () => { el.querySelectorAll("button").forEach(x => x.classList.toggle("on", x === b)); cb(+b.dataset.n); }); }
/* «🔁 Обмен по QR»: продавец сканирует QR-код клиента (Telegram / камера) или вводит 6 цифр */
function exchScan() {
  invSheet(`<h3>🔁 Обмен по QR</h3><div class="hint" style="font-size:13px;margin-bottom:10px">Клиент в день обмена (Настройки → «Дни обмена») открывает в кабинете «🔁 Обмен» и показывает QR-код. Отсканируйте его или введите 6 цифр под кодом.</div>
    <button class="btn btn-main" style="width:100%" id="xs-scan">📷 Сканировать QR</button><video id="xs-v" playsinline muted style="display:none;width:100%;border-radius:12px;margin-top:10px"></video>
    <div class="f-lbl" style="margin-top:12px">Или код</div><input id="xs-c" inputmode="numeric" maxlength="12" placeholder="6 цифр" autocomplete="off">
    <div id="xs-r"></div>${sheetBtns("Проверить")}`);
  let stream = null;
  const kv = (k, v) => `<div class="kv"><span>${k}</span><b>${v}</b></div>`;
  const stop = () => { if (stream) { stream.getTracks().forEach(t => t.stop()); stream = null; } if ($("xs-v")) $("xs-v").style.display = "none"; };
  const show = async code => {
    stop(); if ($("xs-c")) $("xs-c").value = code;
    try { const r = await cpost({action: "exch_check", code}); const i = r.info;
      if (!i) { $("xs-r").innerHTML = `<div class="card" style="color:var(--red);margin-top:10px">${esc(r.msg)}</div>`; return; }
      const st = i.status === "done" ? `<b style="color:var(--green)">✅ Обмен уже выполнен${i.done_at ? " в " + esc(i.done_at) : ""}${i.done_by ? " · " + esc(i.done_by) : ""}</b>`
        : i.status === "expired" ? `<b style="color:var(--red)">⛔ ${esc(r.msg)}</b>` : `<b style="color:var(--green)">🟢 Действует сегодня</b>`;
      $("xs-r").innerHTML = `<div class="card" style="margin-top:10px">${kv("Клиент", esc(i.name || "—"))}${kv("Телефон", esc(i.phone))}${kv("Договор", i.contract ? "№" + esc(i.contract) : "продажа №" + i.sale_id)}
        ${kv("Покупка", esc(i.sdate.split("-").reverse().join(".")) + " · " + sm(i.amount))}${kv("Обмен", `№${i.n} из ${i.total}`)}<div style="margin-top:8px">${st}</div>
        ${i.status === "open" ? `<button class="btn btn-main" style="width:100%;margin-top:12px" id="xs-done">✅ Обмен выполнен</button>` : ""}</div>`;
      if ($("xs-done")) $("xs-done").onclick = async () => { const r2 = await cpost({action: "exch_done", xid: i.id}); toast(r2.msg); if (r2.ok) show(code); };
    } catch (e) { toast(e.message); }
  };
  $("xs-scan").onclick = async () => {
    if (tg.showScanQrPopup && tg.platform && tg.platform !== "unknown") {
      try { tg.showScanQrPopup({text: "QR-код обмена клиента"}, t => { const m = String(t || "").match(/\d{6}/); if (m) { tg.closeScanQrPopup(); show(m[0]); return true; } }); return; } catch (e) { /* дальше — камера */ }
    }
    if (!("BarcodeDetector" in window) || !navigator.mediaDevices) return toast("Сканер недоступен — введите 6 цифр под QR-кодом");
    try { stream = await navigator.mediaDevices.getUserMedia({video: {facingMode: "environment"}}); } catch (e) { return toast("Нет доступа к камере — введите код"); }
    const v = $("xs-v"); v.srcObject = stream; v.style.display = "block"; await v.play();
    const det = new BarcodeDetector({formats: ["qr_code"]});
    const loop = async () => { if (!stream) return; try { const f = await det.detect(v); const m = f.length && String(f[0].rawValue).match(/\d{6}/); if (m) return show(m[0]); } catch (e) { /* ещё кадр */ } setTimeout(loop, 250); };
    loop();
  };
  $("is-cancel").onclick = () => { stop(); invSheetClose(); };
  $("is-ok").onclick = () => { const v = $("xs-c").value.replace(/\D/g, ""); if (v.length < 6) return toast("Введите 6 цифр"); show(v); };
}
function instSheet(c) {
  const types = shopS.pay_types.filter(t => t.active && t.kind === "nasiya"), pctD = c.bonus_pct_default || 29;
  if (!types.length) return toast("Нет типа оплаты рассрочкой (Настройки → Типы оплат)");
  const bd = shopS.me.perms.includes("backdate");
  invSheet(`<h3>📄 Рассрочка · ${esc(c.name || c.phone)}</h3>
    <div class="f-lbl">Номер договора</div><input id="ia-c" autocomplete="off" maxlength="40" placeholder="например 128834">
    <div class="f-lbl">Сумма рассрочки</div><input id="ia-a" inputmode="numeric" placeholder="0">
    <div class="f-lbl">Способ</div><select id="ia-p">${types.map(t => `<option value="${t.id}">${esc(t.title)}</option>`).join("")}</select>
    ${bd ? `<div class="f-lbl">Дата продажи</div><input id="ia-d" type="date" max="${todayISO()}" value="${todayISO()}">` : ""}
    <div class="f-lbl">Продавец</div><select id="ia-s"><option value="">— выберите —</option>${shopS.sellers.map(x => `<option value="${x.id}">${esc(x.name)}</option>`).join("")}</select>
    <div class="f-lbl">Замороженный бонус</div><input id="ia-b" inputmode="numeric" placeholder="пусто — ${pctD}% от суммы">
    <div class="hint" id="ia-h" style="font-size:12.5px;margin:-4px 0 12px">Станет баллами клиента через 210 дней от даты продажи</div>
    <div class="f-lbl">🔁 Обменов по договору</div>${exnChips("ia-x", 0)}
    <label style="display:flex;align-items:center;gap:10px;margin:14px 0 12px"><span style="flex:1"><b>✅ Бонус уже получен</b><br><span class="hint" style="font-size:12.5px">клиент уже получил бонус — в баллы не перейдёт</span></span>
      <span class="sw"><input type="checkbox" id="ia-g"><span></span></span></label>${sheetBtns("Добавить")}`);
  let iaX = 0; exnBind("ia-x", n => { iaX = n; });
  const upd = () => { const a = snum($("ia-a").value); $("ia-b").placeholder = `пусто — ${pctD}%` + (a ? " = " + sm(Math.round(a * pctD / 100)) : " от суммы"); };
  $("ia-a").oninput = upd;
  $("is-cancel").onclick = invSheetClose;
  $("is-ok").onclick = async () => {
    const a = snum($("ia-a").value); if (!a) return toast("Введите сумму");
    if (!$("ia-s").value) return toast("Выберите продавца");
    const b = $("ia-b").value.trim(), bonus = b === "" ? Math.round(a * pctD / 100) : snum(b), d = $("ia-d") ? $("ia-d").value : "";
    if (d && d > todayISO()) return toast("Дата не может быть в будущем");
    const ok = await new Promise(res => tg.showConfirm(`Добавить рассрочку ${sm(a)} UZS${d && d !== todayISO() ? " от " + d.split("-").reverse().join(".") : ""}, бонус ${$("ia-g").checked ? "✅ уже получен" : "❄︎"} ${sm(bonus)}${iaX ? ", обменов: " + iaX : ""}?`, res));
    if (!ok) return;
    $("is-ok").disabled = true;
    try { const r = await cpost({action: "inst_add", id: c.id, contract: $("ia-c").value.trim(), amount: a, pay_id: +$("ia-p").value,
        date: d, seller_id: +$("ia-s").value, bonus: b === "" ? null : snum(b), exch_n: iaX, bonus_got: $("ia-g").checked});
      toast(r.msg); if (r.ok) { invSheetClose(); cliTab = "inst"; shopClient(); loadShop(true); } else $("is-ok").disabled = false;
    } catch (e) { toast(e.message); $("is-ok").disabled = false; }
  };
}
/* «🧊 Исправить бонус»: все договоры клиента — сначала список, потом «✅ Исправить» */
async function bfixSheet(c) {
  invSheet(`<h3>🧊 Исправить бонус</h3><div class="empty">Собираю договоры…</div>`);
  let r; try { r = await cpost({action: "bfix_plan", id: c.id}); } catch (e) { invSheetClose(); return toast(e.message); }
  const ST = {freeze: ["❄️ в замороженный", "var(--ea, #7c3aed)"], oldi: ["бонус уже получил — пропускаю", "var(--hint)"], done: ["✔️ уже разложено", "var(--green)"],
    ask: ["нет сообщения из группы — решите сами", "#f59e0b"], other: ["не Uzum Nasiya — пока не разбираю", "var(--hint)"]};
  const it = r.items || [];
  const sum = () => it.filter(x => x.status === "freeze" || (x.status === "ask" && document.querySelector(`[data-bfk="${CSS.escape(x.key)}"]:checked`))).reduce((a, x) => a + x.frozen, 0);
  invSheet(`<h3>🧊 Исправить бонус · ${esc(c.name || c.phone)}</h3>
    <div class="hint" style="font-size:12.5px;margin-bottom:8px">Все рассрочки клиента: сообщения из группы и продажи с оплатой рассрочкой. «omagan» — 29% из баллов в замороженный по договору. Сразу ничего не меняется.</div>
    ${it.length ? it.map(x => `<div class="sale"><div class="inv-top"><b>${x.contract ? "Договор " + esc(x.contract) : "Продажа №" + x.sale_id}</b><b>${sm(x.total)}</b></div>
      <div class="pmeta"><span>${esc(x.date || "")} · ${x.src}${x.sale_id ? " · продажа №" + x.sale_id : ""}</span>
        <span style="color:${ST[x.status][1]};font-weight:600">${x.why ? esc(x.why) : ST[x.status][0]}${x.status === "freeze" || x.status === "done" ? " " + sm(x.frozen) : ""}</span></div>
      ${x.status === "ask" ? `<label class="chk" style="margin:6px 0 0"><input type="checkbox" data-bfk="${esc(x.key)}">заморозить ${sm(x.frozen)} (29%)</label>` : ""}</div>`).join("")
      : `<div class="empty">Рассрочек у клиента не нашёл</div>`}
    <div class="kv" style="margin-top:8px"><span>Баллы сейчас</span><b>${sm(r.balance)}</b></div>
    <div class="kv"><span>В замороженный</span><b id="bf-sum">${sm(sum())}</b></div>
    <div class="kv"><span>Баллы станут</span><b id="bf-left">${sm(r.balance - sum())}</b></div>
    <div class="bottom-bar" style="grid-template-columns:1fr 1fr;position:static;padding:10px 0 0"><button class="btn btn-soft" id="is-cancel">Закрыть</button><button class="btn btn-main" id="bf-run">✅ Исправить</button></div>`);
  const upd = () => { $("bf-sum").textContent = sm(sum()); $("bf-left").textContent = sm(r.balance - sum()); };
  document.querySelectorAll("[data-bfk]").forEach(i => i.onchange = upd);
  $("is-cancel").onclick = invSheetClose;
  $("bf-run").onclick = async () => {
    const picks = [...document.querySelectorAll("[data-bfk]:checked")].map(i => i.dataset.bfk);
    if (!sum()) return toast("Нечего исправлять — отметьте договоры или всё уже на месте");
    try { const res = await cpost({action: "bfix_run", id: c.id, picks}); toast(res.msg); if (res.ok) { invSheetClose(); shopClient(); } } catch (e) { toast(e.message); } };
}
function amountSheet(title, label, cur, send, extra = "") {
  invSheet(`<h3>${title}</h3>${extra}<div class="f-lbl">${label}</div><input id="as-v" inputmode="decimal" value="${cur !== null && cur !== undefined ? cur : ""}" autocomplete="off">
    <div class="f-lbl">Причина (необязательно)</div><input id="as-why" maxlength="200" placeholder="подарок, ошибка кассира…">
    <div class="two" style="margin-top:12px"><button class="btn btn-soft" id="as-x">Отмена</button><button class="btn btn-main" id="as-ok">Сохранить</button></div>`);
  const v = $("as-v"); v.oninput = () => { const neg = v.value.trim().startsWith("-"); const d = v.value.replace(/[^\d.,]/g, "");
    v.value = (neg ? "-" : "") + (d.includes(".") || d.includes(",") ? d : d.replace(/\B(?=(\d{3})+(?!\d))/g, " ")); };
  v.oninput(); setTimeout(() => { v.focus(); v.select(); }, 80);
  $("as-x").onclick = invSheetClose;
  $("as-ok").onclick = () => { const val = v.value.replace(/\s/g, "").replace(",", "."); if (val === "" || isNaN(+val)) return toast("Введите сумму");
    send(+val, $("as-why").value.trim()).then(r => { toast(r.msg); if (r.ok) { invSheetClose(); shopClient(); } }).catch(e => toast(e.message)); };
}
function pointsSheet(c) {
  let mode = "set";
  const draw = () => {
    amountSheet("Баланс баллов", mode === "set" ? "Новый баланс" : "Сколько прибавить (минус — отнять)", mode === "set" ? c.points : "",
      (v, why) => cpost({action: "points", id: c.id, mode, value: v, reason: why}),
      `<div class="hint" style="font-size:13px;margin:-6px 0 10px">Сейчас: <b>${sm(c.points)}</b>. Запишется в «Историю бонусов».</div>
       <div class="seg" style="margin-bottom:6px"><button data-pm="set" class="${mode === "set" ? "on" : ""}">Поставить сумму</button><button data-pm="add" class="${mode === "add" ? "on" : ""}">Прибавить / отнять</button></div>`);
    document.querySelectorAll("[data-pm]").forEach(b => b.onclick = () => { mode = b.dataset.pm; draw(); });
  };
  draw();
}
function pctSheet(c) {
  invSheet(`<h3>Процент баллов клиента</h3><div class="hint" style="font-size:13px;margin:-6px 0 10px">Касса сама поставит этот процент при продаже этому клиенту. Пусто — как у всех (${c.pct_default}%).</div>
    <input id="ps-v" inputmode="decimal" value="${c.loyalty_pct !== null && c.loyalty_pct !== undefined ? c.loyalty_pct : ""}" placeholder="${c.pct_default}">
    <div class="two" style="margin-top:12px"><button class="btn btn-soft" id="ps-reset">Как у всех</button><button class="btn btn-main" id="ps-ok">Сохранить</button></div>`);
  const send = v => cpost({action: "pct", id: c.id, value: v}).then(r => { toast(r.msg); if (r.ok) { invSheetClose(); shopClient(); } }).catch(e => toast(e.message));
  $("ps-reset").onclick = () => send("");
  $("ps-ok").onclick = () => send($("ps-v").value.trim());
  setTimeout(() => $("ps-v").focus(), 80);
}
/* удаление продажи: владелец или право «Удалять продажи» (Настройки → Сотрудники) */
function saleDelete(id, amount, after) {
  invSheet(`<h3>Удалить продажу №${id}?</h3><div class="hint" style="font-size:13px;margin:-6px 0 10px">${sm(amount)} UZS. Баллы, бонус и долг клиента вернутся, как было до продажи.
      Продажа попадёт в «Удалённые» (Меню → Продажи).</div>
    <div class="f-lbl">Причина</div><input id="sdl-why" maxlength="300" placeholder="ошибка кассира, дубль…">
    <div class="two" style="margin-top:12px"><button class="btn btn-soft" id="sdl-x">Отмена</button><button class="btn btn-main cc-redbg" id="sdl-ok">Удалить</button></div>`);
  $("sdl-x").onclick = invSheetClose;
  $("sdl-ok").onclick = () => api("/api/shop/sale_delete", {id, reason: $("sdl-why").value.trim()})
    .then(r => { toast(r.msg); if (r.ok) { invSheetClose(); loadShop(true).then(() => after && after()); } }).catch(e => toast(e.message));
}
async function shopDeleted() {
  $("shop-body").innerHTML = `<div class="card empty">Загрузка…</div>`;
  let r; try { r = await api("/api/shop/sale_delete", {action: "list"}); } catch (e) { return toast(e.message); }
  if (shopSub !== "deleted") return;
  if (isDesk() && r.items.length) { $("shop-body").innerHTML = `<div class="card tbl-w"><table class="tbl"><thead><tr><th>№</th><th>Дата продажи</th><th>Клиент</th><th>Товары</th><th class="num">Сумма</th><th>Удалил</th><th>Когда</th><th>Причина</th></tr></thead><tbody>
    ${r.items.map(x => `<tr><td class="nw"><b>#${x.sale_id}</b></td><td class="nw">${esc(x.sale_date)}</td><td>${esc(x.client)}</td><td>${x.items.map(esc).join(", ") || "—"}</td>
      <td class="num"><b>${sm(x.amount)}</b></td><td>${esc(x.by || "—")}</td><td class="nw">${esc(x.at)}</td><td>${esc(x.reason || "—")}</td></tr>`).join("")}</tbody></table></div>`; return; }
  $("shop-body").innerHTML = r.items.length ? `<div class="card" style="padding:4px 16px">${r.items.map(x => `<div class="sale">
      <div class="inv-top"><b>Продажа №${x.sale_id} · ${esc(x.client)}</b><b>${sm(x.amount)}</b></div>
      <div class="pmeta"><span>продажа ${esc(x.sale_date)}</span><span>удалил ${esc(x.by || "—")} · ${esc(x.at)}</span></div>
      ${x.items.length ? `<div class="hint" style="font-size:12.5px;margin-top:3px">${x.items.map(esc).join(", ")}</div>` : ""}
      ${x.reason ? `<div style="font-size:13.5px;margin-top:4px">Причина: ${esc(x.reason)}</div>` : ""}</div>`).join("")}</div>`
    : `<div class="card empty">Удалённых продаж нет</div>`;
}
const DEBT_DOT = {overdue: "var(--red)", open: "#f59e0b", partial: "#60a5fa", paid: "var(--green)"};
const DEBT_ST = {overdue: "просрочен", open: "не погашен", partial: "частично", paid: "погашен"};
let debtG = {};
const DEBT_RANK = {overdue: 3, open: 2, partial: 1, paid: 0};
const debtFltOk = (d, f) => f === "overdue" ? d.state === "overdue" : f === "partial" ? d.state !== "paid" && d.paid > 0.5 : f === "paid" ? d.state === "paid" : d.state !== "paid";
function debtGroups(items, flt) {  // долги → клиенты: сумма по подходящим под фильтр, все долги клиента — внутри
  const by = {};
  items.forEach(d => { const g = by[d.client_id] = by[d.client_id] || {client_id: d.client_id, name: d.name, phone: d.phone, rows: [], hit: [], pts: []};
    g.rows.push(d); if (debtFltOk(d, flt)) g.hit.push(d); });
  return Object.values(by).filter(g => g.hit.length).map(g => {
    const open = g.rows.filter(d => d.state !== "paid"), dues = g.hit.filter(d => d.state !== "paid").map(d => d.due_iso).filter(Boolean).sort();
    return Object.assign(g, {sum: g.hit.reduce((a, d) => a + (d.state === "paid" ? d.amount : d.left), 0), open_left: open.reduce((a, d) => a + d.left, 0),
      n: g.hit.length, n_open: open.length, n_paid: g.rows.length - open.length, due: dues[0] ? dues[0].split("-").reverse().join(".") : "",
      state: g.hit.reduce((w, d) => DEBT_RANK[d.state] > DEBT_RANK[w] ? d.state : w, "paid"),
      pts: [...new Set(g.rows.map(d => d.point).filter(Boolean))], created: g.hit.reduce((a, d) => d.created > a ? d.created : a, "")});
  }).sort((a, z) => z.created.localeCompare(a.created));
}
const debtN = (v, one, few, many) => { const a = Math.abs(v) % 100, b = a % 10; return `${v} ${a > 10 && a < 20 ? many : b === 1 ? one : b >= 2 && b <= 4 ? few : many}`; };
function debtGRow(g, desk, canPay) {
  const paidF = debtFlt === "paid", sub = paidF ? `${debtN(g.n, "долг погашен", "долга погашено", "долгов погашено")}`
    : `${debtN(g.n, "долг", "долга", "долгов")}${g.due ? " · ближайший срок " + g.due : ""}`;
  const more = !paidF && g.n_paid ? ` · погашено ещё ${g.n_paid}` : "";
  if (desk) return `<div class="dbr" data-dgc="${g.client_id}"><span class="dot-c" style="background:${DEBT_DOT[g.state]}"></span>
      <div class="dbr-a"><b>${sm(g.sum)} UZS</b><span>${sub}</span></div>
      <div class="dbr-c"><b>${esc(g.name || g.phone || "—")}</b><span>${esc(g.pts.join(", "))}${more}</span></div>
      ${paidF || !g.open_left ? `<span class="dbr-paid">${paidF && g.open_left ? "Погашено" : "Погашен"}</span>` : canPay ? `<button class="dbr-pay" data-dgpay="${g.client_id}">Погасить</button>` : `<span></span>`}
      <button class="dbr-go" data-dcl="${g.client_id}" title="Карточка клиента">›</button></div>`;
  return `<div class="tx" data-dgc="${g.client_id}"><div class="inv-top"><span class="tx-a"><span class="dot-c" style="background:${DEBT_DOT[g.state]}"></span>${sm(g.sum)} UZS</span>
      <b style="font-size:14.5px;text-align:right">${esc(g.name || g.phone || "")}</b></div>
    <div class="inv-top" style="margin-top:4px"><span class="hint" style="font-size:13px">${sub}</span><span class="hint" style="font-size:12.5px">${esc(g.pts.join(", "))}</span></div>
    ${more ? `<div class="hint" style="font-size:12px;margin-top:3px">${more.slice(3)}</div>` : ""}</div>`;
}
function debtClientOpen(cid, after) {  // клиент → все его долги: открытые сверху, погашенные ниже
  const g = debtG[cid]; if (!g) return;
  const canPay = shopS.me.perms.includes("debts"), open = g.rows.filter(d => d.state !== "paid"), paid = g.rows.filter(d => d.state === "paid");
  const tot = g.rows.reduce((a, d) => a + d.amount, 0), rep = g.rows.reduce((a, d) => a + d.paid, 0);
  const row = d => `<div class="dbr dbr-in" data-dgd="${d.sale_id}"><span class="dot-c" style="background:${DEBT_DOT[d.state]}"></span>
      <div class="dbr-a"><b>${sm(d.state === "paid" ? d.amount : d.left)} UZS</b><span>до ${d.due}${d.paid && d.state !== "paid" ? " · из " + sm(d.amount) : ""} · ${DEBT_ST[d.state]}</span></div>
      <div class="dbr-c"><b>№${d.sale_id}</b><span>${esc(d.point || "")}${d.date ? " · " + d.date : ""}</span></div>
      ${d.state !== "paid" && canPay ? `<button class="dbr-pay" data-dgdp="${d.sale_id}">Погасить</button>` : d.state === "paid" ? `<span class="dbr-paid">Погашен</span>` : "<span></span>"}</div>`;
  const body = `<div class="dd-tiles"><div><span>Сумма долгов</span><b style="color:var(--ea, #7c3aed)">${sm(tot)} UZS</b></div>
      <div><span>Погашено</span><b style="color:var(--green)">${sm(rep)} UZS</b></div>
      <div><span>Остаток</span><b style="color:${g.open_left > 0.5 ? "var(--red)" : "var(--green)"}">${sm(g.open_left)} UZS</b></div></div>
    <div class="dk-sec" style="margin-top:16px">Долги (${open.length})</div>${open.length ? open.map(row).join("") : `<div class="hint" style="font-size:13px">Открытых долгов нет ✅</div>`}
    ${paid.length ? `<div class="dk-sec" style="margin-top:16px">Погашенные (${paid.length})</div>${paid.map(row).join("")}` : ""}`;
  const btns = `<div class="dk-btns"><button class="btn btn-soft" id="dgc-card">Карточка клиента</button>
      ${canPay && g.open_left > 0.5 ? `<button class="btn btn-main" id="dgc-pay">💵 Погасить всё (${sm(g.open_left)})</button>` : ""}</div>`;
  const reload = () => { after && after(); };
  let close;
  if (isDesk()) {
    const el = dkPanel("dk-drawer", `<div class="dk-dh"><div style="flex:1;min-width:0"><b style="font-size:26px">${esc(g.name || g.phone || "Клиент")}</b>
        <div class="hint" style="font-size:15px">${esc(g.phone || "")} · ${debtN(g.rows.length, "долг", "долга", "долгов")}</div></div><button class="sh-icon" data-x>✕</button></div>${body}${btns}`, "dk-drawer");
    close = () => el.remove();
  } else {
    invSheet(`<h3>${esc(g.name || g.phone || "Клиент")}</h3><div class="hint" style="margin:-6px 0 12px">${esc(g.phone || "")} · ${debtN(g.rows.length, "долг", "долга", "долгов")}</div>${body}
      <div style="display:grid;gap:8px;margin-top:14px">${canPay && g.open_left > 0.5 ? `<button class="btn btn-main" id="dgc-pay">💵 Погасить всё (${sm(g.open_left)})</button>` : ""}
      <button class="btn btn-soft" id="dgc-card">Карточка клиента</button><button class="btn btn-soft" id="is-cancel">Закрыть</button></div>`);
    $("is-cancel").onclick = invSheetClose; close = invSheetClose;
  }
  $("dgc-card").onclick = () => { close(); openClient(cid); };
  if ($("dgc-pay")) $("dgc-pay").onclick = () => repaySheet({client_id: cid, left: g.open_left, title: g.name || g.phone}, () => { close(); reload(); });
  document.querySelectorAll("[data-dgdp]").forEach(b => b.onclick = e => { e.stopPropagation(); const d = g.rows.find(x => x.sale_id === +b.dataset.dgdp);
    if (d) repaySheet({sale_id: d.sale_id, left: d.left, title: g.name || g.phone}, () => { close(); reload(); }); });
  document.querySelectorAll("[data-dgd]").forEach(b => b.onclick = () => { const d = g.rows.find(x => x.sale_id === +b.dataset.dgd); if (!d) return;
    if (isDesk()) { close(); debtDrawer(d.sale_id, after); }
    else if (d.state !== "paid") debtActions({sale_id: d.sale_id, left: d.left, title: g.name || g.phone}, reload); else toast("Этот долг уже погашен"); });
}
function debtRow(d) {
  return `<div class="tx" data-debt="${d.sale_id}" data-left="${d.left}" data-dn="${esc(d.name || d.phone || "")}">
    <div class="inv-top"><span class="tx-a"><span class="dot-c" style="background:${DEBT_DOT[d.state]}"></span>${sm(d.state === "paid" ? d.amount : d.left)} UZS</span>
      <b style="font-size:14.5px;text-align:right">${esc(d.name || d.phone || "")}</b></div>
    <div class="inv-top" style="margin-top:4px"><span class="hint" style="font-size:13px">до ${d.due} · ${DEBT_ST[d.state]}</span>
      <span class="hint" style="font-size:12.5px">${d.point ? esc(d.point) + " · " : ""}№${d.sale_id}</span></div>
    ${d.paid && d.state !== "paid" ? `<div class="hint" style="font-size:12px;margin-top:3px">из ${sm(d.amount)} · оплачено ${sm(d.paid)}</div>` : ""}</div>`;
}
function bindDebtRows(after) {
  document.querySelectorAll("[data-debt]").forEach(b => b.onclick = () => {
    if (isDesk()) return debtDrawer(+b.dataset.debt, after);
    if (+b.dataset.left < 0.5) return toast("Этот долг уже погашен");
    debtActions({sale_id: +b.dataset.debt, left: +b.dataset.left, title: b.dataset.dn}, after); });
}
let debtDkTab = "hist";
async function debtDrawer(sid, after) {  // окно долга справа (как в BILLZ): история погашений / детали долга, «Изменить» / «Погасить»
  const el = dkPanel("dk-drawer", `<div class="empty">Загрузка…</div>`, "dk-drawer");
  let d; try { d = await cpost({action: "debt_card", sale_id: sid}); } catch (e) { el.remove(); return toast(e.message); }
  if (!document.body.contains(el)) return;
  if (!d.ok) { el.remove(); return toast(d.msg); }
  const title = d.name || d.phone || "Клиент", reload = () => { after && after(); debtDrawer(sid, after); };
  const kv = (k, v) => v ? `<div class="dd-kv"><span>${k}</span><b>${v}</b></div>` : "";
  const draw = () => { el.querySelector(".dk-in").innerHTML = `<div class="dk-dh"><div style="flex:1;min-width:0"><b style="font-size:26px">${esc(title)}</b>
      <div class="hint" style="font-size:19px;font-weight:700">${sm(d.amount)} UZS до ${esc(d.due)}</div></div><button class="sh-icon" data-x>✕</button></div>
    <div class="seg" style="margin:16px 0"><button data-ddt="hist" class="${debtDkTab === "hist" ? "on" : ""}">История погашений</button><button data-ddt="info" class="${debtDkTab === "info" ? "on" : ""}">Детали долга</button></div>
    ${debtDkTab === "hist" ? `<div class="dd-tiles"><div><span>Сумма долга</span><b style="color:var(--ea, #7c3aed)">${sm(d.amount)} UZS</b></div>
        <div><span>Сумма погашения</span><b style="color:var(--green)">${sm(d.paid)} UZS</b></div>
        <div><span>Остаток долга</span><b style="color:${d.left > 0.5 ? "var(--red)" : "var(--green)"}">${sm(d.left)} UZS</b></div></div>
      ${d.history.length ? `<table class="dk-tbl" style="margin-top:14px"><thead><tr><th>Дата</th><th class="r">Сумма</th><th>Чем</th><th>Принял</th></tr></thead><tbody>
        ${d.history.map(h => `<tr style="cursor:default"><td style="white-space:nowrap">${h.date} <span class="hint">${h.time}</span>${h.note ? `<div class="hint" style="font-size:12px">📝 ${esc(h.note)}</div>` : ""}</td>
          <td class="r" style="color:var(--green);font-weight:700">+${sm(h.amount)}</td><td>${esc(h.type)}</td><td>${esc(h.by)}</td></tr>`).join("")}</tbody></table>`
        : `<div class="dd-empty"><b>История пуста</b><span>Клиент пока не погашал свой долг</span></div>`}`
    : `<div class="card" style="padding:4px 16px">${kv("Клиент", esc(title))}${kv("Телефон", esc(d.phone || ""))}${kv("Чек", "№" + d.sale_id)}
        ${kv("Дата продажи", d.date + (d.created_time ? " " + d.created_time : ""))}${kv("Сумма покупки", sm(d.sale_amount) + " UZS")}
        ${kv("В долг", sm(d.amount) + " UZS")}${kv("Срок оплаты", esc(d.due) + (d.state === "overdue" ? ' <span style="color:var(--red)">· просрочен</span>' : ""))}
        ${kv("Магазин", esc(d.point || ""))}${kv("Продавец", esc(d.seller))}${kv("Кассир", esc(d.cashier))}${kv("Комментарий", esc(d.note))}</div>`}
    <div class="dk-btns">${d.can_edit ? `<button class="btn btn-soft" id="dd-edit">✏️ Изменить</button>` : ""}
      ${d.can_pay && d.left > 0.5 ? `<button class="btn btn-main" id="dd-pay">💵 Погасить</button>` : d.left <= 0.5 ? `<button class="btn btn-soft" disabled>✅ Погашен</button>` : ""}</div>`;
    el.querySelectorAll("[data-x]").forEach(b => b.onclick = () => el.remove());
    el.querySelectorAll("[data-ddt]").forEach(b => b.onclick = () => { debtDkTab = b.dataset.ddt; draw(); });
    if ($("dd-pay")) $("dd-pay").onclick = () => repaySheet({sale_id: d.sale_id, left: d.left, title}, reload);
    if ($("dd-edit")) $("dd-edit").onclick = () => {
      invSheet(`<h3>✏️ Срок оплаты долга</h3><div class="hint" style="margin:-6px 0 10px">${esc(title)} · №${d.sale_id}. Сумму долга меняет владелец в самой продаже.</div>
        <div class="f-lbl">Клиент оплатит до</div><input type="date" id="dd-due" value="${esc(d.due_iso || "")}">${sheetBtns("Сохранить")}`);
      $("is-cancel").onclick = invSheetClose;
      $("is-ok").onclick = () => cpost({action: "due", sale_id: d.sale_id, due: $("dd-due").value}).then(r => { toast(r.msg); if (r.ok) { invSheetClose(); reload(); } }).catch(e => toast(e.message));
    };
  };
  draw();
}
function debtActions(d, after) {
  const canPay = shopS.me.perms.includes("debts");
  invSheet(`<h3>📝 Долг №${d.sale_id}</h3><div class="hint" style="margin:-6px 0 12px">${esc(d.title)} · осталось <b>${sm(d.left)}</b></div>
    ${canPay ? `<button class="btn btn-main" style="width:100%;margin-bottom:8px" id="da-pay">💵 Погасить</button>` : ""}
    <div class="f-lbl">Изменить срок</div><div style="display:flex;gap:8px"><input type="date" id="da-due" style="margin:0;flex:1"><button class="btn btn-soft" id="da-save">OK</button></div>
    <button class="btn btn-soft" style="width:100%;margin-top:12px" id="is-cancel">Закрыть</button>`);
  $("is-cancel").onclick = invSheetClose;
  if ($("da-pay")) $("da-pay").onclick = () => repaySheet(d, after);
  $("da-save").onclick = () => cpost({action: "due", sale_id: d.sale_id, due: $("da-due").value}).then(r => { toast(r.msg); if (r.ok) { invSheetClose(); after(); } }).catch(e => toast(e.message));
}
function repaySheet(d, after) {
  const types = shopS.pay_types.filter(t => t.active && t.kind !== "debt");
  invSheet(`<h3>💵 Погашение долга</h3><div class="hint" style="margin:-6px 0 10px">${esc(d.title || "")}${d.sale_id ? " · №" + d.sale_id : " · все долги, сначала самые старые"}</div>
    <div class="f-lbl">Сумма (долг ${sm(d.left)})</div><input id="rp-sum" inputmode="numeric" value="${Math.round(d.left)}">
    <div class="quick" style="margin:0 0 10px"><button data-rq="1">Весь долг</button><button data-rq="0.5">Половина</button></div>
    <div class="f-lbl">Чем платит</div><div class="pay-tiles">${types.map((t, i) => `<button class="card pay-tile ${i ? "" : "on"}" data-rpt="${t.id}" style="padding:14px 8px 10px !important"><span class="pi">${esc(t.icon)}</span><b>${esc(t.title)}</b></button>`).join("")}</div>
    <div class="f-lbl">Комментарий (необязательно)</div><input id="rp-note" maxlength="200">${sheetBtns("Принять оплату")}`);
  let pt = types[0] ? types[0].id : null;
  document.querySelectorAll("[data-rpt]").forEach(b => b.onclick = () => { pt = +b.dataset.rpt; document.querySelectorAll("[data-rpt]").forEach(x => x.classList.toggle("on", x === b)); });
  document.querySelectorAll("[data-rq]").forEach(b => b.onclick = () => { $("rp-sum").value = Math.round(d.left * +b.dataset.rq); });
  $("is-cancel").onclick = invSheetClose;
  $("is-ok").onclick = () => { const v = snum($("rp-sum").value); if (!v) return toast("Введите сумму");
    tg.showConfirm(`Принять ${sm(v)} UZS в погашение долга?`, ok => ok && cpost({action: "repay", sale_id: d.sale_id || null, client_id: d.client_id || null,
      amount: v, pay_type_id: pt, note: $("rp-note").value}).then(r => { toast(r.msg); if (r.ok) { if (tg.HapticFeedback) tg.HapticFeedback.notificationOccurred("success"); invSheetClose(); after(); } }).catch(e => toast(e.message))); };
}
/* --- долги клиентов: Долги / Погашения --- */
const DEBT_DUE = {soon: "Оплата в ближайшие 7 дней", nodue: "Без срока"};
function debtFChips() {  // фильтры «Долгов»: кнопки ▾, выбранное — подсвечено
  const F = debtF, cf = CF(), cft = k => (cf.keys.find(x => x[0] === k) || [k, k, ""]),
    pt = (shopS.points || []).find(x => String(x.id) === String(F.point)),
    v = (k, val) => val === "-" ? "не указано" : val;
  const b = (k, ic, t, val) => `<button data-dbf="${k}" class="${val ? "on" : ""}">${ic} ${esc(val || t)} ▾</button>`;
  const sum = F.min || F.max ? (F.min ? "от " + sm(F.min) : "") + (F.min && F.max ? " " : "") + (F.max ? "до " + sm(F.max) : "") : "";
  return b("point", "🏪", "Магазин", pt ? pt.title : "")
    + ["owner", "city", "shop"].map(k => b(k, cft(k)[2], cft(k)[1], F[k] ? v(k, F[k]) : "")).join("")
    + b("due", "📅", "Срок", DEBT_DUE[F.due] || "") + b("sum", "💰", "Сумма", sum)
    + (Object.keys(F).length ? `<button id="dbf-x" class="x">✕ Сбросить</button>` : "");
}
function debtFPick(k) {
  const set = val => { invSheetClose(); if (val === "" || val == null) delete debtF[k]; else debtF[k] = val; debtPage = 0; shopDebts(); };
  const list = (title, items) => { invSheet(`<h3>${title}</h3><div style="max-height:60vh;overflow-y:auto">${[["", "Все"], ...items].map(([val, t]) =>
      `<button class="card row-btn${String(debtF[k] || "") === String(val) ? " pick-on" : ""}" data-dfv="${esc(String(val))}" style="padding:14px 16px !important;margin-bottom:8px">
        <span class="rt"><b style="font-size:15px">${esc(t)}</b></span>${String(debtF[k] || "") === String(val) ? '<span class="ra">✓</span>' : ""}</button>`).join("")}</div>
      <button class="btn btn-soft" style="width:100%" id="is-cancel">Отмена</button>`);
    $("is-cancel").onclick = invSheetClose;
    document.querySelectorAll("[data-dfv]").forEach(x => x.onclick = () => set(x.dataset.dfv)); };
  if (k === "point") return list("🏪 Магазин", (shopS.points || []).map(p => [String(p.id), p.title]));
  if (k === "due") return list("📅 Срок оплаты", Object.entries(DEBT_DUE));
  if (k === "sum") {
    invSheet(`<h3>💰 Сумма долга</h3><div class="f-lbl">От (UZS)</div><input id="dfs-min" inputmode="numeric" value="${debtF.min || ""}" placeholder="0">
      <div class="f-lbl">До (UZS)</div><input id="dfs-max" inputmode="numeric" value="${debtF.max || ""}" placeholder="без ограничения">
      <div style="display:grid;grid-template-columns:1fr 1.3fr;gap:8px;margin-top:10px"><button class="btn btn-soft" id="dfs-clr">Сбросить</button><button class="btn btn-main" id="dfs-ok">Показать</button></div>`);
    const num = id => +String($(id).value || "").replace(/\D/g, "") || 0;
    $("dfs-clr").onclick = () => { delete debtF.min; delete debtF.max; invSheetClose(); debtPage = 0; shopDebts(); };
    $("dfs-ok").onclick = () => { const a = num("dfs-min"), z = num("dfs-max"); if (a) debtF.min = a; else delete debtF.min;
      if (z) debtF.max = z; else delete debtF.max; invSheetClose(); debtPage = 0; shopDebts(); };
    return;
  }
  const [, t, ic] = CF().keys.find(x => x[0] === k) || [k, k, ""];
  list(`${ic} ${t}`, [...(CF().opts[k] || []).map(x => [x, x]), ["-", "— не указано —"]]);
}
async function shopDebts() {
  const flts = [["all", "Все"], ["overdue", "Просроченные"], ["open", "Не погашенные"], ["partial", "Частично"], ["paid", "Погашенные"]];
  const typing = $("db-q") && document.activeElement === $("db-q") && $("db-body");  // печатают в поиске — шапку и поле не трогаем
  if (!typing) $("shop-body").innerHTML = `<div class="db-top"><div class="seg"><button data-dt="debts" class="${debtTab === "debts" ? "on" : ""}">Долги</button><button data-dt="pays" class="${debtTab === "pays" ? "on" : ""}">Погашения</button></div>
      <button class="db-stat" id="db-stat" title="Статистика">${_sv('<path d="M6 20V11M12 20V5M18 20v-6"/>')}</button></div>
    <div id="db-body"><div class="card empty">Загрузка…</div></div>`;
  guardHTML($("db-body"));
  document.querySelectorAll("[data-dt]").forEach(b => b.onclick = () => { debtTab = b.dataset.dt; shopDebts(); });
  if ($("db-stat")) $("db-stat").onclick = () => { shopSub = "debt-stats"; renderShop(); window.scrollTo(0, 0); };
  if (debtTab === "pays") {
    const d = shopDay || {from: "", to: ""};
    let r; try { r = await cpost({action: "repayments", from: d.from, to: d.to}); } catch (e) { return toast(e.message); }
    if (shopSub !== "debts" || debtTab !== "pays") return;
    $("db-body").innerHTML = `<div class="card" style="text-align:center"><div class="hint">Погашено за ${r.from.split("-").reverse().join(".")} — ${r.to.split("-").reverse().join(".")}</div>
        <b style="font-size:26px;color:var(--green)">${sm(r.total)} UZS</b></div>
      <div class="card" style="padding:4px 16px">${r.items.length ? r.items.map(p => `<div class="tx" data-pcid="${p.client_id}"><div class="inv-top"><b>${esc(p.name || p.phone)}</b><b style="color:var(--green)">+${sm(p.amount)}</b></div>
        <div class="pmeta"><span>${p.date} ${p.time} · №${p.sale_id} · ${esc(p.type)}</span><span>${esc(p.by)}</span></div>${p.note ? `<div class="hint" style="font-size:12px">📝 ${esc(p.note)}</div>` : ""}</div>`).join("") : '<div class="empty">Погашений за период нет</div>'}</div>` + dateBar();
    bindDateBar(); document.querySelectorAll("[data-pcid]").forEach(b => b.onclick = () => openClient(+b.dataset.pcid));
    return;
  }
  const desk = isDesk(), canPay = shopS.me.perms.includes("debts");
  const [raw, stt] = await Promise.all([cpost({action: "debts", filter: "all", q: debtQ, offset: 0, limit: 5000, f: debtF}),
    desk ? cpost({action: "debt_stats", f: debtF, q: debtQ}).catch(() => null) : null]).catch(e => { toast(e.message); return []; });
  if (!raw || shopSub !== "debts" || debtTab !== "debts") return;
  // по клиентам: одна строка — клиент с общей суммой, внутри — его долги (погашенные — только внутри; «Погашенные» — наоборот)
  const G = debtGroups(raw.items, debtFlt), hit = [].concat(...G.map(g => g.hit));
  const r = {items: G.slice(debtPage * debtPer, debtPage * debtPer + debtPer), n: G.length, left: hit.reduce((a, d) => a + d.left, 0), count: hit.filter(d => d.state !== "paid").length,
    overdue: hit.filter(d => d.state === "overdue").reduce((a, d) => a + d.left, 0)};
  debtG = {}; G.forEach(g => debtG[g.client_id] = g);
  const pages = Math.max(1, Math.ceil(r.n / debtPer));
  if (debtPage >= pages && debtPage) { debtPage = pages - 1; return shopDebts(); }
  const pnums = [...new Set([0, 1, 2, 3, 4, debtPage - 1, debtPage, debtPage + 1, pages - 1])].filter(i => i >= 0 && i < pages).sort((a, b) => a - b);
  const pager = r.n > Math.min(...DEBT_PER) ? `<div class="db-pager"><div class="db-pg">${debtPage ? `<button data-pg="${debtPage - 1}">‹</button>` : ""}
      ${pnums.map((i, k) => (k && i - pnums[k - 1] > 1 ? `<span>…</span>` : "") + `<button data-pg="${i}" class="${i === debtPage ? "on" : ""}">${i + 1}</button>`).join("")}
      ${debtPage < pages - 1 ? `<button data-pg="${debtPage + 1}">›</button>` : ""}</div>
    <label class="db-per">Показать по <select id="db-per">${DEBT_PER.map(n => `<option ${n === debtPer ? "selected" : ""}>${n}</option>`).join("")}</select></label></div>` : "";
  const deskRow = d => `<div class="dbr" data-debt="${d.sale_id}" data-left="${d.left}" data-dn="${esc(d.name || d.phone || "")}">
      <span class="dot-c" style="background:${DEBT_DOT[d.state]}"></span>
      <div class="dbr-a"><b>${sm(d.state === "paid" ? d.amount : d.left)} UZS</b><span>до ${d.due}${d.paid && d.state !== "paid" ? ` · из ${sm(d.amount)}` : ""}</span></div>
      <div class="dbr-c"><b>${esc(d.name || d.phone || "—")}</b><span>${esc(d.point || "")}${d.point ? " · " : ""}№${d.sale_id}</span></div>
      ${d.state === "paid" ? `<span class="dbr-paid">Погашен</span>` : canPay ? `<button class="dbr-pay" data-dpay="${d.sale_id}">Погасить</button>` : `<span></span>`}
      <button class="dbr-go" data-dcl="${d.client_id}" title="Карточка клиента">›</button></div>`;
  const n = (v, one, few, many) => { const a = Math.abs(v) % 100, b = a % 10; return `${v} ${a > 10 && a < 20 ? many : b === 1 ? one : b >= 2 && b <= 4 ? few : many}`; };
  const side = desk ? `<aside class="db-side">
      ${canPay && r.count ? `<button class="btn btn-main db-sbtn" id="db-mass">Массовое погашение <span>→</span></button>` : ""}
      ${stt ? `<div class="card db-st"><div class="dst-h"><div><span class="hint">Сумма долгов</span><div class="big">${sm(stt.total)} <small>UZS</small></div></div><span class="dst-ic">${ERP_ICONS.cash}</span></div>
        <div class="dst-r"><span>Сумма погашений</span><b style="color:var(--green)">${sm(stt.repaid)}</b></div>
        <div class="dst-r"><span>Остаток долгов</span><b>${sm(stt.left)}</b></div>
        <div class="dst-r"><span>Из них просрочено</span><b style="color:${stt.overdue ? "var(--red)" : ""}">${sm(stt.overdue)}</b></div></div>
      <div class="card db-st"><div class="dst-h"><div><span class="hint">Кол-во должников</span><div class="big">${n(stt.debtors, "клиент", "клиента", "клиентов")}</div></div><span class="dst-ic">${ERP_ICONS.person}</span></div>
        <button class="dst-r" data-dsf="paid"><span>Погашенные</span><b>${n(stt.paid_n, "долг", "долга", "долгов")}</b></button>
        <button class="dst-r" data-dsf="open"><span>Непогашенные</span><b>${n(stt.open_n, "долг", "долга", "долгов")}</b></button>
        <button class="dst-r" data-dsf="overdue"><span>Просроченные</span><b style="color:${stt.overdue_n ? "var(--red)" : ""}">${n(stt.overdue_n, "долг", "долга", "долгов")}</b></button></div>` : ""}</aside>` : "";
  const main = `${desk ? "" : `<div class="cl-stats" style="grid-template-columns:1fr 1fr"><div class="card"><div class="hint">Всего долгов</div><b style="color:var(--red)">${sm(r.left)}</b><div class="hint" style="font-size:12px">${r.count} шт.</div></div>
      <div class="card"><div class="hint">Просрочено</div><b style="color:${r.overdue ? "var(--red)" : "var(--green)"}">${sm(r.overdue)}</b></div></div>`}
    <div class="chips" style="margin-bottom:8px">${flts.map(([k, t]) => `<button data-df="${k}" class="${debtFlt === k ? "on" : ""}">${t}</button>`).join("")}</div>
    <div class="card" style="padding:10px 12px"><input id="db-q" placeholder="🔍 Клиент, магазин, № чека" value="${esc(debtQ)}" style="margin:0"></div>
    <div class="db-fl">${debtFChips()}</div>
    ${!r.items.length ? `<div class="card empty">${Object.keys(debtF).length ? "По этим фильтрам долгов нет" : "Долгов нет ✅"}</div>` : desk ? `<div class="dbr-list">${r.items.map(g => debtGRow(g, true, canPay)).join("")}</div>`
      : `<div class="card" style="padding:4px 16px">${r.items.map(g => debtGRow(g, false, canPay)).join("")}</div>`}
    ${pager}`;
  $("db-body").innerHTML = desk ? `<div class="db-wrap"><div class="db-main">${main}</div>${side}</div>`
    : main + (canPay && r.count ? `<div class="bottom-bar" style="grid-template-columns:1fr"><button class="btn btn-soft" id="db-mass">＋ Массовое погашение</button></div>` : "");
  if ($("db-stat")) $("db-stat").style.display = desk ? "none" : "";
  document.querySelectorAll("[data-df]").forEach(b => b.onclick = () => { debtFlt = b.dataset.df; debtPage = 0; shopDebts(); });
  document.querySelectorAll("[data-dsf]").forEach(b => b.onclick = () => { debtFlt = b.dataset.dsf; debtPage = 0; shopDebts(); });
  document.querySelectorAll("[data-dbf]").forEach(b => b.onclick = () => debtFPick(b.dataset.dbf));
  if ($("dbf-x")) $("dbf-x").onclick = () => { debtF = {}; debtPage = 0; shopDebts(); };
  document.querySelectorAll("[data-pg]").forEach(b => b.onclick = () => { debtPage = +b.dataset.pg; shopDebts().then(() => window.scrollTo(0, 0)); });
  if ($("db-per")) $("db-per").onchange = e => { debtPer = +e.target.value; debtPage = 0; try { localStorage.setItem("radi_debt_per", debtPer); } catch (x) {} shopDebts(); };
  let t = null; $("db-q").oninput = e => { clearTimeout(t); t = setTimeout(() => { debtQ = e.target.value.trim(); debtPage = 0; shopDebts().then(() => { const q = $("db-q"); if (q) { q.focus(); q.setSelectionRange(q.value.length, q.value.length); } }); }, 400); };
  document.querySelectorAll("[data-dgc]").forEach(b => b.onclick = () => debtClientOpen(+b.dataset.dgc, shopDebts));
  document.querySelectorAll("[data-dgpay]").forEach(b => b.onclick = e => { e.stopPropagation(); const g = debtG[+b.dataset.dgpay];
    if (g) repaySheet({client_id: g.client_id, left: g.open_left, title: g.name || g.phone}, shopDebts); });
  document.querySelectorAll("[data-dcl]").forEach(b => b.onclick = e => { e.stopPropagation(); openClient(+b.dataset.dcl); });
  if ($("db-mass")) $("db-mass").onclick = async () => {  // клиент → все его долги одной оплатой (сначала самые старые)
    let all; try { all = await cpost({action: "debts", filter: "open", limit: 500}); } catch (e) { return toast(e.message); }
    const by = {};
    all.items.forEach(x => { const k = x.client_id; by[k] = by[k] || {client_id: k, title: x.name || x.phone, left: 0, n: 0}; by[k].left += x.left; by[k].n++; });
    invSheet(`<h3>＋ Массовое погашение</h3><div class="hint" style="margin:-6px 0 10px">Выберите клиента — оплата закроет его долги по порядку, начиная с самого старого.</div>
      <div style="max-height:55vh;overflow-y:auto">${Object.values(by).sort((a, b) => b.left - a.left).map(x => `<button class="card row-btn" data-mc="${x.client_id}" style="padding:12px 14px !important;margin-bottom:8px">
        <span class="rt"><b style="font-size:15px">${esc(x.title)}</b><span style="color:var(--hint)">${x.n} долг(а)</span></span><span class="ra" style="color:var(--red)">${sm(x.left)}</span></button>`).join("")}</div>
      <button class="btn btn-soft" style="width:100%;margin-top:8px" id="is-cancel">Отмена</button>`);
    $("is-cancel").onclick = invSheetClose;
    document.querySelectorAll("[data-mc]").forEach(b => b.onclick = () => repaySheet(by[b.dataset.mc], shopDebts));
  };
}
/* --- статистика долгов (как в BILLZ): суммы и количество; нажатие на строку — список с этим фильтром --- */
async function shopDebtStats() {
  $("shop-body").innerHTML = `<div class="card empty">Считаю…</div>`;
  let r; try { r = await cpost({action: "debt_stats", f: debtF, q: debtQ}); } catch (e) { $("shop-body").innerHTML = `<div class="card empty">${esc(e.message)}</div>`; return; }
  if (shopSub !== "debt-stats") return;
  const n = (v, one, few, many) => { const a = Math.abs(v) % 100, b = a % 10; return `${v} ${a > 10 && a < 20 ? many : b === 1 ? one : b >= 2 && b <= 4 ? few : many}`; };
  const row = (t, v, f, color) => `<${f ? "button" : "div"} class="dst-r" ${f ? `data-dsf="${f}"` : ""}><span>${t}</span><b style="${color ? "color:" + color : ""}">${v}</b></${f ? "button" : "div"}>`;
  $("shop-body").innerHTML = `<div class="card"><div class="dst-h"><span class="dst-ic">${ERP_ICONS.cash}</span><div><b>Сумма долгов</b><div class="big">${sm(r.total)} <small>UZS</small></div></div></div>
      ${row("Сумма погашений", sm(r.repaid) + " UZS", "paid", "var(--green)")}${row("Остаток долгов", sm(r.left) + " UZS", "open")}
      ${row("Из них просрочено", sm(r.overdue) + " UZS", "overdue", r.overdue ? "var(--red)" : "")}</div>
    <div class="card"><div class="dst-h"><span class="dst-ic">${ERP_ICONS.person}</span><div><b>Кол-во должников</b><div class="big">${r.debtors} <small>${n(r.debtors, "клиент", "клиента", "клиентов").split(" ")[1]}</small></div></div></div>
      ${row("Погашенные", n(r.paid_n, "долг", "долга", "долгов"), "paid")}${row("Непогашенные", n(r.open_n, "долг", "долга", "долгов"), "open")}
      ${row("Просроченные", n(r.overdue_n, "долг", "долга", "долгов"), "overdue", r.overdue_n ? "var(--red)" : "")}</div>
    <div class="hint" style="font-size:12.5px;margin:0 6px">Нажмите на строку — откроется список этих долгов.</div>`;
  document.querySelectorAll("[data-dsf]").forEach(b => b.onclick = () => { debtFlt = b.dataset.dsf; debtTab = "debts"; debtQ = ""; shopSub = "debts"; renderShop(); window.scrollTo(0, 0); });
}
/* --- слайдер рекламы в кабинете клиента (тестовый бот XUPING Bonus TEST) --- */
async function shopSlides(items) {
  if (!items) { try { items = (await api("/api/shop/slides", {})).items; } catch (e) { $("shop-body").innerHTML = `<div class="card empty">${esc(e.message)}</div>`; return; } }
  if (shopSub !== "slides") return;
  const post = body => api("/api/shop/slides", body).then(r => { toast(r.msg); if (r.items) shopSlides(r.items); }).catch(e => toast(e.message));
  $("shop-body").innerHTML = `<div class="card"><div class="hint" style="font-size:12.5px">Картинки листаются сами в кабинете клиента (сейчас — тестовый бот «XUPING Bonus TEST»). Лучше широкие, 16:9 (например 1600×900). Ссылка — необязательно: пост в канале, товар.</div></div>
    ${items.map((x, i) => `<div class="card" style="padding:12px"><img src="${esc(x.url)}" style="width:100%;aspect-ratio:16/9;object-fit:cover;border-radius:14px;display:block;${x.active ? "" : "opacity:.4"}">
      <input data-slink="${x.id}" value="${esc(x.link)}" placeholder="ссылка (необязательно)" style="margin:10px 0 8px">
      <div style="display:flex;gap:6px;flex-wrap:wrap"><button class="btn btn-soft btn-sm" data-ssv="${x.id}">💾</button>
        <button class="btn btn-soft btn-sm" data-son="${x.id}" data-v="${x.active ? 0 : 1}">${x.active ? "Выключить" : "Включить"}</button>
        ${i ? `<button class="btn btn-soft btn-sm" data-smv="${x.id}" data-d="up">↑</button>` : ""}${i < items.length - 1 ? `<button class="btn btn-soft btn-sm" data-smv="${x.id}" data-d="down">↓</button>` : ""}
        <button class="btn btn-soft btn-sm" data-sdel="${x.id}" style="margin-left:auto">🗑</button></div></div>`).join("")}
    <div class="card"><b>＋ Новый слайд</b><input id="sl-link" placeholder="ссылка (необязательно)" style="margin:10px 0 8px">
      <label class="btn btn-main" style="width:100%;display:block;text-align:center">🖼 Выбрать картинку<input type="file" accept="image/*" id="sl-file" style="display:none"></label></div>`;
  document.querySelectorAll("[data-ssv]").forEach(b => b.onclick = () => post({action: "update", id: +b.dataset.ssv, link: document.querySelector(`[data-slink="${b.dataset.ssv}"]`).value}));
  document.querySelectorAll("[data-son]").forEach(b => b.onclick = () => post({action: "update", id: +b.dataset.son, active: !!+b.dataset.v}));
  document.querySelectorAll("[data-smv]").forEach(b => b.onclick = () => post({action: "update", id: +b.dataset.smv, move: b.dataset.d}));
  document.querySelectorAll("[data-sdel]").forEach(b => b.onclick = () => tg.showConfirm("Удалить слайд?", ok => ok && post({action: "update", id: +b.dataset.sdel, delete: true})));
  $("sl-file").onchange = async e => { const f = e.target.files[0]; if (!f) return; toast("Загружаю…");
    try { const img = await new Promise((ok, fail) => { const im = new Image();
        im.onload = () => { const k = Math.min(1, 1600 / im.width); const c = document.createElement("canvas"); c.width = Math.round(im.width * k); c.height = Math.round(im.height * k);
          c.getContext("2d").drawImage(im, 0, 0, c.width, c.height); URL.revokeObjectURL(im.src); ok(c.toDataURL("image/jpeg", 0.86)); };
        im.onerror = () => fail(new Error("Картинка не открылась")); im.src = URL.createObjectURL(f); });
      post({action: "add", image: img, link: $("sl-link").value}); } catch (err) { toast(err.message); } };
}
/* --- перенос из BILLZ (только владелец): скачать → магазины ↔ филиалы → разложить → проверить; можно отменить --- */
let bxTimer = null;
async function shopBxImport(r) {
  clearTimeout(bxTimer);
  if (!r) { try { r = await api("/api/shop/billz_import", {}); } catch (e) { $("shop-body").innerHTML = `<div class="card empty">${esc(e.message)}</div>`; return; } }
  if (shopSub !== "bximport") return;
  const st = r.status || {}, h = st.have || {}, d = st.done || {}, n = v => (+v || 0).toLocaleString("ru-RU");
  const post = (body, ask) => { const go = () => api("/api/shop/billz_import", body).then(x => { if (x.msg) toast(x.msg); shopBxImport(x); }).catch(e => toast(e.message));
    ask ? tg.showConfirm(ask, ok => ok && go()) : go(); };
  const opts = sel => `<option value="">— не переносить —</option>` + r.points.map(p => `<option value="${p.id}" ${p.id === sel ? "selected" : ""}>${esc(p.title)}</option>`).join("");
  const kv = (k, v) => `<div class="kv"><span>${k}</span><b>${v}</b></div>`;
  $("shop-body").innerHTML = `<div class="card"><b>1. Скачать из BILLZ</b>
      <div class="hint" style="font-size:12.5px;margin:4px 0 10px">Клиенты, бонусы, все чеки с товарами, продавцы, оплаты, возвраты, заметки, долги. В ERP пока ничего не меняется. Можно нажимать ещё раз — докачает новое.</div>
      ${kv("Клиентов", n(h.clients))}${kv("Чеков", n(h.orders))}${kv("Товаров в чеках", n(h.items))}${kv("Карточек с заметками", n(h.cards))}${kv("Долгов", n(h.debts))}
      ${st.step ? `<div class="hint" style="margin:10px 0 0;font-size:13px">${r.status.running ? "⏳ " : ""}${esc(st.step)}</div>` : ""}
      ${st.error ? `<div style="color:#fca5a5;font-size:12.5px;margin-top:6px">${esc(st.error)}</div>` : ""}
      ${st.incomplete ? `<div style="color:var(--red);font-size:13.5px;margin-top:8px;line-height:1.4"><b>Скачивание не закончилось</b> (сервер перезапускался). Заметки и долги ещё не скачаны.
        Нажмите «Скачать из BILLZ» — продолжит с места, уже скачанное заново не качает.</div>` : ""}
      <button class="btn btn-main" style="width:100%;margin-top:12px" id="bx-dl" ${st.running || !r.billz_on ? "disabled" : ""}>${st.running ? "⏳ Идёт…" : "📥 Скачать из BILLZ"}</button>
      ${r.billz_on ? "" : `<div class="hint" style="font-size:12px;margin-top:6px">BILLZ не подключён.</div>`}</div>
    <div class="card"><b>2. Магазины BILLZ → филиалы</b>
      <div class="hint" style="font-size:12.5px;margin:4px 0 10px">Связаны сами по номеру (87, 10, 94, 55). Чеки магазина без филиала не переносятся.</div>
      ${r.shops.length ? r.shops.map(x => `<div style="display:flex;gap:10px;align-items:center;margin:8px 0"><div style="flex:1"><b>${esc(x.name || x.id)}</b><div class="hint" style="font-size:12px">чеков: ${n(x.orders)}</div></div>
        <select data-bxs="${esc(x.id)}" style="flex:1;margin:0">${opts(x.point_id)}</select></div>`).join("") : `<div class="hint">Сначала скачайте.</div>`}</div>
    <div class="card"><b>3. Разложить по ERP</b>
      <div class="hint" style="font-size:12.5px;margin:4px 0 10px">Клиенты по номеру телефона (дополнить или создать), бонусы → баллы, заметки, чеки → «Все продажи» с пометкой BILLZ, долги. Клиентам ничего не отправляется. Повторно — добавит только новое.</div>
      ${kv("Перенесено чеков", n(d.sales))}${kv("Клиентов связано с BILLZ", n(d.clients))}${kv("Из них новых", n(d.new_clients))}
      ${st.applied ? kv("Последний раз", esc(st.applied)) : ""}
      ${st.result ? `<div style="white-space:pre-line;font-size:13px;margin-top:8px">${esc(st.result)}</div>` : ""}
      <button class="btn btn-main" style="width:100%;margin-top:12px" id="bx-ap" ${st.running || !h.orders ? "disabled" : ""}>📦 Разложить по ERP</button>
      ${d.sales || d.clients ? `<button class="btn btn-soft" style="width:100%;margin-top:8px" id="bx-un">↩️ Отменить перенос</button>` : ""}</div>
    <div class="card"><b>🔔 Напоминания по долгам из BILLZ</b>
      <div class="hint" style="font-size:12.5px;margin:4px 0 10px">Пока выключены — сначала проверьте долги. Включите, когда всё верно.</div>
      <button class="btn btn-soft" style="width:100%" id="bx-rm">${r.remind ? "🔕 Выключить" : "🔔 Включить"}</button></div>`;
  $("bx-dl").onclick = () => post({action: "download"});
  $("bx-ap").onclick = () => post({action: "apply"}, "Разложить данные BILLZ по ERP? Клиентам ничего не придёт.");
  if ($("bx-un")) $("bx-un").onclick = () => post({action: "undo"}, "Убрать всё, что перенесено из BILLZ?");
  $("bx-rm").onclick = () => post({action: "remind", on: !r.remind});
  document.querySelectorAll("[data-bxs]").forEach(el => el.onchange = () => post({action: "set_shop", shop_id: el.dataset.bxs, point_id: el.value ? +el.value : null}));
  if (st.running) bxTimer = setTimeout(() => shopSub === "bximport" && shopBxImport(), 5000);
}
/* --- отчёты --- */
async function shopReport(kind) {
  $("shop-body").innerHTML = pointChips("rpp") + `<div id="rp-body"><div class="card empty">Считаю…</div></div>` + dateBar();
  bindPointChips("rpp"); bindDateBar();
  const d = shopDay || {from: todayISO(), to: todayISO()};
  let r; try { r = await cpost({action: "report", kind, from: d.from, to: d.to, point_id: shopPoint}); } catch (e) { return toast(e.message); }
  if (shopSub !== "rep-" + kind) return;
  const kv = (k, v) => `<div class="kv"><span>${k}</span><b>${v}</b></div>`;
  const bars = (list, money = true) => { const mx = Math.max(1, ...list.map(x => x[1])); return list.map(([k, v]) => `<div class="rp-bar"><div class="inv-top"><span>${esc(k)}</span><b>${money ? sm(v) : v}</b></div><i style="width:${Math.max(2, v / mx * 100)}%"></i></div>`).join(""); };
  let h = "";
  if (kind === "svod") h = `<div class="cl-stats"><div class="card"><div class="hint">Выручка</div><b>${sm(r.total)}</b></div><div class="card"><div class="hint">Продаж</div><b>${r.count}</b></div>
      <div class="card"><div class="hint">Средний чек</div><b>${sm(r.avg)}</b></div><div class="card"><div class="hint">Клиентов</div><b>${r.clients}</b></div></div>
    <div class="card">${kv("Сумма без скидок", sm(r.amount))}${kv("Скидки", sm(r.discount))}${kv("Оплачено баллами", sm(r.points_spent))}${kv("Начислено баллов", sm(r.loyalty))}
      ${kv("Бонусы", sm(r.bonus))}${kv("Продано товаров, шт.", r.units)}${kv("Выдано в долг (не в выручке)", `<span style="color:var(--red)">${sm(r.debt)}</span>`)}${kv("Погашено долгов", `<span style="color:var(--green)">${sm(r.repaid)}</span>`)}${kv("Возвратов", r.returns)}</div>
    ${r.by_pay.length ? `<div class="card"><b>💳 По оплатам</b>${bars(r.by_pay)}</div>` : ""}
    ${r.by_point.length ? `<div class="card"><b>🏪 По магазинам</b>${bars(r.by_point)}</div>` : ""}
    ${r.by_day.length > 1 ? `<div class="card"><b>📅 По дням</b>${bars(r.by_day)}</div>` : ""}`;
  if (kind === "sellers") h = r.items.length ? r.items.map((x, i) => `<div class="card"><div class="inv-top"><b style="font-size:16px">${i + 1}. ${esc(x.name)}</b><b class="tx-a">${sm(x.total)}</b></div>
      <div class="pmeta" style="margin-top:6px"><span>${x.count} продаж · ср. чек ${sm(x.avg)}</span><span>${x.clients} клиентов</span></div>
      ${x.repaid ? `<div class="hint" style="font-size:12.5px;color:var(--green)">💳 в том числе погашения долгов ${sm(x.repaid)}</div>` : ""}
      ${x.debt ? `<div class="hint" style="font-size:12.5px;color:var(--red)">📝 в долг ${sm(x.debt)} — не засчитано, ждёт оплаты</div>` : ""}</div>`).join("") : `<div class="card empty">Продаж за период нет</div>`;
  if (kind === "clients") h = `<div class="cl-stats"><div class="card"><div class="hint">Покупали</div><b>${r.count}</b></div><div class="card"><div class="hint">Новые / повторные</div><b>${r.new} / ${r.repeat}</b></div></div>
    <div class="card" style="padding:4px 16px">${r.items.length ? r.items.map((x, i) => `<div class="tx" data-rcid="${x.id}"><div class="inv-top"><b>${i + 1}. ${esc(x.name || x.phone)}</b><b class="tx-a">${sm(x.total)}</b></div>
      <div class="pmeta"><span>${esc(x.phone)}</span><span>${x.count} пок. · ср. ${sm(x.avg)}</span></div></div>`).join("") : '<div class="empty">Покупок за период нет</div>'}</div>`;
  if (kind === "items") h = `<div class="cl-stats"><div class="card"><div class="hint">Продано товаров</div><b>${r.qty}</b></div><div class="card"><div class="hint">На сумму</div><b>${sm(r.total)}</b></div></div>
    <div class="card" style="padding:4px 16px">${r.items.length ? r.items.map((x, i) => `<div class="sale"><div class="inv-top"><b>${i + 1}. ${esc(x.name)}</b><b class="tx-a">${sm(x.sum)}</b></div>
      <div class="pmeta"><span>${esc(x.sku || "")}</span><span>${x.qty} шт.</span></div></div>`).join("") : '<div class="empty">Товаров из каталога за период не продавали</div>'}
      ${r.repaid ? `<div class="sale"><div class="inv-top"><b>💳 Погашения долгов</b><b class="tx-a">${sm(r.repaid)}</b></div></div>` : ""}
      ${r.free.qty ? `<div class="sale"><div class="inv-top"><b>Без товара (ввод суммой)</b><b class="tx-a">${sm(r.free.sum)}</b></div><div class="pmeta"><span>${r.free.qty} продаж</span></div></div>` : ""}</div>`;
  if (isDesk() && kind === "sellers" && r.items.length) h = `<div class="card tbl-w"><table class="tbl"><thead><tr><th>#</th><th>Продавец</th><th class="num">Продаж</th><th class="num">Средний чек</th><th class="num">Клиентов</th><th class="num">Погашения долгов</th><th class="num">В долг</th><th class="num">Сумма</th></tr></thead><tbody>
    ${r.items.map((x, i) => `<tr><td class="hint">${i + 1}</td><td><b>${esc(x.name)}</b></td><td class="num">${x.count}</td><td class="num">${sm(x.avg)}</td><td class="num">${x.clients}</td>
      <td class="num${x.repaid ? " grn" : ""}">${x.repaid ? sm(x.repaid) : "—"}</td><td class="num${x.debt ? " red" : ""}">${x.debt ? sm(x.debt) : "—"}</td><td class="num"><b>${sm(x.total)}</b></td></tr>`).join("")}</tbody></table></div>`;
  if (isDesk() && kind === "clients" && r.items.length) h = h.slice(0, h.indexOf('<div class="card" style="padding:4px 16px">')) + `<div class="card tbl-w"><table class="tbl"><thead><tr><th>#</th><th>Клиент</th><th>Телефон</th><th class="num">Покупок</th><th class="num">Средний чек</th><th class="num">Сумма</th></tr></thead><tbody>
    ${r.items.map((x, i) => `<tr data-rcid="${x.id}"><td class="hint">${i + 1}</td><td><b>${esc(x.name || "—")}</b></td><td class="nw">${esc(x.phone)}</td><td class="num">${x.count}</td><td class="num">${sm(x.avg)}</td><td class="num"><b>${sm(x.total)}</b></td></tr>`).join("")}</tbody></table></div>`;
  if (isDesk() && kind === "items" && r.items.length) h = h.slice(0, h.indexOf('<div class="card" style="padding:4px 16px">')) + `<div class="card tbl-w"><table class="tbl"><thead><tr><th>#</th><th>Товар</th><th>Артикул</th><th class="num">Кол-во</th><th class="num">Сумма</th></tr></thead><tbody>
    ${r.items.map((x, i) => `<tr><td class="hint">${i + 1}</td><td><b>${esc(x.name)}</b></td><td class="nw">${esc(x.sku || "—")}</td><td class="num">${x.qty} шт.</td><td class="num"><b>${sm(x.sum)}</b></td></tr>`).join("")}
    ${r.repaid ? `<tr><td></td><td><b>💳 Погашения долгов</b></td><td></td><td></td><td class="num"><b>${sm(r.repaid)}</b></td></tr>` : ""}
    ${r.free.qty ? `<tr><td></td><td><b>Без товара (ввод суммой)</b></td><td></td><td class="num">${r.free.qty} продаж</td><td class="num"><b>${sm(r.free.sum)}</b></td></tr>` : ""}</tbody></table></div>`;
  $("rp-body").innerHTML = h;
  document.querySelectorAll("[data-rcid]").forEach(b => b.onclick = () => openClient(+b.dataset.rcid));
}
function shopDrafts() {
  const list = shopS.drafts;
  $("shop-body").innerHTML = isDesk() && list.length ? `<div class="card tbl-w"><table class="tbl"><thead><tr><th>Продажа</th><th>Когда</th><th>Касса</th><th></th></tr></thead><tbody>
    ${list.map(d => `<tr><td><b>${esc(d.title)}</b></td><td class="nw">${d.when}</td><td>${esc(d.cashier)}</td>
      <td class="nw" style="text-align:right"><button class="btn btn-main btn-sm" data-dopen="${d.id}">Открыть</button> <button class="btn btn-soft btn-sm" data-ddel="${d.id}">Удалить</button></td></tr>`).join("")}</tbody></table></div>`
    : `<div class="card">${list.length ? list.map(d => `<div class="sale"><div class="inv-top"><b>${esc(d.title)}</b><span class="hint" style="font-size:12.5px">${d.when}</span></div>
      <div class="pmeta"><span>касса: ${esc(d.cashier)}</span></div>
      <div class="inv-act"><button class="btn btn-main btn-sm" data-dopen="${d.id}">Открыть</button><button class="btn btn-soft btn-sm" data-ddel="${d.id}">Удалить</button></div></div>`).join("")
    : `<div class="empty">Отложенных продаж нет</div>`}</div>`;
  document.querySelectorAll("[data-dopen]").forEach(b => b.onclick = () => { const d = list.find(x => x.id === +b.dataset.dopen);
    cart = Object.assign(newCart(), d.data._cart || {}, {draft_id: d.id, step: "details"}); shopTab = "sell"; shopSub = null; loadShop(); });
  document.querySelectorAll("[data-ddel]").forEach(b => b.onclick = () => tg.showConfirm("Удалить отложенную продажу?", ok => ok &&
    api("/api/shop/draft", {action: "delete", id: +b.dataset.ddel}).then(r => { toast(r.msg); loadShop(); })));
}
/* --- замороженные бонусы --- */
function shopBonus() {
  const list = shopS.bonuses || [], now = new Date().toISOString().slice(0, 10);
  const canB = shopS.me.perms.includes("bonus_edit");
  $("shop-body").innerHTML = (canB ? `<button class="btn btn-main" style="width:100%;margin-bottom:12px" id="bf-all">🧊 Разобрать все продажи по заметкам BILLZ</button>` : "") + `<div class="card"><div class="hint" style="font-size:12.5px;margin-bottom:8px">Бонусы за рассрочку (Uzum Nasiya, Iman, Variant, Anor Bank), срок — 210 дней. Размораживаете только вы и только после срока: бонус перейдёт в активные баллы, клиенту придёт сообщение.</div>
    ${list.length && isDesk() ? `</div><div class="card tbl-w"><table class="tbl"><thead><tr><th>Клиент</th><th>Телефон</th><th>Договор</th><th>Продажа</th><th class="num">Бонус</th><th>Срок</th><th></th></tr></thead><tbody>
      ${list.map(b => { const due = b.unfreeze_at.slice(0, 10) <= now, dd = b.unfreeze_at.slice(0, 10).split("-").reverse().join(".");
        return `<tr><td><b>${esc(b.name || "—")}</b></td><td class="nw">${esc(b.phone || "")}</td><td class="nw">${esc(b.contract || "—")}</td><td class="nw">${b.sale_id ? "#" + b.sale_id : "—"}</td>
        <td class="num"><b>${sm(b.amount)}</b></td><td class="nw${due ? " grn" : ""}">${due ? "✅ наступил" : "🧊 до"} ${dd}</td>
        <td class="nw" style="text-align:right">${due ? `<button class="btn btn-main btn-sm" data-unf="${b.id}">🔓 Разморозить</button>` : `<button class="btn btn-soft btn-sm" style="opacity:.55;cursor:not-allowed" disabled>🔒 Разморозить с ${dd}</button>`}</td></tr>`; }).join("")}</tbody></table>`
    : list.length ? list.map(b => { const due = b.unfreeze_at.slice(0, 10) <= now; return `<div class="sale"><div class="inv-top"><b>${esc(b.name || b.phone)}</b><b>${sm(b.amount)}</b></div>
      <div class="pmeta"><span>продажа №${b.sale_id}</span><span style="${due ? "color:var(--green);font-weight:700" : ""}">${due ? "✅ срок наступил" : "🧊 до"} ${b.unfreeze_at.slice(0, 10).split("-").reverse().join(".")}</span></div>
      ${b.contract ? `<div class="hint" style="font-size:12.5px">договор ${esc(b.contract)}</div>` : ""}
      ${due ? `<button class="btn btn-main btn-sm" style="margin-top:6px" data-unf="${b.id}">🔓 Разморозить</button>` : `<button class="btn btn-soft btn-sm" style="margin-top:6px;opacity:.55;cursor:not-allowed" disabled>🔒 Разморозить с ${b.unfreeze_at.slice(0, 10).split("-").reverse().join(".")}</button>`}</div>`; }).join("")
    : `<div class="empty">Замороженных бонусов нет</div>`}</div>`;
  if ($("bf-all")) $("bf-all").onclick = bfixAll;
  document.querySelectorAll("[data-unf]").forEach(b => b.onclick = () => tg.showConfirm("Клиент закрыл рассрочку? Разморозить бонус и перевести в баллы?", ok => ok &&
    api("/api/shop/unfreeze", {id: +b.dataset.unf}).then(r => { toast(r.msg); loadShop(); }).catch(e => toast(e.message))));
}
/* ERP → Бонусы → «Разобрать все»: все рассрочки всех клиентов одной таблицей (договор и «omagan / oldi» — из сообщений группы и заметок BILLZ) */
async function bfixAll() {
  $("shop-body").innerHTML = `<div class="card empty">Собираю рассрочки всех клиентов…</div>`;
  let r; try { r = await cpost({action: "bfix_all"}); } catch (e) { toast(e.message); return shopBonus(); }
  if (shopSub !== "bonus") return;
  const ST = {freeze: ["❄️ заморозить", "grn"], ask: ["❓ нет «omagan / oldi» — решите", ""], oldi: ["бонус уже получил", ""], other: ["не Uzum — пока пропуск", ""], done: ["✔️ уже разложено", ""]};
  const t = r.total, rows = r.rows || [];
  let flt = "freeze";
  const draw = () => {
    const list = rows.filter(x => flt === "all" || x.status === flt);
    $("bfa-body").innerHTML = list.length ? `<div class="card tbl-w"><table class="tbl"><thead><tr><th>Клиент</th><th>Телефон</th><th>Договор</th><th>Дата</th><th>Откуда</th><th class="num">Сумма</th><th class="num">В замороженный</th><th>Что сделаю</th></tr></thead><tbody>
      ${list.map(x => `<tr><td><b>${esc(x.name || "—")}</b></td><td class="nw">${esc(x.phone)}</td><td class="nw">${esc(x.contract || "—")}</td><td class="nw">${esc(x.date || "")}</td><td class="nw hint">${esc(x.src)}</td>
        <td class="num">${sm(x.total)}</td><td class="num"><b>${x.status === "freeze" || x.status === "ask" || x.status === "done" ? sm(x.frozen) : "—"}</b></td>
        <td>${x.status === "ask" ? `<label class="chk" style="margin:0"><input type="checkbox" data-bfa="${x.client_id}:${esc(x.key)}">заморозить</label>` : `<span class="${ST[x.status][1]}">${x.why ? esc(x.why) : ST[x.status][0]}</span>`}${x.short ? ' <span class="red">· мало баллов</span>' : ""}</td></tr>`).join("")}</tbody></table></div>`
      : `<div class="card empty">Здесь пусто</div>`;
    document.querySelectorAll("[data-bff]").forEach(b => b.classList.toggle("on", b.dataset.bff === flt));
  };
  $("shop-body").innerHTML = `<button class="btn btn-soft" style="margin-bottom:12px" id="bfa-back">‹ Назад к бонусам</button>
    <div class="card"><div class="hint" style="font-size:12.5px">Все продажи с рассрочкой. Договор и «omagan / oldi» — из сообщений группы и из заметки BILLZ.
      «omagan» — 29% из баллов в замороженный по договору. Сразу ничего не меняется.</div>
      <div class="kv"><span>❄️ Заморозить</span><b>${t.freeze} · ${sm(t.sum)} UZS</b></div>${t.short ? `<div class="kv"><span>из них мало баллов (пропущу)</span><b class="red">${t.short}</b></div>` : ""}
      <div class="kv"><span>❓ Решить самому</span><b>${t.ask}</b></div><div class="kv"><span>Бонус уже получил / пропуск (не Uzum, dumi bor)</span><b>${t.oldi} / ${t.other}</b></div>
      <div class="kv"><span>✔️ Уже разложено</span><b>${t.done}</b></div>
      <button class="btn btn-main" style="width:100%;margin-top:10px" id="bfa-run">✅ Разложить все (${t.freeze}${t.ask ? " + отмеченные" : ""})</button></div>
    <div class="chips"><button data-bff="freeze">❄️ Заморозить · ${t.freeze}</button><button data-bff="ask">❓ Решить · ${t.ask}</button><button data-bff="oldi">Получил · ${t.oldi}</button><button data-bff="other">Пропуск · ${t.other}</button><button data-bff="done">Разложено · ${t.done}</button><button data-bff="all">Все · ${rows.length}</button></div>
    <div id="bfa-body"></div>`;
  const picked = new Set();
  document.querySelectorAll("[data-bff]").forEach(b => b.onclick = () => { flt = b.dataset.bff; draw(); bindPick(); });
  const bindPick = () => document.querySelectorAll("[data-bfa]").forEach(i => { i.checked = picked.has(i.dataset.bfa); i.onchange = () => i.checked ? picked.add(i.dataset.bfa) : picked.delete(i.dataset.bfa); });
  draw(); bindPick();
  $("bfa-back").onclick = shopBonus;
  $("bfa-run").onclick = () => tg.showConfirm(`Разложить ${t.freeze + picked.size} договоров в замороженный?`, async ok => {
    if (!ok) return;
    $("bfa-run").disabled = true; $("bfa-run").textContent = "Раскладываю…";
    try { const res = await cpost({action: "bfix_all_run", picks: [...picked]}); toast(res.msg); await loadShop(); bfixAll(); } catch (e) { toast(e.message); $("bfa-run").disabled = false; } });
}
/* --- настройки --- */
/* --- профиль (кружок сверху): имя, компания, магазин; сменить магазин / компанию, настройки, помощь, выйти --- */
function erpInit(n) { const w = String(n || "?").trim().split(/\s+/); return ((w[0] || "?")[0] + (w[1] ? w[1][0] : "")).toUpperCase(); }
const ptTitle = id => ((shopS.points || []).find(p => p.id === id) || {}).title || "";
/* Плавный переход между RADI ERP и RADI Team: экран уходит вглубь, свечение, потом новая страница (без заставки). */
function xfGo(url, toErp) {
  if (document.body.classList.contains("xf-out")) return;
  const dark = toErp && erpThemeGet() !== "light";
  if (toErp) try { sessionStorage.setItem("radi_xf", dark ? "dark" : "light"); } catch (e) {}
  let o = $("xfade"); if (!o) { o = document.createElement("div"); o.id = "xfade"; o.innerHTML = '<i class="xf-orb"></i>'; document.body.appendChild(o); }
  o.className = toErp ? (dark ? "to-dark" : "to-light") : "";
  try { window.RadiApp.setBars(toErp ? (dark ? "#000000" : "#f5f5f7") : "#06050c", toErp && !dark); } catch (e) {}
  try { tg.HapticFeedback.impactOccurred("soft"); } catch (e) {}
  requestAnimationFrame(() => requestAnimationFrame(() => { o.classList.add("on"); document.body.classList.add("xf-out"); }));
  setTimeout(() => location.replace(url), 560);
}
/* RADI ERP → RADI Team (кабинет сотрудника) без второго входа. В Telegram — тот же кабинет, просто другой раздел. */
async function openTeam() {
  if (!IS_APP) { invSheetClose(); return show(data && data.is_employee ? "me" : "team"); }
  let t = ""; try { t = localStorage.getItem("radi_team_token") || ""; } catch (e) {}
  if (!t) {
    const b = $("pf-team"); if (b) { b.disabled = true; b.textContent = "Открываю…"; }
    try { const r = await (await fetch("/api/app/team_token", {method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({appToken: appToken.get()})})).json();
      if (!r.ok) { if (b) { b.disabled = false; b.textContent = "👥 Войти в RADI Team"; } return toast(r.msg || "Не получилось"); }
      t = r.token; localStorage.setItem("radi_team_token", t);
    } catch (e) { if (b) { b.disabled = false; b.textContent = "👥 Войти в RADI Team"; } return toast("Нет связи"); }
  }
  xfGo("/?app=team", false);
}
function profileSheet() {
  const me = shopS.me, cos = shopS.companies || [], pts = (shopS.points || []).filter(p => p.active);
  const coT = (cos.find(x => x.id === shopS.company) || {}).title || "";
  const where = me.point_id ? ptTitle(me.point_id) : (shopPoint ? ptTitle(shopPoint) : "все магазины");
  invSheet(`<div class="pf-top"><div class="pf-ava">${me.ava_v ? `<img src="/avatar/${me.id}.jpg?v=${me.ava_v}" alt="">` : esc(erpInit(me.name))}</div><b>${esc(me.name || "")}</b><span>${esc(coT)}${coT ? " · " : ""}${esc(where)}</span>
      <span style="font-size:13px">${esc(me.role_title || "")}</span></div>
    ${me.team ? `<button class="btn btn-main pf-team" id="pf-team">👥 Войти в RADI Team</button>` : ""}
    ${!me.point_id && pts.length > 1 ? `<button class="pf-btn" id="pf-pt">Сменить магазин</button>` : ""}
    ${cos.length > 1 ? `<button class="pf-btn" id="pf-co">Сменить компанию</button>` : ""}
    <button class="pf-btn" id="pf-set">Настройки</button>
    <button class="pf-btn" id="pf-help">Нужна помощь?</button>
    ${IS_APP ? `<button class="pf-btn red" id="pf-out">Выйти из аккаунта</button>` : ""}`);
  if ($("pf-pt")) $("pf-pt").onclick = pointPicker;
  if ($("pf-team")) $("pf-team").onclick = openTeam;
  if ($("pf-co")) $("pf-co").onclick = () => { invSheetClose(); companyPicker(false); };
  $("pf-set").onclick = () => { invSheetClose(); shopTab = "menu"; shopSub = "set"; shopSubPrev = null; setSec = null; shopGo(); };
  $("pf-help").onclick = helpSheet;
  if ($("pf-out")) $("pf-out").onclick = () => { invSheetClose(); appLogout(); };
}
function pointPicker() {
  const pts = shopS.points.filter(p => p.active);
  invSheet(`<h3>Сменить магазин</h3><div class="hint" style="margin:-6px 0 6px;font-size:13px">Главная, продажи и отчёты покажут выбранный магазин. Новые продажи пойдут в него.</div>
    ${[[0, "Все магазины"]].concat(pts.map(p => [p.id, p.title])).map(([id, t]) => `<button class="pt-opt ${(shopPoint || 0) === id ? "on" : ""}" data-ptp="${id}"><b>${esc(t)}</b><span>${(shopPoint || 0) === id ? "✓" : ""}</span></button>`).join("")}
    <button class="btn btn-soft" style="width:100%;margin-top:14px" id="is-cancel">Отмена</button>`);
  $("is-cancel").onclick = invSheetClose;
  document.querySelectorAll("[data-ptp]").forEach(b => b.onclick = () => { setPoint(+b.dataset.ptp); invSheetClose();
    toast(shopPoint ? "Магазин: " + ptTitle(shopPoint) : "Все магазины"); loadShop(); });
}
function helpSheet() {
  const q = (t, a) => `<div style="padding:10px 0;border-bottom:1px solid var(--line)"><b style="font-size:15px">${t}</b><div class="hint" style="font-size:13.5px;margin-top:3px;line-height:1.4">${a}</div></div>`;
  invSheet(`<h3>Нужна помощь?</h3>
    ${q("Как продать", "Внизу «Продажа» → сумма или товары из каталога → клиент → оплата → «Продать».")}
    ${q("Как принять долг", "Меню → «Долги клиентов» → нажмите на долг → «Погасить». Или в карточке клиента.")}
    ${q("Как найти клиента", "Меню → «Все клиенты» → поиск: имя, номер, заметка, № чека.")}
    ${q("Не вижу раздел или кнопку", "Значит, у вас нет доступа к нему. Доступы выдаёт руководитель.")}
    ${q("Что-то не работает", "Обновите страницу (потяните вниз или Ctrl+F5). Не помогло — сделайте скриншот и отправьте руководителю.")}
    <button class="btn btn-soft" style="width:100%;margin-top:14px" id="is-cancel">Понятно</button>`);
  $("is-cancel").onclick = invSheetClose;
}
/* --- настройки: список разделов (как в BILLZ) → раздел --- */
let setSec = null;
const SET_SECS = {profile: "Профиль", ui: "Интерфейс", shops: "Магазины", money: "Валюты и оплаты", loyalty: "Баллы лояльности", promo: "Промокоды", tags: "Этикетка", xpbot: "XUPING Bonus из ERP", exch: "Дни обмена", cf: "Поля клиента"};
/* Настройки → «🗂 Поля клиента»: списки значений 4 полей; группы BILLZ, которые программа не разложила сама — владелец относит к полю */
async function cfSettings(back, r) {
  $("sh-title").textContent = "Поля клиента";
  if (!r) try { r = await api("/api/shop/settings", {action: "cf_get"}); } catch (e) { $("shop-body").innerHTML = back + `<div class="card empty">${esc(e.message)}</div>`; return; }
  if (shopSub !== "set" || setSec !== "cf") return;
  shopS.client_cf = {keys: r.keys, opts: r.opts};
  const U = r.unsorted || [];
  $("shop-body").innerHTML = back + (U.length ? `<div class="card"><h3>📥 Группы из BILLZ — куда отнести?</h3>
      <div class="hint" style="font-size:13px;margin:-4px 0 10px">Программа не знает, город это или тип магазина. Нажмите поле — у всех клиентов с этой группой оно заполнится (где уже выбрано — не меняется).</div>
      ${U.map(([g, n], i) => `<div class="cfu"><div><b>${esc(g)}</b><span class="hint"> · ${n} клиент.</span></div><div class="cfu-b">${r.keys.map(([k, t, ic]) => `<button class="btn btn-soft btn-sm" data-cfg="${i}" data-to="${k}">${ic} ${t}</button>`).join("")}
        <button class="btn btn-soft btn-sm cc-red" data-cfg="${i}" data-to="skip">🗑 Удалить</button></div></div>`).join("")}</div>` : "")
    + r.keys.map(([k, t, ic]) => `<div class="card"><h3>${ic} ${t}</h3><div class="cf-vals">${(r.opts[k] || []).map((v, i) => `<span class="cf-v">${esc(v)}<button data-cfx="${k}" data-i="${i}" title="Убрать">✕</button></span>`).join("") || '<span class="hint">пока пусто</span>'}</div>
      <div class="cl-srch" style="margin-top:10px"><input id="cfa-${k}" maxlength="40" placeholder="Новое значение" style="margin:0"><button class="btn btn-main btn-sm" data-cfa="${k}" style="flex:none;padding:0 16px;height:44px">＋ Добавить</button></div></div>`).join("");
  const save = (key, values) => api("/api/shop/settings", {action: "cf_set", key, values}).then(x => { toast(x.msg); if (x.ok) cfSettings(back, x); }).catch(e => toast(e.message));
  document.querySelectorAll("[data-cfx]").forEach(b => b.onclick = () => { const k = b.dataset.cfx; save(k, r.opts[k].filter((_, i) => i !== +b.dataset.i)); });
  document.querySelectorAll("[data-cfa]").forEach(b => b.onclick = () => { const k = b.dataset.cfa, v = $("cfa-" + k).value.trim(); if (!v) return toast("Введите значение"); save(k, [...(r.opts[k] || []), v]); });
  document.querySelectorAll("[data-cfg]").forEach(b => b.onclick = () => { b.disabled = true;
    api("/api/shop/settings", {action: "cf_set", group: U[+b.dataset.cfg][0], to: b.dataset.to}).then(x => { toast(x.msg); if (x.ok) cfSettings(back, x); else b.disabled = false; }).catch(e => { b.disabled = false; toast(e.message); }); });
  if ($("set-back")) $("set-back").onclick = () => { setSec = null; renderShop(); };
}
/* Настройки → «🔁 Дни обмена»: в какие дни клиент может взять QR обмена (по умолчанию только пятница) — только владелец */
async function exchDaysSettings(back) {
  $("sh-title").textContent = "Дни обмена";
  let r; try { r = await api("/api/shop/settings", {action: "exch_days_get"}); } catch (e) { $("shop-body").innerHTML = back + `<div class="card empty">${esc(e.message)}</div>`; return; }
  if (shopSub !== "set" || setSec !== "exch") return;
  const NM = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"], sel = new Set(r.days || [4]);
  $("shop-body").innerHTML = back + `<div class="card"><h3>🔁 Дни обмена</h3>
      <div class="hint" style="font-size:13px;margin:-4px 0 10px">В эти дни клиент в кабинете XUPING Bonus может взять QR-код обмена (1 обмен в день). Для теста можно включить ещё день, потом снять.</div>
      ${NM.map((n, i) => `<label class="sw-row" style="cursor:pointer"><b>${n}</b><span class="sw"><input type="checkbox" data-xd="${i}" ${sel.has(i) ? "checked" : ""}><span></span></span></label>`).join("")}
      <button class="btn btn-main" style="width:100%;margin-top:12px" id="xd-save">Сохранить</button></div>`;
  $("xd-save").onclick = () => { const days = [...document.querySelectorAll("[data-xd]")].filter(x => x.checked).map(x => +x.dataset.xd);
    api("/api/shop/settings", {action: "exch_days", days}).then(x => { toast(x.msg); if (x.ok) exchDaysSettings(back); }).catch(e => toast(e.message)); };
  if ($("set-back")) $("set-back").onclick = () => { setSec = null; renderShop(); };
}
/* Настройки → «Этикетка»: шаблон ценника с живым предпросмотром (сохраняется для всех) */
let tagEd = null;
/* Настройки → «XUPING Bonus из ERP»: одной кнопкой всех клиентов XUPING перевести (и вернуть на BILLZ) — только владелец */
async function xpBotSettings(back) {
  $("sh-title").textContent = "XUPING Bonus из ERP";
  $("shop-body").innerHTML = back + `<div class="card empty">Загрузка…</div>`;
  let r; try { r = await api("/api/shop/settings", {action: "trial_all_get"}); } catch (e) { $("shop-body").innerHTML = back + `<div class="card empty">${esc(e.message)}</div>`; return; }
  if (shopSub !== "set" || setSec !== "xpbot") return;
  if (!r.ok) { $("shop-body").innerHTML = back + `<div class="card empty">${esc(r.msg)}</div>`; return; }
  $("shop-body").innerHTML = back + `<div class="card">
      <h3>📲 Все клиенты XUPING → RADI ERP</h3>
      <div style="display:flex;gap:10px;margin:6px 0 12px">
        <div class="card cc-tile${r.on ? " acc" : ""}" style="flex:1;margin:0"><div class="cc-t">Сейчас</div><div class="cc-v">${r.on ? "из ERP" : "из BILLZ"}</div></div>
        <div class="card cc-tile" style="flex:1;margin:0"><div class="cc-t">Клиентов из ERP</div><div class="cc-v">${sm(r.erp)} <small class="hint">из ${sm(r.total)}</small></div></div></div>
      <div class="hint" style="font-size:13px;line-height:1.5">В боте XUPING Bonus кабинет клиента — из RADI ERP: баллы, замороженные бонусы, рассрочки, покупки и долги
        компании XUPING. Вход в бот — и тем, кого нет в BILLZ. Новые клиенты XUPING — тоже сразу из ERP.<br>
        «Спасибо за покупку» — как раньше (из BILLZ), чтобы не было двойных сообщений.</div>
      ${r.on ? `<button class="btn btn-soft cc-red" style="width:100%;margin-top:14px" id="xa-off">↩️ Вернуть всех на BILLZ</button>`
        : `<button class="btn btn-main" style="width:100%;margin-top:14px" id="xa-on">📲 Перевести всех клиентов XUPING в ERP</button>`}
      <div class="hint" style="font-size:12px;margin-top:8px">Клиентов, которым «пробно» включено вручную в карточке, кнопка «Вернуть» не трогает.</div></div>`;
  const go = on => tg.showConfirm(on ? `Перевести всех клиентов XUPING (${sm(r.total)}) в XUPING Bonus из ERP?` : "Вернуть всех клиентов XUPING на BILLZ?", ok => ok &&
    api("/api/shop/settings", {action: "trial_all", on}).then(x => { toast(x.msg); xpBotSettings(back); }).catch(e => toast(e.message)));
  if ($("xa-on")) $("xa-on").onclick = () => go(true);
  if ($("xa-off")) $("xa-off").onclick = () => go(false);
  if ($("set-back")) $("set-back").onclick = () => { setSec = null; renderShop(); };
}
function tagSettings(back) {
  if (!tagEd) tagEd = JSON.parse(JSON.stringify(tagLayout()));
  const L = tagEd, [w, h] = tagSize(), sc = isDesk() ? Math.min(300 / w, 220 / h) : Math.min(180 / w, 104 / h);
  const sample = {name: "KOMPLEKT / НАБОР", price: 1250000, sku: "RCO-78030", barcode: "2000000031842"};
  const seg = (k, cur, list) => `<div class="seg tg-seg">${list.map(([v, t]) => `<button data-tv="${k}:${v}" class="${String(cur) === String(v) ? "on" : ""}">${t}</button>`).join("")}</div>`;
  const rng = (k, v, min, max, st, unit) => `<div class="tg-r"><input type="range" data-tr="${k}" min="${min}" max="${max}" step="${st}" value="${v}"><b>${unit(v)}</b></div>`;
  const tgBtns = `<button class="btn btn-main" style="width:100%;margin-top:12px" id="tg-save">Сохранить для всех</button>
      <div style="display:flex;gap:8px;margin-top:8px"><button class="btn btn-soft" style="flex:1" id="tg-tp">🖨 Тестовая печать</button><button class="btn btn-soft" style="flex:1" id="tg-reset">Сбросить</button></div>
      <div class="hint" style="font-size:12px;margin-top:10px">Шаблон один для всех компьютеров и телефонов. Размер этикетки запоминается на этом устройстве.</div>`;
  const rowEd = (r, i) => `<div class="card tg-row ${r.show ? "" : "off"}" data-ti="${i}">
      <div class="tg-rh"><label class="sw"><input type="checkbox" data-tsw="${i}" ${r.show ? "checked" : ""}><span></span></label><b>${TAG_ROWS[r.k]}</b>
        <span style="margin-left:auto;display:flex;gap:6px"><button class="sh-icon" data-tup="${i}" ${i ? "" : "disabled"} title="Выше">↑</button><button class="sh-icon" data-tdn="${i}" ${i < L.rows.length - 1 ? "" : "disabled"} title="Ниже">↓</button></span></div>
      ${r.show ? (r.k === "b" ? `<div class="f-lbl">Высота штрихкода</div>${rng(i + ":h", r.h, 0, 90, 5, v => +v ? v + " %" : "авто")}`
        : `<div class="f-lbl">Выравнивание</div>${seg(i + ":al", r.al, [["l", "Слева"], ["c", "По центру"], ["r", "Справа"]])}
          <div class="f-lbl">Размер шрифта</div>${rng(i + ":size", r.size, 40, 250, 5, v => v + " %")}
          <div class="f-lbl">Жирность</div>${seg(i + ":w", r.w, [[400, "Обычный"], [600, "Полужирный"], [800, "Жирный"]])}
          <div class="f-lbl">Курсив</div>${seg(i + ":it", r.it ? 1 : 0, [[0, "Нет"], [1, "Да"]])}`)
        + `<div class="f-lbl">Сдвиг по вертикали</div>${rng(i + ":dy", r.dy, -4, 4, 0.25, v => (+v > 0 ? "+" : "") + v + " мм")}` : ""}</div>`;
  $("shop-body").innerHTML = back + `<div class="tg-wrap"><div class="tg-ed">
      <div class="card"><div class="f-lbl" style="margin-top:0">Размер этикетки, мм</div>
        <div class="seg tg-seg">${TAG_SIZES.map(z => `<button data-tz="${z.join("x")}" class="${z.join("x") === tagSize().join("x") ? "on" : ""}">${z[0]}×${z[1]}</button>`).join("")}</div>
        <div class="f-lbl">Расположение строк</div>${seg("fit", L.fit, [["space-between", "Растянуть"], ["flex-start", "Сверху"], ["center", "По центру"], ["space-evenly", "Равномерно"]])}</div>
      ${L.rows.map(rowEd).join("")}</div>
    <div class="tg-side"><div class="card"><div class="f-lbl" style="margin-top:0">Предпросмотр · ${w}×${h} мм</div>
      <div class="dk-prev"><style>${tagCSS(w, h).replace(/@page[^}]*}|html,body[^}]*}/g, "").replace(/\.(lbl|n|p|s|b|d)\b/g, ".dk-prev .$1")}</style>
        <div id="tg-pv" style="transform:scale(${sc / 3.78});transform-origin:center">${tagHTML(sample, L)}</div></div>
      ${isDesk() ? tgBtns : ""}</div></div></div>${isDesk() ? "" : `<div class="card">${tgBtns}</div>`}`;
  if ($("set-back")) $("set-back").onclick = () => { tagEd = null; setSec = null; renderShop(); };
  const redraw = () => { const y = window.scrollY; tagSettings(back); window.scrollTo(0, y); };
  const setv = (i, f, v) => { if (i === "fit") L.fit = v; else L.rows[+i][f] = v; };
  document.querySelectorAll("[data-tv]").forEach(b => b.onclick = () => { const [i, f, v] = b.dataset.tv.split(":").length === 2 ? ["fit", "", b.dataset.tv.split(":")[1]] : b.dataset.tv.split(":");
    setv(i, f, f === "w" ? +v : f === "it" ? v === "1" : v); redraw(); });
  const unit = {h: v => +v ? v + " %" : "авто", size: v => v + " %", dy: v => (+v > 0 ? "+" : "") + v + " мм"};
  document.querySelectorAll("[data-tr]").forEach(inp => { inp.oninput = () => { const [i, f] = inp.dataset.tr.split(":"); L.rows[+i][f] = +inp.value;
      inp.nextElementSibling.textContent = unit[f](inp.value); $("tg-pv").innerHTML = tagHTML(sample, L); }; });
  document.querySelectorAll("[data-tsw]").forEach(c => c.onchange = () => { L.rows[+c.dataset.tsw].show = c.checked; redraw(); });
  document.querySelectorAll("[data-tup]").forEach(b => b.onclick = () => { const i = +b.dataset.tup; [L.rows[i - 1], L.rows[i]] = [L.rows[i], L.rows[i - 1]]; redraw(); });
  document.querySelectorAll("[data-tdn]").forEach(b => b.onclick = () => { const i = +b.dataset.tdn; [L.rows[i + 1], L.rows[i]] = [L.rows[i], L.rows[i + 1]]; redraw(); });
  document.querySelectorAll("[data-tz]").forEach(b => b.onclick = () => { try { localStorage.setItem("radi_tag_size", JSON.stringify(b.dataset.tz.split("x").map(Number))); } catch (e) {} redraw(); });
  $("tg-reset").onclick = () => { tagEd = TAG_DEF(); redraw(); toast("Как было по умолчанию — нажмите «Сохранить», чтобы применить"); };
  $("tg-tp").onclick = () => printTags([{x: sample, n: 1}], L);
  $("tg-save").onclick = () => api("/api/shop/settings", {action: "settings", tag_layout: L}).then(r => { toast(r.msg); if (r.ok) { shopS.settings.tag_layout = JSON.parse(JSON.stringify(L)); loadShop(true); } }).catch(e => toast(e.message));
}
function shopSettings() {
  const S = shopS, st = S.settings, me = S.me, P = me.perms, own = me.role === "owner", set = P.includes("settings");
  const coT = ((S.companies || []).find(x => x.id === S.company) || {}).title || "";
  ptGuard = null;
  if (setSec && !SET_SECS[setSec]) setSec = null;
  if (setSec !== "tags") tagEd = null;
  if (setSec && !["profile", "ui"].includes(setSec) && !set) setSec = null;
  const back = isDesk() && setSec ? `<button class="set-back" id="set-back">‹ Все настройки</button>` : "";
  if (!setSec) {
    const row = (k, ic, t, sub) => `<button class="row-btn" data-ss="${k}"><span class="ri">${ic}</span><span class="rt"><b>${t}</b><span>${sub}</span></span><span class="ra">›</span></button>`;
    $("shop-body").innerHTML = `<div class="card"><button class="set-me" data-ss="profile"><span class="pf-ava">${esc(erpInit(me.name))}</span>
        <span><b>${esc(me.name || "")}</b><span>${esc(me.role_title)}${me.login ? " · 🔑 " + esc(me.login) : ""}${coT ? " · " + esc(coT) : ""}</span></span></button></div>
      <div class="card set-list">${row("profile", "👤", "Профиль", "Имя · Пароль")}${row("ui", "🌗", "Интерфейс", "Язык · Тема")}</div>
      ${set || own ? `<div class="card set-list">${set ? row("shops", "🏪", "Магазины", "Список магазинов") : ""}
        ${own ? row("staff", "💼", "Сотрудники и роли", "Сотрудники · Роли · Доступы") : ""}
        ${set ? row("money", "💵", "Валюты и оплаты", "Валюты · Тип оплат") : ""}</div>` : ""}
      ${set ? `<div class="card set-list">${row("loyalty", "🎁", "Баллы лояльности", "% · оплата баллами · сгорание")}${row("promo", "🏷", "Промокоды", `${(S.promos || []).length} шт.`)}</div>
      <div class="card set-list">${row("tags", "🖨", "Этикетка (ценник)", "Расположение · Размер · Жирность")}</div>` : ""}
      ${own ? `<div class="card set-list">${row("xpbot", "📲", "XUPING Bonus из ERP", "Все клиенты XUPING — кабинет из RADI ERP")}${row("exch", "🔁", "Дни обмена", "когда клиент может взять QR обмена")}${row("cf", "🗂", "Поля клиента", "Город · Тип магазина · Чей клиент · Тип оплаты")}</div>` : ""}`;
    document.querySelectorAll("[data-ss]").forEach(b => b.onclick = () => {
      if (b.dataset.ss === "staff") { shopCoPage = S.company; shopSub = "company"; shopSubPrev = "set"; renderShop(); window.scrollTo(0, 0); return; }
      setSec = b.dataset.ss; renderShop(); window.scrollTo(0, 0); });
    return;
  }
  const opt = (list, cur, empty) => (empty ? `<option value="">${empty}</option>` : "") + list.map(([v, t]) => `<option value="${v}" ${String(v) === String(cur) ? "selected" : ""}>${esc(t)}</option>`).join("");
  const post = body => api("/api/shop/settings", body).then(r => { toast(r.msg); if (r.ok) loadShop(); }).catch(e => toast(e.message));
  let h = "";
  if (setSec === "tags") return tagSettings(back);
  if (setSec === "xpbot") return xpBotSettings(back);
  if (setSec === "exch") return exchDaysSettings(back);
  if (setSec === "cf") return cfSettings(back);
  if (setSec === "profile") h = `<div class="card"><div class="set-me" style="cursor:default"><span class="pf-ava">${esc(erpInit(me.name))}</span>
        <span><b>${esc(me.name || "")}</b><span>${esc(me.role_title)}${coT ? " · " + esc(coT) : ""} · ${esc(me.point_id ? ptTitle(me.point_id) : "все магазины")}</span></span></div>
      <div class="hint" style="font-size:12.5px;margin-top:10px">Имя берётся из RADI TEAM. Поменять имя, роль или магазин может руководитель.</div></div>
    <div class="card"><h3>🔑 Пароль</h3>${me.login ? `<div class="hint" style="font-size:13px;margin-bottom:8px">Логин: <b>${esc(me.login)}</b></div>
      <div class="f-lbl">Старый пароль</div><input id="mp-old" type="password" autocomplete="current-password">
      <div class="f-lbl">Новый пароль (не короче 6 символов)</div><input id="mp-new" type="password" autocomplete="new-password">
      <div class="f-lbl">Новый пароль ещё раз</div><input id="mp-new2" type="password" autocomplete="new-password">
      <button class="btn btn-main" style="width:100%;margin-top:10px" id="mp-save">Сменить пароль</button>`
      : `<div class="hint" style="font-size:13px">Вход по логину и паролю у вас не настроен — вы входите через Telegram. Логин и пароль выдаёт руководитель.</div>`}</div>`;
  if (setSec === "ui") h = `<div class="card"><h3>Тема</h3><div class="hint" style="font-size:12.5px;margin:-4px 0 10px">День — светлая, ночь — тёмная.</div>${themeSwitch()}</div>
    <div class="card"><h3>Язык</h3><div class="pt-opt on" style="cursor:default;border:0"><b>Русский</b><span>✓</span></div>
      <div class="hint" style="font-size:12.5px">Узбекский язык для ERP добавим позже.</div></div>`;
  if (setSec === "shops") h = `<div class="card set-list">${S.points.map(p => `<div class="row-btn" style="cursor:default"><span class="ri">🏪</span><span class="rt"><b>${esc(p.title)}</b>
      <span>${esc(p.address || "без адреса")}${p.active ? "" : " · не работает"}</span></span></div>`).join("") || `<div class="empty">Магазинов пока нет</div>`}</div>
    ${own ? `<button class="btn btn-soft" style="width:100%" id="sp-edit">Изменить / добавить магазин</button>` : `<div class="hint" style="font-size:12.5px;margin:0 4px">Магазины добавляет руководитель.</div>`}`;
  if (setSec === "money") h = `<div class="card"><h3>💱 Валюты</h3><div class="hint" style="font-size:12.5px;margin:-4px 0 8px">Курс для цены прихода товара (в долларах или юанях). Продажи — в сумах (UZS).</div>
      <div class="two"><div><div class="f-lbl" style="margin-top:0">1 USD =</div><input id="fx-usd" inputmode="decimal" value="${(S.fx || {}).USD || ""}"></div>
        <div><div class="f-lbl" style="margin-top:0">1 CNY =</div><input id="fx-cny" inputmode="decimal" value="${(S.fx || {}).CNY || ""}"></div></div>
      <button class="btn btn-main" style="width:100%;margin-top:10px" id="fx-save">Сохранить курсы</button></div>
    <div class="card"><h3>💳 Типы оплаты</h3><div class="hint" style="font-size:12.5px;margin:-4px 0 10px">Название · вид · включён. Удалять нельзя (на них старые продажи) — ненужный просто выключите.</div>
      <div id="pt-list"></div>
      <button class="btn btn-soft" style="width:100%;margin-top:10px" id="pt-add">＋ Добавить тип оплаты</button></div>
    <div class="bottom-bar dk-stick" style="grid-template-columns:1fr"><button class="btn btn-main" id="pt-save">Сохранить</button></div>`;
  if (setSec === "loyalty") h = `<div class="card"><h3>🎁 Баллы лояльности</h3>
      <div class="two"><div><div class="f-lbl" style="margin-top:0">% по умолчанию</div><input id="ss-pct" inputmode="decimal" value="${st.loyalty_pct}"></div>
        <div><div class="f-lbl" style="margin-top:0">Оплата баллами до, %</div><input id="ss-lim" inputmode="decimal" value="${st.spend_limit_pct}"></div></div>
      <div class="f-lbl">Сгорание: через сколько дней без покупок (0 — не сгорают)</div><input id="ss-exp" inputmode="numeric" value="${st.loyalty_expire_days}">
      <div class="sw-row" style="border-top:1px solid var(--line)"><div><b>ERP — основной для клиентов</b><div class="hint" style="font-size:12px">«Спасибо за покупку» и баллы в кабинете клиента — из ERP. На тестовый месяц оставьте выключенным.</div></div>
        <label class="sw"><input type="checkbox" id="ss-live" ${st.client_live ? "checked" : ""}><span></span></label></div>
      <button class="btn btn-main" style="width:100%;margin-top:10px" id="ss-save">Сохранить</button></div>`;
  if (setSec === "promo") h = `<div class="card"><h3>🏷 Промокоды</h3>
      <div class="hint" style="font-size:12px;margin-bottom:6px">Кассир вводит промокод в продаже — скидка считается сама. Лимит 0 — без ограничений.</div>
      ${(S.promos || []).map(x => `<div class="st-row" style="display:flex;justify-content:space-between;align-items:center;gap:8px">
        <div><b>${esc(x.code)}</b> · −${x.mode === "pct" ? x.value + "%" : sm(x.value) + " UZS"}
          <div class="hint" style="font-size:12px">использован ${x.uses}${x.max_uses ? " из " + x.max_uses : ""}${x.until ? " · до " + esc(x.until) : ""}${x.active ? "" : " · выключен"}</div></div>
        <button class="btn btn-soft btn-sm" data-prdel="${x.id}">Удалить</button></div>`).join("")}
      <div class="two" style="margin-top:8px"><input id="np-code" placeholder="КОД" style="margin:0;text-transform:uppercase"><input id="np-val" inputmode="decimal" placeholder="скидка" style="margin:0"></div>
      <div class="two" style="margin-top:6px"><select id="np-mode" style="margin:0"><option value="pct">%</option><option value="sum">UZS</option></select><input id="np-max" inputmode="numeric" placeholder="лимит (0)" style="margin:0"></div>
      <div class="two" style="margin-top:6px"><input id="np-until" type="date" style="margin:0"><button class="btn btn-main" id="np-add">＋ Создать</button></div></div>`;
  $("shop-body").innerHTML = back + h;
  if ($("set-back")) $("set-back").onclick = menuBack;
  if ($("mp-save")) $("mp-save").onclick = () => {
    if ($("mp-new").value !== $("mp-new2").value) return toast("Новые пароли не совпадают");
    api("/api/shop/me", {action: "password", old: $("mp-old").value, new: $("mp-new").value})
      .then(r => { toast(r.msg); if (r.ok) ["mp-old", "mp-new", "mp-new2"].forEach(i => $(i).value = ""); }).catch(e => toast(e.message)); };
  if ($("sp-edit")) $("sp-edit").onclick = () => { shopCoPage = S.company; shopSub = "company"; shopSubPrev = "set"; renderShop(); window.scrollTo(0, 0); };
  if ($("fx-save")) $("fx-save").onclick = () => post({action: "fx", USD: $("fx-usd").value, CNY: $("fx-cny").value});
  if ($("ss-save")) $("ss-save").onclick = () => post({action: "settings", loyalty_pct: $("ss-pct").value, spend_limit_pct: $("ss-lim").value,
    loyalty_expire_days: $("ss-exp").value, client_live: $("ss-live").checked});
  if ($("pt-list")) {  // «💳 Типы оплаты»: одна таблица, «＋ Добавить», одна кнопка «Сохранить»
    const KIND = {normal: "Обычная", nasiya: "❄︎ Рассрочка (замороженный бонус)", debt: "📝 В долг"};
    const pt = S.pay_types.map(t => ({id: t.id, icon: t.icon || "💳", title: t.title, kind: t.kind, active: !!t.active}));
    const orig = JSON.stringify(pt); let dirty = false;
    const read = () => document.querySelectorAll("[data-pti]").forEach(r => { const x = pt[+r.dataset.pti];
      x.icon = r.querySelector(".pt-ic").value.trim() || "💳"; x.title = r.querySelector(".pt-tt").value; x.kind = r.querySelector(".pt-k").value; x.active = r.querySelector(".pt-a").checked; });
    const draw = () => { $("pt-list").innerHTML = pt.map((t, i) => `<div class="pt-row${t.active ? "" : " off"}" data-pti="${i}">
        <input class="pt-ic" value="${esc(t.icon)}" maxlength="8"><input class="pt-tt" value="${esc(t.title)}" placeholder="Название, например Click" maxlength="40">
        <select class="pt-k">${Object.entries(KIND).map(([k, n]) => `<option value="${k}" ${k === t.kind ? "selected" : ""}>${n}</option>`).join("")}</select>
        <label class="sw" title="включён"><input type="checkbox" class="pt-a" ${t.active ? "checked" : ""}><span></span></label></div>`).join("");
      $("pt-list").querySelectorAll("input, select").forEach(el => el.oninput = el.onchange = () => { read(); dirty = JSON.stringify(pt) !== orig;
        el.closest(".pt-row").classList.toggle("off", !el.closest(".pt-row").querySelector(".pt-a").checked); }); };
    draw();
    $("pt-add").onclick = () => { read(); pt.push({id: null, icon: "💳", title: "", kind: "normal", active: true}); dirty = true; draw();
      const l = [...document.querySelectorAll(".pt-tt")].pop(); if (l) l.focus(); };
    const save = () => { read();
      const list = pt.filter(t => t.id || t.title.trim());
      if (list.some(t => !t.title.trim())) return Promise.resolve(toast("У каждого типа оплаты должно быть название"));
      $("pt-save").disabled = true;
      return api("/api/shop/settings", {action: "pay_types", items: list}).then(r => { $("pt-save").disabled = false; toast(r.msg); if (r.ok) { dirty = false; loadShop(); } })
        .catch(e => { $("pt-save").disabled = false; toast(e.message); }); };
    $("pt-save").onclick = save;
    ptGuard = go => { if (!dirty) { ptGuard = null; return go(); }
      tg.showConfirm("Сохранить изменения в типах оплаты?", ok => { if (!ok) { ptGuard = null; return go(); }
        save().then(() => { if (!dirty) { ptGuard = null; go(); } }); }); };
  }
  const promoPost = body => api("/api/shop/promo", body).then(r => { toast(r.msg); if (r.ok) loadShop(); }).catch(e => toast(e.message));
  if ($("np-add")) $("np-add").onclick = () => promoPost({code: $("np-code").value, value: $("np-val").value, mode: $("np-mode").value, max_uses: $("np-max").value, until: $("np-until").value});
  document.querySelectorAll("[data-prdel]").forEach(b => b.onclick = () => tg.showConfirm("Удалить промокод?", ok => ok && promoPost({id: +b.dataset.prdel, delete: true})));
}
const SOON = "💰 Раздел «Инвестиции» скоро появится ⏳";
$("go-shop").onclick = () => { show("shop"); loadShop(); };
$("go-shop-me").onclick = () => { shopTab = "sell"; show("shop"); loadShop(); };
/* Своя задача сотрудника: на сегодня или завтра */
let mtDay = "today";
document.querySelectorAll("#mt-day [data-day]").forEach(b => b.onclick = () => {
  mtDay = b.dataset.day;
  document.querySelectorAll("#mt-day [data-day]").forEach(x => x.classList.toggle("on", x === b));
  $("mt-date").classList.toggle("hidden", mtDay !== "pick");
  if (mtDay === "pick") { const t = new Date(); $("mt-date").min = t.toISOString().slice(0, 10); if ($("mt-date").showPicker) try { $("mt-date").showPicker(); } catch (e) {} }
});
$("mt-add").onclick = () => {
  const title = $("mt-title").value.trim(); if (!title) return toast(sx("mt_ph"));
  const day = mtDay === "pick" ? $("mt-date").value : mtDay;
  if (!day) return toast(sx("mt_pick"));
  action("/api/my_task", {action: "add", title, day}).then(() => { $("mt-title").value = ""; });
};
$("mt-title").onkeydown = e => { if (e.key === "Enter") $("mt-add").onclick(); };
$("go-inv").onclick = () => data.invest_enabled ? show("invest") : toast(data.profile ? sx("invest_soon") : SOON);
$("go-inv-own").onclick = () => data.invest_enabled ? show("invest") : toast(SOON);
$("go-clients").onclick = () => show("clients");
document.querySelectorAll("[data-dgo], #tabbar [data-tab]").forEach(b => b.onclick = () => show(b.dataset.dgo || b.dataset.tab));
/* Главная руководителя: плитки с цифрами и «Мой день» */
/* Рабочий день руководителя: Пришёл / Ушёл и часы (цель — 8–10 часов в день) */
const BD_GOAL = 8, BD_MAX = 10, WD = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];
const hm = h => { const m = Math.round(h * 60); return `${Math.floor(m / 60)} ч ${String(m % 60).padStart(2, "0")} м`; };
let bdTimer = null;
function renderBossDay() {
  const b = data.boss_day; $("bday").classList.toggle("hidden", !b); if (!b) return;
  $("bd-btn").textContent = b.on_site ? "🚪 Ушёл" : "✅ Пришёл";
  $("bd-btn").className = "btn " + (b.on_site ? "btn-soft" : "btn-main");
  const t0 = Date.now();
  const tick = () => {
    const today = b.today + (b.on_site ? (Date.now() - t0) / 3600000 : 0);
    $("bd-lbl").textContent = b.on_site ? `🟢 На работе с ${b.since}` : (b.came_today ? "Сегодня отработано" : "Мой рабочий день");
    $("bd-state").textContent = b.on_site || b.came_today ? hm(today) : "Ещё не пришёл";
    $("bd-bar").style.width = Math.min(100, today / BD_MAX * 100) + "%";
    $("bd-goal-t").textContent = (today >= BD_GOAL
      ? (today >= BD_MAX ? "🔥 10+ часов — отличный день" : "✅ 8 часов есть, цель 8–10 ч") : `до 8 часов: ${hm(BD_GOAL - today)}`);
  };
  tick(); clearInterval(bdTimer); if (b.on_site) bdTimer = setInterval(tick, 30000);
  $("bd-week").textContent = hm(b.week).replace(" м", "м").replace(" ч", "ч");
  $("bd-month").textContent = hm(b.month).replace(" м", "м").replace(" ч", "ч");
  $("bd-avg").textContent = hm(b.avg).replace(" м", "м").replace(" ч", "ч");
  $("bd-list").innerHTML = b.history.length ? b.history.map(r => `<div class="bd-row"><span>${WD[r.wd]} ${r.day}</span>
    <span style="color:var(--muted)">${r.in} – ${r.out || "сейчас"}${r.auto ? " (авто)" : ""}</span><b>${hm(r.h)}</b></div>`).join("")
    : `<div class="empty">Смен пока нет</div>`;
}
$("bd-btn").onclick = async () => { if (!teamFresh) await load(true); return action(data.boss_day.on_site ? "/api/checkout" : "/api/checkin", {geo: await getGeo()}); };
/* Микрофон «как есть»: без шумо- и эхоподавления и автоусиления браузера — они глушат начало и рвут голос */
const RAW_AUDIO = {echoCancellation: false, noiseSuppression: false, autoGainControl: false, channelCount: 1};
/* Видео-подтверждение прихода прямо в кабинете: камера на экране, человек говорит вслух число */
const REC_MAX = 8;
let recStream = null, recRec = null, recTimer = null, recMax = REC_MAX, recOnSend = null;
function recStop() {
  clearInterval(recTimer);
  if (recRec && recRec.state !== "inactive") { recRec.onstop = null; recRec.stop(); }
  if (recStream) recStream.getTracks().forEach(t => t.stop());
  recStream = recRec = null;
}
function recClose() { recStop(); $("rec").classList.add("hidden"); $("rec-v").srcObject = null; }
async function recSend(blob, dur) {
  $("rec-hint").textContent = sx("rec_send"); $("rec-btn").disabled = true;
  const url = await new Promise(ok => { const fr = new FileReader(); fr.onload = () => ok(fr.result); fr.readAsDataURL(blob); });
  if (recOnSend) return recOnSend(url, dur);  // другой режим (кружок клиенту из CRM)
  try {
    const r = await api("/api/proof_video", {video: url, duration: dur});
    if (tg.HapticFeedback) tg.HapticFeedback.notificationOccurred(r.ok ? "success" : "warning");
    if (!r.ok) { $("rec-hint").textContent = r.msg; $("rec-btn").disabled = false; $("rec-btn").textContent = sx("rec_again");
                 return recCamera(); }
    recClose(); toast(r.msg); load();
  } catch (e) { $("rec-hint").textContent = e.message; $("rec-btn").disabled = false; }
}
async function recCamera() {
  if (recStream) return true;
  try {
    recStream = await navigator.mediaDevices.getUserMedia({video: {facingMode: "user", width: {ideal: 480}, height: {ideal: 480}},
                                                           audio: RAW_AUDIO});
  } catch (e) { return false; }
  $("rec-v").srcObject = recStream; $("rec-ph").classList.add("hidden");
  return true;
}
async function openRecorder(r) {
  const minSec = r.min_sec || 3;
  recOnSend = r.onSend || null; recMax = r.max || REC_MAX;
  $("rec-code").textContent = r.code || ""; $("rec-code").classList.toggle("hidden", !r.code); $("rec").classList.remove("hidden");
  $("rec-prog").style.transition = "none"; $("rec-prog").style.strokeDashoffset = 301.6;
  $("rec-ph").classList.remove("hidden"); $("rec-btn").textContent = sx("rec_btn");
  $("rec-say").textContent = r.title || sx("rec_say"); $("rec-hint").textContent = sx("rec_cam");
  $("rec-file-t").textContent = sx("rec_open"); $("rec-x").textContent = sx("rec_cancel");
  $("rec-x").onclick = recClose;
  const canRec = window.MediaRecorder && navigator.mediaDevices && navigator.mediaDevices.getUserMedia && await recCamera();
  $("rec-btn").classList.toggle("hidden", !canRec); $("rec-file").classList.toggle("hidden", !!canRec);
  if (!canRec) {  // камера в странице недоступна — системная камера телефона
    $("rec-hint").textContent = r.onSend ? "Запишите видео на камеру телефона" : sx("rec_sys", {a: minSec, b: recMax, m: r.minutes});
    $("rec-input").value = "";
    $("rec-input").onchange = () => {
      const f = $("rec-input").files[0]; if (!f) return;
      const v = document.createElement("video"); v.preload = "metadata";
      v.onloadedmetadata = () => { URL.revokeObjectURL(v.src); recSend(f, v.duration || 0); };
      v.onerror = () => recSend(f, 0);
      v.src = URL.createObjectURL(f);
    };
    return;
  }
  $("rec-hint").textContent = r.onSend ? `Нажмите «Записать». До ${recMax} сек.` : sx("rec_go", {a: minSec, b: recMax});
  $("rec-btn").disabled = false;
  $("rec-btn").onclick = () => {
    if (recRec && recRec.state === "recording") {
      if ((Date.now() - recRec.t0) / 1000 < minSec) return toast(sx("rec_short", {s: minSec}));
      return recRec.stop();
    }
    const type = ["video/mp4", "video/webm;codecs=vp8,opus", "video/webm"].find(t => MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(t));
    const chunks = [];
    recRec = new MediaRecorder(recStream, Object.assign({videoBitsPerSecond: 700000, audioBitsPerSecond: 128000}, type ? {mimeType: type} : {}));
    recRec.ondataavailable = e => e.data && e.data.size && chunks.push(e.data);
    recRec.onstop = () => {
      clearInterval(recTimer);
      const dur = (Date.now() - recRec.t0) / 1000, mime = (recRec.mimeType || type || "video/webm").split(";")[0];
      if (recStream) recStream.getTracks().forEach(t => t.stop()); recStream = null;
      recSend(new Blob(chunks, {type: mime}), dur);
    };
    recRec.t0 = Date.now(); recRec.start(250);
    $("rec-prog").style.transition = `stroke-dashoffset ${recMax}s linear`; $("rec-prog").style.strokeDashoffset = 0;
    $("rec-btn").textContent = sx("rec_done");
    recTimer = setInterval(() => {
      const s = (Date.now() - recRec.t0) / 1000;
      $("rec-hint").textContent = s < minSec ? sx("rec_rec", {s: Math.ceil(minSec - s)}) : sx("rec_can");
      if (s >= recMax) recRec.stop();
    }, 200);
  };
}
/* ---------- CRM: переписки рабочих аккаунтов (этап 1 — просмотр) ---------- */
let crmOnly = "", crmChat = null, crmTimer = null, crmLastSig = "";
const crmInit = n => (n || "?").trim().split(/\s+/).slice(0, 2).map(w => w[0]).join("").toUpperCase();
const crmTime = at => { if (!at) return ""; const d = at.slice(0, 10), t = new Date(); const today = t.toISOString().slice(0, 10);
  return d === today ? at.slice(11, 16) : at.slice(8, 10) + "." + at.slice(5, 7); };
const crmWin = w => w === null || w === undefined ? "" : w >= 1 ? `можно ответить ещё ${Math.floor(w)} ч` : `ещё ${Math.round(w * 60)} мин`;
/* Аватар: фото профиля из Telegram, если его нет или оно скрыто — буквы */
const crmAva = c => `<div class="crm-ava">${esc(crmInit(c.name))}${c.ava ? `<img src="${c.ava}" alt="" loading="lazy" onerror="this.remove()">` : ""}</div>`;
/* ---------- Разделы в приложении ---------- */
async function appSecLoad(body) {
  try {
    const r = await api("/api/app_sections", body || {});
    $("as-list").innerHTML = Object.entries(r.titles).map(([k, t]) => `<div style="display:flex;align-items:center;gap:10px;padding:9px 0">
        <span style="flex:1">${esc(t)}</span><label class="sw"><input type="checkbox" data-as="${k}" ${r.hidden.includes(k) ? "" : "checked"}><span></span></label></div>`).join("");
    $("as-admin").checked = !!r.admin_too;
    if (r.msg) toast(r.msg);
  } catch (e) { toast(e.message); }
}
$("go-appsec").onclick = () => show("appsec");
$("as-save").onclick = () => {
  const hidden = []; document.querySelectorAll("[data-as]").forEach(i => { if (!i.checked) hidden.push(i.dataset.as); });
  appSecLoad({hidden, admin_too: $("as-admin").checked});
};

/* ---------- RADI Chat: телефоны, доступы, белый список ---------- */
const MS_KIND = {delete: "удаление", contact: "контакт/ссылка", edit: "редактирование", ttl: "исчезающее", other: "другое"};
let msNum = null;  // подключение номера: {id, step}
function msgrRender(r) {
  window._msNumbers = r.numbers || [];
  if (r.numbers) {
    $("ms-nums").innerHTML = r.numbers.length ? r.numbers.map(n => `<div style="display:flex;align-items:center;gap:10px;padding:8px 0;border-bottom:1px solid var(--line)">
        <span style="font-size:20px">${n.ready ? "📞" : "⏳"}</span>
        <span style="flex:1;min-width:0"><b>${esc(n.title)}</b><div class="hint" style="font-size:12px">${esc(n.phone)} · ${n.ready ? "подключён" : "не завершено"} · телефонов: ${n.devices}</div></span>
        <button class="btn btn-soft" data-num-ren="${n.id}" style="padding:8px 10px" title="Название воронки">✏️</button>
        <button class="btn btn-soft" data-num-rm="${n.id}" style="padding:8px 12px">Удалить</button></div>`).join("")
      : `<div class="hint">${r.numbers_enabled ? "Пока ни одного номера" : "⚠️ На сервере нет TG_API_ID / TG_API_HASH — добавьте их в Railway → Variables"}</div>`;
    document.querySelectorAll("[data-num-rm]").forEach(b => b.onclick = async () => {
      if (!await new Promise(ok => tg.showConfirm("Удалить рабочий номер с сервера? Новые ключи на него выдать будет нельзя.", ok))) return;
      msgrApi({action: "num_remove", number_id: Number(b.dataset.numRm)});
    });
    document.querySelectorAll("[data-num-ren]").forEach(b => b.onclick = () => {
      const id = Number(b.dataset.numRen);
      const cur = (window._msNumbers || []).find(x => x.id === id) || {};
      const row = b.parentElement;
      row.innerHTML = `<input class="ms-ren-in" style="flex:1;margin:0" placeholder="Напр. Воронка 1 — Новые" maxlength="60">
        <button class="btn btn-main ms-ren-ok" style="padding:8px 14px">✓</button>
        <button class="btn btn-soft ms-ren-no" style="padding:8px 12px">✕</button>`;
      const inp = row.querySelector(".ms-ren-in");
      inp.value = cur.title || ""; inp.focus();
      const save = () => { const t = inp.value.trim(); if (!t) { toast("Введите название воронки"); return; } msgrApi({action: "num_rename", number_id: id, title: t}); };
      row.querySelector(".ms-ren-ok").onclick = save;
      inp.onkeydown = e => { if (e.key === "Enter") save(); };
      row.querySelector(".ms-ren-no").onclick = () => msgrApi({action: "reload"});
    });
  }

  // --- Этапы воронок + Менеджер: вход по логину ---
  if (r.funnels && $("fs-funnel")) {
    window._msFunnels = r.funnels; window._msStages = r.stages || {};
    const cur = $("fs-funnel").value || "1";
    $("fs-funnel").innerHTML = r.funnels.map((n, i) => `<option value="${i + 1}">🗂 ${esc(n)}</option>`).join("");
    $("fs-funnel").value = cur;
    fsFill();
  }
  if ($("ml-staff")) {
    window._msStaff = r.staff || []; window._msLogins = r.logins || [];
    const mlc = $("ml-staff").value;
    $("ml-staff").innerHTML = `<option value="">— Выберите сотрудника —</option>` +
      (r.staff || []).map(x => `<option value="${x.uid}">${esc(x.name)}</option>`).join("");
    $("ml-staff").value = mlc;
    const readyN = (r.numbers || []).filter(n => n.ready), mln = $("ml-number").value;
    $("ml-number").innerHTML = readyN.length
      ? readyN.map(n => `<option value="${n.id}">📞 ${esc(n.title)}</option>`).join("")
      : `<option value="">— сначала подключите рабочий номер —</option>`;
    if (mln) $("ml-number").value = mln;
    $("ml-list").innerHTML = (r.logins || []).length
      ? `<div class="hint" style="font-size:12px;margin-bottom:2px">Созданные логины:</div>` + r.logins.map(l => `<div style="display:flex;align-items:center;gap:8px;padding:7px 0;border-top:1px solid var(--line)">
          <span style="flex:1;min-width:0"><b>${esc(l.name)}</b><div class="hint" style="font-size:12px">логин: ${esc(l.login)} · ${esc(l.number)}</div></span>
          <button class="btn btn-soft" data-login-del="${l.staff_uid}" style="padding:7px 11px">Удалить</button></div>`).join("")
      : "";
    $("ml-staff").onchange = mlFill;
    document.querySelectorAll("[data-login-del]").forEach(b => b.onclick = async () => {
      if (!await new Promise(ok => tg.showConfirm("Удалить логин менеджера? Он больше не сможет войти по нему.", ok))) return;
      msgrApi({action: "login_del", staff_uid: Number(b.dataset.loginDel)});
    });
  }
  $("ms-devs").innerHTML = r.devices.length ? r.devices.map(d => `<div class="row-btn" style="display:flex;align-items:center;gap:10px;padding:8px 0;border-bottom:1px solid var(--line)">
      <span style="font-size:20px">${d.disabled ? "🚫" : "📱"}</span>
      <span style="flex:1;min-width:0"><b>${esc(d.name)}</b><div class="hint" style="font-size:12px">был онлайн ${esc(d.seen)}${d.version ? " · " + esc(d.version) : ""}</div></span>
      <button class="btn btn-soft" data-ms-dev="${esc(d.id)}" data-ms-act="${d.disabled ? "enable" : "disable"}" style="padding:8px 12px">${d.disabled ? "Включить" : "Отключить"}</button></div>`).join("")
    : `<div class="hint">Пока ни одного телефона</div>`;
  document.querySelectorAll("[data-ms-dev]").forEach(b => b.onclick = async () => {
    if (b.dataset.msAct === "disable" && !await new Promise(ok => tg.showConfirm("Отключить этот телефон? RADI Chat на нём перестанет работать.", ok))) return;
    msgrApi({action: b.dataset.msAct, id: b.dataset.msDev});
  });
  $("ms-perms").innerHTML = Object.entries(r.perm_titles).map(([k, t]) => `<div style="display:flex;align-items:center;gap:10px;padding:8px 0">
      <span style="flex:1">${esc(t)}</span><label class="sw"><input type="checkbox" data-ms-perm="${k}" ${r.perms[k] ? "checked" : ""}><span></span></label></div>`).join("");
  if ("owner_code_set" in r) {
    $("ms-owner-state").textContent = r.owner_code_set ? "🔒 Код установлен — вход по номеру защищён" : "⚠️ Код не задан — вход по номеру открыт";
    if (r.owner_code_set) $("ms-owner-code").placeholder = "Изменить код (или пусто — снять)";
  }
  if (r.sessions) {
    $("ms-sessions").innerHTML = r.sessions.length ? r.sessions.map(g => `<details style="padding:8px 0;border-bottom:1px solid var(--line)">
        <summary><b>${esc(g.name)}</b> <span class="hint" style="font-size:12px">воронок: ${g.count}</span></summary>
        <div style="padding:6px 0 2px">${g.funnels.map(f => `<div style="display:flex;align-items:center;gap:8px;padding:6px 0">
          <span style="flex:1;min-width:0"><b style="font-weight:600">${esc(f.number)}</b>
            <div class="hint" style="font-size:12px">${f.key_login ? "вход по ключу · " : ""}онлайн ${esc(f.seen)}${f.version ? " · " + esc(f.version) : ""}</div></span>
          <button class="btn btn-soft" data-kick="${esc(f.id)}" style="padding:8px 12px">🚪 Выкинуть</button></div>`).join("")}</div></details>`).join("")
      : `<div class="hint">Активных сессий нет</div>`;
    document.querySelectorAll("[data-kick]").forEach(b => b.onclick = async () => {
      if (!await new Promise(ok => tg.showConfirm("Выкинуть эту сессию? Сотрудник выйдет из аккаунта на этом телефоне.", ok))) return;
      msgrApi({action: "kick", id: b.dataset.kick});
    });
  }
  $("ms-keep").checked = !!r.keepalive;
  $("ms-mode").innerHTML = Object.entries(r.assign_modes).map(([k, t]) => `<option value="${k}">${esc(t)}</option>`).join("");
  $("ms-mode").value = r.assign.assign_mode;
  $("ms-unass").checked = !!r.assign.unassigned_visible;
  $("ms-tmin").value = r.assign.timeout_min || 0;
  $("ms-tact").innerHTML = Object.entries(r.timeout_actions).map(([k, t]) => `<option value="${k}">затем: ${esc(t)}</option>`).join("");
  $("ms-tact").value = r.assign.timeout_action;
  const SEE = ["не видит чужие чаты", "видит чужие чаты (только чтение)"];
  $("ms-staff-list").innerHTML = r.staff.map(x => `<details style="padding:8px 0;border-bottom:1px solid var(--line)">
      <summary><b>${esc(x.name)}</b> <span class="hint" style="font-size:12px">🔑 воронок: ${x.funnels || 0}${x.custom ? " · свои доступы" : ""}${x.see_others ? " · видит чужие" : ""}</span></summary>
      <div style="padding:6px 0">${Object.entries(r.perm_titles).map(([k, t]) => `<div style="display:flex;align-items:center;gap:10px;padding:6px 0">
        <span style="flex:1">${esc(t)}</span><label class="sw"><input type="checkbox" data-sp="${x.uid}" data-k="${k}" ${x.perms[k] ? "checked" : ""}><span></span></label></div>`).join("")}
        <select data-see="${x.uid}" style="width:100%;margin:6px 0">${SEE.map((t, i) => `<option value="${i}" ${x.see_others === i ? "selected" : ""}>${t}</option>`).join("")}</select>
        <div style="display:flex;gap:8px"><button class="btn btn-main" data-sp-save="${x.uid}" style="flex:1">💾 Сохранить</button>
        <button class="btn btn-soft" data-sp-reset="${x.uid}" style="flex:1">↩️ Как у всех</button></div></div></details>`).join("");
  document.querySelectorAll("[data-sp-save]").forEach(b => b.onclick = () => {
    const uid = b.dataset.spSave, perms = {};
    document.querySelectorAll(`[data-sp="${uid}"]`).forEach(i => perms[i.dataset.k] = i.checked);
    msgrApi({action: "staff", staff_uid: Number(uid), perms, see_others: Number(document.querySelector(`[data-see="${uid}"]`).value)});
  });
  document.querySelectorAll("[data-sp-reset]").forEach(b => b.onclick = () =>
    msgrApi({action: "staff", staff_uid: Number(b.dataset.spReset), reset: true,
             see_others: Number(document.querySelector(`[data-see="${b.dataset.spReset}"]`).value)}));
  const opts = `<option value="0">— свободный —</option>` + r.staff.map(x => `<option value="${x.uid}">${esc(x.name)}</option>`).join("");
  $("ms-chats").innerHTML = r.chats.length ? r.chats.map(c => `<div style="display:flex;align-items:center;gap:8px;padding:7px 0;border-bottom:1px solid var(--line)">
      <span style="flex:1;min-width:0"><b style="display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(c.name)}</b>
        <span class="hint" style="font-size:12px">${c.username ? "@" + esc(c.username) + " · " : ""}${esc(c.last)}</span></span>
      <select data-as-peer="${c.peer}" style="width:46%">${opts}</select></div>`).join("") : `<div class="hint">Чатов пока нет</div>`;
  document.querySelectorAll("[data-as-peer]").forEach(sel => {
    const c = r.chats.find(x => String(x.peer) === sel.dataset.asPeer); sel.value = String(c ? c.staff_uid : 0);
    sel.onchange = () => msgrApi({action: "assign", peer: Number(sel.dataset.asPeer), staff_uid: Number(sel.value), q: $("ms-q").value});
  });
  $("ms-wl").value = r.whitelist || "";
  $("ms-viol").innerHTML = r.violations.length ? r.violations.map(x => `<div style="padding:6px 0;border-bottom:1px solid var(--line)">
      <b>${esc(x.device)}</b> · ${esc(MS_KIND[x.kind] || x.kind)}${x.peer ? " · " + esc(x.peer) : ""}
      <div class="hint" style="font-size:12px">${esc(x.at)}${x.detail ? " · «" + esc(x.detail) + "»" : ""}</div></div>`).join("")
    : `<div class="hint">Нарушений нет 👍</div>`;
}
async function msgrApi(body) {
  try { const r = await api("/api/msgr/admin", body); msgrRender(r); if (r.msg) toast(r.msg); return r; } catch (e) { toast(e.message); }
}
function msgrLoad() { msgrApi({}); }
function mlFill() {
  const uid = Number($("ml-staff").value || 0);
  const st = (window._msStaff || []).find(x => x.uid === uid);
  const lg = (window._msLogins || []).find(x => x.staff_uid === uid);
  $("ml-login").value = lg ? lg.login : ""; $("ml-pass").value = "";
  if (lg && lg.number_id) $("ml-number").value = String(lg.number_id);
}
if ($("ml-save")) $("ml-save").onclick = async () => {
  const staff_uid = Number($("ml-staff").value || 0);
  if (!staff_uid) return toast("Выберите сотрудника");
  const number_id = Number($("ml-number").value || 0);
  if (!number_id) return toast("Сначала подключите рабочий номер");
  const login = $("ml-login").value.trim();
  if (!login) return toast("Введите логин");
  try {
    const r = await api("/api/msgr/admin", {action: "login_set", staff_uid, number_id, login, password: $("ml-pass").value});
    msgrRender(r); toast("✅ Менеджер сохранён: " + login);
  } catch (e) { toast(e.message); }
};
function fsFunnel() { return Number(($("fs-funnel") || {}).value || 1); }
function fsRender(stages) {
  const box = $("fs-list"); if (!box) return;
  const list = (stages && stages.length ? stages : ["Новый"]).slice(0, 10);
  box.innerHTML = list.map((n, i) => `<div style="display:flex;gap:6px;margin-bottom:6px;align-items:center">
      <span class="hint" style="width:20px;text-align:right">${i + 1}.</span>
      <input class="fs-in" value="${esc(n)}" maxlength="30" placeholder="Название этапа" style="flex:1">
      <button class="btn btn-soft fs-del" data-i="${i}" style="padding:8px 11px"${list.length <= 1 ? " disabled" : ""}>✕</button>
    </div>`).join("");
  box.querySelectorAll(".fs-del").forEach(b => b.onclick = () => {
    const v = [...box.querySelectorAll(".fs-in")].map(x => x.value);
    v.splice(Number(b.dataset.i), 1); fsRender(v);
  });
  if ($("fs-add")) $("fs-add").disabled = list.length >= 10;
}
function fsFill() {  // показать этапы выбранной воронки
  const st = (window._msStages || {})[String(fsFunnel())] || ["Новый"];
  fsRender(st);
}
if ($("fs-funnel")) $("fs-funnel").onchange = fsFill;
if ($("fs-add")) $("fs-add").onclick = () => {
  const v = [...$("fs-list").querySelectorAll(".fs-in")].map(x => x.value);
  if (v.length >= 10) return toast("Максимум 10 этапов");
  v.push(""); fsRender(v);
};
if ($("fs-save")) $("fs-save").onclick = async () => {
  const names = [...$("fs-list").querySelectorAll(".fs-in")].map(x => x.value.trim()).filter(Boolean);
  if (!names.length) return toast("Нужен хотя бы один этап");
  try {
    const r = await api("/api/msgr/admin", {action: "set_stages", funnel: fsFunnel(), names});
    msgrRender(r); toast("✅ Этапы сохранены");
  } catch (e) { toast(e.message); }
};
/* подключение рабочего номера: номер → код из Telegram → облачный пароль */
function msNumStep(step, hint, type) {
  $("ms-num-step").classList.toggle("hidden", !step);
  $("ms-num-add").classList.toggle("hidden", !!step);
  if (!step) return;
  $("ms-num-hint").textContent = hint; $("ms-num-val").value = ""; $("ms-num-val").type = type;
  $("ms-num-val").focus();
}
async function msNumApi(body) {
  try {
    const r = await api("/api/msgr/admin", body);
    msgrRender(Object.assign(await api("/api/msgr/admin", {}), {}));
    if (r.step === "code") { msNum = {id: r.number_id}; msNumStep("code", "Введите код, который пришёл в Telegram этого номера (или SMS)", "text"); }
    else if (r.step === "password") { msNumStep("password", "Введите облачный пароль этого аккаунта. Он хранится на сервере зашифрованным и не передаётся на телефоны", "password"); }
    else if (r.step === "ready") { msNum = null; msNumStep(null); toast(`✅ Номер подключён: ${r.title}`); }
  } catch (e) { toast(e.message); }
}
$("ms-num-go").onclick = () => msNumApi({action: "num_add", phone: $("ms-num-phone").value});
$("ms-num-next").onclick = () => {
  if (!msNum) return msNumStep(null);
  const v = $("ms-num-val").value;
  msNumApi($("ms-num-val").type === "password" ? {action: "num_password", number_id: msNum.id, password: v}
                                               : {action: "num_code", number_id: msNum.id, code: v});
};
$("ms-owner-save").onclick = () => {
  const v = $("ms-owner-code").value;
  if ($("ms-owner-state").textContent.includes("установлен") || v.trim())
    tg.showConfirm(v.trim() ? "Сохранить код входа по номеру?" : "Снять код? Вход по номеру станет без кода.",
      ok => { if (ok) { msgrApi({action: "owner_code", code: v}); $("ms-owner-code").value = ""; } });
  else msgrApi({action: "owner_code", code: v});
};
$("ms-save").onclick = () => {
  const perms = {}; document.querySelectorAll("[data-ms-perm]").forEach(i => perms[i.dataset.msPerm] = i.checked);
  msgrApi({action: "save", perms, whitelist: $("ms-wl").value, keepalive: $("ms-keep").checked,
           assign: {assign_mode: $("ms-mode").value, unassigned_visible: $("ms-unass").checked,
                    timeout_min: Number($("ms-tmin").value) || 0, timeout_action: $("ms-tact").value}});
};
let msQTimer = null;
$("ms-q").oninput = () => { clearTimeout(msQTimer); msQTimer = setTimeout(() => msgrApi({q: $("ms-q").value}), 400); };

function crmOnShow(v) {
  clearInterval(crmTimer);
  if (v !== "crmchat") { crmVoiceStop(false); if (vpAudio) vpAudio.pause(); }
  $("crm-foot").classList.toggle("hidden", v !== "crmchat");
  if (v === "crm") { loadCrm(); crmTimer = setInterval(() => loadCrm(true), 7000); }
  if (v === "crmchat") { crmLastSig = ""; $("crm-pin").classList.add("hidden"); loadCrmChat(); crmInfo();
    crmTimer = setInterval(() => loadCrmChat(true), 4000); }
}
async function loadCrm(silent) {
  if (!silent && !$("crm-list").innerHTML) $("crm-list").innerHTML = `<div class="empty">⏳</div>`;
  let r; try { r = await api("/api/crm/chats", {q: $("crm-q").value, only: crmOnly, account: $("crm-acc").value}); }
  catch (e) { if (!silent) $("crm-list").innerHTML = `<div class="empty">${esc(e.message)}</div>`; return; }
  const acc = $("crm-acc"), keep = acc.value;
  acc.classList.toggle("hidden", r.accounts.length < 2);
  acc.innerHTML = `<option value="">Все аккаунты</option>` + r.accounts.map(a => `<option value="${a.id}">${a.enabled ? "🟢" : "🔴"} ${esc(a.name)}${a.username ? " @" + esc(a.username) : ""}</option>`).join("");
  acc.value = keep;
  $("d-crm").textContent = `чатов: ${r.chats.length}`;
  $("crm-list").innerHTML = r.chats.length ? r.chats.map(c => `<div class="crm-item" data-crm="${c.conn}|${c.chat}">
      ${crmAva(c)}
      <div class="mid"><div class="nm"><b>${esc(c.name)}</b><span>${crmTime(c.at)}</span></div>
        <div class="pv">${c.last_out ? "Вы: " : ""}${esc(c.last)}</div>
        <div class="crm-tags">${c.waiting ? `<span class="crm-tag wait">⏳ ждёт ответа</span>` : ""}
          ${c.window !== null ? `<span class="crm-tag win">⏱ ${crmWin(c.window)}</span>` : ""}
          ${c.deleted ? `<span class="crm-tag del">🗑 ${c.deleted}</span>` : ""}${c.edited ? `<span class="crm-tag">✏️ ${c.edited}</span>` : ""}
          ${r.accounts.length > 1 ? `<span class="crm-tag">📱 ${esc(c.account)}</span>` : ""}</div></div></div>`).join("")
    : `<div class="empty">${r.accounts.length ? "Переписок пока нет — они появятся, как только клиенты напишут на рабочий аккаунт." :
        "Рабочие аккаунты не подключены: Настройки → Telegram для бизнеса → Чат-боты → бот RADI TEAM."}</div>`;
  document.querySelectorAll("[data-crm]").forEach(el => el.onclick = () => {
    const [conn, chat] = el.dataset.crm.split("|"); crmChat = {conn, chat: +chat}; show("crmchat"); });
}
let crmQT = null;
$("crm-q").oninput = () => { clearTimeout(crmQT); crmQT = setTimeout(() => loadCrm(), 300); };
$("crm-acc").onchange = () => loadCrm();
document.querySelectorAll("#crm-only [data-o]").forEach(b => b.onclick = () => {
  crmOnly = b.dataset.o; document.querySelectorAll("#crm-only [data-o]").forEach(x => x.classList.toggle("on", x === b)); loadCrm(); });
function crmBody(m) {
  const md = m.media;
  let media = "";
  if (md) media = m.kind === "photo" || m.kind === "sticker" ? `<img loading="lazy" src="${md}">`
    : m.kind === "video_note" ? `<video class="circle" controls playsinline preload="metadata" src="${md}"></video>`
    : ["video", "animation"].includes(m.kind) ? `<video controls playsinline preload="metadata" src="${md}"></video>`
    : ["voice", "audio"].includes(m.kind) ? `<div class="vp" data-src="${md}" data-dur="${m.dur || 0}">
        <button class="vp-btn" aria-label="play">▶</button>
        <div class="vp-mid"><input type="range" class="vp-bar" min="0" max="${m.dur || 1}" step="0.1" value="0">
          <div class="vp-t"><span class="vp-cur">0:00</span><span class="vp-tot">${vpFmt(m.dur || 0)}</span></div></div>
        <button class="vp-sp">1x</button></div>`
    : `<a href="${md}" target="_blank">📎 Открыть файл</a>`;
  const label = !md && m.kind !== "text" ? `<i>${{contact: "👤 Контакт", location: "📍 Геолокация", other: "Сообщение"}[m.kind] || m.kind}</i> ` : "";
  return media + (label || m.text ? `<div class="crm-tx">${label}${esc(m.text)}</div>` : "");
}
/* Плеер голосовых: ▶/⏸, перемотка ползунком, время, скорость 1x / 1.5x / 2x */
const vpFmt = t => { t = Math.max(0, Math.floor(t || 0)); return `${Math.floor(t / 60)}:${String(t % 60).padStart(2, "0")}`; };
let vpAudio = null, vpSrc = "", vpRate = 1;
function vpEl() { return [...document.querySelectorAll("#crm-feed .vp")].find(v => v.dataset.src === vpSrc); }
function vpPaint() {
  document.querySelectorAll("#crm-feed .vp").forEach(v => {
    const me = vpAudio && v.dataset.src === vpSrc, a = vpAudio;
    const dur = me && isFinite(a.duration) && a.duration > 0 ? a.duration : +v.dataset.dur || 0;
    const cur = me ? a.currentTime : 0, bar = v.querySelector(".vp-bar");
    bar.max = dur || 1; if (!v.dragging) bar.value = cur;
    bar.style.setProperty("--p", (dur ? Math.min(100, cur / dur * 100) : 0) + "%");
    v.querySelector(".vp-cur").textContent = vpFmt(cur); v.querySelector(".vp-tot").textContent = vpFmt(dur);
    const playing = me && !a.paused; v.querySelector(".vp-btn").textContent = playing ? "⏸" : "▶";
    v.querySelector(".vp-btn").classList.toggle("on", playing); v.querySelector(".vp-sp").textContent = (me ? vpRate : 1) + "x";
  });
}
function vpOpen(src) {
  if (vpAudio && vpSrc === src) return vpAudio;
  if (vpAudio) { vpAudio.pause(); vpAudio.src = ""; }
  vpSrc = src; vpRate = 1; vpAudio = new Audio(src); vpAudio.preload = "auto";
  ["timeupdate", "loadedmetadata", "play", "pause", "ended"].forEach(ev => vpAudio.addEventListener(ev, vpPaint));
  vpAudio.addEventListener("ended", () => { vpAudio.currentTime = 0; vpPaint(); });
  vpAudio.addEventListener("error", () => toast("Не удалось воспроизвести запись"));
  return vpAudio;
}
$("crm-feed").addEventListener("click", e => {
  const v = e.target.closest(".vp"); if (!v) return;
  if (e.target.closest(".vp-btn")) { const a = vpOpen(v.dataset.src); a.paused ? a.play().catch(() => toast("Нажмите ещё раз")) : a.pause(); vpPaint(); }
  if (e.target.closest(".vp-sp")) { const a = vpOpen(v.dataset.src); vpRate = vpRate === 1 ? 1.5 : vpRate === 1.5 ? 2 : 1;
    a.playbackRate = vpRate; vpPaint(); }
});
$("crm-feed").addEventListener("input", e => {
  if (!e.target.classList.contains("vp-bar")) return;
  const v = e.target.closest(".vp"), a = vpOpen(v.dataset.src); v.dragging = true;
  const t = +e.target.value; e.target.style.setProperty("--p", (t / (+e.target.max || 1) * 100) + "%");
  v.querySelector(".vp-cur").textContent = vpFmt(t);
  if (a.readyState >= 1) a.currentTime = t; else a.addEventListener("loadedmetadata", () => { a.currentTime = t; }, {once: true});
});
$("crm-feed").addEventListener("change", e => { const v = e.target.closest(".vp"); if (v) { v.dragging = false; vpPaint(); } });
async function loadCrmChat(silent) {
  if (!crmChat) return;
  let r; try { r = await api("/api/crm/messages", crmChat); } catch (e) { if (!silent) toast(e.message); return; }
  const sig = r.items.map(m => m.id + (m.deleted ? "d" : "") + m.edits.length).join(",") + "|" + r.window;
  if (sig === crmLastSig) return; crmLastSig = sig;
  const atBottom = window.innerHeight + window.scrollY >= document.body.scrollHeight - 80;
  $("crm-head").innerHTML = `${crmAva(r)}<div style="min-width:0"><b>${esc(r.name)}</b>
    <div class="st ${r.window !== null ? "on" : ""}">${r.window !== null ? crmWin(r.window) : "окно ответа закрыто"}${r.username ? " · @" + esc(r.username) : ""}</div></div>`;
  let day = "";
  $("crm-feed").innerHTML = r.items.map(m => {
    const d = m.at.slice(0, 10), sep = d !== day ? `<div class="crm-day">${d.split("-").reverse().join(".")}</div>` : ""; day = d;
    return sep + `<div class="crm-msg ${m.out ? "out" : ""} ${m.deleted ? "del" : ""}">
      <div class="who">${m.out ? "🧑‍💼 " + esc(m.from || "Менеджер") + (m.via ? ` <span style="color:var(--muted);font-weight:500">· ${m.via.startsWith("🤖") ? "" : "из CRM: "}${esc(m.via)}</span>` : "") : "👤 Клиент"}</div>${crmBody(m)}
      ${m.edits.map(e => `<div class="old">✏️ было: ${esc(e.old || "—")}</div>`).join("")}
      <div class="meta">${m.edited ? "✏️ изменено · " : ""}${m.at.slice(11, 16)}${m.deleted ? ` · <b style="color:var(--red)">🗑 удалено ${m.deleted.slice(8, 10)}.${m.deleted.slice(5, 7)} ${m.deleted.slice(11, 16)}</b>` : ""}</div></div>`;
  }).join("") || `<div class="empty">Сообщений нет</div>`;
  vpPaint();
  const open = r.window !== null;
  $("crm-comp").classList.toggle("off", !open);
  $("crm-note").classList.toggle("hidden", open);
  $("crm-note").textContent = open ? "" : "⏳ Окно 24 ч закрыто: клиент давно не писал. Ответить можно, когда клиент напишет снова; написать первым — из Telegram.";
  if (!silent || atBottom) window.scrollTo(0, document.body.scrollHeight);
}
/* Ответ из CRM: текст, фото, быстрые ответы (⚡ и «/») */
let crmTpls = null, crmPhoto = null, crmSending = false;
async function crmLoadTpls(body = {}) {
  try { const r = await api("/api/crm/templates", body); crmTpls = r.items; if (r.msg) toast(r.msg); } catch (e) { toast(e.message); }
  return crmTpls || [];
}
function crmFit() { const t = $("crm-input"); t.style.height = "auto"; t.style.height = Math.min(140, t.scrollHeight) + "px";
  $("crm-send").textContent = t.value.trim() || crmPhoto ? "➤" : "🎤"; }
/* Голосовое: как в Telegram — пустое поле, нажали 🎤 → запись → ➤ отправить / ✕ отмена */
let crmRec = null, crmRecT = null;
async function crmVoiceStart() {
  if (!navigator.mediaDevices || !window.MediaRecorder) return toast("Запись голоса не поддерживается на этом устройстве");
  let stream; try { stream = await navigator.mediaDevices.getUserMedia({audio: RAW_AUDIO}); }
  catch (e) { return toast("Нет доступа к микрофону — разрешите его в настройках"); }
  const type = ["audio/mp4", "audio/ogg;codecs=opus", "audio/webm;codecs=opus", "audio/webm"].find(t => MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(t));
  const chunks = [];
  crmRec = new MediaRecorder(stream, Object.assign({audioBitsPerSecond: 128000}, type ? {mimeType: type} : {}));
  crmRec.ondataavailable = e => e.data && e.data.size && chunks.push(e.data);
  crmRec.chunks = chunks; crmRec.stream = stream;
  await new Promise(ok => setTimeout(ok, 250));  // микрофон «прогревается» — иначе теряется начало
  crmRec.t0 = Date.now(); crmRec.start(1000);
  $("crm-comp").classList.add("hidden"); $("crm-recbar").classList.remove("hidden");
  crmRecT = setInterval(() => { const s = Math.floor((Date.now() - crmRec.t0) / 1000);
    $("crm-rect").textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`; if (s >= 300) $("crm-recok").onclick(); }, 250);
}
function crmVoiceStop(send) {
  if (!crmRec) return; const rec = crmRec; crmRec = null; clearInterval(crmRecT);
  $("crm-recbar").classList.add("hidden"); $("crm-comp").classList.remove("hidden"); $("crm-rect").textContent = "0:00";
  rec.onstop = async () => {
    rec.stream.getTracks().forEach(t => t.stop());
    if (!send) return;
    const dur = (Date.now() - rec.t0) / 1000; if (dur < 1) return toast("Слишком коротко");
    const blob = new Blob(rec.chunks, {type: (rec.mimeType || "audio/webm").split(";")[0]});
    const url = await new Promise(ok => { const fr = new FileReader(); fr.onload = () => ok(fr.result); fr.readAsDataURL(blob); });
    toast("⏳ Отправляю голосовое…");
    try { const r = await api("/api/crm/voice", Object.assign({}, crmChat, {audio: url, duration: dur}));
      toast(r.msg); if (r.ok) { crmLastSig = ""; loadCrmChat(); } } catch (e) { toast(e.message); }
  };
  rec.stop();
}
$("crm-recx").onclick = () => crmVoiceStop(false);
$("crm-circle").onclick = () => openRecorder({title: "⭕ Кружок для клиента", min_sec: 1, max: 60, onSend: async (url, dur) => {
  try {
    const r = await api("/api/crm/circle", Object.assign({}, crmChat, {video: url, duration: dur}));
    if (tg.HapticFeedback) tg.HapticFeedback.notificationOccurred(r.ok ? "success" : "warning");
    if (!r.ok) { $("rec-hint").textContent = r.msg; $("rec-btn").disabled = false; $("rec-btn").textContent = sx("rec_again"); return recCamera(); }
    recClose(); toast(r.msg); crmLastSig = ""; loadCrmChat();
  } catch (e) { $("rec-hint").textContent = e.message; $("rec-btn").disabled = false; }
}});
$("crm-recok").onclick = () => crmVoiceStop(true);
function crmPut(text) { $("crm-input").value = text; crmFit(); $("crm-sug").classList.add("hidden"); $("crm-input").focus(); }
$("crm-input").oninput = async () => {
  crmFit();
  const v = $("crm-input").value, box = $("crm-sug");
  if (!v.startsWith("/")) { box.classList.add("hidden"); return; }
  const list = (crmTpls || await crmLoadTpls()).filter(t => (t.title + " " + t.text).toLowerCase().includes(v.slice(1).toLowerCase()));
  box.innerHTML = list.length ? list.map(t => `<div data-tp="${t.id}"><b>${esc(t.title)}</b><span>${esc(t.text)}</span></div>`).join("")
    : `<div style="color:var(--muted)">Нет быстрых ответов — добавьте кнопкой ⚡</div>`;
  box.classList.remove("hidden");
  box.querySelectorAll("[data-tp]").forEach(el => el.onclick = () => crmPut(crmTpls.find(t => t.id === +el.dataset.tp).text));
};
$("crm-input").onkeydown = e => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) $("crm-send").onclick(); };
$("crm-file").onchange = async () => {
  const f = $("crm-file").files[0]; $("crm-file").value = ""; if (!f) return;
  try { crmPhoto = await reportJpeg(f); } catch (e) { return toast(e.message); }
  $("crm-photo-img").src = crmPhoto; $("crm-photo").classList.remove("hidden"); crmFit();
};
$("crm-photo-x").onclick = () => { crmPhoto = null; $("crm-photo").classList.add("hidden"); crmFit(); };
$("crm-send").onclick = async () => {
  const text = $("crm-input").value.trim();
  if (!text && !crmPhoto) return crmVoiceStart();
  if (crmSending || !crmChat || (!text && !crmPhoto)) return;
  crmSending = true; $("crm-send").disabled = true;
  try {
    const r = await api("/api/crm/send", Object.assign({}, crmChat, {text}, crmPhoto ? {photo: crmPhoto} : {}));
    if (r.ok) { $("crm-input").value = ""; crmFit(); crmPhoto = null; $("crm-photo").classList.add("hidden");
                if (tg.HapticFeedback) tg.HapticFeedback.notificationOccurred("success"); crmLastSig = ""; await loadCrmChat(); }
    else toast(r.msg);
  } catch (e) { toast(e.message); }
  crmSending = false; $("crm-send").disabled = false;
};
async function crmTplSheet(manage) {
  const list = await crmLoadTpls();
  invSheet(`<h3>⚡ Быстрые ответы</h3>
    <div class="hint" style="font-size:12.5px;margin:-6px 0 10px">${manage ? "Нажмите, чтобы изменить. {имя} — подставится имя клиента."
      : "Нажмите — текст появится в поле ввода, можно поправить и отправить."}</div>
    ${list.length ? list.map(t => `<div class="kpi-row" style="cursor:pointer" data-tq="${t.id}"><div class="tt"><b>${esc(t.title)}</b>
      <div class="hint" style="font-size:12.5px;white-space:pre-wrap">${esc(t.text.slice(0, 160))}</div></div>${manage ? "<span>✏️</span>" : ""}</div>`).join("")
      : `<div class="empty">Быстрых ответов пока нет</div>`}
    ${manage ? `<button class="btn btn-main" style="width:100%;margin-top:12px" id="tq-new">＋ Быстрый ответ</button>`
      : `<button class="btn btn-soft" style="width:100%;margin-top:12px" id="tq-manage">⚙️ Добавить / изменить</button>`}
    <button class="btn btn-soft" style="width:100%;margin-top:8px" id="tq-close">Закрыть</button>`);
  $("tq-close").onclick = invSheetClose;
  if (manage) $("tq-new").onclick = () => crmTplEdit(null); else $("tq-manage").onclick = () => crmTplSheet(true);
  document.querySelectorAll("[data-tq]").forEach(el => el.onclick = () => {
    const t = list.find(x => x.id === +el.dataset.tq);
    if (manage) crmTplEdit(t); else { invSheetClose(); crmPut(t.text); }
  });
}
function crmTplEdit(t) {
  invSheet(`<h3>${t ? "✏️ Быстрый ответ" : "＋ Быстрый ответ"}</h3>
    <input id="tq-title" maxlength="60" placeholder="Название, например «Прайс» или «Адрес»" value="${t ? esc(t.title) : ""}">
    <textarea id="tq-text" rows="6" maxlength="4000" placeholder="Текст. {имя} — имя клиента">${t ? esc(t.text) : ""}</textarea>
    ${sheetBtns("Сохранить")}
    ${t ? `<button class="btn btn-soft" style="width:100%;margin-top:8px" id="tq-del">Удалить</button>` : ""}`);
  $("is-cancel").onclick = () => crmTplSheet(true);
  $("is-ok").onclick = async () => { await crmLoadTpls({action: "save", id: t ? t.id : 0, title: $("tq-title").value, text: $("tq-text").value});
    crmTplSheet(true); };
  if (t) $("tq-del").onclick = () => tg.showConfirm("Удалить быстрый ответ?", async ok => {
    if (ok) { await crmLoadTpls({action: "delete", id: t.id}); crmTplSheet(true); } });
}
$("crm-tpl").onclick = () => crmTplSheet(false);
/* 🤖 Автоответы: слова → ответ, бот отвечает клиенту сам (autoreply.py) */
let arData = null;
async function arLoad(body = {}) {
  try { arData = await api("/api/crm/autoreplies", body); if (arData.msg) toast(arData.msg); } catch (e) { toast(e.message); }
  return arData || {items: [], accounts: [], on: true, error: ""};
}
function arAccNames(r, d) {
  if (!r.accounts.length) return "все аккаунты";
  return r.accounts.map(id => (d.accounts.find(a => a.user_id === id) || {name: id}).name).join(", ");
}
async function arSheet(body) {
  const d = await arLoad(body);
  invSheet(`<h3>🤖 Автоответы</h3>
    <div class="hint" style="font-size:12.5px;margin:-6px 0 10px">Клиент пишет на рабочий аккаунт — если в сообщении есть слово из правила,
      бот отвечает от имени аккаунта как живой человек: пару секунд «читает», ставит «прочитано», «печатает…» и отправляет. Ничего не подошло — бот молчит, отвечает менеджер.
      Одному клиенту одно правило — не чаще раза в 6 ч; если менеджер сам писал клиенту последние 15 мин — бот не вмешивается.</div>
    <div class="kpi-row"><div class="tt"><b>${d.on ? "🟢 Включены" : "🔴 Выключены"}</b></div>
      <button class="btn btn-soft" id="ar-onoff" style="padding:6px 12px">${d.on ? "Выключить все" : "Включить"}</button></div>
    ${d.error ? `<div class="hint" style="font-size:12.5px;color:var(--red);margin:6px 0">⚠️ Последняя ошибка: ${esc(d.error)}</div>` : ""}
    ${d.items.length ? d.items.map(r => `<div class="kpi-row" style="cursor:pointer;${r.enabled ? "" : "opacity:.5"}" data-ar="${r.id}"><div class="tt">
        <b>🔑 ${esc(r.words)}</b>
        <div class="hint" style="font-size:12.5px;white-space:pre-wrap">${esc(r.text.slice(0, 160))}</div>
        <div class="hint" style="font-size:11.5px">📱 ${esc(arAccNames(r, d))} · ответил: ${r.hits}${r.enabled ? "" : " · выключен"}</div></div>
        <span>✏️</span></div>`).join("")
      : `<div class="empty">Правил пока нет. Нажмите «＋ Автоответ».</div>`}
    <button class="btn btn-main" style="width:100%;margin-top:12px" id="ar-new">＋ Автоответ</button>
    <button class="btn btn-soft" style="width:100%;margin-top:8px" id="ar-test">🧪 Проверить сообщение</button>
    <button class="btn btn-soft" style="width:100%;margin-top:8px" id="ar-close">Закрыть</button>`);
  $("ar-close").onclick = invSheetClose;
  $("ar-onoff").onclick = () => arSheet({action: "onoff", on: !d.on});
  $("ar-new").onclick = () => arEdit(null);
  $("ar-test").onclick = arTest;
  document.querySelectorAll("[data-ar]").forEach(el => el.onclick = () => arEdit(d.items.find(x => x.id === +el.dataset.ar)));
}
function arEdit(r) {
  const d = arData, sel = new Set(r ? r.accounts : []);
  invSheet(`<h3>${r ? "✏️ Автоответ" : "＋ Автоответ"}</h3>
    <div class="hint" style="font-size:12.5px;margin:0 0 4px">Слова через запятую (узб. и рус.). Достаточно части слова: «narx» найдёт и «narxi», и «narxlari».</div>
    <textarea id="ar-words" rows="2" maxlength="500" placeholder="narx, нарх, цена, сколько стоит">${r ? esc(r.words) : ""}</textarea>
    <div class="hint" style="font-size:12.5px;margin:6px 0 4px">Ответ клиенту. {имя} — подставится имя клиента.</div>
    <textarea id="ar-text" rows="6" maxlength="4000" placeholder="Assalomu alaykum, {имя}! Narxlar: ...">${r ? esc(r.text) : ""}</textarea>
    <div class="hint" style="font-size:12.5px;margin:6px 0 4px">Для каких аккаунтов (ничего не отмечено — для всех):</div>
    ${d.accounts.length ? d.accounts.map(a => `<label class="kpi-row" style="cursor:pointer"><div class="tt">${a.enabled ? "🟢" : "🔴"} ${esc(a.name)}</div>
      <input type="checkbox" data-aracc="${a.user_id}" ${sel.has(a.user_id) ? "checked" : ""} style="width:auto;margin:0"></label>`).join("")
      : `<div class="hint">Рабочие аккаунты не подключены.</div>`}
    <label class="kpi-row" style="cursor:pointer"><div class="tt"><b>Включён</b></div>
      <input type="checkbox" id="ar-en" ${!r || r.enabled ? "checked" : ""} style="width:auto;margin:0"></label>
    ${sheetBtns("Сохранить")}
    ${r ? `<button class="btn btn-soft" style="width:100%;margin-top:8px" id="ar-del">Удалить</button>` : ""}`);
  $("is-cancel").onclick = () => arSheet();
  $("is-ok").onclick = async () => {
    const accounts = [...document.querySelectorAll("[data-aracc]")].filter(x => x.checked).map(x => +x.dataset.aracc);
    const res = await arLoad({action: "save", id: r ? r.id : 0, words: $("ar-words").value, text: $("ar-text").value,
                              accounts, enabled: $("ar-en").checked});
    if (res.ok) arSheet();
  };
  if (r) $("ar-del").onclick = () => tg.showConfirm("Удалить автоответ?", ok => { if (ok) arSheet({action: "delete", id: r.id}); });
}
function arTest() {
  invSheet(`<h3>🧪 Проверить сообщение</h3>
    <div class="hint" style="font-size:12.5px;margin:-6px 0 10px">Напишите, как написал бы клиент — покажу, что ответит бот. Клиентам ничего не уходит.</div>
    <textarea id="ar-q" rows="3" placeholder="Assalomu alaykum, narxi qancha?"></textarea>
    <div id="ar-res" style="margin-top:8px"></div>
    ${sheetBtns("Проверить")}`);
  $("is-cancel").onclick = () => arSheet();
  $("is-ok").onclick = async () => {
    const d = await arLoad({action: "test", text: $("ar-q").value});
    $("ar-res").innerHTML = d.rule ? `<div class="card" style="padding:10px 12px"><div class="hint" style="font-size:12px">Сработает правило: 🔑 ${esc(d.rule.words)}</div>
      <div style="white-space:pre-wrap;margin-top:4px">${esc(d.rule.text)}</div></div>`
      : `<div class="empty">Ни одно правило не подошло — бот промолчит, ответит менеджер.</div>`;
  };
}
$("crm-auto").onclick = () => arSheet();

$("crm-back").onclick = () => show("crm");
/* Заметки и задачи по клиенту */
let crmInf = {notes: [], tasks: []};
async function crmInfo(body) {
  if (!crmChat) return;
  try { const r = await api("/api/crm/info", Object.assign({}, crmChat, body || {})); crmInf = r; if (r.msg) toast(r.msg); }
  catch (e) { return toast(e.message); }
  const open = crmInf.tasks.filter(t => !t.done), n = crmInf.notes[0];
  $("crm-pin").classList.toggle("hidden", !open.length && !n);
  if (!open.length && !n) return;
  $("crm-pin").innerHTML = `<i></i><div>${open.length ? `<b>📌 Задачи: ${open.length}</b><span>${esc(open[0].title)} · ${open[0].due.slice(8, 10)}.${open[0].due.slice(5, 7)} · ${esc(open[0].who)}</span>`
    : `<b>📝 Заметка</b><span>${esc(n.text)}</span>`}</div>`;
  $("crm-pin").onclick = () => open.length ? crmTaskSheet() : crmNotesSheet();
}
function crmNotesSheet() {
  invSheet(`<h3>📝 Заметки о клиенте</h3>
    <textarea id="cn-text" rows="3" maxlength="2000" placeholder="Например: хочет серьги под золото, бюджет 300 тыс."></textarea>
    <button class="btn btn-main" style="width:100%" id="cn-add">Сохранить заметку</button>
    <div style="margin-top:12px">${crmInf.notes.length ? crmInf.notes.map(x => `<div class="kpi-row"><div class="tt" style="white-space:pre-wrap">${esc(x.text)}
      <div class="hint" style="font-size:12px">${esc(x.who)} · ${x.at.slice(8, 10)}.${x.at.slice(5, 7)} ${x.at.slice(11, 16)}</div></div>
      <button class="btn btn-soft btn-sm" data-cnd="${x.id}">✕</button></div>`).join("") : `<div class="empty">Заметок пока нет</div>`}</div>
    <button class="btn btn-soft" style="width:100%;margin-top:10px" id="cn-close">Закрыть</button>`);
  $("cn-close").onclick = invSheetClose;
  $("cn-add").onclick = async () => { const text = $("cn-text").value.trim(); if (!text) return toast("Напишите заметку");
    await crmInfo({action: "note", text}); crmNotesSheet(); };
  document.querySelectorAll("[data-cnd]").forEach(b => b.onclick = () => tg.showConfirm("Удалить заметку?", async ok => {
    if (ok) { await crmInfo({action: "del_note", id: +b.dataset.cnd}); crmNotesSheet(); } }));
}
function crmTaskSheet() {
  const today = new Date(Date.now() - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  const people = [[data.me_id || 0, "Мне"]].concat((data.team || []).map(e => [e.id, e.name]));
  invSheet(`<h3>📌 Задача по клиенту</h3>
    <input id="ct-title" maxlength="250" placeholder="Например: перезвонить, отправить каталог">
    <div class="f-lbl" style="margin-top:0">Когда</div>
    <div class="kpi-seg" id="ct-day"><button data-d="today" class="on">Сегодня</button><button data-d="tomorrow">Завтра</button>
      <label class="kpi-other"><span id="ct-other">Дата…</span><input type="date" id="ct-pick" min="${today}"></label></div>
    <div class="f-lbl">Кому</div>
    <select id="ct-who">${people.map(([id, n]) => `<option value="${id}">${esc(n)}</option>`).join("")}</select>
    ${sheetBtns("Поставить задачу")}
    ${crmInf.tasks.length ? `<div class="f-lbl" style="margin-top:14px">Задачи по этому клиенту</div>` + crmInf.tasks.map(t => `<div class="kpi-row ${t.done ? "paid" : ""}">
      <div class="tt">${t.done ? "✅" : "📌"} ${esc(t.title)}<div class="hint" style="font-size:12px">${t.due.slice(8, 10)}.${t.due.slice(5, 7)} · ${esc(t.who)}</div></div></div>`).join("") : ""}`);
  let day = "today";
  const pick = el => document.querySelectorAll("#ct-day > *").forEach(x => x.classList.toggle("on", x === el));
  document.querySelectorAll("#ct-day [data-d]").forEach(b => b.onclick = () => { day = b.dataset.d; pick(b); $("ct-other").textContent = "Дата…"; });
  $("ct-pick").onchange = () => { if (!$("ct-pick").value) return; day = $("ct-pick").value; pick($("ct-pick").parentElement);
    $("ct-other").textContent = day.slice(8, 10) + "." + day.slice(5, 7); };
  $("is-cancel").onclick = invSheetClose;
  $("is-ok").onclick = async () => { const title = $("ct-title").value.trim(); if (!title) return toast("Напишите задачу");
    const assignee = +$("ct-who").value; invSheetClose(); await crmInfo({action: "task", title, day, assignee}); };
}
$("crm-notes").onclick = crmNotesSheet;
$("crm-task").onclick = crmTaskSheet;
function renderDash() {
  renderBossDay();
  const o = data.projects, cl = data.clients || {}, et = data.earnings_team || [];
  $("d-proj").textContent = o ? o.projects.length : "—";
  $("d-team").textContent = (data.team || []).length;
  $("d-earn").textContent = money0(et.reduce((a, x) => a + x.total, 0), "").trim();
  $("d-cl").textContent = cl.all != null ? cl.all : cl.total != null ? cl.total : "—";
  const d = o && o.day;
  $("d-date").textContent = o ? o.today : "";
  const pa = data.posting && data.posting.history;
  $("d-post").textContent = pa ? `постов: ${pa.length}` : "посты";
  // мои задачи на сегодня: просроченные, на сегодня, сделанные сегодня
  if (!d) { $("d-tasks").innerHTML = ""; return; }
  const sec = (title, rows) => rows.length ? `<div class="day-h">${title}</div>` + rows.map(x => ptaskRow(x, true)).join("") : "";
  const todo = d.today.length + d.overdue.length;
  $("d-tasks").innerHTML = (todo || d.done_today.length)
    ? sec(`<span style="color:var(--red)">🔴 Просрочено (${d.overdue.length})</span>`, d.overdue)
      + sec(`📅 Сегодня (${d.today.length})`, d.today) + sec("✅ Сделано сегодня", d.done_today)
    : `<div class="empty">На сегодня задач нет. Отличная работа! ✨</div>`;
  bindPtasks();
  const projs = o.projects || [];
  $("d-add-row").style.display = $("d-add-proj").style.display = projs.length ? "" : "none";
  const keep = $("d-add-proj").value;
  $("d-add-proj").innerHTML = projs.map(p => `<option value="${p.id}">📁 ${esc(p.title)}</option>`).join("");
  if (keep && projs.some(p => String(p.id) === keep)) $("d-add-proj").value = keep;
}
$("d-shop-tile").onclick = () => $("go-shop").onclick();
$("wl-edit").onclick = () => brandSheet();
$("d-add-btn").onclick = () => {
  const title = $("d-add").value.trim(); if (!title) return toast("Введите задачу");
  projAct({action: "add_task", id: +$("d-add-proj").value, title, due: P().today_iso}).then(() => { $("d-add").value = ""; });
};
$("d-add").onkeydown = e => { if (e.key === "Enter") $("d-add-btn").onclick(); };
/* Заголовки страниц — в виде карточки с логотипом */
document.querySelectorAll(".page-title").forEach(t => {
  const sub = t.nextElementSibling;
  if (!sub || !sub.classList.contains("page-sub")) return;
  const hero = document.createElement("div");
  hero.className = "hero";
  hero.innerHTML = `<div style="min-width:0"></div>`;
  if (!t.dataset.sx) t.textContent = t.textContent.replace(/^[^\p{L}\p{N}]+/u, "");
  t.before(hero);
  hero.lastElementChild.append(t, sub);
});
$("go-staff").onclick = () => show("staff");
/* Связь продавцов BILLZ с сотрудниками */
/* Кнопка «Связать с продавцом BILLZ»: список реальных продавцов из BILLZ, выбор касанием */
async function billzPick(uid, name, onDone) {
  invSheet(`<h3>🔗 ${esc(name)} — продавец BILLZ</h3><div class="empty">⏳ Загружаю продавцов из BILLZ…</div>`);
  let r; try { r = await api("/api/sellers", {view: "billz"}); } catch (e) { return invSheet(`<h3>🔗 Продавец BILLZ</h3><div class="empty">${esc(e.message)}</div>`); }
  const me = (r.emps.find(e => e.id === uid) || {}).billz || [];
  const taken = {}; r.emps.forEach(e => e.billz.forEach(n => { if (e.id !== uid) taken[n] = e.name; }));
  const sel = new Set(me);
  const draw = () => {
    const q = ($("bp-q") && $("bp-q").value || "").toLowerCase();
    $("bp-list").innerHTML = r.names.filter(n => !q || n.toLowerCase().includes(q)).map(n =>
      `<button data-bp="${esc(n)}" class="${sel.has(n) ? "on" : ""}">${sel.has(n) ? "✅ " : ""}${esc(n)}${taken[n] ? ` <span class="hint" style="font-size:11px">· ${esc(taken[n])}</span>` : ""}</button>`).join("")
      || `<div class="hint" style="font-size:13px">${r.names.length ? "Никого не нашлось" : "BILLZ не отдал список продавцов — впишите имя вручную ниже."}</div>`;
    document.querySelectorAll("[data-bp]").forEach(b => b.onclick = () => { const n = b.dataset.bp; sel.has(n) ? sel.delete(n) : sel.add(n); draw(); });
  };
  invSheet(`<h3>🔗 ${esc(name)} — продавец BILLZ</h3>
    <div class="hint" style="font-size:12.5px;margin:-6px 0 8px">Нажмите на продавца из BILLZ (можно несколько).${r.source ? " Источник: " + (r.source.startsWith("/") ? "сотрудники в BILLZ" : "продажи BILLZ") + "." : ""}</div>
    ${r.names.length > 8 ? `<input id="bp-q" placeholder="🔎 Поиск">` : ""}
    <div class="quick" id="bp-list" style="margin:0 0 10px;max-height:45vh;overflow:auto"></div>
    <input id="bp-manual" placeholder="или вписать вручную, как в BILLZ" maxlength="100">
    ${r.error && !r.names.length ? `<div class="hint" style="font-size:11.5px;margin:-4px 0 8px">BILLZ: ${esc(r.error)}</div>` : ""}
    ${sheetBtns("Сохранить")}`);
  draw(); if ($("bp-q")) $("bp-q").oninput = draw;
  $("is-cancel").onclick = invSheetClose;
  $("is-ok").onclick = async () => {
    const extra = $("bp-manual").value.trim(); if (extra) sel.add(extra);
    try { const x = await api("/api/sellers", {action: "save_emp", view: "emp", links: {[uid]: [...sel].join(", ")}}); toast(x.msg); invSheetClose();
      if (onDone) onDone(); else load(); } catch (e) { toast(e.message); }
  };
}
/* Связь сотрудников с BILLZ без продаж: у каждого сотрудника — как он записан продавцом в BILLZ */
async function sellersEmpSheet() {
  invSheet(`<h3>🔗 Сотрудники ↔ BILLZ</h3><div class="empty">⏳</div>`);
  let r; try { r = await api("/api/sellers", {view: "emp"}); } catch (e) { return toast(e.message); }
  invSheet(`<h3>🔗 Сотрудники ↔ BILLZ</h3>
    <div class="hint" style="font-size:12.5px;margin:-6px 0 10px">Впишите, как каждый сотрудник записан продавцом в BILLZ — точно как в BILLZ
      (например «Махира»). Несколько вариантов — через запятую. Пусто — не связан.</div>
    ${r.emps.map(e => `<div class="kpi-row" style="flex-wrap:wrap"><div class="tt" style="flex:1 1 100%"><b>${esc(e.name)}</b></div>
      <input data-se="${e.id}" maxlength="200" placeholder="Имя в BILLZ" value="${esc(e.billz.join(", "))}" style="margin:6px 0 0">
      <button class="btn btn-soft btn-sm" style="width:100%;margin-top:6px" data-sep="${e.id}" data-sen="${esc(e.name)}">🔗 Выбрать продавца из BILLZ</button></div>`).join("")}
    ${sheetBtns("Сохранить")}
    <button class="link" id="sl-from-sales" style="display:block;margin:12px auto 0;font-size:13px">📥 Подобрать по продажам BILLZ</button>`);
  $("is-cancel").onclick = invSheetClose;
  $("sl-from-sales").onclick = sellersSheet;
  document.querySelectorAll("[data-sep]").forEach(b => b.onclick = () => billzPick(+b.dataset.sep, b.dataset.sen, sellersEmpSheet));
  $("is-ok").onclick = async () => {
    const links = {}; document.querySelectorAll("[data-se]").forEach(i => { links[i.dataset.se] = i.value; });
    try { const x = await api("/api/sellers", {action: "save_emp", view: "emp", links}); toast(x.msg); invSheetClose(); load(); }
    catch (e) { toast(e.message); }
  };
}
async function sellersSheet() {
  invSheet(`<h3>🔗 Продавцы BILLZ</h3><div class="empty">⏳</div>`);
  let r; try { r = await api("/api/sellers"); } catch (e) { return invSheet(`<h3>🔗 Продавцы BILLZ</h3><div class="empty">${esc(e.message)}</div>`); }
  const opt = (sel) => `<option value="0">— не сотрудник / не связывать —</option>` +
    r.team.map(t => `<option value="${t.id}" ${t.id === sel ? "selected" : ""}>${esc(t.name)}</option>`).join("");
  const sug = r.items.filter(x => !x.saved && x.suggested).length, d = r.diag || {};
  const diag = `<div class="hint" style="font-size:12px;margin:0 0 10px;padding:8px 10px;border:1px solid var(--line);border-radius:12px">
    📊 Продаж в копии BILLZ: ${d.total || 0} · за неделю: ${d.week || 0} (с продавцом: ${d.week_sellers || 0})
    ${d.last_sale ? " · последняя: " + esc(d.last_sale) : ""}${d.mirror_at ? "<br>🔄 Обновлено: " + esc(d.mirror_at) + " (" + esc(d.mirror_last || "") + ")" : ""}
    ${d.billz_on === false ? "<br>⚠️ BILLZ не подключён" : d.report_on === false ? "<br>⚠️ BILLZ не даёт отчёт продаж — копия не обновляется сама" : ""}
    ${d.keys && d.keys.seller_fields ? "<br>🔎 Поля продавца в BILLZ: " + esc(JSON.stringify(d.keys.seller_fields).slice(0, 200)) : ""}
    <button class="btn btn-soft btn-sm" style="width:100%;margin-top:8px" id="sl-refresh">🔄 Загрузить продажи за неделю из BILLZ</button></div>`;
  invSheet(`<h3>🔗 Продавцы BILLZ ↔ сотрудники</h3>
    <div class="hint" style="font-size:12.5px;margin:-6px 0 10px">Продавцы из продаж BILLZ за полгода. Система предложила совпадения по имени —
      проверьте и нажмите «Сохранить».</div>${diag}
    ${r.items.length ? r.items.map((x, i) => `<div class="kpi-row" style="flex-wrap:wrap">
      <div class="tt" style="flex:1 1 100%"><b>${esc(x.name)}</b> <span class="hint" style="font-size:12px">· продаж: ${x.sales} · посл. ${x.last.slice(8, 10)}.${x.last.slice(5, 7)}</span>
        ${x.saved ? (x.uid ? ' <span class="pen-tag">✅ связан</span>' : ' <span class="hint" style="font-size:12px">не связан</span>')
          : x.suggested ? ' <span class="pen-tag" style="color:#fbbf24">💡 предложение</span>' : ""}</div>
      <select data-sl="${i}" style="margin:6px 0 0">${opt(x.saved ? x.uid : x.suggested)}</select></div>`).join("")
      : `<div class="empty">Продавцов пока нет — нажмите «Загрузить продажи за неделю».</div>`}
    ${r.items.length ? sheetBtns(sug ? `Сохранить (предложений: ${sug})` : "Сохранить") : `<button class="btn btn-soft" style="width:100%" id="is-cancel">Закрыть</button>`}`);
  $("is-cancel").onclick = invSheetClose;
  $("sl-refresh").onclick = async () => {
    $("sl-refresh").disabled = true; $("sl-refresh").textContent = "⏳ Загружаю из BILLZ…";
    try { const x = await api("/api/sellers", {action: "refresh"}); toast(x.msg); } catch (e) { toast(e.message); }
    sellersSheet();
  };
  if ($("is-ok")) $("is-ok").onclick = async () => {
    const links = {}; document.querySelectorAll("[data-sl]").forEach(s => { links[r.items[+s.dataset.sl].name] = +s.value; });
    try { const x = await api("/api/sellers", {action: "save", links}); toast(x.msg); invSheetClose(); load(); } catch (e) { toast(e.message); }
  };
}
$("go-sellers").onclick = sellersEmpSheet;
/* Обратная связь после покупки: тест / включено, предпросмотр */
async function followupSheet(body) {
  let r; try { r = await api("/api/followup", body || {}); } catch (e) { return toast(e.message); }
  if (r.msg) toast(r.msg);
  const live = r.mode === "live";
  invSheet(`<h3>📞 Обратная связь после покупки</h3>
    <div class="hint" style="font-size:12.5px;margin:-6px 0 10px">По каждой новой продаже BILLZ (с ${esc(r.since)}) на следующий день в ${r.hour}:00
      продавцу — задача связаться с клиентом. Продавец определяется по связи «Продавцы BILLZ ↔ сотрудники». Задача не мешает отметить уход.</div>
    <div class="kpi-res" style="margin:0 0 10px">${live ? "✅ <b style='font-size:15px'>Включено</b> — задачи ставятся менеджерам"
      : "🧪 <b style='font-size:15px;color:#fbbf24'>Тест</b> — менеджерам ничего не отправляется, предпросмотр утром только вам"}</div>
    <div class="pen-stats three" style="margin-bottom:10px"><div><b>${r.pending}</b><span>ждут</span></div>
      <div><b>${live ? r.tasks : r.test}</b><span>${live ? "задач поставлено" : "в тесте"}</span></div><div><b>${r.unlinked + r.noclient + (r.noname || 0) + (r.skiptest || 0)}</b><span>пропущено</span></div></div>
    ${r.text ? `<div class="hint" style="font-size:13px;white-space:pre-wrap;border:1px solid var(--line);border-radius:12px;padding:10px;margin-bottom:10px;max-height:40vh;overflow:auto">${esc(r.text)}</div>` : ""}
    <details style="margin-bottom:10px"><summary style="cursor:pointer;font-size:14px;padding:6px 0">🧪 Тестовые клиенты — без обратной связи
      (${(r.clients || []).filter(c => c.test).length})</summary>
      <div class="hint" style="font-size:12px;margin:4px 0 6px">Отметьте свои тестовые / розничные карточки — по ним задачи не ставятся. Остальные клиенты не трогаются.</div>
      ${(r.clients || []).map((c, i) => `<div style="display:flex;align-items:center;gap:8px;padding:6px 0;border-top:1px solid var(--line)">
        <div style="flex:1;min-width:0;font-size:13px">${c.test ? "🧪 " : ""}${esc(c.name)}<div class="hint" style="font-size:11.5px">${esc(c.phone)} · покупок ${c.n}</div></div>
        <button class="btn ${c.test ? "btn-main" : "btn-soft"}" style="padding:6px 10px;font-size:12.5px" data-fu-test="${i}">${c.test ? "Снять" : "🧪 Тест"}</button></div>`).join("")
        || '<div class="hint" style="font-size:12.5px">Пока нет продаж с клиентами</div>'}</details>
    <button class="btn btn-soft" style="width:100%" id="fu-prev">👁 Проверить сейчас</button>
    <button class="btn btn-soft" style="width:100%;margin-top:8px" id="fu-now">📌 Поставить задачи сейчас (не ждать утра)</button>
    <button class="btn ${live ? "btn-soft" : "btn-main"}" style="width:100%;margin-top:8px" id="fu-mode">${live ? "🧪 Вернуть тестовый режим" : "✅ Включить для менеджеров"}</button>
    <button class="btn btn-soft" style="width:100%;margin-top:8px" id="fu-close">Закрыть</button>`);
  $("fu-close").onclick = invSheetClose;
  document.querySelectorAll("[data-fu-test]").forEach(b => b.onclick = () => {
    const c = r.clients[+b.dataset.fuTest];
    followupSheet({action: "test", key: c.key, name: c.name, on: !c.test}).then(() => {
      const d = document.querySelector("#inv-sheet details, .sheet details"); if (d) d.open = true; });
  });
  $("fu-prev").onclick = () => followupSheet({action: "preview"});
  $("fu-now").onclick = () => tg.showConfirm("Поставить задачи «обратная связь» прямо сейчас по всем ожидающим продажам?",
    ok => ok && followupSheet({action: "now"}));
  $("fu-mode").onclick = () => tg.showConfirm(live ? "Вернуть тестовый режим? Задачи перестанут ставиться." :
    "Включить? Менеджеры начнут получать задачи «обратная связь» по новым продажам.", ok => ok && followupSheet({action: "mode", mode: live ? "test" : "live"}));
}
$("go-followup").onclick = () => followupSheet();
$("cancel-late").onclick = () => tg.showConfirm("Отменить все штрафы за опоздание за сегодня и не выписывать новые до конца дня?",
  ok => ok && action("/api/cancel_late_fines"));
$("go-projects").onclick = () => show("projects");
$("go-posting").onclick = () => show("posting");
$("go-posting-me").onclick = () => show("posting");
$("go-earn").onclick = () => show("earn");
$("go-done").onclick = () => $("my-tasks-card").scrollIntoView({behavior: "smooth", block: "start"});
$("go-earn-admin").onclick = () => show("earn-admin");
$("go-inv-admin").onclick = () => data.invest_enabled ? show("invest-admin") : toast(SOON);
/* Раздел выключен: карточки «Инвестиции» — в виде «Скоро» */
function investSoon() {
  // вызывается при каждом автообновлении кабинета — повторный вызов ничего не меняет
  ["go-inv", "go-inv-admin"].forEach(id => {
    const el = $(id);
    if (!el) return;
    el.classList.add("soon");
    const mine = id === "go-inv" && data.profile;  // карточка сотрудника — на его языке
    const sub = el.querySelector(".f-sub"); if (sub) sub.textContent = mine ? sx("soon") : "Раздел скоро появится";
    const badge = el.querySelector("#inv-admin-badge"); if (badge) badge.innerHTML = "";
    const arrow = el.querySelector(".f-arrow");
    if (arrow) arrow.outerHTML = `<span class="soon-pill" style="margin-left:auto"></span>`;
    const pill = el.querySelector(".soon-pill"); if (pill) pill.textContent = mine ? sx("soon_pill") : "Скоро ⏳";
  });
  if (view === "invest" || view === "invest-admin") view = data.is_employee ? "me" : "team";
}
$("ava-file").onchange = async (ev) => {
  const file = ev.target.files[0];
  ev.target.value = "";
  if (!file) return;
  try {
    toast(data.profile ? sx("photo") : "Загружаю фото…");
    await action("/api/avatar", {image: await squareJpeg(file)});
  } catch (e) { toast(e.message); }
};
$("cl-refresh").onclick = async () => {
  $("cl-refresh").textContent = ct("refreshing");
  await load(true);
};
$("cl-file").onchange = async (ev) => {
  const file = ev.target.files[0];
  ev.target.value = "";
  if (!file) return;
  try {
    toast(ct("photo"));
    await action("/api/avatar", {image: await squareJpeg(file)});
  } catch (e) { toast(e.message); }
};
$("btn-mark").onclick = async () => {  // кружок — прямо в кабинете; геолокация — сама, сотрудник ничего не отправляет
  const b = $("btn-mark"); if (b.disabled) return; b.disabled = true;
  try { if (!teamFresh) await load(true);  // после запуска из памяти — сначала свежие данные
        await action(data.profile.on_site ? "/api/checkout" : "/api/checkin", {video: 1, geo: await getGeo()}); }
  finally { b.disabled = false; }
};
let tRepeat = "once";
const tUsers = new Set();  // кому ставим задачу (выбор сохраняется при автообновлении)
function renderTaskUsers() {
  const all = data.team.length && data.team.every(e => tUsers.has(e.id));
  $("t-users").innerHTML = `<button data-tu="all" class="${all ? "on" : ""}">✅ Все</button>` +
    data.team.map(e => `<button data-tu="${e.id}" class="${tUsers.has(e.id) ? "on" : ""}">${esc(e.name)}</button>`).join("");
  document.querySelectorAll("#t-users [data-tu]").forEach(b => b.onclick = () => {
    if (b.dataset.tu === "all") {
      const allOn = data.team.every(e => tUsers.has(e.id));
      data.team.forEach(e => allOn ? tUsers.delete(e.id) : tUsers.add(e.id));
    } else {
      const id = +b.dataset.tu; tUsers.has(id) ? tUsers.delete(id) : tUsers.add(id);
    }
    renderTaskUsers();
  });
  $("t-add").textContent = tUsers.size > 1 ? `Поставить задачу (${tUsers.size})` : "Поставить задачу";
}
document.querySelectorAll("#t-repeat [data-rep]").forEach(b => b.onclick = () => {
  tRepeat = b.dataset.rep;
  document.querySelectorAll("#t-repeat [data-rep]").forEach(x => x.classList.toggle("on", x === b));
  $("t-wd").classList.toggle("hidden", tRepeat !== "weekly");
  $("t-rep-hint").classList.toggle("hidden", tRepeat === "once");
  $("t-rep-hint").textContent = tRepeat === "daily"
    ? "Задача будет появляться каждый рабочий день сотрудника (по графику) в 07:00."
    : "Задача будет появляться раз в неделю в выбранный день в 07:00.";
});
$("t-add").onclick = () => {
  const title = $("t-title").value.trim();
  if (!title) return toast("Введите задачу");
  if (!tUsers.size) return toast("Выберите, кому поставить задачу");
  const body = {user_ids: [...tUsers], title, repeat: tRepeat};
  if (tRepeat === "weekly") body.weekday = +$("t-wd").value;
  action("/api/add_task", body).then(() => $("t-title").value = "");
};

$("f-add").onclick = () => {
  const reason = $("f-reason").value.trim();
  if (!reason) return toast("Укажите причину");
  tg.showConfirm("Выписать штраф?", ok => ok && action("/api/add_penalty",
    {user_id: +$("f-user").value, reason, amount: $("f-amount").value.trim()})
    .then(() => { $("f-reason").value = ""; $("f-amount").value = ""; }));
};

/* RADI ERP: экран из памяти телефона сразу, а данные с сервера — параллельно (не ждём проверку входа) */
function erpFastStart() {
  let st = null; try { st = JSON.parse(localStorage.getItem(erpCacheKey()) || "null"); } catch (e) {}
  if (st && st.me) {
    shopS = st; shopSig = JSON.stringify(st); openedShop = true; view = "shop";
    shopTab = st.me.role === "owner" || !st.me.perms.includes("sell") ? "home" : "sell"; erpRestoreView();
    $("loading").classList.add("hidden"); show("shop"); shopNav(); renderShop(); hideSplash(true);
  }
  if (st && st.me) loadShop(true);  // без сохранённого — как раньше, через load()
}
function erpBg() { if (!document.hidden && view === "shop" && shopS && Date.now() - lastTouch > 20000) loadShop(true); }
if (IS_APP && APP === "team" && !appToken.get()) location.replace("/?app=erp");  // вход в RADI Team — только из RADI ERP
else if (IS_APP) { if (appToken.get()) { if (ERP_APP) erpFastStart(); else teamFastStart(); load(true); setInterval(ERP_APP ? erpBg : bgLoad, 30000); } else appLogin(); }
else if (!tg.initData) hideSplash(), $("loading").innerHTML = "Kabinetni bot ichidagi tugma orqali oching: pastdagi «🏠» tugmasini bosing va " +
  "kelgan xabardagi «🏠 Kabinetni ochish» tugmasini bosing yoki maydon chap tomonidagi «Kabinet» tugmasini bosing.<br><br>" +
  "Откройте кабинет через бота: нажмите «🏠» внизу, затем «🏠 Открыть кабинет» в сообщении бота — или кнопку «Kabinet» слева от поля ввода.<br><br>" +
  "Open your account from the bot: tap «🏠» below, then «🏠 Open account» in the bot's message — or the «Kabinet» button left of the input field.";
else { load(true); setInterval(bgLoad, 30000); }  // при открытии — свежие данные из BILLZ
if (IS_APP && APP === "team") {  // кнопка «Касса» — вернуться в RADI ERP
  const kb = document.createElement("button"); kb.id = "to-erp"; kb.textContent = "🧾 Касса";
  kb.onclick = () => xfGo("/?app=erp", true); document.body.appendChild(kb);
}
</script>
</body>
</html>
"""
