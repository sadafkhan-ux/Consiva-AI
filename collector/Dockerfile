# Consiva Breach Detection collector: runs next to the client's Postgres, outbound HTTPS only.
FROM python:3.13-slim
RUN useradd --create-home --uid 10001 collector
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY consiva_collector ./consiva_collector
USER collector
ENV STATE_FILE=/home/collector/collector_state.json PYTHONUNBUFFERED=1
CMD ["python", "-m", "consiva_collector.main"]
