# Goose runtime image for Zacto: the pinned Goose release, the tools an agent
# expects (git, ripgrep, Node, Python), and the Zacto gateway shim
# (shim/gs_shim.py).
#
#   docker build -t clawup/goose:1.64.0-shim1 -f goose/Dockerfile goose
#
# The provisioner's bootstrap (sh -lc) takes over PID 1, so there is no
# ENTRYPOINT. `node` (1000:1000) is the user the provisioner deploys as.

FROM node:24-bookworm-slim
ARG GOOSE_VERSION=1.64.0
ARG GOOSE_SHA256_AMD64=a0a1f491f9adf74ed78ba81c0b75465aac3d7ff41dade4ff38c818336ad36b00
ARG GOOSE_SHA256_ARM64=a07eded07570c758fa02942dadbdb86a2496c9361fad800a51eeae352fe657e3
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl git jq less openssh-client procps python3 python3-pip python3-venv ripgrep unzip; \
    rm -rf /var/lib/apt/lists/*; \
    case "$(dpkg --print-architecture)" in \
      amd64) arch=x86_64; sum="$GOOSE_SHA256_AMD64" ;; \
      arm64) arch=aarch64; sum="$GOOSE_SHA256_ARM64" ;; \
      *) echo "no Goose build for this architecture" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/goose.tar.gz "https://github.com/aaif-goose/goose/releases/download/v${GOOSE_VERSION}/goose-${arch}-unknown-linux-gnu.tar.gz"; \
    echo "$sum  /tmp/goose.tar.gz" | sha256sum -c -; \
    mkdir /tmp/goose; tar -xzf /tmp/goose.tar.gz -C /tmp/goose; \
    install -m 0755 /tmp/goose/goose /usr/local/bin/goose; \
    rm -rf /tmp/goose /tmp/goose.tar.gz; \
    ln -s python3 /usr/bin/python; \
    goose --version; \
    rm -rf /root/.config /root/.local /root/.cache
COPY shim/ /opt/gs-shim/
# Goose's own root folder (GOOSE_PATH_ROOT) is root's, with the mandates hook in
# it; what Goose writes goes on to the agent's state.
RUN set -eux; \
    for d in config data state; do ln -s "/home/node/.goose-agent/goose/$d" "/opt/gs-shim/root/$d"; done; \
    chmod -R go-w /opt/gs-shim; \
    install -d -o node -g node /home/node/.goose-agent
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER node
WORKDIR /home/node
LABEL org.opencontainers.image.title="clawup-goose" \
      org.opencontainers.image.description="Goose ${GOOSE_VERSION} + Zacto gateway shim"
