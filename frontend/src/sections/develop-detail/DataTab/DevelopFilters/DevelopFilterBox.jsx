/* eslint-disable react-refresh/only-export-components */
/**
 * DevelopFilterBox — dataset row filter panel.
 *
 * Renders the LLMTracing `TraceFilterPanel` parameterised with dataset
 * columns (+ evaluation columns) and a dataset-column value picker. Filter
 * state is kept in `useDevelopFilterStore` in the legacy
 * `{columnId, filterConfig: {filterType, filterOp, filterValue}}` shape,
 * which is what the grid's API transformer expects. Translation to/from
 * TraceFilterPanel's `{field, fieldType, operator, value}` shape happens
 * inside this component only.
 */
import {
  Autocomplete,
  Box,
  Button,
  Checkbox,
  Chip,
  GlobalStyles,
  InputAdornment,
  TextField,
  Typography,
} from "@mui/material";
import { isDevelopEndpointOffered } from "src/sections/develop-detail/DataTab/dataAccessGate";
import { endpoints } from "src/utils/axios";
import { isEqual } from "lodash";
import PropTypes from "prop-types";
import React, { useCallback, useEffect, useMemo, useState } from "react";
import usePhone from "src/sections/common/ux/usePhone";
import Iconify from "src/components/iconify";
import TraceFilterPanel from "src/sections/projects/LLMTracing/TraceFilterPanel";
import FilterChips from "src/sections/projects/LLMTracing/FilterChips";
import { useParams } from "src/routes/hooks";
import { useSearchParams } from "react-router-dom";
import {
  useDatasetColumnConfig,
  useGetJsonColumnSchema,
} from "src/api/develop/develop-detail";
import { schemaPathOptions } from "src/sections/common/Values/PathInput";
import { dominantKind } from "src/sections/common/Values/inferSchema";
import { useDatasetColumnValues } from "src/hooks/useDashboards";
import { getRandomId } from "src/utils/utils";
import { isPrototypeMode } from "src/utils/prototype";
import {
  useDevelopFilterStore,
  useDevelopSelectedRowsStore,
} from "../../states";
import { useDevelopDetailContext } from "../../Context/DevelopDetailContext";
import { useAssignments, useTranslateInfo } from "src/api/develop/row-collab";
import CollabValueSelect from "./CollabValueSelect";
import ExpressionFilterTab from "./ExpressionFilterTab";
import { useGridExpressionDialog } from "src/sections/common/filters/ExpressionFilterButton";
import { isSurfaceShown } from "src/launch/launchSwitch";
import { useAsOfVersion } from "src/api/develop/dataset-versions";
import { generatedColumnIds } from "../Versions/snapshotFilters";
import { useSavedRowsShown } from "../Versions/versionedSource";
import {
  COLLAB_CATEGORY,
  collabChipValue,
  collabFieldProperties,
  collabFieldsServed,
} from "./collabFilterFields";
import {
  PATH_FIELD_SEPARATOR,
  transformFilter,
  validateFilter,
} from "./common";

import {
  DATA_TYPE_TO_PANEL_TYPE,
  panelFilterToStore,
  storeFilterToPanel as sharedStoreFilterToPanel,
  unwrapScalarValue,
} from "src/components/filter/storeFilterAdapter";

// W5 grid seam G4: the AI box posts /model-hub/ai-filter/, which no
// prototype handler answers, so prototype builds (and tests) leave it out.
// The one prototype flag is utils/prototype.
const PROTOTYPE_BUILD = isPrototypeMode() || import.meta.env.MODE === "test";
// HO D3: the live collaboration keys (assigned to, comments, language) are
// answered by the table read; they show with the assignments surface.

// Column data types the backend can filter on.
// Audio and other media are excluded intentionally.
const ALLOWED_DATA_TYPES = new Set([
  "text",
  "integer",
  "float",
  "boolean",
  "datetime",
  "array",
]);

// Preserve dataset-specific categories while sharing the canonical conversions.
export const storeFilterToPanel = (storeFilter, columnLookup) => {
  const panel = sharedStoreFilterToPanel(storeFilter, columnLookup);
  return {
    ...panel,
    fieldCategory:
      columnLookup[storeFilter.columnId]?.category ?? panel.fieldCategory,
  };
};
export { panelFilterToStore, unwrapScalarValue };

