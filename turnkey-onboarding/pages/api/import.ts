import type { NextApiRequest, NextApiResponse } from "next";
import { authorize, assertWalletBinding, client, expectedOwner, serviceUserId } from "../../lib/server";

export default async function handler(req: NextApiRequest, res: NextApiResponse) {
  try {
    authorize(req);
    if (req.method !== "POST") return res.status(405).json({ error: "method" });
    await assertWalletBinding();
    const encryptedBundle = String(req.body?.encryptedBundle || "");
    if (encryptedBundle.length < 32 || encryptedBundle.length > 100_000) {
      return res.status(400).json({ error: "invalid encrypted bundle" });
    }
    const result = await client().importPrivateKey({
      userId: serviceUserId(),
      privateKeyName: "polymarket-owner-eoa",
      encryptedBundle,
      curve: "CURVE_SECP256K1",
      addressFormats: ["ADDRESS_FORMAT_ETHEREUM"]
    });
    const address = result.addresses?.find(
      (item) => item.format === "ADDRESS_FORMAT_ETHEREUM")?.address;
    if (!address || address.toLowerCase() !== expectedOwner()) {
      await client().deletePrivateKeys({
        privateKeyIds: [result.privateKeyId], deleteWithoutExport: true
      });
      return res.status(409).json({ error: "imported address does not match owner EOA" });
    }
    return res.status(200).json({
      ok: true, privateKeyId: result.privateKeyId, address
    });
  } catch {
    return res.status(500).json({ error: "private key import failed" });
  }
}
