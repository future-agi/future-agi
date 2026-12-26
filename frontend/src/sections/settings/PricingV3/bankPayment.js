import { useEffect, useState } from "react";
import { isBoughtPlan, planOf } from "./planPurchase";

// A payment that the bank still asks the customer about. Who comes back from its
// page without an answer must find the way there again. Kept for this browser tab,
// and for the organization that it holds.
const STORAGE_KEY = "payment-at-the-bank";
// The payment provider gives such a payment up after 23 hours.
const MAX_AGE_MS = 23 * 3_600_000;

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

  const isOver = Boolean(
    payment && plans && (isDone(payment, plans) || isEnded(payment, plans)),
  );
  useEffect(() => {
    if (isOver) forgetBankPayment();
  }, [isOver]);

  return isOver ? null : payment;
}
