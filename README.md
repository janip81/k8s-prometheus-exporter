# Prometheus Exporter

A generic Prometheus exporter container that dynamically loads and runs Python exporter scripts. Drop your `.py` scripts into a directory (or mount them as Kubernetes ConfigMaps) and the container handles scheduling, metric serving, and hot-reloading.

## How It Works

1. On startup, all `.py` files in `EXPORTERS_DIR` (default `/exporters`) are loaded.
2. Each script is executed in an isolated module with its own metric registry.
3. A scheduler runs each script's `collect()` function at its configured interval.
4. A file watcher detects changes and hot-reloads scripts without restarting the container.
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

Metrics are automatically prefixed with the exporter `name` and labeled with `__exporter__="<name>"`.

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
simple_test_value{type="random",__exporter__="simple_test"} 73.4
simple_test_value{type="fixed",__exporter__="simple_test"} 42.0
```

## Configuration

| Environment Variable | Default | Description |
|---|---|---|
| `EXPORTERS_DIR` | `/exporters` | Directory to load exporter scripts from |
| `METRICS_PORT` | `9100` | Port to serve metrics on |
| `LOG_LEVEL` | `INFO` | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `RELOAD_DEBOUNCE` | `5` | Seconds to wait after a file change before reloading |

## HTTP Endpoints

| Endpoint | Description |
|---|---|
| `/metrics` | Prometheus metrics (all exporters aggregated) |
| `/health` or `/healthz` | Liveness probe — always returns `200 OK` |
| `/ready` or `/readyz` | Readiness probe — `200` if at least one exporter is loaded, `503` otherwise |

## Internal Metrics

The container exposes its own health metrics:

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

Exporter scripts are delivered via ConfigMaps and mounted into the `/exporters` directory.

### 1. Create a ConfigMap with your exporter script

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: my-exporter
data:
  my_exporter.py: |
    # name: my_exporter
    # interval: 60

    up = Gauge('up', 'Service is up')

    def collect(registry):
        up.set(1)
```

### 2. Apply the manifests

```bash
kubectl apply -f kubernetes/serviceaccount.yaml
kubectl apply -f kubernetes/configmap-rancher-exporter.yaml  # or your own ConfigMap
kubectl apply -f kubernetes/deployment.yaml
kubectl apply -f kubernetes/service.yaml
```

### 3. Add additional ConfigMaps

Edit `kubernetes/deployment.yaml` and add entries under the `projected` volume:

```yaml
volumes:
  - name: exporters
    projected:
      sources:
        - configMap:
            name: rancher-exporter
            optional: true
        - configMap:
            name: my-exporter   # add here
            optional: true
```

Updating a ConfigMap triggers a hot-reload within `RELOAD_DEBOUNCE` seconds — no pod restart required.

## Building and Pushing

```bash
# Uses ghcr.io/janip81/k8s-exporter:latest by default
make image

# Override tag
make image IMAGE_TAG=v1.0.0
```

## Examples

| File | Description |
|---|---|
| `examples/simple_test.py` | Minimal example with a Gauge and Counter |
| `examples/rancher_cluster_status.py` | Queries the Rancher API for downstream cluster health |
