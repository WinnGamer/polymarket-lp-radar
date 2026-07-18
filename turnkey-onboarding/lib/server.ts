import { readFileSync } from "node:fs";
import { timingSafeEqual } from "node:crypto";
import type { NextApiRequest } from "next";
import { Turnkey } from "@turnkey/sdk-server";

function env(name: string): string {
  const value = process.env[name]?.trim();
  if (!value) throw new Error(`missing ${name}`);
  return value;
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
    apiPublicKey: readFileSync(env("TURNKEY_API_PUBLIC_KEY_FILE"), "utf8").trim(),
    apiPrivateKey: readFileSync(env("TURNKEY_API_PRIVATE_KEY_FILE"), "utf8").trim(),
    defaultOrganizationId: organizationId()
  }).apiClient();
}
