# Catix: шпаргалка администратора

Подробности деплоя и настроек: `DEPLOY.md`, переменные: `.env.example`, `README.md`.

## Где что лежит
- Сервер: `ssh inh-compute`. Сервис: `~/workspace/search` (git, ветка `catix`).
- Секреты: `~/workspace/search/.env` (не в git). После правки: `docker compose -f docker-compose.prod.yml up -d --force-recreate <сервис>`.
- Compose: `docker-compose.prod.yml` (имя проекта и тома свои: `pgdata`, `redisdata`, `catix_data`). Docker rootless.
- Модели (LLM-стек): `~/llm/`, `~/workspace/volta/`, юниты `~/.config/systemd/user/catix-*.service`.

Дальше `dc` = `docker compose -f docker-compose.prod.yml` (в `~/workspace/search`):
```bash
cd ~/workspace/search && alias dc='docker compose -f docker-compose.prod.yml'
```

## Сервисы (Docker)
`db`, `redis`, `migrate` (разово), `api` (`0.0.0.0:8004`, upstream для HTTPS-шлюза), `userbot`, `maxuserbot`, `worker`, `docs` и стек мониторинга (Grafana: `127.0.0.1:3000`). `catix-tgbot` не входит в Compose; это не `userbot`.
```bash
dc ps                          # состояние
dc restart api                 # перезапуск
dc up -d --force-recreate worker api     # после правки .env
dc exec worker catix-db status           # состояние БД/очередей
dc exec docs catix-docs status           # документы, куски, векторы, очередь
```

## Логи
```bash
dc logs -f --tail=200 api       # или userbot, maxuserbot, worker, docs, tempo, grafana, db
dc logs --since 1h worker | grep -i error
```

## Деплой
- Production Compose на inh-compute обновляется вручную:
```bash
cd ~/workspace/search
git pull
dc up -d --build               # схема БД применяется сервисом migrate
dc ps && dc logs --tail=50 api
```
- При переходе с отдельного сервиса `mcp` добавьте к `up` флаг `--remove-orphans` или удалите только прежний контейнер `mcp` по имени, если в проекте есть контейнеры вне Compose-файла.
- После изменения правил алертов (в том числе при переходе с отдельного `mcp`) выполните `dc up -d --no-deps --force-recreate grafana`. Проверьте в Grafana, что `Catix service error` заменило `Catix MCP upstream HTTP failure`.
- Откат: `git checkout <коммит>` и `dc up -d --build`; после отката правил повторите команду пересоздания Grafana. Старое правило восстановится с тем же UID, без дубликата.
- Workflow **Build and deploy** публикует образ только из защищённой ветки `main` исходного репозитория, после проверки сборки. Запускайте ручной деплой из `main` и выбирайте нужное окружение. В GitHub настройте для `main` обязательный review и запрет прямых push/обхода правил, а для окружений деплоя — разрешённую ветку `main` и нужные подтверждения. Проверьте права на запуск и изменение workflow и на запись пакета GHCR: ограничение workflow не заменяет эти права.
- Перед включением workflow обновите серверный скрипт из секрета `DEPLOY_SCRIPT`: первый аргумент — полный `ghcr.io/<repo>@sha256:…`, а не ID локального образа. Скрипт должен загрузить и запустить именно этот образ (`docker pull "$1"`), не подменяя его тегом `main` или `latest`. Ручная сборка Production Compose не использует этот workflow.

## LLM-стек (systemd --user)
Юниты (все в `~/.config/systemd/user/`), объединены таргетом `catix-llm.target`:

| юнит | что | порт |
| --- | --- | --- |
| `catix-llm.service` | чат-модель, vLLM в Docker (`~/workspace/volta/serve-qwen35-9b-axion-docker.sh`) | 8080 |
| `catix-embedder.service` | эмбеддинги bge-m3, llama-server (`~/llm/llama-*/llama-server`) | 8081 |
| `catix-reranker.service` | реранкер bge-reranker-v2-m3, infinity в Docker | 8083 |
| `catix-ocr.service` | OCR LightOnOCR-2-1B (`~/llm/run-lighton.sh`) | 9931 |

