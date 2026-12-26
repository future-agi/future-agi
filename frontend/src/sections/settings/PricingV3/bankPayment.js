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

const organization = () => sessionStorage.getItem("organizationId");

// The browser can show a page again as it was left, with the storage of then. So the
// page that is left is told as well.
const LEFT_FOR_THE_BANK = "left-for-the-bank";

function read() {
  try {
    const kept = JSON.parse(sessionStorage.getItem(STORAGE_KEY));
    const isOver =
      !kept?.url ||
      Date.now() - kept.savedAt > MAX_AGE_MS ||
      kept.organization !== organization();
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

/** After another change of the plan or an add-on: the server has ended the payment. */
export function forgetBankPayment() {
  try {
    sessionStorage.removeItem(STORAGE_KEY);
  } catch {
    // Nothing was kept.
  }
  window.dispatchEvent(new CustomEvent(LEFT_FOR_THE_BANK));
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

// Changed in another window or by a colleague.
const isEnded = ({ before }, plans) =>
  before !== undefined &&
  planOf(plans) !== "" &&
  planOf(plans) !== String(before || "").toLowerCase();

/** The payment that waits for the bank, until it is done or another change ends it. */
export function useBankPayment(plans) {
  const [payment, setPayment] = useState(read);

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

  const isOver = Boolean(
    payment &&
      ((plans && (isDone(payment, plans) || isEnded(payment, plans))) ||
        isNoInvoiceOpen(payment, history, readAt)),
  );
  useEffect(() => {
    if (isOver) forgetBankPayment();
  }, [isOver]);

  return isOver ? null : payment;
}
