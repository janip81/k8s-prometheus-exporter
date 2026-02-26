"""HTTP server for serving Prometheus metrics."""

import logging
import threading
from typing import TYPE_CHECKING
from wsgiref.simple_server import make_server, WSGIServer

from prometheus_client import CONTENT_TYPE_LATEST, generate_latest, CollectorRegistry, Gauge

if TYPE_CHECKING:
    from .exporter_loader import ExporterManager

logger = logging.getLogger(__name__)


class MetricsServer:
    """HTTP server that serves aggregated metrics from all exporters."""

    def __init__(self, manager: "ExporterManager", port: int = 9100):
        self._manager = manager
        self._port = port
        self._server: WSGIServer | None = None
        self._thread: threading.Thread | None = None

        # Internal metrics registry for exporter health
        self._internal_registry = CollectorRegistry()
        self._exporter_up = Gauge(
            'prometheus_exporter_up',
            'Whether an exporter is running successfully',
            ['exporter'],
            registry=self._internal_registry
        )
        self._exporter_last_error = Gauge(
            'prometheus_exporter_last_error',
            'Whether the last collection had an error',
            ['exporter'],
            registry=self._internal_registry
        )

    def _app(self, environ, start_response):
        """WSGI application."""
        path = environ.get('PATH_INFO', '/')

        if path == '/metrics':
            return self._handle_metrics(environ, start_response)
        elif path == '/health' or path == '/healthz':
            return self._handle_health(environ, start_response)
        elif path == '/ready' or path == '/readyz':
            return self._handle_ready(environ, start_response)
        else:
            start_response('404 Not Found', [('Content-Type', 'text/plain')])
            return [b'Not Found\n']

    def _handle_metrics(self, environ, start_response):
        """Handle /metrics endpoint."""
        try:
            output = []

            # Update internal metrics
            for exporter in self._manager.get_all():
                name = exporter.config.name
                self._exporter_up.labels(exporter=name).set(1 if exporter.last_error is None else 0)
                self._exporter_last_error.labels(exporter=name).set(0 if exporter.last_error is None else 1)

            # Add internal metrics
            output.append(generate_latest(self._internal_registry))

            # Collect metrics from all exporters
            for exporter in self._manager.get_all():
                try:
                    with exporter.lock:
                        output.append(generate_latest(exporter.registry))
                except Exception as e:
                    logger.error(f"Error generating metrics for {exporter.config.name}: {e}")

            body = b''.join(output)

            start_response('200 OK', [
                ('Content-Type', CONTENT_TYPE_LATEST),
                ('Content-Length', str(len(body)))
            ])
            return [body]

        except Exception as e:
            logger.error(f"Error handling /metrics: {e}")
            start_response('500 Internal Server Error', [('Content-Type', 'text/plain')])
            return [b'Internal Server Error\n']

    def _handle_health(self, environ, start_response):
        """Handle /health endpoint."""
        start_response('200 OK', [('Content-Type', 'text/plain')])
        return [b'OK\n']

    def _handle_ready(self, environ, start_response):
        """Handle /ready endpoint - returns 200 if at least one exporter is loaded."""
        exporters = self._manager.get_all()
        if exporters:
            start_response('200 OK', [('Content-Type', 'text/plain')])
            return [f'OK - {len(exporters)} exporter(s) loaded\n'.encode()]
        else:
            start_response('503 Service Unavailable', [('Content-Type', 'text/plain')])
            return [b'No exporters loaded\n']

    def start(self) -> None:
        """Start the HTTP server."""
        self._server = make_server('0.0.0.0', self._port, self._app)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        logger.info(f"Metrics server started on port {self._port}")

    def stop(self) -> None:
        """Stop the HTTP server."""
        if self._server:
            self._server.shutdown()
            self._thread.join(timeout=5)
            logger.info("Metrics server stopped")
