import type { ReviewCase } from "src/api/simulate-environments/evidenceReview";

export const caseTitle = (one: ReviewCase) =>
  one.scenario_name || one.name || one.source_ref || one.source_id;

// Drafts whose titles share the text before " — " look like one situation:
// each set of two or more is a merge suggestion (a heuristic, not a verdict).
export function mergeSets(drafted: ReviewCase[]): ReviewCase[][] {
  const groups = new Map<string, ReviewCase[]>();
  drafted.forEach((one) => {
    const key = caseTitle(one).split(" — ")[0].trim().toLowerCase();
    if (!key) return;
    groups.set(key, [...(groups.get(key) ?? []), one]);
  });
  return [...groups.values()].filter((set) => set.length > 1);
}
