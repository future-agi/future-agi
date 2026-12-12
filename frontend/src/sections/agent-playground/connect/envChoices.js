const namesOf = (group) => {
  const raw = Array.isArray(group) ? group : group?.names;
  return [
    ...new Set(
      (Array.isArray(raw) ? raw : [])
        .map((name) => String(name ?? "").trim())
        .filter(Boolean),
    ),
  ];
};

export const choiceKey = (group) => [...namesOf(group)].sort().join("\n");

export const choiceLabel = (group) => namesOf(group).join(" or ");

export const normaliseChoices = (raw) => {
  const seen = new Set();
  const groups = [];
  (Array.isArray(raw) ? raw : []).forEach((item) => {
    const names = namesOf(item);
    if (!names.length) return;
    const key = choiceKey(names);
    if (seen.has(key)) return;
    seen.add(key);
    const label = Array.isArray(item) ? "" : String(item?.label ?? "").trim();
    groups.push({ names, label: label || choiceLabel(names) });
  });
  return groups;
};

export const mergeChoices = (...lists) =>
  normaliseChoices(lists.flatMap((list) => (Array.isArray(list) ? list : [])));

export const choicesPayload = (raw) =>
  normaliseChoices(raw).map((group) => group.names);

export const choiceNames = (raw) => [
  ...new Set(normaliseChoices(raw).flatMap((group) => group.names)),
];

const hasValue = (values, name) => Boolean(String(values?.[name] ?? "").trim());

export const choiceSatisfied = (group, values) =>
  namesOf(group).some((name) => hasValue(values, name));

export const choiceOf = (groups, name) =>
  (groups || []).find((group) => namesOf(group).includes(name)) || null;

export const missingChoiceText = (group) => `One of ${choiceLabel(group)}`;

export const choiceNeededText = (group) =>
  `One of ${group?.label || choiceLabel(group)} is needed.`;
