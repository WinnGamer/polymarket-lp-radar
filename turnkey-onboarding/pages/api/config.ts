import type { NextApiRequest, NextApiResponse } from "next";
import { authorize, assertWalletBinding, expectedFunder, expectedOwner,
  organizationId, serviceUserId, walletKind } from "../../lib/server";

export default async function handler(req: NextApiRequest, res: NextApiResponse) {
  try {
    authorize(req);
    if (req.method !== "POST") return res.status(405).json({ error: "method" });
    await assertWalletBinding();
    return res.status(200).json({
      organizationId: organizationId(), userId: serviceUserId(),
      iframeUrl: "https://import.turnkey.com", walletKind: walletKind(),
      expectedOwner: expectedOwner(), expectedFunder: expectedFunder()
    });
  } catch {
    return res.status(403).json({ error: "unauthorized" });
  }
}
