import { useEffect, useState } from "react";

// What this browser tab is buying on the card page. The address knows it only
// until the first reload; after that the page would show the old plan without a
// word. `since` is the time of the return, `savedAt` counts until then, `before`
// and `cap` are the plan and the monthly spend limit before the purchase, and
// `isDone` says that the server has changed the plan.
const STORAGE_KEY = "plan-purchase";
const MAX_AGE_MS = 30 * 60_000;
export const LATE_AFTER_MS = 60_000;

// One tab holds one organization at a time.
const organization = () => sessionStorage.getItem("organizationId");

export function savePurchase(purchase) {
  try {
    sessionStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        savedAt: Date.now(),
        ...purchase,
        organization: organization(),
      }),
    );
  } catch {
    // Without storage the page knows only what the address says.
  }
}

export const isPurchaseOver = ({ since, savedAt }) =>
  Date.now() - (since ?? savedAt) > MAX_AGE_MS;

export function readPurchase() {
  try {
    const purchase = JSON.parse(sessionStorage.getItem(STORAGE_KEY));
    return isPurchaseOver(purchase) || purchase.organization !== organization()
      ? null
      : purchase;
  } catch {
    return null;
  }
}

// A plan was chosen here and was paid, or can have been. When the server then finds
// the plan there, it can be from this very purchase.
const OPEN_CHARGE_KEY = "plan-charge-unknown";

export function noteOpenCharge() {
  try {
    sessionStorage.setItem(OPEN_CHARGE_KEY, String(organization()));
  } catch {
    // Without storage only this page knows it.
  }
}

/** Nothing was charged by what was noted last, and nothing was open before it. */
export function forgetOpenCharge() {
  try {
    sessionStorage.removeItem(OPEN_CHARGE_KEY);
  } catch {
    // Nothing was kept.
  }
}

/** True also when the storage cannot be read. */
export function hasOpenCharge() {
  try {
    return sessionStorage.getItem(OPEN_CHARGE_KEY) === String(organization());
  } catch {
    return true;
  }
}

export function forgetPurchase() {
  try {
    sessionStorage.removeItem(STORAGE_KEY);
  } catch {
    // Nothing was kept.
  }
}

// The payment provider was not asked just now: the plan is not known, or it is the
// last known one, which can be from before a purchase.
export const isPlanUnread = (plans) =>
  Boolean(plans?.plan_unavailable || plans?.billing_data_unread);

export const planOf = (plans) =>
  isPlanUnread(plans) ? "" : String(plans?.plan_v2 || "").toLowerCase();
const isPaid = (plan) => !["", "free", "developer"].includes(plan);

export function isBoughtPlan(purchase, plans) {
  const shown = planOf(plans);
  // Without a known plan any paid one counts, so nothing false is said beside it.
  if (!purchase?.plan) return isPaid(shown);
  if (shown !== purchase.plan) return false;
  // The plan from before with another billing period: the period tells.
  const { before, interval } = purchase;
  return (
    shown !== before ||
    !interval ||
    !plans.billing_interval ||
    plans.billing_interval === interval
  );
}

// Another paid plan than the one from before: the bought plan was there and the
// organization has gone on from it, in another window or by a colleague.
export function isPurchaseOvertaken(purchase, plans) {
  const shown = planOf(plans);
  return (
    purchase?.before !== undefined &&
    isPaid(shown) &&
    shown !== purchase.before &&
    shown !== purchase.plan
  );
}

// One clock from the return, whatever the server answers, or if it never does.
// True once the plan takes longer than usual; calls `onOver` when it is too long
// ago to wait any more.
export function usePurchaseClock(since, onOver) {
  const [isLate, setIsLate] = useState(false);

  useEffect(() => {
    if (since === undefined) return undefined;
    const at = (age, run) => setTimeout(run, since + age - Date.now());
    const late = at(LATE_AFTER_MS, () => setIsLate(true));
    const over = at(MAX_AGE_MS, onOver);
    return () => {
      clearTimeout(late);
      clearTimeout(over);
      setIsLate(false);
    };
  }, [since]); // eslint-disable-line react-hooks/exhaustive-deps

  // A page that opens late says so from its first picture on.
  return since !== undefined && (isLate || Date.now() - since >= LATE_AFTER_MS);
}
