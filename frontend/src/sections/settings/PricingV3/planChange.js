// Shared by the plan and add-on changes on the Plans page.

// The old flat-fee add-ons. They sit on top of Pay-as-you-go, and the server
// never swaps one for a new plan: it is removed first.
export const LEGACY_ADDON_KEYS = Object.freeze([
  "boost",
  "scale",
  "enterprise",
]);

// The server's own reason for a refusal. src/utils/axios rejects with the reply
// body itself, so the reason sits at the top level of the error.
export function errorReason(err, fallback) {
  const reason = [err?.result, err?.response?.data?.result, err?.message].find(
    (value) => typeof value === "string" && value.trim(),
  );
  return reason || fallback;
}

// A billing date as its UTC day. The plans reply sends ISO text, a plan change
// Unix seconds. Empty when there is no date to show.
export function billingDay(value) {
  if (value == null || value === "") return "";
  const date = new Date(typeof value === "number" ? value * 1000 : value);
  return Number.isNaN(date.getTime()) ? "" : date.toISOString().slice(0, 10);
}

// What the customer is told after asking to leave a plan. A new plan is paid
// until a date and ends then; an old Pay-as-you-go plan ends at once.
export function downgradeNotice(result) {
  const scheduled =
    result?.action === "cancel_scheduled" ||
    result?.action === "already_scheduled";
  if (result?.action === "unchanged") {
    return {
      message: "No active paid plan was found, so nothing was changed.",
      variant: "info",
    };
  }
  if (!scheduled) {
    return { message: "Downgraded to Developer plan", variant: "success" };
  }
  const until = billingDay(result?.cancel_at) || "the end of the paid period";
  return {
    message: `Your plan stays active until ${until} and does not renew. You then move to Developer.`,
    variant: "info",
  };
}

/** What changes with the plan, without the add-ons that the window names above it. */
export const otherChanges = (preview) => {
  const list = (value) => (Array.isArray(value) ? value : []);
  const named = list(preview?.removed_addons).map(
    (addon) => `${addon.display_name} add-on removed`,
  );
  return list(preview?.lost_features).filter(
    (item) => !named.some((start) => String(item).startsWith(start)),
  );
};
