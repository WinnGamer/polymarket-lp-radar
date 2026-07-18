import { readFileSync } from "node:fs";
import { timingSafeEqual } from "node:crypto";
import type { NextApiRequest } from "next";
import { Turnkey } from "@turnkey/sdk-server";

function env(name: string): string {
  const value = process.env[name]?.trim();
  if (!value) throw new Error(`missing ${name}`);
  return value;
}

function apiKeyFile(name: string): string {
  const value = readFileSync(env(name), "utf8").trim();
  // tkcli annotates P-256 private scalars as `<hex>:p256`; Turnkey's Node
  // stamper accepts the scalar itself. Never include either value in errors.
  const normalized = value.endsWith(":p256") ? value.slice(0, -5) : value;
  if (!/^[0-9a-fA-F]+$/.test(normalized)) throw new Error("invalid API key file");
  return normalized;
}

export function authorize(req: NextApiRequest): void {
  const expected = Buffer.from(env("OWNER_IMPORT_TOKEN"));
  const supplied = Buffer.from((req.headers.authorization || "").replace(/^Bearer /, ""));
  const host = (req.headers.host || "").split(":")[0];
  if (!(["localhost", "127.0.0.1"].includes(host)) ||
      supplied.length !== expected.length || !timingSafeEqual(supplied, expected)) {
    throw new Error("unauthorized");
  }
}

export const organizationId = () => env("TURNKEY_ORGANIZATION_ID");
export const serviceUserId = () => env("TURNKEY_SERVICE_USER_ID");
export const expectedOwner = () => env("EXPECTED_OWNER_EOA").toLowerCase();
export const walletKind = () => (process.env.EXPECTED_WALLET_KIND || "deposit").trim().toLowerCase();
export const expectedFunder = () => {
  const value = (process.env.EXPECTED_FUNDER_ADDRESS || "").trim().toLowerCase();
  if (walletKind() === "safe" && !/^0x[0-9a-f]{40}$/.test(value)) {
    throw new Error("missing expected Safe funder");
  }
  return value;
};

function decodeAddressArray(result: string): string[] {
  if (!/^0x[0-9a-fA-F]+$/.test(result)) throw new Error("malformed Safe response");
  const hex = result.slice(2);
  if (hex.length < 128) throw new Error("short Safe response");
  const offset = Number(BigInt(`0x${hex.slice(0, 64)}`));
  const lengthAt = offset * 2;
  const count = Number(BigInt(`0x${hex.slice(lengthAt, lengthAt + 64)}`));
  if (!Number.isSafeInteger(count) || count < 1 || count > 16) {
    throw new Error("unsupported Safe owner count");
  }
  const owners: string[] = [];
  for (let i = 0; i < count; i += 1) {
    const word = hex.slice(lengthAt + 64 + i * 64, lengthAt + 128 + i * 64);
    if (word.length !== 64) throw new Error("truncated Safe owner response");
    owners.push(`0x${word.slice(24)}`.toLowerCase());
  }
  return owners;
}

async function rpcCall(to: string, data: string): Promise<string> {
  const response = await fetch(
    process.env.POLYGON_RPC_URL || "https://polygon-bor-rpc.publicnode.com",
    {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "eth_call", params: [{ to, data }, "latest"] })
    }
  );
  if (!response.ok) throw new Error("Polygon RPC unavailable");
  const value = await response.json() as { result?: string; error?: { message?: string } };
  if (!value.result || value.error) throw new Error("Safe verification failed");
  return value.result;
}

export async function assertWalletBinding(): Promise<void> {
  const kind = walletKind();
  if (kind === "deposit") return;
  if (kind !== "safe") throw new Error("unsupported wallet kind");
  const funder = expectedFunder();
  const owners = decodeAddressArray(await rpcCall(funder, "0xa0e67e2b"));
  const threshold = BigInt(await rpcCall(funder, "0xe75235b8"));
  if (owners.length !== 1 || owners[0] !== expectedOwner() || threshold !== 1n) {
    throw new Error("expected signer is not the sole 1/1 Safe owner");
  }
}

export function client() {
  return new Turnkey({
    apiBaseUrl: "https://api.turnkey.com",
    apiPublicKey: apiKeyFile("TURNKEY_API_PUBLIC_KEY_FILE"),
    apiPrivateKey: apiKeyFile("TURNKEY_API_PRIVATE_KEY_FILE"),
    defaultOrganizationId: organizationId()
  }).apiClient();
}
