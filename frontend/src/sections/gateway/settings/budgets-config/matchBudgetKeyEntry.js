export const matchBudgetKeyEntry = (identifier, apiKeys = []) => {
  const token = String(identifier || "").trim();
  if (!token || !Array.isArray(apiKeys)) return null;
  return (
    apiKeys.find((k) => {
      if (!k) return false;
      // Only the identities the gateway budget plugin matches: the gateway
      // key id and the key name. A Django key UUID or key prefix is refused
      // at save time, so it must not show as a match here either.
      const candidates = [k.gateway_key_id, k.gatewayKeyId, k.name]
        .filter(Boolean)
        .map((c) => String(c).trim());
      return candidates.includes(token);
    }) || null
  );
};
