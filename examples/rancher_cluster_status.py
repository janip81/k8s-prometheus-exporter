# name: rancher_cluster_status
# interval: 60
# requires: requests,kubernetes

import logging
import os

logger = logging.getLogger(__name__)

# Metrics are automatically prefixed with exporter name
# and labeled with exporter="rancher_cluster_status"
cluster_state = Gauge('cluster_state', 'Downstream cluster state (1=active, 0=other)',
                      labelnames=['cluster_name', 'cluster_id', 'state'])
cluster_node_count = Gauge('cluster_node_count', 'Number of nodes in cluster',
                           labelnames=['cluster_name', 'cluster_id'])
cluster_ready = Gauge('cluster_ready', 'Whether cluster is ready (1=ready, 0=not ready)',
                      labelnames=['cluster_name', 'cluster_id'])
collection_errors = Counter('collection_errors', 'Number of collection errors',
                            labelnames=['error_type'])


def get_rancher_token():
    """Get Rancher API token from ServiceAccount or environment."""
    # Try environment variable first
    token = os.environ.get('RANCHER_TOKEN')
    if token:
        return token

    # Try ServiceAccount token
    token_path = '/var/run/secrets/kubernetes.io/serviceaccount/token'
    try:
        with open(token_path) as f:
            return f.read().strip()
    except FileNotFoundError:
        return None


def get_rancher_url():
    """Get Rancher API URL from environment or Kubernetes service discovery."""
    url = os.environ.get('RANCHER_URL')
    if url:
        return url.rstrip('/')

    # Default to local Rancher service if running in cattle-system
    return 'https://rancher.cattle-system.svc'


def collect(registry):
    """Collect Rancher cluster metrics."""
    import requests
    from urllib3.exceptions import InsecureRequestWarning
    requests.packages.urllib3.disable_warnings(category=InsecureRequestWarning)

    token = get_rancher_token()
    if not token:
        logger.warning("No Rancher token available")
        collection_errors.labels(error_type='no_token').inc()
        return

    rancher_url = get_rancher_url()
    headers = {'Authorization': f'Bearer {token}'}

    try:
        # Query Rancher management API for clusters
        response = requests.get(
            f'{rancher_url}/v3/clusters',
            headers=headers,
            verify=False,  # Skip TLS verification for internal traffic
            timeout=30
        )
        response.raise_for_status()
        data = response.json()

        for cluster in data.get('data', []):
            cluster_id = cluster.get('id', 'unknown')
            cluster_name = cluster.get('name', 'unknown')
            state = cluster.get('state', 'unknown')

            # Set state gauge (1 for current state, 0 for others)
            is_active = 1 if state == 'active' else 0
            cluster_state.labels(
                cluster_name=cluster_name,
                cluster_id=cluster_id,
                state=state
            ).set(is_active)

            # Set node count
            node_count = cluster.get('nodeCount', 0)
            cluster_node_count.labels(
                cluster_name=cluster_name,
                cluster_id=cluster_id
            ).set(node_count)

            # Set ready status based on conditions
            conditions = cluster.get('conditions', [])
            is_ready = any(
                c.get('type') == 'Ready' and c.get('status') == 'True'
                for c in conditions
            )
            cluster_ready.labels(
                cluster_name=cluster_name,
                cluster_id=cluster_id
            ).set(1 if is_ready else 0)

            logger.debug(f"Updated metrics for cluster {cluster_name}: state={state}, nodes={node_count}, ready={is_ready}")

    except requests.exceptions.ConnectionError as e:
        logger.error(f"Failed to connect to Rancher API: {e}")
        collection_errors.labels(error_type='connection_error').inc()
    except requests.exceptions.Timeout as e:
        logger.error(f"Rancher API request timed out: {e}")
        collection_errors.labels(error_type='timeout').inc()
    except requests.exceptions.HTTPError as e:
        logger.error(f"Rancher API HTTP error: {e}")
        collection_errors.labels(error_type='http_error').inc()
    except Exception as e:
        logger.error(f"Unexpected error collecting Rancher metrics: {e}")
        collection_errors.labels(error_type='unknown').inc()
