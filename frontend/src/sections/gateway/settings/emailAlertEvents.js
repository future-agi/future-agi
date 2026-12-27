export const EVENT_OPTIONS = [
  { value: "budget.exceeded", label: "Budget exceeded" },
  { value: "budget.warning", label: "Budget warning" },
  { value: "error.occurred", label: "Error occurred" },
  { value: "error.rate_spike", label: "Error rate spike" },
  { value: "guardrail.triggered", label: "Guardrail triggered" },
  { value: "latency.spike", label: "Latency spike" },
  { value: "cost.threshold", label: "Cost threshold" },
];

// Said above the table and in the alert's form, where it can be read whole.
export const CERTIFICATE_UNVERIFIED =
  "The mail server's certificate could not be verified. Emails are still sent. Give the server a certificate that can be verified, or set SSL_CERT_FILE for the service that sends alerts, then use Send test. The certificate is required once the host, port, username, password or TLS setting changes.";

// The server has the last email and did not say so in time, so nobody knows whether it
// arrives. The same words as those of Send test (views/email_alert.py).
export const deliveryUnconfirmed = (provider) =>
  `The ${provider === "smtp" ? "mail server" : "email provider"} took the last email and has not confirmed it yet. Check the inbox.`;

// How Send test ended, for the colour of what it says.
export const testSeverity = (data) => {
  if (data?.status === false) return "error";
  return data?.result?.unconfirmed ? "warning" : "success";
};
