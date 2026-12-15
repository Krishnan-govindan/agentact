FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOST=0.0.0.0

WORKDIR /app

RUN pip install uv
COPY requirements.txt overrides.txt ./
RUN uv pip install --system -r requirements.txt --overrides overrides.txt

COPY . /app

# Railway mounts a persistent volume at /app/.cognee (Cognee memory survives redeploys).
EXPOSE 8080
CMD ["sh", "scripts/start.sh"]
