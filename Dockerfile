FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MAP_DATA_ROOT=/data \
    HOST=0.0.0.0 \
    PORT=8000

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r /app/requirements.txt

COPY app /app/app

RUN mkdir -p /data/pvc-tiles /data/pvc-index /data/state

EXPOSE 8000

# 本地快照演练页；waitress 提供多线程 WSGI 服务（后台快照线程与 HTTP 并发）
CMD ["python", "-m", "waitress", "--host=0.0.0.0", "--port=8000", "app.server:app"]
