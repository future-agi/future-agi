import { useEffect, useState } from "react";
import { isBoughtPlan } from "./planPurchase";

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

/** `what` is the purchase: `plan`, `interval` and `before`, or `addon`. */
export function goToTheBank(url, what) {
  const payment = { ...what, url, savedAt: Date.now() };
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

const isDone = (payment, plans) =>
  payment.addon
    ? payment.addon === "security_pack" && plans.security_pack_enabled === true
    : isBoughtPlan(payment, plans);

/** The payment that waits for the bank, until the plans show what it was for. */
export function useBankPayment(plans) {
  const [payment, setPayment] = useState(read);
  const forget = () => {
    try {
      sessionStorage.removeItem(STORAGE_KEY);
    } catch {
      // Nothing was kept.
    }
    setPayment(null);
  };

  useEffect(() => {
    const keep = ({ detail }) => setPayment(detail);
    window.addEventListener(LEFT_FOR_THE_BANK, keep);
    return () => window.removeEventListener(LEFT_FOR_THE_BANK, keep);
  }, []);

  const isPaid = Boolean(payment && plans && isDone(payment, plans));
  useEffect(() => {
    if (isPaid) forget();
  }, [isPaid]);

  return [isPaid ? null : payment, forget];
}
