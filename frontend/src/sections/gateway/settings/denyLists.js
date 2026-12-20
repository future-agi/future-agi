import { buildConfigPatch } from "../hooks/useConfigPatch";

// The three org-config deny lists the Deny rules tab edits, by the key the
// deep links name them with (?list=...). Each is a plain list of strings the
// gateway matches exactly (tools) or as globs (models, vendors); the update
// contract (agentcc/contracts/gateway_admin.py) takes any list[str].
export const DENY_LISTS = {
  "tool_policy.deny": {
    section: "tool_policy",
    field: "deny",
    title: "Tool deny list",
    noun: "tool name",
    entryLabel: "tool name",
    empty: "No denied tools",
    adminAction: "change the tool deny list",
  },
  "managed_models.deny_models": {
    section: "managed_models",
    field: "deny_models",
    title: "Denied models",
    noun: "model",
    entryLabel: "model",
    empty: "No denied models",
    adminAction: "change the denied models",
  },
  "managed_models.deny_vendors": {
    section: "managed_models",
    field: "deny_vendors",
    title: "Denied vendors",
    noun: "vendor",
    entryLabel: "vendor",
    empty: "No denied vendors",
    adminAction: "change the denied vendors",
  },
};

export const DENY_LIST_KEYS = Object.keys(DENY_LISTS);

// A list's saved entries; a missing or malformed list is empty.
export function denyListEntries(config, listKey) {
  const { section, field } = DENY_LISTS[listKey];
  const list = config?.[section]?.[field];
  return Array.isArray(list)
    ? list.filter((entry) => typeof entry === "string")
    : [];
}

// The update-config merge patch that sets one list to `entries`, for that
// section only (arrays are replaced whole); {} when nothing changes.
export function denyListPatch(config, listKey, entries) {
  const { section, field } = DENY_LISTS[listKey];
  const before = config?.[section] || {};
  return buildConfigPatch(
    { [section]: before },
    { [section]: { ...before, [field]: entries } },
    [section],
  );
}

// An entry as typed: trimmed, not blank, no whitespace inside, not already in
// the list (`ignoreIndex` is the entry being edited). `error` is null when it
// can be saved.
export function validateDenyEntry(text, entries, listKey, ignoreIndex) {
  const { noun } = DENY_LISTS[listKey];
  const value = String(text ?? "").trim();
  let error = null;
  if (!value) error = `Enter a ${noun}.`;
  else if (/\s/.test(value)) error = `A ${noun} can't contain spaces.`;
  else if (entries.some((entry, i) => i !== ignoreIndex && entry === value)) {
    error = `${value} is already in the list.`;
  }
  return { value, error };
}
