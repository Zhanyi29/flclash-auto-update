FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py /app/server.py
RUN useradd --create-home --shell /usr/sbin/nologin relay \
    && mkdir -p /data \
    && chown -R relay:relay /app /data

USER relay
ENV RELAY_STATE_DIR=/data
EXPOSE 18923

CMD ["python", "/app/server.py", "--config", "/app/relay_config.json"]
