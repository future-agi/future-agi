const INVALID_VERSION_LITERALS = new Set(["undefined", "null"]);

/**
 * Normalizes a `version` query param value, rejecting blank strings and
 * serialized `"undefined"` / `"null"` literals.
 */
export function parseUrlVersionId(
  rawVersion: string | null | undefined,
): string | null {
  if (typeof rawVersion !== "string") return null;
  const trimmed = rawVersion.trim();
  if (!trimmed || INVALID_VERSION_LITERALS.has(trimmed.toLowerCase())) {
    return null;
  }
  return trimmed;
}
