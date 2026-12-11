import { isSecretName } from "src/pages/dashboard/harness/dotenv";

// The Values tab's pending change: values to set (new or changed), names to
// remove, and the lock a person flipped on a row, saved together as one new
// version.

const NAME = /^[A-Za-z_][A-Za-z0-9_]*$/;
export const NAME_MAX = 128;

const GOOGLE_FILE = /^GOOGLE_APPLICATION_CREDENTIALS(_JSON)?$/;

export const isCredentialFile = (name) => GOOGLE_FILE.test(name);

export const emptyDraft = () => ({ set: {}, remove: [], files: {}, locks: {} });

const filesOf = (draft) => draft.files ?? {};
const locksOf = (draft) => draft.locks ?? {};
// A cleared visible value is held as "" so its old text doesn't snap back; it
// changes nothing until a new value is typed.
const typedOf = (draft) =>
  Object.fromEntries(Object.entries(draft.set).filter(([, v]) => v !== ""));

// Whether a row's value is a secret: the lock the person set, else the stored
// value's own flag, else what its name suggests.
export const isLocked = (draft, row) =>
  locksOf(draft)[row.name] ??
  (row.stored ? row.secret !== false : isSecretName(row.name));

// Flipping the lock of a stored visible value with no new one re-sends its
// text, so the change is saved; flipping it back drops that re-send. A stored
// secret only unlocks with a new value.
export const setLock = (draft, row, locked) => {
  if (
    row.stored &&
    row.value &&
    locked === (row.secret !== false) &&
    draft.set[row.name] === row.value
  ) {
    const { [row.name]: _flipped, ...locks } = locksOf(draft);
    return { ...undoName(draft, row.name), locks };
  }
  const next = { ...draft, locks: { ...locksOf(draft), [row.name]: locked } };
  return row.stored && row.value && !(row.name in draft.set)
    ? setValue(next, row.name, row.value)
    : next;
};

export const draftEmpty = (draft) =>
  !Object.keys(typedOf(draft)).length &&
  !draft.remove.length &&
  !Object.keys(filesOf(draft)).length;

// What typing in a row does: a value sets it; clearing a shown value holds it
// empty; clearing anything else, or typing a visible value's own text back
// with its lock unchanged, undoes the row's change.
export const editValue = (draft, row, value) => {
  const shown = row.stored && row.secret === false && row.value;
  if (shown && value === row.value && !isLocked(draft, row))
    return undoName(draft, row.name);
  return value || shown
    ? setValue(draft, row.name, value)
    : undoName(draft, row.name);
};

export const setValue = (draft, name, value) => ({
  ...draft,
  set: { ...draft.set, [name]: value },
  remove: draft.remove.filter((one) => one !== name),
});

export const setFile = (draft, name, file) => ({
  ...draft,
  files: { ...filesOf(draft), [name]: file },
  remove: draft.remove.filter((one) => one !== name),
});

export const removeName = (draft, name) => {
  const { [name]: _dropped, ...set } = draft.set;
  const { [name]: _droppedFile, ...files } = filesOf(draft);
  return {
    set,
    files,
    locks: locksOf(draft),
    remove: [...new Set([...draft.remove, name])],
  };
};

export const undoName = (draft, name) => {
  const { [name]: _dropped, ...set } = draft.set;
  const { [name]: _droppedFile, ...files } = filesOf(draft);
  return {
    set,
    files,
    locks: locksOf(draft),
    remove: draft.remove.filter((one) => one !== name),
  };
};

// The draft once `saved` went through: what was typed while it was being saved
// stays, the rest is done.
export const withoutSaved = (draft, saved) => ({
  files: Object.fromEntries(
    Object.entries(filesOf(draft)).filter(
      ([name, file]) => filesOf(saved)[name] !== file,
    ),
  ),
  set: Object.fromEntries(
    Object.entries(draft.set).filter(
      ([name, value]) => saved.set[name] !== value,
    ),
  ),
  remove: draft.remove.filter((name) => !saved.remove.includes(name)),
  locks: Object.fromEntries(
    Object.entries(locksOf(draft)).filter(([name]) => !(name in saved.set)),
  ),
});

// What is wrong with a name typed for a new value, or null.
export function newNameProblem(name, rows, madeByEnvironment = []) {
  const trimmed = name.trim();
  if (!trimmed) return "Enter the variable's name";
  if (trimmed.length > NAME_MAX) return `Keep it under ${NAME_MAX} characters`;
  if (!NAME.test(trimmed))
    return "Letters, digits and underscores, not starting with a digit";
  if (madeByEnvironment.includes(trimmed))
    return "The test environment makes this value itself; yours isn't needed";
  if (rows.some((row) => row.name === trimmed))
    return "This agent already has this value; change it in its row";
  return null;
}

// The request body for the change: values to set, the ones of them sent
// unlocked, and names to remove. `rows` gives a stored value's own lock.
export const changeBody = (draft, rows = []) => {
  const byName = new Map(rows.map((row) => [row.name, row]));
  const set = typedOf(draft);
  const visible = Object.keys(set).filter(
    (name) => !isLocked(draft, byName.get(name) ?? { name }),
  );
  return {
    kind: "credentials",
    ...(Object.keys(set).length ? { secret_values: set } : {}),
    ...(visible.length ? { visible_names: visible } : {}),
    ...(Object.keys(filesOf(draft)).length
      ? { files: Object.values(filesOf(draft)).map((file) => file.secret_ref) }
      : {}),
    ...(draft.remove.length ? { remove_names: draft.remove } : {}),
  };
};

