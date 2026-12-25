FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PANEL_HOST=0.0.0.0 \
    PANEL_PORT=8766 \
    PANEL_DATA_DIR=/data

WORKDIR /app

COPY . /app

RUN useradd --system --uid 10001 --create-home panel \
    && mkdir -p /data \
    && chown -R panel:panel /data /app

USER panel

EXPOSE 8766
VOLUME ["/data"]

CMD ["python3", "painel_server.py"]
