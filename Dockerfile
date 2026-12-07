FROM python:3.13-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends sqlite3 \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml .
RUN pip install --no-cache-dir -e .

COPY sherlock/ sherlock/

EXPOSE 8082

CMD ["uvicorn", "sherlock.api.app:app", "--host", "0.0.0.0", "--port", "8082"]