export const removeStoreFilterAt = (
  prev,
  storeIdx,
  createId = getRandomId,
) => {
  const next = (prev || []).filter((_, i) => i !== storeIdx);
  return next.length
    ? next
    : [
        {
          id: createId(),
          columnId: "",
          filterConfig: {
            filterType: "text",
            filterOp: "equals",
            filterValue: "",
          },
          _meta: { parentProperty: "" },
        },
      ];
};

const FREE_TEXT_NO_OPTIONS_TEXT = "No matching values. Type one to add it";

// The AI box's example: a plain sentence that fits a 390 px panel whole
// (a dotted JSON path ran past the box's edge on a phone). It names one of
// this dataset's own columns; this is the wording when none fits.
export const DATASET_FILTER_AI_PLACEHOLDER = "e.g. rows with an empty column";

const MAX_EXAMPLE_COLUMN = 28;

/**
 * The AI box's example built from this dataset's columns: "e.g. question is
 * empty" for its first own column whose name fits a phone's panel.
 */
export const datasetFilterAiPlaceholder = (properties) => {
  const column = (properties ?? []).find(
    (p) =>
      p?.category === "dataset" &&
      typeof p?.name === "string" &&
      p.name.trim() &&
      p.name.trim().length <= MAX_EXAMPLE_COLUMN,
  );
  return column
    ? `e.g. ${column.name.trim()} is empty`
    : DATASET_FILTER_AI_PLACEHOLDER;
};

// A value picker's width in a filter row: on a phone it takes the row's
// width (less the remove button), not a desktop column's fixed cap.
export const valuePickerSx = (phone, { minWidth, maxWidth }) =>
  phone
    ? { flex: "1 1 calc(100% - 32px)", minWidth: 0, maxWidth: "100%" }
    : { flex: 1, minWidth, maxWidth };

// At phone width the shared filter panel's condition rows stack: Column
// (with its remove button), then operator, then value, each the panel's full
// width, in a panel centred as a sheet. Mounted while the dataset grid is on
// a phone (not only while the panel is open, so the closing panel does not
// re-flow as it fades); the selectors reach only filter panels in a popover.
// The rows' layout belongs to TraceFilterPanel; this keeps it in the dataset
// panel.
const FILTER_PAPER =
  '.MuiPopover-paper:has([data-filter-panel-action="clear"])';
const FILTER_ROW = `${FILTER_PAPER} .MuiStack-root:has(> button[aria-label^="Remove condition"])`;
const PHONE_FILTER_PAPER_SX = {
  left: "12px !important",
  width: "calc(100vw - 24px)",
  maxWidth: "calc(100vw - 24px)",
};
export const PHONE_FILTER_ROW_STYLES = {
  // Basic, Query and Expression all use the same centred sheet.
  [FILTER_PAPER]: PHONE_FILTER_PAPER_SX,
  '.MuiPopover-paper:has([data-testid="filter-expression-tab"])':
    PHONE_FILTER_PAPER_SX,
  [FILTER_ROW]: { rowGap: "8px", columnGap: "4px", flexWrap: "wrap" },
  [`${FILTER_ROW} > *`]: {
    flex: "1 1 100%",
    minWidth: 0,
    maxWidth: "100%",
    order: 2,
  },
  [`${FILTER_ROW} > :first-child`]: {
    flexBasis: "calc(100% - 40px)",
    minHeight: 36,
    order: 0,
  },
  [`${FILTER_ROW} > button[aria-label^="Remove condition"]`]: {
    flex: "0 0 auto",
    width: 32,
    height: 32,
    marginLeft: 0,
    order: 1,
  },
  [`${FILTER_ROW} .MuiInputBase-root`]: { height: "auto", minHeight: 36 },
  [`${FILTER_ROW} > .MuiBox-root:empty`]: { display: "none" },
};

function normalizePickerValues(values) {
  const rawValues = Array.isArray(values) ? values : values ? [values] : [];
  const cleanValues = rawValues
    .map((item) => String(item ?? "").trim())
    .filter(Boolean);
  return Array.from(new Set(cleanValues));
}

