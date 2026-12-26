// What stands in the entry field of a list and was not added with Enter or
// "Add". The editor keeps it, so it outlives a change of tab, and saving takes
// it along: a rule must not be stored without the entry just typed for it.

export const NOTHING_TYPED = Object.freeze({});

// The field's key in the typed entries, the section and the list it adds to.
const LISTS = [
  ["allowIP", "ip_acl", "allow"],
  ["denyIP", "ip_acl", "deny"],
  ["allowTool", "tool_policy", "allow"],
  ["denyTool", "tool_policy", "deny"],
];
const PROVIDER_LISTS = [
  ["allowedProvider", "allowed_providers"],
  ["deniedProvider", "deny_providers"],
];

const text = (value) => String(value ?? "").trim();

// `rule` with what is typed for its lists. The fields show only while the rule
// is on, so nothing is added to one that is off.
function withLists(rule, lists, typed) {
  if (!rule?.enabled) return rule;
  return lists.reduce((current, [field, list]) => {
    const entry = text(typed[field]);
    const entries = current[list] || [];
    return !entry || entries.includes(entry)
      ? current
      : { ...current, [list]: [...entries, entry] };
  }, rule);
}

/** A redaction pattern with a name and no regex, or the other way round. */
export function hasUnfinishedPattern(draft, typed) {
  return (
    Boolean(draft.privacy?.enabled) &&
    Boolean(text(typed.patternName)) !== Boolean(text(typed.patternRegex))
  );
}

/** The draft with every typed entry in its list; the draft itself if none is. */
export function withTypedEntries(draft, typed) {
  const next = { ...draft };
  for (const section of ["ip_acl", "tool_policy"]) {
    next[section] = withLists(
      draft[section],
      LISTS.filter(([, of]) => of === section).map(([field, , list]) => [
        field,
        list,
      ]),
      typed,
    );
  }
  const lock = draft.routing?.provider_lock;
  const typedLock = withLists(lock, PROVIDER_LISTS, typed);
  if (typedLock !== lock)
    next.routing = { ...draft.routing, provider_lock: typedLock };
  const name = text(typed.patternName);
  const pattern = text(typed.patternRegex);
  if (draft.privacy?.enabled && name && pattern) {
    const { redactPatterns, ...privacy } = draft.privacy;
    next.privacy = {
      ...privacy,
      redact_patterns: [
        ...(privacy.redact_patterns || redactPatterns || []),
        { name, pattern },
      ],
    };
  }
  return Object.keys(next).some((key) => next[key] !== draft[key])
    ? next
    : draft;
}
