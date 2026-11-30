FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml uv.lock ./
# One image for two services: the ingestor (ingest.py) and the stream's shadow sink
# (consume.py, ADR-0012). The base set brings `requests` (plus stdlib xml.etree); the
# `stream` extra adds confluent-kafka with its bundled librdkafka and fastavro, all prebuilt
# manylinux wheels, so no compiler is needed (research #88, about +46 MB). duckdb/dbt-core
# are their own optional extras and not requested here. The ingestor used to also install
# protobuf and gtfs-realtime-bindings, which ingest.py never imported.
RUN uv sync --frozen --no-dev --no-install-project --extra stream
# Named files, not ingestor/*.py: a wildcard makes BuildKit walk the whole context,
# which trips over the data volumes other uids own (grafana_data/csv), and it would also
# ship the test files. One line, every module: ingestor/test_ingest.py checks it.
COPY ingestor/ingest.py ingestor/positions.py ingestor/stream.py ingestor/consume.py ingestor/deadletter.py ingestor/questdb_http.py ./

CMD ["uv", "run", "--no-sync", "python", "-u", "ingest.py"]
