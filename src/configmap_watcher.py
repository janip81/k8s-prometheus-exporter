"""Watch Kubernetes ConfigMaps for exporter scripts across all namespaces."""

import ast
import logging
import threading
from pathlib import Path
from typing import TYPE_CHECKING

try:
    from kubernetes import client, config, watch as k8s_watch
    KUBERNETES_AVAILABLE = True
except ImportError:
    KUBERNETES_AVAILABLE = False

if TYPE_CHECKING:
    from .exporter_loader import ExporterManager

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Static validation
# ---------------------------------------------------------------------------

# Modules that exporter scripts are never allowed to import.
_BLOCKED_IMPORTS = frozenset({
    'subprocess',       # shell command execution
    'ctypes',           # FFI — can call arbitrary C code
    'pty', 'tty',       # pseudo-terminal / raw terminal control
    'termios',          # low-level terminal I/O
    'multiprocessing',  # spawns new processes
    'importlib',        # dynamic import bypass
    'builtins',         # direct access to __builtins__
    'pickle', 'shelve', # arbitrary object deserialisation
    'marshal',          # low-level code object serialisation
})

# os.* attributes that indicate shell/process execution attempts.
_BLOCKED_OS_ATTRS = frozenset({
    'system', 'popen', 'popen2', 'popen3', 'popen4',
    'execl', 'execle', 'execlp', 'execlpe',
    'execv', 'execve', 'execvp', 'execvpe',
    'spawnl', 'spawnle', 'spawnlp', 'spawnlpe',
    'spawnv', 'spawnve', 'spawnvp', 'spawnvpe',
    'fork', 'forkpty',
})

# Built-in calls that allow runtime code generation / dynamic import bypass.
_BLOCKED_BUILTINS = frozenset({'exec', 'eval', '__import__', 'compile'})


def validate_script(content: str, filename: str) -> list[str]:
    """Statically validate an exporter script via AST analysis.

    Returns a list of human-readable violation strings.
    An empty list means the script passed all checks.

    This is a best-effort defense-in-depth layer — it catches obvious
    injection attempts but is NOT a sandbox. The primary security boundary
    is Kubernetes RBAC controlling who can write ConfigMaps.
    """
    violations: list[str] = []

    # --- 1. Syntax check ---
    try:
        tree = ast.parse(content, filename=filename)
    except SyntaxError as e:
        return [f"Syntax error at line {e.lineno}: {e.msg}"]

    # --- 2. Must define a collect() function ---
    has_collect = any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == 'collect'
        for node in ast.walk(tree)
    )
    if not has_collect:
        violations.append("Missing required collect() function")

    # --- 3. AST walk for dangerous patterns ---
    for node in ast.walk(tree):

        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split('.')[0]
                if root in _BLOCKED_IMPORTS:
                    violations.append(f"Line {node.lineno}: blocked import '{alias.name}'")

        elif isinstance(node, ast.ImportFrom):
            module = node.module or ''
            root = module.split('.')[0]
            if root in _BLOCKED_IMPORTS:
                violations.append(f"Line {node.lineno}: blocked import 'from {module} import ...'")

        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _BLOCKED_BUILTINS:
                violations.append(f"Line {node.lineno}: blocked call '{node.func.id}()'")
            elif (
                isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == 'os'
                and node.func.attr in _BLOCKED_OS_ATTRS
            ):
                violations.append(f"Line {node.lineno}: blocked call 'os.{node.func.attr}()'")

    return violations


# ---------------------------------------------------------------------------
# Namespace allowlist — live ConfigMap-backed
# ---------------------------------------------------------------------------

