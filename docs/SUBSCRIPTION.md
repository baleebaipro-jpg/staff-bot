# Подписка Silver / Gold внутри XUPING Bonus — задание для новой сессии

Прочитай целиком, потом задай владельцу вопросы из раздела «Уточнить у владельца» (одним сообщением)
и только после ответов пиши код. Репозиторий тот же: `baleebaipro-jpg/staff-bot` (Railway деплоит из `main`).

## Владелец и правила работы

- Владелец — руководитель XUPING / RADI (ювелирные украшения, Узбекистан, Asia/Tashkent). Пишет по-русски,
  часто скриншотами. Отвечать просто, без техники; в конце — что нажать / проверить.
- Разрешено сразу делать PR и мержить (squash). Встроенный GitHub MCP отключён — PR через `gh api` (REST):
  `gh api repos/baleebaipro-jpg/staff-bot/pulls -f title=… -f head=<ветка> -f base=main -f body=…`,
  затем `gh api -X PUT repos/baleebaipro-jpg/staff-bot/pulls/<N>/merge -f merge_method=squash`.
  После мержа: `git fetch origin main && git reset --hard origin/main` и force-push своей рабочей ветки.
- Мерж = перезапуск бота ~1 мин. Не мержить без нужды, когда сотрудники отмечают приход (утро) или идут продажи.
- Секреты (токены ботов, платёжные токены, BILLZ) — только в Railway → Variables. Никогда в код и не просить в чат.
- Личные данные клиентов в репозиторий не коммитить.
- Проверять перед мержем: `python -m py_compile`, тест-харнесс с временной базой (`DATA_DIR=<scratchpad>`),
  кабинет — Playwright (Chromium установлен, `require('playwright')`), скриншоты показывать владельцу.

## Что есть сейчас (опираться на это)

**Бот клиентов** (XUPING Bonus, `CLIENT_BOT_TOKEN`) — `bot.py`:
- `build_client_app()` — обработчики клиентского бота; `client_menu`, `client_text`, `client_keyboard` (кнопки меню).
- Закрытый вход: `client_invite_gate` (group −3) — новые только если номер есть в BILLZ (`CLIENT_ACCESS="billz"`,
  `core.client_allowed`, `core.in_billz`) или по секретной ссылке `/invite`.
- Тексты uz / ru / en — `i18n.py` (`i18n.t(lang, key)`, `i18n.all_variants(key)` для кнопок).

**Статусы (тарифы)** — `config.CLIENT_TIERS` (bronza / silver / gold), `core.tier_of(cl)`, `core.tier_title`,
`core.set_client_tier(uid, tier)` (сразу шлёт клиенту «статус изменён»), `core.set_store_tier` (по BILLZ id),
таблица `store_tiers`. Сейчас статус меняет руководитель вручную (кабинет → Клиенты → карточка).

**Кнопка «🥈 Стать Silver» уже есть, но выключена:**
- `config.SILVER_UPGRADE_URL` (сейчас `https://t.me/xupinguzbekistan_bot` — внешний бот подписки JoinPoint),
  `config.SILVER_UPGRADE_SOON = True` → кнопка видна, но показывает «Tez orada ⏳».
- Бот: `_silver_offer_for`, `silver_offer` (`bot.py`), тексты `silver_offer` / `silver_soon` / `silver_btn` в `i18n.py`.
- Мини-приложение: блок `#cl-silver` в `webapp.py` (поле `client.upgrade` / `upgrade_soon` в `/api/me`).
- Подписку делать ВМЕСТО внешней ссылки: эти кнопки должны вести в оплату внутри XUPING Bonus.

**Закрытый канал** — `config.CLIENT_CHANNEL_ID`; `channel_link` (личная одноразовая ссылка-заявка на 24 ч),
`channel_join_request` (одобряет только владельца ссылки, отзывает ссылку), `core.channel_link_*`,
кнопка «Открыть канал» (`core.channel_open_url`). Тот же механизм подходит для каналов / групп Silver и Gold.

**«👤 Мой менеджер»** — `managers.py`: доступ только Silver / Gold (`MANAGER_TIERS`), менеджер назначается
в карточке клиента.

**Кабинет** (`webapp.py`, одна страница `PAGE`, Flask): клиенту — `/api/me` (`res["client"]`), руководителю —
разделы Клиенты, Постинг и т.д. Очередь сообщений — таблица `outbox` + `bot.outbox_loop`.

**BILLZ** (`erp.py`): клиент по телефону, баланс бонусов (`set_balance`), покупки. Бонусы/статус в BILLZ.

**Резерв** — `/backup` в боте сотрудников (zip базы руководителю).

## Что сделать (черновик — уточнить у владельца)

1. Тарифы Silver и Gold: цена, срок; экран выбора в боте и в мини-приложении (вместо «Tez orada»).
2. Оплата внутри Telegram (Click / Payme / Uzum через Telegram Payments: `send_invoice` → `pre_checkout_query`
   → `successful_payment`) или по ссылке оплаты — как решит владелец.
3. После оплаты: `set_client_tier(uid, "silver"|"gold")`, срок подписки (новая таблица подписок: uid, tier,
   from, until, сумма, способ оплаты, id платежа), личная ссылка в канал/группу тарифа, доступ к «Мой менеджер».
4. Напоминание за N дней до конца; продление; по окончании — назад в Bronza и удаление из канала/группы тарифа.
5. Руководителю: уведомление о каждой оплате; список подписок в кабинете; (позже) панель как в JoinPoint —
   новые клиенты, продажи подписок, средний чек, выручка, график по дням, последние подписчики, Excel.
6. Переход с JoinPoint (`@xupinguzbekistan_bot`): перенести действующих подписчиков или работать параллельно.

## Уточнить у владельца (до кода)

1. Цены Silver и Gold и срок (месяц / 3 мес / год)? Есть ли пробный период / скидка за длинный срок?
2. Что даёт Silver и что Gold: какие каналы / группы (ID), цены, менеджер, бонусы?
3. Способ оплаты: Click / Payme / Uzum? Платёжный токен подключается в @BotFather → бот XUPING Bonus → Payments
   и кладётся в Railway Variables (не в чат).
4. Что делать при окончании: сразу Bronza и удалить из канала, или несколько дней отсрочки?
5. JoinPoint (`@xupinguzbekistan_bot`): переносим подписчиков (есть ли выгрузка Excel) или работают оба?
6. Нужна ли сразу панель статистики (как в JoinPoint), или сначала только подписка?
