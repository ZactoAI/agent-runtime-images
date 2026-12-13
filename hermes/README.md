# hermes (non-root, uid 1000)

The upstream [Hermes Agent](https://github.com/NousResearch/hermes-agent) image,
with its `hermes` user renumbered to uid and gid 1000 and started as that user
instead of root, for ClawUp agents with mandates.

Why: a ClawUp agent with mandates is to run as a policy-bound pod of ClawUp's
one shared agents app, so that its node checks its outgoing HTTP against its
mandates. A policy-bound app runs all its pods as one `uid:gid`, the
policy's. OpenClaw and TradingAgents run as 1000:1000, and Hermes upstream is
10000. A policy-bound pod also refuses a workload that starts as root, and it
takes no entrypoint or workdir of its own. The stock image starts as root and
drops to `hermes` itself. So the image's own settings must be right:
`USER 1000:1000`, home `/opt/data`, and entrypoint `/bin/bash -c`, given
ClawUp's bootstrap as the command. The workdir is `/opt/workspace`, an empty
directory owned by 1000:1000, because OpenShell refuses two others:
- **`/opt/data`:** its Docker driver refuses a mount at or above a workload's
  workdir, and `/opt/data` is the agent's disk (and the stock image's `VOLUME`).
- **`/opt/hermes`:** its supervisor requires the workdir to be writable by the
  workload's user, and the stock `/opt/hermes` (Hermes's code) belongs to root.

Agents without mandates keep the stock image.

- Upstream pin: `ARG HERMES_VERSION` in the Dockerfile.
- Published as `ghcr.io/<owner>/hermes-agent:<version without v>-<HERMES_REVISION>`,
  e.g. `ghcr.io/zactoai/hermes-agent:0.23.3-nonroot4` (see the publish workflow).
  Earlier builds, each refused by a policy-bound pod:
  - `0.23.3-nonroot3`: workdir `/opt/hermes`, owned by root.
  - `0.23.3-nonroot2`: workdir `/opt/data`.
  - `0.23.3-nonroot1`: runs as uid 10000.
- A disk written by an agent on the stock image (uid 10000) is not this image's:
  an agent moves to it through ClawUp's backup and restore, onto a new disk.

Check a build:

```
docker build -t hermes-nonroot hermes
docker run --rm hermes-nonroot 'echo "$(id -u):$(id -g) $HOME $(pwd)"; touch .probe && rm .probe; hermes --version'   # 1000:1000 /opt/data /opt/workspace
```
