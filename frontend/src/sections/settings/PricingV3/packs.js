import { fCurrency } from "src/utils/format-number";
import { SECURITY_PACK_FEATURE_LABELS } from "./constants";

// The plans reply puts the packs that our team sets up next to the built-in
// add-ons. Only the packs name their `entitlement_flags`.
export function isTeamPack(addon) {
  return Array.isArray(addon?.features?.entitlement_flags);
}

export function packFeatureLabels(pack) {
  return (pack?.features?.included_features || [])
    .filter((key) => typeof key === "string" && key)
    .map((key) => SECURITY_PACK_FEATURE_LABELS[key] || key.replace(/_/g, " "))
    .map((label) => label.charAt(0).toUpperCase() + label.slice(1));
}

export function listWithAnd(words) {
  if (words.length < 2) return words.join("");
  return `${words.slice(0, -1).join(", ")} and ${words.at(-1)}`;
}

// A pack with a price at the payment provider is paid, whatever its list price says.
export function isPaidPack(status) {
  return Boolean(
    Number(status?.monthly_price_usd) > 0 ||
      status?.stripe_price_id ||
      status?.stripe_price_env,
  );
}

export function planNames(keys, plans) {
  return listWithAnd(
    keys.map(
      (key) => plans?.find((plan) => plan.key === key)?.display_name || key,
    ),
  );
}

const ASK_TO_REMOVE = "Contact support to remove this pack.";

// The pack's price for the card, or null when it is not known: some packs have
// their price only at the payment provider.
export function packPrice(pack, status) {
  const listed = Number(pack.platform_fee_monthly);
  if (listed > 0) return `${fCurrency(listed)}/mo`;
  return status && !isPaidPack(status) ? "Free" : null;
}

// What to do after the server refused. It refuses to remove a pack that has a
// line on the bill, and a second try would end the same way.
export function packErrorHint(kind, error) {
  return kind === "detach" && error?.statusCode === 409
    ? ASK_TO_REMOVE
    : "Try again, or contact support.";
}

// What ends when the pack is removed.
export function packRemovalText({ features, active, eligible }) {
  const ends =
    active && features.length > 0
      ? `This turns off ${listWithAnd(features)} at once, unless your plan or another pack includes it.`
      : "The pack ends at once.";
  return eligible
    ? ends
    : `${ends} You cannot add it again yourself on your plan.`;
}

// What the card says and offers. `status` is the pack in the reply of the packs
// route; without it nothing is offered.
export function packAvailability({ pack, plans, status, paid }) {
  if (!status) return { active: false, note: null, action: null };
  if (status.included) {
    return { active: true, note: "Included in your plan.", action: null };
  }
  if (status.attached) {
    const active = Boolean(status.enabled);
    const paused = active
      ? null
      : "You have this pack, but it does not work on your plan.";
    return paid
      ? {
          active,
          note: [paused, ASK_TO_REMOVE].filter(Boolean).join(" "),
          action: null,
        }
      : { active, note: paused, action: "detach" };
  }
  if (!status.eligible) {
    const eligible = pack?.features?.eligible_plans || [];
    return {
      active: false,
      note: `Available on ${planNames(eligible, plans)}.`,
      action: null,
    };
  }
  return paid
    ? {
        active: false,
        note: "Contact support to add this pack.",
        action: null,
      }
    : { active: false, note: null, action: "attach" };
}
