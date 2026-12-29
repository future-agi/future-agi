// Whose words a failed request's error message is, as the drawer names it
// above the message: the log's error_source, which the gateway records beside
// error_code. A log without one (stored before it was recorded) gets no
// label, as before. A log with an error_category reads as who stopped it
// instead ("Budget exceeded", "Rate limited by your gateway",
// "Provider error"), so a gateway 429 reads differently from a provider's;
// one without a category keeps the error-source label.

import { providerLabel } from "../utils/providerLabel";
import { refusalLabelOf } from "./enforcement";

/** The label above a failed request's error message, or "" for none. */
export function errorSourceLabel(log) {
  const category = refusalLabelOf(log);
  if (category) return category;
  const source = log?.error_source;
  if (source === "provider") {
    const billingMode = log.billing?.mode || log.metadata?.billing_mode;
    const name = providerLabel(log.provider, billingMode);
    return name ? `Error from ${name}` : "Error from the provider";
  }
  if (source === "gateway") {
    return Number(log.status_code) >= 500
      ? "Gateway error"
      : "Refused by the gateway";
  }
  if (source === "client") return "Cancelled by the client";
  return "";
}
