// fi-sec L1: accept the gateway's real ID shape (opaque base64url), not just UUIDs.
export function isApprovalId(value) {
  return typeof value === "string" && /^[A-Za-z0-9_-]{16,512}$/.test(value);
}
