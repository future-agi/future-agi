export const EVENT_OPTIONS = [
  { value: "budget.exceeded", label: "Budget exceeded" },
  { value: "error.occurred", label: "Error occurred" },
  { value: "error.rate_spike", label: "Error rate spike" },
  { value: "guardrail.triggered", label: "Guardrail triggered" },
  { value: "latency.spike", label: "Latency spike" },
  { value: "cost.threshold", label: "Cost threshold" },
];

// Said above the table and in the alert's form, where it can be read whole.
export const CERTIFICATE_UNVERIFIED =
  "The mail server's certificate could not be verified. Emails are still sent. Give the server a certificate that can be verified, or set SSL_CERT_FILE for the service that sends alerts, then use Send test. The certificate is required once the host, port, username, password or TLS setting changes.";
