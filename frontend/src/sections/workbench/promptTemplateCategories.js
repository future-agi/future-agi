const isLowerCase = (text) => text === text.toLowerCase();

/**
 * The name to show. Older categories were saved in lower case and get a capital
 * first letter; any other spelling ("RAG & QA", "SQL & Data") is intended.
 */
export const categoryDisplayName = (name) =>
  isLowerCase(name) ? name.charAt(0).toUpperCase() + name.slice(1) : name;

/**
 * One option per category, whatever the case. "Support" wins over "support";
 * the list request matches a category in any case, so both sets are shown.
 */
export const toCategoryOptions = (categories) => {
  const byKey = new Map();
  (categories || []).forEach((category) => {
    const name = typeof category === "string" ? category.trim() : "";
    if (!name) return;
    const key = name.toLowerCase();
    const known = byKey.get(key);
    if (!known || (isLowerCase(known) && !isLowerCase(name))) {
      byKey.set(key, name);
    }
  });
  return Array.from(byKey.values(), (name) => ({
    name,
    displayName: categoryDisplayName(name),
  }));
};
