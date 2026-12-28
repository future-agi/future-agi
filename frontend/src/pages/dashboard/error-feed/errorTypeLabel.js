/**
 * An issue's type as its tag says it: "ToolSelectionError" as "Tool
 * Selection". Only camelCase boundaries are split, so an eval's name keeps its
 * acronyms ("Write a DB migration", "KB Groundedness").
 */
export const errorTypeLabel = (type) =>
  String(type ?? "")
    .replace(/Error$/, "")
    .replace(/([a-z])([A-Z])/g, "$1 $2")
    .trim();
