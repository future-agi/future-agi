import { fCurrency } from "src/utils/format-number";

// Where the public pricing page's Enterprise "Talk to sales" button goes.
export const ENTERPRISE_SALES_URL =
  "https://futureagi.com/talk-to-human/?topic=Enterprise+pricing";

// The pricing_v2 catalog entry for a plan key. The catalog's `plans` is a
// list of entries with a `key`, or an object keyed by plan.
export function findCatalogPlan(pricingV2, key) {
  const plans = pricingV2?.plans;
  if (!key || !plans || typeof plans !== "object") return null;
  if (Array.isArray(plans)) {
    return plans.find((plan) => plan?.key === key) || null;
  }
  return plans[key] || null;
}

// A plan the catalog marks self_serve=false (Enterprise) is sold on a
// contract through sales, so it never gets a self-serve upgrade or a $0
// upgrade preview. Enterprise is always such a plan, catalog or not.
export function isSalesOnlyPlan(catalogPlan, key) {
  return catalogPlan?.self_serve === false || key === "enterprise";
}

// "From $30,000/yr", from the catalog's contract floor; null when there is none.
export function contractFloorLabel(catalogPlan) {
  const floor = Number(catalogPlan?.contract_floor_annual_usd);
  return Number.isFinite(floor) && floor > 0
    ? `From ${fCurrency(floor)}/yr`
    : null;
}
