"""Read-only REST reconciliation for the Phase 2 owner process."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from dataclasses import dataclass
from typing import Any


CLOB_HOST = "https://clob.polymarket.com"
DATA_HOST = "https://data-api.polymarket.com"


@dataclass(frozen=True)
class ReconciliationSnapshot:
    condition_ids: tuple[str, ...]
    orders: tuple[dict[str, Any], ...]
    trades: tuple[dict[str, Any], ...]
    positions: tuple[dict[str, Any], ...]
    fetched_at: float


class RestReconciler:
    """Fetch a complete, market-scoped owner snapshot without mutating CLOB state."""

    def __init__(self, client: Any, deposit_wallet: str,
                 condition_ids: tuple[str, ...], *,
                 data_host: str = DATA_HOST, lookback_sec: int = 86_400,
                 http_client: Any | None = None):
        if not condition_ids:
            raise ValueError("at least one condition ID is required")
        if not deposit_wallet.startswith("0x") or len(deposit_wallet) != 42:
            raise ValueError("deposit wallet must be a Polygon address")
        if lookback_sec <= 0:
            raise ValueError("lookback_sec must be positive")
        self.client = client
        self.deposit_wallet = deposit_wallet
        self.condition_ids = tuple(dict.fromkeys(condition_ids))
        self.data_host = data_host.rstrip("/")
        self.lookback_sec = lookback_sec
        self.http_client = http_client

    @classmethod
    def from_env(cls, credentials: Any, condition_ids: tuple[str, ...]) -> "RestReconciler":
        private_key = os.getenv("PHASE2_OWNER_PRIVATE_KEY", "")
        deposit_wallet = os.getenv("PHASE2_DEPOSIT_WALLET", "")
        if not private_key or not deposit_wallet:
            raise ValueError("REST reconciliation requires owner signer and deposit wallet")

        from py_clob_client_v2 import ApiCreds, ClobClient, SignatureTypeV2

        client = ClobClient(
            host=os.getenv("PHASE2_CLOB_HOST", CLOB_HOST),
            chain_id=137,
            key=private_key,
            creds=ApiCreds(credentials.api_key, credentials.secret,
                           credentials.passphrase),
            signature_type=SignatureTypeV2.POLY_1271,
            funder=deposit_wallet,
            use_server_time=True,
            retry_on_error=False,
        )
        return cls(client, deposit_wallet, condition_ids)

    async def fetch(self) -> ReconciliationSnapshot:
        return await asyncio.to_thread(self._fetch)

    def _fetch(self) -> ReconciliationSnapshot:
        from py_clob_client_v2.clob_types import OpenOrderParams, TradeParams

        after = int(time.time()) - self.lookback_sec
        orders: list[dict[str, Any]] = []
        trades: list[dict[str, Any]] = []
        for condition_id in self.condition_ids:
            orders.extend(self.client.get_open_orders(
                OpenOrderParams(market=condition_id)))
            trades.extend(self.client.get_trades(
                TradeParams(market=condition_id, after=after)))
        positions = self._fetch_positions()
        return ReconciliationSnapshot(
            self.condition_ids,
            tuple(_dedupe_rows(orders, "id")),
            tuple(_dedupe_rows(trades, "id")),
            tuple(_dedupe_rows(positions, "asset")),
            time.time(),
        )

    def _fetch_positions(self) -> list[dict[str, Any]]:
        import httpx

        params = {
            "user": self.deposit_wallet,
            "market": ",".join(self.condition_ids),
            "sizeThreshold": 0,
            "limit": 500,
            "offset": 0,
        }
        rows: list[dict[str, Any]] = []
        while True:
            if self.http_client is None:
                response = httpx.get(f"{self.data_host}/positions", params=params,
                                     timeout=15)
            else:
                response = self.http_client.get(
                    f"{self.data_host}/positions", params=params, timeout=15)
            response.raise_for_status()
            page = response.json()
            if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
                raise RuntimeError("fail-closed: malformed positions response")
            rows.extend(page)
            if len(page) < 500:
                return rows
            params["offset"] += 500


def snapshot_fingerprint(snapshot: ReconciliationSnapshot) -> str:
    """Stable digest excluding fetch time; suitable for two-snapshot gating."""
    payload = {
        "condition_ids": sorted(snapshot.condition_ids),
        "orders": sorted((_safety_fields(row, (
            "id", "market", "asset_id", "side", "price", "original_size",
            "size_matched", "status")) for row in snapshot.orders),
            key=lambda row: str(row.get("id") or "")),
        "trades": sorted((_safety_fields(row, (
            "id", "market", "asset_id", "side", "size", "price", "status",
            "taker_order_id", "trader_side", "maker_orders"))
            for row in snapshot.trades),
            key=lambda row: str(row.get("id") or "")),
        "positions": sorted((_safety_fields(row, (
            "conditionId", "asset", "size", "avgPrice", "initialValue",
            "totalBought", "outcome")) for row in snapshot.positions),
            key=lambda row: str(row.get("asset") or "")),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True, default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def _safety_fields(row: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {field: row.get(field) for field in fields if field in row}


def _dedupe_rows(rows: list[Any], key: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise RuntimeError("fail-closed: malformed reconciliation row")
        value = str(row.get(key) or "")
        if not value:
            raise RuntimeError(f"fail-closed: reconciliation row has no {key}")
        normalized = dict(row)
        if value in seen:
            if normalized != seen[value]:
                raise RuntimeError("fail-closed: conflicting reconciliation rows")
            continue
        seen[value] = normalized
        result.append(normalized)
    return result
