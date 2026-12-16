// One reading of "does this org have the Security Pack?" for Plans and
// Billing, so the two pages never disagree.
//
// The plans-and-addons reply is the source: it is what the Plans page's
// add/remove call refreshes. Returns true or false only when that reply says
// so, and null when it doesn't (not loaded, failed, or field absent), so a
// caller can fall back to another source without reading "unknown" as "off".
export function securityPackFromPlans(plansData) {
  if (!plansData || typeof plansData !== "object") return null;
  if (plansData.current_plan === "business_security") return true;
  if (typeof plansData.security_pack_enabled === "boolean") {
    return plansData.security_pack_enabled;
  }
  return null;
}

// The answer both pages show, in order:
// 1. a plan key that bundles the pack ("business_security") means on;
// 2. otherwise the plans reply decides whenever it says anything, so an
//    explicit "off" there beats a stale billing-settings flag;
// 3. only when the plans reply is silent do the raw billing settings
//    (`addons.security_pack`) answer.
// Never true unless one source positively says so.
export function resolveSecurityPack({ plan, plansData, billingSettings } = {}) {
  if (plan === "business_security") return true;
  const fromPlans = securityPackFromPlans(plansData);
  if (fromPlans !== null) return fromPlans;
  return billingSettings?.addons?.security_pack === true;
}