// IT-R5 G5 P1: the panel stores a typed string as the list operator `in`
// (its picker can collect several values), so one value used to read
// `is one of e`. For the chip only, one value reads as `is` / `is not`;
// the stored predicate and the request keep the canonical list shape.
export const singleValueChip = (apiFilter) => {
  const op = apiFilter?.filter_config?.filter_op;
  const value = apiFilter?.filter_config?.filter_value;
  if ((op !== "in" && op !== "not_in") || !Array.isArray(value)) {
    return apiFilter;
  }
  if (value.length !== 1) return apiFilter;
  return {
    ...apiFilter,
    filter_config: {
      ...apiFilter.filter_config,
      filter_op: op === "in" ? "equals" : "not_equals",
      filter_value: value[0],
    },
  };
};

// Value picker for text & array columns — free-text entry with chips for array.
// For text: one string value. For array: multi-chip list (press Enter to add).
// Value picker for text & array columns. Suggestions come from the
// backend's `filter_values?source=dataset_column` endpoint, which
// returns distinct non-empty cell values for the (dataset, column)
// pair. For array/json columns the endpoint parses the JSON and
// returns element-level suggestions ("English" rather than the raw
// serialized `["English","French"]` blob), so the dropdown lines up
// with what the LLM/user actually reason about. freeSolo so users can
// still type a substring that doesn't appear in the suggestion set.
export const DatasetColumnValuePicker = ({
  fieldType,
  value,
  onChange,
  property,
  projectId, // TraceFilterPanel passes the scope id through this prop; for
  // datasets it's the dataset UUID (see DevelopFilterBox).
  freeSoloValues = false,
}) => {
  const phone = usePhone();
  // FA Path properties (R2 P6) suggest their enum values; no fetch. HO D3:
  // a Collaboration field picks one of the server's values by its label.
  const columnId = property?.path || property?.enumLabels ? null : property?.id;
  const {
    data: fetchedSuggestions = [],
    isLoading,
    isError,
    hasNextPage,
    fetchNextPage,
    isFetchingNextPage,
  } = useDatasetColumnValues({
    datasetId: projectId,
    columnId,
    enabled: Boolean(projectId && columnId),
  });
  const suggestions = property?.path
    ? property.enumValues ?? []
    : fetchedSuggestions;
  const [inputValue, setInputValue] = useState("");
  const stringValue = Array.isArray(value) ? value[0] || "" : value || "";
  const [stringInputValue, setStringInputValue] = useState(stringValue);
  useEffect(() => {
    setStringInputValue(stringValue);
  }, [stringValue]);
  if (property?.enumLabels)
    return (
      <Box
        data-dataset-filter-value=""
        sx={{
          ...valuePickerSx(phone, { minWidth: 160, maxWidth: 260 }),
          "& > .MuiBox-root": { minWidth: 0, maxWidth: "100%" },
        }}
      >
        <CollabValueSelect
          value={value}
          onChange={onChange}
          property={property}
        />
      </Box>
    );
  const loadMoreControl = hasNextPage ? (
    <Button
      size="small"
      variant="text"
      disabled={isFetchingNextPage}
      onClick={() => fetchNextPage()}
      sx={{ alignSelf: "flex-start", minWidth: 0, px: 0.5, mt: 0.25 }}
    >
      {isFetchingNextPage ? "Loading more values…" : "Load more values"}
    </Button>
  ) : null;

  // A list with several values (e.g. an Ask AI "A or B" answer) needs the
  // multi-value editor even on a scalar column, or all but the first are lost.
  if (
    fieldType === "array" ||
    freeSoloValues ||
    (Array.isArray(value) && value.length > 1)
  ) {
    const arrVal = normalizePickerValues(value);
    const suggestionValues = normalizePickerValues(suggestions);
    const customInputValue = inputValue.trim();
    const showCustomOption = Boolean(
      freeSoloValues &&
        customInputValue &&
        !suggestionValues.some(
          (suggestion) =>
            suggestion.toLowerCase() === customInputValue.toLowerCase(),
        ),
    );
    const optionsWithCustom = showCustomOption
      ? [...suggestionValues, customInputValue]
      : suggestionValues;
    const commitInputValue = (rawInput) => {
      const typedValues = String(rawInput || "")
        .split(",")
        .map((item) => item.trim())
        .filter(Boolean);
      if (!typedValues.length) return false;
      onChange(Array.from(new Set([...arrVal, ...typedValues])));
      setInputValue("");
      return true;
    };

    return (
      <Box
        data-dataset-filter-value=""
        sx={valuePickerSx(phone, { minWidth: 160, maxWidth: 320 })}
      >
        <Autocomplete
          multiple
          freeSolo
          size="small"
          disableCloseOnSelect
          options={optionsWithCustom}
          value={arrVal}
          inputValue={inputValue}
          onInputChange={(_, newInputValue, reason) => {
            if (reason === "reset") return;
            if (newInputValue.includes(",")) {
              commitInputValue(newInputValue);
              return;
            }
            setInputValue(newInputValue);
          }}
          onChange={(_, newVal) => {
            onChange(normalizePickerValues(newVal));
          }}
          loading={isLoading}
          noOptionsText={
            isError
              ? "Suggestions unavailable. Enter an exact value."
              : freeSoloValues
                ? FREE_TEXT_NO_OPTIONS_TEXT
                : undefined
          }
          getOptionLabel={(option) => String(option ?? "")}
          isOptionEqualToValue={(option, selectedValue) =>
            String(option ?? "") === String(selectedValue ?? "")
          }
          sx={{ width: "100%" }}
          renderOption={(props, option, { selected }) => {
            const optionValue = String(option ?? "");
            const isCustomOption =
              showCustomOption &&
              optionValue.toLowerCase() === customInputValue.toLowerCase();
            return (
              <Box
                component="li"
                {...props}
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 1,
                  px: 1.5,
                  py: 0.75,
                }}
              >
                <Checkbox size="small" checked={selected} sx={{ p: 0 }} />
                {isCustomOption ? (
                  <Typography sx={{ fontSize: 11 }}>
                    + Specify: <strong>{customInputValue}</strong>
                  </Typography>
                ) : (
                  <Typography noWrap sx={{ fontSize: 11 }}>
                    {optionValue}
                  </Typography>
                )}
              </Box>
            );
          }}
          renderTags={(tagValue, getTagProps) =>
            tagValue.map((option, index) => (
              <Chip
                size="small"
                label={option}
                {...getTagProps({ index })}
                key={option}
                deleteIcon={<Iconify icon="solar:close-linear" width={11} />}
                sx={{
                  maxWidth: 100,
                  "& .MuiChip-label": { px: 0.5 },
                }}
              />
            ))
          }
          renderInput={(params) => (
            <TextField
              {...params}
              placeholder={arrVal.length ? "" : "Select values..."}
              error={isError}
              helperText={
                isError
                  ? "Suggestions unavailable; typed values still work."
                  : freeSoloValues
                    ? "Select one or more values (multi-select)"
                    : ""
              }
              onKeyDown={(event) => {
                if (
                  (event.key === "Enter" || event.key === ",") &&
                  inputValue.trim()
                ) {
                  event.preventDefault();
                  event.stopPropagation();
                  commitInputValue(inputValue);
                }
              }}
              onBlur={() => commitInputValue(inputValue)}
              InputProps={{
                ...params.InputProps,
                sx: { fontSize: 11, minHeight: 28, py: 0 },
              }}
            />
          )}
        />
        {loadMoreControl}
      </Box>
    );
  }

  // string / fallback — single text value with suggestion dropdown. Keep the
  // text field's draft separate from the selected Autocomplete value: updating
  // the row on every keystroke makes MUI replay the controlled value and can
  // leave only the last character in the filter. Enter and blur are the commit
  // points for an exact value; choosing a suggestion still commits immediately.
  const strVal = stringValue;
  const commitTypedValue = () => {
    if (stringInputValue !== strVal) onChange(stringInputValue);
  };
  return (
    <Box
      data-dataset-filter-value=""
      sx={valuePickerSx(phone, { minWidth: 140, maxWidth: 240 })}
    >
      <Autocomplete
        freeSolo
        size="small"
        options={suggestions}
        value={strVal}
        inputValue={stringInputValue}
        onInputChange={(_, newVal) => setStringInputValue(newVal || "")}
        onChange={(_, newVal) => {
          const nextValue =
            typeof newVal === "string"
              ? newVal
              : newVal == null
                ? ""
                : String(newVal);
          setStringInputValue(nextValue);
          onChange(nextValue);
        }}
        loading={isLoading}
        noOptionsText={
          isError ? "Suggestions unavailable. Enter an exact value." : undefined
        }
        sx={{ width: "100%" }}
        renderInput={(params) => (
          <TextField
            {...params}
            placeholder="Value"
            error={isError}
            helperText={
              isError ? "Suggestions unavailable; typed values still work." : ""
            }
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                event.preventDefault();
                event.stopPropagation();
                commitTypedValue();
              }
            }}
            onBlur={commitTypedValue}
            InputProps={{
              ...params.InputProps,
              sx: { fontSize: 11, height: 28 },
              startAdornment: (
                <InputAdornment position="start" sx={{ mr: 0.5 }}>
                  <Iconify
                    icon="solar:pen-linear"
                    width={11}
                    sx={{ color: "text.disabled" }}
                  />
                </InputAdornment>
              ),
            }}
          />
        )}
      />
      {loadMoreControl}
    </Box>
  );
};

