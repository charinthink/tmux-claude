FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends tmux procps \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY tmux_web ./tmux_web
RUN pip install --no-cache-dir . \
 && useradd -m app \
 && mkdir /data && chown app /data
USER app
ENV HOST=0.0.0.0 PORT=8088 TOKEN_FILE=/data/token WORKERS_FILE=/data/workers.json
VOLUME /data
EXPOSE 8088
CMD ["tmux-web"]
