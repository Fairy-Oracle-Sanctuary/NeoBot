# 主程序镜像：NeoBot QQ 机器人
# 基础镜像使用 Python 3.11（代码使用了 tomllib，需要 3.11+）
FROM python:3.11-slim

# 环境变量：时区、UTF-8、日志即时输出、Playwright 浏览器共享路径（供非 root 用户访问）
ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LANG=C.UTF-8 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# 系统依赖：
#   - ffmpeg        B站解析器 / 希腊字母插件 视频图片处理
#   - intel-media-va-driver  Intel 核显 VAAPI 驱动（N100 等无头服务器 h264_vaapi 硬编，
#                            配合运行时挂载 /dev/dri/renderD128 使用；非 Intel 环境无副作用）
#   - nodejs        osu! 插件难度估算器（ts_oma node_bridge）
#   - fonts-noto-cjk 帮助图片、天气、osu 难度图等生成中文图片需要
#   - tzdata        时区数据
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        intel-media-va-driver \
        nodejs \
        fonts-noto-cjk \
        tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 先拷贝依赖清单，利用 Docker 构建缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    # 安装 Playwright Chromium 及其系统依赖
    && python -m playwright install --with-deps chromium \
    && rm -rf /root/.cache/pip

# 拷贝代码（config.toml 含敏感凭据，不放入镜像，运行期通过 volume 挂载）
COPY main.py cli.py config.example.toml ./
COPY src ./src
COPY scripts ./scripts

# 运行期需要的数据目录（permissions.json 会被运行时写入）与非 root 运行用户
# 可通过 build-arg 把 UID/GID 对齐到宿主机用户，避免 bind mount 读写权限不匹配
ARG NEOBOT_UID=10001
ARG NEOBOT_GID=10001
RUN groupadd -g ${NEOBOT_GID} neobot \
    && useradd -u ${NEOBOT_UID} -g ${NEOBOT_GID} -m -s /usr/sbin/nologin neobot \
    && mkdir -p /app/logs /app/plugins /app/src/neobot/core/data \
    && chown -R neobot:neobot /app /ms-playwright
ARG COMMIT_SHA=unknown
RUN echo "${COMMIT_SHA}" > /app/commit-sha \
    && echo "${COMMIT_SHA}" > /app/versions \
    && chown neobot:neobot /app/commit-sha /app/versions
# 反向 WebSocket 3002 / 本地文件服务器 3003
EXPOSE 3002 3003

USER ${NEOBOT_UID}:${NEOBOT_GID}

CMD ["python", "main.py"]
