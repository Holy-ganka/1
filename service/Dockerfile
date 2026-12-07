FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MAX_ROOT_CA_PATH=/app/certs/russian_trusted_root_ca.pem

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl openssl \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /app/certs

RUN set -eux; \
    curl --fail --silent --show-error --location \
      https://gu-st.ru/content/lending/russian_trusted_root_ca_pem.crt \
      --output /app/certs/russian_trusted_root_ca.pem; \
    actual="$(openssl x509 -in /app/certs/russian_trusted_root_ca.pem -noout -fingerprint -sha256 | cut -d= -f2)"; \
    expected="D2:6D:2D:02:31:B7:C3:9F:92:CC:73:85:12:BA:54:10:35:19:E4:40:5D:68:B5:BD:70:3E:97:88:CA:8E:CF:31"; \
    test "$actual" = "$expected"

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .

EXPOSE 10000

CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT:-10000} --workers 1"]
