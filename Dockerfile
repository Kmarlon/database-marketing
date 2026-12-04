FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=America/Fortaleza

WORKDIR /app

# Instala tzdata para fuso horário America/Fortaleza e certificados TLS para OHIP/PostgreSQL
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -r etluser && useradd -r -g etluser etluser

COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY sql/ ./sql/
COPY config/ ./config/
COPY src/ ./src/

RUN chown -R etluser:etluser /app
USER etluser

# Healthcheck monitora se o agendador/worker atualizou o arquivo de heartbeat nos últimos 5 minutos
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import os, sys, time; p=os.getenv('HEARTBEAT_FILE','/tmp/etl_heartbeat'); sys.exit(0 if os.path.exists(p) and (time.time() - os.path.getmtime(p)) < 300 else 1)"

CMD ["python", "-m", "src.scheduler"]
