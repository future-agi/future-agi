// Rotate a key's secret in place (TH-14033). The key keeps its ID, name,
// budget, models, providers and limits; only the secret changes. The old
// secret keeps working for the grace period the admin picks.

export const GRACE_PERIOD_OPTIONS = [
  { value: "none", label: "None", hint: "The old secret stops working now." },
  { value: "1h", label: "1 hour" },
  { value: "24h", label: "24 hours" },
  { value: "7d", label: "7 days" },
  { value: "30d", label: "30 days" },
];

export const DEFAULT_GRACE_PERIOD = "24h";

export const ROTATE_SECRET_MESSAGE =
  "The key keeps its ID, name, budget, models, providers and limits. Only the secret changes. Choose how long the old secret keeps working, so your apps can switch with no downtime.";

export const CONFIG_KEY_ROTATE_REASON =
  "This key is defined in the gateway's config.yaml. Rotate it by editing that file.";

// A key from the gateway's config.yaml is rotated by its operator, not here.
export function isConfigKey(key) {
  return key?.source === "config";
}

// Who may revoke a key may rotate its secret; only an active key is rotated.
export function canRotateSecret(key, canRevoke) {
  return Boolean(
    key?.status === "active" &&
      !isConfigKey(key) &&
      typeof canRevoke === "function" &&
      canRevoke(key),
  );
}

export function gracePeriodLabel(value) {
  return (
    GRACE_PERIOD_OPTIONS.find((option) => option.value === value)?.label ??
    value
  );
}

// Whether the secret the last rotation replaced still works.
export function previousSecretActive(key, now = Date.now()) {
  const until = key?.previousKeyExpiresAt ?? key?.previous_key_expires_at;
  if (!until) return false;
  const active = key?.previousSecretActive ?? key?.previous_secret_active;
  if (active === false) return false;
  return Date.parse(until) > now;
}
