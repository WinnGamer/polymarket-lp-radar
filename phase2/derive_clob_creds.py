"""One-time policy-visible CLOB L2 credential bootstrap via Turnkey."""
from __future__ import annotations

import argparse
import os
import tempfile
from pathlib import Path

import httpx

from .turnkey_signer import (
    TurnkeyApiClient,
    TurnkeySafeSigner,
    TurnkeySignerConfig,
    assert_safe_binding,
)


def _write_credentials(path: Path, *, api_key: str, secret: str,
                       passphrase: str, funder: str) -> None:
    if not path.is_absolute():
        raise ValueError("credential output path must be absolute")
    path.parent.mkdir(parents=True, exist_ok=True)
    content = (
        f"PHASE2_CLOB_API_KEY={api_key}\n"
        f"PHASE2_CLOB_SECRET={secret}\n"
        f"PHASE2_CLOB_PASSPHRASE={passphrase}\n"
        f"PHASE2_DEPOSIT_WALLET={funder}\n"
    )
    fd, temporary = tempfile.mkstemp(prefix=".clob-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        Path(temporary).unlink(missing_ok=True)
        raise


def bootstrap(output: Path, *, host: str = "https://clob.polymarket.com") -> str:
    config = TurnkeySignerConfig.from_env()
    config.validate()
    if config.wallet_kind != "safe":
        raise RuntimeError("fail-closed: credential bootstrap requires Safe mode")
    assert_safe_binding(config)
    with httpx.Client(timeout=15) as client:
        time_response = client.get(host.rstrip("/") + "/time")
        time_response.raise_for_status()
        timestamp = int(time_response.json())
        api = TurnkeyApiClient(config)
        try:
            signer = TurnkeySafeSigner(config, api)
            signature = signer.sign_clob_auth(timestamp=timestamp, nonce=0)
        finally:
            api.close()
        headers = {
            "POLY_ADDRESS": config.owner_eoa,
            "POLY_SIGNATURE": signature,
            "POLY_TIMESTAMP": str(timestamp),
            "POLY_NONCE": "0",
        }
        response = client.post(host.rstrip("/") + "/auth/api-key", headers=headers)
        action = "created"
        if response.status_code >= 400:
            response = client.get(
                host.rstrip("/") + "/auth/derive-api-key", headers=headers)
            action = "derived"
        response.raise_for_status()
        body = response.json()
    try:
        api_key = str(body["apiKey"])
        secret = str(body["secret"])
        passphrase = str(body["passphrase"])
    except (KeyError, TypeError) as exc:
        raise RuntimeError("CLOB returned malformed credentials") from exc
    if not api_key or not secret or not passphrase:
        raise RuntimeError("CLOB returned empty credentials")
    _write_credentials(
        output, api_key=api_key, secret=secret,
        passphrase=passphrase, funder=config.funder)
    return action


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    action = bootstrap(args.output)
    print(f"CLOB credentials {action} and saved without exposing their values")


if __name__ == "__main__":
    main()
