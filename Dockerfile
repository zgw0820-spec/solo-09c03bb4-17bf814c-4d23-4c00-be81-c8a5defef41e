FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    SEED_ON_START=1 \
    SEED_FILE=/app/data/evpn_seed.json

WORKDIR /app

# 先装依赖，利用层缓存
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 单进程、单 worker：演练状态保存在进程内存中，多 worker 会各持一份状态
COPY app ./app
COPY data ./data

RUN useradd --create-home --uid 10001 drill && chown -R drill:drill /app
USER drill

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=3s --retries=12 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
