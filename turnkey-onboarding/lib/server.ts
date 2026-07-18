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

export function client() {
  return new Turnkey({
    apiBaseUrl: "https://api.turnkey.com",
    apiPublicKey: apiKeyFile("TURNKEY_API_PUBLIC_KEY_FILE"),
    apiPrivateKey: apiKeyFile("TURNKEY_API_PRIVATE_KEY_FILE"),
    defaultOrganizationId: organizationId()
  }).apiClient();
}
