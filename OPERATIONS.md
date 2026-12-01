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
`db`, `redis`, `migrate` (разово), `mcp`, `api` (порт 8004), `tgbot`, `userbot`, `maxuserbot`, `worker`, `docs`, `phoenix` (127.0.0.1:6006).
```bash
dc ps                          # состояние
dc restart api                 # перезапуск
dc up -d --force-recreate worker tgbot   # после правки .env
dc exec worker catix-db status           # состояние БД/очередей
dc exec docs catix-docs status           # документы, куски, векторы, очередь
```

## Логи
```bash
dc logs -f --tail=200 api       # или tgbot, userbot, maxuserbot, worker, docs, mcp, phoenix, db
dc logs --since 1h worker | grep -i error
```

## Деплой
- Автоматического деплоя нет, только вручную:
```bash
cd ~/workspace/search
git pull
dc up -d --build               # схема БД применяется сервисом migrate
dc ps && dc logs --tail=50 api
```
- Откат: `git checkout <коммит>` и `dc up -d --build`.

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
Стек стартует при загрузке (`Linger=yes`, `enable` для таргета). Порядок: embedder → reranker → llm → ocr; модель грузится минуты, сразу после рестарта `/health` может не отвечать. Воркер раз в минуту проверяет `/health` моделей и шлёт алерт админам в Telegram.

## Админка
Сайт, `/search/admin` (чаты и источники, топики, Admins, Proposals, MAX). Первый админ: `ADMIN_INNOHASSLE_IDS` в `.env`; остальных добавляют на вкладке Admins по InNoHassle id. Алерты уходят на `ADMIN_TELEGRAM_IDS`.

## Phoenix (трейсы агента)
Порт только на localhost сервера. Со своей машины:
```bash
ssh -N -L 6006:localhost:6006 inh-compute     # затем http://localhost:6006, проект catix
```
Трейсы и 👍/👎 лежат в той же Postgres, схема `phoenix`; хранятся 30 дней (`PHOENIX_RETENTION_DAYS`). Лог: `dc logs -f phoenix`. В логе `tgbot` при старте: `phoenix tracing on`.

## БД и данные
```bash
dc exec db psql -U ctx -d ctx                      # psql
dc exec db psql -U ctx -d ctx -c '\dt'             # таблицы
dc exec db psql -U ctx -d ctx -c "SELECT status, count(*) FROM image_queue GROUP BY status;"
dc exec redis redis-cli                            # Redis
```
- Резервная копия: ночной таймер `catix-backup.timer` (systemd --user, 03:00 MSK, `Persistent`) запускает `scripts/backup.sh ~/backups/catix`, хранит 5 последних дампов `catix-*.sql.gz`. БД ~12 ГБ (с трейсами Phoenix), дамп идёт минуты.
  ```bash
  systemctl --user list-timers catix-backup.timer    # когда следующий
  systemctl --user start catix-backup.service        # снять дамп сейчас
  journalctl --user -u catix-backup -n 20            # результат
  ls -lh ~/backups/catix
  ```
  Юниты: `~/.config/systemd/user/catix-backup.{service,timer}`. Копия лежит на том же диске, что и БД: периодически копируйте её на другую машину. Восстановление: `gunzip -c файл.sql.gz | dc exec -T db psql -U ctx -d ctx`.
- Обход источника сразу: `dc run --rm docs catix-docs run --source new-pages` (источники: `eduwiki`, `new-pages`, `sites`, `files`).
- Входы в аккаунты (разово, сессии в томе `catix_data`): `dc run --rm userbot catix-tguserbot login`; MAX: `dc stop maxuserbot && dc run --rm maxuserbot catix-maxuserbot login`.
- Telegram недоступен с сервера: `TG_PROXY` в `.env` (см. `DEPLOY.md`, раздел 4).

## Быстрая диагностика
| симптом | куда смотреть |
| --- | --- |
| сайт не отвечает/ошибки | `dc ps`, `dc logs api`, `curl -s localhost:8004/health` |
| ответы не приходят/тормозят | `systemctl --user status catix-llm`, `journalctl --user -u catix-llm`, `nvidia-smi`, трейс в Phoenix |
| поиск без результатов | `catix-llm`/`catix-embedder`/`catix-reranker`, `dc exec docs catix-docs status` |
| скан/OCR не разбирается | `catix-ocr`, очередь `image_queue`, `dc logs docs` |
| нет новых сообщений из чатов | `dc logs userbot maxuserbot`, вкладка чатов в админке |
| `Connection refused` к моделям из контейнера | `*_ROUTE` в `.env` должны быть `http://10.1.1.27:<порт>/v1`, не `localhost` |
