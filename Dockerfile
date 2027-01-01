ARG BASE=python:3.13-slim
FROM ${BASE}

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY argus argus

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=UTC
VOLUME ["/config"]
EXPOSE 8585
HEALTHCHECK --interval=60s --timeout=10s --start-period=20s \
  CMD python -c "import os, urllib.request as u; u.urlopen('http://127.0.0.1:' + os.environ.get('ARGUS_PORT', '8585') + '/api/health', timeout=8)"

CMD ["python", "-m", "argus"]
