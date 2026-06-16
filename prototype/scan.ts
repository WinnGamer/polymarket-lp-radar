// prototype/scan.ts — full LP-sector sweep + opportunity scoring (read-only, no keys)
// run: npx tsx prototype/scan.ts

const GAMMA = "https://gamma-api.polymarket.com";
const CLOB = "https://clob.polymarket.com";

type Filters = {
  minLpPool: number;
  maxSpread: number;
  minPrice: number;
  maxPrice: number;
  minShares: number;
};

const FILTERS: Filters = { minLpPool: 1, maxSpread: 5, minPrice: 0.05, maxPrice: 0.95, minShares: 0 };

function dailyPool(m: any): number {
  if (!Array.isArray(m.clobRewards)) return 0;
  const today = new Date().toISOString().slice(0, 10);
  return m.clobRewards
    .filter((r: any) => (!r.startDate || r.startDate <= today) && (!r.endDate || r.endDate >= today))
    .reduce((s: number, r: any) => s + Number(r.rewardsDailyRate || 0), 0);
}

async function fetchAllRewardMarkets(): Promise<any[]> {
  const out: any[] = [];
  let offset = 0;
  const limit = 500;
  while (true) {
    const res = await fetch(`${GAMMA}/markets?closed=false&limit=${limit}&offset=${offset}`);
    if (!res.ok) throw new Error("gamma " + res.status);
    const page = await res.json();
    if (!page.length) break;
    for (const m of page) if (dailyPool(m) > 0) out.push(m);
    if (page.length < limit) break;
    offset += limit;
  }
  return out;
}

function midpoint(m: any): number | null {
  const bid = Number(m.bestBid), ask = Number(m.bestAsk);
  if (!bid || !ask) return null;
  return (bid + ask) / 2;
}

function passesFilters(m: any, f: Filters): boolean {
  if (dailyPool(m) < f.minLpPool) return false;
  if (Number(m.rewardsMaxSpread || 0) > f.maxSpread) return false;
  if (Number(m.rewardsMinSize || 0) < f.minShares) return false;
  const mid = midpoint(m);
  if (mid === null) return false;
  if (mid < f.minPrice || mid > f.maxPrice) return false;
  return true;
}

function coarseScore(m: any): number {
  const pool = dailyPool(m);
  const spread = Number(m.rewardsMaxSpread || 1);
  return pool / Math.max(spread, 0.5);
}

async function main() {
  console.log("Sweeping all LP-reward markets...");
  const markets = await fetchAllRewardMarkets();
  console.log(`Found ${markets.length} markets with an active reward pool.`);
  const filtered = markets.filter((m) => passesFilters(m, FILTERS));
  console.log(`${filtered.length} pass current filters.\n`);
  filtered.sort((a, b) => coarseScore(b) - coarseScore(a));
  console.log("TOP 20 OPPORTUNITIES (coarse, pre-competition):");
  for (const m of filtered.slice(0, 20)) {
    const mid = midpoint(m);
    console.log(
      `  $${dailyPool(m).toString().padStart(6)}/day | mid=${mid?.toFixed(3)} | maxSpread=${m.rewardsMaxSpread}c | minSize=${m.rewardsMinSize} | ${(m.question || "").slice(0, 55)}`
    );
  }
  console.log("\nNext: pull orderbook from " + CLOB + "/book per market, subtract in-zone liquidity for the true score.");
}

main().catch((e) => { console.error(e); process.exit(1); });
