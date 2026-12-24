// What this browser tab is buying on the card page. The address knows it only
// until the first reload; after that the old plan with its Upgrade button
// would ask for a second purchase. `since` is the time of the return, `cap`
// the monthly spend limit before the purchase.
const STORAGE_KEY = "plan-purchase";
const MAX_AGE_MS = 30 * 60_000;

// One tab holds one organization at a time.
const organization = () => sessionStorage.getItem("organizationId");

export function savePurchase(purchase) {
  try {
    sessionStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ ...purchase, organization: organization() }),
    );
  } catch {
    // Without storage the page knows only what the address says.
  }
}

export function readPurchase() {
  try {
    const purchase = JSON.parse(sessionStorage.getItem(STORAGE_KEY));
    const isOver = Date.now() - (purchase.since ?? Date.now()) > MAX_AGE_MS;
    return isOver || purchase.organization !== organization() ? null : purchase;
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
