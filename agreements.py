"""Дополнительное соглашение к договору рассрочки (кабинет клиента → «Рассрочки» → договор → «📝 Доп. соглашение»).

Текст собирается сам: имя клиента (карточка ERP), номер договора и система рассрочки (Uzum Nasiya, Alif, …) — из продажи,
правила обмена (exchanges.py) и замороженного бонуса (shop.FREEZE_DAYS) — из системы. Клиент отмечает три пункта и нажимает
«Согласен» — согласие (дата, время, Telegram, номер, полный текст) хранится в таблице shop_agreements и видно в R-Kassa →
карточка клиента → «Рассрочки». Языки — узбекский и русский (английский кабинет — русский текст).
"""
from __future__ import annotations

import hashlib
import core

VERSION = 1
SELLER = "XUPING Uzbekistan"


def init() -> None:
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS shop_agreements(id INTEGER PRIMARY KEY AUTOINCREMENT, client_id INTEGER, "
                  "sale_id INTEGER UNIQUE, company_id INTEGER, contract TEXT, system TEXT, name TEXT, phone TEXT, amount REAL, "
                  "lang TEXT, bot_uid INTEGER, version INTEGER, text TEXT, hash TEXT, accepted_at TEXT)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_shop_agreements_client ON shop_agreements(client_id)")


def _m(v) -> str:
    return f"{float(v or 0):,.0f}".replace(",", " ")


def _d(v) -> str:
    s = str(v or "")[:10]
    return ".".join(reversed(s.split("-"))) if len(s) == 10 else ""


_DN = {"uz": ["dushanba", "seshanba", "chorshanba", "payshanba", "juma", "shanba", "yakshanba"],
       "ru": ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]}


def _ctx(c, cid: int, sale_id: int) -> dict | None:
    """Данные договора для текста: клиент, номер договора, система, сумма, обмены, бонус."""
    import exchanges
    import shop
    s = c.execute("SELECT s.*, sc.name AS cname, sc.phone AS cphone FROM shop_sales s JOIN shop_clients sc ON sc.id=s.client_id "
                  "WHERE s.id=? AND s.client_id=?", (int(sale_id), int(cid))).fetchone()
    if not s:
        return None
    pay = c.execute("SELECT sp.amount, t.title FROM shop_sale_pay sp JOIN shop_pay_types t ON t.id=sp.pay_type_id "
                    "WHERE sp.sale_id=? AND t.kind='nasiya' ORDER BY sp.amount DESC", (int(sale_id),)).fetchall()
    if not pay:
        return None
    import exchanges
    if not exchanges.nav_on(s["nav_mode"] if "nav_mode" in s.keys() else None):  # «🚀 Наворот режим» выключен у договора
        return None
    b = c.execute("SELECT amount, unfreeze_at, status FROM shop_bonus WHERE sale_id=? AND status<>'cancelled'", (int(sale_id),)).fetchone()
    co = s["company_id"] or 1
    seller = SELLER
    if co != 1:
        r = c.execute("SELECT title FROM shop_companies WHERE id=?", (co,)).fetchone()
        seller = (r["title"] if r else "") or SELLER
    ext = s["exch_total"] if "exch_total" in s.keys() else 0
    till = exchanges.till(s["created_at"])
    return {"cid": int(cid), "sale_id": int(sale_id), "co": co, "seller": seller,
            "name": (s["cname"] or "").strip() or "—", "phone": s["cphone"] or "",
            "contract": (s["contract"] or "").strip(), "system": ", ".join(dict.fromkeys(p["title"] for p in pay if p["title"])) or "—",
            "amount": sum(p["amount"] or 0 for p in pay), "total": (s["amount"] or 0) - (s["discount"] or 0),
            "date": _d(s["created_at"]), "exch": int(ext or 0), "exch_till": _d(till) if till else "",
            "exch_days": [int(i) for i in exchanges.days()], "valid_days": exchanges.VALID_DAYS,
            "bonus": (b["amount"] if b else 0) or 0, "bonus_until": _d(b["unfreeze_at"]) if b and b["unfreeze_at"] else "",
            "freeze_days": exchanges.freeze_days(s["freeze_m"] if "freeze_m" in s.keys() else None),
            "freeze_months": int((s["freeze_m"] if "freeze_m" in s.keys() else None) or 7)}


