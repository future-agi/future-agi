/* eslint-disable react/prop-types */
/**
 * QueryInput — the token-based Query tab builder used by the shared Filter
 * panel (TraceFilterPanel). Fields are `{ value, label, type, choices }`; a
 * field may carry `choiceLabels: {value: label}` when its `choices` are opaque
 * keys (enum values, UUIDs) that should never be shown to the user.
 *
 * Optional, each doing nothing unless set: fields that share a `rowGroup`
 * take one token at a time, and `blockReplay` keeps session replay from
 * recording the input and its tokens. Per field:
 *   fixedValues    the value is one of the field's options, never typed text,
 *                  even while it has none; its `valuesLoading`,
 *                  `valuesFailed` (with Retry through `onValuesRetry`) and
 *                  `noValuesText` show under the input
 *   caseSensitive  typed text that differs from an option only in case is
 *                  a value of its own
 *   multiValue     with a rowGroup: the field stays listed while its own
 *                  "in" token holds the group, and a value committed for it
 *                  on "in" joins that token's list (each value once) instead
 *                  of adding a token the group would refuse
 * Per input:
 *   heldRowGroups  { [token field]: rowGroup } for token fields the list
 *                  does not carry (a field typed on a Basic row)
 *   resetKey       a new value makes the input take `initialTokens` again,
 *                  even when they read the same as before
 */
import {
  Radio,
  Checkbox,
  Autocomplete,
  Box,
  Button,
  Chip,
  CircularProgress,
  IconButton,
  InputAdornment,
  MenuItem,
  Popover,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import PropTypes from "prop-types";
import React, {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
} from "react";
import Iconify from "src/components/iconify";
import { getFilterValueReadMessage } from "src/utils/queryReadState";
import { replayBlockProps } from "src/utils/replay-block";

const STRING_OPERATORS = [
  { value: "contains", label: "Contains" },
  { value: "equals", label: "Equals" },
  { value: "not_equals", label: "Not equals" },
  { value: "starts_with", label: "Starts with" },
  { value: "not_contains", label: "Does not contain" },
];

const ENUM_OPERATORS = [
  { value: "is", label: "Is" },
  { value: "is_not", label: "Is not" },
];

function getOperators(fieldDef) {
  const fieldType = typeof fieldDef === "string" ? fieldDef : fieldDef?.type;
  const base = fieldType === "enum" ? ENUM_OPERATORS : STRING_OPERATORS;
  const allowed =
    typeof fieldDef === "object" && Array.isArray(fieldDef?.operators)
      ? fieldDef.operators
      : null;
  return allowed ? base.filter((op) => allowed.includes(op.value)) : base;
}

// Checkbox multi-select popover (matches trace filter design).
function EnumValuePicker({
  choices,
  value = [],
  onChange,
  single = false,
  choiceLabels,
}) {
  const [anchorEl, setAnchorEl] = useState(null);
  const [search, setSearch] = useState("");

  // `choices` holds the values sent to the API. When a field supplies
  // `choiceLabels`, those raw values are opaque to the user (enum keys, UUIDs)
  // and only the mapped label is ever shown or searched.
  const labelOf = useCallback(
    (choice) => choiceLabels?.[choice] ?? choice,
    [choiceLabels],
  );

  const filtered = useMemo(() => {
    if (!search) return choices;
    const q = search.toLowerCase();
    return choices.filter((c) => labelOf(c).toLowerCase().includes(q));
  }, [choices, search, labelOf]);

  const toggle = useCallback(
    (val) => {
      if (single) {
        onChange(value.includes(val) ? [] : [val]);
        setAnchorEl(null);
        setSearch("");
        return;
      }
      onChange(
        value.includes(val) ? value.filter((v) => v !== val) : [...value, val],
      );
    },
    [value, onChange, single],
  );

  return (
    <>
      <Box
        onClick={(e) => setAnchorEl(e.currentTarget)}
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0.5,
          flexWrap: "wrap",
          minHeight: 30,
          minWidth: 130,
          flex: 1,
          maxWidth: 250,
          px: 1,
          py: 0.25,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "6px",
          cursor: "pointer",
          "&:hover": { borderColor: "text.disabled" },
        }}
      >
        {value.length === 0 ? (
          <Typography sx={{ fontSize: 11, color: "text.disabled", flex: 1 }}>
            Select values...
          </Typography>
        ) : (
          <>
            {value.slice(0, 2).map((v) => (
              <Chip
                key={v}
                label={labelOf(v)}
                size="small"
                onDelete={(e) => {
                  e.stopPropagation();
                  onChange(value.filter((x) => x !== v));
                }}
                deleteIcon={<Iconify icon="solar:close-linear" width={11} />}
                sx={{
                  maxWidth: 80,
                  "& .MuiChip-label": { px: 0.5 },
                }}
              />
            ))}
            {value.length > 2 && (
              <Typography sx={{ fontSize: 11, color: "text.disabled" }}>
                +{value.length - 2}
              </Typography>
            )}
          </>
        )}
        <Iconify
          icon={
            anchorEl
              ? "solar:alt-arrow-up-linear"
              : "solar:alt-arrow-down-linear"
          }
          width={13}
          sx={{ color: "text.disabled", ml: "auto", flexShrink: 0 }}
        />
      </Box>

      <Popover
        open={Boolean(anchorEl)}
        anchorEl={anchorEl}
        onClose={() => {
          setAnchorEl(null);
          setSearch("");
        }}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{
          paper: { sx: { width: 320, borderRadius: "8px", mt: 0.5 } },
        }}
      >
        <Box sx={{ p: 1 }}>
          <TextField
            size="small"
            fullWidth
            placeholder="Search values..."
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            autoFocus
            InputProps={{
              startAdornment: (
                <InputAdornment position="start">
                  <Iconify
                    icon="solar:magnifier-linear"
                    width={13}
                    sx={{ color: "text.disabled" }}
                  />
                </InputAdornment>
              ),
              sx: { fontSize: 11, height: 30 },
            }}
          />
          <Typography
            sx={{ fontSize: 11, color: "text.disabled", mt: 0.5, px: 0.25 }}
          >
            {single
              ? "Select a value"
              : "Select one or more values (multi-select)"}
          </Typography>
        </Box>
        <Box
          sx={{
            borderTop: "1px solid",
            borderColor: "divider",
            maxHeight: 280,
            overflow: "auto",
          }}
        >
          {/* Select all matching */}
          {!single && search && filtered.length > 0 && (
            <Box
              onClick={() => {
                const allFiltered = filtered.filter((o) => !value.includes(o));
                if (allFiltered.length > 0)
                  onChange([...value, ...allFiltered]);
                else onChange(value.filter((v) => !filtered.includes(v)));
              }}
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 1,
                px: 1.5,
                py: 0.75,
                cursor: "pointer",
                bgcolor: "action.hover",
                borderBottom: "1px solid",
                borderColor: "divider",
                "&:hover": { bgcolor: "action.selected" },
              }}
            >
              <Checkbox
                size="small"
                checked={filtered.every((o) => value.includes(o))}
                tabIndex={-1}
                disableRipple
                sx={{ p: 0, flexShrink: 0 }}
              />
              <Typography
                sx={{ fontSize: 11, color: "text.primary", fontWeight: 500 }}
              >
                Select all matching in list ({filtered.length})
              </Typography>
            </Box>
          )}

          {/* Specify custom value. Suppressed for label-mapped fields: there the
              choices are opaque keys, so a typed string is never a valid value. */}
          {search && !choiceLabels && !choices.includes(search) && (
            <Box
              onClick={() => {
                if (!value.includes(search)) {
                  onChange([...value, search]);
                  setSearch("");
                }
              }}
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 1,
                px: 1.5,
                py: 0.75,
                cursor: "pointer",
                borderBottom: "1px solid",
                borderColor: "divider",
                "&:hover": { bgcolor: "action.hover" },
              }}
            >
              <Checkbox
                size="small"
                checked={value.includes(search)}
                tabIndex={-1}
                disableRipple
                inputProps={{ "aria-hidden": true }}
                sx={{ p: 0, flexShrink: 0 }}
              />
              <Typography sx={{ fontSize: 11 }}>
                Specify: <strong>{search}</strong>
              </Typography>
            </Box>
          )}

          {filtered.length === 0 && !search && (
            <Typography
              sx={{
                p: 1.5,
                textAlign: "center",
                fontSize: 11,
                color: "text.disabled",
              }}
            >
              No values found
            </Typography>
          )}
          {filtered.map((opt) => {
            const isSelected = value.includes(opt);
            return (
              <Box
                key={opt}
                onClick={() => toggle(opt)}
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 1,
                  px: 1.5,
                  py: 0.75,
                  cursor: "pointer",
                  bgcolor: isSelected ? "action.selected" : "transparent",
                  "&:hover": { bgcolor: "action.hover" },
                }}
              >
                {single ? (
                  <Radio
                    size="small"
                    checked={isSelected}
                    tabIndex={-1}
                    disableRipple
                    inputProps={{ "aria-hidden": true }}
                    sx={{ p: 0, flexShrink: 0 }}
                  />
                ) : (
                  <Checkbox
                    size="small"
                    checked={isSelected}
                    tabIndex={-1}
                    disableRipple
                    inputProps={{ "aria-hidden": true }}
                    sx={{ p: 0, flexShrink: 0 }}
                  />
                )}
                <Typography
                  noWrap
                  sx={{
                    fontSize: 11,
                    flex: 1,
                    fontWeight: isSelected ? 600 : 400,
                  }}
                >
                  {labelOf(opt)}
                </Typography>
              </Box>
            );
          })}
        </Box>
        {value.length > 0 && (
          <Box
            sx={{
              display: "flex",
              justifyContent: "space-between",
              px: 1.5,
              py: 0.75,
              borderTop: "1px solid",
              borderColor: "divider",
            }}
          >
            <Typography sx={{ fontSize: 11, color: "text.secondary" }}>
              {value.length} selected
            </Typography>
            <Button
              size="small"
              onClick={() => onChange([])}
              sx={{
                minWidth: 0,
                color: "text.secondary",
              }}
            >
              Clear
            </Button>
          </Box>
        )}
      </Popover>
    </>
  );
}

