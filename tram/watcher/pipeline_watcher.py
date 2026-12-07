"""PipelineWatcher — file-system watcher that reloads pipelines on YAML changes.

Handles standard filesystem events, Kubernetes ConfigMap atomic ``..data``
symlink swaps (via ``on_moved`` + periodic content-hash poll fallback), rapid
event debouncing, and ``source="api"`` ownership protection.

Requires ``watchdog>=3.0`` (``pip install tram[watch]``).
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tram.models.pipeline import PipelineConfig
    from tram.pipeline.controller import PipelineController

logger = logging.getLogger(__name__)


def _file_sha256(path: Path) -> str | None:
    """Return hex SHA-256 of *path* (following symlinks), or None if unreadable."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


class PipelineWatcherController:
    """Thin delegating façade over ``PipelineController`` for the watcher's needs.

    The watcher needs exactly three lifecycle operations — register (file
    created), reload/update (file modified), and remove/stop (file deleted) —
    plus existence and ownership checks. All real work is delegated to the
    controller, which is the single authority for stopping/starting pipelines,
    deregistering them, and persisting changes to the DB.
    """

    def __init__(self, controller: PipelineController) -> None:
        self._controller = controller

    def exists(self, name: str) -> bool:
        return self._controller.exists(name)

    def is_api_owned(self, name: str) -> bool:
        """Return True if *name* is owned by the API/UI (``source == "api"``)."""
        db = getattr(self._controller, "_db", None)
        if db is None:
            return False
        get_source = getattr(db, "get_pipeline_source", None)
        if not callable(get_source):
            return False
        try:
            return get_source(name) == "api"
        except Exception:
            return False

    def register(self, config: PipelineConfig, yaml_text: str) -> None:
        """Register a brand-new pipeline discovered on disk (persists to DB)."""
        self._controller.register(config, yaml_text=yaml_text, source="disk")

    def reload(self, name: str, yaml_text: str) -> None:
        """Reload an existing pipeline, mirroring ``controller.update`` persistence."""
        self._controller.update(name, yaml_text)

    def remove(self, name: str) -> None:
        """Stop execution and remove a pipeline whose file was deleted."""
        self._controller.delete(name)


