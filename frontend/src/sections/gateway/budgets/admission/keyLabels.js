import { formatEventTime } from "../../utils/eventTime";

// A listed key reads by its name or, when available, when it was created.
// Number keys that still share a label so every copy action is distinct.
export function listedKeyNames(keys) {
  const bases = new Map();
  for (const key of keys || []) {
    if (key?.id == null) continue;
    const name = typeof key.name === "string" ? key.name.trim() : "";
    if (name && name !== String(key.id).trim()) {
      bases.set(key.id, name);
    } else {
      const when = key.created_at ? formatEventTime(key.created_at) : "";
      bases.set(
        key.id,
        when && when !== "—" ? `Unnamed key (created ${when})` : "Unnamed key",
      );
    }
  }
  const counts = new Map();
  for (const label of bases.values())
    counts.set(label, (counts.get(label) ?? 0) + 1);
  const used = new Set(counts.keys());
  const seen = new Map();
  return Object.fromEntries(
    [...bases].map(([id, label]) => {
      if (counts.get(label) === 1) return [id, label];
      let nth = seen.get(label) ?? 0;
      let numbered;
      const at = label.indexOf(" (");
      do {
        nth += 1;
        numbered =
          at < 0
            ? `${label} ${nth}`
            : `${label.slice(0, at)} ${nth}${label.slice(at)}`;
      } while (used.has(numbered));
      used.add(numbered);
      seen.set(label, nth);
      return [id, numbered];
    }),
  );
}

export const hasKeyName = (keyNames, id) =>
  Object.hasOwn(keyNames ?? {}, id) &&
  Boolean(keyNames[id]) &&
  keyNames[id] !== id;

// Saved caps come first, then binding-only references. Keep those labels
// stable in the draft even when new references are entered.
export function policyKeyLabeler(keyNames, savedIds, draftIds = []) {
  const unnamed = (id) => id && !hasKeyName(keyNames, id);
  const saved = [...new Set(savedIds.filter(unnamed))];
  const ids = [...new Set([...saved, ...draftIds.filter(unnamed)])];
  const fallback = new Map(
    ids.map((id, i) => [
      id,
      ids.length === 1 || (saved.length === 1 && i === 0)
        ? "API key"
        : `API key ${i + 1}`,
    ]),
  );
  return (id) =>
    hasKeyName(keyNames, id) ? keyNames[id] : fallback.get(id) ?? "API key";
}

export const policyKeyReferences = (view) => [
  ...view.keyCaps.map(({ id }) => id),
  ...view.bindings.map(({ key }) => key),
];

export function draftKeyLabeler(keyNames, savedIds, draft, report) {
  return policyKeyLabeler(keyNames, savedIds, [
    ...draft.key_ids.map(({ id }) => id),
    ...(draft.bindings || []).map(({ key }) => key),
    ...report.unbound.map(({ id }) => id),
    ...report.uncapped.map(({ key }) => key),
    ...report.unknownKeys,
    ...report.rolloutConflicts,
  ]);
}
