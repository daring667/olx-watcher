# Аналитика: бюджет запросов и просмотры

Документ фиксирует цифры этапа 1. Код: `analytics/budget.py`,
`analytics/pageviews.py`, `analytics/db.py`.

## Бюджет запросов

Расчёт по 9 категориям: GPU, CPU, материнские платы, RAM, SSD/HDD, блоки
питания, корпуса, охлаждение, мониторы.

| Режим | Расчёт | Запросов в сутки |
|---|---|---|
| Поток новинок | 9 категорий × 2 страницы × 144 цикла | ~2 600 |
| Детали новых и изменившихся | ~1 000 новых + 500 изменений | ~1 500 |
| Полная инвентаризация | 9 × ~10 срезов × ~10 страниц | ~900–2 250 |
| Просмотры | 8 000 активных / 50 в батче × 4 раза | ~640 |
| **Итого аналитика** | | **~5 300–6 700** |
| Текущий watcher | ~15 страниц в час | ~360 |
| **Общий бюджет** | | **~5 700–7 000** |

Потолок в конфиге: `analytics.budget.per_minute: 20` — это 28 800 запросов в
сутки на весь контур, запас больше 4×. `burst: 5` позволяет короткую серию
запросов без ожидания.

## Как работает лимитер

Таблица `rate_budget` в `data/analytics.sqlite3` — один token bucket на всех:

- `tokens` пополняются со скоростью `per_minute`, но не выше `burst`;
- `acquire()` открывает `BEGIN IMMEDIATE`, списывает токен и закрывает
  транзакцию; несколько процессов не могут потратить один и тот же токен;
- `request_log` хранит каждый запрос: сервис, тип, статус, задержку;
- `paused_until` — пауза после 403/429: 2 → 4 → 8 … до 60 минут;
- `factor` снижается на 20% после каждой ошибки (не ниже 0.25) и медленно
  возвращается к 1.0 на успешных запросах;
- при занятой базе `busy_timeout=5000` ждёт, а не падает сразу.

Аналитика обязана брать токен до каждого обращения к OLX. Боевой watcher пока
делает ~0.25 запроса в минуту, поэтому его доля уже учтена в потолке 20/мин.
Общий лимитер для watcher включается отдельным маленьким патчем после первого
деплоя аналитики — чтобы не менять поведение бота до запуска нового контура.

## Просмотры OLX

Проверено вручную на живом объявлении.

```
POST https://production-graphql.eu-sharedservices.olxcdn.com/graphql

Authorization: ANONYMOUS
site: olxkz
x-client: DESKTOP
Accept-Language: ru
Content-Type: application/json
```

Запрос:

```graphql
query PageViewsBatch {
  a0: myAds { pageViews(adId: "403448876") { pageViews } }
  a1: myAds { pageViews(adId: "403357346") { pageViews } }
}
```

Ответ:

```json
{"data":{"a0":{"pageViews":{"pageViews":345}},"a1":{"pageViews":{"pageViews":597}}}}
```

Ограничения:

- работает анонимно, без токена;
- счётчик кумулятивный, без разбивки по дням — прирост считаем разницей снимков;
- для удалённых объявлений может вернуться `null` или `0`;
- батч 100 периодически ловит внутренний таймаут статистики OLX
  («Operation timed out after 100ms»); рабочий размер — 50, при ошибке
  пачка автоматически делится пополам и повторяется;
- просмотры могут включать просмотры продавца — в интерфейсе подписываем
  «просмотры OLX», а не «просмотры покупателей»;
- полей избранного/лайков в `MyAds` нет: `Cannot query field "favorites"`.
  Лайки остаются прокси-метрикой.

## Проверка вручную

```bash
.venv/bin/python - <<'PY'
from analytics import pageviews
result = pageviews.fetch(["403448876", "403357346"], db_path="data/analytics.sqlite3")
print(result.views)
print(result.errors)
PY
```

После запуска смотреть фактический расход:

```sql
SELECT kind, COUNT(*), SUM(ok = 0)
FROM request_log
WHERE ts > strftime('%s','now') - 86400
GROUP BY kind;
```

## Сборщик истории (этап 2)

Код: `analytics/collector.py`, `analytics/store.py`, `analytics/listing.py`.

Что уже собирается по видеокартам:

- числовой `ad_id` из карточки выдачи (в ссылке только токен `IDrk6OB`,
  API по нему отвечает 404);
- карточка `/api/v1/offers/{id}/`: цена из `params[key=price]`, валюта,
  договорная/рассрочка, подкатегория, город/регион, продавец, `valid_to_time`,
  полный `raw_json`;
