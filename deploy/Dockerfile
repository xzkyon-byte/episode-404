# 构建上下文必须是**项目根目录**（要同时拿到 pyserver/ 和 web/index.html）：
#   docker build -f deploy/Dockerfile -t dramlyx .
#   或在 deploy/ 下： docker compose up -d --build
#
# 镜像里只放代码；library.json / 令牌 / 下载的剧全在 /data 卷里，重建镜像不丢数据。
FROM python:3.12-slim

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOST=0.0.0.0 \
    PORT=8787 \
    DRAMLYX_DATA=/data \
    DRAMLYX_OUT=/data/dramas \
    DRAMLYX_TMP=/data/tmp \
    DRAMLYX_INDEX=/app/web/index.html \
    SERVER_MODE=1

# ffmpeg 是唯一的系统依赖；tzdata 保证「2026-12-09 剧名」这种归档日期按北京时间算
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tzdata ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo "$TZ" > /etc/timezone

# PySocks 只为 socks5 代理准备（PROXY=socks5h://…）。http 代理不需要，装了也就 40KB。
RUN pip install --no-cache-dir PySocks==1.7.1

WORKDIR /app
COPY pyserver /app/pyserver
COPY web/index.html /app/web/index.html

WORKDIR /app/pyserver
VOLUME ["/data"]
EXPOSE 8787

# 探活走首页而不是 /api/ping：设了 API_TOKEN 时 ping 要带口令，健康检查会被判 401
# ProxyHandler({}) 是故意的：用户若配了 HTTP_PROXY，127.0.0.1 也会被代理掉，探活就永远失败
HEALTHCHECK --interval=30s --timeout=6s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request as u; u.build_opener(u.ProxyHandler({})).open('http://127.0.0.1:8787/', timeout=4)" || exit 1

CMD ["python", "run.py"]
