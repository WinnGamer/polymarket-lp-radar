"""Durable SQL store for Phase 2 orders, fills, positions, and checkpoints."""
from __future__ import annotations

import json
import time
from dataclasses import asdict
from decimal import Decimal
from typing import Any

from sqlalchemy import (JSON, Boolean, Column, Float, Integer, MetaData, Numeric, String,
                        Table, Text, and_, create_engine, delete,
                        insert, select, update)


metadata = MetaData()
SCHEMA_VERSION = 7

schema_meta = Table(
    "phase2_schema_meta", metadata,
    Column("id", Integer, primary_key=True),
    Column("version", Integer, nullable=False),
)

orders = Table(
    "phase2_orders", metadata,
    Column("order_id", String(100), primary_key=True),
    Column("condition_id", String(66), nullable=False, index=True),
    Column("token_id", String(100), nullable=False),
    Column("outcome", String(32), nullable=False),
    Column("side", String(8), nullable=False),
    Column("price", Numeric(38, 18), nullable=False),
    Column("original_size", Numeric(38, 18), nullable=False),
    Column("size_matched", Numeric(38, 18), nullable=False),
    Column("event_type", String(32), nullable=False),
    Column("status", String(64), nullable=False),
    Column("known", Boolean, nullable=False, default=True),
    Column("updated_at", Float, nullable=False),
)

trades = Table(
    "phase2_trades", metadata,
    Column("trade_id", String(100), primary_key=True),
    Column("condition_id", String(66), nullable=False, index=True),
    Column("status", String(64), nullable=False),
    Column("applied", Boolean, nullable=False),
    Column("updated_at", Float, nullable=False),
)

fills = Table(
    "phase2_fills", metadata,
    Column("trade_id", String(100), primary_key=True),
    Column("order_id", String(100), primary_key=True),
    Column("condition_id", String(66), nullable=False, index=True),
    Column("token_id", String(100), nullable=False),
    Column("outcome", String(32), nullable=False),
    Column("side", String(8), nullable=False),
    Column("size", Numeric(38, 18), nullable=False),
    Column("price", Numeric(38, 18), nullable=False),
    Column("applied", Boolean, nullable=False),
    Column("confirmed_at", Float),
    Column("updated_at", Float, nullable=False),
)

positions = Table(
    "phase2_positions", metadata,
    Column("condition_id", String(66), primary_key=True),
    Column("token_id", String(100), primary_key=True),
    Column("outcome", String(32), nullable=False),
    Column("shares", Numeric(38, 18), nullable=False),
    Column("initial_value", Numeric(38, 18), nullable=False),
    Column("source", String(32), nullable=False),
    Column("updated_at", Float, nullable=False),
)

reconciliation_runs = Table(
    "phase2_reconciliation_runs", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("scope_key", Text, nullable=False, index=True),
    Column("snapshot_hash", String(64), nullable=False),
    Column("orders_count", Integer, nullable=False),
    Column("trades_count", Integer, nullable=False),
    Column("positions_count", Integer, nullable=False),
    Column("action", String(64), nullable=False),
    Column("fetched_at", Float, nullable=False),
    Column("created_at", Float, nullable=False),
)

checkpoints = Table(
    "phase2_checkpoints", metadata,
    Column("scope_key", Text, primary_key=True),
    Column("snapshot_hash", String(64), nullable=False),
    Column("stable_count", Integer, nullable=False),
    Column("safe_resume", Boolean, nullable=False),
    Column("state_json", JSON, nullable=False),
    Column("updated_at", Float, nullable=False),
)

inventory_decisions = Table(
    "phase2_inventory_decisions", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("condition_id", String(66), nullable=False, index=True),
    Column("state", String(64), nullable=False),
    Column("action", String(64), nullable=False),
    Column("yes_shares", Numeric(38, 18), nullable=False),
    Column("no_shares", Numeric(38, 18), nullable=False),
    Column("paired_shares", Numeric(38, 18), nullable=False),
    Column("excess_shares", Numeric(38, 18), nullable=False),
    Column("net_cost_usd", Numeric(38, 18), nullable=False),
    Column("auto_execute", Boolean, nullable=False),
    Column("details", JSON, nullable=False),
    Column("created_at", Float, nullable=False),
)

