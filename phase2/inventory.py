"""Fail-closed inventory classification and non-executing unwind proposals."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class InventoryPolicy:
    max_abs_shares_per_outcome: float = 20.0
    max_net_cost_usd: float = 20.0
    tolerance: float = 1e-8

    def validate(self) -> None:
        if (self.max_abs_shares_per_outcome <= 0
                or self.max_net_cost_usd <= 0
                or self.tolerance <= 0):
            raise ValueError("inventory policy limits must be positive")


@dataclass(frozen=True)
class InventoryDecision:
    condition_id: str
    state: str
    action: str
    yes_shares: float
    no_shares: float
    paired_shares: float
    excess_outcome: str
    excess_shares: float
    net_cost_usd: float
    can_resume: bool
    auto_execute: bool
    reason: str


def analyze_inventory_values(condition_id: str, yes_shares: float,
                             no_shares: float, net_cost_usd: float, *,
                             resolved: bool = False,
                             redeemable: bool = False,
                             policy: InventoryPolicy | None = None,
                             ) -> InventoryDecision:
    """Classify inventory; never authorize an on-chain or market transaction."""
    policy = policy or InventoryPolicy()
    policy.validate()
    if not condition_id.startswith("0x") or len(condition_id) != 66:
        raise ValueError("condition_id must be bytes32 hex")
    values = (yes_shares, no_shares, net_cost_usd)
    if (any(not isinstance(value, (int, float)) for value in values)
            or any(not math.isfinite(float(value)) for value in values)):
        raise RuntimeError("fail-closed: non-numeric inventory")
    if (yes_shares < -policy.tolerance or no_shares < -policy.tolerance
            or net_cost_usd < -policy.tolerance):
        raise RuntimeError("fail-closed: negative inventory values")

    yes = 0.0 if abs(yes_shares) <= policy.tolerance else float(yes_shares)
    no = 0.0 if abs(no_shares) <= policy.tolerance else float(no_shares)
    cost = 0.0 if abs(net_cost_usd) <= policy.tolerance else float(net_cost_usd)
    paired = min(yes, no)
    difference = yes - no
    excess_outcome = ("YES" if difference > policy.tolerance
                      else "NO" if difference < -policy.tolerance else "")
    excess = abs(difference) if excess_outcome else 0.0

    if yes == 0 and no == 0:
        return _decision(condition_id, "FLAT", "RESUME_ALLOWED", yes, no,
                         paired, "", 0, cost, True,
                         "no outcome-token inventory")
    if (yes > policy.max_abs_shares_per_outcome + policy.tolerance
            or no > policy.max_abs_shares_per_outcome + policy.tolerance
            or cost > policy.max_net_cost_usd + policy.tolerance):
        return _decision(condition_id, "OVER_LIMIT", "OWNER_INTERVENTION",
                         yes, no, paired, excess_outcome, excess, cost, False,
                         "inventory exceeds the owner-only hard limit")
    if resolved:
        if redeemable:
            return _decision(condition_id, "REDEEM_READY", "PROPOSE_REDEEM",
                             yes, no, paired, excess_outcome, excess, cost, False,
                             "resolved position is reported redeemable")
        return _decision(condition_id, "RESOLVED_WAIT", "WAIT_REDEEMABLE",
                         yes, no, paired, excess_outcome, excess, cost, False,
                         "resolution observed but redemption is not yet authoritative")
    if paired > policy.tolerance and not excess_outcome:
        return _decision(condition_id, "PAIRED", "PROPOSE_MERGE",
                         yes, no, paired, "", 0, cost, False,
                         "equal YES+NO inventory can be merged to pUSD")
    if paired > policy.tolerance:
        return _decision(condition_id, f"SKEWED_{excess_outcome}",
                         "PROPOSE_PARTIAL_MERGE_AND_REVIEW", yes, no, paired,
                         excess_outcome, excess, cost, False,
                         "paired portion is mergeable; excess remains directional")
    outcome = "YES" if yes > 0 else "NO"
    return _decision(condition_id, f"ONE_SIDED_{outcome}", "OWNER_REVIEW",
                     yes, no, 0, outcome, yes or no, cost, False,
                     "one-sided inventory must not be auto-hedged at market")


def analyze_risk_state(condition_id: str, yes_token_id: str, no_token_id: str,
                       state: Any, *, resolved: bool = False,
                       policy: InventoryPolicy | None = None) -> InventoryDecision:
    known = {yes_token_id, no_token_id}
    unknown = {token for token, shares in state.shares_by_token.items()
               if token not in known and abs(float(shares)) > 1e-8}
    if unknown:
        raise RuntimeError("fail-closed: inventory contains an unknown token")
    return analyze_inventory_values(
        condition_id, float(state.shares_by_token.get(yes_token_id, 0)),
        float(state.shares_by_token.get(no_token_id, 0)),
        float(state.net_cost_usd), resolved=resolved, policy=policy)


def analyze_reconciliation(snapshot: Any, yes_token_id: str, no_token_id: str,
                           *, resolved: bool = False,
                           policy: InventoryPolicy | None = None,
                           ) -> InventoryDecision:
    if len(snapshot.condition_ids) != 1:
        raise RuntimeError("fail-closed: inventory analysis requires one market")
    condition_id = snapshot.condition_ids[0]
    shares = {yes_token_id: 0.0, no_token_id: 0.0}
    cost = 0.0
    redeemable = False
    for row in snapshot.positions:
        if str(row.get("conditionId") or "") != condition_id:
            raise RuntimeError("fail-closed: position escaped inventory scope")
        token = str(row.get("asset") or "")
        size = _number(row.get("size"))
        initial_value = _number(row.get("initialValue"))
        if token not in shares and (abs(size) > 1e-8 or abs(initial_value) > 1e-8):
            raise RuntimeError("fail-closed: inventory contains an unknown token")
        if token in shares:
            shares[token] += size
        cost += initial_value
        redeemable = redeemable or row.get("redeemable") is True
    return analyze_inventory_values(
        condition_id, shares[yes_token_id], shares[no_token_id], cost,
        resolved=resolved, redeemable=redeemable, policy=policy)


class InventoryCoordinator:
    def __init__(self, store: Any, policy: InventoryPolicy | None = None):
        self.store = store
        self.policy = policy or InventoryPolicy()
        self.policy.validate()

    def record_state(self, condition_id: str, yes_token_id: str,
                     no_token_id: str, state: Any, *,
                     resolved: bool = False) -> InventoryDecision:
        decision = analyze_risk_state(
            condition_id, yes_token_id, no_token_id, state,
            resolved=resolved, policy=self.policy)
        self.store.record_inventory_decision(decision)
        return decision


def _decision(condition_id: str, state: str, action: str, yes: float, no: float,
              paired: float, excess_outcome: str, excess: float, cost: float,
              can_resume: bool, reason: str) -> InventoryDecision:
    return InventoryDecision(
        condition_id, state, action, yes, no, paired, excess_outcome, excess,
        cost, can_resume, False, reason)


def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("fail-closed: malformed inventory numeric value") from exc
