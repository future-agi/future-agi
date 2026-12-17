/**
 * Readers for the Pricing V2 catalog the plans-and-addons reply carries
 * (`pricing_v2`, from ee pricing_v2.CatalogV2.public_dict) and for the V2
 * add-ons it lists.
 */

import {
  SECURITY_PACK_FEATURE_KEYS,
  SECURITY_PACK_FEATURE_LABELS,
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
export function securityPackFeatureLabels(addon, pricingV2) {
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
    .filter((key) => typeof key === "string" && key)
    .map((key) => SECURITY_PACK_FEATURE_LABELS[key] || key.replace(/_/g, " "));
}
