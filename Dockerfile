FROM python:3.15.2-trixie@sha256:9cc0e46d7d90c646f7bf5083c955ca4d7f844ce747aee9fa1784f9d99b8881b4 AS base

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

RUN apt update -y && apt upgrade -y
RUN apt install --reinstall build-essential -y

# Decode raw protobuf message while parse some resources
RUN apt install -y protobuf-compiler

# Setup tesseract
RUN apt install -y tesseract-ocr tesseract-ocr-eng
ARG TESSDATA_COMMIT=ced78752cc61322fb554c280d13360b35b8684e4
ARG TESSDATA_SHA256=daa0c97d651c19fba3b25e81317cd697e9908c8208090c94c3905381c23fc047
RUN tessdata_dir="$(find /usr/share/tesseract-ocr -type d -name tessdata -print -quit)" \
    && test -n "$tessdata_dir" \
    && wget --quiet \
        -O "$tessdata_dir/eng.traineddata" \
        "https://raw.githubusercontent.com/tesseract-ocr/tessdata/$TESSDATA_COMMIT/eng.traineddata" \
    && echo "$TESSDATA_SHA256  $tessdata_dir/eng.traineddata" | sha256sum --check --strict

# Django bash completion
RUN apt install -y bash-completion
ARG DJANGO_SOURCE_COMMIT=839abf0081a919cce3b73c11830df1a3482f2443
ARG DJANGO_COMPLETION_SHA256=7e8e23ce8be3c9f7e82900ddcf7938aa202c4fe42e87374f09ed25f9ba2013cf
RUN wget --quiet \
        -O /etc/bash_completion.d/django_bash_completion.sh \
        "https://raw.githubusercontent.com/django/django/$DJANGO_SOURCE_COMMIT/extras/django_bash_completion" \
    && echo "$DJANGO_COMPLETION_SHA256  /etc/bash_completion.d/django_bash_completion.sh" \
        | sha256sum --check --strict
RUN echo "if [ -f /etc/bash_completion ]; then . /etc/bash_completion; fi" >> ~/.bashrc

# Useful packages
RUN apt install -y lsof htop vim

# Setup Python dependencies
COPY --from=ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af /uv /uvx /bin/
ENV UV_PROJECT_ENVIRONMENT=/usr/local
ENV UV_LINK_MODE=copy
COPY pyproject.toml uv.lock .
RUN --mount=type=cache,id=clist-uv-py315-trixie,target=/root/.cache/uv \
    uv sync --locked --no-install-project --no-dev --inexact --compile-bytecode
COPY src/scripts/patch_python_dependencies.py ./
RUN python patch_python_dependencies.py && rm patch_python_dependencies.py

# Curl
COPY src/scripts/install_curl.bash src/scripts/install_curl.sums ./
RUN ./install_curl.bash
RUN rm install_curl.bash install_curl.sums

# psql
RUN apt update --fix-missing && apt install -y postgresql-client

ENV APPDIR=/usr/src/clist
ENV NUMBA_CACHE_DIR=/var/cache/clist/numba
WORKDIR $APPDIR


FROM base AS dev
ENV DJANGO_ENV_FILE=.env.dev
ENV PYTHONDONTWRITEBYTECODE=""
ENV PYTHONPYCACHEPREFIX=/tmp/clist-pycache
RUN --mount=type=cache,id=clist-uv-py315-trixie,target=/root/.cache/uv \
    uv sync --project / --locked --no-install-project --inexact --compile-bytecode
RUN apt-get update --error-on=any && apt-get install -y redis-server
CMD ["sh", "-c", "bash scripts/wait-for-postgres.bash; redis-server --daemonize yes --save '' --dir /tmp; scripts/watchdog.bash 'python manage.py rqworker system default parse_statistics parse_accounts' '**/*.py'; exec python manage.py runserver 0.0.0.0:10042"]

COPY config/ipython_config.py .
RUN ipython profile create
RUN cat ipython_config.py >> ~/.ipython/profile_default/ipython_config.py
RUN rm ipython_config.py


