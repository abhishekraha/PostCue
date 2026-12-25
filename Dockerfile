FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

ENV UV_HTTP_TIMEOUT=120 \
    UV_HTTP_RETRIES=10

COPY requirements.txt .
RUN uv pip install --system --no-cache -r requirements.txt

COPY alembic.ini .
COPY migrations/ migrations/
COPY app/ app/

RUN mkdir -p /app/data/media

EXPOSE 8000

ENTRYPOINT ["python", "-m", "app.docker_entrypoint"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