function FilterRow({
  filter,
  index,
  filterFields,
  fieldMap,
  onChange,
  onRemove,
  takenSingleFields,
}) {
  const fieldDef = fieldMap[filter.field] || filterFields[0];
  const operators = getOperators(fieldDef);

  return (
    <Stack direction="row" alignItems="center" gap={0.5}>
      <Select
        size="small"
        value={filter.field}
        onChange={(e) => {
          const newField = fieldMap[e.target.value];
          onChange(index, {
            field: e.target.value,
            operator: newField?.type === "enum" ? "is" : "contains",
            value: newField?.type === "enum" ? [] : "",
          });
        }}
        sx={{ minWidth: 100, fontSize: 11, height: 30 }}
      >
        {filterFields.map((f) => (
          <MenuItem
            key={f.value}
            value={f.value}
            disabled={
              f.value !== filter.field && takenSingleFields?.has(f.value)
            }
          >
            {f.label}
          </MenuItem>
        ))}
      </Select>

      <Select
        size="small"
        value={filter.operator}
        onChange={(e) =>
          onChange(index, { ...filter, operator: e.target.value })
        }
        sx={{ minWidth: 110, fontSize: 11, height: 30 }}
      >
        {operators.map((op) => (
          <MenuItem key={op.value} value={op.value}>
            {op.label}
          </MenuItem>
        ))}
      </Select>

      {fieldDef.type === "enum" ? (
        <EnumValuePicker
          choices={fieldDef.choices || []}
          choiceLabels={fieldDef.choiceLabels}
          single={fieldDef.single}
          value={
            Array.isArray(filter.value)
              ? filter.value
              : filter.value
                ? [filter.value]
                : []
          }
          onChange={(newVal) => onChange(index, { ...filter, value: newVal })}
        />
      ) : (
        <TextField
          size="small"
          placeholder="Enter value"
          value={filter.value}
          onChange={(e) =>
            onChange(index, { ...filter, value: e.target.value })
          }
          sx={{
            minWidth: 100,
            "& .MuiInputBase-root": { fontSize: 11, height: 30 },
          }}
        />
      )}

      <IconButton size="small" onClick={() => onRemove(index)}>
        <Iconify icon="solar:close-linear" width={13} />
      </IconButton>
    </Stack>
  );
}

FilterRow.propTypes = {
  filter: PropTypes.object.isRequired,
  index: PropTypes.number.isRequired,
  filterFields: PropTypes.array.isRequired,
  fieldMap: PropTypes.object.isRequired,
  onChange: PropTypes.func.isRequired,
  onRemove: PropTypes.func.isRequired,
};

/**
 * @param {Array} filterFields — field definitions
 * @param {Object} fieldMap — { fieldValue: fieldDef }
 * @param {Function} onApply — called with array of tokens
 * @param {Array} initialTokens
 * @param {Array} [valueOptions] — dynamic value options for the current field (from parent)
 * @param {string} [activeField] — notifies parent which field is selected (for value fetching)
 * @param {Function} [onFieldChange] — called when field changes (so parent can fetch values)
 */
