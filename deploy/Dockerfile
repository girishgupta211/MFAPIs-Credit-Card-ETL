FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY api ./api
COPY pipeline ./pipeline
COPY extractors ./extractors
COPY config ./config
COPY migrations ./migrations
COPY main.py ./
COPY data ./data
COPY docs/data ./docs/data

RUN useradd --create-home --shell /usr/sbin/nologin appuser
USER appuser

EXPOSE 8080

CMD ["sh", "-c", "exec python -m api.server --host 0.0.0.0 --port ${PORT:-8080}"]
