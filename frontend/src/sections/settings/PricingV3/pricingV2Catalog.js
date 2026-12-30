/**
 * Readers for the Pricing V2 catalog the plans-and-addons reply carries
 * (`pricing_v2`, from ee pricing_v2.CatalogV2.public_dict) and for the V2
 * add-ons it lists.
 */

import {
  SECURITY_PACK_FEATURE_KEYS,
  SECURITY_PACK_FEATURE_LABELS,
  SECURITY_PACK_NOT_BUILT,
} from "./constants";

// pricing_v2.plans keyed by plan key. ee sends a list; a keyed object is
// accepted too.
export function catalogPlansByKey(pricingV2) {
  const raw = pricingV2?.plans;
  const byKey = {};
  if (Array.isArray(raw)) {
    raw.forEach((plan) => {
      if (plan && typeof plan.key === "string") byKey[plan.key] = plan;
    });
  } else if (raw && typeof raw === "object") {
    Object.entries(raw).forEach(([key, plan]) => {
      if (plan && typeof plan === "object") byKey[key] = { key, ...plan };
    });
  }
  return byKey;
}

// What paying yearly saves on each self-serve plan, from the catalog's own
// monthly and annual prices (Team $29/mo vs $312/yr, Business $150/mo vs
// $1,620/yr). Plans without both prices are left out; nothing is assumed.
export function annualPlanSavings(pricingV2) {
  return Object.values(catalogPlansByKey(pricingV2))
    .filter((plan) => plan.self_serve !== false)
    .map((plan) => {
      const monthlyUsd = Number(plan.monthly_usd);
      const annualUsd = Number(plan.annual_usd);
      if (!(monthlyUsd > 0) || !(annualUsd > 0)) return null;
      if (annualUsd >= monthlyUsd * 12) return null;
      return {
        key: plan.key,
        name: plan.display_name || plan.key,
        rank: Number(plan.rank) || 0,
        monthlyUsd,
        annualUsd,
        percent: (1 - annualUsd / (monthlyUsd * 12)) * 100,
      };
    })
    .filter(Boolean)
    .sort((a, b) => a.rank - b.rank);
}

// "Save ~10%" when every plan rounds to the same saving, else the range.
export function annualSavingsLabel(savings) {
  if (!Array.isArray(savings) || savings.length === 0) return null;
  const percents = savings.map((s) => Math.round(s.percent));
  const low = Math.min(...percents);
  const high = Math.max(...percents);
  return low === high ? `Save ~${low}%` : `Save ${low}\u2013${high}%`;
}

// Labels for what the Security Pack turns on, from the add-on's own
// included_features (plans reply, then the pricing_v2 catalog), falling back
// to the billing.yaml list. Enterprise-only features are never listed.
// ``only`` picks some of them by their key.
export function securityPackFeatureLabels(addon, pricingV2, only = () => true) {
  const fromAddon = addon?.features?.included_features;
  const catalogAddon = Array.isArray(pricingV2?.addons)
    ? pricingV2.addons.find((a) => a?.key === "security_pack")
    : null;
  const fromCatalog = catalogAddon?.features;
  const keys =
    Array.isArray(fromAddon) && fromAddon.length
      ? fromAddon
      : Array.isArray(fromCatalog) && fromCatalog.length
        ? fromCatalog
        : SECURITY_PACK_FEATURE_KEYS;
  return keys
    .filter(
      (key) =>
        typeof key === "string" &&
        key &&
        !SECURITY_PACK_NOT_BUILT.includes(key) &&
        only(key),
    )
    .map((key) => SECURITY_PACK_FEATURE_LABELS[key] || key.replace(/_/g, " "));
}

export function joinWithAnd(items) {
  if (items.length <= 1) return items.join("");
  if (items.length === 2) return `${items[0]} and ${items[1]}`;
  return `${items.slice(0, -1).join(", ")} and ${items[items.length - 1]}`;
}

/** `staying` is the server's: had before the pack, or from another one. */
export function securityPackKeeps(addon, pricingV2, staying) {
  const kept = securityPackFeatureLabels(addon, pricingV2, (key) =>
    staying.includes(key),
  );
  return kept.length ? `Your organization keeps ${joinWithAnd(kept)}.` : "";
}

const DEFAULT_CREDIT_SCOPE_LABEL =
  "Observe, Evals, Sandboxes, Deployments, Memory, AI Gateway, and RL Environments";

