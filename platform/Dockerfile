# Base image for all GT agents: gt-agent-runtime:latest (v0.5.0)
# Third-party wheels are cached in an early layer so platform code edits rebuild in ~3s!
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# tini handles PID 1 zombie reaping and clean SIGTERM forwarding for idle-drain
RUN apt-get update && apt-get install -y --no-install-recommends \
      tini \
      ca-certificates \
      git \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 --shell /bin/bash agent

# Layer 1 (cached unless dependency versions change): install pinned AI/MCP/Graph/Image stack
RUN pip install --no-cache-dir --root-user-action=ignore \
      "pydantic==2.14.4" \
      "PyYAML==6.0.4" \
      "httpx==0.29.0" \
      "croniter==7.0.0" \
      "pydantic-ai-slim[openai,mcp]==2.77.0" \
      "langgraph==1.2.25" \
      "mcp==2.3.0" \
      "openai==3.62.2" \
      "jsonschema>=4.20.0" \
      "Pillow>=10.0,<13.0"

# Layer 2 (fast ~2s rebuild on kernel code changes): install gt_agent_runtime package only
WORKDIR /opt/platform
COPY pyproject.toml /opt/platform/pyproject.toml
COPY gt_agent_runtime /opt/platform/gt_agent_runtime
RUN pip install --no-cache-dir --no-deps --root-user-action=ignore .

RUN mkdir -p /app/agent /data /run/secrets && chown -R agent:agent /app /data /run/secrets

USER agent
WORKDIR /app/agent

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -m gt_agent_runtime.cli healthcheck || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "python", "-m", "gt_agent_runtime.cli"]
CMD ["serve", "--agent-dir", "/app/agent"]