Приложение ходит к ним по `LLM_ROUTE`, `EMBEDDINGS_ROUTE`, `RERANKER_ROUTE`, `OCR_ROUTE` в `.env` (адрес `http://10.1.1.27:<порт>/v1`: rootless Docker не видит `localhost` хоста).
```bash
systemctl --user status catix-llm.target catix-llm catix-embedder catix-reranker catix-ocr
systemctl --user restart catix-llm            # один сервис
systemctl --user restart catix-llm.target     # весь стек
systemctl --user stop catix-llm.target        # освободить GPU
journalctl --user -u catix-llm -f             # логи (так же -u catix-ocr и т.д.)
systemctl --user daemon-reload                # после правки юнита
nvidia-smi                                     # GPU, память
curl -s localhost:8080/v1/models; curl -s localhost:8081/health; curl -s localhost:8083/health
```
Стек стартует при загрузке (`Linger=yes`, `enable` для таргета). Порядок: embedder → reranker → llm → ocr; модель грузится минуты, сразу после рестарта `/health` может не отвечать. Проверки `/health` выполняет Blackbox Exporter; правила — в Grafana Alerting.

## Админка
Сайт, `/search/admin` (чаты и источники, топики, Admins, Proposals, MAX). Первый админ: `ADMIN_INNOHASSLE_IDS` в `.env`; остальных добавляют на вкладке Admins по InNoHassle id. Алерты уходят на `ADMIN_TELEGRAM_IDS`.

## Loki (логи)

В Grafana → **Explore → Loki** используйте `{service="api"}` или `{service="mcp"} |= "error"`. Метка `source` различает `docker` и `local`. Loki хранит логи 7 дней в своём томе; порты Loki наружу не открыты.

Из трейса в **Explore → Tempo** откройте нужный спан и нажмите **Related logs**. Grafana ищет строки с тем же `trace_id` в окне спана (±30 секунд), в том числе из других сервисов. Для ручного поиска: `{source=~"docker|local"} |= "<trace_id>"`. ID записывается по активному контексту трассировки и не индексируется как метка Loki. Для новых строк перезапустите процессы Catix с обновлённым кодом; старые логи не меняются.

Alloy читает новые строки из `data/logs/`, куда пишет `scripts/catix.sh`, и получает логи контейнеров через Docker syslog на `127.0.0.1:1514/udp`. Процессы, запущенные вручную в терминале, и старые строки не импортируются. Существующие контейнеры переходят на syslog после пересоздания; штатная команда `docker logs` остаётся доступной через локальный кэш Docker. При остановке Alloy доставка по UDP может теряться.

Если логов нет: `docker compose logs --tail=100 alloy loki` (для production укажите `-f docker-compose.prod.yml`). Логи могут содержать внутренние данные; не выдавайте доступ к Grafana публично.

## Tempo (трейсы агента)
Со своей машины:
```bash
ssh -N -L 127.0.0.1:3000:127.0.0.1:3000 inh-compute     # затем http://127.0.0.1:3000 → Explore → Tempo
```
В Explore ищите по ID трейса или `{ resource.service.name = "catix-api" }`. Внутренние MCP-вызовы входят в трейс `catix-api`; при живом поиске может быть также ветка `catix-tguserbot`. Трейсы хранятся 30 дней в томе Tempo, отдельно от PostgreSQL. Оценки ответов остаются в БД приложения. Логи: `dc logs -f otel-ingest tempo grafana`. При старте приложения: `OTLP tracing on`.

Прямого порта Tempo в production нет. Для `trace_stats.py` используйте тот же SSH-туннель и токен сервисного аккаунта Grafana с правом читать источник Tempo (не передавайте токен в аргументах):

```bash
read -rs -p 'Grafana token: ' GRAFANA_SERVICE_ACCOUNT_TOKEN; echo
export GRAFANA_SERVICE_ACCOUNT_TOKEN
uv run python experiments/trace_stats.py --grafana-url http://127.0.0.1:3000
unset GRAFANA_SERVICE_ACCOUNT_TOKEN
```

Для списка вопросов в **Explore → Tempo → TraceQL** используйте `{ span:name = "question" }`. Для входа и выхода в результатах выберите **Search Options → Table Format → Spans** и выполните:

```traceql
{ span:name = "question" } | select(span.input.value, span.output.value)
```

Для MCP используйте `{ span.openinference.span.kind = "TOOL" && (span.catix.trace.kind = "mcp" || resource.service.name = "catix-mcp") } | select(span.input.value, span.output.value)`. Условие по старому имени сервиса сохраняет поиск исторических трейсов. Payload доступен в атрибутах спана. Оценка пользователя появляется позже и не изменяет ранее отправленный спан. Из дашборда отзывов можно открыть исходный трейс по его ID, пока он хранится в Tempo.

## Catix Answer Feedback (отзывы на ответы)

