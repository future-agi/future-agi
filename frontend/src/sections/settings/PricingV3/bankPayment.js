import { useEffect, useState } from "react";
import { useInvoiceHistory } from "src/sections/settings/BillingV2/useInvoiceHistory";
import { isBoughtPlan, planOf } from "./planPurchase";

// A payment that the bank still asks the customer about. Who comes back from its
// page without an answer must find the way there again. Kept for this browser tab,
// and for the organization that it holds.
const STORAGE_KEY = "payment-at-the-bank";
// The payment provider gives such a payment up after 23 hours.
const MAX_AGE_MS = 23 * 3_600_000;
// The server's list of invoices can be a minute old. Before this it can be from the
// time before the payment.
const INVOICES_KNOW_IT_AFTER_MS = 90_000;
const ASK_AGAIN_MS = 30_000;
// A paid invoice can be known before the plan that it paid for.
const PLAN_FOLLOWS_WITHIN_MS = 2 * 60_000;

const organization = () => sessionStorage.getItem("organizationId");

// The browser can show a page again as it was left, with the storage of then. So the
// page that is left is told as well.
const LEFT_FOR_THE_BANK = "left-for-the-bank";

const isTooOld = ({ savedAt }) => Date.now() - savedAt > MAX_AGE_MS;

function read() {
  try {
    const kept = JSON.parse(sessionStorage.getItem(STORAGE_KEY));
    const isOver =
      !kept?.url || isTooOld(kept) || kept.organization !== organization();
    return isOver ? null : kept;
  } catch {
    return null;
  }
}

/**
 * `what` is the purchase: `plan` and `interval`, or `addon` and `packs`, the warm
 * pools until now. `before` is the plan until now.
 */
export function goToTheBank(url, what) {
  // The way to a payment that waits already does not make it younger.
  const kept = read();
  const savedAt = kept?.url === url ? kept.savedAt : Date.now();
  const payment = { ...what, url, savedAt };
  try {
    sessionStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ ...payment, organization: organization() }),
    );
  } catch {
    // Without storage only the page that is left knows it.
  }
  window.dispatchEvent(new CustomEvent(LEFT_FOR_THE_BANK, { detail: payment }));
  window.location.href = url;
}

/** The payment is over, or its notice was closed. */
export function forgetBankPayment() {
  try {
    sessionStorage.removeItem(STORAGE_KEY);
  } catch {
    // Nothing was kept.
  }
  window.dispatchEvent(new CustomEvent(LEFT_FOR_THE_BANK));
}

// Nothing at the subscription was changed by these. Leaving a plan only sets its last
// day, and a payment that waits stays open.
const ENDS_NO_PAYMENT = [
  "unchanged",
  "included",
  "cancel_scheduled",
  "already_scheduled",
];

/** After another change: the server ends the payment when it changes an item. */
export function endBankPayment(result) {
  if (!ENDS_NO_PAYMENT.includes(result?.action)) forgetBankPayment();
}

const isDone = (payment, plans) => {
  if (!payment.addon) return isBoughtPlan(payment, plans);
  return payment.addon === "security_pack"
    ? plans.security_pack_enabled === true
    : Number(plans.burst_packs) > Number(payment.packs || 0);
};

// A payment that waits is an open invoice. Another change voids it, also one that was
// refused, made in another window or by a colleague. Any open invoice can be the one,
// because its link is not always the same. While the list cannot be read, it waits on.
const isNoInvoiceOpen = ({ savedAt }, history, readAt) =>
  Array.isArray(history?.invoices) &&
  (!history.incomplete || history.missing === "payments") &&
  readAt - savedAt >= INVOICES_KNOW_IT_AFTER_MS &&
  !history.invoices.some(({ status }) => status === "open");

// Changed in another window or by a colleague. Plans from before the payment tell
// nothing: `before` is the server's word, and the page can be older.
const isEnded = ({ before, savedAt }, plans, readAt) =>
  before !== undefined &&
  readAt >= savedAt &&
  planOf(plans) !== "" &&
  planOf(plans) !== String(before || "").toLowerCase();

/**
 * `payment` waits for the bank, until it is done or another change ends it.
 * `isPlanDue` for a while after its invoice was closed: it can have been paid.
 */
export function useBankPayment(plans, plansReadAt) {
  const [payment, setPayment] = useState(read);
  const [isPlanDue, setIsPlanDue] = useState(false);

  useEffect(() => {
    const keep = ({ detail }) => setPayment(detail);
    window.addEventListener(LEFT_FOR_THE_BANK, keep);
    return () => window.removeEventListener(LEFT_FOR_THE_BANK, keep);
  }, []);

  // Asked when the page opens and while the notice stands, not only this tab.
  const { data: history, dataUpdatedAt: readAt } = useInvoiceHistory({
    enabled: Boolean(payment),
    refetchOnMount: "always",
    refetchInterval: ASK_AGAIN_MS,
  });

  const isInvoiceClosed = Boolean(
    payment && isNoInvoiceOpen(payment, history, readAt),
  );
  const isOver = Boolean(
    payment &&
      (isInvoiceClosed ||
        isTooOld(payment) ||
        (plans &&
          (isDone(payment, plans) || isEnded(payment, plans, plansReadAt)))),
  );
  useEffect(() => {
    if (!isOver) return;
    if (isInvoiceClosed) setIsPlanDue(true);
    forgetBankPayment();
  }, [isOver, isInvoiceClosed]);
  useEffect(() => {
    if (!isPlanDue) return undefined;
    const timer = setTimeout(() => setIsPlanDue(false), PLAN_FOLLOWS_WITHIN_MS);
    return () => clearTimeout(timer);
  }, [isPlanDue]);

  return { payment: isOver ? null : payment, isPlanDue };
}