def text(x: dict, lang: str = "uz") -> dict:
    """Текст соглашения: {"title", "head", "sections": [[заголовок, [абзацы]]], "checks": [3 пункта], "btn"}."""
    lang = "uz" if lang == "uz" else "ru"
    ct = x["contract"] or ("—" if lang == "ru" else "—")
    days = ", ".join(_DN[lang][i] for i in x["exch_days"]) or _DN[lang][4]
    exch = x["exch"]
    if lang == "ru":
        ex_n = (f"По Договору предусмотрено {exch} (количество) обмен(а/ов) товара." if exch else
                "По Договору обмен товара не предусмотрен, если Продавец не добавит обмены отдельно в личном кабинете Покупателя.")
        bonus = (f"По Договору начислен замороженный бонус в размере {_m(x['bonus'])} сум"
                 + (f", срок разморозки — {x['bonus_until']}." if x["bonus_until"] else ".")) if x["bonus"] else \
            "По Договору замороженный бонус не начислен (если он будет начислен позже — условия этого раздела применяются к нему)."
        return {
            "title": f"Дополнительное соглашение к договору рассрочки № {ct}",
            "head": [f"Дата покупки: {x['date']}", f"Продавец: {x['seller']}", f"Покупатель: {x['name']}",
                     f"Система рассрочки: {x['system']}", f"Сумма в рассрочку: {_m(x['amount'])} сум"],
            "sections": [
                ["1. Стороны и предмет соглашения", [
                    f"1.1. Настоящее дополнительное соглашение (далее — «Соглашение») заключено между {x['seller']} (далее — «Продавец») "
                    f"и {x['name']} (далее — «Покупатель»), вместе — «Стороны».",
                    f"1.2. Соглашение является неотъемлемой частью договора рассрочки № {ct} от {x['date']}, оформленного Покупателем "
                    f"через систему рассрочки «{x['system']}» (далее — «Договор»), и определяет условия покупки, обмена товара, "
                    "начисления бонусов и иные отношения Сторон, связанные с Договором.",
                    "1.3. Во всём, что не предусмотрено Соглашением, Стороны руководствуются Договором, правилами системы рассрочки и "
                    "законодательством Республики Узбекистан."]],
                ["2. Оформление договора рассрочки", [
                    f"2.1. Покупатель подтверждает, что лично, добровольно и без принуждения оформил и подписал Договор № {ct} "
                    f"в системе «{x['system']}», лично прошёл проверку (идентификацию) в этой системе и ознакомился с её условиями.",
                    "2.2. Покупатель подтверждает, что сумма, срок, график платежей и наценка (если есть) по Договору ему известны и понятны.",
                    "2.3. Рассрочку предоставляет система рассрочки. Продавец получил оплату за товар от системы рассрочки; обязательства "
                    "Покупателя по ежемесячным платежам существуют перед системой рассрочки и не зависят от обмена товара, начисления "
                    "бонусов или иных условий Соглашения.",
                    "2.4. Просрочки платежей, пени, штрафы и иные последствия неуплаты определяются договором между Покупателем и "
                    "системой рассрочки. Продавец за них не отвечает и не вправе их отменять."]],
                ["3. Товар и его приёмка", [
                    "3.1. Покупатель в момент покупки лично осмотрел товар, проверил его внешний вид, размер, комплектность, вес и пробу "
                    "(для ювелирных изделий), и претензий к товару не имеет.",
                    "3.2. Покупатель получил товар, чек (электронный чек в Telegram-боте) и всю необходимую информацию о товаре.",
                    "3.3. С момента передачи товара риск его случайной гибели, утраты или повреждения переходит к Покупателю."]],
                ["4. Обмен товара", [
                    "4.1. " + ex_n,
                    f"4.2. Обмены действуют {x['valid_days']} дней со дня покупки"
                    + (f" — до {x['exch_till']} включительно" if x["exch_till"] else "")
                    + ". Неиспользованные обмены по истечении этого срока сгорают и не компенсируются.",
                    f"4.3. Обмен проводится только в дни обмена: {days}. Дни обмена устанавливает Продавец и может их менять, "
                    "сообщая об этом в личном кабинете или в Telegram-боте.",
                    "4.4. Для обмена Покупатель в день обмена открывает в личном кабинете (XUPING Hamyon) раздел «Рассрочки» → договор → "
                    "«🔁 Обмен», подтверждает использование обмена и показывает продавцу QR-код (или 6-значный код).",
                    "4.5. QR-код действует только в день его получения. Обмен считается использованным в момент получения QR-кода, "
                    "даже если Покупатель не пришёл в магазин в этот день.",
                    "4.6. Принимается товар без следов носки, повреждений, деформации и изменения размера, в полной комплектности, "
                    "с сохранёнными бирками и упаковкой.",
                    "4.7. Товар обменивается на другой товар Продавца равной или большей стоимости; если новый товар дороже, Покупатель "
                    "доплачивает разницу. Обмен не является возвратом: деньги за товар не выдаются, сумма Договора не меняется.",
                    "4.8. Продавец вправе отказать в обмене, если нарушены условия пунктов 4.2–4.6."]],
                ["5. Бонусы", [
                    "5.1. " + bonus,
                    f"5.2. Замороженный бонус нельзя потратить до срока разморозки — {x['freeze_days']} дней (около {x['freeze_months']} месяцев) "
                    "с даты покупки. В срок бонус автоматически становится баллами Покупателя в программе лояльности Продавца.",
                    "5.3. Баллы можно использовать только для оплаты части следующих покупок у Продавца по правилам программы лояльности. "
                    "Баллы и бонусы не обмениваются на деньги, не передаются другим лицам и не наследуются.",
                    "5.4. Если Договор расторгнут или отменён, товар возвращён, либо система рассрочки отменила покупку — замороженный "
                    "бонус аннулируется, а уже начисленные по Договору баллы списываются.",
                    "5.5. Если бонус выдан Покупателю иначе (подарком, скидкой или иным способом — отметка «Бонус получен»), "
                    "замороженный бонус в баллы не переходит.",
                    "5.6. Продавец вправе менять правила программы лояльности на будущее, сообщив об этом в Telegram-боте; "
                    "уже начисленный по Договору бонус при этом не уменьшается."]],
                ["6. Отказ от одностороннего расторжения", [
                    "6.1. Покупатель подтверждает и соглашается, что при соблюдении Продавцом всех условий Договора и Соглашения "
                    "Покупатель не вправе в одностороннем порядке отменить или расторгнуть Договор и Соглашение и требовать возврата "
                    "уплаченных денег.",
                    "6.2. Смена решения, желание купить другой товар, изменение финансового положения, отказ системы рассрочки в новых "
                    "покупках или иные личные обстоятельства Покупателя не являются основанием для отмены Договора.",
                    "6.3. Ограничение пункта 6.1 не применяется в случаях, прямо предусмотренных законодательством Республики Узбекистан, "
                    "которые нельзя изменить соглашением сторон (например, существенный недостаток товара, возникший не по вине Покупателя)."]],
                ["7. Обязанности Сторон", [
                    "7.1. Покупатель обязуется: вовремя вносить платежи системе рассрочки; сообщать Продавцу о смене номера телефона; "
                    "не передавать третьим лицам доступ к личному кабинету, QR-коды и коды обмена; бережно обращаться с товаром.",
                    "7.2. Продавец обязуется: проводить обмены и начислять бонусы по условиям Соглашения; показывать Покупателю в "
                    "личном кабинете актуальные данные по Договору (обмены, бонус, сроки); хранить данные Покупателя конфиденциально.",
                    "7.3. Действия с QR-кодом или личным кабинетом Покупателя, совершённые с его телефона или Telegram-аккаунта, "
                    "считаются действиями самого Покупателя."]],
                ["8. Обстоятельства непреодолимой силы (форс-мажор)", [
                    "8.1. Стороны освобождаются от ответственности за полное или частичное неисполнение обязательств по Соглашению, "
                    "если оно вызвано обстоятельствами непреодолимой силы, которые возникли после заключения Соглашения и которые "
                    "Сторона не могла предвидеть и предотвратить разумными мерами.",
                    "8.2. К таким обстоятельствам относятся, в том числе: землетрясение, наводнение, сель, пожар, ураган и иные "
                    "стихийные бедствия; эпидемии, пандемии, карантин; война, военные действия, мобилизация, теракты, массовые "
                    "беспорядки; забастовки; решения и действия государственных органов, в том числе запреты, ограничения торговли, "
                    "закрытие магазинов, таможенные ограничения на ввоз товара; изменение законодательства; длительные отключения "
                    "электроэнергии; сбои и блокировки связи, интернета, Telegram, банков, платёжных систем и системы рассрочки; "
                    "кибератаки и иные события, не зависящие от воли Сторон.",
                    "8.3. Сторона, для которой наступил форс-мажор, сообщает другой Стороне о его начале и окончании в течение 5 (пяти) "
                    "рабочих дней — через Telegram-бот, по телефону или в магазине. Продавец вправе сообщить об этом публично "
                    "(в канале или боте) для всех покупателей сразу.",
                    "8.4. На время действия форс-мажора сроки исполнения обязательств переносятся. Сроки обмена и разморозки бонуса, "
                    "которые пришлись на время, когда магазин был закрыт по причине форс-мажора, продлеваются на срок его действия.",
                    "8.5. Если форс-мажор длится более 3 (трёх) месяцев, Стороны договариваются о дальнейшем исполнении Соглашения; "
                    "при недостижении договорённости неиспользованные обмены и бонусы сохраняются за Покупателем до возобновления работы Продавца.",
                    "8.6. Форс-мажор не освобождает Покупателя от платежей системе рассрочки: этот вопрос регулируется договором "
                    "между Покупателем и системой рассрочки."]],
                ["9. Персональные данные", [
                    "9.1. Покупатель даёт согласие Продавцу на обработку своих персональных данных: имени, фамилии, номера телефона, "
                    "даты рождения, Telegram-аккаунта, данных о покупках, договорах, обменах и бонусах — для исполнения Договора и "
                    "Соглашения, ведения учёта, начисления бонусов и отправки уведомлений в Telegram-боте.",
                    "9.2. Продавец не передаёт эти данные третьим лицам, кроме системы рассрочки и случаев, предусмотренных законодательством."]],
                ["10. Разрешение споров", [
                    "10.1. Споры Стороны решают путём переговоров. Претензия направляется письменно или через Telegram-бот и "
                    "рассматривается в течение 10 (десяти) рабочих дней.",
                    "10.2. Если спор не решён переговорами, он рассматривается в суде по месту нахождения Продавца в соответствии "
                    "с законодательством Республики Узбекистан."]],
                ["11. Электронное согласие и заключительные положения", [
                    "11.1. Соглашение заключается в электронной форме: Покупатель отмечает пункты подтверждения и нажимает кнопку "
                    "«Согласен» в личном кабинете. Это действие равнозначно собственноручной подписи Покупателя.",
                    "11.2. Вместе с согласием сохраняются: дата и время, Telegram-аккаунт и номер телефона Покупателя, номер Договора "
                    "и полный текст Соглашения. Эти данные хранятся у Продавца и являются подтверждением заключения Соглашения.",
                    "11.3. Соглашение вступает в силу с момента согласия Покупателя и действует до полного исполнения Сторонами своих "
                    "обязательств. Текст Соглашения всегда доступен Покупателю в личном кабинете.",
                    "11.4. Соглашение составлено на узбекском и русском языках; оба текста имеют одинаковую силу."]],
            ],
            "checks": [f"Я сам(а) оформил(а) и подписал(а) договор рассрочки № {ct} в системе «{x['system']}»",
                       "Я согласен(на), что при соблюдении магазином всех правил не могу отменить договор",
                       "Я ознакомился(ась) с дополнительным соглашением и согласен(на) со всеми его условиями"],
            "btn": "✅ Согласен", "done": "✅ Вы согласились с соглашением", "need": "Отметьте все три пункта"}
    ex_n = (f"Shartnoma bo'yicha {exch} (soni) marta tovarni almashtirish huquqi berilgan." if exch else
            "Shartnoma bo'yicha tovarni almashtirish nazarda tutilmagan, agar Sotuvchi Xaridorning shaxsiy kabinetiga almashtirishni alohida qo'shmasa.")
    bonus = (f"Shartnoma bo'yicha {_m(x['bonus'])} so'm miqdorida muzlatilgan bonus hisoblangan"
             + (f", muzdan chiqish sanasi — {x['bonus_until']}." if x["bonus_until"] else ".")) if x["bonus"] else \
        "Shartnoma bo'yicha muzlatilgan bonus hisoblanmagan (keyinroq hisoblansa — ushbu bo'lim shartlari unga ham tatbiq etiladi)."
    return {
        "title": f"Rozilik — № {ct} bo'lib to'lash shartnomasi bo'yicha",
        "head": [f"Xarid sanasi: {x['date']}", f"Sotuvchi: {x['seller']}", f"Xaridor: {x['name']}",
                 f"Bo'lib to'lash tizimi: {x['system']}", f"Bo'lib to'lash summasi: {_m(x['amount'])} so'm"],
        "sections": [
            ["1. Tomonlar va kelishuv predmeti", [
                f"1.1. Ushbu rozilik (keyingi o'rinlarda — «Kelishuv») {x['seller']} (keyingi o'rinlarda — «Sotuvchi») "
                f"va {x['name']} (keyingi o'rinlarda — «Xaridor») o'rtasida tuzildi, birgalikda — «Tomonlar».",
                f"1.2. Kelishuv Xaridor tomonidan «{x['system']}» bo'lib to'lash tizimi orqali rasmiylashtirilgan {x['date']} sanadagi "
                f"№ {ct} bo'lib to'lash shartnomasining (keyingi o'rinlarda — «Shartnoma») ajralmas qismi hisoblanadi va xarid, "
                "tovarni almashtirish, bonuslar hisoblash hamda Shartnoma bilan bog'liq boshqa munosabatlar shartlarini belgilaydi.",
                "1.3. Kelishuvda nazarda tutilmagan barcha masalalarda Tomonlar Shartnoma, bo'lib to'lash tizimi qoidalari va "
                "O'zbekiston Respublikasi qonunchiligiga amal qiladilar."]],
            ["2. Bo'lib to'lash shartnomasini rasmiylashtirish", [
                f"2.1. Xaridor № {ct} Shartnomani «{x['system']}» tizimida shaxsan, ixtiyoriy va majburlovsiz rasmiylashtirganini va "
                "imzolaganini, ushbu tizimda shaxsan tekshiruvdan (identifikatsiyadan) o'tganini va uning shartlari bilan tanishganini tasdiqlaydi.",
                "2.2. Xaridor Shartnoma bo'yicha summa, muddat, to'lovlar jadvali va ustama (agar bo'lsa) unga ma'lum va tushunarli ekanini tasdiqlaydi.",
                "2.3. Bo'lib to'lashni bo'lib to'lash tizimi taqdim etadi. Sotuvchi tovar uchun to'lovni bo'lib to'lash tizimidan oldi; "
                "Xaridorning oylik to'lovlar bo'yicha majburiyatlari bo'lib to'lash tizimi oldida bo'lib, tovarni almashtirish, "
                "bonuslar hisoblanishi yoki Kelishuvning boshqa shartlariga bog'liq emas.",
                "2.4. To'lovlarni kechiktirish, penya, jarimalar va to'lamaslikning boshqa oqibatlari Xaridor va bo'lib to'lash tizimi "
                "o'rtasidagi shartnoma bilan belgilanadi. Sotuvchi ular uchun javobgar emas va ularni bekor qilishga haqli emas."]],
            ["3. Tovar va uni qabul qilish", [
                "3.1. Xaridor xarid paytida tovarni shaxsan ko'zdan kechirdi, uning tashqi ko'rinishi, o'lchami, to'liqligi, og'irligi va "
                "probasini (zargarlik buyumlari uchun) tekshirdi va tovarga e'tirozi yo'q.",
                "3.2. Xaridor tovarni, chekni (Telegram-botdagi elektron chek) va tovar haqidagi barcha kerakli ma'lumotlarni oldi.",
                "3.3. Tovar topshirilgan paytdan boshlab uning tasodifan nobud bo'lishi, yo'qolishi yoki shikastlanishi xavfi Xaridorga o'tadi."]],
            ["4. Tovarni almashtirish", [
                "4.1. " + ex_n,
                f"4.2. Almashtirishlar xarid kunidan boshlab {x['valid_days']} kun amal qiladi"
                + (f" — {x['exch_till']} sanasigacha (shu kun ham kiradi)" if x["exch_till"] else "")
                + ". Ishlatilmagan almashtirishlar ushbu muddat tugagach yonib ketadi va qoplanmaydi.",
                f"4.3. Almashtirish faqat almashtirish kunlarida o'tkaziladi: {days}. Almashtirish kunlarini Sotuvchi belgilaydi va "
                "shaxsiy kabinet yoki Telegram-bot orqali xabar berib, ularni o'zgartirishi mumkin.",
                "4.4. Almashtirish uchun Xaridor almashtirish kunida shaxsiy kabinetda (XUPING Hamyon) «Bo'lib to'lash» → shartnoma → "
                "«🔁 Almashtirish» bo'limini ochadi, almashtirishdan foydalanishni tasdiqlaydi va sotuvchiga QR-kodni (yoki 6 xonali kodni) ko'rsatadi.",
                "4.5. QR-kod faqat olingan kunida amal qiladi. Almashtirish QR-kod olingan paytda ishlatilgan hisoblanadi, "
                "hatto Xaridor shu kuni do'konga kelmagan bo'lsa ham.",
                "4.6. Taqilganlik izlari, shikast, deformatsiya va o'lcham o'zgarishi bo'lmagan, to'liq komplektdagi, yorliqlari va "
                "qadog'i saqlangan tovar qabul qilinadi.",
                "4.7. Tovar Sotuvchining teng yoki undan qimmatroq boshqa tovariga almashtiriladi; yangi tovar qimmatroq bo'lsa, Xaridor "
                "farqni to'laydi. Almashtirish qaytarish emas: tovar uchun pul berilmaydi, Shartnoma summasi o'zgarmaydi.",
                "4.8. 4.2–4.6-bandlar shartlari buzilgan bo'lsa, Sotuvchi almashtirishni rad etishga haqli."]],
            ["5. Bonuslar", [
                "5.1. " + bonus,
                f"5.2. Muzlatilgan bonusni muzdan chiqish muddatigacha — xarid sanasidan {x['freeze_days']} kun (taxminan {x['freeze_months']} oy) — "
                "ishlatib bo'lmaydi. Muddat kelganda bonus avtomatik ravishda Sotuvchining sodiqlik dasturidagi Xaridor ballariga aylanadi.",
                "5.3. Ballardan faqat Sotuvchidagi keyingi xaridlarning bir qismini sodiqlik dasturi qoidalari bo'yicha to'lash uchun "
                "foydalanish mumkin. Ballar va bonuslar pulga almashtirilmaydi, boshqa shaxslarga berilmaydi va meros qilib qoldirilmaydi.",
                "5.4. Agar Shartnoma bekor qilinsa, tovar qaytarilsa yoki bo'lib to'lash tizimi xaridni bekor qilsa — muzlatilgan bonus "
                "bekor qilinadi, Shartnoma bo'yicha allaqachon hisoblangan ballar esa hisobdan chiqariladi.",
                "5.5. Agar bonus Xaridorga boshqacha usulda berilgan bo'lsa (sovg'a, chegirma yoki boshqa usul — «Bonus olindi» belgisi), "
                "muzlatilgan bonus ballarga o'tmaydi.",
                "5.6. Sotuvchi Telegram-botda xabar berib, sodiqlik dasturi qoidalarini kelajak uchun o'zgartirishga haqli; "
                "Shartnoma bo'yicha allaqachon hisoblangan bonus bunda kamaymaydi."]],
            ["6. Bir tomonlama bekor qilishdan voz kechish", [
                "6.1. Xaridor Sotuvchi Shartnoma va Kelishuvning barcha shartlariga rioya qilgan taqdirda, Shartnoma va Kelishuvni bir "
                "tomonlama bekor qilishga va to'langan pulni qaytarishni talab qilishga haqli emasligini tasdiqlaydi va bunga rozi bo'ladi.",
                "6.2. Fikrni o'zgartirish, boshqa tovar sotib olish istagi, moliyaviy ahvolning o'zgarishi, bo'lib to'lash tizimining "
                "yangi xaridlarni rad etishi yoki Xaridorning boshqa shaxsiy holatlari Shartnomani bekor qilish uchun asos bo'lmaydi.",
                "6.3. 6.1-band cheklovi tomonlar kelishuvi bilan o'zgartirib bo'lmaydigan, O'zbekiston Respublikasi qonunchiligida "
                "to'g'ridan-to'g'ri nazarda tutilgan hollarda qo'llanilmaydi (masalan, Xaridor aybi bilan bo'lmagan tovardagi jiddiy nuqson)."]],
            ["7. Tomonlarning majburiyatlari", [
                "7.1. Xaridor: bo'lib to'lash tizimiga to'lovlarni o'z vaqtida to'lash; telefon raqami o'zgarsa Sotuvchiga xabar berish; "
                "shaxsiy kabinetga kirish huquqini, QR-kodlar va almashtirish kodlarini uchinchi shaxslarga bermaslik; tovarga ehtiyotkorlik "
                "bilan munosabatda bo'lish majburiyatini oladi.",
                "7.2. Sotuvchi: almashtirishlarni o'tkazish va bonuslarni Kelishuv shartlari bo'yicha hisoblash; Xaridorga shaxsiy "
                "kabinetda Shartnoma bo'yicha dolzarb ma'lumotlarni (almashtirishlar, bonus, muddatlar) ko'rsatish; Xaridor ma'lumotlarini "
                "maxfiy saqlash majburiyatini oladi.",
                "7.3. Xaridorning telefoni yoki Telegram akkauntidan QR-kod yoki shaxsiy kabinet bilan qilingan harakatlar Xaridorning "
                "o'zi qilgan harakatlari hisoblanadi."]],
            ["8. Yengib bo'lmaydigan kuch holatlari (fors-major)", [
                "8.1. Agar Kelishuv bo'yicha majburiyatlarning to'liq yoki qisman bajarilmasligi Kelishuv tuzilganidan keyin yuzaga kelgan, "
                "Tomon oldindan ko'ra olmagan va oqilona choralar bilan oldini ololmagan yengib bo'lmaydigan kuch holatlari sababli "
                "bo'lsa, Tomonlar javobgarlikdan ozod qilinadi.",
                "8.2. Bunday holatlarga, jumladan: zilzila, suv toshqini, sel, yong'in, bo'ron va boshqa tabiiy ofatlar; epidemiyalar, "
                "pandemiyalar, karantin; urush, harbiy harakatlar, safarbarlik, terrorchilik harakatlari, ommaviy tartibsizliklar; "
                "ish tashlashlar; davlat organlarining qarorlari va harakatlari, shu jumladan taqiqlar, savdo cheklovlari, do'konlarning "
                "yopilishi, tovarni olib kirishga bojxona cheklovlari; qonunchilikning o'zgarishi; elektr energiyasining uzoq muddatli "
                "o'chirilishi; aloqa, internet, Telegram, banklar, to'lov tizimlari va bo'lib to'lash tizimining uzilishi va bloklanishi; "
                "kiberhujumlar va Tomonlar irodasiga bog'liq bo'lmagan boshqa hodisalar kiradi.",
                "8.3. Fors-major yuz bergan Tomon boshqa Tomonga uning boshlanishi va tugashi haqida 5 (besh) ish kuni ichida — Telegram-bot, "
                "telefon yoki do'kon orqali xabar beradi. Sotuvchi bu haqda barcha xaridorlarga bir vaqtda ommaviy (kanal yoki botda) "
                "xabar berishga haqli.",
                "8.4. Fors-major davrida majburiyatlarni bajarish muddatlari ko'chiriladi. Do'kon fors-major sababli yopiq bo'lgan vaqtga "
                "to'g'ri kelgan almashtirish va bonusni muzdan chiqarish muddatlari uning davom etgan muddatiga uzaytiriladi.",
                "8.5. Agar fors-major 3 (uch) oydan ortiq davom etsa, Tomonlar Kelishuvni keyingi bajarish haqida kelishib oladilar; "
                "kelishuvga erishilmasa, ishlatilmagan almashtirishlar va bonuslar Sotuvchi ishini qayta boshlaguncha Xaridorda saqlanadi.",
                "8.6. Fors-major Xaridorni bo'lib to'lash tizimiga to'lovlardan ozod qilmaydi: bu masala Xaridor va bo'lib to'lash tizimi "
                "o'rtasidagi shartnoma bilan tartibga solinadi."]],
            ["9. Shaxsiy ma'lumotlar", [
                "9.1. Xaridor Sotuvchiga o'zining shaxsiy ma'lumotlarini: ismi, familiyasi, telefon raqami, tug'ilgan sanasi, Telegram "
                "akkaunti, xaridlar, shartnomalar, almashtirishlar va bonuslar haqidagi ma'lumotlarni — Shartnoma va Kelishuvni bajarish, "
                "hisob yuritish, bonuslar hisoblash va Telegram-botda xabarnomalar yuborish uchun qayta ishlashga rozilik beradi.",
                "9.2. Sotuvchi ushbu ma'lumotlarni bo'lib to'lash tizimi va qonunchilikda nazarda tutilgan hollardan tashqari uchinchi "
                "shaxslarga bermaydi."]],
            ["10. Nizolarni hal qilish", [
                "10.1. Tomonlar nizolarni muzokaralar yo'li bilan hal qiladilar. Da'vo yozma ravishda yoki Telegram-bot orqali yuboriladi "
                "va 10 (o'n) ish kuni ichida ko'rib chiqiladi.",
                "10.2. Agar nizo muzokaralar bilan hal etilmasa, u O'zbekiston Respublikasi qonunchiligiga muvofiq Sotuvchi joylashgan "
                "joydagi sudda ko'rib chiqiladi."]],
            ["11. Elektron rozilik va yakuniy qoidalar", [
                "11.1. Kelishuv elektron shaklda tuziladi: Xaridor tasdiqlash bandlarini belgilaydi va shaxsiy kabinetda «Roziman» "
                "tugmasini bosadi. Bu harakat Xaridorning o'z qo'li bilan qo'ygan imzosiga teng.",
                "11.2. Rozilik bilan birga quyidagilar saqlanadi: sana va vaqt, Xaridorning Telegram akkaunti va telefon raqami, "
                "Shartnoma raqami va Kelishuvning to'liq matni. Bu ma'lumotlar Sotuvchida saqlanadi va Kelishuv tuzilganining tasdig'i hisoblanadi.",
                "11.3. Kelishuv Xaridor rozilik bergan paytdan kuchga kiradi va Tomonlar o'z majburiyatlarini to'liq bajarguncha amal qiladi. "
                "Kelishuv matni Xaridorga shaxsiy kabinetda doim ochiq.",
                "11.4. Kelishuv o'zbek va rus tillarida tuzilgan; ikkala matn bir xil kuchga ega."]],
        ],
        "checks": [f"№ {ct} bo'lib to'lash shartnomasini «{x['system']}» tizimida o'zim rasmiylashtirdim va imzoladim",
                   "Do'kon barcha qoidalarga rioya qilsa, shartnomani bekor qila olmasligimga roziman",
                   "Ushbu rozilik matni bilan tanishdim va uning barcha shartlariga roziman"],
        "btn": "✅ Roziman", "done": "✅ Siz rozilik bergansiz", "need": "Uchala bandni belgilang"}


