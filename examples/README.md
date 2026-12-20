# IdeGYM Examples

Runnable examples showing how to integrate external environments with IdeGYM and how to use
IdeGYM features end to end.

`examples` is intentionally **not** part of the root uv workspace. The OpenEnv environment
packages bring in `camel-ai` → `openenv-core[core]` → `openai>=2.7.2`, which conflicts with
transitive dependencies of `idegym-backend-utils`. Keeping `examples` as a standalone project
with its own lock file lets uv resolve these dependencies independently.

## Available examples

| Example | Directory | Description |
|-------------|-----------|-------------|
| OpenEnv | [`openenv/`](openenv/README.md) | Run any [OpenEnv](https://github.com/meta-pytorch/OpenEnv)-compatible environment as a Kubernetes pod with WebSocket forwarding. Includes echo_env (smoke-test) and TBench2 (terminal benchmark). |
| Pod snapshots | [`snapshots/`](snapshots/README.md) | Snapshot a running server and restore a second server from it. GKE only; a standalone script pinned to the released client. |

---

## Setup

From the `examples/` directory:

```bash
# examples/
uv sync
```

If the HuggingFace Spaces require authentication, log in first:

```bash
uv tool install huggingface-hub
hf auth login
# examples/
uv sync
```

---

## Local cluster setup

All examples require a running IdeGYM orchestrator. The pod snapshot example needs a GKE deployment
(see [`snapshots/README.md`](snapshots/README.md)); for the others, the fastest way to get one locally is with
Minikube and pre-built GHCR images. See the full
[Local Deployment Guide](../website/docs/reference/local_deployment.md) for details and a locally-built
alternative.

From the **repository root**:

```bash
# repo root — start Minikube with gvisor sandbox and ingress
minikube start \
  --addons=gvisor,ingress \
  --container-runtime=containerd \
  --docker-opt containerd=/var/run/containerd/containerd.sock \
  --kubernetes-version=v1.35.0

# repo root — TEMPORARY WORKAROUND, remove once kubernetes/minikube#23709 is closed:
# the gvisor addon installs a broken runsc shim; replace it with a pinned gVisor release.
.github/scripts/pin-minikube-gvisor.sh

# repo root — create namespace
kubectl create namespace idegym

# repo root — deploy orchestrator and supporting services via the Helm chart.
# The orchestrator and bundled server images are public on GHCR, and the PostgreSQL subchart
# provisions its own credentials. See the Local Deployment Guide for the optional `regcred`
# (private environment images) and `tracing` Secrets.
helm dependency update charts/idegym
helm install idegym charts/idegym -n idegym

# repo root — map hostname (run once, persists across restarts)
echo "127.0.0.1 idegym.test" | sudo tee -a /etc/hosts

# Start tunnel — keep this terminal open
sudo minikube tunnel
```

Verify the orchestrator is up:

```bash
curl http://idegym.test/health
# {"status":"healthy"}
```

> [!NOTE]
> The local orchestrator at `http://idegym.test` requires no authentication.

---

## Troubleshooting

### `KeyError: 'ECHO_ENV_IMAGE_TAG'` (or `TBENCH2_IMAGE_TAG`)

The `examples/.env` file is missing or doesn't contain the variable. Copy it from the template
and fill in the values, or export the variable directly:

```bash
# examples/
cp .env.example .env
# then edit .env
```

```bash
export ECHO_ENV_IMAGE_TAG=echo-env:local
```

### Pod stuck in `ImagePullBackOff`

The image tag isn't available inside the cluster. Reload it:

```bash
minikube image load echo-env:local
minikube image ls | grep echo-env   # verify
```

### `gvisor` runtime class not found

The examples set `runtime_class_name="gvisor"`. Either start Minikube with `--addons=gvisor`
(included in the command above) or remove the `runtime_class_name` argument from the example to
run without sandboxing.

### `FailedCreatePodSandBox ... failed to start shim`

The `gvisor` addon installed a broken `runsc` shim
([kubernetes/minikube#23709](https://github.com/kubernetes/minikube/issues/23709)). Run
`.github/scripts/pin-minikube-gvisor.sh` after every `minikube start`. This is a temporary
workaround: remove it once the upstream issue is closed.

### Orchestrator unreachable

Make sure `sudo minikube tunnel` is running in a separate terminal:

```bash
curl http://idegym.test/health
```

See [Local Deployment Guide — Troubleshooting](../website/docs/reference/local_deployment.md#troubleshooting)
for more.
