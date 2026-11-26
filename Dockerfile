FROM python:3.11-slim

WORKDIR /app

# Install system dependencies with retry logic for repository issues
RUN apt-get update && \
    for i in 1 2 3; do \
        apt-get install -y gcc && break || \
        (echo "Retry $i failed, waiting..." && sleep 5); \
    done && \
    rm -rf /var/lib/apt/lists/*

# Set timezone to IST (required for market-hours logic)  
ENV TZ=Asia/Kolkata
RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

# Copy requirements and install Python dependencies
COPY requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock

# ---------------------------------------------------------------------------
# Application code. There are no loose modules any more — every one lives in a
# package directory, and each is copied as a DIRECTORY.
#
# ⚠ A MISSED DIRECTORY IS AN OUTAGE, AND A WIDER ONE THAN A MISSED FILE EVER WAS.
# Omitting a single oi_marking.py once left the engine retrying ModuleNotFoundError
# for ever with no collection at all; one omitted line here takes out every module
# in that package at once.
#
# analytics/ is the pure calculation core, imported by calc/, store/thesis_store.py
# AND the dashboard — the last because every z-score is stored at four lookback
# tiers and the dashboard generates those column names from analytics.zscore.
# Required by EVERY service, including read-only ones.
#
# tools/ looks optional and is not: eod/eod.py imports tools.renew_token at step 7,
# inside a try/except. Omit it and nothing crashes — the token simply never renews
# and the engine cold-starts tomorrow unable to collect.
# ---------------------------------------------------------------------------
COPY analytics/ analytics/
COPY market/ market/
COPY store/ store/
COPY config/ config/
COPY calc/ calc/
COPY services/ services/
COPY eod/ eod/
COPY tools/ tools/
COPY dashboard/ dashboard/

# Copy configuration files
COPY schedule_config.json .

# Copy assets
COPY assets/ assets/

# Copy healthcheck scripts
COPY healthchecks/ ./healthchecks/

# Create data directory
RUN mkdir -p data/logs

# Default command (overridden by docker-compose for all five services).
#
# ⚠ -m, NOT A PATH. `python services/engine.py` puts /app/services on sys.path
# instead of /app, so every cross-package import (market.strikes, store.db,
# calc.oi …) fails at startup. `python -m` puts the WORKING directory there, and
# WORKDIR is /app.
CMD ["python", "-u", "-m", "services.engine"]
