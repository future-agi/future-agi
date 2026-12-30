import { hasVisibleWallet } from "../useCentralBilling";
import { autoReloadUnavailable } from "./autoReloadConsent";

/** Whether the form offers the reload: to turn it on, or to turn it off. */
export function hasReloadForm(summary) {
  return (
    hasVisibleWallet(summary) &&
    (summary.billing_available === true ||
      summary.auto_reload?.enabled === true ||
      autoReloadUnavailable(summary))
  );
}