FROM base AS prod
ENV DJANGO_ENV_FILE=.env.prod
ENV SUPERVISOR_CRON_AUTOSTART=true
ENV SUPERVISOR_RQ_AUTOSTART=true
RUN apt-get update --error-on=any && apt-get install -y cron redis-server logrotate rsync

COPY src/ $APPDIR/
RUN python -c "from ranking.legacy_rating import warmup; warmup()"
RUN mkdir -p $APPDIR/logs/rqworker
RUN chmod +x $APPDIR/scripts/start-production.bash
RUN python -m compileall -q -j 0 $APPDIR

COPY config/cron /etc/cron.d/clist
RUN chmod 0644 /etc/cron.d/clist
RUN crontab /etc/cron.d/clist

COPY config/uwsgi.ini $APPDIR/

RUN mkdir /run/daphne

COPY config/redis.conf /etc/redis/redis.conf

COPY config/supervisord.conf /etc/supervisord.conf

COPY config/logrotate.conf /etc/logrotate.d/clist
RUN chmod 0644 /etc/logrotate.d/clist

ARG CLIST_REVISION=""
RUN if [ -n "$CLIST_REVISION" ]; then printf 'SENTRY_RELEASE=clist@%s\n' "$CLIST_REVISION" > /etc/clist-release.env; fi

CMD ["scripts/start-production.bash"]


FROM nginx:stable-alpine@sha256:8eb04fe3b385090e9aa02961f77398ad09b6bf33ab07f6669a5bb7acce22c0d3 AS nginx
RUN sed -i '1i load_module modules/ngx_http_js_module.so;' /etc/nginx/nginx.conf
# logrotate
RUN apk add --no-cache logrotate
COPY config/nginx/logrotate.d/nginx /etc/logrotate.d/nginx
RUN chmod 0644 /etc/logrotate.d/nginx
# cron
RUN apk add --no-cache logrotate dcron
COPY config/nginx/cron /etc/cron.d/nginx
RUN chmod 0644 /etc/cron.d/nginx
RUN crontab /etc/cron.d/nginx

CMD ["sh", "-c", "crond && exec nginx -g 'daemon off;'"]


FROM postgres:18-alpine3.24@sha256:0115267ab5a509022df9319c77be365cef335adb71556c75f60f5360ee247e71 AS postgres-base


FROM postgres-base AS postgres
# pg_repack
RUN apk add --no-cache --virtual .build-deps \
    gcc \
    g++ \
    make \
    musl-dev \
    postgresql-dev \
    git \
    lz4-dev \
    zlib-dev \
    bash \
    util-linux \
    gawk
RUN cd /tmp \
    && git clone --depth 1 --branch ver_1.5.3 https://github.com/reorg/pg_repack.git \
    && cd pg_repack \
    && make with_llvm=no \
    && make with_llvm=no install \
    && apk del .build-deps \
    && rm -rf /tmp/pg_repack
# numfmt
RUN apk add --no-cache coreutils
# cron
RUN apk add --no-cache dcron
COPY config/postgres/cron /etc/cron.d/postgres
RUN chmod 0644 /etc/cron.d/postgres
RUN crontab /etc/cron.d/postgres
# supervisord
RUN apk add --no-cache supervisor
COPY config/postgres/supervisord.conf /etc/supervisord.conf
# postgresql.conf
RUN mkdir -p /usr/src/clist/config/postgres
COPY config/postgres/postgresql.conf /usr/src/clist/config/postgres/postgresql.conf
RUN chown -R postgres:postgres /usr/src/clist/config/postgres
RUN chmod 644 /usr/src/clist/config/postgres/postgresql.conf

CMD ["supervisord", "-c", "/etc/supervisord.conf"]


FROM postgres AS backup
RUN apk add --no-cache python3 py3-pip \
    && python3 -m venv /opt/clist-backup \
    && /opt/clist-backup/bin/pip install --no-cache-dir rich==15.0.0
COPY --chmod=755 src/scripts/backup_postgres.py /usr/local/bin/backup-postgres

ENTRYPOINT ["/opt/clist-backup/bin/python", "/usr/local/bin/backup-postgres"]
CMD []
