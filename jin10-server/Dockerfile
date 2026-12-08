FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright \
    PLUS_STORAGE_DIR=/data/storage

# PDF 导出：LibreOffice + 思源同款开源字体（Noto CJK 全字重）+ 模板字体名映射
RUN apt-get update  && apt-get install -y --no-install-recommends libreoffice-impress python3-uno fonts-noto-cjk fonts-noto-cjk-extra fontconfig  && rm -rf /var/lib/apt/lists/*
COPY jin10-server/docker/fonts.conf /etc/fonts/conf.d/60-plus-template-fonts.conf
RUN fc-cache -f

WORKDIR /srv

# 先装依赖（利用镜像层缓存）
COPY jin10-server/pyproject.toml jin10-server/requirements.lock ./
RUN mkdir app && touch app/__init__.py && pip install -r requirements.lock && pip install --no-deps -e . && python -m playwright install --with-deps chromium && rm -rf app

COPY jin10-server/app ./app
COPY jin10-server/alembic.ini ./
COPY jin10-server/alembic ./alembic
COPY jin10-server/templates ./templates
COPY skills ./skills

RUN pip install --no-deps -e . && python -m pip check \
    && useradd --uid 1000 --create-home plus && mkdir -p /data/storage \
    && chmod -R a+rX /srv /opt/playwright && chown -R plus /data
USER plus
RUN python -m app.services.runtime_lock /srv/requirements.lock

EXPOSE 8000

# Open the listener immediately. Schema migrations run asynchronously from the
# FastAPI lifespan so a large database upgrade cannot exceed Vercel's container
# startup deadline before the service binds to PORT.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-80} --proxy-headers --forwarded-allow-ips='*'"]