class NamespaceAllowlistWatcher:
    """Watch a ConfigMap for the live namespace allowlist.

    The ConfigMap (default name: ``prometheus-exporter-config``) must live in
    the pod's own namespace and contain an ``allowed_namespaces`` key:

        data:
          allowed_namespaces: "monitoring,production"

    Changes take effect within seconds without any pod restart.
    If the ConfigMap is deleted or the key is absent the allowlist is cleared,
    which means ALL namespaces are trusted — a warning is logged in that case.
    """

    def __init__(self, namespace: str, configmap_name: str):
        self._namespace = namespace
        self._configmap_name = configmap_name
        self._allowed: set[str] | None = None
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    @property
    def allowed_namespaces(self) -> set[str] | None:
        """Current allowlist. None means unrestricted (all namespaces)."""
        with self._lock:
            return self._allowed

    def start(self) -> None:
        self._load_initial()
        self._thread = threading.Thread(
            target=self._watch_loop, daemon=True, name="allowlist-watcher"
        )
        self._thread.start()
        logger.info(
            f"Started namespace allowlist watcher "
            f"({self._namespace}/{self._configmap_name})"
        )

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)
        logger.info("Stopped namespace allowlist watcher")

    def _load_initial(self) -> None:
        v1 = client.CoreV1Api()
        try:
            cm = v1.read_namespaced_config_map(self._configmap_name, self._namespace)
            self._apply(cm)
        except Exception as e:
            logger.warning(
                f"Could not load allowlist ConfigMap "
                f"{self._namespace}/{self._configmap_name}: {e} — "
                f"all namespaces will be trusted until it becomes available"
            )

    def _watch_loop(self) -> None:
        v1 = client.CoreV1Api()
        while not self._stop_event.is_set():
            try:
                w = k8s_watch.Watch()
                for event in w.stream(
                    v1.list_namespaced_config_map,
                    namespace=self._namespace,
                    field_selector=f"metadata.name={self._configmap_name}",
                    timeout_seconds=300,
                ):
                    if self._stop_event.is_set():
                        w.stop()
                        break

                    event_type = event['type']
                    cm = event['object']

                    if event_type in ('ADDED', 'MODIFIED'):
                        self._apply(cm)
                    elif event_type == 'DELETED':
                        with self._lock:
                            self._allowed = None
                        logger.warning(
                            f"Allowlist ConfigMap {self._namespace}/{self._configmap_name} "
                            f"was deleted — all namespaces are now trusted!"
                        )

            except Exception as e:
                if not self._stop_event.is_set():
                    logger.error(f"Allowlist watch error: {e}, retrying in 15s")
                    self._stop_event.wait(15)

    def _apply(self, cm) -> None:
        """Parse allowed_namespaces from ConfigMap data and update the allowlist."""
        data = cm.data or {}
        raw = data.get('allowed_namespaces', '').strip()
        if raw:
            namespaces = {ns.strip() for ns in raw.split(',') if ns.strip()}
            with self._lock:
                self._allowed = namespaces
            logger.info(f"Namespace allowlist updated: {sorted(namespaces)}")
        else:
            with self._lock:
                self._allowed = None
            logger.warning(
                f"'allowed_namespaces' key is empty in "
                f"{self._namespace}/{self._configmap_name} — all namespaces trusted!"
            )


# ---------------------------------------------------------------------------
# ConfigMap watcher
# ---------------------------------------------------------------------------

