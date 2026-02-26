# Prometheus Exporter

A generic Prometheus exporter container that dynamically loads and runs Python exporter scripts. Write a `.py` script, put it in a labeled Kubernetes ConfigMap in any namespace, and the container picks it up automatically — no restarts, no Deployment changes.

## How It Works

1. On startup all `.py` files in `EXPORTERS_DIR` (default `/exporters`) are loaded.
2. The container also watches the Kubernetes API for ConfigMaps labeled `prometheus-exporter=true` across namespaces. When one appears, changes, or is deleted the exporter scripts inside are hot-loaded/reloaded/removed automatically.
3. Each script runs in an isolated module with its own metric registry.
4. A scheduler calls each script's `collect()` function at its configured interval.
5. Aggregated metrics are served at `:9100/metrics`.

## Writing an Exporter Script

Scripts must have a header block and a `collect()` function.

### Header

```python
# name: my_exporter        # required: unique name, used as metric prefix
# interval: 60             # optional: collection interval in seconds (default: 60)
# requires: requests,boto3 # optional: comma-separated pip packages needed
```

### Injected Globals

The container injects these into your script's namespace — no imports needed:

| Name | Type | Description |
|------|------|-------------|
| `Gauge` | class | `prometheus_client.Gauge` (auto-prefixed) |
| `Counter` | class | `prometheus_client.Counter` (auto-prefixed) |
| `Histogram` | class | `prometheus_client.Histogram` (auto-prefixed) |
| `Summary` | class | `prometheus_client.Summary` (auto-prefixed) |
| `registry` | `CollectorRegistry` | Isolated registry for this exporter |

Metrics are automatically prefixed with the exporter `name` and labeled with `exporter="<name>"`.

### `collect(registry)` Function

Called on every interval. Must accept the `registry` argument (even if unused).

### Minimal Example

```python
# name: simple_test
# interval: 10

import random

test_gauge = Gauge('value', 'A test gauge value', labelnames=['type'])

def collect(registry):
    test_gauge.labels(type='random').set(random.random() * 100)
    test_gauge.labels(type='fixed').set(42)
```

This produces metrics like:
```
simple_test_value{type="random",exporter="simple_test"} 73.4
simple_test_value{type="fixed",exporter="simple_test"} 42.0
```

## Configuration

| Environment Variable | Default | Description |
|---|---|---|
| `EXPORTERS_DIR` | `/exporters` | Directory to load exporter scripts from |
| `METRICS_PORT` | `9100` | Port to serve metrics on |
| `LOG_LEVEL` | `INFO` | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `RELOAD_DEBOUNCE` | `5` | Seconds to wait after a file change before reloading |
| `CONFIGMAP_LABEL_SELECTOR` | _(unset)_ | Label selector for auto-discovery (e.g. `prometheus-exporter=true`). Required to enable ConfigMap watching. |
| `POD_NAMESPACE` | _(Downward API)_ | Pod's own namespace. Injected automatically — do not set manually. |
| `ALLOWLIST_CONFIGMAP` | `prometheus-exporter-config` | Name of the ConfigMap (in `POD_NAMESPACE`) that holds the trusted namespace list. |
| `CONFIGMAP_WORK_DIR` | `/tmp/configmap-exporters` | Writable directory where ConfigMap scripts are staged before loading. |

## HTTP Endpoints

| Endpoint | Description |
|---|---|
| `/metrics` | Prometheus metrics (all exporters aggregated) |
| `/health` or `/healthz` | Liveness probe — always returns `200 OK` |
| `/ready` or `/readyz` | Readiness probe — `200` if at least one exporter is loaded, `503` otherwise |

## Internal Metrics

| Metric | Labels | Description |
|---|---|---|
| `prometheus_exporter_up` | `exporter` | `1` if last collection succeeded, `0` if it errored |
| `prometheus_exporter_last_error` | `exporter` | `1` if last collection had an error, `0` otherwise |

## Running Locally

```bash
# Build the image
docker build -t prometheus-exporter .

# Run with an exporter script
docker run -p 9100:9100 \
  -v ./examples:/exporters:ro \
  prometheus-exporter

# Check metrics
curl http://localhost:9100/metrics
```

## Kubernetes Deployment

Exporter scripts are delivered as labeled ConfigMaps. The pod discovers them automatically — **no Deployment changes required when adding, updating, or removing exporters**.

### 1. Deploy the exporter

```bash
kubectl apply -f kubernetes/serviceaccount.yaml
kubectl apply -f kubernetes/configmap-exporter-config.yaml
kubectl apply -f kubernetes/deployment.yaml
kubectl apply -f kubernetes/service.yaml
```

### 2. Configure trusted namespaces

The allowed namespaces list lives in `kubernetes/configmap-exporter-config.yaml`:

```yaml
data:
  allowed_namespaces: "monitoring,production"
```

Edit and apply this ConfigMap at any time — changes take effect within seconds, no pod restart needed:

```bash
kubectl edit configmap prometheus-exporter-config -n <pod-namespace>
```

### 3. Add an exporter — just create a labeled ConfigMap

Create a ConfigMap in any **trusted** namespace with the label `prometheus-exporter: "true"`:

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: my-exporter
  namespace: monitoring          # must be in the allowed_namespaces list
  labels:
    prometheus-exporter: "true"  # required for auto-discovery
data:
  my_exporter.py: |
    # name: my_exporter
    # interval: 60
    # requires: requests

    up = Gauge('up', 'Service is up')

    def collect(registry):
        up.set(1)
```

```bash
kubectl apply -f my-exporter-configmap.yaml
```

The pod logs `Loaded exporter 'my_exporter.py' from ConfigMap monitoring/my-exporter` within seconds. To update the script, edit the ConfigMap — it reloads automatically. To remove it, delete the ConfigMap.

A single ConfigMap can contain multiple `.py` files; each is loaded as an independent exporter.

## Security

### Namespace allowlist

Only ConfigMaps from namespaces listed in `prometheus-exporter-config` are loaded. This limits code execution to namespaces where you control write access. The list is enforced at the application level; for a stronger guarantee, replace the `configmaps` ClusterRole rule with a namespace-scoped Role + RoleBinding (see the commented example in `kubernetes/serviceaccount.yaml`).

### Static script validation

Before any script is written to disk or loaded, the container performs AST-based static analysis and rejects scripts that contain:

- Blocked imports: `subprocess`, `ctypes`, `pickle`, `importlib`, `multiprocessing`, and others
- Dangerous built-in calls: `exec()`, `eval()`, `__import__()`, `compile()`
- Dangerous `os.*` calls: `os.system()`, `os.fork()`, `os.execv()`, `os.popen()`, and variants

A rejected script is logged with each violation listed and never executed:

```
SECURITY: Rejected 'bad_script.py' from ConfigMap monitoring/evil — 1 violation(s):
  - Line 3: blocked import 'subprocess'
```

> **Note:** Static analysis is a defense-in-depth layer, not a sandbox. The primary security boundary is Kubernetes RBAC — restrict who can create or update ConfigMaps in trusted namespaces.

## Building and Pushing

```bash
# Uses ghcr.io/janip81/k8s-prometheus-exporter:latest by default
make image

# Override tag
make image IMAGE_TAG=v1.0.0
```

## Examples

| File | Description |
|---|---|
| `examples/simple_test.py` | Minimal example with a Gauge and Counter |
| `examples/rancher_cluster_status.py` | Queries the Rancher API for downstream cluster health |
| `kubernetes/configmap-rancher-exporter.yaml` | Example exporter ConfigMap with the discovery label |
