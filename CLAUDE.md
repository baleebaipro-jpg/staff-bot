# staff-bot — XUPING / RADI

Один репозиторий, один сервис Railway (деплой из `main`, регион EU West, база SQLite на Volume `/data`).
В одной программе работают: **RADI TEAM** (бот сотрудников), **XUPING Bonus** (бот клиентов), кабинет (мини-приложение),
бот контроля переписок (Telegram Business), интеграция BILLZ.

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
- **Бонусы / покупки / долг** из BILLZ: `erp.sync_client`, `erp.debts`; «спасибо за покупку» — `erp.start_purchase_watch`.
- **Постинг** (рассылки клиентам и в группы): `posts.py`, кабинет → 📣 Постинг; сегменты по статусу / покупкам.
- **Клиенты в кабинете:** список, карточка (`shop.client_card`), статус, менеджер, заметки, импорт (.xlsx / CSV), выгрузка.
- **Квитанции о доставке:** `receipts.py` (таблица `delivery_receipts`, фото — `DATA_DIR/receipts/<токен>.jpg`, адрес `/receipt/<токен>.jpg`).
  Менеджер: кабинет → «📦 Квитанции о доставке» (руководитель — плитка на «Команде») → клиент (поиск `shop.search_clients`) → фото →
  «Отправить клиенту»: фото уходит клиенту в бот XUPING Bonus (`outbox`, via=client) + видно в мини-приложении (кнопка `#cl-receipts`,
  экран `view-receipts`). Сотрудник может и из XUPING Bonus: кнопка `#cl-rc-staff` (видна только сотрудникам, `client.staff`). Привязка по номеру — клиент не в боте увидит после регистрации. API: `/api/receipts`, `receipt_find`, `receipt_add`, `receipt_delete`.
- **Продажи из чата в BILLZ** (тема группы → подтверждение → чек, бонус 29%): `savdo.py` — относится к продажам, см. раздел RADI TEAM.

## RADI TEAM (бот сотрудников)

Раздел будет дополнен (следующий шаг).