class ConfigMapWatcher:
    """Auto-discover exporter scripts from labeled ConfigMaps.

    Security controls
    -----------------
    1. **Live namespace allowlist** — a ``NamespaceAllowlistWatcher`` provides
       the current set of trusted namespaces, updated in real time from a
       dedicated config ConfigMap.  No pod restart needed to change the list.

    2. **Static script validation** — every script is analysed with the Python
       AST before being written to disk or loaded.  Scripts containing blocked
       imports or dangerous calls are rejected and never executed.
    """

    def __init__(
        self,
        manager: "ExporterManager",
        work_dir: Path,
        label_selector: str,
        allowlist: NamespaceAllowlistWatcher | None = None,
    ):
        self._manager = manager
        self._work_dir = work_dir
        self._label_selector = label_selector
        self._allowlist = allowlist
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._configmap_files: dict[str, list[Path]] = {}

    def start(self) -> bool:
        """Start the ConfigMap watcher. Returns True if started successfully."""
        if not KUBERNETES_AVAILABLE:
            logger.error("kubernetes package not installed, ConfigMap watcher disabled")
            return False

        try:
            config.load_incluster_config()
            logger.info("ConfigMap watcher: using in-cluster Kubernetes config")
        except Exception:
            try:
                config.load_kube_config()
                logger.info("ConfigMap watcher: using kubeconfig")
            except Exception:
                logger.warning("Cannot load Kubernetes config, ConfigMap watcher disabled")
                return False

        self._work_dir.mkdir(parents=True, exist_ok=True)

        if self._allowlist is None:
            logger.warning(
                "ConfigMap watcher: no namespace allowlist configured — "
                "watching ALL namespaces"
            )

        self._initial_load()

        self._thread = threading.Thread(
            target=self._watch_loop, daemon=True, name="configmap-watcher"
        )
        self._thread.start()
        logger.info(f"Started ConfigMap watcher (selector: '{self._label_selector}')")
        return True

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)
        logger.info("Stopped ConfigMap watcher")

    def _is_namespace_allowed(self, namespace: str) -> bool:
        if self._allowlist is None:
            return True
        allowed = self._allowlist.allowed_namespaces
        if allowed is None:
            return True  # allowlist is empty / unconfigured — open
        return namespace in allowed

    def _initial_load(self) -> None:
        v1 = client.CoreV1Api()
        try:
            result = v1.list_config_map_for_all_namespaces(label_selector=self._label_selector)
            logger.info(
                f"ConfigMap watcher: found {len(result.items)} ConfigMap(s) "
                f"matching '{self._label_selector}'"
            )
            for cm in result.items:
                key = f"{cm.metadata.namespace}/{cm.metadata.name}"
                if not self._is_namespace_allowed(cm.metadata.namespace):
                    logger.warning(f"Ignoring ConfigMap {key}: namespace not in allowlist")
                    continue
                self._sync_configmap(key, cm)
        except Exception as e:
            logger.error(f"ConfigMap watcher: failed to list ConfigMaps on startup: {e}")

    def _watch_loop(self) -> None:
        v1 = client.CoreV1Api()
        while not self._stop_event.is_set():
            try:
                w = k8s_watch.Watch()
                for event in w.stream(
                    v1.list_config_map_for_all_namespaces,
                    label_selector=self._label_selector,
                    timeout_seconds=300,
                ):
                    if self._stop_event.is_set():
                        w.stop()
                        break

                    event_type = event['type']
                    cm = event['object']
                    namespace = cm.metadata.namespace
                    key = f"{namespace}/{cm.metadata.name}"

                    if not self._is_namespace_allowed(namespace):
                        logger.warning(
                            f"Ignoring ConfigMap event {event_type} {key}: "
                            f"namespace not in allowlist"
                        )
                        continue

                    logger.debug(f"ConfigMap event {event_type}: {key}")

                    if event_type in ('ADDED', 'MODIFIED'):
                        self._sync_configmap(key, cm)
                    elif event_type == 'DELETED':
                        self._remove_configmap(key)

            except Exception as e:
                if not self._stop_event.is_set():
                    logger.error(f"ConfigMap watch error: {e}, retrying in 15s")
                    self._stop_event.wait(15)

    def _sync_configmap(self, key: str, cm) -> None:
        """Validate, write, and load .py files from a ConfigMap."""
        data = cm.data or {}
        new_files: list[Path] = []

        cm_dir = self._work_dir / key.replace('/', '__')
        cm_dir.mkdir(parents=True, exist_ok=True)

        for filename, content in data.items():
            if not filename.endswith('.py'):
                continue

            violations = validate_script(content, filename)
            if violations:
                logger.error(
                    f"SECURITY: Rejected '{filename}' from ConfigMap {key} "
                    f"— {len(violations)} violation(s):"
                )
                for v in violations:
                    logger.error(f"  - {v}")
                continue

            file_path = cm_dir / filename
            try:
                file_path.write_text(content)
                new_files.append(file_path)
                self._manager.load_or_reload(file_path)
                logger.info(f"Loaded exporter '{filename}' from ConfigMap {key}")
            except Exception as e:
                logger.error(f"Failed to load '{filename}' from ConfigMap {key}: {e}")

        for old_file in self._configmap_files.get(key, []):
            if old_file not in new_files:
                logger.info(f"Removing exporter '{old_file.name}' (removed from ConfigMap {key})")
                self._manager.remove(old_file)
                old_file.unlink(missing_ok=True)

        if new_files:
            self._configmap_files[key] = new_files
        else:
            self._remove_configmap(key)

    def _remove_configmap(self, key: str) -> None:
        """Remove all exporters belonging to a deleted ConfigMap."""
        for file_path in self._configmap_files.pop(key, []):
            logger.info(f"Removing exporter '{file_path.name}' (ConfigMap {key} deleted)")
            self._manager.remove(file_path)
            file_path.unlink(missing_ok=True)
        cm_dir = self._work_dir / key.replace('/', '__')
        try:
            cm_dir.rmdir()
        except OSError:
            pass
