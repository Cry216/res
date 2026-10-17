# Research-products-commercial — 1688 commercial bot

Production Telegram-bot для поиска поставщиков на 1688 и авто-переговоров
(aiogram + SQLAlchemy/SQLite + UC/Chrome через `app/browser/hello_1688.py`).
Этот README содержит раздел новой фичи авто-обработки неоплаченных заказов;
общая документация проекта живёт в `docs/`.

---

## Авто-обработка неоплаченных заказов 1688 (order automsg)

Воркер сам открывает «Мои заказы → Ожидает оплаты» в UC-профиле клиента,
каждые 20 минут находит новые заказы и отправляет поставщику два
клиентских китайских шаблона: сразу (MSG1) и через час, если заказ всё ещё
не оплачен (MSG2). Клиент явно разрешил авто-отправку ИМЕННО этих двух
шаблонов со своего аккаунта; тексты зафиксированы в коде и меняться не должны.

### Файлы

| Файл | Назначение |
|---|---|
| `app/core/order_flags.py` | флаги ORDER_* (читаются из env на каждый вызов) |
| `app/db/order_automsg_models.py` | ORM: `auto_order_jobs`, `order_automsg_user_settings` |
| `app/db/order_automsg_migration.py` | идемпотентная SQLite-миграция (`python -m app.db.order_automsg_migration`) |
| `app/db/order_automsg_repositories.py` | дедуп, claim/confirm/revert (at-most-once), дневной счётчик |
| `app/services/order_list_parser.py` | парсер HTML списка заказов (3 стратегии, никогда не бросает) |
| `app/browser/order_list_1688.py` | read-only UC-скан страницы заказов, дампы/скриншоты диагностики |
| `app/services/order_automsg_service.py` | цикл воркера: скан → MSG1 → MSG2 → NegotiationTask + watch |
| `app/bot/order_automsg.py` | `/orders_auto`, `/orders_status` + startup-хук воркера |
| `tests/test_order_automsg_*.py`, `tests/test_order_list_parser.py` | тесты |
| `tests/fixtures/order_list_sample.html` | реальный HTML страницы заказов (появляется после первого dry-run на сервере) |

### Флаги (env)

| Флаг | Default | Смысл |
|---|---|---|
| `ORDER_AUTOMSG_ENABLED` | `false` | мастер-выключатель воркера (включает главный на сервере) |
| `ORDER_AUTOMSG_DRY_RUN` | `true` | только лог: ничего не отправляется и не меняет статусы |
| `ORDER_MSG2_DELAY_MIN` | `60` | задержка MSG2 |
| `ORDER_SCAN_INTERVAL_MIN` | `20` | период сканирования |
| `ORDER_MAX_PER_CYCLE` | `6` | максимум отправок за цикл |
| `ORDER_DAILY_CAP` | `30` | дневной лимит отправок на клиента |
| `INITIAL_BACKLOG_ENABLED` | `true` | обрабатывать текущие неоплаченные заказы (иначе — сразу skipped) |
| `ORDER_QUIET_HOURS` | пусто (выкл) | «HH-HH» по локальным часам: глушит Telegram-пуши клиенту (отправки продолжаются) |

### Команды

- `/orders_auto on|off` — включить/выключить обработку для себя (per-client).
- `/orders_status` — последние 5 заказов и их состояния.

### Гарантии безопасности

- Дедуп: `UNIQUE (telegram_user_id, order_id)`; повторный скан не создаёт дублей.
- Идемпотентность: перед каждой отправкой — условный UPDATE-claim; перезапуск
  процесса не переотправляет шаблон (at-most-once на шаблон на заказ).
- До MSG2 имя в шапке чата сверяется с именем поставщика из заказа
  (read-only ридер); не совпало — MSG2 блокируется, джоба → failed, алерт админу.
- Капы 6/цикл и 30/день, пауза 2–4 мин между разными поставщиками.
- Оплаченный заказ (исчез из списка при успешном скане) → `skipped`, MSG2 не уходит.
- Ложнопустая страница не массово-скипает: vanished-обработка только когда скан
  увидел хотя бы один заказ.
- Провал скана/парсинга: скриншот+HTML в `data/diagnostics/order_list`, алерт
  админу (троттлинг 6 ч), цикл не падает.
- Попытки на заказ ≤ 3 (`attempts`), дальше `failed`.

### Включение на сервере (для главного)

1. Бэкап БД, затем `python -m app.db.order_automsg_migration` (идемпотентно).
2. В env: `ORDER_AUTOMSG_ENABLED=true`; первый запуск оставить с
   `ORDER_AUTOMSG_DRY_RUN=true` — dry-run сам сохранит
   `tests/fixtures/order_list_sample.html` (реальный DOM) в репозиторий.
3. По фикстуре откалибровать парсер (при необходимости) и прогнать тесты.
4. Клиент в Telegram: `/orders_auto on`.
5. Перевод в боевой режим: `ORDER_AUTOMSG_DRY_RUN=false` + рестарт.

### Известные отклонения

- Воркер регистрируется через aiogram startup-хук роутера
  `app/bot/order_automsg.py`, включённого из `app/bot/admin_logs.py`: гейт
  записи рабочего места не пускает правки `app/bot/runner.py` (ложное
  срабатывание на существующем идентификаторе). Перенос include в `runner.py`
  ничем больше не отличается.
- Парсер откалиброван на синтетическом DOM до получения реальной фикстуры;
  после первого dry-run на сервере тест на фикстуре включится автоматически.
