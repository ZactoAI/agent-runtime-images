# OpenCode runtime image for Zacto: the pinned OpenCode release, the tools a
# coding agent expects (git, ripgrep, Node, Python), and the Zacto gateway shim
# (shim/oc_shim.py).
#
#   docker build -t clawup/opencode:2.6.7-shim1 -f opencode/Dockerfile opencode
#
# The provisioner's bootstrap (sh -lc) takes over PID 1, so there is no
# ENTRYPOINT. `node` (1000:1000) is the user the provisioner deploys as.

FROM node:24-bookworm-slim
ARG OC_VERSION=v2.6.7
ARG OC_SHA256_AMD64=528ca8f31e1260ac12e3a1898227637fec5254fd0286f0b56dbe740b8ba87217
ARG OC_SHA256_ARM64=0dfa90d9c80b232d017b6d14432306e47ed491eb9e99efdf2a8c2b4e261ee184
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl git jq less openssh-client procps python3 python3-pip python3-venv ripgrep unzip; \
    rm -rf /var/lib/apt/lists/*; \
    case "$(dpkg --print-architecture)" in \
      amd64) asset=opencode-linux-x64-baseline; sum="$OC_SHA256_AMD64" ;; \
      arm64) asset=opencode-linux-arm64; sum="$OC_SHA256_ARM64" ;; \
      *) echo "no OpenCode build for this architecture" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/oc.tar.gz "https://github.com/anomalyco/opencode/releases/download/${OC_VERSION}/${asset}.tar.gz"; \
    echo "$sum  /tmp/oc.tar.gz" | sha256sum -c -; \
    mkdir /tmp/oc; tar -xzf /tmp/oc.tar.gz -C /tmp/oc; \
    install -m 0755 "$(find /tmp/oc -type f -name opencode | head -1)" /usr/local/bin/opencode; \
    rm -rf /tmp/oc /tmp/oc.tar.gz; \
    opencode --version; \
    rm -rf /root/.local /root/.cache /root/.config
COPY shim/ /opt/oc-shim/
RUN install -d -o node -g node /home/node/.opencode-agent
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER node
WORKDIR /home/node
LABEL org.opencontainers.image.title="clawup-opencode" \
      org.opencontainers.image.description="OpenCode ${OC_VERSION} + Zacto gateway shim"
