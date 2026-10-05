# Чек-лист оператора: развёртывание бота на VPS клиента (Phase 3b)

> Один клиент = свой VPS + своя база + свой токен бота + свой ключ Gemini +
> свой 1688-аккаунт + свой браузерный профиль. Все расходы — на клиенте.
> Оператор выполняет этот чек-лист; клиент потом пользуется только Telegram.
>
> Правила фазы: рантайм-код `app/` не трогается; юниты `techno1688-*` на
> проде не перезапускаются; заполненный файл параметров и любые `.env*`
> НИКОГДА не коммитятся (`git add .env` — запрещено всегда).

---

## 0. Что клиент приносит заранее (проверить ДО обещания срока)

| # | Что | Примечание |
|---|-----|------------|
| 1 | **Рабочий 1688-аккаунт с доступом к логину** | клиент сам регистрирует и логинится; если логина нет — стоп, дату не обещаем |
| 2 | Токен бота от [@BotFather](https://t.me/BotFather) | клиент создаёт СВОЕГО бота (/newbot) и присылает токен |
| 3 | Ключ Google Gemini | [aistudio.google.com](https://aistudio.google.com) → API key; оплата/лимиты — на клиенте |
| 4 | VPS: **Ubuntu 22.04, 4 ГБ RAM / 2 ядра / 30 ГБ SSD**, root по SSH | рекомендация $5–8/мес; минимум 2 ГБ + swap; в покое ~600 МБ, пик хромиума +1–1.5 ГБ |
| 5 | Домен/субдомен с A-записью на IP его VPS | например `имя.duckdns.org`; нужен для TLS и страницы входа 1688 |
| 6 | Свой Telegram id | клиент узнаёт в [@userinfobot](https://t.me/userinfobot) |

## 1. Параметры (на машине оператора)

1. Скопировать `deploy/client_params.example.env` **вне репозитория**:
   ```bash
   cp deploy/client_params.example.env /root/<slug>.params
   chmod 600 /root/<slug>.params
   ```
2. Заполнить: `CLIENT_SLUG`, `CLIENT_TITLE`, `INSTANCE_LABEL`, `SERVICE_USER`
   (шаблон `bot<цифры>`), `SERVER_NAME`, `CERTBOT_EMAIL`, `OWNER_TELEGRAM_IDS`,
   `BOT_TOKEN`, `GEMINI_API_KEY`. Порты и `DISPLAY` оставить как есть
   (8000/6080/5900/:99) — это значения прода.

## 2. Доставка кода (rsync с машины оператора)

На клиентском VPS **не должно быть никаких GitHub-кредов** — код возим rsync'ом:

```bash
# из корня локального клона репо (нужный тег, например phase-burnin-hf4-20261005):
git checkout phase-burnin-hf4-20261005
rsync -az --delete \
  --exclude .git --exclude .venv --exclude __pycache__ \
  --exclude 'data*' --exclude 'exports*' --exclude 'browser_profiles*' \
  --exclude '.env*' --exclude backups --exclude .pytest_cache \
  ./ root@CLIENT_IP:/opt/<slug>/Research-products-commercial/
```

(Если на операторской машине нет rsync — то же самое через tar:
`git archive <tag> | ssh root@CLIENT_IP "mkdir -p /opt/<slug>/Research-products-commercial && tar -x -C /opt/<slug>/Research-products-commercial"`.)

Затем загрузить сам кит: `scp deploy/bootstrap_client.sh root@CLIENT_IP:/root/`
и параметры: `scp /root/<slug>.params root@CLIENT_IP:/root/`.

(Если рабочая копия оператора на Windows, скопированный скрипт может быть
с CRLF — на Linux bash на этом падает. Обезопасить одной командой перед
запуском: `sed -i 's/\r$//' /root/bootstrap_client.sh`. Шаблоны при рендере
очищаются от CR самим bootstrap'ом.)

## 3. Запуск bootstrap (на клиентском VPS)

```bash
ssh root@CLIENT_IP
bash /root/bootstrap_client.sh /root/<slug>.params --dry-run   # прогон без изменений
bash /root/bootstrap_client.sh /root/<slug>.params             # боевой запуск
```

* Скрипт **отказывается работать** на проде techno1688 (встроенная защита).
* Повторный запуск безопасен (идемпотентен); при повторе на уже
  подготовленной машине можно добавить `--skip-packages`.
* В конце печатает SELF-CHECK: PASS/FAIL по каждому пункту. Все PASS —
  продолжаем; любой FAIL — чинить до передачи клиенту.

Что делает bootstrap: пакеты (включая python3.11 из deadsnakes,
google-chrome-stable), таймзона **Asia/Almaty ДО старта юнитов** (тихие
часы зависят от неё), сервис-пользователь, venv + requirements,
env-файлы из шаблонов, каталоги данных/профиля, **инициализация БД
(create_all из ORM-моделей) + все миграции из `app/db/*_migration.py`**,
systemd-юниты `<slug>-api` / `<slug>-bot` / `<slug>-display`, nginx + TLS
(certbot --nginx, как на проде) + ufw (22/80/443), запуск и самопроверка.

## 4. Приёмка клиентского пути (после деплоя)

| # | Шаг | Ожидание |
|---|-----|----------|
| 1 | `/start` в боте клиента | меню из 11 клиентских команд, по-русски |
| 2 | `/connect_1688` | ссылка на страницу входа; клиент логинится в свой 1688 через noVNC **≤15 минут** |
| 3 | `/1688_status` | connected |
| 4 | `/new` → задача по тест-товару | первый контакт поставщику реально отправлен и подтверждён |
| 5 | Ночной ответ поставщика (после 22:00) | утром **ровно один** дайджест «Доброе утро!» после 08:00, дубликатов нет |

Ночной дайджест — боепроверенный механика hf4; тихие часы считаются по
таймзоне VPS (Asia/Almaty выставлена на шаге 3 автоматически).

## 5. Структура env-файлов (важно: гоча override=True)

Приложение грузит env в три слоя, **и `.env.local` побеждает всё**:

```
systemd EnvironmentFile: /etc/<slug>/provider.env   (root:<user> 640) — GEMINI_API_KEY + модель
репо .env.local          load_dotenv(override=True)  — БАЗА, ТОКЕН, ПУТИ (25 строк)
репо .env                override=False             — базовый слой (owner id)
```

* Поменять путь базы/профилей/экспорта можно **только в `.env.local`** —
  задать `DATABASE_URL` переменной окружения бесполезно: override=True
  молча перебьёт её (боевой урок).
* Никогда не запускать `python -m ...` из чужого дерева проекта — попадёшь
  в чужую базу. Только `cd /opt/<slug>/Research-products-commercial`.

## 6. Профиль браузера и bloat-guard (дефолты в коде, не в env)

* Профиль: `/opt/<slug>/Research-products-commercial/browser_profiles_<label>/`.
* Автозачистка Preferences: strip ключей манифеста > 1 MiB; источник > 64 MiB;
  **тревога = рост Preferences выше 2 MiB без строки strip в журнале**.
* Если профиль разросся и сервис ослеп — это тот самый инцидент 126 MiB:
  смотреть `journalctl -u <slug>-api`, ждать строки bloat-guard.

## 7. Безопасность

* ufw: снаружи только 22 (SSH), 80/443 (nginx). noVNC (6080), VNC (5900),
  API (8000), redis (6379) — только loopback.
* Страница входа 1688 защищена `auth_request` к API по одноразовой ссылке
  из бота — замороженная зона, не менять.
* Заполненный `<slug>.params` (там токен и ключ Gemini) живёт только на
  машинах оператора/клиента, в гит не попадает никогда.

## 8. Откат (если клиент хочет выключить/переехать)

```bash
systemctl stop <slug>-api <slug>-bot <slug>-display
systemctl disable <slug>-api <slug>-bot <slug>-display
```

Данные клиента остаются в `/opt/<slug>/` (база, профиль, экспорт) —
архивировать перед удалением, если клиент просит выгрузку.

## 9. Задокументированные отличия кита от прода

| Отличие | Почему |
|---------|--------|
| Добавлен юнит `<slug>-display` (Xvfb + x11vnc + websockify) | на проде эта тройка запущена руками 27.09 и не переживает ребут; команды процессов байт-в-байт с прода |
| Добавлен ufw (22/80/443) | на проде ufw нет; 443 = единственный вход к noVNC-странице, порты 5900/6080/8000/6379 наружу не публикуются |
| `.env` рендерится с CRLF | байт-в-байт как на живом проде (python-dotenv читает нормально) |
| certbot через `--nginx` | тот же authenticator, что в renewal-конфиге прода |

Всё остальное (юниты api/bot, provider.env, .env, .env.local, nginx-конфиг)
проверяется render-gate'ом на байт-идентичность с продом:
`bash deploy/render_gate.sh` с машины оператора.
