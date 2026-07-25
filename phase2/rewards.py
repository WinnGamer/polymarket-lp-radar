"""Authenticated, read-only Polymarket LP reward telemetry for Phase 2."""
from __future__ import annotations

import datetime as dt
import time
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class RewardTelemetry:
    condition_id: str
    reward_date: str
    earning_percentage: float | None
    confirmed_earnings: float | None
    observed_at: float


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class RewardTelemetryClient:
    """Read only. Uses the owner's existing CLOB L2 credentials."""

    def __init__(self, client: Any, store: Any | None = None) -> None:
        self.client = client
        self.store = store

    def observe(self, condition_id: str, *, reward_date: str | None = None) -> RewardTelemetry:
        if not condition_id:
            raise ValueError("condition_id is required")
        day = reward_date or dt.datetime.now(dt.UTC).date().isoformat()
        percentages = self.client.get_reward_percentages()
        if not isinstance(percentages, dict):
            raise RuntimeError("malformed reward percentages response")
        percentage = _number(percentages.get(condition_id))
        rows = self.client.get_earnings_for_user_for_day(day)
        if not isinstance(rows, list):
            raise RuntimeError("malformed reward earnings response")
        earnings = 0.0
        found = False
        for row in rows:
            if not isinstance(row, dict) or str(row.get("condition_id") or "") != condition_id:
                continue
            value = _number(row.get("earnings"))
            if value is None:
                raise RuntimeError("malformed market reward earnings")
            earnings += value
            found = True
        result = RewardTelemetry(condition_id, day, percentage,
                                 earnings if found else None, time.time())
        if self.store is not None:
            self.store.record_reward_observation(
                condition_id=condition_id, reward_date=day,
                earning_percentage=percentage,
                confirmed_earnings=result.confirmed_earnings,
                observed_at=result.observed_at)
        return result
