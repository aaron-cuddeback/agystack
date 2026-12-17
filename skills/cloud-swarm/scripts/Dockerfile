FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive \
    GEMINI_HOME=/home/worker/.gemini \
    AGYSTACK_PLUGIN_DIR=/home/worker/.gemini/config/plugins/agystack \
    TLA2TOOLS_JAR=/opt/agystack/tla2tools-1.7.4.jar \
    TLA2TOOLS=/opt/agystack/tla2tools-1.7.4.jar \
    JAVA_TOOL_OPTIONS="-XX:MaxRAMPercentage=45.0"

ARG TLA2TOOLS_SHA256=936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    git-lfs \
    curl \
    zip \
    unzip \
    ca-certificates \
    gnupg \
    bubblewrap \
    util-linux \
    procps \
    openjdk-21-jdk-headless \
    && rm -rf /usr/lib/jvm/java-21-openjdk-*/jmods \
    && mkdir -p /etc/apt/keyrings /opt/agystack \
    && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && curl -fsSL https://bun.sh/install | BUN_INSTALL=/usr/local bash \
    && curl -fsSL -o /opt/agystack/tla2tools-1.7.4.jar https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar \
    && echo "${TLA2TOOLS_SHA256}  /opt/agystack/tla2tools-1.7.4.jar" | sha256sum -c - \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -u 1000 -s /bin/bash worker \
    && git lfs install --system

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt ruff pytest

COPY cloud_worker.py /app/cloud_worker.py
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
