import asyncio
import signal

import pytest

from phase2.trading.controller import (
    FarmMetrics, FarmSpec, OwnerFarmController, _reported_quoter_result,
)


SPEC = FarmSpec(
    condition_id="0x" + "11" * 32,
    yes_token_id="1", no_token_id="2", question="test market",
    size=20, max_capital_usd=20,
)


class Process:
    def __init__(self, output=b'{"safe_cleanup":true}'):
        self.pid = 42
        self.returncode = None
        self.output = output
        self.done = asyncio.Event()
        self.signals = []

    async def communicate(self):
        await self.done.wait()
        return self.output, b""

    def send_signal(self, value):
        self.signals.append(value)
        self.returncode = 0
        self.done.set()

    def kill(self):
        self.returncode = -9
        self.done.set()


@pytest.mark.asyncio
async def test_operator_stop_signals_quoter_and_requires_clean_cleanup():
    process = Process()
    calls = []

    async def spawn(*args, **kwargs):
        calls.append((args, kwargs))
        return process

    async def metrics(_condition):
        return FarmMetrics(True, 60, 3)

    controller = OwnerFarmController(
        metrics, check_interval_sec=.01, spawner=spawn)
    status = await controller.start(SPEC)
    assert status.state == "RUNNING"
    assert "I_ACCEPT_REAL_MONEY_RISK" not in calls[0][0]
    assert calls[0][1]["env"]["PHASE2_LIVE_CONFIRMATION"]
    status = await controller.stop()
    assert process.signals == [signal.SIGINT]
    assert status.state == "PAUSED"


@pytest.mark.asyncio
async def test_two_bad_profitability_checks_stop_farm():
    process = Process()
    values = [
        FarmMetrics(True, 60, 3),
        FarmMetrics(False, 40, .5, "below average"),
        FarmMetrics(False, 40, .5, "below average"),
    ]

    async def metrics(_condition):
        return values.pop(0) if values else FarmMetrics(False, 0, 0)

    async def spawn(*_args, **_kwargs):
        return process

    controller = OwnerFarmController(
        metrics, check_interval_sec=.001, bad_checks_to_stop=2,
        spawner=spawn)
    await controller.start(SPEC)
    for _ in range(100):
        if controller.status().state == "PAUSED":
            break
        await asyncio.sleep(.002)
    assert controller.status().state == "PAUSED"
    assert controller.status().reason == "below average"


@pytest.mark.asyncio
async def test_confirmed_fill_exit_reason_overrides_generic_profitability_stop():
    process = Process(
        b'{"action":"PULL_BREAK_EVEN_EXIT_TIMEOUT","safe_cleanup":false}\n')
    values = [
        FarmMetrics(True, 60, 3),
        FarmMetrics(False, 40, .5, "below average"),
        FarmMetrics(False, 40, .5, "below average"),
    ]

    async def metrics(_condition):
        return values.pop(0) if values else FarmMetrics(False, 0, 0)

    async def spawn(*_args, **_kwargs):
        return process

    controller = OwnerFarmController(
        metrics, check_interval_sec=.001, bad_checks_to_stop=2,
        spawner=spawn)
    await controller.start(SPEC)
    for _ in range(100):
        if controller.status().state == "ERROR":
            break
        await asyncio.sleep(.002)
    assert controller.status().reason == "PULL_BREAK_EVEN_EXIT_TIMEOUT"


@pytest.mark.asyncio
async def test_start_fails_closed_below_profit_floor():
    async def metrics(_condition):
        return FarmMetrics(True, 51, 10, "rating too low")

    controller = OwnerFarmController(metrics)
    with pytest.raises(RuntimeError, match="rating 51 is below your floor 52"):
        await controller.start(SPEC)


@pytest.mark.asyncio
async def test_start_names_expected_daily_floor():
    async def metrics(_condition):
        return FarmMetrics(True, 60, .5)

    controller = OwnerFarmController(metrics)
    with pytest.raises(RuntimeError, match=r"expected \$0.5/day is below your floor \$1/day"):
        await controller.start(SPEC)


@pytest.mark.asyncio
async def test_preflight_names_one_sided_book_without_child_output():
    process = Process(b"RuntimeError: fail-closed: two-sided order book required\n")
    process.returncode = 1
    process.done.set()

    async def spawn(*_args, **_kwargs):
        return process

    async def metrics(_condition):
        return FarmMetrics(True, 60, 3)

    controller = OwnerFarmController(metrics, spawner=spawn)
    with pytest.raises(RuntimeError, match="two-sided order book is required"):
        await controller.preflight(SPEC)


def test_reads_final_safe_cleanup_action_without_exposing_child_output():
    action, safe = _reported_quoter_result(
        b"traceback line\n{\"action\":\"KILL_MARKET_WS_RECONNECT\","
        b"\"safe_cleanup\":false}\n")
    assert action == "KILL_MARKET_WS_RECONNECT"
    assert safe is False


def test_reads_early_fail_closed_reason_before_final_session_json():
    action, safe = _reported_quoter_result(
        b"Traceback\nRuntimeError: fail-closed: auto-farm requires zero "
        b"pre-existing open orders because the CLOB heartbeat is account-wide\n")
    assert action.startswith("fail-closed: auto-farm requires zero pre-existing")
    assert safe is False
