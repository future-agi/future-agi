// Rotate a key's secret in place (TH-14033). The key keeps its ID, name,
// budget, models, providers and limits; only the secret changes. The old
// secret keeps working for the grace period the admin picks.

export const GRACE_PERIOD_OPTIONS = [
  {
    value: "none",
    label: "None",
    hint: "The old secret stops working within about a minute.",
  },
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

// The server's refusal (agentcc/views/api_key.py), shown before it is asked.
export const OTHER_PERSON_ROTATE_REASON =
  "Only the person this key belongs to can rotate its secret. You can revoke the key and create a new one.";

// Why the signed-in user cannot rotate this key's secret here, or null. A key
// that belongs to no one (`user` is empty) is rotated by whoever may revoke it.
export function rotateSecretRefusal(key, userId) {
  if (isConfigKey(key)) return CONFIG_KEY_ROTATE_REASON;
  return key?.user && key.user !== userId ? OTHER_PERSON_ROTATE_REASON : null;
}

// Who may revoke a key may rotate its secret, unless it belongs to another
// person; only an active key is rotated.
export function canRotateSecret(key, canRevoke, userId) {
  return Boolean(
    key?.status === "active" &&
      !rotateSecretRefusal(key, userId) &&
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

// Whether the secret the last rotation replaced still works. key is a key
// normalizeApiKey has read.
export function previousSecretActive(key, now = Date.now()) {
  const until = key?.previousKeyExpiresAt;
  if (!until || key.previousSecretActive === false) return false;
  return Date.parse(until) > now;
}

// No grace period: each gateway replica stops the old secret when it gets the
// rotation, which the one that receives the push does at once and the others
// on their next key sync, within about a minute.
export const NO_GRACE_WARNING =
  "Apps that still use the old secret start getting 401 errors within about a minute, as each gateway replica picks up the rotation. If the secret leaked, revoke the key instead: that stops it everywhere.";