class PipelineWatcher:
    """Watch *pipeline_dir* for YAML changes and reload/remove pipelines automatically.

    Events:
        - File created / modified → load or reload the pipeline
        - File deleted → stop and deregister the pipeline
        - ConfigMap ``..data`` symlink swap (``on_moved``) or periodic hash poll → scan directory
    """

    def __init__(
        self,
        pipeline_dir: str,
        controller: PipelineController,
        *,
        debounce_seconds: float = 0.25,
        poll_interval_seconds: float = 5.0,
    ) -> None:
        self._pipeline_dir = pipeline_dir
        self._controller = PipelineWatcherController(controller)
        self._debounce_seconds = debounce_seconds
        self._poll_interval_seconds = poll_interval_seconds
        self._observer = None
        self._handler = None
        self._stop_event = threading.Event()
        self._poll_thread: threading.Thread | None = None

    def start(self) -> None:
        """Start the watchdog Observer thread and ConfigMap hash-poll fallback."""
        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer
        except ImportError as exc:
            raise ImportError(
                "watchdog is required for pipeline file watching — "
                "install with: pip install tram[watch]"
            ) from exc

        controller = self._controller
        pipeline_dir = self._pipeline_dir
        debounce_seconds = self._debounce_seconds

        class _Handler(FileSystemEventHandler):
            def __init__(self) -> None:
                # Path → pipeline name, populated on every successful load.
                # Deletion removes by NAME, not filename stem, so a YAML whose
                # `name:` differs from its filename removes the right pipeline
                # (review §2.15).
                self._path_to_name: dict[str, str] = {}
                self._content_hashes: dict[str, str] = {}
                self._last_reload_ts: dict[str, float] = {}
                self._lock = threading.Lock()

            def _is_yaml(self, path: str) -> bool:
                return path.endswith(".yaml") or path.endswith(".yml")

            def _should_debounce(self, path: str, content_hash: str | None) -> bool:
                """Return True if an identical reload fired within the debounce window."""
                if content_hash is None:
                    return False
                prev_hash = self._content_hashes.get(path)
                if prev_hash != content_hash:
                    return False
                prev_ts = self._last_reload_ts.get(path, 0.0)
                return (time.monotonic() - prev_ts) < debounce_seconds

            def on_modified(self, event):
                if event.is_directory:
                    return
                if Path(event.src_path).name == "..data":
                    self._scan_dir()
                    return
                if not self._is_yaml(event.src_path):
                    return
                self._reload(event.src_path)

            def on_created(self, event):
                if event.is_directory:
                    return
                if Path(event.src_path).name == "..data":
                    self._scan_dir()
                    return
                if not self._is_yaml(event.src_path):
                    return
                self._reload(event.src_path)

            def on_moved(self, event):
                dest_path = getattr(event, "dest_path", "") or ""
                src_path = getattr(event, "src_path", "") or ""
                if Path(dest_path).name == "..data" or Path(src_path).name == "..data":
                    self._scan_dir()
                    return
                if not event.is_directory and self._is_yaml(dest_path):
                    self._reload(dest_path)

            def on_deleted(self, event):
                if event.is_directory or not self._is_yaml(event.src_path):
                    return
                self._handle_deleted(event.src_path)

            def _handle_deleted(self, path: str) -> None:
                with self._lock:
                    name = self._path_to_name.pop(path, None)
                    self._content_hashes.pop(path, None)
                    self._last_reload_ts.pop(path, None)
                if name is None:
                    # The file was never seen by this watcher (started after the
                    # file existed, then deleted without a modify event) — the
                    # filename stem is the best available guess.
                    name = Path(path).stem
                if not controller.exists(name):
                    return
                if controller.is_api_owned(name):
                    logger.info(
                        "Skipping delete for API-owned pipeline %s (disk file %s removed)",
                        name, path,
                    )
                    return
                try:
                    controller.remove(name)
                    logger.info("Pipeline removed (file deleted)", extra={"pipeline": name})
                except Exception as exc:
                    logger.error(
                        "Failed to stop and remove pipeline %s after its file was deleted: %s",
                        name, exc, exc_info=True,
                    )

            def _scan_dir(self) -> None:
                """Scan *pipeline_dir* for ConfigMap ..data swaps or missed fs events."""
                root_dir = Path(pipeline_dir)
                if not root_dir.is_dir():
                    return
                seen_paths: set[str] = set()
                for entry in sorted(root_dir.iterdir()):
                    if entry.name.startswith(".."):
                        continue
                    if not self._is_yaml(entry.name):
                        continue
                    if not entry.is_file():
                        continue
                    path_str = str(entry)
                    seen_paths.add(path_str)
                    digest = _file_sha256(entry)
                    if digest is None:
                        continue
                    if self._content_hashes.get(path_str) != digest:
                        self._reload(path_str)

                with self._lock:
                    missing = [p for p in self._path_to_name if p not in seen_paths]
                for gone_path in missing:
                    self._handle_deleted(gone_path)

            def _reload(self, path: str):
                from tram.core.exceptions import ConfigError
                from tram.pipeline.loader import load_pipeline

                p = Path(path)
                digest = _file_sha256(p)
                with self._lock:
                    for stale in [k for k in self._path_to_name if not Path(k).exists()]:
                        del self._path_to_name[stale]
                        self._content_hashes.pop(stale, None)
                        self._last_reload_ts.pop(stale, None)
                    if self._should_debounce(path, digest):
                        return

                try:
                    config, yaml_text = load_pipeline(path)
                    if controller.exists(config.name) and controller.is_api_owned(config.name):
                        logger.info(
                            "Skipping reload for API-owned pipeline %s (disk file %s)",
                            config.name, path,
                        )
                        return

                    with self._lock:
                        self._path_to_name[path] = config.name
                        if digest is not None:
                            self._content_hashes[path] = digest
                        self._last_reload_ts[path] = time.monotonic()

                    if controller.exists(config.name):
                        controller.reload(config.name, yaml_text)
                    else:
                        controller.register(config, yaml_text)
                    logger.info(
                        "Pipeline reloaded (file changed)",
                        extra={"pipeline": config.name, "path": path},
                    )
                except ConfigError as exc:
                    logger.warning("Pipeline reload failed (config error): %s — %s", path, exc)
                except Exception as exc:
                    logger.error("Pipeline reload failed: %s — %s", path, exc, exc_info=True)

        handler = _Handler()
        self._handler = handler
        self._observer = Observer()
        self._observer.schedule(handler, self._pipeline_dir, recursive=False)
        self._observer.daemon = True
        self._observer.start()

        self._stop_event.clear()
        if self._poll_interval_seconds > 0:
            def _poll_loop() -> None:
                while not self._stop_event.wait(self._poll_interval_seconds):
                    try:
                        handler._scan_dir()
                    except Exception as exc:
                        logger.warning("PipelineWatcher poll scan error: %s", exc)

            self._poll_thread = threading.Thread(
                target=_poll_loop,
                name="tram-pipeline-watcher-poll",
                daemon=True,
            )
            self._poll_thread.start()

        logger.info("PipelineWatcher started", extra={"dir": self._pipeline_dir})

    def stop(self) -> None:
        """Stop the watchdog Observer and background poll thread."""
        self._stop_event.set()
        if self._poll_thread is not None:
            self._poll_thread.join(timeout=2)
            self._poll_thread = None
        if self._observer is not None:
            try:
                self._observer.stop()
                self._observer.join(timeout=5)
            except Exception as exc:
                logger.warning("PipelineWatcher stop error: %s", exc)
            finally:
                self._observer = None
        self._handler = None
        logger.info("PipelineWatcher stopped")