def plain(t: dict) -> str:
    """Текст целиком (для хранения вместе с согласием)."""
    out = [t["title"], ""] + t["head"] + [""]
    for h, ps in t["sections"]:
        out += [h] + ps + [""]
    out += ["☑ " + x for x in t["checks"]]
    return "\n".join(out)


def accepted(c, sale_ids) -> dict:
    """{sale_id: строка shop_agreements} — у каких договоров есть согласие."""
    ids = [int(i) for i in sale_ids if i]
    if not ids:
        return {}
    return {r["sale_id"]: dict(r) for r in c.execute(
        "SELECT id, sale_id, accepted_at, lang, bot_uid, phone, version FROM shop_agreements WHERE sale_id IN (%s)" % ",".join(map(str, ids)))}


def get(cid: int, sale_id: int, lang: str = "uz") -> dict | None:
    """Соглашение для показа: текст на языке клиента (или сохранённый, если уже согласился) и отметка о согласии."""
    with core.db() as c:
        x = _ctx(c, cid, sale_id)
        if not x:
            return None
        a = c.execute("SELECT * FROM shop_agreements WHERE sale_id=?", (int(sale_id),)).fetchone()
    t = text(x, lang)
    t["accepted_at"] = _d(a["accepted_at"]) + " " + a["accepted_at"][11:16] if a else ""
    t["saved"] = a["text"] if a else ""
    return t


