# Инструкция: как создать нового агента и заложить свою логику

Этот репозиторий работает по принципу **GitOps: 1 папка в `agents/<имя>/` = 1 отдельный Docker-контейнер `gt-agent-<имя>`**.
После Merge Request в `main` (с аппрувом из `CODEOWNERS` и зелёным CI) автодеплой сам соберёт тонкий образ, расшифрует секреты из SOPS, проверит `doctor`, аккуратно перезапустит контейнер и подключит его к сетям MCP-серверов (`gt-mcp-internal`, `onec-vecgraph_default` — полный перечень см. в [`INFRA-CATALOG.md`](INFRA-CATALOG.md)).

---

## 1. Выберите уровень агента и сгенерируйте каркас

| Уровень | Когда использовать | Что нужно написать |
|---|---|---|
| **Уровень 1 — Декларативный** (`kind: declarative`) | Реактивные однопроходные вызовы (например, по `POST /run` webhook или A2A): получить вход → сходить в read-only MCP → вернуть строгий JSON по `schema.json` | **0 строк Python.** Только `agent.yaml`, `prompt.md`, `rules/*.md`, `schema.json`. *Важно:* `declarative` сам не опрашивает JQL Трекера по расписанию — для поллинга очередей и публикации в `Outbox` берите Уровень 2 (`graph`). |
| **Уровень 2 — Гибридный** (`kind: graph`) | Опрос очередей Трекера/Git по расписанию, скачивание вложений, многофазные пайплайны с чекпоинтами (`code-review`, `release-assurance`, `bug-triage`), публикация через `Outbox` | `agent.yaml` + компактный `graph.py` с вызовом `ctx.run_llm(...)` (+ опциональный `requirements.txt`). Пример: [`agents/code-review-demo/`](../agents/code-review-demo/) |

Создайте каркас одной командой (гарантирует валидную схему и актуальные адреса песочницы):

```bash
PYTHONPATH=platform python -m gt_agent_runtime.cli init my-checker --kind declarative
# или для агента со своей логикой опроса/публикации:
PYTHONPATH=platform python -m gt_agent_runtime.cli init my-reviewer --kind graph
```

> **Главное правило архитектуры:** LLM-модель получает только **read-only инструменты** и возвращает структурированный результат. Любые записи (комментарии, смена статусов, публикация в Вики, рассылки) выполняет детерминированный код с проверкой `guard`.

---

## 2. Пошаговое создание агента Уровня 1 (без Python)

### Шаг 1. Создайте папку агента
Имя папки должно быть в нижнем регистре с дефисами (`^[a-z0-9][a-z0-9-]{1,48}$`) и **точно совпадать** с полем `name` в `agent.yaml`:

```text
agents/my-checker/
  agent.yaml              # обязательный паспорт агента
  secrets.enc.yaml        # зашифрованные SOPS секреты (опционально)
  prompt.md               # системный промпт
  schema.json             # JSON Schema вывода модели (рекомендуется)
  rules/                  # правила проверки (склеиваются по алфавиту)
    00-general.md
    10-domain.md
  templates/              # шаблоны отчётов/комментариев
    report.md
```

### Шаг 2. Заполните `agent.yaml`

Начинайте с `mode_live: false` — в этом режиме агент работает в `dry-run` (не делает внешних записей). Переключайте на `true` только после проверки на реальных данных.

