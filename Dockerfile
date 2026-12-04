FROM python:3.13-slim

WORKDIR /srv
COPY pyproject.toml README.md ./
COPY health_connector ./health_connector
RUN pip install --no-cache-dir .

# The SQLite database lives in /data; docker-compose maps it to ./data on the host.
ENV DB_PATH=/data/health.db
EXPOSE 8000
CMD ["uvicorn", "health_connector.server:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
