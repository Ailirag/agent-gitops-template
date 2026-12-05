# Каталог инфраструктуры окружения (`INFRA-CATALOG.md`)

> Шаблон справочника внутренних Docker-сетей, LLM-шлюза и MCP-серверов вашей инфраструктуры.
> Заполните реальными внутренними адресами вашего Docker/Swarm/K8s контура, чтобы кодинг-LLM не угадывали URL и имена инструментов.

---

## 1. Внутренние Docker-сети

```yaml
mcp:
  networks: ["gt-mcp-internal", "onec-vecgraph_default"]
```

## 2. LLM-шлюзы (OpenAI-compatible)

| Назначение | `llm.base_url` | Примеры `llm.model` | Ключ в `secrets.enc.yaml` |
|---|---|---|---|
| Основной LLM Gateway | `http://gt-llm-gateway:8060/v1` | `deepseek-v4.1-flash`, `qwen3-235b` | `LLM_GATEWAY_KEY` |
| LiteLLM / OpenRouter / vLLM | `http://litellm:4000/v1` | `deepseek-chat`, `claude-sonnet` | `LLM_GATEWAY_KEY` |

## 3. Примеры MCP-серверов (`streamable-http`)

| Имя | Внутренний URL | Примеры read-only `allowed_tools` |
|---|---|---|
| `yandex-tracker` / Issue Tracker | `http://yandex-tracker-mcp-read:8044/mcp` | `issue_get`, `issue_get_comments`, `issues_find` |
| `yandex-wiki` / Knowledge Base | `http://yandex-wiki-mcp-oauth:8022/mcp` | `wiki_get_page`, `wiki_search` |
| `onec-lite` / Code Index MCP | `http://onec_lite:8010/mcp` | `list_workspaces`, `fts_search`, `read_routine`, `read_module` |

## 4. Каналы `Outbox` для детерминированной доставки

- `telegram` — отправка уведомлений ботом (`outbox.telegram_bot_token_secret`) с поддержкой `quiet_hours`.
- `tracker_comment` — публикация комментария в трекер задач (`outbox.tracker_token_secret`).
- `wiki_page` — создание/обновление страницы Вики с `If-Match` защитой (`outbox.wiki_token_secret`).
- `a2a` — постановка подзадачи соседнему контейнеру агента из `always_on.allowed_peer_agents`.
- `webhook` — HTTP POST с заголовком `Idempotency-Key`.
- `log` — вывод в структурированный JSON `stdout`.