def accept(cid: int, sale_id: int, lang: str, bot_uid: int = None) -> tuple:
    """Клиент нажал «Согласен» (все три пункта отмечены) → сохранить согласие с полным текстом."""
    with core.db() as c:
        x = _ctx(c, cid, sale_id)
        if not x:
            return False, "not_found"
        if c.execute("SELECT 1 FROM shop_agreements WHERE sale_id=?", (int(sale_id),)).fetchone():
            return True, "already"
        lang = "uz" if lang == "uz" else "ru"
        body = plain(text(x, lang))
        now = core.now().strftime(core.FMT)
        c.execute("INSERT INTO shop_agreements(client_id, sale_id, company_id, contract, system, name, phone, amount, lang, bot_uid, "
                  "version, text, hash, accepted_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (x["cid"], x["sale_id"], x["co"], x["contract"], x["system"], x["name"], x["phone"], x["amount"], lang,
                   bot_uid, VERSION, body, hashlib.sha256(body.encode()).hexdigest(), now))
    return True, "ok"


def saved(sale_id: int) -> dict | None:
    """Для R-Kassa: сохранённое согласие (текст, когда, Telegram, номер)."""
    with core.db() as c:
        a = c.execute("SELECT * FROM shop_agreements WHERE sale_id=?", (int(sale_id),)).fetchone()
    if not a:
        return None
    return {"text": a["text"], "at": _d(a["accepted_at"]) + " " + (a["accepted_at"] or "")[11:16], "lang": a["lang"],
            "bot_uid": a["bot_uid"], "phone": a["phone"] or "", "contract": a["contract"] or "", "system": a["system"] or "",
            "hash": (a["hash"] or "")[:16]}