export const buildProperties = (allColumns) => {
  if (!Array.isArray(allColumns)) return [];
  return allColumns
    .map((column) => {
      const colData = column?.col;
      const dataType = colData?.data_type;
      if (!ALLOWED_DATA_TYPES.has(dataType)) return null;
      const panelType = DATA_TYPE_TO_PANEL_TYPE[dataType] || "string";
      const originType = colData?.origin_type;
      const isEval =
        originType === "evaluation" || originType === "evaluation_reason";
      // Dataset-column registry identity is the immutable column UUID. AG Grid
      // currently uses the same UUID as `field`, but prefer the catalog's
      // canonical `col.id` so a display/accessor alias can never leak into
      // property lookup, persisted filter state, or filter_values requests.
      const columnId = colData?.id || column.field;
      return {
        id: columnId,
        registryId: `dataset_column:${columnId}`,
        name: column.headerName || colData?.name || colData?.id,
        type: panelType,
        category: isEval ? "evaluation" : "dataset",
        originType,
        panelType,
      };
    })
    .filter(Boolean);
};

const PATH_PANEL_TYPE = { number: "number", boolean: "boolean" };
const MAX_PATHS_PER_COLUMN = 40;

/**
 * Filter fields for typed JSON paths (R2-SPEC P6 §3.3), from the
 * json-schema's `paths[]`: `metadata.customer.tier` (string),
 * `expected.citations[0].page` (number), `conversation[*].tool_calls[*]
 * .function.name` (any of a list → `contains`). Field id
 * `<columnId>::<path>`; the API filter carries `filter_config.path`.
 */