Дашборд **Dashboards → Catix → Catix Answer Feedback** показывает текущие 👍/👎 и таблицу «вопрос → ответ → оценка → комментарий». Диапазон времени выбирает ответы по дате их создания, а не по дате выставления оценки. Повторный голос заменяет предыдущий.

Включайте источник **Catix Feedback** только в Grafana, где все пользователи организации допущены к чтению вопросов, ответов и комментариев: ограничение доступа к папке дашборда не ограничивает запросы к источнику данных. Источник не читает историю чатов или аккаунты; он видит только оценённые ответы.

После применения `catix-db init` откройте `dc exec db psql -U ctx -d ctx` (локально `docker compose` вместо `dc`) и задайте отдельный пароль роли:
 
```sql
\password catix_feedback_reader
ALTER ROLE catix_feedback_reader LOGIN;
```

Запишите тот же пароль в `.env` как `GRAFANA_FEEDBACK_DB_PASSWORD` и примените `dc up -d --no-deps --force-recreate grafana`. Без этого роль по умолчанию не может подключаться, а дашборд не получает данные. Чтобы отозвать доступ, выполните `ALTER ROLE catix_feedback_reader NOLOGIN;`, удалите значение из `.env` и пересоздайте Grafana, чтобы закрыть её старые соединения.

## Prometheus (метрики)

В Grafana → **Dashboards → Catix**: `Catix Observability` (Tempo, Grafana, Prometheus), `Catix Infrastructure` (CPU/RAM хоста, Redis, опционально PostgreSQL), `Catix LLM/GPU` (модели и GPU). Для отладки используйте Explore → Prometheus → `up` или `http://localhost:9090/targets`. Метрики хранятся 15 дней вне дампа БД. HTTP-метрики Catix доступны в дашборде `Catix API`.

### HTTP API

`Catix API` показывает частоту запросов, p95 полной длительности (включая потоковый ответ) и долю HTTP 5xx. Запрос для проверки: `catix_api_http_request_duration_seconds_count{job="catix-api"}`. Метки содержат HTTP-метод, код и шаблон маршрута, без URL-параметров и пользовательских данных.

Экспорт идёт через отдельный `:9464`: production Compose не публикует порт, а `scripts/catix.sh` привязывает его к IP Docker bridge и регистрирует цель. При ручном локальном запуске задайте `API_METRICS_HOST` адресом этого bridge и добавьте `observability/targets/api.json` с целью `<gateway>:9464` и `metrics_job: catix-api`. Не публикуйте порт в интернет.

### Подключение моделей и GPU

Если SSH-пробросы моделей доступны на localhost, запустите шлюз на адресе Docker bridge. Он отдаёт только `/metrics/…`, не API моделей. Для GPU он выполняет `nvidia-smi` по SSH без изменения GPU-сервера. Для подключения нужны SSH-ключ и уже известный SSH host key.

```bash
gateway=$(docker network inspect ctx_default --format '{{(index .IPAM.Config 0).Gateway}}')
python3 scripts/gpu_metrics.py --bind "$gateway" --gpu-host inh-compute \
  --targets observability/targets/gpu-bridge.json
```

Для production сеть — `catix-prod_default`. Если модель и DCGM exporter доступны напрямую по приватной сети, вместо шлюза добавьте локальный `observability/targets/models.json`. Prometheus обнаруживает новые файлы без рестарта:

```json
[
  {"targets": ["model-host:8080"], "labels": {"metrics_job": "llm"}},
  {"targets": ["model-host:8081"], "labels": {"metrics_job": "embedder"}},
  {"targets": ["model-host:8083"], "labels": {"metrics_job": "reranker"}},
  {"targets": ["gpu-host:9400"], "labels": {"metrics_job": "gpu"}}
]
```

Включайте только реально доступные цели. У `llama-server` endpoint `/metrics` требует флага `--metrics`. Не публикуйте шлюз и экспортёры в интернет.

### Grafana Alerting

**Alerting → Alert rules → Catix** показывает состояние правил. Отправка уведомлений использует настроенные Contact points и Notification policies. Для Telegram достаточно создать контакт с токеном и chat ID в Grafana — запускать `catix-tgbot` не нужно.

`Catix API HTTP 5xx rate high` срабатывает, когда доля 5xx не ниже 5% при как минимум 20 запросах за последние 10 минут, и это условие держится 2 минуты. Если трафика мало или нет, алерт не срабатывает; сбои сбора метрик покрывает отдельное правило `Prometheus target down`.

