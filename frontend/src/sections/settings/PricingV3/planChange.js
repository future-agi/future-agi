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

const ISO_DAY = /^\d{4}-\d{2}-\d{2}(?:$|[T ])/;
const HAS_ZONE = /(?:Z|[+-]\d{2}:?\d{2})$/i;

function billingDate(value) {
  if (typeof value === "number") {
    return new Date(value > 0 ? value * 1000 : NaN);
  }
  if (typeof value !== "string" || !ISO_DAY.test(value)) return new Date(NaN);
  // A time without a zone is UTC on the server, but local time to the browser.
  const isLocal = value.length > 10 && !HAS_ZONE.test(value);
  return new Date(isLocal ? `${value}Z` : value);
}

// A billing date as its UTC day, "Jan 1, 2027". The plans reply sends ISO text, a
// plan change Unix seconds. Empty when there is no date to show.
export function billingDay(value) {
  const date = billingDate(value);
  return Number.isNaN(date.getTime())
    ? ""
    : date.toLocaleDateString("en-US", {
        timeZone: "UTC",
        dateStyle: "medium",
      });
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

const SANDBOX_LINE = "Concurrent sandboxes:";

// "Concurrent sandboxes: <now> -> <then>". The server names the burst number of a
// plan as its limit. What a plan is sold with is the lower number, so that one goes
// first, as in the plan comparison. A line that names the burst itself stays.
function withSoldLimits(line, preview, catalogPlans) {
  const text = String(line);
  if (!text.startsWith(SANDBOX_LINE) || /\bburst\b/i.test(text)) return line;
  const planKeys = [preview.current_plan, preview.target_plan];
  const soldLimit = (named, shown) => {
    const number = Number(shown.replace(/,/g, ""));
    if (Number(named?.sandbox_concurrency) === number) return shown;
    // The end of an old plan can lead to the limits of a plan that is not named.
    const plan = [named, ...Object.values(catalogPlans ?? {})].find(
      (one) => Number(one?.sandbox_elastic_concurrency) === number,
    );
    const limit = Number(plan?.sandbox_concurrency);
    if (!(limit > 0 && limit < number)) return shown;
    return `${limit.toLocaleString("en-US")} (burst ${number.toLocaleString("en-US")})`;
  };
  return text
    .split("->")
    .map((side, index) =>
      side.replace(/\d[\d,]*/g, (shown) =>
        soldLimit(catalogPlans?.[planKeys[index]], shown),
      ),
    )
    .join("->");
}

/** A plan preview as the windows show it: its dates, and the sandbox limits by
 * `catalogPlans`, the plans of the price catalog. */
export function shownPreview(preview, catalogPlans) {
  if (!preview) return preview;
  const withDays = (part, names) => ({
    ...part,
    ...Object.fromEntries(
      names
        .filter((name) => billingDay(part[name]))
        .map((name) => [name, billingDay(part[name])]),
    ),
  });
  return {
    ...withDays(preview, [
      "effective_date",
      "next_renewal_date",
      "service_period_start",
      "service_period_end",
    ]),
    ...(Array.isArray(preview.removed_addons) && {
      removed_addons: preview.removed_addons.map((addon) =>
        withDays(addon, ["effective_date"]),
      ),
    }),
    ...(Array.isArray(preview.lost_features) && {
      lost_features: preview.lost_features.map((line) =>
        withSoldLimits(line, preview, catalogPlans),
      ),
    }),
  };
}