export const buildPathProperties = (schemas) => {
  const out = [];
  const perColumn = new Map();
  Object.entries(schemas ?? {}).forEach(([columnId, entry]) => {
    schemaPathOptions({ [columnId]: entry }).forEach((p) => {
      const kind = dominantKind(p.kinds);
      if (kind === "object" || kind === "null") return;
      const n = perColumn.get(columnId) ?? 0;
      if (n >= MAX_PATHS_PER_COLUMN) return;
      perColumn.set(columnId, n + 1);
      const multi = p.rel.includes("[*]") || kind === "array";
      const panelType = multi ? "array" : PATH_PANEL_TYPE[kind] ?? "string";
      out.push({
        id: `${columnId}${PATH_FIELD_SEPARATOR}${p.rel}`,
        name: p.path,
        type: panelType,
        category: "dataset",
        originType: "OTHERS",
        panelType,
        path: p.rel,
        enumValues: p.enum_values ?? [],
      });
    });
  });
  return out;
};

export const DEVELOP_FILTER_CATEGORIES = [
  { key: "all", label: "All", icon: "solar:widget-4-linear" },
  { key: "dataset", label: "Dataset", icon: "solar:table-linear" },
  { key: "evaluation", label: "Evals", icon: "solar:check-circle-linear" },
];

const RESERVED_CATEGORIES = new Set(["all", "evaluation", "system"]);

/** The panel's category for a dataset column: its own name (IT-R1 G5 P9). */
const columnCategory = (name) => {
  const key = String(name ?? "").trim();
  if (!key) return "dataset";
  return RESERVED_CATEGORIES.has(key.toLowerCase()) ? `${key} column` : key;
};

/**
 * IT-R1 G5 P9: properties grouped by column. Each dataset column and its
 * typed paths share one category named after the column (`conversation`,
 * `expected`, `metadata` …), so the sidebar lists columns and the item tag
 * names the column instead of repeating `Dataset` 70 times. Each column is
 * followed by its own paths. Evals stay `evaluation`. Pure.
 */