- снимок цены и статуса при появлении и изменении;
- просмотры отдельной историей `view_snapshots` с приростом `views_delta`.

Поток новинок останавливается после `collector.known_streak` известных
объявлений подряд (по умолчанию 25). Это обычно 1–3 страницы вместо 25.
`collector.max_details_per_run` ограничивает число карточек за проход.

Запуск:

```bash
.venv/bin/python -m analytics.collector --once
.venv/bin/python -m analytics.collector --views
.venv/bin/python -m analytics.collector --loop
```

Проверка:

```sql
SELECT COUNT(*) FROM ads;
SELECT COUNT(*) FROM ad_snapshots;
SELECT COUNT(*) FROM view_snapshots;

SELECT ad_id, title, price, price_kind, city, valid_to
FROM ads ORDER BY first_seen DESC LIMIT 20;
```

Таблицы:

- `ads` — текущее состояние и сырой JSON;
- `ad_snapshots` — цена/статус: новая карточка и каждое изменение;
- `view_snapshots` — просмотры и прирост;
- `request_log`, `rate_budget` — расход и общий лимитер.

## Service

Шаблон: `deploy/systemd/olx-analytics.service`. Устанавливается один раз
вручную root-ом: заменить `{{PROJECT_DIR}}` на `/home/bots/olx`, `{{RUN_USER}}`
на `bots`, проверить содержимое и только потом положить в
`/etc/systemd/system/`. Регулярный `olx-deploy` unit-файлы не устанавливает.

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now olx-analytics
systemctl status olx-analytics
journalctl -u olx-analytics -n 50 --no-pager
```

`olx-backup` теперь копирует и `analytics.sqlite3` отдельным префиксом
`analytics-*`. `olx-monitor` проверяет свежесть сбора, просмотров и
количество ответов 403/429 за час.

## Классификация, очередь и остальные категории (этап 3)

Код: `analytics/classify.py`, `analytics/aggregate.py`, `analytics/review.py`.

Что добавлено:

- **Правила v1 для 9 групп**: `gpu`, `cpu`, `mb`, `ram`, `storage`, `psu`,
  `case`, `monitor`, `cooling` (поиск `q-кулер`, т. к. отдельной рубрики на
  OLX KZ нет). Отсекаются «куплю», услуги/ремонт, «на запчасти», расходники;
  лоты и конфликты групп уходят в `disputed`.
- **Версии в каждом решении**: `classifier_version`, `rules_version`,
  `threshold_version`, `confidence_raw`, `confidence_calibrated`. Стартовые
  пороги `0.75 / 0.45` — временные, до калибровки на 200–300 метках.
- **Аудит и очередь админа**: `review_queue` + `labels`. В очередь попадают
  `disputed`, пограничные ценовые аномалии и детерминированный аудит `1.5%`
  `accepted`/`rejected` (`source='audit'`).
- **Ценовые выбросы**: робастный метод `медиана ± k·MAD` (`k = 3.5`) по группе
  (с fallback на категорию при малой выборке); в статистику идут только
  `fixed` KZT > 1000 без обмена. Явные выбросы остаются в базе с
  `price_outlier=1, in_stats=0`.
- **Жизненный цикл**: плановое обновление старых активных карточек
  (`collector.refresh_per_run`), определение `exit_kind` (`sold_proxy`,
  `expired`, `deleted`) по `valid_to_time`, оценка `sale_price_estimate` и
  склейка перевыкладок в `life_id` (окно 30 дней).

Команды:

```bash
.venv/bin/python -m analytics.collector --reclassify
.venv/bin/python -m analytics.review list
.venv/bin/python -m analytics.review show <ad_id>
.venv/bin/python -m analytics.review accept <ad_id> --group gpu/rtx3060/12gb
.venv/bin/python -m analytics.review reject <ad_id> --tag "не тот товар"
.venv/bin/python -m analytics.review stats
```

## Live + Архив и админ-аналитика (этап 4)

Код: `analytics/aggregate.py` (`build_daily*`, `archive_old`), раздел «📊 Аналитика»
в `dashboard.py` (`/analytics`, `/analytics/queue`, `/analytics/quality`, `/analytics/group`).

Правило хранения (зафиксировано в плане):

- **Live (`data/analytics.sqlite3`)**: активные объявления, закрытые за последние
  **45 дней** (окна склейки `life_id` — 30 дней и `MAD` — 45 дней), `labels`,
  `review_queue`, `archived_ids` и **постоянные** `market_daily`.
- **Архив (`data/analytics_archive.sqlite3`)**: закрытые карточки старше 45 дней
  вместе с `ad_snapshots` и `view_snapshots` — сырые данные сохраняются бессрочно.
- Графики за день/неделю/месяц/год/всё время строятся по `market_daily`
  (медиана, p25/p75, средняя, активные/новые/снятые, `sold_proxy`, просмотры
  по группе, категории и региону) — мгновенно и без чтения архива.

Команды обслуживания:

```bash
.venv/bin/python -m analytics.collector --aggregate   # перестроить агрегаты за 30 дней
.venv/bin/python -m analytics.collector --archive     # принудительный перенос в архив
```

В обычном цикле агрегаты за сегодня/вчера пересчитываются каждый проход,
архивация — не чаще раза в сутки. `olx-backup` копирует Live ежечасно,
а архив — раз в сутки.


## Подписчикам: веб и Mini App (этап 5)

Код: `analytics_web.py`, `analytics/entitlements.py`, эндпоинты `/api/analytics/*`
в `miniapp.py`, вкладка «📈 Аналитика» в `webapp/index.html`.

- **Права**: серверная проверка на каждом запросе — владелец, ручная запись в
  `entitlements` (feature=`analytics`), иначе действующий `users.paid_until`
  в `watcher.sqlite3` (триал и платные; заблокированные не проходят).
- **Веб**: отдельное read-only приложение на `127.0.0.1:5052` (`analytics-web.service`),
  вход Telegram Login Widget (подпись и `auth_date` ≤ 24 ч проверяются на сервере),
  подписанная HttpOnly-сессия, rate limit по IP/пользователю, кэш агрегатов 60 с,
  security headers. Показываются только агрегаты `market_daily`.
- **Mini App**: вкладка видна при активном доступе; у владельца там же —
  админ-блок очереди проверки (accept/reject/skip).
- **Включение веба наружу**: задать `ANALYTICS_BOT_USERNAME` (или
  `TELEGRAM_BOT_USERNAME`) в `.env`, привязать домен в BotFather и выставить
  `analytics-web` через Tailscale Funnel отдельным путём.

## Калибровка и теневая модель (этап 6)

Код: `analytics/calibrate.py`, `analytics/model.py`.

- **Калибровка**: `python -m analytics.calibrate` печатает sweep точности
  accepted по порогам; `--apply` сохраняет порог в `meta` (сборщик читает
  оттуда поверх конфига), но только при достаточном объёме меток (≥30).
- **Теневая модель**: мультиномиальный Naive Bayes по токенам
  (title+description → категория/отказ), обучается на `labels`:
  `python -m analytics.model --train`. Предсказания пишутся в `model_*`
  и **не меняют** решение правил, пока владелец не включит отдельно.
- **Лот-прайсы**: объявление, где продавец одним текстом продаёт десятки позиций
  строками «Процессор i5 3470 … за 12000», разбирается в дочерние карточки
  `{ad_id}#1..#n` (своя цена и группа на позицию, `analytics/multilots.py`);
  родитель помечается `lot`, исключается из статистики и при полном разборе
  не занимает очередь админа.
- **Общий лимитер** подключён к боевому боту и ленте (`olx_budget_acquire/record`
  в `olx_watcher.py`/`olx_feed.py`) под флагом `analytics.enabled`.
- **Инвентаризация**: `python -m analytics.inventory --once` — суточный обход
  срезами по регионам против потолка OLX в 1000 объявлений, новые карточки —
  в базу, исчезнувшие при полном покрытии — `mark_gone`. Таймер
  `olx-analytics-inventory.timer` (03:00).
- **Настройки сбора**: страница `/analytics/settings` в панели хранит тонкие
  настройки (интервал потока новинок, период просмотров, объёмы за проход)
  в `meta` аналитической БД — применяются со следующего цикла без правок
  `config.yaml` и без перезапуска.
- **Фильтры аналитики**: категория, период (7/30/90/365 дней и всё время),
  регион и поиск по группе — в панели, вебе подписчиков и Mini App.
- **Патруль качества** (`analytics/quality.py`): сканер подозрительных
  классификаций (несоответствие бренда, неявные модели GPU, нераспарсеные лоты,
  `/other` и обмен в статистике). Отчёт — `python -m analytics.quality`,
  `--apply-fix` переразмечает базу текущими правилами; сводка видна в разделе
  «Качество данных» панели, несовпадения бренда — в healthcheck. Новые правила
  классификатора после находок патруля + `--reclassify` автоматически чинят
  историю, а в потоке новинок те же правила применяются сразу.
