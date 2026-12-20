"""Prepare, post and verify signed orders."""

from __future__ import annotations

from typing import Any

from ..quoter import (
    QuotePlan,
)


def _safe_exception_label(exc: Exception) -> str:
    """Return a diagnostic that cannot contain signing or request material."""
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    if isinstance(status_code, int) and 100 <= status_code <= 599:
        return f"HTTP_{status_code}"
    return type(exc).__name__


def assert_no_preexisting_open_orders(client: Any) -> None:
    """Keep the account-wide heartbeat from taking ownership of manual orders."""
    orders = client.get_open_orders()
    if not isinstance(orders, list):
        raise RuntimeError("fail-closed: malformed open-orders response")
    if any(not isinstance(order, dict) for order in orders):
        raise RuntimeError("fail-closed: malformed open order")
    if orders:
        raise RuntimeError(
            "fail-closed: auto-farm requires zero pre-existing open orders "
            "because the CLOB heartbeat dead-man switch is account-wide"
        )


def signed_order_hash(client: Any, signed_order: Any, neg_risk: bool) -> str:
    """Return the V2 EIP-712 order hash used by CLOB as ``orderID``."""
    from py_clob_client_v2.config import get_contract_config
    from py_clob_client_v2.order_utils import ExchangeOrderBuilderV2

    config = get_contract_config(client.builder.signer.get_chain_id())
    exchange = config.neg_risk_exchange_v2 if neg_risk else config.exchange_v2
    builder = ExchangeOrderBuilderV2(
        exchange, client.builder.signer.get_chain_id(), client.builder.signer
    )
    return builder.build_order_hash(builder.build_order_typed_data(signed_order))


class LiveOrderGateway:
    """Narrow signing/posting surface; cancellation remains a separate adapter."""

    def __init__(self, client: Any, *, neg_risk: bool):
        self.client = client
        self.neg_risk = neg_risk

    def prepare(self, plan: QuotePlan, ticks: dict[str, float]) -> tuple[dict[str, Any], ...]:
        from py_clob_client_v2.clob_types import OrderArgsV2, PartialCreateOrderOptions
        from py_clob_client_v2.order_builder.constants import BUY

        result: list[dict[str, Any]] = []
        for leg in plan.legs:
            tick = str(ticks[leg.outcome])
            signed = self.client.create_order(
                OrderArgsV2(token_id=leg.token_id, price=leg.price, size=leg.size, side=BUY),
                PartialCreateOrderOptions(tick_size=tick, neg_risk=self.neg_risk),
            )
            result.append(
                {
                    "order_id": signed_order_hash(self.client, signed, self.neg_risk),
                    "token_id": leg.token_id,
                    "outcome": leg.outcome,
                    "side": "BUY",
                    "price": leg.price,
                    "size": leg.size,
                    "signed": signed,
                }
            )
        return tuple(result)

    def post(self, prepared: tuple[dict[str, Any], ...]) -> tuple[dict[str, Any], ...]:
        from py_clob_client_v2.clob_types import OrderType, PostOrdersV2Args

        response = self.client.post_orders(
            [PostOrdersV2Args(order=item["signed"], orderType=OrderType.GTC) for item in prepared],
            post_only=True,
        )
        if not isinstance(response, list) or len(response) != len(prepared):
            raise RuntimeError("fail-closed: malformed batch-post response")
        return tuple(response)

    def prepare_break_even_exit(
        self, fills: tuple[Any, ...], ticks: dict[str, float]
    ) -> tuple[dict[str, Any], ...]:
        """Create post-only SELL intents at each confirmed buy's exact price."""
        from py_clob_client_v2.clob_types import OrderArgsV2, PartialCreateOrderOptions
        from py_clob_client_v2.order_builder.constants import SELL

        prepared: list[dict[str, Any]] = []
        for fill in fills:
            if fill.side != "BUY" or fill.size <= 0 or not 0 < fill.price < 1:
                raise RuntimeError("fail-closed: invalid confirmed buy fill for exit")
            tick = str(ticks.get(fill.outcome) or "")
            if not tick:
                raise RuntimeError("fail-closed: missing tick for break-even exit")
            signed = self.client.create_order(
                OrderArgsV2(token_id=fill.token_id, price=fill.price, size=fill.size, side=SELL),
                PartialCreateOrderOptions(tick_size=tick, neg_risk=self.neg_risk),
            )
            prepared.append(
                {
                    "order_id": signed_order_hash(self.client, signed, self.neg_risk),
                    "token_id": fill.token_id,
                    "outcome": fill.outcome,
                    "side": "SELL",
                    "price": fill.price,
                    "size": fill.size,
                    "signed": signed,
                }
            )
        if not prepared:
            raise RuntimeError("fail-closed: no confirmed buy fills for exit")
        return tuple(prepared)

    def scoring(self, order_ids: set[str]) -> dict[str, bool]:
        from py_clob_client_v2.clob_types import OrdersScoringParams

        response = self.client.are_orders_scoring(OrdersScoringParams(orderIds=sorted(order_ids)))
        if (
            not isinstance(response, dict)
            or set(response) != order_ids
            or any(type(value) is not bool for value in response.values())
        ):
            raise RuntimeError("fail-closed: malformed batch scoring response")
        return response


def validate_post_results(
    prepared: tuple[dict[str, Any], ...], responses: tuple[dict[str, Any], ...]
) -> set[str]:
    """Require both post-only legs to be live and hash-identical."""
    return _validate_live_post_results(prepared, responses, expected=2)


def _validate_live_post_results(
    prepared: tuple[dict[str, Any], ...], responses: tuple[dict[str, Any], ...], *, expected: int
) -> set[str]:
    if len(prepared) != expected or len(responses) != expected:
        raise RuntimeError("fail-closed: unexpected post-only acknowledgement count")
    live: set[str] = set()
    for intent, response in zip(prepared, responses, strict=True):
        if not isinstance(response, dict):
            raise RuntimeError("fail-closed: malformed order acknowledgement")
        order_id = str(response.get("orderID") or "")
        status = str(response.get("status") or "").lower()
        if order_id != intent["order_id"]:
            raise RuntimeError("fail-closed: returned order ID differs from signed hash")
        if response.get("success") is not True or status != "live":
            raise RuntimeError("fail-closed: both post-only legs must become live")
        live.add(order_id)
    if len(live) != expected:
        raise RuntimeError("fail-closed: post-only acknowledgement IDs are not distinct")
    return live
