import { SYSTEM_LABELS } from '../constants';

// Pure functions behind the Agent contexts library's Filter panel and chips: library/libraryFilters.js in miniature.
// The context list API (ContextListView) takes `tag`, one exact tag, and `label`, one exact label name, so the panel
// offers those two fields only, each on one row at a time, with one value and "is" as its only operator. The search
// box, sorting and paging belong to the view.
export const FILTER_KEYS = ['tag', 'label'];

// Display names by field id, shared by the panel fields and the chips.
const NAMES = { tag: 'Tag', label: 'Label' };

const choiceField = (id, values, more = {}) => ({ id, label: NAMES[id], type: 'enum', options: values.map((value) => ({ value, label: value })), operators: ['equals'], multiple: false, rowGroup: id, ...more });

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
