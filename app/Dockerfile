FROM python:3.12-slim

WORKDIR /app

# No build tools needed: pure-Python dependencies only.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py .

ENV REDIS_URL=redis://redis:6379/0 \
    RABBITMQ_URL=amqp://guest:guest@rabbitmq:5672/ \
    QUEUE_NAME=checkout-jobs

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/healthz')"

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
