# Codex runtime image for Zacto: the pinned Codex release, the tools a coding
# agent expects (git, ripgrep, Node, Python), and the Zacto gateway shim
# (shim/cx_shim.py).
#
#   docker build -t clawup/codex:0.180.0-shim1 -f codex/Dockerfile codex
#
# The provisioner's bootstrap (sh -lc) takes over PID 1, so there is no
# ENTRYPOINT. `node` (1000:1000) is the user the provisioner deploys as.

FROM node:24-bookworm-slim
ARG CX_VERSION=0.180.0
ARG CX_SHA256_AMD64=5e71d014a798f154f0bf569f7b3b580b6506ddc3981fadbe8c7947c9bb8ea008
ARG CX_SHA256_ARM64=4ed8e88d543f90fb5d695303f739f3ec50a515cf1d8cf04f6c24e3d5c9b7409c
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl git jq less openssh-client procps python3 python3-pip python3-venv ripgrep unzip; \
    rm -rf /var/lib/apt/lists/*; \
    case "$(dpkg --print-architecture)" in \
      amd64) arch=x86_64; sum="$CX_SHA256_AMD64" ;; \
      arm64) arch=aarch64; sum="$CX_SHA256_ARM64" ;; \
      *) echo "no Codex build for this architecture" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/cx.tar.gz "https://github.com/openai/codex/releases/download/rust-v${CX_VERSION}/codex-${arch}-unknown-linux-musl.tar.gz"; \
    echo "$sum  /tmp/cx.tar.gz" | sha256sum -c -; \
    mkdir /tmp/cx; tar -xzf /tmp/cx.tar.gz -C /tmp/cx; \
    install -m 0755 "$(find /tmp/cx -type f -name 'codex*' | head -1)" /usr/local/bin/codex; \
    rm -rf /tmp/cx /tmp/cx.tar.gz; \
    ln -s codex /usr/local/bin/apply_patch; \
    ln -s python3 /usr/bin/python; \
    codex --version; \
    rm -rf /root/.codex /root/.cache
COPY shim/ /opt/cx-shim/
RUN install -D -m 0644 /opt/cx-shim/requirements.toml /etc/codex/requirements.toml; \
    install -d -o node -g node /home/node/.codex-agent
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER node
WORKDIR /home/node
LABEL org.opencontainers.image.title="clawup-codex" \
      org.opencontainers.image.description="Codex ${CX_VERSION} + Zacto gateway shim"
