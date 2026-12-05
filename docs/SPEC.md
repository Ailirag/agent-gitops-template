# Спецификация `agent.yaml` (schema_version: 1)

Каждый агент в репозитории `gt-agents` живёт в отдельной папке `agents/<agent-name>/` и разворачивается как **отдельный изолированный Docker-контейнер** `gt-agent-<agent-name>`.

## Структура папки агента

```text
agents/<name>/
  agent.yaml              # обязательный открытый паспорт агента (валидируется в CI)
  secrets.enc.yaml        # опциональные секреты, зашифрованные SOPS + age (вне образа!)
  prompt.md               # системный промпт (обязателен для kind: declarative)
  schema.json             # JSON Schema строгого вывода модели (опционально, рекомендуется)
  rules/                  # *.md файлы правил (сортируются по имени, хэш идёт в provenance)
  templates/              # *.md шаблоны отчётов/комментариев
  graph.py                # опциональный Python-модуль (обязателен для kind: graph)
  requirements.txt        # опциональные доп. зависимости поверх gt-agent-runtime
```

## Поля `agent.yaml`

### 1. Метаданные
- `schema_version` (`1`, int, обязательно) — версия контракта.
- `name` (`^[a-z0-9][a-z0-9-]{1,48}$`, обязательно) — имя агента; должно совпадать с именем папки `agents/<name>/`.
- `description` (str) — краткое назначение.
- `owner` (str) — ответственный/команда.
- `enabled` (`true | false`, по умолчанию `true`) — при `false` контроллер аккуратно останавливает и удаляет контейнер.
- `mode_live` (`false | true`, по умолчанию `false`) — защита от случайных записей: для реальной публикации требуется `mode_live: true`.

### 2. `runtime` — как работает контейнер
- `kind`:
  - `declarative` — однопроходный агент, описанный `agent.yaml` + `prompt.md` + `rules/` + `schema.json` + `templates/`.
  - `graph` — гибридный агент со своей многофазной логикой (`entrypoint: "graph.py:build"`).
- `entrypoint` (str, обязательно для `kind: graph`) — путь к фабрике графа/пайплайна внутри папки агента.
- `mode`:
  - `schedule` — встроенный планировщик внутри контейнера по `schedule` (cron-выражение, `max_concurrent: 1`).
  - `watcher` — постоянный цикл поллинга (`poll_interval_s`).
  - `webhook` — HTTP-сервер на порту `8080` (`POST /run`, `GET /healthz`).
- `schedule` (str, обязательно для `mode: schedule`) — 5-польное cron-выражение (например, `"*/15 * * * *"`).
- `poll_interval_s` (int, для `mode: watcher`, по умолчанию `30`).
- `drain_timeout_s` (int, по умолчанию `1800`) — сколько секунд деплоер ждёт завершения текущего прогона после `SIGTERM` перед перезапуском контейнера.
- `resources`:
  - `cpus` (str, по умолчанию `"1.0"`), `memory` (str, по умолчанию `"1g"`).
- `read_only_mounts` (list[str], опционально) — **только логические алиасы** из белого списка хоста (например, `["storesync-ut-prod"]`). Произвольные пути хоста запрещены схемой.

### 3. `llm` — модель и жёсткие лимиты (обязательно)
- `base_url` (str) — OpenAI-compatible endpoint (например, `http://gt-llm-gateway:8060/v1`).
- `model` (str) — идентификатор модели.
- `api_key_secret` (str) — имя ключа в `secrets.enc.yaml` (значение никогда не пишется в `agent.yaml`).
- `limits` (обязательно — защищает от бесконечных циклов и перерасхода):
  - `max_cost_usd` (float, > 0, <= 100) — потолок стоимости одного прогона
  - `max_daily_cost_usd` (float, по умолчанию `200.0`) — суточный потолок расходов агента
  - `max_total_tokens` (int, > 0)
  - `max_output_tokens` (int, по умолчанию `16000`)
  - `output_retries` (int, по умолчанию `3`) — число попыток исправить JSON по `schema.json`
  - `max_requests` (int, по умолчанию `60`)
  - `max_tool_calls` (int, по умолчанию `80`)
  - `max_tool_result_chars` (int, по умолчанию `64000`)
  - `max_context_chars` (int, по умолчанию `400000`) — порог автосжатия старых ответов инструментов
  - `keep_recent_messages` (int, по умолчанию `8`)
  - `timeout_s` (int, по умолчанию `1800`)
- `input_price_per_million` / `output_price_per_million` (float, опционально) — явный тариф модели в USD/1M токенов (иначе берётся из встроенного справочника платформы).

