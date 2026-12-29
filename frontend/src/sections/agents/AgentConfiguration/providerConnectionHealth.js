import { format, isValid } from "date-fns";

const REASONS = {
  missing_api_key: "API key missing",
  provider_mismatch: "the saved API key is for a different provider",
  auth_failed: "the provider rejected the API key",
  configuration_error: "the connection is not set up correctly",
};

export const describeConfigurationHealth = (health, now = new Date()) => {
  if (!health) return null;
  const reason =
    REASONS[health.last_error_code ?? health.reason_code] ??
    "the last import failed";
  const nextTry = health.next_retry_at ? new Date(health.next_retry_at) : null;
  let when = "";
  if (nextTry && isValid(nextTry)) {
    when =
      nextTry > now
        ? ` Next try at ${format(nextTry, "PPp")}.`
        : " Trying again on the next import run.";
  }
  return `Can't import calls: ${reason}.${when}`;
};
