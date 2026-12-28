# staff-bot — XUPING / RADI

Один репозиторий, один сервис Railway (деплой из `main`, регион EU West, база SQLite на Volume `/data`).
В одной программе работают: **RADI TEAM** (бот сотрудников), **XUPING Bonus** (бот клиентов), кабинет (мини-приложение),
бот контроля переписок (Telegram Business), интеграция BILLZ.

## Одна сессия — одна тема (обязательно)

Владелец ведёт отдельные сессии: **RADI TEAM** (бот сотрудников и всё для команды), **XUPING Bonus** (бот клиентов,
подписка, канал, клиенты) и **Контроль переписок** (Telegram Business: удалённые / изменённые сообщения рабочих
аккаунтов, группа «Bot control», CRM — `bizwatch.py`, `crm.py`, `msgr.py`, `tgnumbers.py`). Есть и сессия **ERP** (свой учёт продаж,
баллов и бонусов — `shop.py`, `docs/ERP.md`) и **RADI Invest** (инвестиции сотрудников — `invest.py`, `docs/INVEST.md`). Это экономит лимиты и не даёт сессиям мешать друг другу (у них общий код и сервер).

1. Тема сессии — из первого сообщения («RADI TEAM: …» / «XUPING Bonus: …» / «Контроль переписок: …» / «ERP: …» / «RADI Invest: …») или названия
   сессии. Если неясно — один короткий вопрос: «Эта сессия для RADI TEAM, XUPING Bonus или Контроля переписок?»
2. Просьба по **чужой теме** — не выполнять. Ответить коротко: «Это задача для сессии <другая тема>», и дать готовый
   текст для вставки туда — в блоке кода, начиная с «<Тема>: …», со всеми деталями и скриншотами, которые нужны.
3. Общие вещи (`core.py`, `webapp.py`, `config.py`) правь, только если они нужны задаче своей темы. Если изменение
   затрагивает другую тему — предупреди владельца, что сказать другой сессии.
4. Мелкие общие вопросы (как работает Railway, лимиты, резервная копия) — можно отвечать в любой сессии.

## Владелец и правила работы

- **Правило «ГАЗ» (всегда, во всех сессиях):** владелец часто пишет мысль в несколько сообщений. Пока нет слова
  **«ГАЗ»** — ничего не делать (не править код, не мержить, не создавать файлы): только коротко подтвердить
  «Понял, жду ГАЗ» и, если нужно, задать уточняющий вопрос. Слово «ГАЗ» = начинать работу по всему, что он написал до этого.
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

- **Без BILLZ** (решение владельца): `config.CLIENT_BILLZ=False` (`core.client_billz()`) — бот клиентов и его кабинет в BILLZ
  не ходят: регистрация, меню, кабинет, долг, «📢 Канал» (покупки — `core.erp_purchases`, RADI ERP), «спасибо за покупку» и
  «оплата долга» из BILLZ не шлются (`erp._notify_*`, `check_cards`). **«Спасибо за покупку» — из RADI ERP всем клиентам XUPING в боте**
  (`shop.create_sale` → `erp_testbot.xp_bot_uid` → `shop._notify_sale`, сразу через outbox; покупка в долг — с блоком долга `debt_block`).
  **Фоновая связь с BILLZ выключена** (`config.BILLZ_SYNC=False`, `erp.sync_on()`; в BILLZ больше не пробивают): проверка продаж
  каждые 30 с (`start_purchase_watch`), копия продаж (`mirror_sales`), ежедневная копия клиентов (`import_due`), авто-история — не идут.
- **Закрытый вход:** `client_invite_gate` (group −3). Новый человек — бот просит номер, пускает, только если номер есть
  в **RADI ERP** (`config.CLIENT_ACCESS="erp"`, `core.erp_client`, `core.client_allowed`; уже пущенные с `billz_id` — входят;
  `"billz"` — старый режим через BILLZ). Секретная ссылка `/invite` (бот сотрудников)
  тоже пускает (`core.client_invite_code`, `mark_invited`). Мини-приложение без доступа — 403.
- **Регистрация — через «👛 Hamyon»** (решение владельца, без шагов в чате): /start нового человека (`client_invite_gate` → `hamyon_start`)
  — приветствие + «👛 Hamyon» (меню и inline). Языка в начале нет (узбекский; «🌐 Til» / кабинет), кнопки «Raqamni yuborish» нет.
  Мини-приложение: `/api/me` → `need_phone` → номер (`requestContact`) → `clientauth.register`: номер есть в RADI ERP — имя, дата
  рождения оттуда, step=done, кабинет; нет — экран «🔒 Hamyon faqat XUPING mijozlari uchun» (`clDenied`) и закрытие. Номер, пришедший
  в чат, — `hamyon_contact` (регистрация, карточка удаляется, меню). Старые шаги имя / дата рождения — только для старых клиентов.
