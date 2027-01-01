"""Finds every module in this folder."""

import importlib
import pkgutil

from .base import Module


def index(found: list[Module]) -> dict[str, Module]:
    found = sorted(found, key=lambda m: (m.order, m.name))
    types = [m.type for m in found]
    if len(types) != len(set(types)):
        raise RuntimeError(f"Two modules share a type: {types}")
    return {m.type: m for m in found}


def load(demo: bool = False) -> dict[str, Module]:
    """The real modules, or with demo=True the fake lab from demo.py."""
    found = []
    for info in pkgutil.iter_modules(__path__):
        if info.name == "base" or (info.name == "demo") != demo:
            continue
        mod = importlib.import_module(f"{__name__}.{info.name}")
        found += [
            c() for c in vars(mod).values()
            if isinstance(c, type) and issubclass(c, Module) and c.__module__ == mod.__name__ and c.type
        ]
    return index(found)
