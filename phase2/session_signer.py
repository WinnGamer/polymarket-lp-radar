"""Hosted Deposit Wallet session signer with bounded, owner-only controls.

The session key is custodial while its on-chain authorization is active.  This
module keeps that fact explicit: keys are generated locally, encrypted at rest,
never accepted through Telegram text, and never considered trade-ready without
fresh Polygon state and a wallet-balance cap check.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from cryptography.fernet import Fernet, InvalidToken
from eth_abi import encode
from eth_account import Account
from eth_utils import is_address, keccak, to_checksum_address
from py_builder_relayer_client.models import DepositWalletCall, TransactionType

from .ctf import CtfProposal, PUSD, PUSD_DECIMALS
from .relayer_payload import build_signed_batch, parse_nonce_response
from .relayer_submit import ARM_PREFIX, confirm_submission, submit_armed_batch


ZERO_CONDITION = "0x" + "00" * 32
MIN_TTL_SEC = 15 * 60
MAX_TTL_SEC = 24 * 60 * 60
DEFAULT_TTL_SEC = 6 * 60 * 60
DEFAULT_MAX_BALANCE_USD = Decimal("30")
MIN_ACTIVE_WINDOW_SEC = 120
PUBLIC_RELAYER_GRANT_BLOCK_REASON = (
    "Polymarket public relayer blocks Deposit Wallet self-calls for "
    "authorizeSessionSigner; hosted session authorization is unavailable"
)


@dataclass(frozen=True)
class GeneratedSessionSigner:
    address: str
    encrypted_private_key: str
    key_fingerprint: str


@dataclass(frozen=True)
class SessionStatus:
    state: str
    signer_address: str
    wallet_address: str
    authorized_until: int
    balance_raw: int
    max_balance_raw: int
    trade_ready: bool
    reason: str

    @property
    def balance_usd(self) -> Decimal:
        return Decimal(self.balance_raw) / (Decimal(10) ** PUSD_DECIMALS)


class SessionKeyVault:
    """Small Fernet boundary; plaintext exists only in local process memory."""

    def __init__(self, master_key: str | bytes):
        raw = master_key.encode() if isinstance(master_key, str) else master_key
        try:
            self._fernet = Fernet(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("PHASE2_SESSION_MASTER_KEY must be a Fernet key") from exc

    @staticmethod
    def new_master_key() -> str:
        return Fernet.generate_key().decode()

    def generate(self) -> GeneratedSessionSigner:
        account = Account.create()
        private_key = "0x" + account.key.hex()
        encrypted = self._fernet.encrypt(private_key.encode()).decode()
        fingerprint = hashlib.sha256(account.key).hexdigest()
        return GeneratedSessionSigner(
            to_checksum_address(account.address), encrypted, fingerprint)

    def decrypt(self, encrypted_private_key: str, expected_address: str) -> str:
        try:
            private_key = self._fernet.decrypt(
                encrypted_private_key.encode()).decode()
        except (InvalidToken, ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError("fail-closed: session key decryption failed") from exc
        try:
            actual = to_checksum_address(Account.from_key(private_key).address)
        except Exception as exc:  # noqa: BLE001 - key parser has several errors
            raise RuntimeError("fail-closed: decrypted session key is invalid") from exc
        if actual != _address(expected_address, "expected session signer"):
            raise RuntimeError("fail-closed: session key/address mismatch")
        return private_key


class PolygonSessionSource:
    """Read authoritative signer TTL, pUSD balance, and wallet bytecode."""

    def __init__(self, rpc_url: str = "https://polygon.drpc.org",
                 http_client: Any | None = None):
        self.rpc_url = rpc_url
        self.http_client = http_client

    def authorized_until(self, wallet: str, signer: str) -> int:
        return self._call_uint(
            wallet, "sessionSignerAuthorizedUntil(address)",
            ["address"], [_address(signer, "session signer")])

    def pusd_balance(self, wallet: str) -> int:
        return self._call_uint(
            PUSD, "balanceOf(address)", ["address"],
            [_address(wallet, "deposit wallet")])

    def has_code(self, wallet: str) -> bool:
        address = _address(wallet, "deposit wallet")
        body = self._rpc("eth_getCode", [address, "latest"])
        result = body.get("result")
        if not isinstance(result, str) or not result.startswith("0x"):
            raise RuntimeError("fail-closed: malformed Polygon bytecode response")
        return result != "0x"

    def _call_uint(self, target: str, signature: str,
                   types: list[str], values: list[Any]) -> int:
        data = "0x" + (keccak(text=signature)[:4]
                       + encode(types, values)).hex()
        body = self._rpc("eth_call", [{
            "to": _address(target, "call target"), "data": data,
        }, "latest"])
        result = body.get("result")
        if not isinstance(result, str):
            raise RuntimeError("fail-closed: malformed Polygon call response")
        try:
            return int(result, 16)
        except ValueError as exc:
            raise RuntimeError("fail-closed: malformed Polygon uint result") from exc

    def _rpc(self, method: str, params: list[Any]) -> dict[str, Any]:
        client = self.http_client or httpx
        response = client.post(self.rpc_url, json={
            "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
        }, timeout=20)
        response.raise_for_status()
        body = response.json()
        if (not isinstance(body, dict) or body.get("error") is not None
                or "result" not in body):
            raise RuntimeError("fail-closed: malformed Polygon RPC response")
        return body


def usd_to_raw(value: Any) -> int:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("invalid session balance cap") from exc
    if not amount.is_finite() or amount <= 0 or amount > Decimal("1000"):
        raise ValueError("session balance cap must be in (0,1000] pUSD")
    raw = amount * (Decimal(10) ** PUSD_DECIMALS)
    if raw != raw.to_integral_value():
        raise ValueError("session balance cap exceeds pUSD precision")
    return int(raw)


def validate_ttl(ttl_sec: Any) -> int:
    try:
        value = int(ttl_sec)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid session signer TTL") from exc
    if value < MIN_TTL_SEC or value > MAX_TTL_SEC:
        raise ValueError("session signer TTL must be between 15 minutes and 24 hours")
    return value


def build_authorize_session_proposal(
        wallet: str, signer: str, valid_until: int, *,
        now: int | None = None) -> CtfProposal:
    wallet_address = _address(wallet, "deposit wallet")
    signer_address = _address(signer, "session signer")
    current = int(time.time() if now is None else now)
    if int(valid_until) <= current:
        raise ValueError("session signer expiry must be in the future")
    data = _calldata(
        "authorizeSessionSigner(address,uint256)", ["address", "uint256"],
        [signer_address, int(valid_until)])
    call = DepositWalletCall(wallet_address, "0", data)
    return _proposal("SESSION_AUTHORIZE", call, {
        "signer": signer_address.lower(), "valid_until": int(valid_until),
    })


def build_revoke_session_proposal(wallet: str, signer: str) -> CtfProposal:
    wallet_address = _address(wallet, "deposit wallet")
    signer_address = _address(signer, "session signer")
    data = _calldata(
        "revokeSessionSigner(address)", ["address"], [signer_address])
    call = DepositWalletCall(wallet_address, "0", data)
    return _proposal("SESSION_REVOKE", call, {
        "signer": signer_address.lower(),
    })


class HostedSessionManager:
    """Owner-only generation, grant/revoke, and trade-readiness gate."""

    def __init__(self, *, owner_chat_id: int, owner_address: str,
                 wallet_address: str, store: Any, vault: SessionKeyVault,
                 chain: Any, owner_signer: Any | None = None,
                 relayer: Any | None = None, clock: Any = time.time,
                 grant_submission_supported: bool = False):
        if owner_chat_id <= 0:
            raise ValueError("owner Telegram chat ID is required")
        self.owner_chat_id = owner_chat_id
        self.owner_address = _address(owner_address, "owner")
        self.wallet_address = _address(wallet_address, "deposit wallet")
        self.store = store
        self.vault = vault
        self.chain = chain
        self.owner_signer = owner_signer
        self.relayer = relayer
        self.clock = clock
        # The public Builder relayer rejects the required wallet self-call.
        # Keep this injectable only so the contract/payload boundary can be
        # tested and so an official supported submitter can be wired later.
        self.grant_submission_supported = bool(grant_submission_supported)

    def generate(self, *, ttl_sec: int = DEFAULT_TTL_SEC,
                 max_balance_usd: Any = DEFAULT_MAX_BALANCE_USD
                 ) -> dict[str, Any]:
        ttl = validate_ttl(ttl_sec)
        max_raw = usd_to_raw(max_balance_usd)
        generated = self.vault.generate()
        self.store.create_session_signer(
            owner_chat_id=self.owner_chat_id,
            signer_address=generated.address,
            wallet_address=self.wallet_address,
            encrypted_private_key=generated.encrypted_private_key,
            key_fingerprint=generated.key_fingerprint,
            ttl_sec=ttl, max_balance_raw=max_raw)
        return self.store.get_session_signer(self.owner_chat_id)

    def private_key_for_signing(self) -> str:
        row = self._row()
        return self.vault.decrypt(
            self.store.get_session_signer_ciphertext(self.owner_chat_id),
            str(row["signer_address"]))

    def status(self) -> SessionStatus:
        row = self._row()
        now = int(self.clock())
        signer = str(row["signer_address"])
        wallet = str(row["wallet_address"])
        if _address(wallet, "stored deposit wallet") != self.wallet_address:
            raise RuntimeError("fail-closed: stored Deposit Wallet mismatch")
        if not self.chain.has_code(wallet):
            return self._status(row, 0, 0, False, "deposit wallet has no code")
        authorized_until = int(self.chain.authorized_until(wallet, signer))
        balance = int(self.chain.pusd_balance(wallet))
        max_balance = int(row["max_balance_raw"])
        if authorized_until == 0 and row["state"] == "PENDING":
            return SessionStatus(
                "PENDING", signer, wallet, 0, balance,
                max_balance, False, "awaiting owner authorization")
        ready = True
        reason = "ready"
        if authorized_until <= now + MIN_ACTIVE_WINDOW_SEC:
            ready, reason = False, "session signer is not active long enough"
        elif balance > max_balance:
            ready, reason = False, "wallet balance exceeds the configured custody cap"
        else:
            self.private_key_for_signing()
        state = "ACTIVE" if ready else (
            "EXPIRED" if authorized_until <= now + MIN_ACTIVE_WINDOW_SEC
            else "ERROR")
        self.store.mark_session_signer(
            self.owner_chat_id, state,
            onchain_valid_until=authorized_until)
        return SessionStatus(
            state, signer, wallet, authorized_until, balance,
            max_balance, ready, reason)

    def authorize(self) -> SessionStatus:
        if not self.grant_submission_supported:
            raise RuntimeError(f"fail-closed: {PUBLIC_RELAYER_GRANT_BLOCK_REASON}")
        row = self._row()
        ttl = validate_ttl(row["ttl_sec"])
        now = int(self.clock())
        # Validate the encrypted key and custody boundary before creating any
        # on-chain authority. A corrupt vault must never leave an active grant.
        self.private_key_for_signing()
        if not self.chain.has_code(self.wallet_address):
            raise RuntimeError("fail-closed: Deposit Wallet is not deployed")
        balance = int(self.chain.pusd_balance(self.wallet_address))
        if balance > int(row["max_balance_raw"]):
            raise RuntimeError(
                "fail-closed: wallet balance exceeds the configured custody cap")
        valid_until = now + ttl
        proposal = build_authorize_session_proposal(
            self.wallet_address, str(row["signer_address"]), valid_until,
            now=now)
        self._submit(proposal, now)
        actual = int(self.chain.authorized_until(
            self.wallet_address, str(row["signer_address"])))
        if actual != valid_until:
            self.store.mark_session_signer(
                self.owner_chat_id, "ERROR", onchain_valid_until=actual)
            raise RuntimeError("fail-closed: session signer grant post-state mismatch")
        self.store.mark_session_signer(
            self.owner_chat_id, "ACTIVE", onchain_valid_until=actual)
        return self.status()

    def revoke(self) -> SessionStatus:
        if not self.grant_submission_supported:
            raise RuntimeError(f"fail-closed: {PUBLIC_RELAYER_GRANT_BLOCK_REASON}")
        row = self._row()
        now = int(self.clock())
        proposal = build_revoke_session_proposal(
            self.wallet_address, str(row["signer_address"]))
        self._submit(proposal, now)
        actual = int(self.chain.authorized_until(
            self.wallet_address, str(row["signer_address"])))
        if actual > now:
            self.store.mark_session_signer(
                self.owner_chat_id, "ERROR", onchain_valid_until=actual)
            raise RuntimeError("fail-closed: session signer revoke post-state mismatch")
        self.store.mark_session_signer(
            self.owner_chat_id, "REVOKED", onchain_valid_until=actual)
        balance = int(self.chain.pusd_balance(self.wallet_address))
        return SessionStatus(
            "REVOKED", str(row["signer_address"]), self.wallet_address,
            actual, balance, int(row["max_balance_raw"]), False, "revoked")

    def _submit(self, proposal: CtfProposal, now: int) -> None:
        if self.owner_signer is None or self.relayer is None:
            raise RuntimeError("fail-closed: owner relayer is not configured")
        if _address(self.owner_signer.address(), "owner signer") != self.owner_address:
            raise RuntimeError("fail-closed: owner signer mismatch")
        if self.store.has_unresolved_relayer_submission(proposal.digest):
            raise RuntimeError("fail-closed: unresolved signer relayer submission")
        nonce = parse_nonce_response(self.relayer.get_nonce(
            self.owner_signer.address(), TransactionType.WALLET.value))
        batch = build_signed_batch(
            proposal, self.owner_signer, self.wallet_address,
            nonce, now + 600, expected_owner=self.owner_address, now=now)
        self.store.record_ctf_proposal(proposal)
        self.store.record_signed_batch(batch)
        receipt = submit_armed_batch(
            batch, client=self.relayer, store=self.store,
            expected_fingerprint=batch.fingerprint,
            arm_token=f"{ARM_PREFIX}{batch.fingerprint}",
            expected_owner=self.owner_address,
            expected_wallet=self.wallet_address,
            current_nonce=nonce, now=now)
        confirm_submission(
            receipt, client=self.relayer, store=self.store, max_polls=30)

    def _row(self) -> dict[str, Any]:
        row = self.store.get_session_signer(self.owner_chat_id)
        if row is None:
            raise RuntimeError("fail-closed: generate a session signer first")
        return row

    @staticmethod
    def _status(row: dict[str, Any], authorized_until: int,
                balance: int, ready: bool, reason: str) -> SessionStatus:
        return SessionStatus(
            str(row["state"]), str(row["signer_address"]),
            str(row["wallet_address"]), authorized_until, balance,
            int(row["max_balance_raw"]), ready, reason)


def _address(value: Any, label: str) -> str:
    if not is_address(str(value or "")):
        raise ValueError(f"{label} must be a Polygon address")
    return to_checksum_address(str(value))


def _calldata(signature: str, types: list[str], values: list[Any]) -> str:
    return "0x" + (keccak(text=signature)[:4] + encode(types, values)).hex()


def _proposal(kind: str, call: DepositWalletCall,
              metadata: dict[str, Any]) -> CtfProposal:
    payload = {
        "kind": kind, "call": call.to_dict(), "metadata": metadata,
    }
    digest = hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return CtfProposal(
        kind, ZERO_CONDITION, None, None, (call,), digest, False)
