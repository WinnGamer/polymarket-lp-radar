"""Owner-only Telegram process controller for the live Phase 2 quoter."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
from dataclasses import dataclass, replace
from typing import Awaitable, Callable, Protocol

from ..limits import MAX_FARM_CAPITAL_USD, MAX_FARM_SHARES

log = logging.getLogger("lpradar.trading")


@dataclass(frozen=True)
class FarmSpec:
    condition_id: str
    yes_token_id: str
    no_token_id: str
    question: str
    size: float
    max_capital_usd: float
    neg_risk: bool = False
    min_rating: float = 52.0
    min_expected_daily: float = 1.0
    session_sec: float = 86_400.0
    max_cycles: int = 10

    def validate(self) -> None:
        if not self.condition_id.startswith("0x") or len(self.condition_id) != 66:
            raise ValueError("invalid farm condition_id")
        if (
            not self.yes_token_id.isdigit()
            or not self.no_token_id.isdigit()
            or self.yes_token_id == self.no_token_id
        ):
            raise ValueError("invalid farm token IDs")
        if not 0 < self.size <= MAX_FARM_SHARES:
            raise ValueError(f"farm size must be in (0, {MAX_FARM_SHARES:g}]")
        if not 0 < self.max_capital_usd <= MAX_FARM_CAPITAL_USD:
            raise ValueError(f"farm capital cap must be in (0, {MAX_FARM_CAPITAL_USD:g}]")
        if self.min_rating < 0 or self.min_expected_daily < 1:
            raise ValueError("invalid profitability floor")
        if self.session_sec <= 0 or not 1 <= self.max_cycles <= 10:
            raise ValueError("invalid farm session limits")


@dataclass(frozen=True)
class FarmMetrics:
    eligible: bool
    rating: float
    expected_daily: float
    reason: str = ""


@dataclass(frozen=True)
class FarmStatus:
    state: str = "PAUSED"
    condition_id: str = ""
    question: str = ""
    rating: float = 0.0
    expected_daily: float = 0.0
    reason: str = ""
    pid: int = 0

    @property
    def active(self) -> bool:
        return self.state in {"STARTING", "RUNNING", "STOPPING"}


class Process(Protocol):
    pid: int
    returncode: int | None

    async def communicate(self) -> tuple[bytes, bytes]: ...
    def send_signal(self, sig: signal.Signals) -> None: ...
    def kill(self) -> None: ...


MetricsSource = Callable[[str], Awaitable[FarmMetrics]]
Spawner = Callable[..., Awaitable[Process]]


def _reported_quoter_result(output: bytes) -> tuple[str, bool]:
    """Read the final non-secret session result printed by owner_quoter.

    The child emits a single JSON object after its cleanup/reconciliation path.
    Keeping its action code in the owner status turns a generic fail-closed exit
    into an actionable reason without exposing credentials or signed orders.
    """
    lines = output.decode("utf-8", "replace").splitlines()
    for line in reversed(lines):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and value.get("safe_cleanup") is True:
            return (value["action"] if isinstance(value.get("action"), str) else ""), True
        if isinstance(value, dict) and isinstance(value.get("action"), str):
            return value["action"], False
    # Early safety failures happen before owner_quoter can emit its final JSON.
    # Surface only the fixed fail-closed diagnostic, never arbitrary child output
    # that could contain SDK request context.
    for line in reversed(lines):
        marker = "fail-closed:"
        offset = line.find(marker)
        if offset >= 0:
            return line[offset : offset + 300], False
    return "", False


class OwnerFarmController:
    """Run one isolated quoter and stop it when economics cease to qualify."""

    def __init__(
        self,
        metrics: MetricsSource,
        *,
        check_interval_sec: float = 60.0,
        bad_checks_to_stop: int = 2,
        cleanup_timeout_sec: float = 75.0,
        spawner: Spawner = asyncio.create_subprocess_exec,
    ):
        if check_interval_sec <= 0 or bad_checks_to_stop < 1:
            raise ValueError("invalid farm monitor policy")
        self.metrics = metrics
        self.check_interval_sec = check_interval_sec
        self.bad_checks_to_stop = bad_checks_to_stop
        self.cleanup_timeout_sec = cleanup_timeout_sec
        self.spawner = spawner
        self._status = FarmStatus()
        self._process: Process | None = None
        self._task: asyncio.Task[None] | None = None
        self._stop_reason = ""
        self._lock = asyncio.Lock()

    def status(self) -> FarmStatus:
        return self._status

    async def preflight(self, spec: FarmSpec) -> str:
        spec.validate()
        proc = await self.spawner(
            *self._command(spec, live=False),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await proc.communicate()
        text = output.decode("utf-8", "replace")[-2000:]
        if proc.returncode != 0 or "READY_NO_SIGNING" not in text:
            # Only expose fixed, non-sensitive readiness facts.  Child output
            # may include transport context, signed payload material, or SDK
            # diagnostics, so it must not be sent into Telegram wholesale.
            if "fail-closed: two-sided order book required" in text:
                raise RuntimeError(
                    "farm preflight: a two-sided order book is required; "
                    "wait until both bids and asks are present"
                )
            raise RuntimeError("farm paper preflight failed")
        return text

    async def start(self, spec: FarmSpec) -> FarmStatus:
        spec.validate()
        async with self._lock:
            if self._task is not None and not self._task.done():
                raise RuntimeError("a farm session is already active")
            first = await self.metrics(spec.condition_id)
            self._assert_profitable(spec, first)
            env = os.environ.copy()
            env["PHASE2_LIVE_CONFIRMATION"] = "I_ACCEPT_REAL_MONEY_RISK"
            env["PHASE2_AUTOMATION_CONFIRMATION"] = "I_ACCEPT_AUTOMATED_QUOTING"
            self._status = FarmStatus(
                "STARTING",
                spec.condition_id,
                spec.question,
                first.rating,
                first.expected_daily,
                "starting",
            )
            self._process = await self.spawner(
                *self._command(spec, live=True),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            self._status = replace(
                self._status,
                state="RUNNING",
                reason="profitability OK",
                pid=int(getattr(self._process, "pid", 0) or 0),
            )
            log.info("farm_started", extra={"rating": first.rating, "daily": first.expected_daily})
            self._stop_reason = ""
            self._task = asyncio.create_task(
                self._watch(spec, self._process), name="owner-farm-process"
            )
            return self._status

    async def stop(self, reason: str = "operator stop") -> FarmStatus:
        async with self._lock:
            process = self._process
            task = self._task
            if process is None or task is None or task.done():
                return self._status
            log.info("stop_requested")
            self._stop_reason = reason
            self._status = replace(self._status, state="STOPPING", reason=reason)
            self._signal(process)
        try:
            await asyncio.wait_for(asyncio.shield(task), self.cleanup_timeout_sec)
        except asyncio.TimeoutError:
            log.error("cleanup_timeout")
            process.kill()
            await task
        return self._status

    async def wait(self) -> FarmStatus:
        """Wait for the current session to finish without cancelling it."""
        task = self._task
        if task is not None:
            await asyncio.shield(task)
        return self._status

    async def _watch(self, spec: FarmSpec, process: Process) -> None:
        communicate = asyncio.create_task(process.communicate())
        bad = 0
        try:
            while not communicate.done():
                try:
                    await asyncio.wait_for(asyncio.shield(communicate), self.check_interval_sec)
                    break
                except asyncio.TimeoutError:
                    pass
                try:
                    current = await self.metrics(spec.condition_id)
                except Exception:
                    log.warning("metrics_unavailable", exc_info=True)
                    current = FarmMetrics(False, 0, 0, "metrics unavailable")
                self._status = replace(
                    self._status, rating=current.rating, expected_daily=current.expected_daily
                )
                profitable = self._is_profitable(spec, current)
                bad = 0 if profitable else bad + 1
                if bad >= self.bad_checks_to_stop:
                    log.warning(
                        "below_floor",
                        extra={"rating": current.rating, "daily": current.expected_daily},
                    )
                    self._stop_reason = current.reason or "profitability below floor"
                    self._status = replace(self._status, state="STOPPING", reason=self._stop_reason)
                    self._signal(process)
                    break
            output, _ = await communicate
            reported_action, reported_safe = _reported_quoter_result(output)
            clean = process.returncode == 0 and reported_safe
            # A confirmed fill changes the user's inventory.  Its terminal
            # handling must take precedence over the economic monitor's
            # generic stop reason, otherwise Telegram can say only "below
            # floor" while hiding that a break-even exit was attempted.
            inventory_exit = reported_action.startswith(
                ("PULL_BREAK_EVEN_EXIT_", "KILL_BREAK_EVEN_EXIT_")
            )
            reason = (reported_action if inventory_exit else self._stop_reason) or (
                "session ended cleanly"
                if clean
                else (reported_action or "quoter exited fail-closed")
            )
            if not clean:
                # Never log the child output: SDKs may include request context.
                # The action code is sufficient for diagnostics and Telegram.
                log.error("farm_failed", extra={"action": reported_action})
            else:
                log.info("farm_stopped", extra={"action": reported_action})
            self._status = replace(
                self._status, state="PAUSED" if clean else "ERROR", reason=reason, pid=0
            )
        finally:
            self._process = None

    @staticmethod
    def _signal(process: Process) -> None:
        if process.returncode is None:
            process.send_signal(signal.SIGINT)

    @staticmethod
    def _is_profitable(spec: FarmSpec, value: FarmMetrics) -> bool:
        return (
            value.eligible
            and value.rating >= spec.min_rating
            and value.expected_daily >= spec.min_expected_daily
        )

    def _assert_profitable(self, spec: FarmSpec, value: FarmMetrics) -> None:
        if not value.eligible:
            raise RuntimeError(value.reason or "market is no longer eligible")
        if value.rating < spec.min_rating:
            raise RuntimeError(f"rating {value.rating:g} is below your floor {spec.min_rating:g}")
        if value.expected_daily < spec.min_expected_daily:
            raise RuntimeError(
                f"expected ${value.expected_daily:g}/day is below your floor "
                f"${spec.min_expected_daily:g}/day"
            )

    @staticmethod
    def _command(spec: FarmSpec, *, live: bool) -> list[str]:
        mode = "session" if live else "paper"
        command = [
            sys.executable,
            "-m",
            "phase2.owner_quoter",
            "--mode",
            mode,
            "--condition-id",
            spec.condition_id,
            "--yes-token-id",
            spec.yes_token_id,
            "--no-token-id",
            spec.no_token_id,
            "--size",
            str(spec.size),
            "--max-capital",
            str(spec.max_capital_usd),
        ]
        if spec.neg_risk:
            command.append("--neg-risk")
        if live:
            command.extend(
                [
                    "--hold-seconds",
                    str(spec.session_sec),
                    "--max-cycles",
                    str(spec.max_cycles),
                ]
            )
        return command
