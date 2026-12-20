import { LIMITS, SYSTEM_LABELS } from '../constants';

// Pure functions behind the Agent contexts library's Filter panel and chips: library/libraryFilters.js in miniature.
// The context list API (ContextListView) takes `tag`, exact tags, and `label`, exact label names, each repeated once
// per value (tag=a&tag=b), and a context matches any of a list's values. So the panel offers those two fields only,
// each on one row at a time, with several values and "is one of" (in) as its only operator. The search box, sorting
// and paging belong to the view.
export const FILTER_KEYS = ['tag', 'label'];

// The server takes at most MAX_TAGS values for each list.
const MAX_LIST_VALUES = LIMITS.MAX_TAGS;

// Display names by field id, shared by the panel fields and the chips.
const NAMES = { tag: 'Tag', label: 'Label' };

// The property picker's category sidebar, as on Tracing and the Skills library: Tag describes the context, Label names
// the release it points at. Keys are lowercase because each property row shows its category key as it is.
export const FILTER_CATEGORY_LABELS = { context: 'Context', release: 'Release' };
export const FILTER_CATEGORY_ICONS = { context: 'solar:folder-with-files-linear', release: 'solar:rocket-linear' };
const CATEGORY = { tag: 'context', label: 'release' };

// A tag or label list as the server takes it: each value trimmed, blanks left out, each value once (in its own case,
// as the server matches exactly) and the first MAX_LIST_VALUES only, in the order given. One value, a list or nothing
// at all can be given.
const listValues = (values) => {
  const kept = [];
  for (const value of [values ?? []].flat()) {
    const text = value == null ? '' : String(value).trim();
    if (text && !kept.includes(text)) kept.push(text);
    if (kept.length === MAX_LIST_VALUES) break;
  }
  return kept;
};

// The filters' tag and label as lists, whichever shape the caller holds them in (a list, one value, or none).
export const filterLists = (filters = {}) => ({ tag: listValues(filters.tag), label: listValues(filters.label) });

const choiceField = (id, values, more = {}) => ({ id, label: NAMES[id], type: 'enum', options: values.map((value) => ({ value, label: value })), operators: ['in'], multiple: true, rowGroup: id, category: CATEGORY[id], ...more });

/**
 * FilterButton `fields`, in panel order: Tag, then Label. `tags` are suggestions only (the loaded rows' tags and the
 * current tags); the Tag row also takes any tag typed into its value list, in its own case, as the server matches tags
 * exactly. `label` is the current label or labels, each offered beside production and staging when it is neither, so
 * a filter set elsewhere still has a row to show it in.
 */
export function filterFields({ tags = [], label = [] } = {}) {
  const labels = [...SYSTEM_LABELS];
  for (const extra of listValues(label)) if (!labels.includes(extra)) labels.push(extra);
  return [
    choiceField('tag', [...new Set(tags.filter(Boolean))].sort(), { allowCustomValue: true, caseSensitive: true }),
    choiceField('label', labels),
  ];
}

// The set filters as FilterButton `value` rows, in panel order: the panel's pick-several string rows, each holding
// every value (a categorical row would take one value and "is" only).
export const filtersToRows = (filters = {}) => {
  const lists = filterLists(filters);
  return FILTER_KEYS.filter((key) => lists[key].length).map((key) => ({ field: key, fieldType: 'string', operator: 'in', value: lists[key] }));
};

// The tag and label lists the panel's rows ask for, whether a row hands over a list or one typed value. `rows` is null
// after the panel's own clear, which clears both. A field takes one row at a time (its rowGroup); should two rows for
// one field ever arrive, the last one with a value counts.
export function rowsToFilters(rows) {
  const next = { tag: [], label: [] };
  (rows ?? []).forEach((row) => {
    const field = typeof row?.field === 'string' ? row.field : '';
    if (!FILTER_KEYS.includes(field)) return;
    const values = listValues(row.value);
    if (values.length) next[field] = values;
  });
  return next;
}

// FilterChips `extraFilters`, one per set list in row order. `key` is the filters key the view empties when the chip's
// × is pressed. FilterChips prints "in" with a single value as "=", and with several as "is one of a, b".
export const filterChips = (filters = {}) => {
  const lists = filterLists(filters);
  return FILTER_KEYS.filter((key) => lists[key].length).map((key) => ({ key, column_id: key, display_name: NAMES[key], filter_config: { filter_type: 'text', filter_op: 'in', filter_value: lists[key] } }));
};

// Tracing's Save on the chips row keeps the tag and label in this browser, never the search text, sort or page. The
// key names this screen and the view's scopeKey, which carries the organization, workspace and user, so one login's
// saved filters never reach another's library. The controller reads it when the library opens; the view writes it.
export const savedFiltersKey = (scopeKey) => (scopeKey ? `skills.contexts.filters:${scopeKey}` : null);

// Storage is optional: where the browser refuses it (a blocked origin, a full quota) every call below does nothing.
// `storage` stands in for tests. Reading window.localStorage can itself throw, so it happens inside each try.
const browserStorage = (storage) => storage ?? window.localStorage;

// Stores the filters' tag and label lists under `key`; true once stored.
export function writeSavedFilters(key, filters = {}, { storage } = {}) {
  if (!key) return false;
  try {
    browserStorage(storage).setItem(key, JSON.stringify(rowsToFilters(filtersToRows(filters))));
    return true;
  } catch {
    return false;
  }
}

// The tag and label lists stored under `key`, checked as panel rows are (rowsToFilters). Each holds a list, or one
// string in an entry saved before they took lists; only string values are read. Null when neither has a value or
// storage can't be read.
export function readSavedFilters(key, { storage } = {}) {
  if (!key) return null;
  try {
    const stored = JSON.parse(browserStorage(storage).getItem(key) ?? 'null');
    if (!stored || typeof stored !== 'object' || Array.isArray(stored)) return null;
    const rows = FILTER_KEYS.filter((field) => Object.prototype.hasOwnProperty.call(stored, field)).map((field) => ({ field, value: [stored[field]].flat().filter((value) => typeof value === 'string') }));
    const filters = rowsToFilters(rows);
    return filters.tag.length || filters.label.length ? filters : null;
  } catch {
    return null;
  }
}

export function removeSavedFilters(key, { storage } = {}) {
  if (!key) return;
  try {
    browserStorage(storage).removeItem(key);
  } catch {
    // Storage is optional; nothing was saved where it is refused.
  }
}
