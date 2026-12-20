FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN mkdir -p /data
ENV DB_PATH=/data/lpradar.db
# Enable the liveness heartbeat (written to the persistent volume); the
# compose healthcheck reads this file's freshness.
ENV HEARTBEAT_FILE=/data/heartbeat
ENV LP_LOG_DIR=/data/logs

CMD ["python", "-m", "app.main"]