### 4. `mcp` — подключение к соседним Docker-контейнерам
- `networks` (list[str], по умолчанию `["gt-mcp-internal"]`; на песочнице обычно `["gt-mcp-internal", "onec-vecgraph_default"]` — см. [`INFRA-CATALOG.md`](INFRA-CATALOG.md)) — внутренние Docker-сети, к которым подключается контейнер.
- `servers` (list):
  - `name` (str) — логическое имя сервера.
  - `url` (str) — внутренний адрес контейнера (например, `http://onec_lite:8010/mcp`).
  - `transport` (`streamable-http | sse | stdio`, по умолчанию `streamable-http`).
  - `token_secret` (str, опционально) — имя секрета из `secrets.enc.yaml` для заголовка `Authorization: Bearer ...`.
  - `allowed_tools` (list[str], обязательно, непустой) — строгий белый список инструментов.
  - `allow_write_tools` (`false | true`, по умолчанию `false`) — **security gate**: если среди `allowed_tools` встречается имя с write-префиксом (`create_`, `update_`, `delete_`, `write_`, `transition_`, `post_`, `put_`, `patch_`), валидатор отклоняет конфиг, пока явно не указано `allow_write_tools: true`.

### 5. `guard` — детерминированные ограничения публикации
- `from_status` (str, опционально) — ожидаемый статус задачи перед публикацией.
- `allowed_transitions` (list[str], по умолчанию `[]`) — разрешённые переходы статуса.
- `progress_tag` (str, опционально) — тег блокировки задачи на время разбора.
- `result_tags` (list[str], по умолчанию `[]`) — закрытый список разрешённых итоговых тегов.
- `subtask_queues` (list[str], по умолчанию `[]`) — разрешённые очереди для создания отчётов.

### 6. `attachments`, `outbox` и `always_on` — полное ядро v0.5

- **`attachments`** (конвейер вложений `/data/attachments/`):
  - `max_files` (`30`), `max_file_mb` (`25`), `max_image_side` (`4096` — авто-ресайз картинок с сохранением пропорций), `keep_days` (`7`). Считает `SHA-256` исходника и извлекает UTF-8 текст/таблицы из `.docx`, `.xlsx`, `.eml`, `.zip`.
- **`outbox`** (фоновый диспетчер исходящих сообщений):
  - `enabled` (`true`), `max_attempts` (`5`), `base_backoff_s` (`30`), `quiet_hours` (например, `"21:00-09:00"` с `quiet_tz_offset_hours: 3` МСК — несрочные сообщения ждут утра, `priority: "critical"` уходит сразу), секреты `telegram_bot_token_secret`, `tracker_token_secret`, `wiki_token_secret` (поддерживает `if_match` manual-edit guard).
- **`always_on`** (примитивы долгоживущего агента):
  - **Event Inbox + Сессии:** `coalesce_window_s` (склейка быстрых сообщений подряд по одному `thread_id`), `max_thread_messages` (`40` — история диалога по задаче).
  - **Timers, Deferred Approvals, File Memory:** `memory_enabled` (`false` по умолчанию), `memory_ephemeral_ttl_days` (`14`), `approval_required_actions`.
  - **Circuit Breaker + Алерты:** `circuit_breaker_failures` (`5`), `circuit_breaker_cooldown_s` (`900`), `alert_channel` / `alert_target` (однократный критический алерт при `auth_error`, превышении бюджета или серии сбоев; ручной сброс — `POST /circuit/reset`).
  - **Step Checkpoints, JSONL Traces & Replay:** `trace_enabled` (`true`), `trace_keep_days` (`14`), локальный повтор — `gt-agent replay --trace-file ...`.
  - **Agent-to-Agent (A2A):** `allowed_peer_agents` — белый список соседних агентов, которым разрешено делегировать подзадачи через `ctx.a2a.delegate(...)`.

### 7. `prompt_file`, `schema_file`, `rules_dir`, `templates_dir` и секции данных (`select`, `actions`, `extra`)
- `prompt_file`, `schema_file`, `rules_dir` обрабатываются ядром автоматически: системный промпт склеивается с `rules/*.md` (хэш идёт в `rules_sha256`), а при `kind: declarative` модель обязана вернуть JSON строго по `schema_file`.
- **Важно:** `select`, `actions`, `extra` и `templates_dir` — это произвольные типизированные данные конфигурации агента (доступные в `ctx.spec.select`, `ctx.spec.actions`, `ctx.spec.extra`). Ядро `kind: declarative` **не выполняет** автоматический поллинг Трекера по `select.query` — если агенту нужно самому искать задачи в очереди, качать вложения и публиковать отчёт в `Outbox`, используйте `kind: graph` (`graph.py`).

## Правила безопасности (проверяются в CI и перед деплоем)
1. Никаких открытых токенов/паролей в `agent.yaml` (подозрительные поля и значения отклоняются).
2. Никаких произвольных bind-mount путей (`/` или `..` в `read_only_mounts` запрещены).
3. Обязательные лимиты `llm.limits` (`max_cost_usd`, `max_total_tokens`, `timeout_s`).
4. Явный `allowed_tools` на каждый MCP-сервер + защита от случайных write-инструментов.
5. `secrets.enc.yaml` расшифровывается только на хосте деплоя в момент старта контейнера и монтируется с правами `0600` — в Docker-образ секреты не попадают.
