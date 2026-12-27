# Vibe-Trading runtime image for Zacto, for research, backtests and paper
# trading: the pinned Vibe-Trading release with its order paths taken out
# (patch.py), and the Zacto gateway shim (shim/vt_shim.py).
#
#   docker build -t clawup/vibetrading:0.1.21-shim1 -f vibetrading/Dockerfile vibetrading
#
# The provisioner's bootstrap (sh -lc) takes over PID 1, so there is no
# ENTRYPOINT. `node` (1000:1000) is the user the provisioner deploys as.

FROM python:3.11-slim@sha256:e031123e3d85762b141ad1cbc56452ba69c6e722ebf2f042cc0dc86c47c0d8b3 AS builder
ARG VIBE_VERSION=0.1.21
# The commit v0.1.21 names, and the sha256 of GitHub's archive of it.
ARG VIBE_COMMIT=8f0b16649b0f65b907e56e75d557acc45e01443b
ARG VIBE_SHA256=1bfd124edcee0b1aabed0a7fb08aa09fb9f82fa2dfc3283b8371b2158e4b8282
RUN apt-get update && apt-get install -y --no-install-recommends build-essential curl && rm -rf /var/lib/apt/lists/*
RUN set -eux; \
    curl -fsSL -o /tmp/v.tgz "https://github.com/HKUDS/Vibe-Trading/archive/${VIBE_COMMIT}.tar.gz"; \
    echo "$VIBE_SHA256  /tmp/v.tgz" | sha256sum -c -; \
    mkdir -p /src; tar -xzf /tmp/v.tgz -C /src --strip-components 1; \
    grep -qx "version = \"$VIBE_VERSION\"" /src/pyproject.toml; \
    python -m venv /opt/venv; \
    /opt/venv/bin/pip install --no-cache-dir --require-hashes -r /src/requirements-lock.txt
COPY patch.py /tmp/patch.py
COPY shim/zacto_mandates.py shim/zacto_api.py /src/agent/src/
RUN set -eux; \
    python3 /tmp/patch.py /src/agent; \
    mkdir -p /opt/vibe; \
    cp -r /src/agent /src/LICENSE /src/NOTICE /src/pyproject.toml /opt/vibe/; \
    rm -rf /opt/vibe/agent/tests; \
    find /opt/venv -type d \( -name tests -o -name test \) -path '*site-packages*' -prune -exec rm -rf {} +; \
    /opt/venv/bin/pip uninstall -y pip; \
    find /opt/venv -name __pycache__ -prune -exec rm -rf {} +; \
    /opt/venv/bin/python -m compileall -q /opt/venv /opt/vibe/agent || true

FROM python:3.11-slim@sha256:e031123e3d85762b141ad1cbc56452ba69c6e722ebf2f042cc0dc86c47c0d8b3
ARG VIBE_VERSION=0.1.21
# weasyprint's libraries and the fonts of its reports, and what the provisioner
# runs in the container (curl, ps).
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl procps fonts-dejavu-core fonts-noto-cjk \
      libcairo2 libfontconfig1 libgdk-pixbuf-2.0-0 libharfbuzz0b libpango-1.0-0 libpangoft2-1.0-0 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 1000 node && useradd -u 1000 -g node -m -s /bin/bash node \
    && install -d -o node -g node /home/node/.vibe-agent
COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /opt/vibe /opt/vibe
COPY shim/vt_shim.py /opt/vt-shim/vt_shim.py
ENV PATH=/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER node
WORKDIR /home/node
LABEL org.opencontainers.image.title="clawup-vibetrading" \
      org.opencontainers.image.description="Vibe-Trading ${VIBE_VERSION} (research, backtests, paper trading) + Zacto gateway shim"
