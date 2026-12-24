FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml README.md ./
COPY claimability/ claimability/
COPY config/ config/

ENV CLAIMABILITY_HOST=0.0.0.0 \
    CLAIMABILITY_PORT=8000 \
    CLAIMABILITY_DB=/data/jobs.sqlite \
    CLAIMABILITY_CACHE=/data/repos

VOLUME ["/data"]
EXPOSE 8000

CMD ["python", "-m", "claimability.api"]