GPU-шлюз автоматически регистрирует `/health` целей в `observability/targets/health/`, в том числе `embeddings`, даже если `/metrics` у неё выключен. Для сервера с прямым доступом разместите там JSON, например `[{"targets":["http://model-host:8081/health"],"labels":{"model":"embeddings"}}]`. Проверка: `probe_success{job="model-health"}`. Не добавляйте адреса с токенами или недоверенные URL.

Если Telegram userbot должен быть постоянно онлайн, добавьте `observability/targets/telegram.json` со строкой `[{"targets":["redis-exporter:9121"],"labels":{"metrics_job":"redis-heartbeat"}}]`. Проверьте `redis_up{job="redis-heartbeat"}` и `redis_key_size{job="redis-heartbeat",key="catix:userbot:online"}`. Без файла это правило не контролирует userbot.

### PostgreSQL

Создайте роль `postgres_metrics` с `LOGIN`, доступом `CONNECT` к базе `ctx` и членством в `pg_monitor`. Для алерта очереди выдайте ей только `GRANT SELECT ON public.embedding_queue TO postgres_metrics;` из таблиц Catix. Задайте пароль через `\password postgres_metrics` в psql. Сохраните тот же пароль в `secrets/postgres-metrics-password` или укажите абсолютный путь через `POSTGRES_METRICS_PASSWORD_FILE`. В rootful Docker файл должен читаться UID 65534 (режим `0600`).

Запустите `docker compose --profile postgres-metrics up -d postgres-exporter` (в production добавьте `-f docker-compose.prod.yml`). Зарегистрируйте его локальным `observability/targets/postgres.json`:

```json
[{"targets": ["postgres-exporter:9187"], "labels": {"metrics_job": "postgres"}}]
```

## БД и данные
```bash
dc exec db psql -U ctx -d ctx                      # psql
dc exec db psql -U ctx -d ctx -c '\dt'             # таблицы
dc exec db psql -U ctx -d ctx -c "SELECT status, count(*) FROM image_queue GROUP BY status;"
dc exec redis redis-cli                            # Redis
```
- Резервная копия: ночной таймер `catix-backup.timer` (systemd --user, 03:00 MSK, `Persistent`) запускает `scripts/backup.sh ~/backups/catix`, хранит 5 последних дампов `catix-*.sql.gz`. Том Tempo в дамп не входит.
  ```bash
  systemctl --user list-timers catix-backup.timer    # когда следующий
  systemctl --user start catix-backup.service        # снять дамп сейчас
  journalctl --user -u catix-backup -n 20            # результат
  ls -lh ~/backups/catix
  ```
  Юниты: `~/.config/systemd/user/catix-backup.{service,timer}`. Копия лежит на том же диске, что и БД: периодически копируйте её на другую машину. Восстановление: `gunzip -c файл.sql.gz | dc exec -T db psql -U ctx -d ctx`.
  Перед следующим запуском закройте доступ к существующим копиям: `chmod 700 ~/backups/catix` и `find ~/backups/catix -maxdepth 1 -type f -name 'catix-*.sql.gz' -exec chmod 600 {} +`. Проверьте также старый каталог `backups/` в репозитории и копии на других машинах. Закройте к ним доступ и перенесите нужные дампы из репозитория. Если дампы могли читать посторонние, отзовите скомпрометированные ключи подписок на календари.
- Обход источника сразу: `dc run --rm docs catix-docs run --source new-pages` (источники: `eduwiki`, `new-pages`, `sites`, `files`).
- Входы в аккаунты (разово, сессии в томе `catix_data`): `dc run --rm userbot catix-tguserbot login`; MAX: `dc stop maxuserbot && dc run --rm maxuserbot catix-maxuserbot login`.
- Telegram недоступен с сервера: `PROXY` в `.env` (см. `DEPLOY.md`, раздел 4).

## Быстрая диагностика
| симптом | куда смотреть |
| --- | --- |
| сайт не отвечает/ошибки | `dc ps`, `dc logs api`, `curl -fsS http://127.0.0.1:8004/.well-known/oauth-authorization-server` на хосте |
| ответы не приходят/тормозят | `systemctl --user status catix-llm`, `journalctl --user -u catix-llm`, `nvidia-smi`, трейс в Grafana Explore |
| поиск без результатов | `catix-llm`/`catix-embedder`/`catix-reranker`, `dc exec docs catix-docs status` |
| скан/OCR не разбирается | `catix-ocr`, очередь `image_queue`, `dc logs docs` |
| нет новых сообщений из чатов | `dc logs userbot maxuserbot`, вкладка чатов в админке |
| `Connection refused` к моделям из контейнера | `*_ROUTE` в `.env` должны быть `http://10.1.1.27:<порт>/v1`, не `localhost` |
