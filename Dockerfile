# For container hosts (Railway, Render, Fly.io, any server with Docker). See deploy/ANY_CLOUD.md.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fonts-noto-core fonts-dejavu-core libfribidi0 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
ENV DATA_DIR=/data PORT=8000
VOLUME /data
EXPOSE 8000
# One process only: the scheduler (publishing, syncs, nightly plan) runs inside it.
CMD ["sh", "-c", "uvicorn app.main:create_app --factory --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips '*'"]
