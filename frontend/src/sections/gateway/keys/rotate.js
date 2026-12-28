// The console uses the explicit atomic replacement command on the create API.
// There is no multi-request fallback for an older or unacknowledging server.
// A failed response does not prove that no remote side effect occurred.

// Site wording binding: KEYS-ROTATE-1.
export const ROTATE_DIALOG_MESSAGE =
  "Rotation creates a new key shown only once and requests revocation of the old key, which stops working when the gateway applies the change.";

export const ROTATE_REVOCATION_COPY = {
  // Site wording bindings: KEYS-ROTATE-7, KEYS-ROTATE-11.
  local:
    "The console marked the old key revoked, but it may still work; switch your apps to the new key.",
  // Site wording binding: KEYS-ROTATE-12.
  confirmed: "The gateway confirmed revocation of the old key.",
  // Pending revocation copy when confirmation has not yet arrived.
  pending:
    "Revocation was requested but not confirmed; use the new key and revoke the old one if needed.",
};

// The server's codes for a replacement that it refused before any change; the
// message says why. The first key can only get a new secret, the second one can
// be tried again.
export const KEY_CANNOT_BE_REPLACED = "key_cannot_be_replaced";
export const KEY_CHANGED_MEANWHILE = "key_changed_meanwhile";

// Canonical user IDs establish ownership; the contact label never does.
export function canRotate(key, actingUserId) {
  return Boolean(
    typeof actingUserId === "string" &&
      actingUserId &&
      key?.user === actingUserId &&
      key?.status === "active",
  );
}

// Names that set a key's authority or identity (agentcc/validators.py
// RESERVED_KEY_METADATA, the gateway's keystore list), org_id aside: the
// server binds that one. The create refuses them in metadata, and dropping
// one would change what the new key may do (team picks its RBAC team, model
// list and budget), so a key that holds one is not rotated here.
export const RESERVED_KEY_METADATA = new Set([
  "access_groups",
  "type",
  "key_type",
  "role",
  "allow_policy_override",
  "team",
  "id",
  "name",
  "owner",
  "mcp_personal",
]);

function reservedNames(key) {
  return Object.keys(key.metadata || {})
    .filter((name) => RESERVED_KEY_METADATA.has(name))
    .sort();
}

const joinNames = (names) =>
  names.length < 2
    ? names.join("")
    : `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;

/**
 * The create-key body for a replacement of `key`. The server takes every
 * setting that is left out from the old key, as it is then: this page may
 * have been open for a while.
 */
export const replacementPayload = (key) => ({ name: key.name });

/** One explicit create/rotate command; never fall back to separate requests. */
export async function rotateApiKey(key, { replaceAtomically }) {
  const reserved = reservedNames(key);
  if (reserved.length) {
    throw new Error(
      `its metadata sets ${joinNames(reserved)}, which the console cannot copy to a new key. Rotate it where it was created`,
    );
  }
  if (typeof replaceAtomically !== "function") {
    throw new Error("Key rotation is not permitted");
  }
  let created;
  try {
    created = await replaceAtomically(replacementPayload(key));
  } catch (error) {
    if (error?.response?.data?.code === "KEY_PROVISIONING_FAILED") {
      // Empty detail selects the already-activated KEYS-ROTATE-10 fallback.
      throw new Error("");
    }
    throw error;
  }
  if (!created?.rotation || !created?.key || created.status !== "active") {
    throw new Error("Key rotation is not permitted");
  }
  const revoked = created.rotation;
  const oldRevoked = revoked.status === "revoked";
  const revokeWarning = revoked.warning || null;
  const budgetWarning = revoked.budget_warning || null;
  return {
    secret: created.key,
    created,
    expiryCopied: revoked.expiry_copied === true,
    oldRevoked,
    gatewayRevoked:
      oldRevoked &&
      revoked.gateway_revocation_confirmed === true &&
      !revokeWarning,
    revokeWarning,
    budgetWarning,
  };
}
