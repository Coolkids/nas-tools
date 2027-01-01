# ============================================================
# Stage 1: Build frontend (desktop and mobile)
# ============================================================
FROM node:26-slim AS frontend-builder

RUN apt-get update && apt-get install -y git && rm -rf /var/lib/apt/lists/*

ARG FRONTEND_REPO=https://github.com/Coolkids/nas-tools-web.git
ARG FRONTEND_REF=main
RUN git init /frontend \
    && cd /frontend \
    && git fetch --depth=1 "$FRONTEND_REPO" "$FRONTEND_REF" \
    && git checkout --detach FETCH_HEAD \
    && npm ci \
    && npm run build

# ============================================================
# 提取 MongoDB 及对应的动态加载器，避免替换应用系统库。
# ============================================================
FROM mongo:9.0.9-resolute AS mongodb-engine
# 将 MongoDB 自身的动态加载器与依赖隔离，避免混用 Ubuntu 和 Debian 的运行库。
RUN set -eu; mkdir -p /opt/mongodb/lib; \
    cp /usr/bin/mongod /opt/mongodb/; \
    ldd /usr/bin/mongod > /tmp/mongodb-deps; \
    awk '$2 == "=>" && $3 ~ /^\// {print $3}' /tmp/mongodb-deps | xargs -r cp -L -t /opt/mongodb/lib; \
    cp -L "$(awk '$1 ~ /^.*\/ld-linux/ {print $1; exit}' /tmp/mongodb-deps)" /opt/mongodb/loader

FROM debian:13-slim
COPY --from=mongodb-engine /opt/mongodb /opt/mongodb

LABEL maintainer="Coolkids"

ARG TARGETPLATFORM
ARG REPO_URL=https://github.com/Coolkids/nas-tools.git
ARG RUSTFS_CLI_VERSION=0.1.37

# 系统运行时依赖 + 编译工具（部分包在 Python 3.15 下可能无预编译 wheel）
RUN apt-get update && apt-get install -y \
    build-essential \
    libssl-dev \
    libxml2-dev \
    libxslt-dev \
    libffi-dev \
    libjpeg-dev \
    git \
    tzdata \
    curl \
    fuse3 \
    inotify-tools \
    ffmpeg \
    nginx-full \
    unzip \
    7zip \
    supervisor \
    valkey-server \
    logrotate \
    && rm -rf /var/lib/apt/lists/*

# 安装 uv（Rust 编写的 Python 包管理器，加速构建）
RUN curl -fsSL https://astral.sh/uv/install.sh -o /tmp/install-uv.sh \
    && sh /tmp/install-uv.sh \
    && rm /tmp/install-uv.sh
ENV PATH="/root/.local/bin:${PATH}" \
    UV_PYTHON_INSTALL_DIR="/opt/python" \
    UV_LINK_MODE=copy

# 安装 Python 3.15 并创建虚拟环境
RUN uv python install 3.15 \
    && uv venv /app/.venv --python 3.15

# 激活 venv（后续 RUN 层通过 PATH 继承 venv 优先）
ENV VIRTUAL_ENV=/app/.venv \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH="/app/.venv/bin:${PATH}"

# 升级 pip 工具链
RUN uv pip install --upgrade pip setuptools wheel \
    && rm -rf /tmp/* /root/.cache

# 添加项目路径到 venv 的 site-packages
RUN SITE_PACKAGES=$(python3 -c "import site; print(site.getsitepackages()[0])") \
    && echo '/app/nas-tools' > "$SITE_PACKAGES/nas-tools.pth"

# 安装 rclone、RustFS CLI
RUN case "$TARGETPLATFORM" in \
        linux/amd64) ARCH=amd64 ;; \
        linux/arm64) ARCH=arm64 ;; \
        *) echo "不支持的平台 $TARGETPLATFORM" >&2; exit 1 ;; \
    esac \
    && curl -fsSL https://rclone.org/install.sh -o /tmp/install-rclone.sh \
    && bash /tmp/install-rclone.sh \
    && rm /tmp/install-rclone.sh \
    && curl -fsSL "https://github.com/rustfs/cli/releases/download/v${RUSTFS_CLI_VERSION}/rustfs-cli-linux-${ARCH}-v${RUSTFS_CLI_VERSION}.tar.gz" -o /tmp/rc.tar.gz \
    && tar -xzf /tmp/rc.tar.gz -C /usr/bin rc \
    && chmod +x /usr/bin/rc \
    && rm -f /tmp/rc.tar.gz

# 复制前端构建产物
COPY --from=frontend-builder /frontend/dist /app/web/dist

# 创建运行用户
RUN groupadd -r nastool && useradd -r -g nastool -d /app -s /usr/sbin/nologin nastool

# nginx 配置
COPY --chmod=0644 docker/nginx.conf /etc/nginx/conf.d/default.conf
RUN rm -f /etc/nginx/sites-enabled/default \
    && sed -i 's/^user /# user /; s|pid /run/nginx.pid|pid /tmp/nginx.pid|' /etc/nginx/nginx.conf

# supervisor 配置
RUN mkdir -p /var/run/supervisor
COPY --chmod=0644 docker/supervisord.conf /etc/supervisor/conf.d/supervisord.conf

# logrotate 配置
RUN mkdir -p /etc/logrotate.d
COPY --chmod=0644 docker/nastool /etc/logrotate.d/nastool

ARG BACKEND_REF=main
ARG FRONTEND_REF=main
LABEL org.opencontainers.image.revision="${BACKEND_REF}" \
      org.nastools.frontend.revision="${FRONTEND_REF}" \
      org.nastools.mongodb.version="9.0.9"
# 发布时取触发构建的提交，避免构建期间主分支更新导致版本不一致。
RUN git init /app/nas-tools \
    && cd /app/nas-tools \
    && git remote add origin "$REPO_URL" \
    && git fetch --depth=1 origin "$BACKEND_REF" \
    && git checkout --detach FETCH_HEAD \
    && git submodule update --init --recursive \
    && uv sync --locked --no-dev --inexact \
    && uv venv /opt/nastools-export --python /app/.venv/bin/python3 \
    && uv pip install --python /opt/nastools-export/bin/python -r migration/legacy/requirements.txt \
    && rm -rf /tmp/* /root/.cache

# 环境变量
ENV LANG="C.UTF-8" \
    TZ="Asia/Shanghai" \
    NASTOOL_CONFIG="/config/config.yaml" \
    PS1="\u@\h:\w \$ " \
    UMASK=000 \
    WORKDIR="/app/nas-tools"

WORKDIR ${WORKDIR}

# 系统配置
RUN echo 'fs.inotify.max_user_watches=524288' >> /etc/sysctl.conf \
    && echo 'fs.inotify.max_user_instances=524288' >> /etc/sysctl.conf \
    && chmod +x /app/nas-tools/docker/entrypoint.sh

# 设置目录权限（nginx 非 root 运行需要预建临时目录）
RUN mkdir -p \
        /config \
        /var/lib/nginx/body \
        /var/lib/nginx/proxy \
        /var/lib/nginx/fastcgi \
        /var/lib/nginx/scgi \
        /var/lib/nginx/uwsgi \
    && chown -R nastool:nastool \
        /config \
        /app \
        /var/run/supervisor \
        /var/lib/nginx \
        /var/log/nginx \
    && chmod 0777 -R \
        /var/lib/nginx \
        /var/log/nginx

USER nastool

EXPOSE 3010
VOLUME ["/config"]
ENTRYPOINT ["/app/nas-tools/docker/entrypoint.sh"]
