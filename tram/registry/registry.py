"""Plugin registry — decorator-based registration and entry_points discovery."""

from __future__ import annotations

import importlib.metadata
import logging

from tram.core.exceptions import PluginNotFoundError
from tram.interfaces.base_serializer import BaseSerializer
from tram.interfaces.base_sink import BaseSink
from tram.interfaces.base_source import BaseSource
from tram.interfaces.base_transform import BaseTransform

logger = logging.getLogger(__name__)

_sources: dict[str, type[BaseSource]] = {}
_sinks: dict[str, type[BaseSink]] = {}
_transforms: dict[str, type[BaseTransform]] = {}
_serializers: dict[str, type[BaseSerializer]] = {}

ENTRY_POINT_GROUPS: dict[str, tuple[str, type]] = {
    "tram.sources": ("sources", BaseSource),
    "tram.sinks": ("sinks", BaseSink),
    "tram.transforms": ("transforms", BaseTransform),
    "tram.serializers": ("serializers", BaseSerializer),
}

_entry_points_loaded = False


# ── Registration decorators ────────────────────────────────────────────────


def register_source(key: str):
    """Class decorator to register a BaseSource implementation."""
    def decorator(cls: type[BaseSource]) -> type[BaseSource]:
        _sources[key] = cls
        logger.debug("Registered source: %s → %s", key, cls.__name__)
        return cls
    return decorator


def register_sink(key: str):
    """Class decorator to register a BaseSink implementation."""
    def decorator(cls: type[BaseSink]) -> type[BaseSink]:
        _sinks[key] = cls
        logger.debug("Registered sink: %s → %s", key, cls.__name__)
        return cls
    return decorator


def register_transform(key: str):
    """Class decorator to register a BaseTransform implementation."""
    def decorator(cls: type[BaseTransform]) -> type[BaseTransform]:
        _transforms[key] = cls
        logger.debug("Registered transform: %s → %s", key, cls.__name__)
        return cls
    return decorator


def register_serializer(key: str):
    """Class decorator to register a BaseSerializer implementation."""
    def decorator(cls: type[BaseSerializer]) -> type[BaseSerializer]:
        _serializers[key] = cls
        logger.debug("Registered serializer: %s → %s", key, cls.__name__)
        return cls
    return decorator


# ── Third-party entry_points discovery ─────────────────────────────────────


def load_entry_point_plugins(*, force: bool = False) -> dict[str, list[str]]:
    """Discover and register third-party plugins via ``importlib.metadata.entry_points``.

    Scans the ``tram.sources``, ``tram.sinks``, ``tram.transforms``, and
    ``tram.serializers`` entry point groups. Broken or incompatible external
    entry points are logged as warnings and skipped so startup never crashes.
    """
    global _entry_points_loaded
    loaded: dict[str, list[str]] = {
        "sources": [],
        "sinks": [],
        "transforms": [],
        "serializers": [],
    }
    if _entry_points_loaded and not force:
        return loaded

    registries: dict[str, dict[str, type]] = {
        "sources": _sources,
        "sinks": _sinks,
        "transforms": _transforms,
        "serializers": _serializers,
    }

    for group, (category, base_cls) in ENTRY_POINT_GROUPS.items():
        try:
            eps = importlib.metadata.entry_points(group=group)
        except Exception as exc:
            logger.warning("Failed to query entry_points group %s: %s", group, exc)
            continue
        target = registries[category]
        for ep in eps:
            key = ep.name
            try:
                plugin_cls = ep.load()
            except Exception as exc:
                logger.warning(
                    "Failed to load plugin entry point '%s' from group '%s': %s",
                    key, group, exc,
                )
                continue
            if not isinstance(plugin_cls, type) or not issubclass(plugin_cls, base_cls):
                logger.warning(
                    "Ignoring plugin entry point '%s' from group '%s': expected subclass of %s, got %r",
                    key, group, base_cls.__name__, plugin_cls,
                )
                continue
            if key not in target:
                target[key] = plugin_cls
                loaded[category].append(key)
                logger.info(
                    "Loaded entry-point plugin %s:%s → %s",
                    category, key, plugin_cls.__name__,
                )

    _entry_points_loaded = True
    return loaded


# ── Lookup helpers ─────────────────────────────────────────────────────────


def get_source(key: str) -> type[BaseSource]:
    if key not in _sources:
        raise PluginNotFoundError(f"No source registered for key '{key}'. Available: {list(_sources)}")
    return _sources[key]


def get_sink(key: str) -> type[BaseSink]:
    if key not in _sinks:
        raise PluginNotFoundError(f"No sink registered for key '{key}'. Available: {list(_sinks)}")
    return _sinks[key]


def get_transform(key: str) -> type[BaseTransform]:
    if key not in _transforms:
        raise PluginNotFoundError(
            f"No transform registered for key '{key}'. Available: {list(_transforms)}"
        )
    return _transforms[key]


def get_serializer(key: str) -> type[BaseSerializer]:
    if key not in _serializers:
        raise PluginNotFoundError(
            f"No serializer registered for key '{key}'. Available: {list(_serializers)}"
        )
    return _serializers[key]


def list_plugins() -> dict[str, list[str]]:
    """Return all registered plugin keys by category."""
    load_entry_point_plugins()
    return {
        "sources": sorted(_sources.keys()),
        "sinks": sorted(_sinks.keys()),
        "transforms": sorted(_transforms.keys()),
        "serializers": sorted(_serializers.keys()),
    }
