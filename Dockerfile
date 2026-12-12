FROM python:3.11-slim-bookworm AS gateway

LABEL org.opencontainers.image.title="ModelGateway"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system gateway \
    && useradd --system --gid gateway --create-home gateway \
    && install -d -o gateway -g gateway /var/lib/doubao/profile /var/lib/doubao/monitor
COPY app ./app
COPY scripts ./scripts
USER gateway
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8787", "--workers", "1"]

FROM gateway AS maintenance
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends xvfb xauth x11vnc novnc websockify \
    && rm -rf /var/lib/apt/lists/*
COPY deploy/start-vnc.sh /usr/local/bin/start-vnc
RUN sed -i 's/\r$//' /usr/local/bin/start-vnc && chmod 0755 /usr/local/bin/start-vnc
USER gateway
ENTRYPOINT ["/usr/local/bin/start-vnc"]
CMD []
