FROM python:3.15-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends curl libreoffice-writer \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
COPY vendor ./vendor
RUN (cd vendor && sha256sum -c SHA256SUMS) && pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY db ./db
# /v1/docs shows the guides (app/api/v1/reference.py).
COPY docs/API-INTEGRATION-GUIDE.md ./docs/
COPY connector/README.md connector/compose.yaml ./connector/

# Run unprivileged. LibreOffice (docx -> pdf) needs a writable HOME for its profile.
RUN useradd --system --uid 10001 --home-dir /tmp/app --create-home app
ENV HOME=/tmp/app
USER app

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD curl -fsS http://localhost:8000/health || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
