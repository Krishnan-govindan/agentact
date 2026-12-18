FROM node:22-bookworm-slim AS node

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOST=0.0.0.0

WORKDIR /app

# Node.js 22 (npx) runs the DBHub and Google Toolbox MCP servers; uv (uvx) runs the
# ClickHouse and MotherDuck ones. See config/connections.example.yaml.
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

RUN pip install uv
COPY requirements.txt overrides.txt requirements-data.txt ./
RUN uv pip install --system -r requirements.txt -r requirements-data.txt --overrides overrides.txt

# Fetch the pinned MCP servers now, so the first query never waits for a download (the
# versions match the presets). Google ships Toolbox for linux/amd64 only: on arm64 hosts
# (Apple Silicon) the BigQuery, Snowflake and Spanner presets need AgentAct run outside Docker.
ARG TARGETARCH
RUN (npx -y @bytebase/dbhub@2.2.0 --help >/dev/null 2>&1 || true) \
 && uvx --from mcp-clickhouse@0.10.0 python -c "import mcp_clickhouse" \
 && uvx mcp-server-motherduck@1.1.1 --help >/dev/null \
 && if [ "$TARGETARCH" = "amd64" ]; then npx -y @toolbox-sdk/server@1.20.0 --version; fi

COPY . /app

# Railway mounts a persistent volume at /app/.cognee (Cognee memory survives redeploys).
EXPOSE 8080
CMD ["sh", "scripts/start.sh"]
