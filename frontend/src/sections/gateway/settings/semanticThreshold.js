export const MIN_SEMANTIC_THRESHOLD = 0.5;
export const MAX_SEMANTIC_THRESHOLD = 1.0;
export const DEFAULT_SEMANTIC_THRESHOLD = 0.95;
export const SEMANTIC_THRESHOLD_ERROR =
  "Enter a threshold between 0.50 and 1.00";

export function isValidSemanticThreshold(value) {
  if (value === "" || value === null || value === undefined) return false;
  if (typeof value === "boolean") return false;
  const parsed = Number(value);
  return (
    Number.isFinite(parsed) &&
    parsed >= MIN_SEMANTIC_THRESHOLD &&
    parsed <= MAX_SEMANTIC_THRESHOLD
  );
}

export function cacheSemanticThresholdInvalid(cache, thresholdEntry) {
  if (!cache?.enabled || cache?.semantic?.enabled !== true) return false;
  if (thresholdEntry != null) {
    return (
      Boolean(thresholdEntry.badInput) ||
      !isValidSemanticThreshold(thresholdEntry.value)
    );
  }
  const stored = cache.semantic.threshold;
  return stored != null && !isValidSemanticThreshold(stored);
}
