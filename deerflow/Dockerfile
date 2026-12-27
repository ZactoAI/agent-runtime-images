# DeerFlow runtime image for Zacto: the harness of the pinned DeerFlow release
# (its agent, as a library) with its locked dependencies, the tools its agent
# uses (git, ripgrep, Node, Python), and the Zacto gateway shim (shim/df_shim.py).
#
#   docker build -t clawup/deerflow:2.2.0-shim1 -f deerflow/Dockerfile deerflow
#
# The provisioner's bootstrap (sh -lc) takes over PID 1, so there is no
# ENTRYPOINT. `node` (1000:1000) is the user the provisioner deploys as.

FROM python:3.12-slim-bookworm AS build
ARG DEERFLOW_VERSION=2.2.0
ARG DEERFLOW_COMMIT=58fc5bd5b8e6ea46538e9481ba06ca2a46e14e2a
ARG DEERFLOW_SHA256=604f0035b8bd1e8c56dcfcea406c8b8c81c0db670d8c9af68b4b611e26c6e696
RUN set -eux; \
    apt-get update; apt-get install -y --no-install-recommends ca-certificates curl; \
    pip install --no-cache-dir uv==0.9.18; \
    curl -fsSL -o /tmp/df.tgz "https://codeload.github.com/bytedance/deer-flow/tar.gz/${DEERFLOW_COMMIT}"; \
    echo "$DEERFLOW_SHA256  /tmp/df.tgz" | sha256sum -c -; \
    mkdir /opt/src; tar -xzf /tmp/df.tgz -C /opt/src --strip-components=1; \
    grep -qx "version = \"$DEERFLOW_VERSION\"" /opt/src/backend/packages/harness/pyproject.toml; \
    cd /opt/src/backend; \
    UV_PROJECT_ENVIRONMENT=/opt/deerflow UV_PYTHON=/usr/local/bin/python3 UV_LINK_MODE=copy UV_COMPILE_BYTECODE=0 \
      uv sync --frozen --no-dev --no-editable --package deerflow-harness
# Cloud sandboxes, other databases and servers, speech: DeerFlow loads them only
# for features the shim leaves off.
# (prune.txt; the tests build the agent without them.)
COPY prune.txt /tmp/prune.txt
RUN uv pip uninstall --python /opt/deerflow/bin/python3 -r /tmp/prune.txt; \
    mkdir /opt/df-skills /opt/df-skills/public; cd /opt/src/skills/public; \
    # The skills that need no key of their own and no other service.
    cp -r academic-paper-review code-documentation consulting-analysis data-analysis deep-research \
      frontend-design github-deep-research newsletter-generation systematic-literature-review web-design-guidelines /opt/df-skills/public/; \
    cp /opt/src/LICENSE /opt/deerflow/LICENSE; \
    find /opt/deerflow -name tests -type d -path '*site-packages*' -prune -exec rm -rf {} +; \
    find /opt/deerflow -name __pycache__ -type d -prune -exec rm -rf {} +

FROM python:3.12-slim-bookworm
ARG DEERFLOW_VERSION=2.2.0
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl git jq less nodejs openssh-client procps ripgrep unzip; \
    rm -rf /var/lib/apt/lists/*; \
    groupadd -g 1000 node; useradd -m -u 1000 -g 1000 -s /bin/bash node
COPY --from=build /opt/deerflow /opt/deerflow
COPY --from=build /opt/df-skills /opt/df-skills
COPY shim/ /opt/df-shim/
# Compiled here: the agent's user can't write it, and it halves the start.
RUN /opt/deerflow/bin/python3 -m compileall -q -j 0 /opt/deerflow/lib /opt/df-shim || true; \
    install -d -o node -g node /home/node/.deerflow-agent; \
    ln -s /home/node/.deerflow-agent/user-data /mnt/user-data; \
    ln -s /opt/df-skills /mnt/skills
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER node
WORKDIR /home/node
LABEL org.opencontainers.image.title="clawup-deerflow" \
      org.opencontainers.image.description="DeerFlow ${DEERFLOW_VERSION} + Zacto gateway shim"
