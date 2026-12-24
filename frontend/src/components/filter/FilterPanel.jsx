/**
 * FilterPanel — the one filter panel used by every list, table and chart.
 *
 * It is the Observe tracing panel (Ask AI, Basic tab, Query tab) driven by a
 * field schema instead of the tracing property catalog:
 *
 *   <FilterPanel
 *     anchorEl={anchorEl}
 *     open={open}
 *     onClose={() => setAnchorEl(null)}
 *     fields={[{ id: "status", label: "Status", type: "enum", options: [...] }]}
 *     value={rows}            // [{ field, operator, value, ... }]
 *     onChange={setRows}      // called with the new rows, or null when empty
 *   />
 *
 * Filters apply as they change; there is no Apply button. Ask AI is off unless
 * `showAi` is set, because the screen needs a backend that understands it. A
 * screen whose answer comes from its own fields alone also passes
 * `aiGrounding="schema"` (see TraceFilterPanel), which sends the field list
 * and no project.
 *
 * `categoryLabels` and `categoryIcons` (optional, `{ [category]: … }`) name
 * the picker's category sidebar and give each entry its icon; a field's
 * category is its `category`.
 *
 * `customField` (optional) lets the user name a field by typing it into the
 * property search, as Tracing's "Use exact attribute" does, for keys no list
 * can hold: `{ label, fromSearch: (text) => field | null }`. The picker offers
 * "<label>: <text>" whenever `fromSearch` returns a field that is not listed.
 */
import PropTypes from "prop-types";
import React, { useMemo } from "react";
import TraceFilterPanel from "src/sections/projects/LLMTracing/TraceFilterPanel";
import {
  fieldsToCategories,
  fieldsToProperties,
  SHARED_FILTER_SOURCE,
} from "./fieldSchema";

const FilterPanel = ({
  anchorEl,
  open,
  onClose,
  fields,
  value,
  onChange,
  showAi = false,
  showQueryTab = true,
  categoryLabels,
  categoryIcons,
  source = SHARED_FILTER_SOURCE,
  panelWidth,
  customField,
  ...panelProps
}) => {
  const properties = useMemo(() => fieldsToProperties(fields), [fields]);
  const categories = useMemo(
    () => fieldsToCategories(fields, categoryLabels, categoryIcons),
    [fields, categoryLabels, categoryIcons],
  );
  const customProperty = useMemo(() => {
    if (typeof customField?.fromSearch !== "function") return undefined;
    return {
      label: customField.label,
      fromSearch: (text) => {
        const field = customField.fromSearch(text);
        return field ? fieldsToProperties([field])[0] : null;
      },
    };
  }, [customField]);

  return (
    <TraceFilterPanel
      anchorEl={anchorEl}
      open={open}
      onClose={onClose}
      currentFilters={value}
      onApply={onChange}
      properties={properties}
      categories={categories}
      showAi={showAi}
      showQueryTab={showQueryTab}
      source={source}
      panelWidth={panelWidth}
      customProperty={customProperty}
      {...panelProps}
    />
  );
};

FilterPanel.propTypes = {
  anchorEl: PropTypes.any,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  fields: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
      type: PropTypes.oneOf([
        "text",
        "string",
        "number",
        "enum",
        "date",
        "boolean",
        "array",
      ]),
      options: PropTypes.array,
      operators: PropTypes.arrayOf(PropTypes.string),
      category: PropTypes.string,
      allowCustomValue: PropTypes.bool,
      rowGroup: PropTypes.string,
      caseSensitive: PropTypes.bool,
      blockReplay: PropTypes.bool,
      onSearch: PropTypes.func,
      loading: PropTypes.bool,
      failed: PropTypes.bool,
      onRetry: PropTypes.func,
      noOptionsText: PropTypes.string,
      valueLabels: PropTypes.object,
    }),
  ).isRequired,
  value: PropTypes.array,
  onChange: PropTypes.func.isRequired,
  showAi: PropTypes.bool,
  showQueryTab: PropTypes.bool,
  categoryLabels: PropTypes.object,
  categoryIcons: PropTypes.objectOf(PropTypes.string),
  source: PropTypes.string,
  panelWidth: PropTypes.number,
  customField: PropTypes.shape({
    label: PropTypes.string.isRequired,
    fromSearch: PropTypes.func.isRequired,
  }),
  filterCombinator: PropTypes.oneOf(["and", "or"]),
  onFilterCombinatorChange: PropTypes.func,
  supportsOrCombinator: PropTypes.bool,
  orDisabledReason: PropTypes.string,
  alwaysAndFields: PropTypes.arrayOf(PropTypes.string),
  alwaysAndReason: PropTypes.string,
};

export default FilterPanel;