// A month of a yearly price, to the cent as the server sends it
// (annual_monthly_equivalent_usd). The year is charged at its own price, so
// it is always named next to this one.
const monthOfYearUsd = (annualUsd) => Math.round((annualUsd / 12) * 100) / 100;

// Single quote source for a plan on either billing interval so cards, summaries,
// comparison headers, and spend-cap basis labels always stay in sync.
export function resolvePlanIntervalQuote(
  plan,
  interval = "monthly",
  { fallbackMonthlyUsd = 0 } = {},
) {
  const requestedAnnual = interval === "annual" || interval === true;
  const rawMonthly =
    plan?.monthly_usd ?? plan?.monthlyMinUsd ?? fallbackMonthlyUsd;
  const monthlyMinUsd =
    Number.isFinite(Number(rawMonthly)) && Number(rawMonthly) > 0
      ? Number(rawMonthly)
      : 0;
  const rawAnnual = plan?.annual_usd ?? plan?.annualTotalUsd;
  const annualTotalUsd =
    Number.isFinite(Number(rawAnnual)) && Number(rawAnnual) > 0
      ? Number(rawAnnual)
      : 0;
  const rawAnnualEquiv =
    plan?.annual_monthly_equivalent_usd ?? plan?.annualMonthlyEquivUsd;
  const annualMonthlyEquivUsd =
    Number.isFinite(Number(rawAnnualEquiv)) && Number(rawAnnualEquiv) > 0
      ? Number(rawAnnualEquiv)
      : annualTotalUsd > 0
        ? monthOfYearUsd(annualTotalUsd)
        : 0;
  const isAnnual = requestedAnnual && annualTotalUsd > 0;
  const effectiveMonthlyMinUsd = isAnnual
    ? annualMonthlyEquivUsd
    : monthlyMinUsd;

  const rawHardCap = plan?.default_hard_cap_usd ?? plan?.defaultHardCapUsd;
  const defaultHardCapUsd =
    Number.isFinite(Number(rawHardCap)) && Number(rawHardCap) > 0
      ? Number(rawHardCap)
      : 0;
  const capMultiplier =
    defaultHardCapUsd > 0 && monthlyMinUsd > 0
      ? Math.round((defaultHardCapUsd / monthlyMinUsd) * 10) / 10
      : null;

  return {
    interval: isAnnual ? "annual" : "monthly",
    isAnnual,
    monthlyMinUsd,
    annualTotalUsd,
    annualMonthlyEquivUsd,
    effectiveMonthlyMinUsd,
    defaultHardCapUsd,
    capMultiplier,
  };
}

// Canonical one-time onboarding credit terms read from pricing_v2.one_time_credits
// with billing-catalog defaults ($10 sign-up + $10 card verification, all platform
// usage, non-recurring, no expiration date unless the catalog specifies expiry days).
export function resolveOneTimeCreditTerms(pricingV2) {
  const otc =
    pricingV2?.one_time_credits &&
    typeof pricingV2.one_time_credits === "object"
      ? pricingV2.one_time_credits
      : {};
  const signupUsd =
    Number.isFinite(Number(otc.signup_usd)) && Number(otc.signup_usd) >= 0
      ? Number(otc.signup_usd)
      : 10;
  const cardVerifiedUsd =
    Number.isFinite(Number(otc.card_verified_usd)) &&
    Number(otc.card_verified_usd) >= 0
      ? Number(otc.card_verified_usd)
      : 10;
  const recurring = otc.recurring === true;
  const appliesTo =
    typeof otc.applies_to === "string" && otc.applies_to.trim()
      ? otc.applies_to.trim()
      : "all_platform_usage";
  const rawExpiryDays =
    otc.expires_in_days ?? otc.expiry_days ?? otc.valid_days ?? null;
  const expiryDays =
    rawExpiryDays != null &&
    Number.isFinite(Number(rawExpiryDays)) &&
    Number(rawExpiryDays) > 0
      ? Math.round(Number(rawExpiryDays))
      : null;

  const productScopeLabel =
    appliesTo === "all_platform_usage"
      ? DEFAULT_CREDIT_SCOPE_LABEL
      : appliesTo.replace(/_/g, " ");
  const expiryLabel =
    expiryDays != null
      ? `One-time credits expire ${expiryDays} days after grant${recurring ? "." : " with no monthly reset."}`
      : `One-time credits with no expiration date${recurring ? "." : " and no monthly reset."}`;

  return {
    signupUsd,
    cardVerifiedUsd,
    recurring,
    appliesTo,
    expiryDays,
    productScopeLabel,
    expiryLabel,
  };
}
