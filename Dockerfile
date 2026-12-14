# 百度网盘个人管理服务 —— Web 控制面镜像（需求 12.3）
#
# 构建：docker build -t bdm-web .
# 运行：docker run -d --name bdm-web -p 8000:8000 \
#         -v bdm-data:/data --env-file .env bdm-web
#
# 说明：
# - 数据（SQLite、日志、密钥）统一落在 /data，与程序分离，便于挂载持久化与迁移。
# - CLI 不进入本镜像：CLI 面向数据面直连百度开放平台，按独立可执行文件发布。

# syntax=docker/dockerfile:1

# ---------- 构建阶段：用 uv 安装运行时依赖 ----------
FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.6 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /app

# 先复制工作区清单，充分利用 Docker 层缓存
COPY pyproject.toml uv.lock ./
COPY apps/web/pyproject.toml apps/web/
COPY apps/cli/pyproject.toml apps/cli/
COPY packages/core/pyproject.toml packages/core/
COPY packages/baidu_sdk/pyproject.toml packages/baidu_sdk/

RUN uv sync --frozen --no-dev --package bdm-web

# 再复制源码（工作区成员以可编辑方式安装，源码就位即可生效）
COPY apps/web/src apps/web/src
COPY packages/core/src packages/core/src
COPY packages/baidu_sdk/src packages/baidu_sdk/src

RUN uv sync --frozen --no-dev --package bdm-web

# ---------- 运行阶段 ----------
FROM python:3.12-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH" \
    BDM_ENV=production \
    BDM_HOST=0.0.0.0 \
    BDM_PORT=8000 \
    BDM_DATA_DIR=/data

WORKDIR /app

# 以非 root 用户运行，数据目录归其所有
RUN groupadd --system bdm \
    && useradd --system --gid bdm --home-dir /data --create-home --shell /usr/sbin/nologin bdm

COPY --from=builder --chown=bdm:bdm /opt/venv /opt/venv

# 程序文件（.dockerignore 已排除 data/、.venv/、.env 等）
COPY --chown=bdm:bdm . /app

RUN mkdir -p /data && chown -R bdm:bdm /data

USER bdm

VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status == 200 else 1)"]

CMD ["bdm-web"]
