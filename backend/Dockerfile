FROM ghcr.io/astral-sh/uv:0.8.22 AS uv
FROM python:3.12-slim
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PATH="/app/.venv/bin:$PATH" DESIGN_SNAPSHOT_DIR=/snapshots
COPY backend/requirements-design.lock /app/requirements-design.lock
RUN uv venv /app/.venv && uv pip install --python /app/.venv/bin/python -r requirements-design.lock
COPY backend/ /app/
RUN useradd --uid 10001 --create-home viewer && mkdir /snapshots && chown viewer:viewer /snapshots
USER viewer
EXPOSE 8002
CMD ["uvicorn", "design_server:app", "--host", "0.0.0.0", "--port", "8002", "--workers", "1", "--no-proxy-headers"]
