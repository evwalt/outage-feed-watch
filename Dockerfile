FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 DB_PATH=/tmp/outages.db
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY outage_feed_watch.py service.py tasks.py telemetry.py ./
CMD exec uvicorn service:app --host 0.0.0.0 --port ${PORT:-8080}
