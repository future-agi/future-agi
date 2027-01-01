import { TAG_LOOKUP } from "../constant";

// A tag typed into the box but never committed with Enter is still what the user
// meant, so both save paths fold it in rather than dropping it.
export const withPendingTag = (tags, pendingInput) => {
  const pending = (pendingInput || "").trim();
  return pending && !tags.includes(pending) ? [...tags, pending] : tags;
};

const tagKey = (tag) =>
  String(tag ?? "")
    .trim()
    .toLowerCase()
    .replace(/_/g, " ");

/** The EVAL_TAGS category a stored tag belongs to, in any spelling. */
export const categoryOf = (tag) => TAG_LOOKUP[tag] || TAG_LOOKUP[tagKey(tag)];

export const hasCategory = (tags, category) =>
  (tags || []).some((tag) => categoryOf(tag) === category);

/** Picks the category, or drops every tag of it when it is already there. */
export const toggleCategory = (tags, category) =>
  hasCategory(tags, category)
    ? tags.filter((tag) => categoryOf(tag) !== category)
    : [...(tags || []), category.value];

/** What a row shows: each category once, other tags as they are. */
export const tagLabels = (tags) => [
  ...new Set((tags || []).map((tag) => categoryOf(tag)?.label || tag)),
];

/** `filters` with these tags; null when no filter is left. */
export const withTagFilter = (filters, tags) => {
  const next = { ...filters };
  delete next.tags;
  if (tags.length) next.tags = tags;
  return Object.keys(next).length ? next : null;
};

/**
 * Whether an evaluator carries one of the filter's tags, as the server decides
 * it (_tag_spellings in eval_list.py): a category stands for every tag it
 * covers, any other tag only for itself.
 */
export const matchesTagFilter = (tags, wanted) =>
  wanted.some((want) => {
    const category = categoryOf(want);
    if (category && tagKey(category.value) === tagKey(want))
      return hasCategory(tags, category);
    return (tags || []).some((tag) => tagKey(tag) === tagKey(want));
  });