export function groupPropertiesByColumn(
  columnProps,
  pathProps,
  columnNames = {},
) {
  const byColumn = new Map();
  (pathProps ?? []).forEach((p) => {
    const colId = String(p.id).split(PATH_FIELD_SEPARATOR)[0];
    if (!byColumn.has(colId)) byColumn.set(colId, []);
    byColumn.get(colId).push(p);
  });
  const out = [];
  const used = new Set();
  // Plain columns (no nested paths) share one `columns` group; a column with
  // paths is its own group, the column first, then its paths.
  (columnProps ?? []).forEach((c) => {
    const paths = byColumn.get(c.id) ?? [];
    const cat =
      c.category === "evaluation"
        ? "evaluation"
        : paths.length
          ? columnCategory(c.name)
          : "columns";
    out.push({ ...c, category: cat });
    paths.forEach((p) => {
      out.push({ ...p, category: cat });
      used.add(p.id);
    });
  });
  // Paths of json / conversation columns (not filterable as a whole).
  byColumn.forEach((paths, colId) => {
    const left = paths.filter((p) => !used.has(p.id));
    if (!left.length) return;
    const cat = columnCategory(
      columnNames[colId] ?? left[0].name.split(".")[0],
    );
    left.forEach((p) => out.push({ ...p, category: cat }));
  });
  return out;
}

/** Sidebar: All, one entry per column (grid order), Evals. Pure. */
export function columnCategories(properties) {
  const keys = [];
  (properties ?? []).forEach((p) => {
    if (p.category && p.category !== "evaluation" && !keys.includes(p.category))
      keys.push(p.category);
  });
  const hasEvals = (properties ?? []).some((p) => p.category === "evaluation");
  return [
    DEVELOP_FILTER_CATEGORIES[0],
    ...keys.map((k) =>
      k === "columns"
        ? { key: k, label: "Columns", icon: "solar:table-linear" }
        : { key: k, label: k, icon: "solar:braces-linear" },
    ),
    ...(hasEvals ? [DEVELOP_FILTER_CATEGORIES[2]] : []),
  ];
}

