# Hermes for a ClawUp agent with mandates.
#
# Such an agent is to run as a policy-bound pod of ClawUp's one shared agents app
# (zkm-fleet#206), beside OpenClaw and TradingAgents. A policy-bound app runs
# every pod as one uid:gid, the policy's, and OpenClaw's and TradingAgents' images
# run as 1000:1000. A policy-bound pod also refuses a workload that starts as root,
# and it takes no entrypoint or workdir of its own. The stock image starts as root
# and drops to its `hermes` user (uid 10000) itself.
#
# This image is the same Hermes, with `hermes` renumbered to uid and gid 1000. It
# starts as `hermes` (home /opt/data), with `/bin/bash -c` as entrypoint, so
# ClawUp's provisioner gives it its bootstrap as the command. Its workdir is
# /opt/workspace, an empty directory of its own: OpenShell refuses a mount at or
# above a workload's workdir (/opt/data is its home, its disk and the stock image's
# VOLUME), and requires the workdir to be writable by the workload's user (the stock
# /opt/hermes, Hermes's code, belongs to root and stays so).
ARG HERMES_VERSION=v1.0.3
FROM nousresearch/hermes-agent:${HERMES_VERSION}

USER root
# Nothing else in the image already has uid or gid 1000. Only /opt/data, hermes's
# home, and /opt/workspace, its workdir, belong to hermes; usermod moves /opt/data,
# and the chown covers its group.
RUN set -eu; \
    ! getent passwd 1000 >/dev/null; ! getent group 1000 >/dev/null; \
    groupmod -g 1000 hermes; \
    usermod -u 1000 -g 1000 hermes; \
    chown -R 1000:1000 /opt/data; \
    install -d -o 1000 -g 1000 -m 0755 /opt/workspace; \
    # The stock entrypoint reads the uid hermes was built with (1.0+).
    if [ -f /etc/hermes/build-uid ]; then echo 1000 > /etc/hermes/build-uid; fi; \
    if find / -xdev \( -uid 10000 -o -gid 10000 \) -print -quit | grep -q .; then \
      echo "files still owned by uid or gid 10000" >&2; exit 1; \
    fi

ENV HOME=/opt/data
WORKDIR /opt/workspace
USER 1000:1000
ENTRYPOINT ["/bin/bash", "-c"]
CMD []
