"""Market snapshots and bounded owner sessions."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from ..quoter import (
    PaperState,
    PublicQuoterAPI,
    QuotePlan,
    QuoterConfig,
    build_plan,
    decide_action,
)
from .models import SessionResult
from .quoter import OwnerQuoteCycle


class PublicPlanSource:
    """Fresh public plan snapshots used by the live reprice guard."""

    def __init__(self, config: QuoterConfig, api: PublicQuoterAPI | None = None):
        self.config = config
        self.api = api or PublicQuoterAPI()

    def _snapshot(self) -> tuple[QuotePlan, dict[str, Any]]:
        market, compact, books = self.api.snapshot(self.config)
        return build_plan(self.config, market, compact, books)

    def snapshot(self) -> tuple[QuotePlan, dict[str, float]]:
        plan, tops = self._snapshot()
        return plan, {name: top.tick for name, top in tops.items()}

    def quote_still_valid(self, resting: QuotePlan) -> bool:
        try:
            desired, tops = self._snapshot()
        except RuntimeError:
            return False
        return decide_action(PaperState(plan=resting), desired, tops) == "HOLD"

    def close(self) -> None:
        self.api.close()


class OwnerQuoteSession:
    """Finite reprice session; only a clean PULL_REPRICE may start a new cycle."""

    def __init__(
        self,
        cycle: OwnerQuoteCycle,
        plan_source: PublicPlanSource,
        *,
        reprice_cooldown: float = 2.0,
    ):
        if reprice_cooldown < 0:
            raise ValueError("reprice_cooldown cannot be negative")
        self.cycle = cycle
        self.plan_source = plan_source
        self.reprice_cooldown = reprice_cooldown

    async def run(
        self, *, session_sec: float, max_cycles: int, external_stop: asyncio.Event | None = None
    ) -> SessionResult:
        if session_sec <= 0 or not 1 <= max_cycles <= 10:
            raise ValueError("invalid finite session limits")
        deadline = time.monotonic() + session_sec
        cycles = posted = canceled = scoring = 0
        safe = False
        inventory_state = ""
        action = "HOLD_SESSION_TIMEOUT"
        while cycles < max_cycles:
            if external_stop is not None and external_stop.is_set():
                action = "PULL_OPERATOR_STOP"
                safe = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                plan, ticks = await asyncio.to_thread(self.plan_source.snapshot)
            except Exception:
                action = "KILL_SESSION_PLAN_FAILED"
                break
            cycles += 1
            result = await self.cycle.run(plan, ticks, remaining, external_stop=external_stop)
            posted += result.posted
            canceled += result.canceled_requested
            scoring += 1 if result.scoring == 2 else 0
            safe = result.safe_cleanup
            inventory_state = result.inventory_state
            action = result.action
            if action != "PULL_REPRICE" or not safe:
                break
            if cycles >= max_cycles:
                action = "KILL_SESSION_REPRICE_LIMIT"
                break
            remaining = deadline - time.monotonic()
            if remaining <= self.reprice_cooldown:
                action = "HOLD_SESSION_TIMEOUT"
                break
            await asyncio.sleep(self.reprice_cooldown)
        return SessionResult(action, cycles, posted, canceled, scoring, safe, inventory_state)


async def run_session_until_signal(
    session: OwnerQuoteSession, *, session_sec: float, max_cycles: int
) -> SessionResult:
    """Run a live session with SIGINT/SIGTERM mapped to guarded cleanup."""
    import signal

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        return await session.run(session_sec=session_sec, max_cycles=max_cycles, external_stop=stop)
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)
