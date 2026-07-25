from __future__ import annotations

from sqlalchemy import create_engine
import pytest

from phase2.rewards import RewardTelemetryClient
from phase2.store import Phase2Store


class Client:
    def get_reward_percentages(self):
        return {"market-a": 1.25}

    def get_earnings_for_user_for_day(self, date):
        assert date == "2026-07-25"
        return [
            {"condition_id": "other", "earnings": 99},
            {"condition_id": "market-a", "earnings": 0.1},
            {"condition_id": "market-a", "earnings": "0.02"},
        ]


def test_reward_observation_reads_share_and_confirmed_earnings():
    store = Phase2Store("", engine=create_engine("sqlite+pysqlite:///:memory:"))
    store.create_schema()
    result = RewardTelemetryClient(Client(), store).observe(
        "market-a", reward_date="2026-07-25")
    assert result.earning_percentage == 1.25
    assert result.confirmed_earnings == pytest.approx(0.12)
    row = store.latest_reward_observation("market-a")
    assert row is not None
    assert row["earning_percentage"] == 1.25
    assert row["confirmed_earnings"] == pytest.approx(0.12)
