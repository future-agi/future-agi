/**
 * Field schema for the shared Filter panel.
 *
 *   fields = [{ id, label, type, options?, operators?, category? }]
 *   type   = "text" | "number" | "enum" | "date" | "boolean" | "array"
 *            (`enum` with `multiple: true` lets the user pick several options)
 *   options   enum / array choices: strings or { value, label }
 *   operators optional allow-list of canonical operator names for the field
 *   allowCustomValue  `true` lets an enum take typed values beyond its options
 *
 * Optional, for screens whose API takes less than the panel can express. Each
 * does nothing unless set:
 *   rowGroup       fields with the same rowGroup go on one row at a time, in
 *                  the Basic tab and as Query tokens; give a field its own id
 *                  to allow it once
 *   caseSensitive  a typed value that differs from an option only in case is
 *                  a value of its own
 *   blockReplay    session replay records nothing of the field's text box,
 *                  nor of the Query input
 *   onSearch       (text) => void: the value list's settled search, for a
 *                  screen that reads the options from its own API; the
 *                  answer comes back as `options`, with `loading` meanwhile
 *                  (set it for a first load only, so a later read keeps the
 *                  list on screen)
 *   failed         with onSearch: the screen's read failed, so the value list
 *                  shows the panel's read message and a Retry button
 *   onRetry        () => void: what that Retry button calls
 *   noOptionsText  words for an empty value list. With onSearch the list
 *                  shows them whenever they are set, so set them only while
 *                  the screen's answer is empty; a value the options still
 *                  hold (the selected one) is listed under them
 *   valueLabels    { [value]: label } for values the options can leave out
 *                  (a selected value a search did not return), shown in the
 *                  row and in Query tokens
 *
 * `allowCustomValue: false` set on a field also makes its values fixed
 * (`fixedValues`): the Query tab never takes typed text for it, even while it
 * has no options, and shows its loading, empty and failed words under the
 * input; a failed read does not ask for an exact value.
 *
 * `enum` with `multiple: true` also marks the property `multiValue`: its row
 * holds a list of values. With `allowCustomValue: true` the row keeps its
 * value list, whose "+ Specify" takes each typed value, even while it has no
 * options, and Ask AI keeps every value of an answer for it. With a rowGroup,
 * a Query token for the field on "in" joins the list of the "in" token the
 * field already has instead of being refused by the group.
 *
 * The panel itself (TraceFilterPanel) works on "properties"; this file turns
 * the schema into them and counts the active rows for the trigger button.
 */

const PANEL_TYPE = {
  text: "string",
  string: "string",
  number: "number",
  date: "date",
  boolean: "boolean",
  // Fixed choices use the panel's categorical type: single-select values with
  // "is" / "is not" operators.
  enum: "categorical",
  array: "array",
};

const CATEGORY_ICONS = {
  all: "solar:widget-4-linear",
  default: "solar:tuning-2-linear",
};

export const SHARED_FILTER_SOURCE = "filter";

// A fixed list (`enum` with options) takes only its own options, as the Query
// tab does: a typed string is not one of its values (options are often ids
// shown by label). A field whose options are only suggestions sets
// `allowCustomValue: true`.
const customValueRule = (field) => {
  if (field.allowCustomValue !== undefined) {
    return { allowCustomValue: field.allowCustomValue };
  }
  return field.type === "enum" &&
    Array.isArray(field.options) &&
    field.options.length
    ? { allowCustomValue: false }
    : {};
};

export const fieldsToProperties = (fields = []) =>
  fields.map((field) => ({
    id: field.id,
    name: field.label,
    category: field.category || "system",
    // `enum` + `multiple` is a pick-several list: the panel's list operators
    // ("is one of") instead of single-select "is".
    // A row whose type the user picks (text / number / boolean) starts as text.
    type: field.typeSelectable
      ? "text"
      : field.type === "enum" && field.multiple
        ? "string"
        : PANEL_TYPE[field.type] || "string",
    ...(Array.isArray(field.options) && field.options.length
      ? { choices: field.options }
      : {}),
    ...customValueRule(field),
    ...(Array.isArray(field.operators) && field.operators.length
      ? { operators: field.operators }
      : {}),
    // `multiple: false` keeps the field to one value (the query takes a scalar).
    ...(field.multiple === false ? { singleValue: true } : {}),
    // A pick-several list, the "string" row above: it holds a list of values
    // (see the header).
    ...(!field.typeSelectable && field.type === "enum" && field.multiple
      ? { multiValue: true }
      : {}),
    ...(field.typeSelectable ? { typeSelectable: true } : {}),
    ...(field.registryId ? { registryId: field.registryId } : {}),
    ...(field.apiColType ? { apiColType: field.apiColType } : {}),
    ...(field.attributeTypes ? { attributeTypes: field.attributeTypes } : {}),
    ...(field.attributeTypesExact !== undefined
      ? { attributeTypesExact: field.attributeTypesExact }
      : {}),
    // Suggestions that are not the full set of values: the Query tab still
    // accepts a typed value that is not among them.
    ...(field.allowCustomValue !== undefined
      ? { allowCustomValue: field.allowCustomValue }
      : {}),
    // Only a field that says so itself: a list that is merely closed by
    // default (an enum with options) keeps the Query tab as before.
    ...(field.allowCustomValue === false ? { fixedValues: true } : {}),
    ...(field.rowGroup ? { rowGroup: field.rowGroup } : {}),
    ...(field.caseSensitive ? { caseSensitive: true } : {}),
    ...(field.blockReplay ? { blockReplay: true } : {}),
    ...(typeof field.onSearch === "function"
      ? {
          onValueSearch: field.onSearch,
          valuesLoading: Boolean(field.loading),
          valuesFailed: Boolean(field.failed),
          ...(typeof field.onRetry === "function"
            ? { onValuesRetry: field.onRetry }
            : {}),
        }
      : {}),
    ...(field.noOptionsText ? { noValuesText: field.noOptionsText } : {}),
    ...(field.valueLabels && Object.keys(field.valueLabels).length
      ? { choiceLabels: field.valueLabels }
      : {}),
  }));

/**
 * Category sidebar for the property picker. Fields in a single category get no
 * sidebar; several categories get one entry each (label from `categoryLabels`).
 * `categoryIcons` ({ [key]: "solar:…" }, optional) gives an entry its own
 * icon, as Tracing's categories have; "all" names the All entry. Without it
 * every category shares one icon.
 */
export const fieldsToCategories = (
  fields = [],
  categoryLabels = {},
  categoryIcons = {},
) => {
  const keys = [];
  fields.forEach((field) => {
    const key = field.category || "system";
    if (!keys.includes(key)) keys.push(key);
  });
  if (keys.length < 2) return [];
  return [
    {
      key: "all",
      label: "All",
      icon: categoryIcons?.all || CATEGORY_ICONS.all,
    },
    ...keys.map((key) => ({
      key,
      label: categoryLabels?.[key] || key,
      icon: categoryIcons?.[key] || CATEGORY_ICONS.default,
    })),
  ];
};

export const countActiveFilters = (value) =>
  Array.isArray(value) ? value.length : 0;
