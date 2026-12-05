# ERP RADI / XUPING — свой учёт продаж, баллов и бонусов

Документ для сессии «ERP». Сначала прочитай `CLAUDE.md` (правила работы с владельцем, мерж, секреты), потом этот файл.
Тема сессии — только ERP; задачи по RADI TEAM / XUPING Bonus / Контролю переписок — передавай текстом в их сессии.

## Что это

Собственный учёт продаж внутри кабинета (вместо / рядом с BILLZ, этап 1): кассир вводит продажу, клиенту начисляются
баллы лояльности (1 балл = 1 сум), бонусы за рассрочку замораживаются на 6 месяцев. Код — **`shop.py`** (≈830 строк),
API и экран — `webapp.py` (`/api/shop/*`, экран `#view-shop`, `loadShop()` / `renderShop()`), вход для сотрудника —
кнопка «🧾 Продажи» в боте RADI TEAM (`bot.open_shop`, ссылка `WEBAPP_URL?open=shop`).

**Статус:** работает в тестовом режиме — `settings()["client_live"] = False`: клиентам ничего не уходит, баллы ERP не
показываются в XUPING Bonus. Основной учёт клиентов сейчас — BILLZ (`erp.py`).

## Роли и права (`shop.py`)

- `ROLES`: owner (Владелец — все руководители из `config.ADMINS`), senior (Старший), cashier (Кассир), seller (Продавец).
- `PERMS`: sell (вводить продажи), return (возвраты), unfreeze (размораживать бонусы), settings (настройки ERP), delete.
- Права роли по умолчанию — `ROLE_PERMS`; дополнительные — поштучно в `shop_staff.perms`.
- `set_staff(owner, uid, role, point_id, kpi_pct, senior_id, senior_pct, perms)` — доступ сотруднику: точка продаж,
  % KPI, старший и % старшего с продаж команды (защита от «петли»). Сотруднику уходит сообщение и кнопка «🧾 Продажи».
  `role="none"` — закрыть доступ. Проверки: `can(uid, perm)`, `has_access(uid)`, `team_of(uid)`, `visible_sellers(uid)`.
- Это **отдельно** от «Должностей» RADI TEAM (`core.set_role`) — их можно связать позже.

## Справочники

- Точки продаж — `shop_points` (`points`, `save_point`), типы оплаты — `shop_pay_types` (`pay_types`, `save_pay_type`;
  `kind`: normal / debt / nasiya). По умолчанию: Наличные, Uzcard, Humo, Click, Payme, Перевод, Uzum Nasiya, В долг.
- Импорт магазинов и типов оплаты из BILLZ — `import_from_billz()`.
  ⚠️ Путь типов оплаты там `/v1/company/payment_type`, а в документации BILLZ — `/v1/company-payment-type` — проверить.
- Настройки лояльности — `DEFAULT_SETTINGS`, `settings()`, `save_settings()`: `loyalty_pct` (2%), `loyalty_expire_days`
  (сгорание баллов без покупок, 0 — не сгорают), `spend_limit_pct` (сколько % покупки можно оплатить баллами), `client_live`.

## Продажа (`create_sale`)

- Кассир: клиент по телефону (`find_client`, `search_clients`; клиент ERP — `shop_clients`, связь с ботом — `bot_uid`),
  продавец, сумма, оплаты (можно несколькими типами — `shop_sale_pay`), оплата баллами, скидка, обмен, долг.
- Баллы: % или сумма (`loyalty_mode` pct / sum) → проводка `shop_loyalty` (`earn`; списание — `spend`).
- Бонус: если оплата `nasiya` (Uzum Nasiya / рассрочка) или отмечено «заморозить» — `shop_bonus` со сроком
  `FREEZE_MONTHS` (6 мес.), иначе сразу в баллы (`bonus`).
- Черновики продаж — `shop_drafts` (`save_draft`, `drafts`, `delete_draft`).
- Уведомление клиенту о продаже — `_notify_sale` (только при `client_live`).
- Списки и отчёты: `sales_list` (свои продажи / команды / все), `billz_sales_list` (копия продаж BILLZ для сравнения),
  `summary` (по типам оплаты, точкам, продавцам, часам).

## Бонусы и баллы

- Баланс клиента — сумма `shop_loyalty` (`loyalty_balance`); замороженные — `frozen_bonuses`, к разморозке — `bonuses_due`.
- `unfreeze(uid, bonus_id)` — владелец размораживает вручную → проводка `release`, клиенту сообщение (при `client_live`).
- `daily()` (раз в день из `outbox_loop`): руководителю — список бонусов, у которых наступил срок; сгорание баллов.
- Для XUPING Bonus: `client_wallet_for_bot(uid)` — баллы и замороженный бонус (только при `client_live`).
- Карточка клиента в кабинете — `client_card` (BILLZ + ERP), заметки — `save_note`.

## API (`webapp.py`)

`/api/shop/state` (всё для экрана: продажи, сводка, справочники, права), `/api/shop/client` (поиск / по телефону),
`/api/shop/sale` (провести), `/api/shop/draft`, `/api/shop/unfreeze`, `/api/shop/settings`
(action: point, pay_type, import_billz, mirror_billz, staff, settings).

## Связь с другим

- Продажи из чата в BILLZ (`savdo.py`) и бонус 29% за Uzum Nasiya — в BILLZ, не в ERP (тема RADI TEAM).
- KPI сотрудников и «Foyda» — `kpi.py` (RADI TEAM); ERP хранит свой `kpi_pct` в `shop_staff` — пока не объединено.
- Клиенты бота — `clients` (XUPING Bonus), клиенты ERP — `shop_clients` (по номеру телефона).

## Перед работой — уточнить у владельца

1. ERP остаётся параллельно с BILLZ или должен заменить BILLZ (что считать главным для бонусов клиента)?
2. Включать ли `client_live` (баллы ERP видны клиентам и приходят уведомления)?
3. Кто кассиры / старшие и какие точки продаж используются сейчас?
4. Что не устраивает в текущей версии / что добавить (возвраты, отчёты, склад, кассовая смена…)?
