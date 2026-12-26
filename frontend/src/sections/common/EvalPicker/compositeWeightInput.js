/**
 * Helpers for editing composite evaluation child weights without snapping
 * empty or in-progress decimal inputs to 0 mid-edit.
 */

export function displayCompositeWeightValue(
  drafts,
  weights,
  childId,
  fallbackWeight = 1,
) {
  if (drafts && Object.hasOwn(drafts, childId)) {
    return drafts[childId];
  }
  const stored = weights?.[childId];
  return stored != null ? stored : (fallbackWeight ?? 1);
}

export function applyCompositeWeightChange(drafts, weights, childId, rawValue) {
  const nextDrafts = { ...(drafts || {}), [childId]: rawValue };
  const trimmed = String(rawValue ?? "").trim();
  if (trimmed === "") {
    return { drafts: nextDrafts, weights: weights || {}, changed: false };
  }
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed) || parsed < 0) {
    return { drafts: nextDrafts, weights: weights || {}, changed: false };
  }
  return {
    drafts: nextDrafts,
    weights: { ...(weights || {}), [childId]: parsed },
    changed: true,
  };
}

export function commitCompositeWeightBlur(
  drafts,
  weights,
  childId,
  fallbackWeight = 1,
) {
  const nextDrafts = { ...(drafts || {}) };
  const raw = Object.hasOwn(nextDrafts, childId)
    ? String(nextDrafts[childId] ?? "").trim()
    : "";
  delete nextDrafts[childId];

  const nextWeights = { ...(weights || {}) };
  if (raw !== "") {
    const parsed = Number(raw);
    if (Number.isFinite(parsed) && parsed >= 0) {
      nextWeights[childId] = parsed;
      return { drafts: nextDrafts, weights: nextWeights };
    }
  }
  if (nextWeights[childId] == null) {
    nextWeights[childId] = fallbackWeight ?? 1;
  }
  return { drafts: nextDrafts, weights: nextWeights };
}
