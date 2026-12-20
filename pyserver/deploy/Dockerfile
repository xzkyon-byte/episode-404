FROM python:3.12-slim

# ffmpeg 是唯一的系统依赖
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/dramlyx
COPY . /opt/dramlyx

ENV HOST=0.0.0.0 PORT=8787 \
    DRAMLYX_OUT=/data/dramas DRAMLYX_DATA=/opt/dramlyx/data \
    PYTHONUNBUFFERED=1

VOLUME ["/data/dramas", "/opt/dramlyx/data"]
EXPOSE 8787

CMD ["python", "run.py"]
