FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DATA_DIR=/data
WORKDIR /app

RUN pip install --no-cache-dir gunicorn==27.0.1 \
    && mkdir -p /data \
    && chown 10001:10001 /data
COPY approval.py providers.py ./

USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=25s --timeout=5s --start-period=10s \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3).close()"]
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "6", "--worker-class", "gthread", "--timeout", "120", "--limit-request-field_size", "9216", "approval:create_app()"]
