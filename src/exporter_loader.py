"""Parse and load exporter scripts from the exporters directory."""

import importlib.util
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from prometheus_client import CollectorRegistry, Gauge, Counter, Histogram, Summary, Info, Enum

logger = logging.getLogger(__name__)


@dataclass
class ExporterConfig:
    """Configuration parsed from exporter script header comments."""
    name: str
    interval: int = 60
    requires: list[str] = field(default_factory=list)
    file_path: str = ""


@dataclass
class LoadedExporter:
    """A loaded and running exporter instance."""
    config: ExporterConfig
    collect_fn: Callable[[CollectorRegistry], None]
    registry: CollectorRegistry
    module: Any
    lock: threading.Lock = field(default_factory=threading.Lock)
    last_error: str | None = None


def parse_header(content: str) -> dict[str, str]:
    """Parse header comments from script content.

    Expected format:
    # name: exporter_name
    # interval: 60
    # requires: requests,kubernetes
    """
    headers = {}
    for line in content.split('\n'):
        line = line.strip()
        if not line.startswith('#'):
            break
        match = re.match(r'^#\s*(\w+):\s*(.+)$', line)
        if match:
            headers[match.group(1)] = match.group(2).strip()
    return headers


def parse_config(file_path: Path) -> ExporterConfig | None:
    """Parse exporter configuration from file headers."""
    try:
        content = file_path.read_text()
        headers = parse_header(content)

        if 'name' not in headers:
            logger.warning(f"Exporter {file_path} missing required 'name' header")
            return None

        requires = []
        if 'requires' in headers:
            requires = [r.strip() for r in headers['requires'].split(',')]

        interval = 60
        if 'interval' in headers:
            try:
                interval = int(headers['interval'])
            except ValueError:
                logger.warning(f"Invalid interval in {file_path}, using default 60")

        return ExporterConfig(
            name=headers['name'],
            interval=interval,
            requires=requires,
            file_path=str(file_path)
        )
    except Exception as e:
        logger.error(f"Failed to parse config from {file_path}: {e}")
        return None


def create_prefixed_metric(metric_class, name: str, documentation: str,
                           labelnames: list[str], exporter_name: str, **kwargs):
    """Create a metric with exporter name prefix and exporter label."""
    prefixed_name = f"{exporter_name}_{name}"
    all_labels = list(labelnames) + ['exporter']

    metric = metric_class(prefixed_name, documentation, labelnames=all_labels, **kwargs)
    return metric


def create_metric_factory(exporter_name: str, registry: CollectorRegistry):
    """Create a factory that produces prefixed metrics for an exporter."""

    class PrefixedGauge:
        def __init__(self, name: str, documentation: str, labelnames: list[str] = None, **kwargs):
            labelnames = labelnames or []
            self._metric = Gauge(
                f"{exporter_name}_{name}",
                documentation,
                labelnames=list(labelnames) + ['exporter'],
                registry=registry,
                **kwargs
            )
            self._exporter_name = exporter_name
            self._labelnames = labelnames

        def labels(self, **kwargs):
            kwargs['exporter'] = self._exporter_name
            return self._metric.labels(**kwargs)

        def set(self, value):
            return self._metric.labels(exporter=self._exporter_name).set(value)

    class PrefixedCounter:
        def __init__(self, name: str, documentation: str, labelnames: list[str] = None, **kwargs):
            labelnames = labelnames or []
            self._metric = Counter(
                f"{exporter_name}_{name}",
                documentation,
                labelnames=list(labelnames) + ['exporter'],
                registry=registry,
                **kwargs
            )
            self._exporter_name = exporter_name
            self._labelnames = labelnames

        def labels(self, **kwargs):
            kwargs['exporter'] = self._exporter_name
            return self._metric.labels(**kwargs)

        def inc(self, amount=1):
            return self._metric.labels(exporter=self._exporter_name).inc(amount)

    class PrefixedHistogram:
        def __init__(self, name: str, documentation: str, labelnames: list[str] = None, **kwargs):
            labelnames = labelnames or []
            self._metric = Histogram(
                f"{exporter_name}_{name}",
                documentation,
                labelnames=list(labelnames) + ['exporter'],
                registry=registry,
                **kwargs
            )
            self._exporter_name = exporter_name
            self._labelnames = labelnames

        def labels(self, **kwargs):
            kwargs['exporter'] = self._exporter_name
            return self._metric.labels(**kwargs)

        def observe(self, value):
            return self._metric.labels(exporter=self._exporter_name).observe(value)

    class PrefixedSummary:
        def __init__(self, name: str, documentation: str, labelnames: list[str] = None, **kwargs):
            labelnames = labelnames or []
            self._metric = Summary(
                f"{exporter_name}_{name}",
                documentation,
                labelnames=list(labelnames) + ['exporter'],
                registry=registry,
                **kwargs
            )
            self._exporter_name = exporter_name
            self._labelnames = labelnames

        def labels(self, **kwargs):
            kwargs['exporter'] = self._exporter_name
            return self._metric.labels(**kwargs)

        def observe(self, value):
            return self._metric.labels(exporter=self._exporter_name).observe(value)

    return {
        'Gauge': PrefixedGauge,
        'Counter': PrefixedCounter,
        'Histogram': PrefixedHistogram,
        'Summary': PrefixedSummary,
    }


