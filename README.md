# gt-agents — универсальный GitOps-репозиторий AI-агентов

**Принцип:** 1 подпапка в `agents/<name>/` = 1 изолированный Docker-контейнер `gt-agent-<name>`, подключённый к внутренним сетям MCP-серверов (`gt-mcp-internal`, `onec-vecgraph_default`), с секретами из SOPS (`pgp` + `age`) и автоматическим деплоем после merge в `main`.

## Структура репозитория

- **[`AGENTS.md`](AGENTS.md)** — короткий регламент и чек-лист для создания агентов с помощью LLM (Claude Code / Codex / DSH).
- **[`docs/INFRA-CATALOG.md`](docs/INFRA-CATALOG.md)** — живой каталог сетей, URL LLM-шлюзов, MCP-серверов и точных имён их инструментов на `agent-sandbox-host`.
- **[`docs/HOWTO-CREATE-AGENT.md`](docs/HOWTO-CREATE-AGENT.md)** — подробная пошаговая инструкция: как создать агента (`gt-agent init`, без кода и с `graph.py` через `ctx.run_llm`), подключить MCP и зашифровать секреты в SOPS.
- [`docs/SPEC.md`](docs/SPEC.md) и [`docs/agent.schema.json`](docs/agent.schema.json) — спецификация и строгая JSON Schema для `agent.yaml`.
- [`platform/`](platform/) — единый базовый образ `gt-agent-runtime:latest` (Pydantic AI, LangGraph, MCP-клиент с `allowed_tools`-фильтром, встроенный планировщик/watcher/webhook, `/healthz`, `SIGTERM` idle-drain).
- [`deployer/`](deployer/) — GitOps-контроллер (`reconciler.py` + `deploy-cron.sh`): следит за `origin/main`, собирает тонкий образ на изменённую папку, расшифровывает `secrets.enc.yaml` через `sops -d` на хосте (вне образа!), прогоняет `doctor`, пересоздаёт контейнер с graceful drain и откатывается при падении healthcheck.
- [`agents/bug-triage-demo/`](agents/bug-triage-demo/) — пример **Уровня 1** (100% декларативный агент: только YAML + Markdown + JSON Schema).
- [`agents/code-review-demo/`](agents/code-review-demo/) — пример **Уровня 2** (гибрид: YAML-паспорт + многофазный `graph.py`).
- [`.gitlab-ci.yml`](.gitlab-ci.yml), [`CODEOWNERS`](CODEOWNERS), [`.sops.yaml`](.sops.yaml) — контур доверенного круга, CI-валидации и шифрования секретов.

## Быстрый старт нового агента

```bash
# Сгенерировать готовый валидный каркас агента (declarative или graph)
PYTHONPATH=platform python -m gt_agent_runtime.cli init my-agent --kind graph
```

## Быстрая проверка локально

```bash
# 1. Валидация всех агентов (то же самое запускается в GitLab CI)
PYTHONPATH=platform python -m gt_agent_runtime.cli validate-all --agents-dir agents

# 2. Offline-прогон декларативного и гибридного агентов в dry-run
PYTHONPATH=platform python -m gt_agent_runtime.cli run-once --agent-dir agents/bug-triage-demo --dry-run
PYTHONPATH=platform python -m gt_agent_runtime.cli run-once --agent-dir agents/code-review-demo --dry-run

# 3. План деплоя (dry-run reconciler)
PYTHONPATH=platform:deployer python deployer/reconciler.py --plan

# 4. Все автотесты
pytest -q
```

## Развёртывание на песочнице `agent-sandbox-host` (активно)

1. Используются существующие внутренние сети `gt-mcp-internal` и `onec-vecgraph_default` (см. [`docs/INFRA-CATALOG.md`](docs/INFRA-CATALOG.md)).
2. Базовый образ `gt-agent-runtime:latest` собирается автоматически из `platform/`.
3. Приватный ключ `age` лежит в `~/.config/sops/age/gt-agents-sandbox.txt` (`chmod 600`), а `deployer/deploy-cron.sh` запускается по cron каждые 2 минуты.

## Путь миграции в Docker Swarm / Kubernetes (Этап 2)

Папки `agents/<name>/`, формат `agent.yaml`, `secrets.enc.yaml` и базовый образ `gt-agent-runtime` **не меняются**.
Меняется только транспортный слой в `deployer/`:
- **Docker Swarm:** вместо `docker run` контроллер генерирует `docker-compose.stack.yml` и вызывает `docker stack deploy` (с Docker Secrets).
- **Kubernetes + ArgoCD:** CI пушит тонкий образ `gt-agent-<name>:<sha>` в GitLab Registry и обновляет Helm/Kustomize `Deployment` (с `SOPS` через `ksops` или `ExternalSecrets`), а ArgoCD синхронизирует кластер.
