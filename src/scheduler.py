"""Thread-based scheduler for running exporter collect functions."""

import logging
import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .exporter_loader import ExporterManager, LoadedExporter

logger = logging.getLogger(__name__)


class ExporterScheduler:
    """Schedules and runs exporter collect functions at configured intervals."""

    def __init__(self, exporter_manager: "ExporterManager"):
        self._manager = exporter_manager
        self._stop_event = threading.Event()
        self._threads: dict[str, threading.Thread] = {}
        self._thread_stop_events: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def start(self) -> None:
        """Start the scheduler."""
        logger.info("Starting exporter scheduler")
        self._stop_event.clear()
        self._sync_threads()

        # Start sync thread that periodically checks for new/removed exporters
        self._sync_thread = threading.Thread(target=self._sync_loop, daemon=True)
        self._sync_thread.start()

    def stop(self) -> None:
        """Stop all scheduler threads."""
        logger.info("Stopping exporter scheduler")
        self._stop_event.set()

        with self._lock:
            for stop_event in self._thread_stop_events.values():
                stop_event.set()

            for thread in self._threads.values():
                thread.join(timeout=5)

            self._threads.clear()
            self._thread_stop_events.clear()

    def _sync_loop(self) -> None:
        """Periodically sync running threads with loaded exporters."""
        while not self._stop_event.is_set():
            self._sync_threads()
            time.sleep(5)

    def _sync_threads(self) -> None:
        """Sync running threads with current set of exporters."""
        with self._lock:
            current_exporters = {e.config.name: e for e in self._manager.get_all()}

            # Stop threads for removed exporters
            for name in list(self._threads.keys()):
                if name not in current_exporters:
                    self._stop_exporter_thread(name)

            # Start threads for new exporters
            for name, exporter in current_exporters.items():
                if name not in self._threads or not self._threads[name].is_alive():
                    self._start_exporter_thread(exporter)

    def _start_exporter_thread(self, exporter: "LoadedExporter") -> None:
        """Start a thread for an exporter."""
        name = exporter.config.name
        stop_event = threading.Event()
        self._thread_stop_events[name] = stop_event

        thread = threading.Thread(
            target=self._run_exporter,
            args=(exporter, stop_event),
            name=f"exporter-{name}",
            daemon=True
        )
        self._threads[name] = thread
        thread.start()
        logger.info(f"Started scheduler thread for exporter: {name}")

    def _stop_exporter_thread(self, name: str) -> None:
        """Stop an exporter thread."""
        if name in self._thread_stop_events:
            self._thread_stop_events[name].set()

        if name in self._threads:
            self._threads[name].join(timeout=5)
            del self._threads[name]

        if name in self._thread_stop_events:
            del self._thread_stop_events[name]

        logger.info(f"Stopped scheduler thread for exporter: {name}")

    def _run_exporter(self, exporter: "LoadedExporter", stop_event: threading.Event) -> None:
        """Run an exporter's collect function on its configured interval."""
        name = exporter.config.name
        interval = exporter.config.interval

        # Run immediately on start
        self._collect_safe(exporter)

        while not stop_event.is_set() and not self._stop_event.is_set():
            # Wait for interval or stop event
            if stop_event.wait(timeout=interval):
                break

            # Check if exporter still exists (might have been reloaded)
            current = self._manager.get(name)
            if current is not exporter:
                logger.debug(f"Exporter {name} was reloaded, stopping old thread")
                break

            self._collect_safe(exporter)

    def _collect_safe(self, exporter: "LoadedExporter") -> None:
        """Safely call an exporter's collect function."""
        name = exporter.config.name
        try:
            with exporter.lock:
                logger.debug(f"Running collect for exporter: {name}")
                exporter.collect_fn(exporter.registry)
                exporter.last_error = None
        except Exception as e:
            exporter.last_error = str(e)
            logger.error(f"Error in exporter {name} collect(): {e}")
