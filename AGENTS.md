# AGENTS.md — инструкция для ИИ-агентов разработки (`gt-agents`)

Этот репозиторий — GitOps-платформа AI-агентов Организации: **1 папка `agents/<name>/` = 1 изолированный Docker-контейнер `gt-agent-<name>`** (автодеплой после merge в `main`).

## Что прочитать перед созданием или правкой агента

1. **[`docs/INFRA-CATALOG.md`](docs/INFRA-CATALOG.md)** — **обязательно!** Точные имена живых Docker-сетей (`gt-mcp-internal`, `onec-vecgraph_default`), реальные URL LLM-шлюзов и MCP-серверов, а также точные названия их инструментов для `allowed_tools`. **Запрещено придумывать сети, URL и имена тулов по памяти.**
2. **[`docs/agent.schema.json`](docs/agent.schema.json)** и **[`docs/SPEC.md`](docs/SPEC.md)** — строгая JSON Schema для `agent.yaml` (`extra="forbid"` — любое несуществующее поле уронит CI).
3. **[`docs/HOWTO-CREATE-AGENT.md`](docs/HOWTO-CREATE-AGENT.md)** — шаблоны `agent.yaml` и `graph.py`.

## Как выбрать `runtime.kind` (важная граница!)

- **`kind: declarative`** (без Python): используйте, когда вход приходит по `POST /run` (webhook / A2A) или нужен один вызов LLM с read-only MCP-инструментами и строгим JSON-ответом по `schema.json`. *Внимание:* `declarative` **не выполняет сам по себе** кастомный опрос JQL из `select` и рендер шаблонов `actions` — секции `select`/`actions`/`extra` это только типизированный конфиг (`ctx.spec.select` / `ctx.spec.actions`) для вашего кода.
- **`kind: graph`** (`entrypoint: "graph.py:run_pipeline"`): используйте **всегда**, когда нужен периодический опрос очереди Трекера/Git, скачивание вложений (`ctx.attachments`), многофазный анализ с чекпоинтами (`ctx.checkpoints.run_step(...)`), вызов LLM через **`ctx.run_llm(...)`** и детерминированная публикация результата через `ctx.store.enqueue_outbox(...)`.

## Алгоритм создания нового агента без ошибок

1. **Сгенерируйте валидный каркас CLI-командой (не копируйте файлы вручную):**
   ```bash
   PYTHONPATH=platform python -m gt_agent_runtime.cli init <agent-name> --kind graph
   # или --kind declarative
   ```
2. **Настройте `agents/<agent-name>/agent.yaml`:**
   - Сверьте `mcp.networks`, `mcp.servers[].url`, `allowed_tools` и `llm.base_url` по [`docs/INFRA-CATALOG.md`](docs/INFRA-CATALOG.md).
   - Оставьте `mode_live: false` на время разработки/проверки; выставьте `enabled: true`, только когда агент должен подняться контейнером на песочнице.
   - **Никаких секретов в `agent.yaml`!** В `agent.yaml` пишутся только имена ключей `UPPER_SNAKE_CASE`, а сами значения шифруются через SOPS в `agents/<agent-name>/secrets.enc.yaml`.
3. **Заложите логику:**
   - Правила предметной области выносите в `rules/*.md` (их хэш автоматически идёт в `rules_sha256` и журнал прогонов).
   - В `graph.py` не создавайте вручную `OpenAIProvider`/`Agent` — вызывайте готовый метод ядра **`ctx.run_llm(prompt, output_type=MyPydanticModel)`**: он сам применит лимиты `agent.yaml`, обрезку ответов MCP до 64k, сжатие контекста, JSONL-трейс и подсчёт `cost_usd`.
   - Дорогие шаги оборачивайте в `ctx.checkpoints.run_step(run_key, "step_name", lambda: ...)`.
   - Обязательно обрабатывайте ветку `if ctx.dry_run:` без платных вызовов и без внешних записей.
   - Внешние публикации отправляйте через `ctx.store.enqueue_outbox(...)` с `idempotency_key`.
4. **Обязательная проверка перед коммитом / MR (все 4 команды должны пройти с кодом 0):**
   ```bash
   PYTHONPATH=platform python -m gt_agent_runtime.cli validate --agent-dir agents/<agent-name>
   PYTHONPATH=platform python -m gt_agent_runtime.cli doctor --agent-dir agents/<agent-name>
   PYTHONPATH=platform python -m gt_agent_runtime.cli run-once --agent-dir agents/<agent-name> --dry-run
   PYTHONPATH=platform:deployer pytest -q
   ```

## Границы изменения репозитория

- Создавать нового агента = менять файлы **только внутри `agents/<agent-name>/`** (и при необходимости добавлять его unit-тест в `tests/`).
- Не менять `platform/`, `deployer/`, `.sops.yaml`, `CODEOWNERS` и `.gitlab-ci.yml` без явного поручения владельца платформы.
- При любом изменении `platform/gt_agent_runtime/schema.py` обязательно перегенерировать `docs/agent.schema.json`:
  ```bash
  PYTHONPATH=platform python -m gt_agent_runtime.cli export-schema > docs/agent.schema.json
  ```
