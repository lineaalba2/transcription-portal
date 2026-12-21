# Multi-stage produktionsimage för Foyen Transkriptportal (API + Frontend SPA)
FROM node:22-slim AS web-build
WORKDIR /web
COPY web/package.json web/package-lock.json* ./
RUN npm ci || npm install
COPY web/ ./
RUN npm run build

FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/backend

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 10001 tpdata \
    && useradd -m -u 10001 -g tpdata tpuser

WORKDIR /app
COPY pyproject.toml ./
RUN pip install --no-cache-dir .

COPY backend/ ./backend/
COPY --from=web-build /backend/tp_app/static ./backend/tp_app/static

RUN chown -R tpuser:tpuser /app
USER tpuser
EXPOSE 8040
CMD ["uvicorn", "tp_app.main:app", "--host", "0.0.0.0", "--port", "8040", "--proxy-headers"]
