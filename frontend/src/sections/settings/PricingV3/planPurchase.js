import { useEffect, useState } from "react";

// What this browser tab is buying on the card page. The address knows it only
// until the first reload; after that the page would show the old plan without a
// word. `since` is the time of the return, `savedAt` counts until then, and
// `cap` is the monthly spend limit before the purchase.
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

export function forgetPurchase() {
  try {
    sessionStorage.removeItem(STORAGE_KEY);
  } catch {
    // Nothing was kept.
  }
}

// Without a known plan any paid one counts, so nothing false is said beside it.
export function isBoughtPlan(purchase, planKey) {
  const shown = String(planKey || "").toLowerCase();
  return purchase?.plan
    ? shown === purchase.plan
    : !["", "free", "developer"].includes(shown);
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

  return isLate;
}
