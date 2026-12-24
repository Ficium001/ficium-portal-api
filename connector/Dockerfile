# The Ficium connector: runs at the bank, beside the bank's own database (README.md).
FROM python:3.14-slim

# MALLOC_*: the memory of a large file is given back when it is done, not kept for the next one.
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 MALLOC_MMAP_THRESHOLD_=1048576 MALLOC_ARENA_MAX=2
WORKDIR /app

# Every package at one version, with its check sum: pip refuses anything else.
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt

COPY ficium_connector ./ficium_connector

RUN useradd --system --uid 10001 --home-dir /var/lib/ficium --create-home ficium
USER ficium
VOLUME /var/lib/ficium

# It opens no port.
ENTRYPOINT ["python", "-m", "ficium_connector"]
CMD ["run"]
