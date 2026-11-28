FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /data
COPY iptv_smarters.py /app/iptv_smarters.py
EXPOSE 9984
CMD ["python3", "/app/iptv_smarters.py", "--config", "/data/config.json"]