// Field-type families used to pick the right HTML input type when a range op
// (between / not_between) is active. Matches TraceFilterPanel's NUMERIC_TYPES /
// DATE_TYPES sets — duplicated here so QueryInput stays self-contained.
const RANGE_NUMERIC_TYPES = new Set([
  "number",
  "float",
  "integer",
  "int",
  "decimal",
  "double",
  "numeric",
  "long",
]);
const RANGE_DATE_TYPES = new Set(["date", "datetime", "timestamp"]);
// Numeric ranges stay type="text": type="number" swallows invalid keystrokes
// with no feedback (same rationale as the Basic-tab inputs, TH-5195).
const rangeInputTypeFor = (fieldType) => {
  if (RANGE_DATE_TYPES.has(fieldType)) return "date";
  return "text";
};

const isValidRangeNumericInput = (v) =>
  v === "" || /^-?\d*\.?\d*$/.test(String(v).trim());

// Complete (fully-typed) number. Unlike the partial check above, this rejects
// mid-type states ("-", ".", "1.5.6"); used to gate commit/flush so a partial
// value never becomes an applied token (TH-5195). Empty passes — an empty
// bound is handled by the non-empty checks, not this.
const isCompleteNumericInput = (v) => {
  const str = String(v ?? "").trim();
  if (str === "") return true;
  if (!/^-?(\d+\.?\d*|\.\d+)$/.test(str)) return false;
  return Number.isFinite(parseFloat(str));
};

const QUERY_PAGINATION_THRESHOLD_PX = 40;

// No token holds a row group.
const NO_HELD_ROW_GROUPS = new Set();
// No token field takes its row group from outside the list.
const NO_ROW_GROUPS_BY_FIELD = {};
// No row group is held by a token another value can join.
const NO_JOINABLE_ROW_GROUPS = new Map();

// The list operator ("is one of") whose token a `multiValue` field's next
// value joins.
const JOINED_LIST_OPERATOR = "in";

// Whether a value committed for `fieldDef` on `operator` joins a token the
// field already has: a `multiValue` field with a row group, on the list
// operator. Without the opt-in every token is a token of its own.
const joinsListToken = (fieldDef, operator) =>
  Boolean(
    fieldDef?.multiValue &&
      fieldDef.rowGroup &&
      operator === JOINED_LIST_OPERATOR,
  );

// The tokens once `token` is committed. A value that joins a list
// (joinsListToken) goes into the list of the field's token on the same
// operator, where that token stands, each value once and with its storage
// type beside it; any other token is added at the end, as before.
const withCommittedToken = (tokens, token, fieldMap) => {
  const index = joinsListToken(fieldMap[token.field], token.operator)
    ? tokens.findIndex(
        (held) =>
          held.field === token.field && held.operator === token.operator,
      )
    : -1;
  if (index < 0) return [...tokens, token];
  const held = tokens[index];
  const values = [].concat(held.value);
  const valueTypes = values.map((_, i) => held.valueTypes?.[i]);
  [].concat(token.value).forEach((value, i) => {
    if (values.some((one) => Object.is(one, value))) return;
    values.push(value);
    valueTypes.push(token.valueTypes?.[i]);
  });
  const { valueTypes: _heldValueTypes, ...rest } = held;
  const joined = {
    ...rest,
    value: values,
    ...(valueTypes.some(Boolean) ? { valueTypes } : {}),
  };
  return tokens.map((one, i) => (i === index ? joined : one));
};

// The words a token shows for one value: its label when the field names its
// values (`choiceLabels`), else the value itself.
const valueText = (fieldDef, value) => {
  const labels = fieldDef?.choiceLabels;
  return labels && Object.prototype.hasOwnProperty.call(labels, value)
    ? labels[value] ?? value
    : value;
};

// The texts a value option matches typed text on. A label-mapped field's
// option also matches its label, as the input shows an edited token by label
// even where the option itself reads as the raw value (plain-string choices).
const optionTexts = (option, fieldDef) =>
  fieldDef?.choiceLabels
    ? [option.id, option.label, valueText(fieldDef, option.id)]
    : [option.id, option.label];

// A token value as the input shows it while the token is edited.
const editText = (fieldDef, value) =>
  Array.isArray(value)
    ? value.map((item) => valueText(fieldDef, item)).join(", ")
    : value === null || value === undefined
      ? ""
      : String(valueText(fieldDef, value));

// Category chips read "Scenario", not "scenario"; the chip itself can't restyle text.
const sentenceCase = (str) => str.charAt(0).toUpperCase() + str.slice(1);

// A field name as a search reads it: _ - . and runs of spaces as one space.
const fieldWords = (text) =>
  String(text ?? "")
    .replace(/[\s_.-]+/g, " ")
    .trim();

