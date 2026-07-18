import type { NextApiRequest, NextApiResponse } from "next";
import { authorize, organizationId, serviceUserId } from "../../lib/server";

export default function handler(req: NextApiRequest, res: NextApiResponse) {
  try {
    authorize(req);
    if (req.method !== "POST") return res.status(405).json({ error: "method" });
    return res.status(200).json({
      organizationId: organizationId(), userId: serviceUserId(),
      iframeUrl: "https://import.turnkey.com"
    });
  } catch {
    return res.status(403).json({ error: "unauthorized" });
  }
}
