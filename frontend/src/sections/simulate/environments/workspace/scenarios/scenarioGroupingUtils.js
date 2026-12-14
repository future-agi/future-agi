const GROUPING_ICONS = {
  goal: "solar:target-linear",
  use_case: "solar:target-linear",
  sub_goal: "solar:map-linear",
  persona: "solar:user-rounded-linear",
  source: "solar:layers-minimalistic-linear",
  added_by: "solar:user-check-linear",
  suite: "solar:folder-linear",
  tag: "solar:tag-linear",
  batch: "solar:box-linear",
  accent: "solar:soundwave-linear",
  age: "solar:user-rounded-linear",
  attack: "solar:shield-warning-linear",
  task: "solar:checklist-minimalistic-linear",
  "": "solar:list-linear",
};

const GROUPING_PRIORITY = [
  "goal",
  "use_case",
  "persona",
  "sub_goal",
  "source",
  "added_by",
  "suite",
  "tag",
  "batch",
];

export const groupingIcon = (value) =>
  GROUPING_ICONS[value] ?? "solar:list-linear";

export const groupingLabel = (grouping) => {
  if (!grouping) return "Goal";
  if (grouping.value === "goal" || grouping.value === "use_case") {
    return "Goal";
  }
  return grouping.label;
};

export function orderGroupings(groupings) {
  return [...groupings].sort((first, second) => {
    const firstRank = GROUPING_PRIORITY.indexOf(first.value);
    const secondRank = GROUPING_PRIORITY.indexOf(second.value);
    const firstKey =
      firstRank === -1 ? (first.value === "" ? 999 : 500) : firstRank;
    const secondKey =
      secondRank === -1 ? (second.value === "" ? 999 : 500) : secondRank;
    return firstKey - secondKey;
  });
}
