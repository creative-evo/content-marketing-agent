# brandvault AI 服务（I2）。只支持单进程：--workers 1（见 ADR-001）。
# 固定 Debian 版本：trixie 上 libglib2.0-0 已改名
FROM python:3.11-slim-bookworm

ARG WITH_WHISPER=0
# 国内服务器构建：--build-arg APT_MIRROR=mirrors.aliyun.com --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
ARG APT_MIRROR=""
ARG PIP_INDEX_URL=""
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    BRANDVAULT_DB=/data/brandvault.db BRANDVAULT_OBJECT_ROOT=/data/objects

# ffmpeg：探测 / 取帧 / 剪辑渲染；fonts-noto-cjk：成片字幕与显式 AI 标识（缺字体渲染会失败，不会出无标识成片）；libgl1、libglib2.0-0：scenedetect 硬依赖的 opencv-python 运行时需要
RUN if [ -n "$APT_MIRROR" ]; then sed -i "s|deb.debian.org|$APT_MIRROR|g" /etc/apt/sources.list.d/debian.sources; fi \
    && apt-get update && apt-get install -y --no-install-recommends ffmpeg libgl1 libglib2.0-0 fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements-api.txt requirements-adapters.txt requirements-studio.txt requirements-whisper.txt ./
RUN if [ -n "$PIP_INDEX_URL" ]; then pip config set global.index-url "$PIP_INDEX_URL"; fi \
    && pip install -r requirements-api.txt -r requirements-adapters.txt -r requirements-studio.txt \
    && if [ "$WITH_WHISPER" = "1" ]; then pip install -r requirements-whisper.txt; fi

COPY brandvault ./brandvault
COPY brandvault_adapters ./brandvault_adapters
COPY brandvault_api ./brandvault_api
COPY brandvault_studio ./brandvault_studio

# -m：带 home（HF 等缓存默认写 ~/.cache）；模型缓存放数据卷，重启不必重新下载
RUN useradd -m -r -u 10001 app && mkdir -p /data && chown app /data
ENV HF_HOME=/data/hf BRANDVAULT_WHISPER_DIR=/data/whisper BRANDVAULT_STUDIO_ROOT=/data/studio
COPY docker-entrypoint.sh /usr/local/bin/
USER app
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz',timeout=3).status==200 else 1)"
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["uvicorn", "brandvault_api.app:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
