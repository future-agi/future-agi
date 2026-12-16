import { SYSTEM_LABELS } from '../constants';

// Pure functions behind the Agent contexts library's Filter panel and chips: library/libraryFilters.js in miniature.
// The context list API (ContextListView) takes `tag`, one exact tag, and `label`, one exact label name, so the panel
// offers those two fields only, each on one row at a time, with one value and "is" as its only operator. The search
// box, sorting and paging belong to the view.
export const FILTER_KEYS = ['tag', 'label'];

// Display names by field id, shared by the panel fields and the chips.
const NAMES = { tag: 'Tag', label: 'Label' };

// The property picker's category sidebar, as on Tracing and the Skills library: Tag describes the context, Label names
// the release it points at. Keys are lowercase because each property row shows its category key as it is.
export const FILTER_CATEGORY_LABELS = { context: 'Context', release: 'Release' };
export const FILTER_CATEGORY_ICONS = { context: 'solar:folder-with-files-linear', release: 'solar:rocket-linear' };
const CATEGORY = { tag: 'context', label: 'release' };

const choiceField = (id, values, more = {}) => ({ id, label: NAMES[id], type: 'enum', options: values.map((value) => ({ value, label: value })), operators: ['equals'], multiple: false, rowGroup: id, category: CATEGORY[id], ...more });

/**
 * FilterButton `fields`, in panel order: Tag, then Label. `tags` are suggestions only (the loaded rows' tags and the
 * current tag); the Tag row also takes any tag typed into its value list, in its own case, as the server matches tags
 * exactly. `label` is the current label, offered beside production and staging when it is neither, so a filter set
 * elsewhere still has a row to show it in.
 */
export function filterFields({ tags = [], label = '' } = {}) {
  const labels = [...SYSTEM_LABELS];
  if (label && !labels.includes(label)) labels.push(label);
  return [
    choiceField('tag', [...new Set(tags.filter(Boolean))].sort(), { allowCustomValue: true, caseSensitive: true }),
    choiceField('label', labels),
  ];
}

// The set filters as FilterButton `value` rows, in panel order. An enum value is a one-item list.
export const filtersToRows = (filters = {}) => FILTER_KEYS.filter((key) => filters[key]).map((key) => ({ field: key, fieldType: 'categorical', operator: 'equals', value: [filters[key]] }));

// A row's first value as a trimmed string, '' when there is none.
const rowValue = (value) => {
  const first = Array.isArray(value) ? value[0] : value;
  return first == null ? '' : String(first).trim();
};

// The tag and label the panel's rows ask for. `rows` is null after the panel's own clear, which clears both. A field
// takes one row at a time (its rowGroup); should two rows for one field ever arrive, the last one with a value counts.
export function rowsToFilters(rows) {
  const next = { tag: '', label: '' };
  (rows ?? []).forEach((row) => {
    const field = typeof row?.field === 'string' ? row.field : '';
    if (!FILTER_KEYS.includes(field)) return;
    const value = rowValue(row.value);
    if (value) next[field] = value;
  });
  return next;
}

// FilterChips `extraFilters`, one per set filter in row order. `key` is the filters key the view empties when the
// chip's × is pressed. FilterChips prints "in" with a single value as "=".
export const filterChips = (filters = {}) => FILTER_KEYS.filter((key) => filters[key]).map((key) => ({ key, column_id: key, display_name: NAMES[key], filter_config: { filter_type: 'text', filter_op: 'in', filter_value: [filters[key]] } }));

// Tracing's Save on the chips row keeps the tag and label in this browser, never the search text, sort or page. The
// key names this screen and the view's scopeKey, which carries the organization, workspace and user, so one login's
// saved filters never reach another's library. The controller reads it when the library opens; the view writes it.
export const savedFiltersKey = (scopeKey) => (scopeKey ? `skills.contexts.filters:${scopeKey}` : null);

// Storage is optional: where the browser refuses it (a blocked origin, a full quota) every call below does nothing.
// `storage` stands in for tests. Reading window.localStorage can itself throw, so it happens inside each try.
const browserStorage = (storage) => storage ?? window.localStorage;

// Stores the filters' tag and label under `key`; true once stored.
export function writeSavedFilters(key, filters = {}, { storage } = {}) {
  if (!key) return false;
  try {
    browserStorage(storage).setItem(key, JSON.stringify(rowsToFilters(filtersToRows(filters))));
    return true;
  } catch {
    return false;
  }
}

// The tag and label stored under `key`, checked as panel rows are (rowsToFilters); only string values are read. Null
// when neither is set or storage can't be read.
export function readSavedFilters(key, { storage } = {}) {
  if (!key) return null;
  try {
    const stored = JSON.parse(browserStorage(storage).getItem(key) ?? 'null');
    if (!stored || typeof stored !== 'object') return null;
    const rows = FILTER_KEYS.filter((field) => Object.prototype.hasOwnProperty.call(stored, field) && typeof stored[field] === 'string').map((field) => ({ field, value: stored[field] }));
    const filters = rowsToFilters(rows);
    return filters.tag || filters.label ? filters : null;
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
