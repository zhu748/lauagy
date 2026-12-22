# Multi-stage build for agy2api
FROM python:3.13-slim as base

# Set environment variables
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Shanghai

# Install tzdata, jemalloc and set timezone
# jemalloc 替代 glibc malloc，大幅减少内存碎片化；使用动态软链接兼容 x86_64 与 arm64
RUN apt-get update && \
    apt-get install -y --no-install-recommends tzdata libjemalloc2 && \
    ln -sf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime && \
    echo "Asia/Shanghai" > /etc/timezone && \
    JEMALLOC_PATH="$(find /usr/lib -name 'libjemalloc.so.2' -print -quit)" && \
    if [ -n "$JEMALLOC_PATH" ]; then ln -sf "$JEMALLOC_PATH" /usr/local/lib/libjemalloc.so.2; fi && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# 使用 jemalloc 替代 glibc malloc（多架构通用路径）
ENV LD_PRELOAD=/usr/local/lib/libjemalloc.so.2
# jemalloc 配置：启用后台线程回收、脏页衰减时间 5 秒（默认 10 秒）
ENV MALLOC_CONF="background_thread:true,dirty_decay_ms:5000,muzzy_decay_ms:5000"

WORKDIR /app

# Copy only requirements first for better caching
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY . .

# Expose port
EXPOSE 7861

# 容器内必须绑定 0.0.0.0 端口映射才能生效
# （裸机部署的默认 HOST 已改为 127.0.0.1，仅容器内显式绑定全网卡）
ENV HOST=0.0.0.0

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"PORT\",\"7861\")}/healthz', timeout=3)" || exit 1

# 通过 web.py 启动，使 HOST/PORT 环境变量生效
CMD ["python", "web.py"]
