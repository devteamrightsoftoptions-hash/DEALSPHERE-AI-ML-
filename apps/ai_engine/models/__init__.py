"""
AI model package exports.

The project can run with only a subset of optional ML dependencies installed, so
we expose imports lazily instead of importing every model at package import time.
"""

from __future__ import annotations

from importlib import import_module

__all__ = [
    "MLRanker",
    "ComputerVision",
    "BarcodeScanner",
    "BasketOptimizer",
    "PricePredictor",
]


def __getattr__(name):
    if name == "MLRanker":
        return import_module(".ml_ranker", __name__).MLRanker
    if name == "ComputerVision":
        return import_module(".computer_vision", __name__).ComputerVision
    if name == "BarcodeScanner":
        return import_module(".barcode_scanner", __name__).BarcodeScanner
    if name == "BasketOptimizer":
        return import_module(".basket_optimizer", __name__).BasketOptimizer
    if name == "PricePredictor":
        return import_module(".price_predictor", __name__).PricePredictor
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