```yaml
schema_version: 1
name: my-checker
description: Проверка заявок по регламенту X
owner: team-1c
enabled: true
mode_live: false            # сначала false (dry-run), после приёмки — true

runtime:
  kind: declarative
  mode: schedule            # schedule | watcher | webhook
  schedule: "*/15 * * * *"  # раз в 15 минут (внутри контейнера, без хостового cron)
  drain_timeout_s: 600      # сколько секунд ждать завершения текущего прогона при обновлении
  resources:
    cpus: "1.0"
    memory: "1g"

llm:
  base_url: "http://gt-llm-gateway:8060/v1"
  model: "deepseek-v4.1-flash"
  api_key_secret: "LLM_GATEWAY_KEY"   # ТОЛЬКО имя ключа из secrets.enc.yaml!
  limits:                             # обязательные предохранители бюджета
    max_cost_usd: 15.0
    max_total_tokens: 5000000
    max_output_tokens: 16000
    max_requests: 60
    max_tool_calls: 80
    max_tool_result_chars: 64000
    timeout_s: 1800

mcp:
  networks: ["gt-mcp-internal", "onec-vecgraph_default"]  # см. docs/INFRA-CATALOG.md
  servers:
    - name: yandex-tracker
      url: "http://yandex-tracker-mcp-read:8044/mcp"
      token_secret: "TRACKER_MCP_TOKEN"
      allowed_tools:                  # строгий белый список инструментов
        - issue_get
        - issue_get_comments
        - issues_find
    - name: onec-lite
      url: "http://onec_lite:8010/mcp"
      allowed_tools:
        - list_workspaces
        - fts_search
        - read_routine

guard:
  from_status: "open"
  allowed_transitions: []             # пусто = агент не двигает статус задачи
  progress_tag: "ии-проверка-my"
  result_tags: ["ИИ_проверено"]

prompt_file: "prompt.md"
schema_file: "schema.json"
rules_dir: "rules"
templates_dir: "templates"
```

### Шаг 3. Напишите `prompt.md`, `rules/*.md` и `schema.json`
- В `prompt.md` опишите роль, порядок действий и формат результата.
- Бизнес-правила выносите в `rules/00-*.md`, `rules/10-*.md` и т.д. — платформа автоматически приклеивает их к системному промпту в алфавитном порядке и считает `rules_sha256` (попадает в журнал прогонов, чтобы любой прошлый ответ можно было объяснить).
- Аналитики и тимлиды могут править файлы в `rules/` отдельным MR без участия разработчиков платформы.

### Шаг 4. Добавьте секреты через SOPS + age

Никогда не пишите токены в `agent.yaml` и не коммитьте открытый `secrets.yaml`!

0. **Один раз на рабочей станции** импортируйте корпоративные публичные GPG-ключи из `.sops-pub-keys/` (из репозитория RabbitMQ):
   ```bash
   gpg --import .sops-pub-keys/*.gpg .sops-pub-keys/*.asc
   ```
1. Создайте файл `agents/my-checker/secrets.enc.yaml`:
   ```yaml
   LLM_GATEWAY_KEY: "ваш-ключ-шлюза"
   TRACKER_MCP_TOKEN: "ваш-токен-mcp"
   ```
2. Зашифруйте его на месте по правилам [`.sops.yaml`](../.sops.yaml):
   ```bash
   sops -e -i agents/my-checker/secrets.enc.yaml
   ```
3. Убедитесь, что внутри появились `ENC[AES256_GCM,...]` и блок `sops:`. Теперь файл безопасно коммитить в Git.
4. Для редактирования существующих секретов:
   ```bash
   sops agents/my-checker/secrets.enc.yaml
   ```

> В Docker-образ `secrets.enc.yaml` **не попадает**. Деплоер расшифровывает его на целевом хосте и монтирует внутрь контейнера по пути `/run/secrets/agent.yaml` (права `0600`, read-only).

---

## 3. Как заложить свою Python-логику (Уровень 2: `graph.py`)

Если одного вызова LLM недостаточно (нужно сначала выкачать Git-дифф, собрать вложения, прогнать 2–3 фазы LLM с независимой проверкой находок, сходить в SQL/REST API или сохранить состояние в SQLite), переключите агент на `kind: graph`.

### Шаг 1. Укажите точку входа в `agent.yaml`

```yaml
runtime:
  kind: graph
  entrypoint: "graph.py:run_pipeline"   # файл и функция внутри папки агента
  mode: schedule                        # или watcher / webhook
  schedule: "*/10 * * * *"
  read_only_mounts:                     # опционально: только алиасы из allowlist хоста
    - storesync-ut-prod
```

