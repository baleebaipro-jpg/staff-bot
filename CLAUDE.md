# staff-bot — XUPING / RADI

Один репозиторий, один сервис Railway (деплой из `main`, регион EU West, база SQLite на Volume `/data`).
В одной программе работают: **RADI TEAM** (бот сотрудников), **XUPING Bonus** (бот клиентов), кабинет (мини-приложение),
бот контроля переписок (Telegram Business), интеграция BILLZ.

## Одна сессия — одна тема (обязательно)

Владелец ведёт отдельные сессии: **RADI TEAM** (бот сотрудников и всё для команды), **XUPING Bonus** (бот клиентов,
подписка, канал, клиенты) и **Контроль переписок** (Telegram Business: удалённые / изменённые сообщения рабочих
аккаунтов, группа «Bot control», CRM — `bizwatch.py`, `crm.py`, `msgr.py`, `tgnumbers.py`). Есть и сессия **ERP** (свой учёт продаж,
баллов и бонусов — `shop.py`, `docs/ERP.md`). Это экономит лимиты и не даёт сессиям мешать друг другу (у них общий код и сервер).

1. Тема сессии — из первого сообщения («RADI TEAM: …» / «XUPING Bonus: …» / «Контроль переписок: …» / «ERP: …») или названия
   сессии. Если неясно — один короткий вопрос: «Эта сессия для RADI TEAM, XUPING Bonus или Контроля переписок?»
2. Просьба по **чужой теме** — не выполнять. Ответить коротко: «Это задача для сессии <другая тема>», и дать готовый
   текст для вставки туда — в блоке кода, начиная с «<Тема>: …», со всеми деталями и скриншотами, которые нужны.
3. Общие вещи (`core.py`, `webapp.py`, `config.py`) правь, только если они нужны задаче своей темы. Если изменение
   затрагивает другую тему — предупреди владельца, что сказать другой сессии.
4. Мелкие общие вопросы (как работает Railway, лимиты, резервная копия) — можно отвечать в любой сессии.

## Владелец и правила работы

- Владелец — руководитель XUPING / RADI (ювелирные украшения, Узбекистан, `Asia/Tashkent`). Пишет по-русски, коротко,
  часто скриншотами с телефона. Отвечать по-русски, просто, без технических терминов; в конце — что нажать / проверить.
- Не программист: шаги в Railway / BotFather / GitHub — по кнопкам, по одному.
- Разрешено сразу делать PR и мержить (squash). GitHub MCP отключён — PR через `gh api` (REST):
  `gh api repos/baleebaipro-jpg/staff-bot/pulls -f title=… -f head=<ветка> -f base=main -f body=…` →
  `gh api -X PUT repos/baleebaipro-jpg/staff-bot/pulls/<N>/merge -f merge_method=squash` →
  `git fetch origin main && git reset --hard origin/main` и force-push рабочей ветки.
- **Любой мерж в `main` перезапускает обоих ботов (~1 мин).** Не мержить в часы прихода сотрудников (утро) и когда идут
  продажи из чата без нужды; предупреждать владельца.
- Перед мержем: `python -m py_compile …`; логика — тест с временной базой (`DATA_DIR=<scratchpad> BOT_TOKEN=1:x python …`);
  кабинет — Playwright (Chromium установлен: `require('playwright')`), скриншоты показывать владельцу.
- **Секреты** (токены ботов, BILLZ, платёжные) — только Railway → Variables. Никогда в код и не просить в чат.
- **Личные данные клиентов** (файлы с телефонами) — не коммитить; обрабатывать во временной папке и удалять.
- Не рассылать APK / изменённый Telegram через бота (бот замораживали за это). Рассылки — умеренно.
- Скрытый мониторинг личных аккаунтов сотрудников не делать (только рабочие аккаунты, с ведома).
- Резервная копия базы: `/backup` в боте сотрудников (руководителю в личку).

## Общая структура

| Файл | Что |
|---|---|
| `main.py` | запуск: кабинет (waitress, поток) + боты; бот перезапускается сам, кабинет живёт всегда |
| `bot.py` | оба бота: RADI TEAM (`main()`), XUPING Bonus (`build_client_app()`), `outbox_loop` (очередь сообщений + фоновые проверки в потоке) |
| `core.py` | база (`core.db()`, WAL), сотрудники, смены, штрафы, клиенты, флаги (`flag_json`, `flag_once`), `notify` / `notify_admins` (через `outbox`) |
| `webapp.py` | кабинет: Flask API `/api/...` + одна страница `PAGE` (HTML/CSS/JS в строке) |
| `config.py` | сотрудники (`EMPLOYEES`), руководители (`ADMINS`), группы, тарифы, настройки (без секретов) |
| `i18n.py` | тексты бота клиентов uz / ru / en; `staff_text.py` — тексты сотрудников uz / ru |
| `erp.py` | BILLZ API (`docs.billz.io/openapi.yaml`): клиенты, продажи, бонусы (`set_balance`), отчёты |

---

## XUPING Bonus (бот клиентов)

