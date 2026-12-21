# RADI Invest — инвестиции сотрудников в товар компании

Документ для сессии «RADI Invest». Сначала прочитай `CLAUDE.md` (правила работы с владельцем, мерж, секреты), потом этот файл.
Тема сессии — только инвестиции; задачи по RADI TEAM / XUPING Bonus / Контролю переписок / ERP — передавай текстом в их сессии.

## Суть (по принципам шариата)

Сотрудник инвестирует капитал в товар компании на 12 месяцев и получает **долю прибыли**, зависящую от того, как прошёл
каждый месяц. **Не** вклад и **не** проценты. В текстах — только «инвестиция», «капитал», «доля прибыли», «ожидаемая прибыль»;
**нельзя**: «вклад», «проценты», «ставка», «годовых», «начисления».

## Кому открыт раздел (список руководителя) и валюты

- **Список «Кому можно инвестировать»** — кабинет → Команда → «💰 Инвестиции · сотрудники и клиенты» → «👥 Кому можно
  инвестировать»: «➕ Сотрудник» / «➕ Клиент» (клиенты XUPING Bonus — поиск по номеру / имени), «✕» — убрать (только если
  нет работающих инвестиций и заявок). Таблица `invest_access` (`status='approved'`, `kind` staff / client, `added_by`);
  `invest.access_add`, `access_remove`, `access_list`, `candidates`, `listed`; API `/api/invest_people` (find / add / remove).
- `invest.open_for(uid, via)`: руководителю — всегда (RADI TEAM); сотруднику — если в списке (или `INVEST_ENABLED`);
  клиенту — если в списке как client, и только в XUPING Bonus (`via="client"`, кнопка `#cl-invest` в кабинете клиента,
  экран тот же `#view-invest`, «назад» — в кабинет клиента). `ON = ENABLED or OWNER_PREVIEW` — работают кнопки в группе,
  оценка месяца и сроки.
- Сообщения инвестору — `invest.tell`: клиенту в XUPING Bonus (outbox via=client), сотруднику — в RADI TEAM.
  Имя в группе — `invest.person` (клиент: «Имя (клиент, номер)»).
- **Валюты** `config.INVEST_CURRENCIES` (по умолчанию UZS — сум, целые; USD — $, с центами, 100 – 100 000 $).
  Колонка `investments.currency`; капитал, доля прибыли и выплата — в валюте инвестиции (`money(n, cur)`, `rnd`).
  Итоги (`mine`, `overview`) — по валютам: `{"UZS": …, "USD": …}` (`by_cur`, `money_multi`; в кабинете `sumM`).
- **Карточки:** сотрудник (Команда → сотрудник) и клиент (Клиенты → карточка) — блок «💰 Инвестиции» (`invPersonCard`):
  «✅ Вкл / ⭕ Выкл» (через `/api/invest_people`; по умолчанию у всех выкл; вкл и выкл — сообщение: клиенту в XUPING Bonus, сотруднику в RADI TEAM), итоги по валютам, заявки с кнопками, ближайшая выплата, «📜 История».
  Данные: `invest.person_info(uid)`; сотрудники — `/api/me` → `invest_people` (`people_map`), клиент — `/api/client_card` → `invest`.
- **Язык клиента:** экран инвестиций у клиента с языком uz — по-узбекски (`IL(ru, uz)`, `invUz()`, «so'm»); остальным — по-русски.
  Сообщения бота клиенту — `invest.tell(c, uid, ru, uz)`, ответы — `invest.T(uid, ru, uz)` (язык из `clients.lang`).

## Статус сейчас

- `config.INVEST_ENABLED = False` — для сотрудников раздел выключен («💰 скоро появится ⏳»), фоновые проверки бота не работают.
- `config.INVEST_OWNER_PREVIEW = True` — **руководителю раздел открыт в кабинете** (предпросмотр): «Инвестиции сотрудников»
  (`#view-invest-admin`, кнопка `#go-inv-admin`) и свой раздел (`#view-invest`). Логика — `invest.open_for(uid)`;
  API `/api/invest*` для не-руководителей закрыт (`webapp.invest_closed`).
- Запуск для команды = `INVEST_ENABLED = True` — только по решению владельца.

## Правила расчёта (`invest.py`)

- **Виды (срок):** `INVEST_TERMS` = 6 / 12 / 24 мес. (`invest.TERMS`, выбор `#inv-terms` в заявке, `request(..., months)`,
  колонка `investments.months`); ориентиры прибыли, суммы и досрочный выход у всех видов одинаковые. `INVEST_TERM_MONTHS` (12) — срок по умолчанию. Сумма `INVEST_MIN`–`INVEST_MAX` (100 000 – 100 000 000 сум), `INVEST_CURRENCY`.
- Каждый месяц (`INVEST_RATE_DAY` = 30-го, в феврале — последний день; напоминание в `INVEST_RATE_TIME`) руководитель
  оценивает месяц: слабый / средний / хороший (`INVEST_LEVELS`: ориентир 18% / 20,5% / 23% за год — **только для расчёта,
  сотрудникам не показывается**). За месяц распределяется 1/12 ориентира.
- Первый и последний месяцы — частично, по дням (`month_weights`).
- Жизнь инвестиции: `pending` → `active` (→ `rating` → `matured`) → `paid`; `withdrawn` (досрочный выход — только капитал),
  `rejected`, `cancelled`.

## Что есть в коде

- `invest.py`: доступ к участию (`access_request`, `access_decide`, `access_pending`, `can_invest`), заявка (`request`, `cancel`,
  `decide`), мои инвестиции (`mine`), оценка месяца (`months_to_rate`, `set_level`, `ratings`), выплата (`mark_paid`),
  досрочный выход (`early_request` / `early_cancel` / `early_reject` / `early_pay`, фото-отчёт `save_report`, `wait_report`),
  сводка руководителю (`overview`), история (`history_public`), фоновые `check_rating_day`, `check_matured`.
- Группа «Invest Hodimlar» `INVEST_CHAT_ID` и темы `INVEST_TOPICS` (access / new / payout / early / rating) — `notify_team`.
- Бот RADI TEAM (`bot.py`): `invest`, `invest_button` (кнопки в группе), `invest_report_photo` (фото-отчёт выплаты),
  `/investchat`; в `outbox_loop` — `check_rating_day`, `check_matured` (только при `ENABLED`).
- Кабинет (`webapp.py`): `/api/invest_request`, `_cancel`, `_decide`, `_early`, `_early_decide`, `_access`, `_access_decide`,
  `_rate`, `_paid`; экраны `#view-invest`, `#view-invest-admin`; `/api/me` → `invest`, `invest_cfg`, `invest_admin`.

## Идеи / что можно сделать (уточнить у владельца)

1. **Настройки в кабинете** вместо `config.py`: срок, мин / макс сумма, уровни месяца (ориентиры), день оценки, группа и темы.
2. Проверить весь путь в предпросмотре: участие → заявка → подтверждение → оценка месяцев → выплата / досрочный выход.
3. Запуск для команды (`INVEST_ENABLED = True`), объявление сотрудникам.
4. Позже — инвестиции для клиентов (была идея в `TODO.md`).

## Перед работой — спросить владельца

1. Что проверить / поменять в предпросмотре (тексты, расчёт, уровни)?
2. Нужна ли страница настроек в кабинете (что именно менять без программиста)?
3. Когда открывать раздел команде, кому первым?
