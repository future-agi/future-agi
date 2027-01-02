import { enqueueSnackbar } from "notistack";
import { fCurrency } from "src/utils/format-number";
import { isWarmPoolAddonKey } from "./constants";
import { catalogPlansByKey } from "./pricingV2Catalog";

const sayNewLimit = (cap, before) => {
  const old = Number(before);
  const was = old > 0 && old !== cap ? ` It was ${fCurrency(old)} before.` : "";
  enqueueSnackbar(
    `Your monthly spend limit is now ${fCurrency(cap)}.${was} You can change it on the Billing page.`,
    { variant: "info", autoHideDuration: 12_000 },
  );
};

// A plan or add-on change can set a new default for the monthly spend limit.
// The server says so in its reply; without this the customer finds out only
// when usage is paused, or never. A limit they chose themselves is kept.
// True when it was said.
export function announceNewSpendLimit(result, before) {
  const limit = result?.spend_limit;
  const cap = Number(limit?.hard_cap_usd);
  if (limit?.applied_default !== true || !(cap > 0)) return false;
  sayNewLimit(cap, before);
  return true;
}

// After the card page the reply seldom names it: Stripe's notice has usually
// changed the plan before the page asks. The limits before and after tell.
// True when it was said.
export function announceChangedSpendLimit(before, after) {
  const cap = Number(after);
  if (before === undefined || !(cap > 0) || cap === Number(before)) {
    return false;
  }
  sayNewLimit(cap, before);
  return true;
}

const monthlyFee = (pricingV2, key) =>
  Number(
    pricingV2?.addons?.find?.((addon) => addon.key === key)?.monthly_usd,
  ) || 0;

/**
 * The monthly spend limit after an add-on is bought, or null when it stays. As the
 * server does it: a limit that is some plan's default, with or without the add-ons,
 * becomes the default of the plan with the add-ons; any other is the customer's own.
 * Null as well for an add-on without a price in the catalog, and where the server
 * decides by more than this reply says: without a limit yet, and under a contract.
 */
export function limitAfterAddon(data, addonKey, { hasContract = false } = {}) {
  const { pricing_v2: pricingV2, hard_cap_usd: limit } = data ?? {};
  const plans = catalogPlansByKey(pricingV2);
  const planDefault = Number(plans[data?.plan_v2]?.default_hard_cap_usd);
  if (!(Number(limit) > 0) || !(planDefault > 0)) return null;
  if (hasContract) return null;

  const highest = Number(pricingV2.spend_limits?.max_hard_cap_usd) || Infinity;
  const poolKey = pricingV2.addons?.find?.((addon) =>
    isWarmPoolAddonKey(addon.key),
  )?.key;
  const fee = monthlyFee(
    pricingV2,
    isWarmPoolAddonKey(addonKey) ? poolKey : addonKey,
  );
  if (!(fee > 0)) return null;
  const feesNow =
    (data.security_pack_enabled ? monthlyFee(pricingV2, "security_pack") : 0) +
    (Number(data.burst_packs) || 0) * monthlyFee(pricingV2, poolKey);
  const feesAfter = feesNow + fee;
  const isDefault = Object.values(plans).some((plan) => {
    const base = Number(plan.default_hard_cap_usd);
    return (
      base > 0 &&
      [0, feesNow, feesAfter].some(
        (fees) => Math.min(base + fees, highest) === Number(limit),
      )
    );
  });
  const after = Math.min(planDefault + feesAfter, highest);
  return isDefault && after !== Number(limit) ? after : null;
}
