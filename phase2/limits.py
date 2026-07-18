"""Explicit owner-pilot limits shared by Telegram and the live quoter.

These are safety ceilings, not discovery filters.  A market must first match
the owner's Telegram filters; it must also fit these independent ceilings
before a Farm button can be offered.  The confirmation screen always displays
the resulting per-side size and capital cap before any order is signed.
"""
from __future__ import annotations

import math
import os


def _positive_env(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a positive number") from exc
    if not math.isfinite(value) or value <= 0:
        raise RuntimeError(f"{name} must be a positive finite number")
    return value


# $200 / 200 shares covers the current owner-selected 200-share LP market.
# Operators can tighten either ceiling in the paid server environment without
# changing code.  A user filter never widens these independent safety limits.
MAX_FARM_SHARES = _positive_env("PHASE2_MAX_FARM_SHARES", 200.0)
MAX_FARM_CAPITAL_USD = _positive_env("PHASE2_MAX_FARM_CAPITAL_USD", 200.0)
