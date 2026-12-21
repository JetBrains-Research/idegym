# Pod Snapshots

[`pod_snapshot_example.py`](pod_snapshot_example.py) walks through the pod snapshot round trip:
it starts a server, writes a file, snapshots the server, stops it, then starts a second server
from the snapshot and checks that the file is already there.

The script is a standalone [PEP 723](https://peps.python.org/pep-0723/) script pinned to the
released `idegym-client` from PyPI, so it does not need `uv sync` or a checkout of the
repository beyond this one file.

---

## Prerequisites

Pod snapshots are **GKE-only**. Before running the example you need:

- An IdeGYM orchestrator on GKE deployed with pod snapshots enabled — follow
  [Remote Deployment → Pod Snapshots](../../website/docs/reference/remote_deployment.md#step-10-pod-snapshots-gke-only-optional).
  The local Minikube deployment cannot run this example.
- Nodes the servers can be snapshotted on. The script sets both of these on each server:
  - the **`gvisor` runtime class** — the orchestrator only snapshots servers that run under gVisor;
  - a **non-E2 machine family** — GKE does not support pod snapshots on E2 machine types, and a
    restore must land on the same machine series and CPU architecture as the snapshot. The
    script pins `cloud.google.com/machine-family` (default `n2`) on both servers, so your
    cluster must be able to provision that family.

  See [GKE pod snapshots — Limitations](https://docs.cloud.google.com/kubernetes-engine/docs/concepts/pod-snapshots#limitations)
  for the full list, including GPU and TPU restrictions.
- [uv](https://docs.astral.sh/uv/) installed.

A restore only succeeds when the second server's configuration matches the snapshotted one
exactly — same image, name, runtime class, root flag, resources, and node placement. If you change
`SERVER_CONFIG` in the script, both servers pick up the change. See
[Orchestrator → Pod Snapshots](../../orchestrator/README.md#pod-snapshots-checkpointrestore) for how
snapshots are identified and restored.

---

## Configure

The script reads its settings from the environment, or from `examples/.env` (see
[`.env.example`](../.env.example)):

| Variable | Required | Default | Description |
|---|---|---|---|
| `IDEGYM_ORCHESTRATOR_URL` | yes | — | URL of your orchestrator |
| `IDEGYM_AUTH_USERNAME` | yes | — | Orchestrator basic-auth username |
| `IDEGYM_AUTH_PASSWORD` | yes | — | Orchestrator basic-auth password |
| `IDEGYM_NAMESPACE` | no | `idegym` | Kubernetes namespace the servers run in |
| `IDEGYM_SNAPSHOT_IMAGE` | no | `ghcr.io/jetbrains-research/idegym/server-debian-bookworm-20250520-slim:0.13.1` | Server image |
| `IDEGYM_SNAPSHOT_MACHINE_FAMILY` | no | `n2` | GKE machine family both servers are pinned to |

```bash
export IDEGYM_ORCHESTRATOR_URL=https://idegym.example.com
export IDEGYM_AUTH_USERNAME=...
export IDEGYM_AUTH_PASSWORD=...
```

---

## Run

From the `examples/` directory:

```bash
# examples/
uv run snapshots/pod_snapshot_example.py
```

`uv` reads the dependency block at the top of the script and runs it in its own environment.

---

## Cleanup

The script cleans up after itself, on success and on failure alike:

- Both servers are started with `close_action=ServerCloseAction.STOP`, so each one is stopped and
  its Kubernetes resources deleted when its block exits, including on an exception.
- Leaving the `IdeGYMClient` context deregisters the client, which stops any server it still
  owns — this covers a run interrupted while a server was still starting.
- Ctrl+C and `SIGTERM` cancel the run instead of killing it, so the steps above still run.
  Pressing Ctrl+C a second time, or `SIGKILL`, skips them.

The **snapshot itself is kept**: the orchestrator has no endpoint to delete one. GKE removes it
according to the chart's `podSnapshot.retentionConfig` and `podSnapshot.snapshotGroupingRules`
(see [`charts/idegym/values.yaml`](../../charts/idegym/values.yaml)). To delete it sooner, the
script prints the `kubectl delete` command for the snapshot it took.

If a run was killed before it could clean up, find what is left over with:

```bash
kubectl get pods,podsnapshots -n "${IDEGYM_NAMESPACE:-idegym}" | grep pod-snapshot-example
```
