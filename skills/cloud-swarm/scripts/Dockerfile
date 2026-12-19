FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive \
    GEMINI_HOME=/home/worker/.gemini \
    AGYSTACK_PLUGIN_DIR=/home/worker/.gemini/config/plugins/agystack \
    TLA2TOOLS_JAR=/opt/agystack/tla2tools-1.7.4.jar \
    TLA2TOOLS=/opt/agystack/tla2tools-1.7.4.jar \
    JAVA_TOOL_OPTIONS="-XX:MaxRAMPercentage=45.0"

ARG TLA2TOOLS_SHA256=936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88
ARG NODE_VERSION=22.24.0
ARG BUN_VERSION=1.3.14
ARG ESLINT_VERSION=10.17.0

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    git-lfs \
    curl \
    zip \
    unzip \
    xz-utils \
    ca-certificates \
    gnupg \
    bubblewrap \
    util-linux \
    procps \
    openjdk-21-jdk-headless \
    && rm -rf /usr/lib/jvm/java-21-openjdk-*/jmods \
    && mkdir -p /etc/apt/keyrings /opt/agystack \
    && arch="$(dpkg --print-architecture)" \
    && case "${arch}" in \
        amd64) \
            node_arch="linux-x64"; \
            node_sha="d97f6cf3dcda8aac8401ffc168b0e6b6debb387a10816752e40e4bc88de33fa2"; \
            bun_dir="bun-linux-x64"; \
            bun_sha="951ee2aee855f08595aeec6225226a298d3fea83a3dcd6465c09cbccdf7e848f" ;; \
        arm64) \
            node_arch="linux-arm64"; \
            node_sha="2c80687029b236cb3db838be270e061391b6cee0bf32ac9aa303a3f15c405152"; \
            bun_dir="bun-linux-aarch64"; \
            bun_sha="a27ffb63a8310375836e0d6f668ae17fa8d8d18b88c37c821c65331973a19a3b" ;; \
        *) echo "Unsupported architecture: ${arch}" >&2; exit 1 ;; \
    esac \
    && curl -fsSL -o /tmp/node.tar.xz "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-${node_arch}.tar.xz" \
    && echo "${node_sha}  /tmp/node.tar.xz" | sha256sum -c - \
    && tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1 \
    && rm -f /tmp/node.tar.xz \
    && node --version && npm --version \
    && npm install -g --no-audit --no-fund --ignore-scripts "eslint@${ESLINT_VERSION}" \
    && eslint --version \
    && npm cache clean --force \
    && curl -fsSL -o /tmp/bun.zip "https://github.com/oven-sh/bun/releases/download/bun-v${BUN_VERSION}/${bun_dir}.zip" \
    && echo "${bun_sha}  /tmp/bun.zip" | sha256sum -c - \
    && unzip -j /tmp/bun.zip "${bun_dir}/bun" -d /usr/local/bin \
    && chmod 0755 /usr/local/bin/bun \
    && rm -f /tmp/bun.zip \
    && bun --version \
    && curl -fsSL -o /opt/agystack/tla2tools-1.7.4.jar https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar \
    && echo "${TLA2TOOLS_SHA256}  /opt/agystack/tla2tools-1.7.4.jar" | sha256sum -c - \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -u 1000 -s /bin/bash worker \
    && git lfs install --system

WORKDIR /app

COPY requirements.txt /app/requirements.txt
COPY requirements-tools.txt /app/requirements-tools.txt
RUN pip install --no-cache-dir -r /app/requirements.txt \
    && pip install --no-cache-dir --require-hashes -r /app/requirements-tools.txt

COPY cloud_worker.py /app/cloud_worker.py
COPY exec_router.py /app/exec_router.py
COPY spot_runner.py /app/spot_runner.py
COPY action_cache.py /app/action_cache.py
COPY storage_uploader.py /app/storage_uploader.py
COPY storage_messenger.py /app/storage_messenger.py
COPY worker /app/worker

COPY skills /home/worker/.gemini/config/plugins/agystack/skills
COPY rules /home/worker/.gemini/config/plugins/agystack/rules
COPY agents /home/worker/.gemini/config/plugins/agystack/agents

RUN mkdir -p /workspace /home/worker/.gemini/config/plugins/agystack \
    /home/worker/.cache/agystack-tla /home/worker/.cache/h2f-tla \
    && cp /opt/agystack/tla2tools-1.7.4.jar /home/worker/.cache/agystack-tla/tla2tools-1.7.4.jar \
    && cp /opt/agystack/tla2tools-1.7.4.jar /home/worker/.cache/h2f-tla/tla2tools-1.7.4.jar \
    && chown -R worker:worker /workspace /app /home/worker /opt/agystack

USER worker

ENTRYPOINT ["python", "/app/cloud_worker.py"]