def load_exporter(file_path: Path) -> LoadedExporter | None:
    """Load an exporter script and return a LoadedExporter instance."""
    config = parse_config(file_path)
    if not config:
        return None

    try:
        # Create isolated registry for this exporter
        registry = CollectorRegistry(auto_describe=True)

        # Create metric factory with prefixed metrics
        metric_factory = create_metric_factory(config.name, registry)

        # Load the module
        spec = importlib.util.spec_from_file_location(config.name, file_path)
        if not spec or not spec.loader:
            logger.error(f"Failed to create module spec for {file_path}")
            return None

        module = importlib.util.module_from_spec(spec)

        # Inject prefixed metric classes into module namespace
        module.Gauge = metric_factory['Gauge']
        module.Counter = metric_factory['Counter']
        module.Histogram = metric_factory['Histogram']
        module.Summary = metric_factory['Summary']
        module.registry = registry

        # Execute the module
        spec.loader.exec_module(module)

        # Verify collect function exists
        if not hasattr(module, 'collect') or not callable(module.collect):
            logger.error(f"Exporter {config.name} missing collect() function")
            return None

        logger.info(f"Loaded exporter: {config.name} (interval={config.interval}s)")

        return LoadedExporter(
            config=config,
            collect_fn=module.collect,
            registry=registry,
            module=module
        )

    except Exception as e:
        logger.error(f"Failed to load exporter from {file_path}: {e}")
        return None


class ExporterManager:
    """Manages loaded exporters and handles reloading."""

    def __init__(self):
        self._exporters: dict[str, LoadedExporter] = {}
        self._lock = threading.Lock()

    def load_directory(self, directory: Path) -> None:
        """Load all exporter scripts from a directory."""
        if not directory.exists():
            logger.warning(f"Exporters directory does not exist: {directory}")
            return

        for file_path in directory.glob("*.py"):
            self.load_or_reload(file_path)

    def load_or_reload(self, file_path: Path) -> bool:
        """Load or reload an exporter from a file."""
        with self._lock:
            # Try to load the new exporter
            exporter = load_exporter(file_path)
            if not exporter:
                return False

            name = exporter.config.name

            # If there's an existing exporter with this name, remove it
            if name in self._exporters:
                logger.info(f"Reloading exporter: {name}")

            self._exporters[name] = exporter
            return True

    def remove(self, file_path: Path) -> bool:
        """Remove an exporter by its file path."""
        with self._lock:
            to_remove = None
            for name, exp in self._exporters.items():
                if exp.config.file_path == str(file_path):
                    to_remove = name
                    break

            if to_remove:
                del self._exporters[to_remove]
                logger.info(f"Removed exporter: {to_remove}")
                return True
            return False

    def get_all(self) -> list[LoadedExporter]:
        """Get all loaded exporters."""
        with self._lock:
            return list(self._exporters.values())

    def get(self, name: str) -> LoadedExporter | None:
        """Get a specific exporter by name."""
        with self._lock:
            return self._exporters.get(name)
