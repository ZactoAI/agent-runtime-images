# hermes (non-root)

The upstream [Hermes Agent](https://github.com/NousResearch/hermes-agent) image,
started as its own `hermes` user (uid 10000) instead of root, for ClawUp agents
with mandates.

Why: a ClawUp agent with mandates runs only where its node enforces them, inside
OpenShell, which refuses a workload that starts as root. The stock image starts
as root and drops to `hermes` itself. An enforced launch carries no user or
entrypoint, so the image's own must be right: `USER 10000:10000`, entrypoint
`/bin/bash -c`, given ClawUp's bootstrap. Agents without mandates keep the stock
image.

- Upstream pin: `ARG HERMES_VERSION` in the Dockerfile.
- Published as `ghcr.io/<owner>/hermes-agent:<version without v>-<HERMES_REVISION>`,
  e.g. `ghcr.io/zactoai/hermes-agent:0.23.3-nonroot1` (see the publish workflow).
- ClawUp uses it through `PROVISIONER_HERMES_ENFORCED_IMAGE` (runtime provisioner).

Check a build:

```
docker build -t hermes-nonroot hermes
docker run --rm hermes-nonroot 'id -u; echo $HOME'   # 10000, /opt/data
```