Если нужны дополнительные библиотеки сверх базового образа (`pydantic-ai`, `langgraph`, `httpx`, `pydantic`, `pyyaml` уже установлены), просто положите рядом `agents/<имя>/requirements.txt` — сборщик автоматически доустановит их в тонкий образ агента.

### Шаг 2. Что платформа передаёт в `ctx: RunContext`

Ваша функция принимает `ctx: RunContext` из `gt_agent_runtime.engine`:
- `ctx.spec` — провалидированный объект `AgentSpec` (все поля вашего `agent.yaml`, включая `ctx.spec.llm`, `ctx.spec.guard`, `ctx.spec.select`, `ctx.spec.extra`).
- `ctx.secrets.get("KEY_NAME")` — безопасное чтение расшифрованных секретов из SOPS (в логах/repr значения скрыты).
- `ctx.mcp_servers` — уже подготовленный список `ResolvedMCPServer` с URL, Bearer-заголовками и `allowed_tools`.
- `ctx.system_prompt` и `ctx.rules_sha256` — собранный промпт + правила и их SHA-256 хэш.
- `ctx.dry_run` — `True`, если агент запущен с `--dry-run` или в `agent.yaml` стоит `mode_live: false`. **Всегда проверяйте `ctx.dry_run` перед любой записью во внешние системы!**
- `ctx.payload` — JSON-тело запроса (если `mode: webhook` и пришёл `POST /run`).
- `ctx.event` — текущее событие из `EventInbox` (`kind`: `schedule` | `watch` | `webhook` | `timer` | `approval_resolved`).
- `ctx.store` (`AlwaysOnStore`) — встроенный SDK для **Event Inbox**, **Timers** (`schedule_timer`), **Outbox** (`enqueue_outbox` с `idempotency_key`) и **Deferred Approvals** (`request_approval` — пауза до `POST /approvals/<id>`).
- `ctx.memory` (`AgentMemory` | `None`) — файловая память в `/data/memory/*.md` (`list_files`, `read`, `write`, `append`, `delete`, `prune_expired`), включается флагом `always_on.memory_enabled: true` (для stateless-чекеров по умолчанию `false`). В промпт подставляется anti-injection политика (`UNTRUSTED WORKING NOTES`) + индекс файлов с `updated` и размером, временные файлы в `tasks/` и `tmp/` автоматически чистятся по TTL, а все изменения логируются событием `memory_updated`.
- `ctx.attachments` (`AttachmentProcessor`) — конвейер вложений (`ingest_bytes(bucket, filename, data)`): считает `SHA-256`, уменьшает картинки `>4096px` с сохранением пропорций и извлекает текст/таблицы из `.docx`, `.xlsx`, `.eml`, `.zip`.
- `ctx.checkpoints` (`CheckpointStore`) — сохранение промежуточных фаз в SQLite (`ctx.checkpoints.run_step(run_key, "phase1", fn)` или `graph.compile(checkpointer=ctx.checkpoints.langgraph_saver())`), чтобы при сетевом сбое на 3-й фазе не платить повторно за фазы 1–2.
- `ctx.a2a` (`A2AClient`) — безопасное делегирование подзадач соседним контейнерам агентов из белого списка `always_on.allowed_peer_agents`.
- `ctx.thread_history` — история сообщений по `thread_id` (с коалесценцией быстрых реплик через `coalesce_window_s`).
- `ctx.trace_file` — путь к JSONL-трейсу текущего запуска (`/data/traces/<agent>/<run>.jsonl`), который можно прогнать локально командой `gt-agent replay --agent-dir ... --trace-file ... --dry-run`.
- Постоянное хранилище контейнера: `/data` (индивидуальный volume для `/data/ledger.db` и `/data/memory/`).
- Read-only зеркала (если указаны в `read_only_mounts`): `/mnt/ro/<alias>`.

