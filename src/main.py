#!/usr/bin/env python3
"""Entry point for the Prometheus Exporter container."""

import logging
import os
import signal
import sys
import time
from pathlib import Path

from .exporter_loader import ExporterManager
from .scheduler import ExporterScheduler
from .watcher import DirectoryWatcher
from .metrics_server import MetricsServer
from .configmap_watcher import ConfigMapWatcher, NamespaceAllowlistWatcher

# Configure logging
log_level = os.environ.get('LOG_LEVEL', 'INFO').upper()
logging.basicConfig(
    level=getattr(logging, log_level, logging.INFO),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)

logger = logging.getLogger(__name__)


def _pod_namespace() -> str:
    """Detect the pod's own namespace (Downward API file or env fallback)."""
    # Populated by the Downward API in the Deployment (fieldRef: metadata.namespace)
    ns = os.environ.get('POD_NAMESPACE', '')
    if ns:
        return ns
    # Fallback: in-cluster SA namespace file
    try:
        return Path('/var/run/secrets/kubernetes.io/serviceaccount/namespace').read_text().strip()
    except OSError:
        return 'default'


def main():
    """Main entry point."""
    # Core configuration
    exporters_dir = Path(os.environ.get('EXPORTERS_DIR', '/exporters'))
    metrics_port = int(os.environ.get('METRICS_PORT', '9100'))
    reload_debounce = float(os.environ.get('RELOAD_DEBOUNCE', '5'))

    # ConfigMap auto-discovery
    configmap_label_selector = os.environ.get('CONFIGMAP_LABEL_SELECTOR', '')
    configmap_work_dir = Path(os.environ.get('CONFIGMAP_WORK_DIR', '/tmp/configmap-exporters'))

    # Namespace allowlist — read live from a ConfigMap in the pod's own namespace.
    # Name of the config ConfigMap (must exist in the pod's namespace).
    allowlist_configmap = os.environ.get('ALLOWLIST_CONFIGMAP', 'prometheus-exporter-config')
    pod_ns = _pod_namespace()

    logger.info("Starting Prometheus Exporter")
    logger.info(f"  Exporters directory:  {exporters_dir}")
    logger.info(f"  Metrics port:         {metrics_port}")
    logger.info(f"  Reload debounce:      {reload_debounce}s")
    logger.info(f"  Log level:            {log_level}")
    if configmap_label_selector:
        logger.info(f"  ConfigMap selector:   {configmap_label_selector}")
        logger.info(f"  ConfigMap work dir:   {configmap_work_dir}")
        logger.info(f"  Allowlist ConfigMap:  {pod_ns}/{allowlist_configmap}")

    # Initialize components
    manager = ExporterManager()
    scheduler = ExporterScheduler(manager)
    watcher = DirectoryWatcher(exporters_dir, manager, reload_debounce)
    server = MetricsServer(manager, metrics_port)

    allowlist_watcher: NamespaceAllowlistWatcher | None = None
    cm_watcher: ConfigMapWatcher | None = None

    if configmap_label_selector:
        allowlist_watcher = NamespaceAllowlistWatcher(pod_ns, allowlist_configmap)
        cm_watcher = ConfigMapWatcher(
            manager, configmap_work_dir, configmap_label_selector, allowlist_watcher
        )

    # Signal handlers
    shutdown_requested = False

    def handle_signal(signum, frame):
        nonlocal shutdown_requested
        if shutdown_requested:
            logger.warning("Forced shutdown")
            sys.exit(1)
        shutdown_requested = True
        logger.info(f"Received signal {signum}, shutting down...")

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    try:
        logger.info(f"Loading exporters from {exporters_dir}")
        manager.load_directory(exporters_dir)

        loaded = manager.get_all()
        if loaded:
            logger.info(f"Loaded {len(loaded)} exporter(s) from directory: {[e.config.name for e in loaded]}")
        else:
            logger.info("No exporters in directory (will rely on ConfigMap watcher if enabled)")

        # Start in order: allowlist first so it's populated before the exporter watcher runs
        scheduler.start()
        watcher.start()
        if allowlist_watcher:
            allowlist_watcher.start()
        if cm_watcher:
            cm_watcher.start()
        server.start()

        logger.info("Prometheus Exporter is running")

        while not shutdown_requested:
            time.sleep(1)

    except Exception as e:
        logger.error(f"Fatal error: {e}")
        sys.exit(1)

    finally:
        logger.info("Shutting down...")
        server.stop()
        if cm_watcher:
            cm_watcher.stop()
        if allowlist_watcher:
            allowlist_watcher.stop()
        watcher.stop()
        scheduler.stop()
        logger.info("Shutdown complete")


if __name__ == '__main__':
    main()
