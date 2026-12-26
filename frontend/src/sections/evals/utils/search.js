export const normalizeEvalSearchText = (searchText) =>
  String(searchText ?? "")
    .trim()
    .toLowerCase()
    .replace(/\s+/g, "_");

const normalizeEvalSearchKey = (value) =>
  String(value ?? "")
    .trim()
    .toLowerCase()
    .replace(/[\s_-]+/g, "_");

export const matchesEvalSearch = (evalName, searchText) => {
  const query = normalizeEvalSearchKey(searchText);
  if (!query) return true;
  return normalizeEvalSearchKey(evalName).includes(query);
};
