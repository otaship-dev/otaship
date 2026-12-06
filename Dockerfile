FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 OTASHIP_DATA_DIR=/data

RUN useradd --system --uid 10001 --home /data otaship && mkdir /data && chown otaship /data
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir .

USER otaship
VOLUME ["/data"]
EXPOSE 8000
HEALTHCHECK CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz')"
CMD ["otaship", "serve", "--host", "0.0.0.0", "--port", "8000", "--forwarded-allow-ips", "*"]
