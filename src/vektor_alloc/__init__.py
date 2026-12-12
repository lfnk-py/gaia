"""Vektor-Alloc: Vorhalte portfolio simulator (Engine F) and price-dispersion scanner (Engine P)."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("vektor-alloc")
except PackageNotFoundError:  # pragma: no cover - editable/uninstalled fallback
    __version__ = "0.3.0"