ctf_proposals = Table(
    "phase2_ctf_proposals", metadata,
    Column("digest", String(64), primary_key=True),
    Column("condition_id", String(66), nullable=False, index=True),
    Column("kind", String(32), nullable=False),
    Column("amount_raw", Numeric(78, 0)),
    Column("calls", JSON, nullable=False),
    Column("auto_execute", Boolean, nullable=False),
    Column("status", String(32), nullable=False),
    Column("created_at", Float, nullable=False),
)

relayer_payloads = Table(
    "phase2_relayer_payloads", metadata,
    Column("fingerprint", String(64), primary_key=True),
    Column("proposal_digest", String(64), nullable=False, index=True),
    Column("condition_id", String(66), nullable=False, index=True),
    Column("kind", String(32), nullable=False),
    Column("from_address", String(42), nullable=False),
    Column("wallet_address", String(42), nullable=False),
    Column("nonce", String(78), nullable=False),
    Column("deadline", String(78), nullable=False),
    Column("calls_digest", String(64), nullable=False),
    Column("signature_digest", String(64), nullable=False),
    Column("verified", Boolean, nullable=False),
    Column("status", String(32), nullable=False),
    Column("created_at", Float, nullable=False),
)

relayer_submissions = Table(
    "phase2_relayer_submissions", metadata,
    Column("fingerprint", String(64), primary_key=True),
    Column("proposal_digest", String(64), nullable=False),
    Column("nonce", String(78), nullable=False),
    Column("deadline", String(78), nullable=False),
    Column("status", String(32), nullable=False),
    Column("transaction_id", String(100)),
    Column("transaction_hash", String(100)),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
)

session_signers = Table(
    "phase2_session_signers", metadata,
    Column("owner_chat_id", Integer, primary_key=True),
    Column("signer_address", String(42), nullable=False, unique=True),
    Column("wallet_address", String(42), nullable=False),
    Column("encrypted_private_key", Text, nullable=False),
    Column("key_fingerprint", String(64), nullable=False),
    Column("state", String(32), nullable=False),
    Column("ttl_sec", Integer, nullable=False),
    Column("max_balance_raw", Numeric(78, 0), nullable=False),
    Column("onchain_valid_until", Integer, nullable=False, default=0),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    Column("revoked_at", Float),
)

reward_observations = Table(
    "phase2_reward_observations", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("condition_id", String(66), nullable=False, index=True),
    Column("observed_at", Float, nullable=False, index=True),
    Column("reward_date", String(10), nullable=False),
    Column("earning_percentage", Float),
    Column("confirmed_earnings", Float),
)


