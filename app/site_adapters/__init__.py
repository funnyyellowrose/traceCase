"""Trusted, code-installed site adapters. No model-supplied imports or code."""
import importlib
import pkgutil


def installed():
    result = {}
    for item in pkgutil.iter_modules(__path__):
        if item.name.startswith("_"):
            continue
        module = importlib.import_module(f"{__name__}.{item.name}")
        adapter = getattr(module, "ADAPTER", None)
        if adapter is not None:
            if adapter.name in result:
                raise RuntimeError("DUPLICATE_SITE_ADAPTER")
            result[adapter.name] = adapter
    return result