- **Меню** (`client_keyboard`): «👛 Hamyon» (кабинет, web_app), Мой менеджер, Язык, Выход. Синяя кнопка слева — «Hamyon» (Menu Button).
  После меню (`client_menu`) — сообщение «👛 Hamyoningiz…» с inline-кнопкой «👛 Hamyonni ochish» (передаёт initData, номер не нужен).
  Кнопки нижнего меню с мини-приложением (web_app) **не передают initData** — поэтому вход по номеру (`clientauth.py`): кабинет
  показывает «Telefon raqamingizni yuboring» → `WebApp.requestContact` → `/api/cl_login` (подпись ответа как initData, иначе — бот
  только что получил тот же номер: `got_contact` молча запоминает `contact_seen` и удаляет карточку) → токен в `localStorage`
  + `CloudStorage` (`xp_cl`); в запросах вместо initData — `cl:<токен>` (`webapp.telegram_user_id`, `erp_testbot.check_any`).
  На карте баллов кабинета ERP — иконка кошелька (`WALLET`).
  **4 вкладки внизу кабинета** (`erp_testbot.py`, только XUPING / `XP`; `xtab`, `xNav`, `bindNav`): «Asosiy» (`xGreet`: «Salom, Имя! 👋» + кошелёк `WALLET3D`,
  строка «Hamyon» со статусом и кэшбэком; золотая карта баллов `xCard` / `.xgcard`; «🚀 Statusingizni oshiring» `xpUp` — Bronza и Plus → вкладка статуса;
  аналитика покупок `xStats` — `me_data.months` за 6 мес.; долг, канал, квитанции, новости; старая шапка скрыта) · статус (название по статусу клиента; `xTier`: статус, кэшбэк, «Silver bo'lish», менеджер, канал, «Imkoniyatlar»;
  плашка статуса в шапке тоже ведёт сюда; таблица статусов руководителя Bronza · Plus · Silver — `XT3`, вопросы — `XL`, uz / ru) · «Xaridlar» (`xBuy`: статистика, «💳 Bo'lib to'lash» → `inst`, список покупок `buyList`) ·
  «Profil» (`xProf`: номер, день рождения, язык, «💼 Investitsiyalar» — `D.invest`, иначе «🔒 Tez orada ochiladi»). Кабинет RADI — без вкладок.
  Старые кнопки (Кабинет, Бонусы, Канал, Долг, Silver) по-прежнему обрабатываются и обновляют меню.
- **Статусы:** `config.CLIENT_TIERS` — по важности Bronza → 💎 Plus → Silver (`bronza` / `plus` / `silver`; бывшие Gold один раз переведены в Plus — `subs.migrate_gold`; Gold — будущий статус выше Silver, пока нет); `core.tier_of`, `core.set_client_tier` (уведомляет клиента),
  `core.set_store_tier` (по BILLZ id, таблица `store_tiers`). **Статус — только по подписке на каналы** (`subs.py`): ручной смены нет
  (кабинет → Клиенты и карточка — только показ, `/api/set_tier` → 403, `config.TIER_BY_SUBS_ONLY`). Сообщение о смене — всегда в XUPING Bonus (via=client).
- **Подписка через каналы** (`subs.py`): бот подписки (@xupinguzbekistan_bot, другой сервер) выдаёт ссылку в канал и удаляет
  по окончании. XUPING Bonus — админ каналов `config.SUB_CHANNELS` (Silver «XUPING (Silver Tarif)»; Plus «XP ( Gold Plan)» −1003767331358).
  Вход / выход (`subs.on_update`, group −99) → статус Silver → Plus → Bronza везде:
  `core.set_client_tier` + `shop_clients.tier`. До регистрации — `subs_pending`, ставится в `client_menu`. Подгонка тех, кто уже
  в канале, — `subs.sync_loop` (один раз на канал, только повышение). Админы канала (creator / administrator) — не подписчики, статус
  им не меняется. `/subs` в боте сотрудников — состояние.
- **«🥈 Стать Silver»:** `config.SILVER_UPGRADE_URL`, `SILVER_UPGRADE_SOON=True` (кнопка видна, «Tez orada ⏳»);
  `_silver_offer_for`, `silver_offer`; мини-приложение — блок `#cl-silver`. **Выключатель «🥈 Повышение до Silver»** у каждого клиента
  (R-Kassa → карточка клиента, компания XUPING, `#rk-silver`; кабинет → Клиенты → карточка, `#cc-silver`): `shop_clients.silver_offer`,
  `erp_clients.set_silver` / `silver_offer`; включили — в кабинете клиента вместо «Tez orada» кнопка в бот подписки и сообщение
  `silver_open` в XUPING Hamyon (через `xp_bot_uid`); выключили — тихо снова «Tez orada». Подписка Silver / Gold — задание `docs/SUBSCRIPTION.md`.
