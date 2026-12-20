"""Immutable results exchanged between the cycle, session and CLI."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CycleResult:
    action: str
    posted: int
    canceled_requested: int
    safe_cleanup: bool
    scoring: int = 0
    inventory_state: str = ""


@dataclass(frozen=True)
class SessionResult:
    action: str
    cycles: int
    posted: int
    canceled_requested: int
    scoring_checks_passed: int
    safe_cleanup: bool
    inventory_state: str = ""


@dataclass(frozen=True)
class InventoryGateResult:
    action: str
    safe_cleanup: bool
    snapshots: int
    inventory_state: str
    merged: bool = False