### Шаблон A (рекомендуемый): `ctx.run_llm(...)` + SQLite-чекпоинт + `Outbox`

Не нужно вручную создавать `OpenAIProvider`/`Model`/`UsageLimits` — метод **`ctx.run_llm(...)`** автоматически подключает ваши MCP из `agent.yaml` (с фильтрацией `allowed_tools` и обрезкой 64k), сжимает историю контекста, пишет JSONL-трейс и считает `cost_usd` в бюджет!

```python
from __future__ import annotations
from typing import Any
from pydantic import BaseModel
from gt_agent_runtime.engine import RunContext


class ReviewOutput(BaseModel):
    verdict: str
    blockers: list[str]
    summary: str


def run_pipeline(ctx: RunContext) -> dict[str, Any]:
    task_key = str(ctx.payload.get("task_key", "ONE-1"))
    run_key = f"ev:{ctx.event.id}" if ctx.event and ctx.event.id else task_key

    if ctx.dry_run:
        return {"dry_run": True, "task_key": task_key, "rules_sha256": ctx.rules_sha256}

    # 1. Вызов LLM через ядро + мемоизация шага в SQLite (при сбое публикации повтор бесплатен)
    assert ctx.checkpoints is not None
    parsed_dict: dict[str, Any] = ctx.checkpoints.run_step(
        run_key,
        "analyze",
        lambda: ctx.run_llm(
            f"Проверь задачу {task_key} через MCP и верни структурированный вердикт.",
            output_type=ReviewOutput,
        ).model_dump(),
    )

    # 2. Детерминированная отправка отчёта через идемпотентный Outbox
    if ctx.store is not None:
        ctx.store.enqueue_outbox(
            ctx.spec.name,
            channel="tracker_comment",
            target=task_key,
            body={"text": parsed_dict["summary"]},
            idempotency_key=f"{ctx.spec.name}:{task_key}:{ctx.rules_sha256}",
        )
    return parsed_dict
```

### Шаблон B: Многофазный граф на LangGraph (prepare → review → verify → publish)

```python
from __future__ import annotations
from typing import Any, TypedDict
from langgraph.graph import END, START, StateGraph
from gt_agent_runtime.engine import RunContext


class PipelineState(TypedDict):
    task_key: str
    diff: str
    draft_findings: list[str]
    verified_findings: list[str]
    published: bool


def run_pipeline(ctx: RunContext) -> dict[str, Any]:
    def prepare(state: PipelineState) -> dict[str, Any]:
        # Детерминированный сбор контекста (Git diff, ТЗ из Вики) до вызова LLM
        return {"diff": "collected diff..."}

    def primary_review(state: PipelineState) -> dict[str, Any]:
        # Узел 1: вызов Pydantic AI с read-only MCP
        return {"draft_findings": ["Пример замечания"]}

    def verify_findings(state: PipelineState) -> dict[str, Any]:
        # Узел 2: независимая проверка замечаний (снимает ложные срабатывания)
        return {"verified_findings": state["draft_findings"]}

    def publish(state: PipelineState) -> dict[str, Any]:
        if ctx.dry_run:
            return {"published": False}
        # Детерминированная публикация с учётом ctx.spec.guard
        return {"published": True}

    graph = StateGraph(PipelineState)
    graph.add_node("prepare", prepare)
    graph.add_node("primary_review", primary_review)
    graph.add_node("verify_findings", verify_findings)
    graph.add_node("publish", publish)

    graph.add_edge(START, "prepare")
    graph.add_edge("prepare", "primary_review")
    graph.add_edge("primary_review", "verify_findings")
    graph.add_edge("verify_findings", "publish")
    graph.add_edge("publish", END)

    app = graph.compile()
    final_state = app.invoke(
        {
            "task_key": ctx.payload.get("task_key", "DEMO-1"),
            "diff": "",
            "draft_findings": [],
            "verified_findings": [],
            "published": False,
        }
    )
    return dict(final_state)
```

