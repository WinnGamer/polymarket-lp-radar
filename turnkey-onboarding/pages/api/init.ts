import type { NextApiRequest, NextApiResponse } from "next";
import { authorize, assertWalletBinding, client, serviceUserId } from "../../lib/server";

export default async function handler(req: NextApiRequest, res: NextApiResponse) {
  try {
    authorize(req);
    if (req.method !== "POST") return res.status(405).json({ error: "method" });
    await assertWalletBinding();
    const result = await client().initImportPrivateKey({ userId: serviceUserId() });
    if (!result.importBundle) throw new Error("missing bundle");
    return res.status(200).json({ importBundle: result.importBundle });
  } catch {
    return res.status(500).json({ error: "secure channel initialization failed" });
  }
}
