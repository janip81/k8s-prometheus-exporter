"""Watch the exporters directory for changes and trigger reloads."""

import logging
import os
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler, FileSystemEvent

if TYPE_CHECKING:
    from .exporter_loader import ExporterManager

logger = logging.getLogger(__name__)


class ExporterEventHandler(FileSystemEventHandler):
    """Handle file system events for exporter scripts."""

    def __init__(self, manager: "ExporterManager", debounce_seconds: float = 5.0):
        super().__init__()
        self._manager = manager
        self._debounce_seconds = debounce_seconds
        self._pending_changes: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()
        self._debounce_thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    def start_debounce_thread(self) -> None:
        """Start the debounce processing thread."""
        self._stop_event.clear()
        self._debounce_thread = threading.Thread(target=self._process_pending, daemon=True)
        self._debounce_thread.start()

    def stop_debounce_thread(self) -> None:
        """Stop the debounce processing thread."""
        self._stop_event.set()
        if self._debounce_thread:
            self._debounce_thread.join(timeout=5)

    def _process_pending(self) -> None:
        """Process pending changes after debounce period."""
        while not self._stop_event.is_set():
            now = time.time()
            to_process = []

            with self._lock:
                for path, (action, timestamp) in list(self._pending_changes.items()):
                    if now - timestamp >= self._debounce_seconds:
                        to_process.append((path, action))
                        del self._pending_changes[path]

            for path, action in to_process:
                self._apply_change(path, action)

            time.sleep(0.5)

    def _apply_change(self, path: str, action: str) -> None:
        """Apply a file change."""
        file_path = Path(path)

        if action == 'deleted':
            logger.info(f"Exporter file deleted: {file_path.name}")
            self._manager.remove(file_path)
        else:
            logger.info(f"Exporter file {action}: {file_path.name}")
            self._manager.load_or_reload(file_path)

    def _queue_change(self, path: str, action: str) -> None:
        """Queue a change for debounced processing."""
        if not path.endswith('.py'):
            return

        # Skip temporary files and hidden files
        basename = os.path.basename(path)
        if basename.startswith('.') or basename.startswith('..'):
            return

        with self._lock:
            self._pending_changes[path] = (action, time.time())

        logger.debug(f"Queued {action} for {path}")

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._queue_change(event.src_path, 'created')

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._queue_change(event.src_path, 'modified')

    def on_deleted(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._queue_change(event.src_path, 'deleted')

    def on_moved(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            # Treat as delete + create
            self._queue_change(event.src_path, 'deleted')
            if hasattr(event, 'dest_path'):
                self._queue_change(event.dest_path, 'created')


class DirectoryWatcher:
    """Watch a directory for exporter script changes."""

    def __init__(self, directory: Path, manager: "ExporterManager", debounce_seconds: float = 5.0):
        self._directory = directory
        self._manager = manager
        self._debounce_seconds = debounce_seconds
        self._observer: Observer | None = None
        self._handler: ExporterEventHandler | None = None

    def start(self) -> None:
        """Start watching the directory."""
        if not self._directory.exists():
            logger.warning(f"Exporters directory does not exist, creating: {self._directory}")
            self._directory.mkdir(parents=True, exist_ok=True)

        self._handler = ExporterEventHandler(self._manager, self._debounce_seconds)
        self._handler.start_debounce_thread()

        self._observer = Observer()
        self._observer.schedule(self._handler, str(self._directory), recursive=False)
        self._observer.start()

        logger.info(f"Started watching directory: {self._directory}")

    def stop(self) -> None:
        """Stop watching the directory."""
        if self._handler:
            self._handler.stop_debounce_thread()

        if self._observer:
            self._observer.stop()
            self._observer.join(timeout=5)

        logger.info("Stopped directory watcher")