// What the change does, by name: added, changed, removed; and whether the
// names change, which makes each environment prepare again.
export function draftSummary(draft, rows) {
  const held = new Set(rows.map((row) => row.name));
  const set = [
    ...new Set([
      ...Object.keys(typedOf(draft)),
      ...Object.keys(filesOf(draft)),
    ]),
  ];
  const added = set.filter((name) => !held.has(name)).sort();
  const changed = set.filter((name) => held.has(name)).sort();
  const removed = draft.remove.filter((name) => held.has(name)).sort();
  const required = new Set(
    rows.filter((row) => row.required).map((row) => row.name),
  );
  return {
    added,
    changed,
    removed,
    namesChange: added.length > 0 || removed.length > 0,
    removedRequired: removed.filter((name) => required.has(name)),
  };
}

// What the save says: a new version, the production version's own values, or an
// earlier save's version with exactly these, still being checked.
export function savedMessage(data, productionId) {
  const label = data?.version?.version_name_display;
  if (data?.created)
    return `${label || "A new version"} saved and is being checked`;
  if (data?.version?.id === productionId)
    return "The production version already has exactly these values";
  return `${label || "A version"} already has exactly these values and is being checked`;
}

// How many followers keep their values until they are rebuilt, or null for none.
export function leftBehindMessage(count) {
  if (!count) return null;
  return count === 1
    ? "1 environment that follows production keeps its old values until it is rebuilt"
    : `${count} environments that follow production keep their old values until they are rebuilt`;
}

const list = (names) => names.join(", ");

export function summaryLines(summary) {
  return [
    summary.added.length && `Adds ${list(summary.added)}`,
    summary.changed.length && `Changes ${list(summary.changed)}`,
    summary.removed.length && `Removes ${list(summary.removed)}`,
  ].filter(Boolean);
}

// The names the version's failed check asks a new value for: the provider
// rejected them or the version has none.
export function valuesToUpdate(version) {
  if (version?.check !== "failed" || !version.checkFailure) return [];
  const rows = new Map();
  (version.checkFailure.missing ?? []).forEach((name) =>
    rows.set(name, "Missing"),
  );
  (version.checkFailure.invalid ?? []).forEach((name) =>
    rows.set(name, "Rejected by the provider"),
  );
  return [...rows]
    .map(([name, reason]) => ({
      name,
      reason,
      file: GOOGLE_FILE.test(name),
    }))
    .sort((a, b) => a.name.localeCompare(b.name));
}

const REQUIRED_FIRST = (a, b) =>
  Number(!!b.required) - Number(!!a.required) || a.name.localeCompare(b.name);

export function envValueRows({
  stored = [],
  missingRequired = [],
  toUpdate = [],
  draft,
}) {
  const rows = new Map();
  stored.forEach((row) => rows.set(row.name, { ...row, stored: true }));
  missingRequired.forEach((name) =>
    rows.set(name, { stored: false, ...rows.get(name), name, required: true }),
  );
  toUpdate.forEach(({ name, reason }) =>
    rows.set(name, { stored: false, ...rows.get(name), name, problem: reason }),
  );
  Object.keys(draft.set).forEach((name) => {
    if (!rows.has(name)) rows.set(name, { name, stored: false, added: true });
  });
  return [...rows.values()]
    .map((row) => ({ ...row, file: isCredentialFile(row.name) }))
    .sort(REQUIRED_FIRST);
}

export function rejectedOnSave(error, draft) {
  const body = error?.response?.data || error;
  if ((body?.code || body?.error) !== "credentials_rejected") return null;
  const listed = body.invalid ?? body.details?.invalid;
  const invalid = Array.isArray(listed) ? listed.map(String) : [];
  const held = Object.fromEntries(
    invalid
      .filter((name) => draft.set[name] !== undefined)
      .map((name) => [name, draft.set[name]]),
  );
  return Object.keys(held).length ? held : null;
}

export const stillRejected = (rejected, draft, name) =>
  !!rejected &&
  rejected[name] !== undefined &&
  draft.set[name] === rejected[name];

export function requiredCount(rows, draft) {
  const required = rows.filter((row) => row.required);
  const hasFile = Object.keys(filesOf(draft)).length > 0;
  const isSet = (row) => {
    if (draft.remove.includes(row.name)) return false;
    if (row.file && hasFile) return true;
    return row.stored || !!draft.set[row.name];
  };
  const missing = required.filter((row) => !isSet(row)).map((row) => row.name);
  return {
    set: required.length - missing.length,
    total: required.length,
    missing,
  };
}

export function pasteValues(draft, parsed, madeByEnvironment = []) {
  const entries = Object.entries(parsed).filter(
    ([name, value]) => value !== "" && !madeByEnvironment.includes(name),
  );
  return {
    draft: entries.reduce(
      (current, [name, value]) => setValue(current, name, value),
      draft,
    ),
    filled: entries.length,
    skipped: Object.keys(parsed).filter((name) =>
      madeByEnvironment.includes(name),
    ),
  };
}