const DevelopFilterBox = () => {
  const phone = usePhone();
  const {
    isDevelopFilterOpen,
    setDevelopFilterOpen,
    filters,
    setFilters,
    resetFilters,
  } = useDevelopFilterStore();
  const { dataset } = useParams();
  const { gridApi } = useDevelopDetailContext();
  // One way in to filtering: the expression filter is the Filter panel's
  // Expression mode (no separate toolbar button); its dialog sits outside
  // the panel so the panel can close while it is open.
  const expression = useGridExpressionDialog(dataset);
  // No live row read while a `?version=` link resolves or is unavailable
  // (N1 is read only for a version link).
  const [searchParams] = useSearchParams();
  const { liveRowsHeld } = useAsOfVersion(dataset, {
    enabled:
      Boolean(dataset) &&
      searchParams.has("version") &&
      isDevelopEndpointOffered(endpoints?.develop?.versions?.list),
  });

  // Saved rows hold data columns only: offer nothing else to filter by.
  const savedRowsShown = useSavedRowsShown(
    dataset,
    searchParams.get("version"),
  );
  const expressionShown =
    !liveRowsHeld &&
    !savedRowsShown &&
    isSurfaceShown("dataset.filtersSystem.expressions") &&
    expression.available;
  const allColumns = useDatasetColumnConfig(dataset, false, !liveRowsHeld);

  const { data: jsonSchemas } = useGetJsonColumnSchema(dataset);
  const collabOpts = { enabled: collabFieldsServed() && Boolean(dataset) };
  const { data: assignmentsRead } = useAssignments(dataset, {}, collabOpts);
  const { data: translateRead } = useTranslateInfo(
    dataset,
    undefined,
    collabOpts,
  );
  const collabProps = useMemo(
    () =>
      collabFieldsServed() && !savedRowsShown
        ? collabFieldProperties({
            assignments: assignmentsRead,
            translate: translateRead,
          })
        : [],
    [assignmentsRead, translateRead, savedRowsShown],
  );
  const hiddenColumnIds = useMemo(
    () =>
      savedRowsShown
        ? generatedColumnIds((allColumns ?? []).map((c) => c?.col))
        : new Set(),
    [allColumns, savedRowsShown],
  );
  const datasetProperties = useMemo(
    () =>
      buildProperties(allColumns).filter((p) => !hiddenColumnIds.has(p.id)),
    [allColumns, hiddenColumnIds],
  );
  const properties = useMemo(() => {
    // A column made from a path (`Column from path…`) wins over the path.
    const names = new Set(datasetProperties.map((p) => p.name));
    const columnNames = Object.fromEntries(
      (allColumns ?? []).map((c) => [
        c?.col?.id ?? c?.field,
        c?.col?.name ?? c?.headerName,
      ]),
    );
    return [
      ...groupPropertiesByColumn(
        datasetProperties,
        buildPathProperties(jsonSchemas).filter(
          (p) =>
            !names.has(p.name) &&
            !hiddenColumnIds.has(p.id.split(PATH_FIELD_SEPARATOR)[0]),
        ),
        columnNames,
      ),
      ...collabProps,
    ];
  }, [
    allColumns,
    datasetProperties,
    jsonSchemas,
    collabProps,
    hiddenColumnIds,
  ]);
  const aiPlaceholder = datasetFilterAiPlaceholder(datasetProperties);
  const categories = useMemo(
    () =>
      columnCategories(properties).map((c) =>
        c.key === COLLAB_CATEGORY.key ? COLLAB_CATEGORY : c,
      ),
    [properties],
  );

  const columnLookup = useMemo(() => {
    const m = {};
    for (const p of properties) m[p.id] = p;
    return m;
  }, [properties]);

  // Separate lookup for chip labels — includes every column regardless of
  // data_type so we can still show a proper `display_name` for filters on
  // eval / eval_reason / otherwise-disallowed columns. Filter panel keeps
  // using `columnLookup` (which is restricted to filterable types).
  const labelLookup = useMemo(() => {
    const m = {};
    if (Array.isArray(allColumns)) {
      for (const column of allColumns) {
        const colData = column?.col;
        const id = colData?.id || column.field;
        if (!id) continue;
        m[id] = column.headerName || colData?.name || colData?.id;
      }
    }
    return m;
  }, [allColumns]);

  const [anchorEl, setAnchorEl] = useState(null);

  useEffect(() => {
    if (isDevelopFilterOpen) {
      const el = document.querySelector("[data-develop-filter-anchor]");
      setAnchorEl(el || document.body);
    } else {
      setAnchorEl(null);
    }
  }, [isDevelopFilterOpen, phone]);

  const panelCurrentFilters = useMemo(
    () =>
      filters
        .filter((f) => f.columnId)
        .map((f) => storeFilterToPanel(f, columnLookup)),
    [filters, columnLookup],
  );

  const handleClose = useCallback(() => {
    setDevelopFilterOpen(false);
  }, [setDevelopFilterOpen]);

  // Valid filters in snake_case API shape for chip display. Inject the
  // column's human-readable name as `display_name` so FilterChips renders
  // "language is English" instead of mangling the UUID column_id via
  // _.startCase. Uses `labelLookup` (all columns, not restricted to
  // filterable data_types) so eval/reason chips also get a real label.
  // Falls back to any `display_name` already on the filter (written when
  // the filter was created) so a brief refetch window, a deleted column,
  // or a column hidden after save doesn't flash the fallback label.
  const chipFilters = useMemo(
    () =>
      filters.filter(validateFilter).map((storeFilter) => {
        const f = collabChipValue(
          singleValueChip(transformFilter(storeFilter)),
          collabProps,
        );
        return {
          ...f,
          display_name: f.filter_config?.path
            ? columnLookup?.[storeFilter.columnId]?.name ?? f.display_name
            : labelLookup?.[f?.column_id] ??
              columnLookup?.[f?.column_id]?.name ??
              f.display_name,
        };
      }),
    [filters, columnLookup, labelLookup, collabProps],
  );

  // Map a chip-list index back to the corresponding index in the store's
  // `filters` array (which may also contain invalid/empty rows).
  const validFilterIndices = useMemo(() => {
    const out = [];
    filters.forEach((f, i) => {
      if (validateFilter(f)) out.push(i);
    });
    return out;
  }, [filters]);

  const clearSelectionForFilterChange = useCallback(() => {
    if (!useDevelopSelectedRowsStore?.getState?.()?.selectAll) return;
    const api = gridApi?.current;
    if (api && !api.isDestroyed?.()) {
      api.setServerSideSelectionState?.({ selectAll: false, toggledNodes: [] });
      api.deselectAll?.();
    }
    useDevelopSelectedRowsStore?.setState?.({
      selectAll: false,
      toggledNodes: [],
    });
  }, [gridApi]);

  const handleRemoveChip = useCallback(
    (chipIdx) => {
      const storeIdx = validFilterIndices[chipIdx];
      if (storeIdx === undefined) return;
      clearSelectionForFilterChange();
      setFilters((prev) => removeStoreFilterAt(prev, storeIdx));
      if (gridApi?.current?.onFilterChanged) {
        gridApi.current.onFilterChanged();
      }
    },
    [validFilterIndices, clearSelectionForFilterChange, setFilters, gridApi],
  );

  const handleClearChips = useCallback(() => {
    if (validFilterIndices.length > 0) {
      clearSelectionForFilterChange();
    }
    resetFilters();
    if (gridApi?.current?.onFilterChanged) {
      gridApi.current.onFilterChanged();
    }
  }, [
    validFilterIndices.length,
    clearSelectionForFilterChange,
    resetFilters,
    gridApi,
  ]);

  const handleApply = useCallback(
    (newPanelFilters) => {
      const next = (newPanelFilters || []).map(panelFilterToStore);
      const safeNext = next.length
        ? next
        : [
            {
              id: getRandomId(),
              columnId: "",
              filterConfig: {
                filterType: "text",
                filterOp: "equals",
                filterValue: "",
              },
              _meta: { parentProperty: "" },
            },
          ];

      const oldValid = filters.filter(validateFilter).map(transformFilter);
      const newValid = safeNext.filter(validateFilter).map(transformFilter);
      const changed = !isEqual(oldValid, newValid);
      if (changed) {
        clearSelectionForFilterChange();
      }
      setFilters(() => safeNext);
      if (changed && gridApi?.current?.onFilterChanged) {
        gridApi.current.onFilterChanged();
      }
    },
    [filters, clearSelectionForFilterChange, setFilters, gridApi],
  );

  return (
    <>
      {phone && <GlobalStyles styles={PHONE_FILTER_ROW_STYLES} />}
      <FilterChips
        extraFilters={chipFilters}
        onRemoveFilter={handleRemoveChip}
        onClearAll={handleClearChips}
        onAddFilter={() => setDevelopFilterOpen(true)}
        onChipClick={() => setDevelopFilterOpen(true)}
      />
      <TraceFilterPanel
        anchorEl={anchorEl}
        open={isDevelopFilterOpen && Boolean(anchorEl)}
        onClose={handleClose}
        currentFilters={panelCurrentFilters}
        onApply={handleApply}
        properties={properties}
        ValuePickerOverride={DatasetColumnValuePicker}
        // `projectId` is TraceFilterPanel's generic "scope id" prop. For
        // datasets we thread the dataset UUID through here so:
        //   (1) DatasetColumnValuePicker can fetch per-column values
        //   (2) handleAiFilter fires smart mode (`projectId && smart`) and
        //       the backend runs the agent with per-column value grounding.
        projectId={dataset}
        source="dataset"
        // W5 grid seam G4: absent in prototype builds (see PROTOTYPE_BUILD).
        showAi={!PROTOTYPE_BUILD}
        showQueryTab
        expressionTab={
          expressionShown ? (
            <ExpressionFilterTab
              expr={expression.expr}
              onEdit={() => {
                setDevelopFilterOpen(false);
                expression.openDialog();
              }}
              onRemove={() => expression.setExpression(null)}
            />
          ) : null
        }
        initialTab={expressionShown && expression.expr ? "expression" : null}
        aiPlaceholder={aiPlaceholder}
        closeOnApply
        categories={categories}
        panelWidth={560}
      />
      {expressionShown && expression.dialog}
    </>
  );
};

DevelopFilterBox.propTypes = {};

DatasetColumnValuePicker.propTypes = {
  fieldType: PropTypes.string,
  value: PropTypes.any,
  onChange: PropTypes.func.isRequired,
  property: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string,
    path: PropTypes.string,
    enumValues: PropTypes.array,
    enumLabels: PropTypes.object,
  }),
  projectId: PropTypes.string,
  freeSoloValues: PropTypes.bool,
};

export default DevelopFilterBox;
