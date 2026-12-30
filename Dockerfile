FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DB_PATH=/app/data/news_bot.db

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py config.py filters.py media.py storage.py translator.py telegram_client.py telegram_sources.py x_adapter.py sources.yaml ./

RUN mkdir -p /app/data

CMD ["python", "bot.py"]