Токен `CLIENT_BOT_TOKEN`. Код — `bot.py` (`build_client_app`, `client_*`), тексты — `i18n.py` (uz / ru / en),
мини-приложение клиента — `webapp.py` (`/api/me` → `res["client"]`, экран `#view-client`, `renderClient()`, тексты `CL_T` / `ct()`).

- **Закрытый вход:** `client_invite_gate` (group −3). Новый человек — бот просит номер, пускает, только если номер есть
  в BILLZ (`config.CLIENT_ACCESS="billz"`, `core.in_billz`, `core.client_allowed`). Секретная ссылка `/invite` (бот сотрудников)
  тоже пускает (`core.client_invite_code`, `mark_invited`). Мини-приложение без доступа — 403.
- **Регистрация:** язык → номер → поиск в BILLZ (`after_phone`, `erp.find_client`) → имя / дата рождения.
- **Меню** (`client_keyboard`): Кабинет, Бонусы, Канал, Мой менеджер, Silver bo'lish (у Bronza), Долг (если есть), Язык, Выход.
- **Статусы:** `config.CLIENT_TIERS` (bronza / silver / gold); `core.tier_of`, `core.set_client_tier` (уведомляет клиента),
  `core.set_store_tier` (по BILLZ id, таблица `store_tiers`). Сейчас статус ставит руководитель вручную (кабинет → Клиенты).
- **«🥈 Стать Silver»:** `config.SILVER_UPGRADE_URL`, `SILVER_UPGRADE_SOON=True` (кнопка видна, «Tez orada ⏳»);
  `_silver_offer_for`, `silver_offer`; мини-приложение — блок `#cl-silver`. Подписка Silver / Gold — задание `docs/SUBSCRIPTION.md`.
- **Закрытый канал:** `config.CLIENT_CHANNEL_ID`; `channel_link` — личная одноразовая ссылка-заявка (24 ч, только с покупкой),
  `channel_join_request` — одобряет только владельца ссылки; «Открыть канал» — `core.channel_open_url`.
  Кнопка под постом: `t.me/<бот>?start=channel`.
- **«👤 Мой менеджер»:** `managers.py`, только Silver / Gold; менеджер назначается в карточке клиента в кабинете.
- **Бонусы / покупки / долг** из BILLZ: `erp.sync_client`, `erp.debts`; в мини-приложении — плитки «Всего покупок» (`#cl-st-buy`) и «Этот месяц» (`#cl-st-month`; прошлые месяцы выключены `BM_PAST = false`, при включении нажатие —
  выбор месяца `#cl-bm`; `/api/client_purchases` → `erp.client_purchases`, чеки из копии продаж `billz_sales`, возвраты — минусом); «спасибо за покупку» — `erp.start_purchase_watch`.
- **Постинг** (рассылки клиентам и в группы): `posts.py`, кабинет → 📣 Постинг; сегменты по статусу / покупкам.
- **Клиенты в кабинете:** список, карточка (`shop.client_card`), статус, менеджер, заметки, импорт (.xlsx / CSV), выгрузка.
- **Квитанции о доставке:** `receipts.py` (таблица `delivery_receipts`, фото — `DATA_DIR/receipts/<токен>.jpg`, адрес `/receipt/<токен>.jpg`).
  Менеджер: кабинет → «📦 Квитанции о доставке» (руководитель — плитка на «Команде») → клиент (поиск `shop.search_clients`) → фото →
  «Отправить клиенту»: фото уходит клиенту в бот XUPING Bonus (`outbox`, via=client) + видно в мини-приложении (кнопка `#cl-receipts`,
  экран `view-receipts`). Сотрудник может и из XUPING Bonus: кнопка `#cl-rc-staff` (видна только сотрудникам, `client.staff`). Привязка по номеру — клиент не в боте увидит после регистрации. API: `/api/receipts`, `receipt_find`, `receipt_add`, `receipt_delete`.
- **Продажи из чата в BILLZ** (тема группы → подтверждение → чек, бонус 29%): `savdo.py` — относится к продажам, см. раздел RADI TEAM.

## RADI TEAM (бот сотрудников)

Токен `BOT_TOKEN`. Код — `bot.py` (`main()`), логика — `core.py`, тексты сотрудника — `staff_text.py` (uz / ru, `st.s(lang, key)`).
Сотрудник работает в основном в **кабинете** (мини-приложение): клавиатура бота — «🏠 Личный кабинет» и «Язык».
Руководитель — тоже в кабинете (вкладки Главная / Проекты / Команда / Клиенты). Руководители — `config.ADMINS`.

- **Сотрудники:** `config.EMPLOYEES` (id → имя, должность, график `shift`, дни, `hours_before`); `core.employee(uid)`
  (+ переопределения из базы: график `emp_shift` / `emp_week`, должность `emp_role`). Новый сотрудник — строка в `EMPLOYEES`.
- **Должности:** `core.set_role`, `role_choices`, `edit_roles` (список в `flag_json("role_choices")`); кабинет → карточка
  сотрудника → «💼 Должность». Сейчас: Менеджер по продажам, Старший менеджер (пока как менеджер), Упаковщик, Блогер, Фотограф.
