"""XUPING Bonus: раз в неделю (понедельник с 14:00) — напоминание клиентам, что статус можно повысить в Hamyon:
вкладка статуса → кнопка «🚀 Statusni oshirish» под таблицей. Получают клиенты в боте (step=done), кроме Silver и Gold."""
import logging

import core
import i18n

DAY, HOUR = 0, 14  # понедельник, 14:00 (Asia/Tashkent)

T = {
    "uz": ("🚀 Endi statusingizni Hamyon'da oshirishingiz mumkin!\n\n"
           "👛 Hamyon → pastdagi status bo'limi → jadvalni ko'ring va «🚀 Statusni oshirish» tugmasini bosing.\n\n"
           "🥈 Silver: super past narx, shaxsiy menejer, nasiyaga sotish va boshqa imkoniyatlar ✨", "👛 Hamyonni ochish"),
    "ru": ("🚀 Теперь статус можно повысить прямо в Hamyon!\n\n"
           "👛 Hamyon → раздел статуса внизу → посмотрите таблицу и нажмите «🚀 Повысить статус».\n\n"
           "🥈 Silver: супер низкая цена, личный менеджер, продажа в рассрочку и другие возможности ✨", "👛 Открыть Hamyon"),
}
T["en"] = T["ru"]


def run() -> int:
    import json
    with core.db() as c:
        rows = [dict(r) for r in c.execute("SELECT user_id, lang, tier FROM clients WHERE step='done'")]
    sent = 0
    for cl in rows:
        if core.tier_of(cl) in ("silver", "gold"):
            continue
        text, btn = T.get(i18n.lang_of(cl.get("lang")), T["uz"])
        with core.db() as c:
            c.execute("INSERT INTO outbox(chat_id, text, markup, via) VALUES(?, ?, ?, 'client')",
                      (cl["user_id"], text, json.dumps([[[btn, "webapp"]]])))
        sent += 1
    logging.info("XUPING Bonus: напоминание «повысить статус» — %s клиентам", sent)
    return sent


def tick() -> int:
    t = core.now()
    if t.weekday() != DAY or t.hour < HOUR or not core.flag_once(f"status_week:{t.date().isoformat()}"):
        return 0
    return run()
