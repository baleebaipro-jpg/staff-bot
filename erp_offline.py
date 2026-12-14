"""R-Kassa офлайн: копия базы для работы без интернета (docs/ERP.md, «R-Kassa офлайн»).

pack(uid) — то, что устройство сохраняет у себя, пока есть интернет: товары с ценами и остатками магазина сотрудника,
клиенты (как список «Все клиенты»), долги (как «Долги клиентов»). Без интернета экраны берут данные отсюда.
SW — service worker: страница программы и картинки хранятся на устройстве, программа открывается без интернета.
"""
import logging

import core
import shop

PACK_VERSION = 1


def pack(uid: int) -> dict:
    import catalog
    import erp_clients as ec
    me = shop.staff_row(uid)
    point = me.get("point_id")
    out = {"v": PACK_VERSION, "at": core.now().strftime(core.FMT), "company": shop.company(), "point_id": point}
    try:
        out["products"] = catalog.search("", "all", 0, 200000, point)["items"]
    except Exception:  # noqa: BLE001 — каталога может не быть
        logging.exception("R-Kassa офлайн: товары")
        out["products"] = []
    cl = ec.clients(uid, "", 0, 1000000)
    out["clients"] = cl["items"]
    out["clients_meta"] = {k: cl.get(k) for k in ("managers", "shops", "companies", "mine_n")}
    debts, off = [], 0
    while True:
        d = ec.debts(uid, "all", "", off, 500)
        debts += d["items"]
        off += 500
        if off >= d["n"]:
            break
    out["debts"] = debts
    with core.db() as c:  # второй номер и заметка — для поиска клиента в продаже
        extra = {r["id"]: {"phone2": r["phone2"] or "", "note": r["note"] or ""}
                 for r in c.execute("SELECT id, phone2, note FROM shop_clients")}
    for o in out["clients"]:
        o.update(extra.get(o["id"]) or {})
    return out


SW_JS = r"""/* R-Kassa: страница программы и картинки на устройстве — открывается без интернета (docs/ERP.md, «R-Kassa офлайн») */
const C = "rk-v1";
self.addEventListener("install", e => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));
const PAGE_KEY = "/?app=erp";
self.addEventListener("fetch", e => {
  const r = e.request;
  if (r.method !== "GET") return;
  const u = new URL(r.url);
  if (r.mode === "navigate" && u.origin === location.origin && u.pathname === "/" && /[?&]app=erp\b/.test(u.search)) {
    e.respondWith((async () => {  // сначала сервер (свежая версия), нет связи 6 с — копия с устройства
      const c = await caches.open(C);
      try {
        const net = await Promise.race([fetch(r), new Promise((_, no) => setTimeout(() => no(new Error("timeout")), 6000))]);
        if (net && net.ok) { c.put(PAGE_KEY, net.clone()); return net; }
        const old = await c.match(PAGE_KEY); return old || net;
      } catch (x) {
        const old = await c.match(PAGE_KEY);
        if (old) return old;
        throw x;
      }
    })());
    return;
  }
  const stat = u.origin === location.origin && u.pathname.startsWith("/static/");
  const tgjs = u.hostname === "telegram.org" && u.pathname.endsWith("telegram-web-app.js");
  if (stat || tgjs) {
    e.respondWith((async () => {  // картинки, шрифты: с устройства сразу, обновить в фоне
      const c = await caches.open(C);
      const old = await c.match(r);
      const net = fetch(r).then(res => { if (res && (res.ok || res.type === "opaque")) c.put(r, res.clone()); return res; }).catch(() => null);
      return old || (await net) || Response.error();
    })());
  }
});
"""