---

## 4. Режимы запуска контейнера

В одном и том же `agent.yaml` можно выбрать любой из трёх режимов:

1. **`mode: schedule`** — встроенный cron внутри контейнера (`schedule: "*/15 * * * *"`). Запуски не накладываются друг на друга.
2. **`mode: watcher`** — непрерывный цикл с паузой `poll_interval_s: 30` (для отслеживания событий, как в `release-assurance`).
3. **`mode: webhook`** — контейнер слушает порт `8080`:
   - `GET /healthz` — статус контейнера, занятость (`busy`), время и итог последнего прогона.
   - `POST /run` — запуск цикла с произвольным JSON-телом (попадает в `ctx.payload`).

При обновлении агента деплоер отправляет контейнеру `SIGTERM`. Раннер перестаёт принимать новые запуски, **дожидается завершения текущего разбора** (до `drain_timeout_s`) и только потом останавливается.

---

## 5. Локальная проверка перед Merge Request

Перед отправкой MR выполните 4 команды из корня репозитория (они полностью offline и не тратят токены):

```bash
# 1. Проверить схему agent.yaml и правила безопасности
PYTHONPATH=platform python -m gt_agent_runtime.cli validate --agent-dir agents/my-checker

# 2. Проверить сборку промпта, импорт graph.py и список нужных секретов
PYTHONPATH=platform python -m gt_agent_runtime.cli doctor --agent-dir agents/my-checker

# 3. Прогнать один цикл в dry-run
PYTHONPATH=platform python -m gt_agent_runtime.cli run-once --agent-dir agents/my-checker --dry-run

# 4. Проверить план деплоя (какой образ и контейнер соберёт reconciler)
PYTHONPATH=platform:deployer python deployer/reconciler.py --plan
```

---

## 6. Как проходит выкладка, обновление и отключение

1. **Создание / обновление:** открываете MR в `main` → CI прогоняет `validate-all` и `pytest` → доверенный ревьюер из `CODEOWNERS` ставит approve и мержит → через 1–2 минуты контроллер собирает новый образ `gt-agent-<name>:<hash>`, прогоняет `doctor`, плавно меняет контейнер и проверяет `/healthz`.
2. **Если новый релиз сломался:** если упал `doctor` или контейнер не стал `healthy`, контроллер **автоматически откатит контейнер на предыдущий рабочий образ**.
3. **Временно выключить агента:** поставьте `enabled: false` в `agent.yaml` → после merge контейнер будет аккуратно остановлен и удалён (данные в `/var/lib/gt-agents/data/<name>` сохранятся).
4. **Удалить агента полностью:** удалите папку `agents/<name>/` в MR → контроллер остановит и удалит контейнер.

---

## 7. Частые причины отказа CI

| Ошибка | Причина и как исправить |
|---|---|
| `write-like tools [...] while allow_write_tools is false` | В `allowed_tools` попал инструмент с префиксом `create_`/`update_`/`delete_`/`write_`/`transition_`. Уберите его (рекомендуется) или, если запись через MCP действительно нужна и согласована, явно укажите `allow_write_tools: true`. |
| `Suspicious inline token ... found in agent.yaml` | В `agent.yaml` случайно вставлен реальный токен. Перенесите его в `secrets.enc.yaml` (через SOPS), а в `agent.yaml` оставьте только имя ключа (`UPPER_SNAKE_CASE`). |
| `Directory name ... must match agent.yaml name` | Имя папки `agents/<foo>` не совпадает с `name:` внутри `agent.yaml`. |
| `read_only_mounts must contain logical aliases only` | Указан путь вроде `/mnt/...` вместо логического алиаса из allowlist хоста (например, `storesync-ut-prod`). |
| `Secrets file ... still contains a 'sops' block` | В контейнер попал нерасшифрованный файл — проверьте `SOPS_AGE_KEY_FILE` на хосте деплоера. |