- **Графики и окна:** `config.SHIFTS`, `WINDOW_MINUTES`, `GRACE_MINUTES`; `core.window`, `in_window`, `shift_start/end`, `set_week`.
- **Приход / уход:** `core.check_in`, `check_out`, `admin_checkout` (руководитель закрывает смену за сотрудника); кабинет —
  кнопка `#btn-mark`, `/api/checkin`, `/api/checkout`. Уведомления руководителю — `notify_admins`.
- **Видео-подтверждение прихода** (`PROOF_REQUIRED`): кружок в чате (`got_video_note`, `core.take_proof`) или видео в кабинете
  (`openRecorder`, `/api/proof_video`) с кодом; сообщение «📹 … приход отмечен».
- **Геолокация при приходе/уходе** — сама, сотрудник ничего не шлёт: `getGeo()` в кабинете (Telegram LocationManager / браузер),
  `core.save_geo`, `geo_line` (таблица `mark_geo`); точка магазина — руководитель шлёт боту локацию (`shop_location`, `/shop_geo_clear`).
- **Напоминания о смене:** `core.shift_reminders`. Часы и звания (10 000 ч, Солдат → Генерал): `config.GOAL_HOURS`, `RANKS`.
- **Штрафы:** за опоздание — 50 000 за каждый час отдельным штрафом (`_late_fine`, `LATE_FINE_PER_HOUR`); отмена за день —
  `cancel_late_fines`, `NO_LATE_FINE_DAYS`; ручные — `add_penalty`, «Оплачено» — `pay_penalty`; группы штрафов сотрудников —
  `PENALTY_CHATS` (тема «Shtraf/Bonus», `/shtraf`).
- **Задачи:** `core.add_task`, повторяющиеся `add_recurring` / `spawn_recurring`, проверка руководителем `review_task`;
  `TASK_ASSIGNERS` — сотрудники, которые ставят задачи всем. Личные **проекты** руководителя — `projects.py`
  («Мой день», «🔁 Каждый день», утренний список `PROJECTS_DIGEST_TIME`).
- **Касса / KPI / Foyda:** `kpi.py` (виды продаж с %, продажи → «Ожидаемый доход» → «Оплачено» → `core.add_earning`).
- **Упаковка** (`packing.py`, должность «Упаковщик»): выдал по 150 / по 75 (`PACK_RATES`) → «🚚 Доставлено» (руководитель) →
  «📬 Получено» (упаковщик) → упаковано + брак с фото → «Отдал доставщику» (время) → проверка → оплата в KPI.
- **BILLZ ↔ сотрудники:** `sellers.py` (связка продавцов BILLZ с сотрудниками); обратная связь после покупки — `followup.py`
  (тест / включено, задача продавцу на следующий день).
- **Продажи из чата в BILLZ:** `savdo.py` + `bot.py` (`savdo_message`, `savdo_button`, `/savdo`). Тема `SALE_CHAT_ID`/`SALE_THREAD_ID`,
  только магазин `SALE_SHOP`, только `SALE_ONLY_PAY` (Uzum Nasiya), товар `SALE_PRODUCT_BARCODE`, бонус `SALE_BONUS_PCT` (если
  «bonus omagan»), подтверждает только `SALE_CONFIRMERS`; «dumi bor» и другие оплаты — ответ «Hojayin sizsiz Eplomayman!!».
- **Контроль переписок** (Telegram Business, рабочие аккаунты): `bizwatch.py` — удалённые / изменённые сообщения → группа
  «Bot control» (`BIZ_NOTIFY_CHAT`, темы по аккаунтам `BIZ_NOTIFY_ROUTES`). Бот ничего не удаляет и в бизнес-чатах молчит —
  кроме **автоответов** по словам: `autoreply.py` (таблица `crm_autoreplies`, кабинет → CRM → «🤖 Автоответы», `/api/crm/autoreplies`;
  одно правило одному клиенту раз в 6 ч, не вмешивается, если менеджер писал последние 15 мин; «как человек»: пауза 4–12 с, «прочитано», «печатает…» по длине
  текста, ответ в фоне; ответил менеджер за это время — бот молчит; в CRM — «🤖 Автоответ»).
- **CRM в кабинете** (переписки рабочих аккаунтов, ответы, голосовые, кружки, заметки, задачи): `crm.py`, `/api/crm/*`.
  RADI Chat / Messenger (отдельное приложение) — `msgr.py`, `tgnumbers.py`, `docs/RADI_MESSENGER.md`.
- **Фотограф → группы Silver / Bronza** с ценами: `relay.py` (`RELAY_*`).
- **ERP / свой учёт продаж и баллов:** `shop.py`. **Инвестиции** сотрудников: `invest.py` (`INVEST_ENABLED=False`).
- **Приложение RADI Team** (Android `android/`, iOS `ios/`) — вход через бот: `appauth.py`.
- **Приложение RADI ERP** (Android `android-erp/`, только раздел ERP, `?app=erp`) — вход через бот или по логину и паролю
  от владельца; см. `docs/ERP.md`.
