# Hermes for a ClawUp agent with mandates.
#
# The stock image starts as root and drops to its `hermes` user itself (s6-overlay).
# OpenShell, which enforces an agent's mandates on its node, refuses a workload
# that starts as root, and an enforced launch carries no user or entrypoint of its
# own. This image is the same Hermes, started as `hermes` (uid 10000, home
# /opt/data), with `/bin/bash -c` as entrypoint: ClawUp's provisioner gives it the
# bootstrap, as it already runs the stock image as uid 10000 with
# `--entrypoint /bin/bash -c` (ClawUp runtime-provisioner/runtime_hermes.go).
ARG HERMES_VERSION=v0.23.3
FROM nousresearch/hermes-agent:${HERMES_VERSION}

ENV HOME=/opt/data
WORKDIR /opt/data
USER 10000:10000
ENTRYPOINT ["/bin/bash", "-c"]
CMD []