- **Закрытый канал:** `config.CLIENT_CHANNEL_ID`; `channel_link` — личная одноразовая ссылка-заявка (24 ч, только с покупкой),
  `channel_join_request` — одобряет только владельца ссылки; «Открыть канал» — `core.channel_open_url`.
  Кнопка под постом: `t.me/<бот>?start=channel`.
  Без покупок в кабинете — окно `chNoBuy` (и в `erp_testbot.py`) с «✍️ Menejerga yozish»: `managers.client_contact` — менеджер
  из RADI ERP / кабинета, иначе общий `config.CLIENT_DEFAULT_MANAGER` (Omina Sadikova).
- **«💰 Кэшбэк N%»** в кабинете из ERP (`erp_testbot.me_data` → `cashback`, плашка `.xcb` справа от статуса в шапке): личный % клиента
  в XUPING — `shop_client_co.loyalty_pct` (company 1), пусто — общий `shop.settings()["loyalty_pct"]`; 0 — плашки нет.
  Личный % вырос (RADI ERP → карточка клиента, `erp_clients.set_pct`, только XUPING) — клиенту в XUPING Bonus «🎉 Кэшбэк вырос: 2% → 5%»
  с кнопкой кабинета (`erp_testbot.notify_cashback_up`, outbox markup `client_cab`). Понижение и смена общего % — без сообщения.
- **Субботнее напоминание о бонусах** (`bonus_week.py`, `tick` из фоновой проверки): суббота 11:00, один раз (flag `bonus_week:<дата>`),
  всем клиентам XUPING в боте (`xp_bot_uid`, step=done) с баллами или замороженными бонусами (компания 1): баллы, замороженный, ближайшая
  разморозка, «потратьте на следующую покупку»; кнопки «👛 Hamyonni ochish» (outbox markup `"webapp"`) и «✍️ Menejerga yozish» (`managers.client_contact`).
- **«🚀 Statusni oshirish»** под таблицей на вкладке статуса (Bronza и Plus; `me_data` → `up_url` = `SILVER_UPGRADE_URL`, работает всегда, без «Tez orada»).
  **Еженедельное напоминание** (`status_week.py`, `tick`): понедельник с 14:00, один раз (flag `status_week:<дата>`), всем клиентам в боте (step=done),
  кроме Silver — «статус можно повысить в Hamyon» с кнопкой «👛 Hamyonni ochish».
- **«👤 Мой менеджер»:** `managers.py`, только Silver / Gold; менеджер назначается в карточке клиента в кабинете.
  Ссылка «Написать» — RADI TEAM → карточка сотрудника → «🔗 Ссылка для клиентов» (`managers.set_link`, таблица `manager_links`,
  `/api/emp_link`; главнее ника рабочего аккаунта; пусто — как раньше: ник рабочего аккаунта / `EMPLOYEES[...]['username']`).
- **Бонусы / покупки / долг** из BILLZ: `erp.sync_client`, `erp.debts`; в мини-приложении — плитки «Всего покупок» (`#cl-st-buy`) и «Этот месяц» (`#cl-st-month`; прошлые месяцы выключены `BM_PAST = false`, при включении нажатие —
  выбор месяца `#cl-bm`; `/api/client_purchases` → `erp.client_purchases`, чеки из копии продаж `billz_sales`, возвраты — минусом); «спасибо за покупку» — `erp.start_purchase_watch`.
- **Постинг** (рассылки клиентам и в группы): `posts.py`, кабинет → 📣 Постинг; сегменты по статусу / покупкам.
  Галочка «✍️ Кнопка «Написать менеджеру»» (`po-mgr`, `posts.mgr_btn`) — у каждого клиента своя ссылка; только клиенты **RADI ERP**
  (`shop_clients.manager_id`, по `bot_uid` или номеру) — `posts.erp_manager_links()`; ссылка — `managers.contact()["url"]`. Клиенты только из BILLZ и канал — без кнопки.
- **Клиенты в кабинете:** список, карточка (`shop.client_card`), статус, менеджер, заметки, импорт (.xlsx / CSV), выгрузка.
- **Квитанции о доставке:** `receipts.py` (таблица `delivery_receipts`, фото — `DATA_DIR/receipts/<токен>.jpg`, адрес `/receipt/<токен>.jpg`).
  Менеджер: кабинет → «📦 Квитанции о доставке» (руководитель — плитка на «Команде») → клиент (поиск `shop.search_clients`) → фото →
  «Отправить клиенту»: фото уходит клиенту в бот XUPING Bonus (`outbox`, via=client) + видно в мини-приложении (кнопка `#cl-receipts`,
  экран `view-receipts`). Сотрудник может и из XUPING Bonus: кнопка `#cl-rc-staff` (видна только сотрудникам, `client.staff`). Привязка по номеру — клиент не в боте увидит после регистрации. API: `/api/receipts`, `receipt_find`, `receipt_add`, `receipt_delete`.