const QueryInput = forwardRef(function QueryInput(
  {
    filterFields,
    fieldMap,
    onApply,
    initialTokens = [],
    valueOptions = [],
    valueLoading = false,
    valueLoadingMore = false,
    valueLoadError = false,
    fieldLoading = false,
    fieldLoadingMore = false,
    fieldLoadError = false,
    onFieldChange,
    onFieldSearchChange,
    onLoadMoreFields,
    onValueSearchChange,
    onLoadMoreValues,
    hasMoreFields = false,
    hasMoreValues = false,
    getOperators: getOperatorsProp,
    blockReplay = false,
    heldRowGroups = NO_ROW_GROUPS_BY_FIELD,
    resetKey,
    showJoiner = true,
  },
  ref,
) {
  const [tokens, setTokens] = useState(initialTokens);
  const [partialField, setPartialField] = useState(null);
  const [partialOp, setPartialOp] = useState(null);
  const [partialValueTypes, setPartialValueTypes] = useState([]);
  const [partialOriginalValue, setPartialOriginalValue] = useState(undefined);
  // The option the user last moved the highlight to (keys, pointer or touch)
  // while the value list is open.
  const [userHighlight, setUserHighlight] = useState(null);
  const [inputValue, setInputValue] = useState("");
  const [rangeFrom, setRangeFrom] = useState("");
  const [rangeTo, setRangeTo] = useState("");
  const [dropdownOpen, setDropdownOpen] = useState(false);
  const [focused, setFocused] = useState(false);
  const inputRef = useRef(null);
  const bottomEdgeLatchedRef = useRef(false);
  const paginationRequestRef = useRef(null);
  const initialTokensKey = useMemo(
    () => JSON.stringify(initialTokens || []),
    [initialTokens],
  );

  useEffect(() => {
    let parsedTokens = [];
    try {
      const parsed = JSON.parse(initialTokensKey);
      parsedTokens = Array.isArray(parsed) ? parsed : [];
    } catch (_e) {
      parsedTokens = [];
    }
    setTokens(parsedTokens);
    setPartialField(null);
    setPartialOp(null);
    setPartialValueTypes([]);
    setPartialOriginalValue(undefined);
    setInputValue("");
    setRangeFrom("");
    setRangeTo("");
    // `resetKey` lets the parent replace the tokens with initialTokens that
    // read the same as before (a token it did not take).
  }, [initialTokensKey, resetKey]);

  const phase = !partialField ? "field" : !partialOp ? "operator" : "value";

  useEffect(() => {
    // A field/operator/search transition is a new list and may start a new
    // explicit scroll gesture. Page arrivals alone do not touch this latch:
    // browsers often emit more momentum/resize events while still pinned to
    // the bottom, and those events must not drain the remaining cursor chain.
    bottomEdgeLatchedRef.current = false;
  }, [phase, partialField, inputValue]);

  useEffect(() => {
    if (!dropdownOpen) bottomEdgeLatchedRef.current = false;
  }, [dropdownOpen]);

  // Resolve the picked operator's definition (so we can read `range: true`).
  const currentOpDef = useMemo(() => {
    if (!partialField || !partialOp) return null;
    const fd = fieldMap[partialField];
    const ops = getOperatorsProp
      ? getOperatorsProp(fd?.type || "string", partialField)
      : getOperators(fd || "string");
    return ops.find((o) => o.value === partialOp);
  }, [partialField, partialOp, fieldMap, getOperatorsProp]);

  const isRangePhase = phase === "value" && Boolean(currentOpDef?.range);
  const rangeInputType = isRangePhase
    ? rangeInputTypeFor(fieldMap[partialField]?.type)
    : "text";
  const isNumericRange =
    isRangePhase && RANGE_NUMERIC_TYPES.has(fieldMap[partialField]?.type);
  const isNumericScalar =
    phase === "value" &&
    !isRangePhase &&
    RANGE_NUMERIC_TYPES.has(fieldMap[partialField]?.type);
  const rangeFromInvalid =
    isNumericRange && !isValidRangeNumericInput(rangeFrom);
  const rangeToInvalid = isNumericRange && !isValidRangeNumericInput(rangeTo);
  const hasStaticValueChoices = Boolean(
    phase === "value" && fieldMap[partialField]?.choices?.length,
  );
  // A `fixedValues` field never takes typed text, even with no options yet.
  const allowsFreeTextValue = Boolean(
    phase === "value" &&
      !fieldMap[partialField]?.fixedValues &&
      (!hasStaticValueChoices ||
        fieldMap[partialField]?.allowCustomValue === true),
  );

  // Row groups a token holds, from its field or, for a field the list does
  // not carry, from `heldRowGroups`. While one does, the field list leaves
  // out every field of that group; a token being edited is out of `tokens`,
  // so its own group stays open to it.
  const tokenRowGroups = useMemo(() => {
    const groups = tokens
      .map(
        (token) =>
          fieldMap[token.field]?.rowGroup || heldRowGroups[token.field],
      )
      .filter(Boolean);
    return groups.length ? new Set(groups) : NO_HELD_ROW_GROUPS;
  }, [tokens, fieldMap, heldRowGroups]);
  // For each held row group, the one field whose own list token alone holds
  // it (joinsListToken), else null. That field stays listed: its next value
  // joins the token's list (withCommittedToken).
  const joinableRowGroups = useMemo(() => {
    const byGroup = new Map();
    tokens.forEach((token) => {
      const fieldDef = fieldMap[token.field];
      const group = fieldDef?.rowGroup || heldRowGroups[token.field];
      if (!group) return;
      const joinable =
        joinsListToken(fieldDef, token.operator) &&
        [undefined, token.field].includes(byGroup.get(group));
      byGroup.set(group, joinable ? token.field : null);
    });
    return byGroup.size ? byGroup : NO_JOINABLE_ROW_GROUPS;
  }, [tokens, fieldMap, heldRowGroups]);

  const options = useMemo(() => {
    if (phase === "field")
      return filterFields
        .filter(
          (f) =>
            !f.rowGroup ||
            !tokenRowGroups.has(f.rowGroup) ||
            (f.multiValue && joinableRowGroups.get(f.rowGroup) === f.value),
        )
        .map((f) => ({
          id: f.value,
          label: f.label,
          type: "field",
        }));
    if (phase === "operator") {
      const fd = fieldMap[partialField];
      const ops = getOperatorsProp
        ? getOperatorsProp(fd?.type || "string", partialField)
        : getOperators(fd || "string");
      return ops.map((o) => ({
        id: o.value,
        label: o.label,
        type: "operator",
      }));
    }
    if (phase === "value") {
      const fd = fieldMap[partialField];
      // Static choices: gate on choices presence so categorical / thumbs /
      // annotator fields (which carry their real type tag) also pick up.
      // Dynamic values from parent (fetched from TrajectDB)
      if (valueOptions.length > 0) {
        return valueOptions.map((o) => {
          const val = typeof o === "string" ? o : o.value ?? o.label;
          const label = typeof o === "string" ? o : o.label ?? o.value;
          return {
            id: val,
            label: String(label ?? ""),
            type: "value",
            storageType: typeof o === "object" ? o.type : undefined,
          };
        });
      }
      if (fd?.choices?.length) {
        return fd.choices.map((choice) => {
          const value =
            typeof choice === "object" ? choice.value ?? choice.label : choice;
          const label =
            typeof choice === "object"
              ? choice.label ?? choice.value
              : fd.choiceLabels?.[choice] ?? choice;
          return { id: value, label: String(label ?? ""), type: "value" };
        });
      }
    }
    return [];
  }, [
    phase,
    partialField,
    filterFields,
    fieldMap,
    valueOptions,
    getOperatorsProp,
    tokenRowGroups,
    joinableRowGroups,
  ]);

  const filtered = useMemo(
    () =>
      inputValue
        ? options.filter((option) => {
            const query = inputValue.toLowerCase();
            const candidates =
              phase === "value"
                ? optionTexts(option, fieldMap[partialField])
                : [option.label];
            // A field's name is found as the property picker finds it,
            // with _ - . read as spaces ("trace_id" finds Trace ID).
            const words = phase === "value" ? null : fieldWords(query);
            return candidates.some((candidate) => {
              const text = String(candidate ?? "").toLowerCase();
              return (
                text.includes(query) ||
                Boolean(words && fieldWords(text).includes(words))
              );
            });
          })
        : options,
    [inputValue, options, phase, fieldMap, partialField],
  );

  // The edited token's value as the input first showed it: by label when the
  // field names its values.
  const partialOriginalDisplayValue = useMemo(
    () => editText(fieldMap[partialField], partialOriginalValue),
    [partialOriginalValue, partialField, fieldMap],
  );
  const originalInputUnchanged =
    partialOriginalValue !== undefined &&
    partialOriginalDisplayValue === inputValue.trim();

  const valueFieldDef = phase === "value" ? fieldMap[partialField] : undefined;
  const exactInputOption = useMemo(() => {
    const typed = inputValue.trim();
    if (!typed) return null;
    // An edited token left as it was keeps its own value, even when another
    // option shows the same label.
    const originalValues = [].concat(partialOriginalValue);
    if (
      valueFieldDef?.choiceLabels &&
      originalInputUnchanged &&
      originalValues.length === 1
    ) {
      const original = options.find((option) =>
        Object.is(option.id, originalValues[0]),
      );
      if (original) return original;
    }
    // A caseSensitive field matches the typed case only.
    const exactCase = Boolean(valueFieldDef?.caseSensitive);
    const comparable = (value) => {
      const text = String(value ?? "").trim();
      return exactCase ? text : text.toLowerCase();
    };
    const candidate = comparable(typed);
    return (
      options.find((option) =>
        optionTexts(option, valueFieldDef).some(
          (value) => comparable(value) === candidate,
        ),
      ) ?? null
    );
  }, [
    inputValue,
    options,
    valueFieldDef,
    originalInputUnchanged,
    partialOriginalValue,
  ]);

  const commitFilter = useCallback(
    (field, op, value, valueTypes) => {
      const token = { field, operator: op, value };
      if (Array.isArray(valueTypes) && valueTypes.some(Boolean)) {
        token.valueTypes = valueTypes;
      }
      const updated = withCommittedToken(tokens, token, fieldMap);
      setTokens(updated);
      setPartialField(null);
      setPartialOp(null);
      setPartialValueTypes([]);
      setPartialOriginalValue(undefined);
      setInputValue("");
      setRangeFrom("");
      setRangeTo("");
      onValueSearchChange?.("", field);
      setTimeout(() => {
        inputRef.current?.focus();
        setDropdownOpen(true);
      }, 0);
      onApply(updated);
    },
    [tokens, fieldMap, onApply, onValueSearchChange],
  );

  const commitRange = useCallback(() => {
    if (rangeFrom === "" || rangeTo === "") return;
    if (rangeFromInvalid || rangeToInvalid) return;
    commitFilter(partialField, partialOp, [rangeFrom, rangeTo]);
  }, [
    rangeFrom,
    rangeTo,
    rangeFromInvalid,
    rangeToInvalid,
    partialField,
    partialOp,
    commitFilter,
  ]);

  // Imperative API used by the parent (TraceFilterPanel etc.) when Apply
  // is clicked while a complete partial token is still pending. Without
  // this the user types `field op value` + Apply and the filter silently
  // drops because the token was never committed.
  useImperativeHandle(
    ref,
    () => ({
      // Returns the newly-committed tokens when a complete partial was
      // flushed, otherwise null. Caller uses the return value to rebuild
      // rows directly; no inner onApply needed since the parent panel
      // closes right after Apply.
      flushPartial: () => {
        if (!partialField || !partialOp) return null;
        if (isRangePhase) {
          if (rangeFrom === "" || rangeTo === "") return null;
          if (rangeFromInvalid || rangeToInvalid) return null;
          // partial-regex above still allows "-"/"." — require complete numbers
          if (
            isNumericRange &&
            (!isCompleteNumericInput(rangeFrom) ||
              !isCompleteNumericInput(rangeTo))
          )
            return null;
          const updated = [
            ...tokens,
            {
              field: partialField,
              operator: partialOp,
              value: [rangeFrom, rangeTo],
            },
          ];
          setTokens(updated);
          setPartialField(null);
          setPartialOp(null);
          setPartialValueTypes([]);
          setPartialOriginalValue(undefined);
          setInputValue("");
          setRangeFrom("");
          setRangeTo("");
          return updated;
        }
        const v = inputValue.trim();
        if (!v) return null;
        if (!allowsFreeTextValue && !exactInputOption) return null;
        // Don't commit a partial/invalid numeric on close (TH-5195).
        if (isNumericScalar && !isCompleteNumericInput(v)) return null;
        const selectedValue = exactInputOption
          ? exactInputOption.id
          : originalInputUnchanged
            ? partialOriginalValue
            : v;
        const selectedValueTypes = exactInputOption?.storageType
          ? [exactInputOption.storageType]
          : originalInputUnchanged
            ? partialValueTypes
            : undefined;
        const token = {
          field: partialField,
          operator: partialOp,
          value: selectedValue,
        };
        if (
          Array.isArray(selectedValueTypes) &&
          selectedValueTypes.some(Boolean)
        ) {
          token.valueTypes = selectedValueTypes;
        }
        const updated = withCommittedToken(tokens, token, fieldMap);
        setTokens(updated);
        setPartialField(null);
        setPartialOp(null);
        setPartialValueTypes([]);
        setPartialOriginalValue(undefined);
        setInputValue("");
        return updated;
      },
    }),
    [
      tokens,
      fieldMap,
      partialField,
      partialOp,
      isRangePhase,
      rangeFrom,
      rangeTo,
      rangeFromInvalid,
      rangeToInvalid,
      isNumericRange,
      isNumericScalar,
      inputValue,
      hasStaticValueChoices,
      allowsFreeTextValue,
      exactInputOption,
      partialValueTypes,
      partialOriginalValue,
      originalInputUnchanged,
    ],
  );

  const reopenDropdown = useCallback(() => {
    setTimeout(() => setDropdownOpen(true), 0);
  }, []);

  const opDefFor = useCallback(
    (field, op) => {
      const fd = fieldMap[field];
      const ops = getOperatorsProp
        ? getOperatorsProp(fd?.type || "string", field)
        : getOperators(fd || "string");
      return ops.find((o) => o.value === op);
    },
    [fieldMap, getOperatorsProp],
  );

  const handleSelect = useCallback(
    (_, option) => {
      if (!option) return;
      if (typeof option === "string") {
        const explicitValue = option.trim();
        if (
          phase !== "value" ||
          !allowsFreeTextValue ||
          !explicitValue ||
          (isNumericScalar && !isCompleteNumericInput(explicitValue))
        ) {
          return;
        }
        commitFilter(partialField, partialOp, explicitValue);
        return;
      }
      if (phase === "field") {
        setPartialField(option.id);
        setPartialValueTypes([]);
        setPartialOriginalValue(undefined);
        setInputValue("");
        onFieldChange?.(option.id);
        reopenDropdown();
      } else if (phase === "operator") {
        if (opDefFor(partialField, option.id)?.noValue) {
          commitFilter(partialField, option.id, "");
          return;
        }
        setPartialOp(option.id);
        setPartialValueTypes([]);
        setPartialOriginalValue(undefined);
        setInputValue("");
        setRangeFrom("");
        setRangeTo("");
        reopenDropdown();
      } else if (phase === "value") {
        commitFilter(
          partialField,
          partialOp,
          option.id,
          option.storageType ? [option.storageType] : undefined,
        );
      }
    },
    [
      phase,
      partialField,
      partialOp,
      commitFilter,
      reopenDropdown,
      onFieldChange,
      opDefFor,
      hasStaticValueChoices,
      allowsFreeTextValue,
      isNumericScalar,
    ],
  );

  const editToken = useCallback(
    (index) => {
      const token = tokens[index];
      const updated = tokens.filter((_, i) => i !== index);
      setTokens(updated);
      setPartialField(token.field);
      setPartialOriginalValue(token.value);
      setUserHighlight(null);
      const tokenValueTypes = Array.isArray(token.valueTypes)
        ? token.valueTypes
        : [];
      setPartialValueTypes(tokenValueTypes);
      onFieldChange?.(token.field);
      if (opDefFor(token.field, token.operator)?.noValue) {
        // No-value op: re-pick operator, no value phase.
        setPartialOp(null);
        setRangeFrom("");
        setRangeTo("");
        setInputValue("");
      } else {
        setPartialOp(token.operator);
        // Key off the operator, not the array shape — in/not_in and
        // multi-select values are also 2-element arrays.
        if (
          opDefFor(token.field, token.operator)?.range &&
          Array.isArray(token.value) &&
          token.value.length === 2
        ) {
          setRangeFrom(token.value[0] ?? "");
          setRangeTo(token.value[1] ?? "");
          setInputValue("");
        } else {
          setRangeFrom("");
          setRangeTo("");
          // The input shows a value's label when the field names its values
          // (an agent's name, not its id); the token's raw value stays the
          // original above.
          const shown = editText(fieldMap[token.field], token.value);
          setInputValue(shown);
          onValueSearchChange?.(shown, token.field);
        }
      }
      setTimeout(() => setDropdownOpen(true), 0);
      // Keep the parent filter set stable while this token is being edited.
      // Publishing the temporary removal makes controlled parents rebuild
      // initialTokens, which clears this partial editor before it can commit.
      // The completed edit is published by commitFilter/flushPartial instead.
    },
    [tokens, fieldMap, onFieldChange, onValueSearchChange, opDefFor],
  );

  const handleKeyDown = useCallback(
    (e) => {
      // An edited token of a label-mapped field, left as it was, commits its
      // own option rather than the first option with the same label. Once the
      // user moves the highlight to another option (keys, pointer or touch),
      // Enter commits the highlighted option instead.
      const movedToOtherOption = Boolean(
        userHighlight &&
          exactInputOption &&
          !Object.is(userHighlight.id, exactInputOption.id),
      );
      const keepsEditedOption = Boolean(
        valueFieldDef?.choiceLabels &&
          originalInputUnchanged &&
          exactInputOption &&
          !movedToOtherOption,
      );
      if (
        phase === "value" &&
        !isRangePhase &&
        e.key === "Enter" &&
        inputValue.trim() &&
        (allowsFreeTextValue || keepsEditedOption) &&
        (!isNumericScalar || isCompleteNumericInput(inputValue.trim()))
      ) {
        // MUI otherwise commits the first highlighted fuzzy suggestion after
        // this input-level handler returns. Resolve an exact option ourselves
        // so its typed id (including false / 0) wins regardless of ordering;
        // otherwise preserve the user's explicit free-form text.
        e.defaultMuiPrevented = true;
        e.preventDefault();
        commitFilter(
          partialField,
          partialOp,
          exactInputOption?.id ??
            (originalInputUnchanged ? partialOriginalValue : inputValue.trim()),
          exactInputOption?.storageType
            ? [exactInputOption.storageType]
            : originalInputUnchanged
              ? partialValueTypes
              : undefined,
        );
        return;
      }
      if ((e.key === "Backspace" || e.key === "Delete") && !inputValue) {
        e.preventDefault();
        if (partialOp) {
          setPartialOp(null);
          setPartialValueTypes([]);
          setPartialOriginalValue(undefined);
          setRangeFrom("");
          setRangeTo("");
          setDropdownOpen(true);
        } else if (partialField) {
          setPartialField(null);
          setPartialValueTypes([]);
          setPartialOriginalValue(undefined);
          setDropdownOpen(true);
        } else if (tokens.length > 0) {
          editToken(tokens.length - 1);
        }
      }
    },
    [
      phase,
      isRangePhase,
      isNumericScalar,
      inputValue,
      partialField,
      partialOp,
      tokens,
      commitFilter,
      editToken,
      hasStaticValueChoices,
      allowsFreeTextValue,
      exactInputOption,
      partialValueTypes,
      partialOriginalValue,
      originalInputUnchanged,
      valueFieldDef,
      userHighlight,
    ],
  );

  const handleDeleteToken = useCallback(
    (index) => {
      const updated = tokens.filter((_, i) => i !== index);
      setTokens(updated);
      setDropdownOpen(true);
      onApply(updated.length > 0 ? updated : []);
    },
    [tokens, onApply],
  );

  const requestNextPage = useCallback(
    (requestedPhase, { retry = false } = {}) => {
      if (paginationRequestRef.current) return false;
      const isFieldRequest = requestedPhase === "field";
      const hasMore = isFieldRequest ? hasMoreFields : hasMoreValues;
      const loading = isFieldRequest ? fieldLoadingMore : valueLoadingMore;
      const failed = isFieldRequest ? fieldLoadError : valueLoadError;
      const requestAction = isFieldRequest
        ? onLoadMoreFields
        : onLoadMoreValues;
      if (
        !hasMore ||
        loading ||
        (!retry && failed) ||
        typeof requestAction !== "function"
      ) {
        return false;
      }

      let requestResult;
      try {
        requestResult = requestAction();
      } catch (_error) {
        return false;
      }
      const request = Promise.resolve(requestResult);
      paginationRequestRef.current = request;
      const clearRequest = () => {
        if (paginationRequestRef.current === request) {
          paginationRequestRef.current = null;
        }
      };
      request.then(clearRequest, clearRequest);
      return true;
    },
    [
      fieldLoadError,
      fieldLoadingMore,
      hasMoreFields,
      hasMoreValues,
      onLoadMoreFields,
      onLoadMoreValues,
      valueLoadError,
      valueLoadingMore,
    ],
  );

  const handleOptionsScroll = useCallback(
    (event) => {
      const { scrollTop, clientHeight, scrollHeight } = event.currentTarget;
      if (
        scrollHeight - scrollTop - clientHeight >
        QUERY_PAGINATION_THRESHOLD_PX
      ) {
        bottomEdgeLatchedRef.current = false;
        return;
      }
      if (bottomEdgeLatchedRef.current) return;
      if (requestNextPage(phase)) {
        bottomEdgeLatchedRef.current = true;
      }
    },
    [phase, requestNextPage],
  );

  const handlePaginationRetry = useCallback(
    (event) => {
      event.preventDefault();
      event.stopPropagation();
      if (requestNextPage(phase, { retry: true })) {
        bottomEdgeLatchedRef.current = true;
      }
    },
    [phase, requestNextPage],
  );

  const inlinePrefix = useMemo(() => {
    const parts = [];
    if (partialField)
      parts.push({
        text: fieldMap[partialField]?.label || partialField,
        color: "primary.main",
      });
    if (partialOp) {
      parts.push({
        text: currentOpDef?.label || partialOp,
        color: "warning.main",
      });
    }
    return parts;
  }, [partialField, partialOp, fieldMap, currentOpDef]);

  // A fixedValues field's own read of its values, shown under the input: the
  // value list does not open while it has no options.
  const fixedValuesField =
    !isRangePhase && valueFieldDef?.fixedValues ? valueFieldDef : null;
  const fixedValuesStatus = !fixedValuesField
    ? null
    : fixedValuesField.valuesLoading
      ? { text: "Loading values…" }
      : fixedValuesField.valuesFailed
        ? {
            text: getFilterValueReadMessage("error", { fixedValues: true }),
            failed: true,
            retry:
              typeof fixedValuesField.onValuesRetry === "function"
                ? fixedValuesField.onValuesRetry
                : null,
          }
        : fixedValuesField.noValuesText
          ? { text: fixedValuesField.noValuesText }
          : options.length === 0
            ? { text: "No values found" }
            : null;

  const placeholder = isRangePhase
    ? ""
    : phase === "field"
      ? fieldLoading && filterFields.length === 0
        ? "loading fields..."
        : tokens.length
          ? "add filter..."
          : "type to filter — e.g. field → operator → value"
      : phase === "operator"
        ? "pick operator..."
        : valueLoading || fixedValuesField?.valuesLoading
          ? "loading values..."
          : allowsFreeTextValue
            ? "type or pick value..."
            : "pick value...";
  const paginationRetryAvailable =
    phase === "field"
      ? fieldLoadError &&
        hasMoreFields &&
        typeof onLoadMoreFields === "function"
      : phase === "value"
        ? valueLoadError &&
          hasMoreValues &&
          typeof onLoadMoreValues === "function"
        : false;

  // Shared chip/prefix render — used by both the Autocomplete renderInput
  // startAdornment and the range-phase Box below. Query filters are always
  // combined with AND on the server, so a static AND sits between chips
  // (unless the caller's design shows the tokens side by side).
  const tokenChips = tokens.map((token, idx) => (
    <React.Fragment key={idx}>
      {idx > 0 && showJoiner && (
        <Typography
          component="span"
          variant="s3"
          sx={{
            color: "text.secondary",
            fontWeight: 500,
            mx: 0.5,
            whiteSpace: "nowrap",
            userSelect: "none",
          }}
        >
          AND
        </Typography>
      )}
      <Chip
        label={`${fieldMap[token.field]?.label || token.field} ${opDefFor(token.field, token.operator)?.label || token.operator} ${[]
          .concat(token.value)
          // An enum's opaque values read as their labels, as in the picker.
          .map((v) => valueText(fieldMap[token.field], v))
          .join(" – ")}`}
        size="small"
        onClick={() => editToken(idx)}
        onDelete={() => handleDeleteToken(idx)}
        deleteIcon={<Iconify icon="solar:close-linear" width={11} />}
        sx={{
          mr: 0.25,
          bgcolor: (theme) => alpha(theme.palette.primary.main, 0.08),
          color: "primary.main",
          border: "1px solid",
          borderColor: (theme) => alpha(theme.palette.primary.main, 0.2),
          cursor: "pointer",
          "&:hover": {
            bgcolor: (theme) => alpha(theme.palette.primary.main, 0.16),
            borderColor: (theme) => alpha(theme.palette.primary.main, 0.4),
          },
          "& .MuiChip-deleteIcon": {
            color: "primary.main",
            "&:hover": { color: "primary.dark" },
          },
        }}
      />
    </React.Fragment>
  ));

  // Both roots below (the range editor and the token input) carry the block
  // marks, so session replay records neither the typed text nor the tokens.
  const replayProps = blockReplay ? replayBlockProps() : {};

  const prefixChips = inlinePrefix.map((p, i) => (
    <Box
      key={i}
      component="span"
      sx={{
        fontSize: 11,
        fontWeight: 600,
        color: p.color,
        mr: 0.5,
        whiteSpace: "nowrap",
      }}
    >
      {p.text}
    </Box>
  ));

  if (isRangePhase) {
    const rangeFieldSx = {
      flex: 1,
      minWidth: 100,
      "& .MuiOutlinedInput-root": { height: 28, fontSize: 11 },
      "& .MuiInputBase-input": { p: "4px 8px" },
    };
    const onRangeKeyDown = (e) => {
      if (e.key === "Enter" && rangeFrom !== "" && rangeTo !== "") {
        e.preventDefault();
        commitRange();
      }
      if (
        (e.key === "Backspace" || e.key === "Delete") &&
        e.target.value === ""
      ) {
        e.preventDefault();
        setPartialOp(null);
        setRangeFrom("");
        setRangeTo("");
      }
    };

    return (
      <Box
        {...replayProps}
        sx={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          gap: 0.5,
          width: "100%",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          px: 1.5,
          py: 0.5,
          minHeight: 40,
          "&:focus-within": { borderColor: "primary.main" },
        }}
      >
        {tokenChips}
        {prefixChips}
        <TextField
          size="small"
          type={rangeInputType}
          value={rangeFrom}
          error={rangeFromInvalid}
          onChange={(e) => setRangeFrom(e.target.value.trim())}
          placeholder="from"
          autoFocus
          onKeyDown={onRangeKeyDown}
          sx={rangeFieldSx}
          inputProps={isNumericRange ? { inputMode: "decimal" } : undefined}
        />
        <Box
          component="span"
          sx={{ fontSize: 11, color: "text.secondary", px: 0.25 }}
        >
          and
        </Box>
        <TextField
          size="small"
          type={rangeInputType}
          value={rangeTo}
          error={rangeToInvalid}
          onChange={(e) => setRangeTo(e.target.value.trim())}
          placeholder="to"
          onKeyDown={onRangeKeyDown}
          sx={rangeFieldSx}
          inputProps={isNumericRange ? { inputMode: "decimal" } : undefined}
        />
        <IconButton
          size="small"
          onClick={commitRange}
          disabled={
            rangeFrom === "" ||
            rangeTo === "" ||
            rangeFromInvalid ||
            rangeToInvalid
          }
        >
          <Iconify icon="solar:check-linear" width={14} />
        </IconButton>
      </Box>
    );
  }

  return (
    <Autocomplete
      {...replayProps}
      size="small"
      freeSolo={phase === "value" && !isRangePhase && allowsFreeTextValue}
      options={filtered}
      filterOptions={(availableOptions) => availableOptions}
      getOptionLabel={(o) => (typeof o === "string" ? o : o.label)}
      inputValue={inputValue}
      onInputChange={(_, v, reason) => {
        if (reason !== "reset") {
          if (v !== inputValue) {
            setPartialValueTypes([]);
            setPartialOriginalValue(undefined);
          }
          setInputValue(v);
          if (phase === "field") onFieldSearchChange?.(v);
          else if (phase === "value") onValueSearchChange?.(v, partialField);
        }
      }}
      onChange={handleSelect}
      open={
        !isRangePhase &&
        dropdownOpen &&
        focused &&
        (phase === "field" || filtered.length > 0 || hasStaticValueChoices)
      }
      noOptionsText={phase === "value" ? "No matching value" : undefined}
      onOpen={() => setDropdownOpen(true)}
      onClose={() => {
        setDropdownOpen(false);
        // A reopened list starts from its automatic highlight again.
        setUserHighlight(null);
      }}
      loading={phase === "field" ? fieldLoading : valueLoading}
      autoHighlight
      onHighlightChange={(_event, option, reason) => {
        // Only a highlight the user moved (keys, pointer or touch) counts;
        // the automatic first-option highlight does not.
        if (reason === "keyboard" || reason === "mouse" || reason === "touch") {
          setUserHighlight(option ?? null);
        }
      }}
      clearOnBlur={false}
      disableClearable
      value={null}
      ListboxProps={{
        "data-query-field-options-list": phase === "field" ? "" : undefined,
        "data-query-value-options-list": phase === "value" ? "" : undefined,
        onScroll: handleOptionsScroll,
      }}
      slotProps={{
        popper: { sx: { zIndex: 1500 } },
        paper: {
          sx: {
            fontSize: 11,
            mt: 0.5,
            borderRadius: "8px",
          },
        },
      }}
      renderOption={(props, option) => {
        const { key, ...rest } = props;
        const isField = option.type === "field";
        const isOperator = option.type === "operator";
        const isValue = option.type === "value";
        const fieldDef = isField ? fieldMap[option.id] : null;
        return (
          <Box
            component="li"
            key={key}
            {...rest}
            sx={{
              ...rest.sx,
              fontSize: 11,
              py: 0.5,
              px: 1.5,
              display: "flex",
              alignItems: "center",
              gap: 1,
            }}
          >
            {isField && (
              <Iconify
                icon={
                  fieldDef?.type === "enum"
                    ? "solar:list-linear"
                    : "solar:notes-linear"
                }
                width={13}
                sx={{ color: "text.disabled", flexShrink: 0 }}
              />
            )}
            {isOperator && (
              <Iconify
                icon="solar:code-linear"
                width={13}
                sx={{ color: "warning.main", flexShrink: 0 }}
              />
            )}
            {isValue && (
              <Iconify
                icon="solar:tag-linear"
                width={13}
                sx={{ color: "text.disabled", flexShrink: 0 }}
              />
            )}
            <Box
              sx={{
                flex: 1,
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
              }}
            >
              {option.label}
            </Box>
            {isField && (
              <Chip
                label={sentenceCase(
                  fieldDef?.category || fieldDef?.type || "text",
                )}
                size="small"
                variant="outlined"
                sx={{
                  flexShrink: 0,
                }}
              />
            )}
          </Box>
        );
      }}
      renderInput={(params) => (
        <TextField
          {...params}
          inputRef={inputRef}
          placeholder={placeholder}
          helperText={
            phase === "field" && fieldLoadError ? (
              "More fields could not be loaded. Retained matches remain available."
            ) : phase === "value" && valueLoadError ? (
              "More values could not be loaded. Loaded matches remain available."
            ) : fixedValuesStatus ? (
              <Box
                component="span"
                data-query-value-status=""
                sx={{ display: "inline-flex", alignItems: "center", gap: 1 }}
              >
                {fixedValuesStatus.text}
                {fixedValuesStatus.retry && (
                  <Button
                    size="small"
                    onMouseDown={(event) => event.preventDefault()}
                    onClick={() =>
                      void Promise.resolve(fixedValuesStatus.retry()).catch(
                        () => {},
                      )
                    }
                    sx={{ minWidth: "auto" }}
                  >
                    Retry
                  </Button>
                )}
              </Box>
            ) : undefined
          }
          FormHelperTextProps={
            (phase === "field" && fieldLoadError) ||
            (phase === "value" && valueLoadError)
              ? { role: "status" }
              : fixedValuesStatus
                ? {
                    role: "status",
                    ...(fixedValuesStatus.failed
                      ? { sx: { color: "warning.main" } }
                      : {}),
                  }
                : undefined
          }
          onFocus={() => {
            setFocused(true);
            setDropdownOpen(true);
          }}
          onBlur={() => setFocused(false)}
          onKeyDown={handleKeyDown}
          InputProps={{
            ...params.InputProps,
            startAdornment: (
              <>
                {tokenChips}
                {prefixChips}
              </>
            ),
            endAdornment: paginationRetryAvailable ? (
              <>
                <IconButton
                  size="small"
                  aria-label={`Retry loading ${phase === "field" ? "fields" : "values"}`}
                  onMouseDown={(event) => event.preventDefault()}
                  onClick={handlePaginationRetry}
                  disabled={
                    paginationRequestRef.current !== null ||
                    (phase === "field" ? fieldLoadingMore : valueLoadingMore)
                  }
                  sx={{ mr: 0.5 }}
                >
                  <Iconify icon="solar:refresh-linear" width={14} />
                </IconButton>
                {params.InputProps.endAdornment}
              </>
            ) : (phase === "field" && (fieldLoading || fieldLoadingMore)) ||
              (phase === "value" && (valueLoading || valueLoadingMore)) ? (
              <CircularProgress size={14} sx={{ mr: 1 }} />
            ) : (
              params.InputProps.endAdornment
            ),
            sx: {
              ...params.InputProps.sx,
              fontSize: 11,
              fontFamily: "monospace",
              flexWrap: "wrap",
              gap: 0.25,
            },
          }}
        />
      )}
    />
  );
});

QueryInput.propTypes = {
  filterFields: PropTypes.array.isRequired,
  fieldMap: PropTypes.object.isRequired,
  onApply: PropTypes.func.isRequired,
  initialTokens: PropTypes.array,
  valueOptions: PropTypes.array,
  valueLoading: PropTypes.bool,
  valueLoadingMore: PropTypes.bool,
  valueLoadError: PropTypes.bool,
  fieldLoading: PropTypes.bool,
  fieldLoadingMore: PropTypes.bool,
  fieldLoadError: PropTypes.bool,
  onFieldChange: PropTypes.func,
  onFieldSearchChange: PropTypes.func,
  onLoadMoreFields: PropTypes.func,
  onValueSearchChange: PropTypes.func,
  onLoadMoreValues: PropTypes.func,
  hasMoreFields: PropTypes.bool,
  hasMoreValues: PropTypes.bool,
  getOperators: PropTypes.func,
  blockReplay: PropTypes.bool,
  heldRowGroups: PropTypes.objectOf(PropTypes.string),
  resetKey: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  // A static AND between tokens (off where the design shows none).
  showJoiner: PropTypes.bool,
};

export { QueryInput };
export default QueryInput;
