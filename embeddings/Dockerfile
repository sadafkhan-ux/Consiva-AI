# Local embedding service (Qwen/Qwen3-Embedding-0.6B, CPU). See app.py for why it exists and what it serves.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    HF_HOME=/models HF_HUB_DISABLE_TELEMETRY=1 TOKENIZERS_PARALLELISM=false

WORKDIR /srv
COPY requirements.txt requirements.lock.txt ./
RUN pip install --no-cache-dir -r requirements.lock.txt

COPY app.py ./
# The model weights are NOT baked in: they are downloaded once, at the pinned revision, into the mounted /models volume on first start.
RUN useradd --uid 10001 --create-home embed && mkdir -p /models && chown embed /models
USER embed

EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=5s --start-period=600s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8090/health', timeout=4).status==200 else 1)"
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8090", "--workers", "1"]