- **Продажи из чата в BILLZ** (тема группы → подтверждение → чек, бонус 29%): `savdo.py` — относится к продажам, см. раздел RADI TEAM.
- **КАТАЛОГ** (витрина Silver / Bronza, только фото без видео): `showcase.py`. Фото с ценами из альбомов фотографа (`relay._send`) сохраняются на диск (`DATA_DIR/catalog/<токен>.jpg`) с ценой и тегами из подписи. Теги (#soat #braslet #uzuk #zirak #Toplam — общий) — кабинет → КАТАЛОГ → Настройки (flag `catalog_tags`). Клиент видит только свой раздел (Bronza — только Bronza; Silver и Gold — Silver), чужие фото и ссылки на сервер не отдаются (`showcase.tiers_for`). Карточка товара: внизу кнопка на пост в Telegram (`post_link`, ставится при отправке альбома). Клиент: отдельная ссылка `/katalog` (кнопка «📚 KATALOG» из нижнего меню убрана — не передавала initData) (та же страница, только каталог, `window.KATALOG_ONLY`; её же можно привязать в BotFather как Menu Button / Mini App); руководитель: плитка «📚 КАТАЛОГ» в разделе «Я» (скрыть / удалить фото). `/katalog_post` в боте сотрудников — черновик поста с кнопкой для закрепа в канале (публикует руководитель сам).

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
  «bonus omagan»), подтверждает только `SALE_CONFIRMERS`; **«3 в 1»** (`sale3.py`, `SALE_3IN1`): под предпросмотром три кнопки —
  BILLZ · RADI ERP · Разбор RADI ERP (см. `docs/ERP.md`); «dumi bor» и другие оплаты — ответ «Hojayin sizsiz Eplomayman!!».
  Вторая тема (`/erp_savdo` в ней) — те же сообщения пробиваются в **RADI ERP**: `savdo_erp.py` (компания RADI, бонус замороженный, см. `docs/ERP.md`).
- **Контроль переписок** (Telegram Business, рабочие аккаунты): `bizwatch.py` — удалённые / изменённые сообщения → группа
  «Bot control» (`BIZ_NOTIFY_CHAT`, темы по аккаунтам `BIZ_NOTIFY_ROUTES`). Бот ничего не удаляет и в бизнес-чатах молчит —
  кроме **автоответов** по словам: `autoreply.py` (таблица `crm_autoreplies`, кабинет → CRM → «🤖 Автоответы», `/api/crm/autoreplies`;
  одно правило одному клиенту раз в 6 ч, не вмешивается, если менеджер писал последние 15 мин; «как человек»: пауза 4–12 с, «прочитано», «печатает…» по длине
  текста, ответ в фоне; ответил менеджер за это время — бот молчит; в CRM — «🤖 Автоответ»).
- **CRM в кабинете** (переписки рабочих аккаунтов, ответы, голосовые, кружки, заметки, задачи): `crm.py`, `/api/crm/*`.
  RADI Chat / Messenger (отдельное приложение) — `msgr.py`, `tgnumbers.py`, `docs/RADI_MESSENGER.md`.
- **Фотограф → группы Silver / Bronza** с ценами: `relay.py` (`RELAY_*`).
- **ERP / свой учёт продаж и баллов:** `shop.py`, клиенты / долги / отчёты — `erp_clients.py`, каталог товаров (копия BILLZ, `catalog.db`) — `catalog.py`. **Обмены** по договору (QR клиенту по пятницам) и «Бонус получен» — `exchanges.py`. **Инвестиции** сотрудников и клиентов (по списку руководителя, сум / $): `invest.py`, см. `docs/INVEST.md`.
- **Приложение RADI Team** (Android `android/`, iOS `ios/`) — вход через бот: `appauth.py`.
- **Тестовый бот «XUPING Bonus TEST»** (ERP-данные вместо BILLZ, `ERP_TEST_BOT_TOKEN`): `erp_testbot.py`, см. `docs/ERP.md`.
- **Приложение RADI ERP** (Android `android-erp/`, только раздел ERP, `?app=erp`) — вход через бот или по логину и паролю
  от владельца; см. `docs/ERP.md`. Для Windows — `windows-erp/` (Electron, `?app=erp`, сборка в GitHub Actions); для iPhone — `ios-erp/` (R-Kassa, `uz.radi.kassa`, Actions → «iOS R-Kassa → TestFlight»).