class Phase2Store:
    def __init__(self, database_url: str, *, engine: Any | None = None):
        if not database_url and engine is None:
            raise ValueError("Phase 2 database URL is required")
        self.engine = engine or create_engine(database_url, pool_pre_ping=True)

    def create_schema(self) -> None:
        metadata.create_all(self.engine)
        with self.engine.begin() as conn:
            version = conn.execute(select(schema_meta.c.version).where(
                schema_meta.c.id == 1)).scalar_one_or_none()
            if version is None:
                conn.execute(insert(schema_meta).values(id=1, version=SCHEMA_VERSION))
            elif version in {1, 2, 3, 4, 5, 6}:
                conn.execute(update(schema_meta).where(
                    schema_meta.c.id == 1).values(version=SCHEMA_VERSION))
            elif version != SCHEMA_VERSION:
                raise RuntimeError("unsupported Phase 2 database schema version")

    def create_session_signer(
            self, *, owner_chat_id: int, signer_address: str,
            wallet_address: str, encrypted_private_key: str,
            key_fingerprint: str, ttl_sec: int,
            max_balance_raw: int) -> None:
        """Persist one pending signer without ever returning/logging plaintext."""
        if owner_chat_id <= 0 or not encrypted_private_key:
            raise ValueError("session signer owner and encrypted key are required")
        now = time.time()
        with self.engine.begin() as conn:
            existing = conn.execute(select(session_signers).where(
                session_signers.c.owner_chat_id == owner_chat_id
            )).mappings().first()
            if existing and existing["state"] not in {"REVOKED", "EXPIRED"}:
                raise RuntimeError(
                    "fail-closed: revoke or expire the existing session signer first")
            values = {
                "owner_chat_id": owner_chat_id,
                "signer_address": signer_address,
                "wallet_address": wallet_address,
                "encrypted_private_key": encrypted_private_key,
                "key_fingerprint": key_fingerprint,
                "state": "PENDING", "ttl_sec": ttl_sec,
                "max_balance_raw": max_balance_raw,
                "onchain_valid_until": 0, "created_at": now,
                "updated_at": now, "revoked_at": None,
            }
            if existing:
                conn.execute(update(session_signers).where(
                    session_signers.c.owner_chat_id == owner_chat_id
                ).values(**values))
            else:
                conn.execute(insert(session_signers).values(**values))

    def record_reward_observation(self, *, condition_id: str, reward_date: str,
                                  earning_percentage: float | None,
                                  confirmed_earnings: float | None,
                                  observed_at: float | None = None) -> None:
        """Persist an authenticated reward observation, never credentials.

        Percentage is Polymarket's current share of the pool.  Earnings are
        settled/day-scoped values and may be absent before a payout is known.
        """
        if not condition_id or len(reward_date) != 10:
            raise ValueError("invalid reward observation")
        with self.engine.begin() as conn:
            conn.execute(insert(reward_observations).values(
                condition_id=condition_id, observed_at=observed_at or time.time(),
                reward_date=reward_date, earning_percentage=earning_percentage,
                confirmed_earnings=confirmed_earnings,
            ))

    def latest_reward_observation(self, condition_id: str) -> dict[str, Any] | None:
        with self.engine.begin() as conn:
            row = conn.execute(select(reward_observations).where(
                reward_observations.c.condition_id == condition_id
            ).order_by(reward_observations.c.observed_at.desc()).limit(1)).mappings().first()
        return dict(row) if row is not None else None

    def get_session_signer(self, owner_chat_id: int) -> dict[str, Any] | None:
        """Return public metadata only; encrypted material is deliberately omitted."""
        with self.engine.begin() as conn:
            row = conn.execute(select(session_signers).where(
                session_signers.c.owner_chat_id == owner_chat_id
            )).mappings().first()
        if row is None:
            return None
        return {key: row[key] for key in (
            "owner_chat_id", "signer_address", "wallet_address",
            "key_fingerprint", "state", "ttl_sec", "max_balance_raw",
            "onchain_valid_until", "created_at", "updated_at", "revoked_at",
        )}

    def get_session_signer_ciphertext(self, owner_chat_id: int) -> str:
        """Internal vault boundary used only immediately before local signing."""
        with self.engine.begin() as conn:
            value = conn.execute(select(
                session_signers.c.encrypted_private_key).where(
                session_signers.c.owner_chat_id == owner_chat_id
            )).scalar_one_or_none()
        if not value:
            raise RuntimeError("fail-closed: session signer ciphertext is missing")
        return str(value)

    def update_session_signer_policy(
            self, owner_chat_id: int, *, ttl_sec: int,
            max_balance_raw: int) -> None:
        with self.engine.begin() as conn:
            changed = conn.execute(update(session_signers).where(
                session_signers.c.owner_chat_id == owner_chat_id
            ).values(ttl_sec=ttl_sec, max_balance_raw=max_balance_raw,
                     updated_at=time.time())).rowcount
        if changed != 1:
            raise RuntimeError("fail-closed: session signer is missing")

    def mark_session_signer(
            self, owner_chat_id: int, state: str, *,
            onchain_valid_until: int = 0) -> None:
        normalized = str(state or "").upper()
        if normalized not in {"PENDING", "ACTIVE", "EXPIRED", "REVOKED", "ERROR"}:
            raise ValueError("invalid session signer state")
        now = time.time()
        values: dict[str, Any] = {
            "state": normalized, "onchain_valid_until": int(onchain_valid_until),
            "updated_at": now,
        }
        if normalized == "REVOKED":
            values["revoked_at"] = now
        with self.engine.begin() as conn:
            changed = conn.execute(update(session_signers).where(
                session_signers.c.owner_chat_id == owner_chat_id
            ).values(**values)).rowcount
        if changed != 1:
            raise RuntimeError("fail-closed: session signer is missing")

    def hydrate_state(self, state: Any, condition_ids: tuple[str, ...]) -> None:
        from .user_ws import FillRecord, FillStreak, OrderRecord

        scope = set(condition_ids)
        if not scope:
            raise ValueError("at least one condition ID is required")
        with self.engine.begin() as conn:
            order_rows = conn.execute(select(orders).where(
                orders.c.condition_id.in_(scope))).mappings().all()
            trade_rows = conn.execute(select(trades).where(
                trades.c.condition_id.in_(scope))).mappings().all()
            fill_rows = conn.execute(select(fills).where(
                fills.c.condition_id.in_(scope))).mappings().all()
            position_rows = conn.execute(select(positions).where(
                positions.c.condition_id.in_(scope))).mappings().all()

        for row in order_rows:
            state.orders[row["order_id"]] = OrderRecord(
                row["order_id"], row["condition_id"], row["token_id"],
                row["outcome"], row["side"], _float(row["price"]),
                _float(row["original_size"]), _float(row["size_matched"]),
                row["event_type"], row["status"],
            )
        state.applied_trades.update(
            row["trade_id"] for row in trade_rows if row["applied"])
        trade_by_id = {row["trade_id"]: row for row in trade_rows}
        for row in fill_rows:
            record = FillRecord(
                row["trade_id"], row["order_id"], row["condition_id"],
                row["token_id"], row["outcome"], row["side"],
                _float(row["size"]), _float(row["price"]),
            )
            trade = trade_by_id.get(row["trade_id"])
            if trade and not trade["applied"] and trade["status"] != "FAILED":
                state.fills_by_trade.setdefault(row["trade_id"], []).append(record)
        state.fills_by_trade = {
            key: tuple(value) for key, value in state.fills_by_trade.items()}
        state.pending_fills.update(state.fills_by_trade)
        recent_fills = sorted(
            (row for row in fill_rows
             if row["applied"] and row["confirmed_at"] is not None),
            key=lambda row: _float(row["confirmed_at"]),
        )
        now = time.time()
        for row in recent_fills:
            confirmed_at = _float(row["confirmed_at"])
            if confirmed_at < now - 600:
                continue
            streak = state.streaks.setdefault(row["condition_id"], FillStreak())
            direction = f'{row["token_id"]}:{row["side"]}'
            if streak.direction != direction:
                streak.direction = direction
                streak.timestamps = []
            streak.timestamps.append(confirmed_at)
            if len(streak.timestamps) >= 3:
                streak.cooldown_until = confirmed_at + 900
        if any(streak.cooldown_until > now for streak in state.streaks.values()):
            state.action = "KILL_FILL_STREAK_COOLDOWN"
        state.shares_by_token = {
            row["token_id"]: _float(row["shares"]) for row in position_rows}
        state.cost_by_token = {
            row["token_id"]: _float(row["initial_value"]) for row in position_rows}
        state.net_cost_usd = sum(state.cost_by_token.values())

    def record_event(self, event: Any, state: Any) -> None:
        now = time.time()
        with self.engine.begin() as conn:
            if event.kind == "order":
                order_id = str(event.payload.get("id") or "")
                record = state.orders.get(order_id)
                if record is None:
                    raise RuntimeError("fail-closed: order event missing normalized record")
                _upsert(conn, orders, orders.c.order_id == order_id, {
                    "order_id": order_id, "condition_id": record.condition_id,
                    "token_id": record.token_id, "outcome": record.outcome,
                    "side": record.side, "price": record.price,
                    "original_size": record.original_size,
                    "size_matched": record.size_matched,
                    "event_type": record.event_type, "status": record.status,
                    "known": True, "updated_at": now,
                })
            elif event.kind == "trade":
                trade_id = str(event.payload.get("id") or "")
                if not trade_id:
                    raise RuntimeError("fail-closed: trade event missing ID")
                status = _trade_status(event.payload.get("status"))
                applied = trade_id in state.applied_trades
                _upsert(conn, trades, trades.c.trade_id == trade_id, {
                    "trade_id": trade_id, "condition_id": event.condition_id,
                    "status": status, "applied": applied, "updated_at": now,
                })
                for fill in state.fills_by_trade.get(trade_id, ()):
                    predicate = and_(fills.c.trade_id == trade_id,
                                     fills.c.order_id == fill.order_id)
                    existing_confirmed_at = conn.execute(select(
                        fills.c.confirmed_at).where(predicate)).scalar_one_or_none()
                    confirmed_at = existing_confirmed_at
                    if applied and confirmed_at is None:
                        confirmed_at = _event_timestamp(event.payload, now)
                    _upsert(conn, fills, and_(
                        fills.c.trade_id == trade_id,
                        fills.c.order_id == fill.order_id,
                    ), {
                        "trade_id": trade_id, "order_id": fill.order_id,
                        "condition_id": fill.condition_id,
                        "token_id": fill.token_id, "outcome": fill.outcome,
                        "side": fill.side, "size": fill.size, "price": fill.price,
                        "applied": applied, "confirmed_at": confirmed_at,
                        "updated_at": now,
                    })
                    self._upsert_position_from_state(conn, fill.condition_id,
                                                     fill.token_id, fill.outcome,
                                                     state, "user_ws", now)

    def confirmed_fills_since(self, condition_id: str, since: float) -> list[dict[str, Any]]:
        """Return confirmed fills recorded after a farm session began.

        The Telegram process uses this read-only ledger query for notifications.
        A fill is considered confirmed only when its parent trade was applied;
        pending trade lifecycle messages must never notify the operator as a
        completed execution.
        """
        if not condition_id or since <= 0:
            raise ValueError("condition_id and positive since timestamp are required")
        statement = (
            select(
                fills.c.trade_id, fills.c.order_id, fills.c.condition_id,
                fills.c.outcome, fills.c.side, fills.c.size, fills.c.price,
                fills.c.updated_at,
            )
            .join(trades, and_(
                trades.c.trade_id == fills.c.trade_id,
                trades.c.condition_id == fills.c.condition_id,
            ))
            .where(and_(
                fills.c.condition_id == condition_id,
                fills.c.updated_at >= since,
                trades.c.status == "CONFIRMED",
                trades.c.applied.is_(True),
            ))
            .order_by(fills.c.updated_at.asc())
        )
        with self.engine.begin() as conn:
            return [dict(row) for row in conn.execute(statement).mappings().all()]

    def register_signed_intents(self, condition_id: str,
                                intents: tuple[dict[str, Any], ...]) -> None:
        """Persist deterministic order hashes before any network POST."""
        if not intents:
            raise ValueError("at least one signed intent is required")
        now = time.time()
        seen: set[str] = set()
        with self.engine.begin() as conn:
            for intent in intents:
                order_id = str(intent.get("order_id") or "")
                token_id = str(intent.get("token_id") or "")
                if not order_id or order_id in seen or not token_id:
                    raise ValueError("signed intents require unique order and token IDs")
                seen.add(order_id)
                _upsert(conn, orders, orders.c.order_id == order_id, {
                    "order_id": order_id, "condition_id": condition_id,
                    "token_id": token_id,
                    "outcome": str(intent.get("outcome") or "").upper(),
                    "side": str(intent.get("side") or "BUY").upper(),
                    "price": _float(intent.get("price")),
                    "original_size": _float(intent.get("size")),
                    "size_matched": 0, "event_type": "INTENT_SIGNED",
                    "status": "INTENT_SIGNED", "known": True,
                    "updated_at": now,
                })

    def mark_post_result(self, order_id: str, status: str) -> None:
        """Record the exchange acknowledgement for a pre-registered intent."""
        normalized = str(status or "").upper()
        if not order_id or not normalized:
            raise ValueError("order ID and post status are required")
        with self.engine.begin() as conn:
            changed = conn.execute(update(orders).where(and_(
                orders.c.order_id == order_id,
                orders.c.known.is_(True),
            )).values(event_type="POST_RESULT", status=normalized,
                      updated_at=time.time())).rowcount
        if changed != 1:
            raise RuntimeError("fail-closed: post result has no signed intent")

    def mark_orders_status(self, order_ids: set[str], status: str) -> None:
        """Bulk-update known orders after cancellation/reconciliation."""
        normalized = str(status or "").upper()
        scoped = {str(order_id) for order_id in order_ids if order_id}
        if not scoped or not normalized:
            raise ValueError("known order IDs and status are required")
        with self.engine.begin() as conn:
            known = set(conn.execute(select(orders.c.order_id).where(and_(
                orders.c.order_id.in_(scoped),
                orders.c.known.is_(True),
            ))).scalars())
            if known != scoped:
                raise RuntimeError(
                    "fail-closed: bulk status escaped known order registry")
            conn.execute(update(orders).where(
                orders.c.order_id.in_(scoped)).values(
                    event_type="REST_RECONCILIATION", status=normalized,
                    updated_at=time.time()))

    def record_reconciliation(self, snapshot: Any, state: Any, action: str,
                              snapshot_hash: str) -> bool:
        scope_key = _scope_key(snapshot.condition_ids)
        now = time.time()
        with self.engine.begin() as conn:
            previous = conn.execute(select(checkpoints).where(
                checkpoints.c.scope_key == scope_key)).mappings().first()
            stable_count = (int(previous["stable_count"]) + 1
                            if previous and previous["snapshot_hash"] == snapshot_hash
                            else 1)
            clean = (action == "HOLD" and not snapshot.orders
                     and all(_trade_status(row.get("status")) in {"CONFIRMED", "FAILED"}
                             for row in snapshot.trades))
            safe_resume = clean and stable_count >= 2

            condition_scope = set(snapshot.condition_ids)
            conn.execute(delete(positions).where(
                positions.c.condition_id.in_(condition_scope)))
            for row in snapshot.positions:
                conn.execute(insert(positions).values(
                    condition_id=str(row["conditionId"]),
                    token_id=str(row["asset"]), outcome=str(row.get("outcome") or ""),
                    shares=_float(row.get("size")),
                    initial_value=_float(row.get("initialValue")),
                    source="rest_reconciliation", updated_at=now,
                ))
            for row in snapshot.trades:
                trade_id = str(row["id"])
                status = _trade_status(row.get("status"))
                _upsert(conn, trades, trades.c.trade_id == trade_id, {
                    "trade_id": trade_id,
                    "condition_id": str(row["market"]),
                    "status": status, "applied": status == "CONFIRMED",
                    "updated_at": now,
                })
            conn.execute(insert(reconciliation_runs).values(
                scope_key=scope_key, snapshot_hash=snapshot_hash,
                orders_count=len(snapshot.orders), trades_count=len(snapshot.trades),
                positions_count=len(snapshot.positions), action=action,
                fetched_at=snapshot.fetched_at, created_at=now,
            ))
            state_json = {
                "action": action, "net_cost_usd": state.net_cost_usd,
                "shares_by_token": state.shares_by_token,
                "applied_trades_count": len(state.applied_trades),
            }
            _upsert(conn, checkpoints, checkpoints.c.scope_key == scope_key, {
                "scope_key": scope_key, "snapshot_hash": snapshot_hash,
                "stable_count": stable_count, "safe_resume": safe_resume,
                "state_json": state_json, "updated_at": now,
            })
        return safe_resume

    def known_order_ids(self, condition_ids: tuple[str, ...]) -> set[str]:
        with self.engine.begin() as conn:
            return set(conn.execute(select(orders.c.order_id).where(and_(
                orders.c.condition_id.in_(set(condition_ids)),
                orders.c.known.is_(True),
            ))).scalars())

    def record_inventory_decision(self, decision: Any) -> None:
        with self.engine.begin() as conn:
            conn.execute(insert(inventory_decisions).values(
                condition_id=decision.condition_id, state=decision.state,
                action=decision.action, yes_shares=decision.yes_shares,
                no_shares=decision.no_shares,
                paired_shares=decision.paired_shares,
                excess_shares=decision.excess_shares,
                net_cost_usd=decision.net_cost_usd,
                auto_execute=decision.auto_execute,
                details={"reason": decision.reason,
                         "excess_outcome": decision.excess_outcome,
                         "can_resume": decision.can_resume},
                created_at=time.time(),
            ))

    def record_ctf_proposal(self, proposal: Any) -> None:
        if proposal.auto_execute is not False:
            raise RuntimeError("fail-closed: executable CTF proposal rejected")
        values = {
            "digest": proposal.digest, "condition_id": proposal.condition_id,
            "kind": proposal.kind, "amount_raw": proposal.amount_raw,
            "calls": [asdict(call) for call in proposal.calls],
            "auto_execute": False, "status": "DRY_RUN",
            "created_at": time.time(),
        }
        with self.engine.begin() as conn:
            existing = conn.execute(select(ctf_proposals).where(
                ctf_proposals.c.digest == proposal.digest)).mappings().first()
            if existing is None:
                conn.execute(insert(ctf_proposals).values(**values))
                return
            for key in ("condition_id", "kind", "amount_raw", "calls",
                        "auto_execute", "status"):
                left = existing[key]
                right = values[key]
                if key == "amount_raw":
                    left = None if left is None else int(left)
                if left != right:
                    raise RuntimeError("fail-closed: CTF proposal digest collision")

    def record_signed_batch(self, batch: Any) -> None:
        """Persist a verified redacted fingerprint, never the raw signature."""
        if batch.verified is not True:
            raise RuntimeError("fail-closed: unverified relayer payload rejected")
        values = {
            "fingerprint": batch.fingerprint,
            "proposal_digest": batch.proposal_digest,
            "condition_id": batch.condition_id,
            "kind": batch.kind,
            "from_address": batch.from_address,
            "wallet_address": batch.wallet_address,
            "nonce": batch.nonce,
            "deadline": batch.deadline,
            "calls_digest": batch.calls_digest,
            "signature_digest": batch.signature_digest,
            "verified": True,
            "status": "OFFLINE_SIGNED",
            "created_at": time.time(),
        }
        with self.engine.begin() as conn:
            existing = conn.execute(select(relayer_payloads).where(
                relayer_payloads.c.fingerprint == batch.fingerprint
            )).mappings().first()
            if existing is None:
                conn.execute(insert(relayer_payloads).values(**values))
                return
            for key in (
                "proposal_digest", "condition_id", "kind", "from_address",
                "wallet_address", "nonce", "deadline", "calls_digest",
                "signature_digest", "verified", "status",
            ):
                if existing[key] != values[key]:
                    raise RuntimeError(
                        "fail-closed: relayer payload fingerprint collision")

    def register_relayer_submission_intent(self, batch: Any) -> None:
        """Claim a fingerprint once, before the only allowed network POST."""
        if batch.verified is not True:
            raise RuntimeError("fail-closed: unverified submission rejected")
        now = time.time()
        with self.engine.begin() as conn:
            payload = conn.execute(select(relayer_payloads.c.fingerprint).where(
                relayer_payloads.c.fingerprint == batch.fingerprint
            )).scalar_one_or_none()
            if payload is None:
                raise RuntimeError("fail-closed: signed payload is not persisted")
            existing = conn.execute(select(relayer_submissions.c.fingerprint).where(
                relayer_submissions.c.fingerprint == batch.fingerprint
            )).scalar_one_or_none()
            if existing is not None:
                raise RuntimeError(
                    "fail-closed: relayer fingerprint was already claimed")
            conn.execute(insert(relayer_submissions).values(
                fingerprint=batch.fingerprint,
                proposal_digest=batch.proposal_digest,
                nonce=batch.nonce, deadline=batch.deadline,
                status="SUBMIT_INTENT", transaction_id=None,
                transaction_hash=None, created_at=now, updated_at=now,
            ))

    def has_unresolved_relayer_submission(self, proposal_digest: str) -> bool:
        unresolved = {"SUBMIT_INTENT", "ACCEPTED", "UNKNOWN"}
        with self.engine.begin() as conn:
            return conn.execute(select(relayer_submissions.c.fingerprint).where(
                and_(
                    relayer_submissions.c.proposal_digest == proposal_digest,
                    relayer_submissions.c.status.in_(unresolved),
                )
            ).limit(1)).first() is not None

    def mark_relayer_submission(self, fingerprint: str, status: str, *,
                                transaction_id: str = "",
                                transaction_hash: str = "") -> None:
        normalized = str(status or "").upper()
        if normalized not in {
                "ACCEPTED", "CONFIRMED", "FAILED", "REJECTED", "UNKNOWN"}:
            raise ValueError("invalid relayer submission status")
        allowed = {
            "SUBMIT_INTENT": {"ACCEPTED", "REJECTED", "UNKNOWN"},
            "ACCEPTED": {"CONFIRMED", "FAILED", "UNKNOWN"},
            "UNKNOWN": {"REJECTED"},
        }
        with self.engine.begin() as conn:
            existing = conn.execute(select(relayer_submissions).where(
                relayer_submissions.c.fingerprint == fingerprint
            )).mappings().first()
            if existing is None:
                raise RuntimeError(
                    "fail-closed: relayer submission intent is missing")
            if normalized not in allowed.get(existing["status"], set()):
                raise RuntimeError(
                    "fail-closed: invalid relayer submission transition")
            conn.execute(update(relayer_submissions).where(
                relayer_submissions.c.fingerprint == fingerprint
            ).values(status=normalized,
                     transaction_id=transaction_id
                     or existing["transaction_id"],
                     transaction_hash=transaction_hash
                     or existing["transaction_hash"],
                     updated_at=time.time()))

    @staticmethod
    def _upsert_position_from_state(conn: Any, condition_id: str, token_id: str,
                                    outcome: str, state: Any, source: str,
                                    now: float) -> None:
        _upsert(conn, positions, and_(
            positions.c.condition_id == condition_id,
            positions.c.token_id == token_id,
        ), {
            "condition_id": condition_id, "token_id": token_id,
            "outcome": outcome,
            "shares": _float(state.shares_by_token.get(token_id, 0)),
            "initial_value": _float(state.cost_by_token.get(token_id, 0)),
            "source": source, "updated_at": now,
        })


def _upsert(conn: Any, table: Table, where: Any, values: dict[str, Any]) -> None:
    if conn.execute(select(table).where(where).limit(1)).first() is None:
        conn.execute(insert(table).values(**values))
    else:
        conn.execute(update(table).where(where).values(**values))


def _trade_status(value: Any) -> str:
    return str(value or "").upper().removeprefix("TRADE_STATUS_")


def _scope_key(condition_ids: tuple[str, ...]) -> str:
    return json.dumps(sorted(set(condition_ids)), separators=(",", ":"))


def _float(value: Any) -> float:
    if isinstance(value, Decimal):
        return float(value)
    try:
        return float(value or 0)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("fail-closed: invalid persisted numeric value") from exc


def _event_timestamp(payload: dict[str, Any], fallback: float) -> float:
    value = _float(payload.get("last_update") or payload.get("match_time") or fallback)
    return value / 1000 if value > 10_000_000_000 else value
