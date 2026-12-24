import { completeAgMenuCheckedState } from "src/sections/common/ux/oneview/headerMenuItems";
import CustomDevelopDetailColumn from "src/sections/common/CustomDevelopDetailColumn";
import { parseCellValue } from "src/utils/agUtils";
import {
  AGGridCellDataType,
  DevelopDataBlockedChangeDataType,
} from "src/utils/constant";
import CustomCellRender from "src/sections/common/DevelopCellRenderer/CustomCellRender";
import CustomDevelopGroupCellHeader from "src/sections/common/DevelopCellRenderer/CustomDevelopGroupCellHeader";
import { statusColors } from "src/utils/runStatus";
import {
  reorderMenuList,
  setMenuIcons,
} from "src/utils/MenuIconSet/setMeniIcons";
import { menuIcons } from "src/utils/MenuIconSet/svgIcons";
import {
  useAddColumnApiCallStore,
  useAddEvaluationFeebackStore,
  useConditionalNodeStore,
  useExtractEntitiesStore,
  useDeleteColumnStore,
  useEditCellStore,
  useEditColumnNameStore,
  useEditColumnTypeStore,
  useImprovePromptStore,
  useRetrievalStore,
  useRunEvaluationStore,
  useRunPromptStore,
  useShowSummaryStore,
  useExtractJsonKeyStore,
  useClassificationStore,
} from "../states";
import {
  CODE_COLUMNS_DISABLED_REASON,
  isCodeColumn,
} from "../AddColumn/ExecuteCode/codeDisabled";
import axios, { endpoints } from "src/utils/axios";
import logger from "src/utils/logger";
import { format } from "date-fns";
import { StatusTypes } from "src/sections/common/DevelopCellRenderer/CellRenderers/cellRendererHelper";
import { enqueueSnackbar } from "notistack";
import { cellIndex, useChangeSetStore } from "./Versions/changeSetStore";
import { refusalSentence, replacesPendingCell } from "./Versions/classicWrites";
import {
  MEDIA_TYPES,
  numberCellEdit,
  versionedCellEdit,
} from "./Versions/versionedCellEdit";
import { gridWritesClassic } from "src/sections/develop/realBackendCaps";
import { usesClassicDatasetWrites } from "./dataAccessGate";
import {
  columnWidthFor,
  ROLE_LABEL,
  USER_ROLES,
} from "./DataGrid/dataGridView";
import { saveColumnRole } from "./DataGrid/columnRole";
import { datatypeColumnMenuItems } from "src/sections/common/Values/columnMenuItems";
import EmptyColumnHeader from "./DataGrid/EmptyColumnHeader";
import { cellWriteDisplay } from "./cellWriteDisplay";

const STATUS = {
  PASSED: "Passed",
  FAILED: "Failed",
};

const DEFAULT_MIN_WIDTH = 300;
const EMPTY_COLUMN_THRESHOLD = 0.8;
// Wide enough for a readable header (layout #5): name + `229 of 248 empty`.
const EMPTY_COLUMN_WIDTH = 132;
const EXPANDED_EMPTY_COLUMN_WIDTH = 240;

export const isMostlyEmptyColumn = (column) => {
  const total = Number(column?.stats?.total);
  const empty = Number(column?.stats?.empty_count);
  return total > 0 && empty / total >= EMPTY_COLUMN_THRESHOLD;
};

const NonEditableColumns = [
  "run_prompt",
  "evaluation",
  "optimization",
  "annotation_label",
  "retrieval",
  "extracted_entities",
  "extracted_json",
  "python_code",
  "classification",
  "api_call",
  "conditional",
  "evaluation_reason",
];

export const getTypeDefinitions = () => {
  return {
    json: {
      // A custom type names the type it extends; without it AG Grid logs
      // warning #45 ("The data type definition undefined does not exist").
      extendsDataType: "object",
      baseDataType: "object",
      valueParser: (params) => {
        try {
          return JSON.parse(params.newValue);
        } catch {
          return params.newValue;
        }
      },
      valueFormatter: (params) => {
        try {
          return JSON.stringify(params.value, null, 2);
        } catch {
          return params.value;
        }
      },
    },
  };
};
export const parseDate = (value) => {
  if (!value) return null;
  if (value instanceof Date) return isNaN(value.getTime()) ? null : value;

  const str = String(value).trim();

  // Month name mapping
  const monthNames = {
    jan: 0,
    january: 0,
    feb: 1,
    february: 1,
    mar: 2,
    march: 2,
    apr: 3,
    april: 3,
    may: 4,
    jun: 5,
    june: 5,
    jul: 6,
    july: 6,
    aug: 7,
    august: 7,
    sep: 8,
    september: 8,
    oct: 9,
    october: 9,
    nov: 10,
    november: 10,
    dec: 11,
    december: 11,
  };

  let match;

  // Helper: Parse time component if present
  const parseTime = (timeStr) => {
    if (!timeStr) return { hh: 0, mm: 0, ss: 0 };
    const timeParts = timeStr.match(/(\d{1,2}):(\d{2})(?::(\d{2}))?/);
    if (!timeParts) return { hh: 0, mm: 0, ss: 0 };
    return {
      hh: parseInt(timeParts[1], 10),
      mm: parseInt(timeParts[2], 10),
      ss: timeParts[3] ? parseInt(timeParts[3], 10) : 0,
    };
  };

  // ISO format: YYYY-MM-DD with optional time
  match = str.match(/^(\d{4})-(\d{2})-(\d{2})(?:[T\s](.+))?$/);
  if (match) {
    const [, y, m, d, timeStr] = match;
    const { hh, mm, ss } = parseTime(timeStr);
    return new Date(y, m - 1, d, hh, mm, ss);
  }

  // YYYY.MM.DD with optional time
  match = str.match(/^(\d{4})\.(\d{2})\.(\d{2})(?:\s+(.+))?$/);
  if (match) {
    const [, y, m, d, timeStr] = match;
    const { hh, mm, ss } = parseTime(timeStr);
    return new Date(y, m - 1, d, hh, mm, ss);
  }

  // YYYYMMDD format (compact) - no time support for this format
  match = str.match(/^(\d{4})(\d{2})(\d{2})$/);
  if (match) {
    const [, y, m, d] = match;
    return new Date(y, m - 1, d);
  }

  // DD-MM-YYYY or MM-DD-YYYY with optional time
  match = str.match(/^(\d{1,2})-(\d{1,2})-(\d{4})(?:\s+(.+))?$/);
  if (match) {
    const [, part1, part2, year, timeStr] = match;
    const { hh, mm, ss } = parseTime(timeStr);
    const num1 = parseInt(part1, 10);
    const num2 = parseInt(part2, 10);

    if (num1 > 12) return new Date(year, num2 - 1, num1, hh, mm, ss);
    if (num2 > 12) return new Date(year, num1 - 1, num2, hh, mm, ss);
    return new Date(year, num2 - 1, num1, hh, mm, ss);
  }

  // DD.MM.YYYY or MM.DD.YYYY with optional time
  match = str.match(/^(\d{1,2})\.(\d{1,2})\.(\d{2,4})(?:\s+(.+))?$/);
  if (match) {
    const [, part1, part2, year, timeStr] = match;
    const fullYear =
      year.length === 2
        ? parseInt(year) > 50
          ? `19${year}`
          : `20${year}`
        : year;
    const { hh, mm, ss } = parseTime(timeStr);
    const num1 = parseInt(part1, 10);
    const num2 = parseInt(part2, 10);

    if (num1 > 12) return new Date(fullYear, num2 - 1, num1, hh, mm, ss);
    if (num2 > 12) return new Date(fullYear, num1 - 1, num2, hh, mm, ss);
    return new Date(fullYear, num2 - 1, num1, hh, mm, ss);
  }

  // DD/MM/YYYY or MM/DD/YYYY with optional time
  match = str.match(/^(\d{1,2})\/(\d{1,2})\/(\d{2,4})(?:\s+(.+))?$/);
  if (match) {
    const [, part1, part2, year, timeStr] = match;
    const fullYear =
      year.length === 2
        ? parseInt(year) > 50
          ? `19${year}`
          : `20${year}`
        : year;
    const { hh, mm, ss } = parseTime(timeStr);
    const num1 = parseInt(part1, 10);
    const num2 = parseInt(part2, 10);

    if (num1 > 12) return new Date(fullYear, num2 - 1, num1, hh, mm, ss);
    if (num2 > 12) return new Date(fullYear, num1 - 1, num2, hh, mm, ss);
    return new Date(fullYear, num2 - 1, num1, hh, mm, ss);
  }

  // DD-MM-YY with optional time
  match = str.match(/^(\d{1,2})-(\d{1,2})-(\d{2})(?:\s+(.+))?$/);
  if (match) {
    const [, part1, part2, year, timeStr] = match;
    const fullYear = parseInt(year) > 50 ? `19${year}` : `20${year}`;
    const { hh, mm, ss } = parseTime(timeStr);
    const num1 = parseInt(part1, 10);
    const num2 = parseInt(part2, 10);

    if (num1 > 12) return new Date(fullYear, num2 - 1, num1, hh, mm, ss);
    if (num2 > 12) return new Date(fullYear, num1 - 1, num2, hh, mm, ss);
    return new Date(fullYear, num2 - 1, num1, hh, mm, ss);
  }

  // DDth/st/nd/rd MonthName YYYY (e.g., "22th November 1979", "11th August 1989")
  match = str.match(/^(\d{1,2})(?:st|nd|rd|th)\s+([a-z]+)\s+(\d{4})$/i);
  if (match) {
    const [, day, monthName, year] = match;
    const month = monthNames[monthName.toLowerCase()];
    if (month !== undefined) {
      return new Date(year, month, day);
    }
  }

  // DD-MonthName-YYYY (e.g., "27-Jul-1978", "02-Sep-1997")
  match = str.match(/^(\d{1,2})-([a-z]{3,})-(\d{4})$/i);
  if (match) {
    const [, day, monthName, year] = match;
    const month = monthNames[monthName.toLowerCase()];
    if (month !== undefined) {
      return new Date(year, month, day);
    }
  }

  // DD MonthName YYYY (e.g., "12 November 1990", "30 April 1963")
  match = str.match(/^(\d{1,2})\s+([a-z]+)\s+(\d{4})$/i);
  if (match) {
    const [, day, monthName, year] = match;
    const month = monthNames[monthName.toLowerCase()];
    if (month !== undefined) {
      return new Date(year, month, day);
    }
  }

  // Try native Date.parse as fallback
  const parsed = Date.parse(str);
  if (!isNaN(parsed)) return new Date(parsed);

  // Last resort: new Date() constructor
  const date = new Date(str);
  return isNaN(date.getTime()) ? null : date;
};

const onConfigureDynamicColumn = (column) => {
  if (column.originType === "api_call") {
    useAddColumnApiCallStore.setState({
      openAddColumnApiCall: {
        editId: column.id,
      },
    });
  } else if (column.originType === "vector_db") {
    useRetrievalStore.setState({
      openRetrieval: {
        editId: column.id,
      },
    });
  } else if (column.originType === "conditional") {
    useConditionalNodeStore.setState({
      openConditionalNode: {
        editId: column.id,
      },
    });
  } else if (column.originType === "extracted_entities") {
    useExtractEntitiesStore.setState({
      openExtractEntities: {
        editId: column.id,
      },
    });
  } else if (column.originType === "extracted_json") {
    useExtractJsonKeyStore.setState({
      openExtractJsonKey: {
        editId: column.id,
      },
    });
  } else if (column.originType === "classification") {
    useClassificationStore.setState({
      openClassification: {
        editId: column.id,
      },
    });
  }
};

// AG Grid has no "integer" or "float" data type: naming one logs warning #47
// and AG Grid then ignores it, so those columns take no AG Grid data type.
const toGridCellDataType = (colDataType) => {
  const type = AGGridCellDataType[colDataType];
  return type === "integer" || type === "float" ? false : type;
};

// Fields getColumnConfig adds for the app's own readers. AG Grid logs an
// "invalid colDef property" warning for each, so the dataset grid gets them
// under colDef.context; readers use colDef.context?.X ?? colDef.X.
const APP_COLUMN_FIELDS = ["col", "dataType", "originType", "id"];

export const toGridColumnDefs = (columnDefs) =>
  (columnDefs ?? []).map((colDef) => {
    if (!colDef || typeof colDef !== "object") return colDef;
    const gridColDef = { ...colDef };
    const context = { ...(colDef.context ?? {}) };
    for (const field of APP_COLUMN_FIELDS) {
      if (field in gridColDef) {
        if (field !== "id") context[field] = gridColDef[field];
        delete gridColDef[field];
      }
    }
    if (Array.isArray(colDef.children)) {
      gridColDef.children = toGridColumnDefs(colDef.children);
    }
    return Object.keys(context).length
      ? { ...gridColDef, context }
      : gridColDef;
  });

// The column as getColumnConfig built it, for code outside the grid that
// reads col / dataType / originType from a grid column definition.
export const fromGridColDef = (colDef) => {
  if (!colDef?.context) return colDef;
  const appFields = {};
  for (const field of APP_COLUMN_FIELDS) {
    if (field in colDef.context) appFields[field] = colDef.context[field];
  }
  return { ...colDef, ...appFields };
};

export const getColumnConfig = ({
  eachCol,
  children,
  queryClient,
  dataset,
  getWaveSurferInstance,
  storeWaveSurferInstance,
  removeWaveSurferInstance,
  updateWaveSurferInstance,
  isViewerRole = false,
  versioned = false,
  layout,
}) => {
  const setFeedBack =
    useAddEvaluationFeebackStore.getState().setAddEvaluationFeeback;

  const setImprovement = useImprovePromptStore.getState().setImprovePrompt;

  const onCellValueChanged = cellWriter({ versioned, queryClient, dataset });
  // L1: on the real backend the versioned grid still shows row numbers and
  // stats, but an edit is written at once (no change-set, no versions).
  const classicWrites = usesClassicDatasetWrites(
    gridWritesClassic(),
    endpoints,
  );
  const staged = versioned && !classicWrites;

  const editCell = useEditCellStore.getState().editCell;
  const setEditCell = useEditCellStore.getState().setEditCell;

  const colDataType = eachCol?.data_type;
  const colOriginType = eachCol?.origin_type;
  const colIsFrozen = eachCol?.is_frozen;
  const colIsVisible = eachCol?.is_visible;
  // A Run Prompt column is empty only until it runs: never collapsed.
  const mostlyEmpty =
    versioned && colOriginType !== "run_prompt" && isMostlyEmptyColumn(eachCol);
  const userWidth = layout?.columns?.find((c) => c.id === eachCol?.id)?.width;
  const emptyColumnWidth = mostlyEmpty
    ? userWidth ?? EMPTY_COLUMN_WIDTH
    : undefined;
  const collapsedEmpty =
    mostlyEmpty && (userWidth == null || userWidth <= EMPTY_COLUMN_WIDTH);
  const expandEmptyColumn = () => {
    try {
      layout?.setWidth?.(eachCol?.id, EXPANDED_EMPTY_COLUMN_WIDTH);
    } catch {
      // A blocked preference store should never prevent the column opening.
    }
  };

  const isEditable =
    !isViewerRole &&
    !NonEditableColumns.includes(colOriginType) &&
    !["persona"].includes(colDataType);
  // Media cells edit in their own dialogs (double-click, Upload / Replace /
  // Link / Delete), never in AG's text editor (the interface contract C1).
  const inlineEditable = isEditable && !MEDIA_TYPES.includes(colDataType);

  // Versioned grid (R7): an inline edit becomes a pending `update_cell` op in
  // the change-set instead of a write, and pending values show in the cell.
  const pendingValue = (data) => {
    if (!staged || !data?.row_id) return undefined;
    const ops = useChangeSetStore.getState().getOps(dataset);
    const hit = cellIndex(ops)[data.row_id]?.[eachCol?.id];
    return hit ? hit.after : undefined;
  };

  const baseConfig = {
    field: eachCol?.id,
    headerName: eachCol?.name,
    valueGetter: (v) => {
      const pending = pendingValue(v?.data);
      const cell = v?.data?.[eachCol?.id];
      const rawValue = pending !== undefined ? pending : cell?.cell_value;
      // Integer digits must reach the editor without a Number round trip.
      if (colDataType === "integer")
        return rawValue == null ? rawValue : String(rawValue);
      return parseCellValue(rawValue, AGGridCellDataType[colDataType]);
    },
    valueSetter: (params) => {
      if (staged) {
        const before = params.data?.[eachCol?.id]?.cell_value ?? null;
        const raw = params?.newValue;
        const value =
          raw !== null && typeof raw === "object" && !(raw instanceof Date)
            ? JSON.stringify(raw)
            : raw ?? "";
        useChangeSetStore.getState().addOp(dataset, {
          op: "update_cell",
          row_id: params.data?.row_id,
          column_id: eachCol?.id,
          value,
          before,
        });
        // The change-set subscription refreshes the cell.
        return false;
      }
      const cell = params.data[eachCol?.id];
      if (cell && "cell_value" in cell) {
        cell.cell_value = params?.newValue;
      } else if (cell) {
        cell.cellValue = params?.newValue;
      }
      return true;
    },
    editable: inlineEditable,
    // Text typing also prevents AG Grid's numeric parser rounding edits.
    // Float takes no AG Grid data type (no "float" type exists: warning #47).
    cellDataType:
      colDataType === "integer" ? "text" : toGridCellDataType(colDataType),
    dataType: colDataType,
    pinned: colIsFrozen,
    hide: !colIsVisible,
    ...(collapsedEmpty ? { resizable: false } : {}),
    ...(versioned
      ? mostlyEmpty
        ? {
            ...(userWidth == null
              ? { initialWidth: EMPTY_COLUMN_WIDTH }
              : { width: emptyColumnWidth }),
            minWidth: EMPTY_COLUMN_WIDTH,
            maxWidth: userWidth ? undefined : EMPTY_COLUMN_WIDTH,
          }
        : { width: columnWidthFor(eachCol), minWidth: 90 }
      : { minWidth: DEFAULT_MIN_WIDTH }),
    // suppressSizeToFit: true,
    originType: colOriginType,
    headerComponent: collapsedEmpty
      ? EmptyColumnHeader
      : CustomDevelopDetailColumn,
    headerComponentParams: {
      col: versioned
        ? { ...eachCol, originType: colOriginType, dataType: colDataType }
        : eachCol,
      versioned,
      datasetId: dataset,
      ...(collapsedEmpty ? { onExpand: expandEmptyColumn } : {}),
    },
    // equals: (a, b) => a?.cellValue === b?.cellValue,
    col: {
      ...eachCol,
      // Ensure camelCase aliases exist on the plain-object copy, because
      // downstream cell renderers read `col.dataType` / `col.originType`.
      dataType: colDataType,
      originType: colOriginType,
      isFrozen: colIsFrozen,
      isVisible: colIsVisible,
      feedBackClick: setFeedBack,
      improvementClick: setImprovement,
      isHoverButtonVisible: true,
      getWaveSurferInstance: getWaveSurferInstance,
      storeWaveSurferInstance: storeWaveSurferInstance,
      removeWaveSurferInstance: removeWaveSurferInstance,
      updateWaveSurferInstance: updateWaveSurferInstance,
    },
    cellEditor:
      colDataType === "integer"
        ? "agTextCellEditor"
        : colDataType === "text"
          ? "TextCellEditor"
          : colDataType === "boolean"
            ? "agRichSelectCellEditor"
            : colDataType === "datetime"
              ? "agDateCellEditor"
              : colDataType === "json"
                ? "JsonCellEditor"
                : "TextCellEditor",
    cellEditorParams: {
      maxLength: 100000,
      values: colDataType === "boolean" ? ["true", "false"] : undefined,
      onCellValueChanged,
    },
    cellEditorPopup: true,
    mainMenuItems: getMainMenuItems("test", isViewerRole, {
      versioned,
      datasetId: dataset,
      queryClient,
    }),
    cellRenderer: CustomCellRender,
    cellRendererParams: {
      onEditCell: (params) => {
        setEditCell(params);
      },
      onCellValueChanged,
      editCell,
      editable: isEditable,
      versioned,
      datasetId: dataset,
    },
    children,
    headerGroupComponent: CustomDevelopGroupCellHeader,
    headerGroupComponentParams: {
      col: eachCol,
    },
    headerClass: "develop-data-group-header",
  };

  if (colDataType === "datetime") {
    return {
      ...baseConfig,
      valueGetter: (v) => {
        const cell = v.data?.[eachCol.id];
        const rawValue = cell?.cell_value;
        const date = parseDate(rawValue);
        return date;
      },
      valueSetter: (params) => {
        const date = parseDate(params.newValue);

        if (!date && params.newValue) {
          return false;
        }

        const cell = params.data[eachCol.id];
        if (cell && "cell_value" in cell) {
          cell.cell_value = date;
        } else if (cell) {
          cell.cellValue = date;
        }
        return true;
      },
    };
  }
  return baseConfig;
};

const menuOrder = [
  "Show Reasoning",
  "Hide Reasoning",
  "Edit Eval",
  "Configure Run",
  "Configure Dynamic Column",
  "Edit Column Name",
  "Edit Column Type",
  "View as",
  "Column from path…",
  "Set role",
  "Delete Column",
  "separator",
  "Pin Column",
  "Sort Ascending",
  "Sort Descending",
  "separator",
  // "Choose Columns",
  "Autosize This Column",
  "Autosize All Columns",
  "Reset Columns",
];

export const DynamicColumnOriginTypeToOperationType = {
  vector_db: "vector_db",
  extracted_entities: "extract_entities",
  extracted_json: "extract_json",
  python_code: "execute_code",
  classification: "classify",
  api_call: "api_call",
  conditional: "conditional",
};

export const DynamicColumnOriginTypes = Object.keys(
  DynamicColumnOriginTypeToOperationType,
);

/**
 * The column's own actions (Edit eval, Configure run, Edit column name /
 * type, Set role, Delete column, View as, Column from path…). The versioned
 * Data grid puts them above the one-view header items (Sort, Freeze, Move,
 * Hide, Columns…, Reset — A1-10), so the grid has one menu.
 */
export const columnActionMenuItems = (
  column,
  isViewerRole = false,
  roleContext = {},
) => {
  const extraMenuItems = [];
  if (column?.originType === "evaluation") {
    extraMenuItems.push({
      name: "Edit Eval",
      action: () => {
        // Open the new EvaluationDrawer pre-seeded to edit this user-eval.
        // EvaluationDrawer watches pendingEditEvalId and, once the saved-
        // evals list is loaded, routes straight into the EvalPicker at the
        // config step (same as clicking Edit on the saved-evals row).
        useRunEvaluationStore
          .getState()
          .openEditEvalFromColumn(column?.sourceId);
      },
      icon: menuIcons["Configure Eval"],
    });
  }
  if (column?.originType === "run_prompt") {
    extraMenuItems.push({
      name: "Configure Run",
      action: () => {
        useRunPromptStore.getState().setOpenRunPrompt(column);
      },
      icon: menuIcons["Configure Run"],
    });
  }
  if (DynamicColumnOriginTypes.includes(column?.originType)) {
    extraMenuItems.push(
      isCodeColumn(column)
        ? {
            // the capability contract: custom Python code is turned off; the door stays
            // visible, disabled, with the reason, and opens nothing.
            name: "Configure Dynamic Column",
            disabled: true,
            tooltip: CODE_COLUMNS_DISABLED_REASON,
            action: () => {},
            icon: menuIcons["Configure Run"],
          }
        : {
            name: "Configure Dynamic Column",
            action: () => {
              onConfigureDynamicColumn(column);
            },
            icon: menuIcons["Configure Run"],
          },
    );
  }
  if (
    column?.originType === "evaluation" ||
    column?.originType === "evaluation_reason"
  ) {
    const { showSummary, toggleSummary } = useShowSummaryStore.getState();
    // Key the toggle by sourceId — when the reasoning children are
    // expanded, AG Grid splits the column into a group whose headers
    // use the underlying eval / eval_reason column ids, so the old
    // `column.id` key no longer matched what was stored and the
    // "Hide Reasoning" state was lost.
    const key = column?.source_id || column?.id;
    extraMenuItems.push({
      name: showSummary.includes(key) ? "Hide Reasoning" : "Show Reasoning",
      action: () => {
        toggleSummary({ id: key });
      },
      icon: menuIcons["Show Reasoning"],
    });
  }
  if (!isViewerRole) {
    // "Edit Column Name" doesn't make sense for evaluation columns — the
    // name is derived from the eval template and is changed by editing
    // the eval itself.
    if (column?.originType !== "evaluation") {
      extraMenuItems.push({
        name: "Edit Column Name",
        action: () => {
          useEditColumnNameStore.setState({
            editColumnName: column,
          });
        },
        icon: menuIcons["Edit Column Name"],
      });
    }
    if (
      column?.originType !== "evaluation" &&
      !DevelopDataBlockedChangeDataType.includes(column?.originType)
    ) {
      extraMenuItems.push({
        name: "Edit Column Type",
        action: () => {
          useEditColumnTypeStore.setState({
            editColumnType: column,
          });
        },
        icon: menuIcons["Edit Column Type"],
      });
    }
    // A data column's role is stored by edit_dataset_behavior and read back
    // from get-dataset-table; the server refuses one on a generated column.
    if (roleContext.datasetId && column?.originType === "OTHERS") {
      const current = column?.role ?? null;
      const choose = (role) => () =>
        saveColumnRole({
          queryClient: roleContext.queryClient,
          datasetId: roleContext.datasetId,
          column,
          role,
        });
      extraMenuItems.push({
        name: "Set role",
        icon: menuIcons["Edit Column Type"],
        subMenu: [
          ...USER_ROLES.map((role) => ({
            name: ROLE_LABEL[role],
            checked: current === role,
            action: choose(role),
          })),
          { name: "None", checked: !current, action: choose(null) },
        ],
      });
    }
    extraMenuItems.push({
      name: "Delete Column",
      action: () => {
        useDeleteColumnStore.setState({
          deleteColumn: column,
        });
      },
      icon: menuIcons["Delete Column"],
    });
  }
  // R2 (P6): `View as` / `Column from path…` for every role (L6 fills the
  // items; viewers get the read-only ones).
  extraMenuItems.push(
    ...datatypeColumnMenuItems(column, { isViewerRole, roleContext }),
  );
  return reorderMenuList(extraMenuItems, menuOrder, ["Show Reasoning"]);
};

const getMainMenuItems =
  (currentDataset, isViewerRole = false, roleContext = {}) =>
  (params) => {
    const allMenuItems = setMenuIcons(params, currentDataset?.name); // Pass dataset name
    const menuItems = allMenuItems.slice(0);
    const column =
      params.column.colDef?.context?.col ?? params.column.colDef.col;
    const extraMenuItems = columnActionMenuItems(
      column,
      isViewerRole,
      roleContext,
    ).filter((i) => i !== "separator");
    const mainMenuItems = [...extraMenuItems, ...menuItems];
    const separatorAfter = [
      "Show Reasoning",
      "Delete Column",
      "Sort Descending",
    ];
    return reorderMenuList(mainMenuItems, menuOrder, separatorAfter);
  };

/**
 * The one cell writer of a grid: on the versioned dataset page every edit,
 * media included, becomes ONE pending `update_cell` op (Save version commits
 * it); scenario grids keep the immediate writer (`update_cell_value`, which
 * CONTRACT row 61 keeps scenario-only).
 */
export const cellWriter = ({ versioned, queryClient, dataset }) => {
  const classicWrites = usesClassicDatasetWrites(
    gridWritesClassic(),
    endpoints,
  );
  return versioned && !classicWrites
    ? versionedCellEdit({
        datasetId: dataset,
        mediaPending: true,
        fallback: onCellValueChangedWrapper(queryClient, dataset),
        classicWrites,
      })
    : onCellValueChangedWrapper(queryClient, dataset);
};

// Display ordering alone cannot stop an older request persisting last. Share
// the queue across writer instances and row refreshes, keyed by server cell
// identity rather than the grid's cell object. Unrelated cells stay parallel.
const cellWriteQueues = new Map();

const queueCellWrite = (dataset, rowId, columnId, write) => {
  const key = JSON.stringify([
    String(dataset),
    String(rowId),
    String(columnId),
  ]);
  const previous = cellWriteQueues.get(key);
  // A rejected request must release the next edit too. Start an idle cell's
  // request immediately, preserving the existing inline/dialog writer path.
  const pending = previous ? previous.then(write, write) : write();
  cellWriteQueues.set(key, pending);
  const release = () => {
    // An older completion must not remove a newer queued write.
    if (cellWriteQueues.get(key) === pending) cellWriteQueues.delete(key);
  };
  pending.then(release, release);
  return pending;
};

export const onCellValueChangedWrapper = (queryClient, dataset) => (params) => {
  const handlerOnSuccess = params?.onSuccess;

  const updateCellValue = async (payload, onSuccess, onError) => {
    const stored = replacesPendingCell(dataset, rowId, columnId);
    try {
      await queueCellWrite(dataset, rowId, columnId, () =>
        axios.post(endpoints.develop.updateCellValue(dataset), payload),
      );
      stored();
      onSuccess?.();
      if (typeof handlerOnSuccess === "function") {
        handlerOnSuccess();
      }
      // Invalidate JSON schema query when images are updated (to refresh maxImagesCount)
      if (dataType === "images") {
        queryClient.invalidateQueries({
          queryKey: ["json-column-schema", dataset],
        });
      }
    } catch (e) {
      logger.error("Failed to update cell:", e);
      onError?.();
      // A dataset set to reject answers which row and column broke its schema.
      const reason =
        e?.code === "schema_mismatch" ? refusalSentence(e, "") : "";
      enqueueSnackbar(
        `${reason || "Failed to update cell value."} Reverting to previous value.`,
        {
          variant: "error",
        },
      );
    }
  };

  if (params?.type === "cellValueChanged" && params?.source === undefined) {
    return;
  }

  const columnId = params?.column?.colId;
  const rowId = params?.data?.row_id ?? params?.data?.rowId;
  const newValue = params?.newValue;
  const oldValue = params?.oldValue;
  const dataType =
    params?.column?.colDef?.context?.dataType ??
    params?.column?.colDef?.dataType;
  const _fileName = params?.fileName;

  const gridApi = params.api;
  const rowNode = gridApi.getRowNode(rowId);

  if (rowNode) {
    const display = cellWriteDisplay(gridApi, rowNode, columnId, oldValue);
    try {
      if (newValue instanceof File) {
        const formData = new FormData();
        formData.append("column_id", columnId);
        formData.append("row_id", rowId);
        formData.append("new_value", newValue);
        updateCellValue(
          formData,
          () => {
            const tempUrl = URL.createObjectURL(newValue);
            display.saved(tempUrl);
          },
          display.failed,
        );
      } else if (
        typeof newValue === "string" &&
        newValue.startsWith("data:image/")
      ) {
        updateCellValue(
          { column_id: columnId, row_id: rowId, new_value: newValue },
          () => display.saved(newValue),
          display.failed,
        );
      } else if (dataType === "datetime") {
        const isClear =
          newValue == null ||
          (typeof newValue === "string" && newValue.trim() === "");
        const date = isClear ? null : new Date(newValue);
        // format rejects invalid dates before the request; null is a clear,
        // not new Date(null), which would silently persist the Unix epoch.
        const formattedDate = isClear
          ? ""
          : format(date, "yyyy-MM-dd HH:mm:ss");

        updateCellValue(
          { column_id: columnId, row_id: rowId, new_value: formattedDate },
          () => display.saved(date),
          display.failed,
        );
      } else if (dataType === "document") {
        updateCellValue(
          { column_id: columnId, row_id: rowId, new_value: newValue },
          () => {
            display.saved(newValue);
            gridApi?.refreshServerSide({});
          },
          display.failed,
        );
      } else if (dataType === "integer") {
        const checked =
          typeof newValue === "number" && !Number.isSafeInteger(newValue)
            ? {
                refused:
                  "Enter a whole number as decimal text; the cell is unchanged.",
              }
            : numberCellEdit(
                newValue,
                dataType,
                params?.column?.colDef?.headerName,
              );
        if (checked.refused) {
          display.failed();
          enqueueSnackbar(checked.refused, { variant: "error" });
          return;
        }
        const exactText = String(checked.value ?? "");
        updateCellValue(
          { column_id: columnId, row_id: rowId, new_value: exactText },
          () => display.saved(exactText),
          display.failed,
        );
      } else {
        const formattedValue =
          typeof newValue === "object" && newValue !== null
            ? JSON.stringify(newValue)
            : newValue?.toString() ?? "";

        updateCellValue(
          { column_id: columnId, row_id: rowId, new_value: formattedValue },
          () => display.saved(formattedValue),
          display.failed,
        );
      }
    } catch (e) {
      logger.warn("Warning:", e);
      display.failed();
      enqueueSnackbar(
        "An unexpected error occurred. Reverting to previous value.",
        {
          variant: "error",
        },
      );
    }
  }
};

// Role of an eval result in the one status map (src/utils/runStatus):
// pass/fail verdicts and score bands; choice labels stay neutral.
export const evalResultRole = (value) => {
  if (!value) return "danger";
  if (Array.isArray(value)) return "neutral";
  if (value === STATUS.PASSED) return "success";
  if (!isNaN(Number(value))) {
    const numericValue = Number(value) * 100;
    if (numericValue <= 49) return "danger";
    if (numericValue <= 79) return "warning";
    return "success";
  }
  if (value === STATUS.FAILED) return "danger";
  return "neutral";
};

// Chip sx for an eval result, resolved from theme.palette.status.
export const getStatusColor = (value, theme) => {
  const colors = statusColors(theme, evalResultRole(value));
  return {
    backgroundColor: colors.bg,
    color: colors.fg,
    fontWeight: 400,
  };
};

export const parsePythonReprIfNeeded = (value) => {
  if (typeof value !== "string") return value;
  const isDict = value.startsWith("{") && value.endsWith("}");
  const isList = value.startsWith("[") && value.endsWith("]");
  if (!isDict && !isList) return value;
  try {
    return JSON.parse(value.replace(/'/g, '"'));
  } catch {
    return value;
  }
};

const extractChoiceArray = (obj) => {
  if (!obj || typeof obj !== "object" || Array.isArray(obj)) return null;
  if (Array.isArray(obj.choices)) return obj.choices;
  if (Array.isArray(obj.choice)) return obj.choice;
  return null;
};

// Display label for a choice-shaped value ({ choice } / { choices });
// joins arrays, returns null when the value isn't choice-shaped.
export const extractChoiceLabel = (/** @type {any} */ obj) => {
  if (!obj || typeof obj !== "object" || Array.isArray(obj)) return null;
  if (Array.isArray(obj.choices)) return obj.choices.join(", ");
  if (Array.isArray(obj.choice)) return obj.choice.join(", ");
  if (typeof obj.choices === "string") return obj.choices;
  if (typeof obj.choice === "string") return obj.choice;
  return null;
};

// Numeric score from an already-normalized eval value.
export const extractScore = (/** @type {any} */ normalized) => {
  if (typeof normalized === "number") return normalized;
  if (
    normalized &&
    typeof normalized === "object" &&
    typeof normalized.score === "number"
  ) {
    return normalized.score;
  }
  return parseFloat(normalized);
};

export const normalizeEvalCellValue = (value) => {
  const v = parsePythonReprIfNeeded(value);
  if (Array.isArray(v)) return v;
  const arr = extractChoiceArray(v);
  if (arr) return arr;
  return v;
};

export const cleanChoiceLabel = (value) => {
  const parsed = parsePythonReprIfNeeded(value);
  if (Array.isArray(parsed)) return parsed.map((v) => String(v)).join(", ");
  // Scored choices evals emit {score, choice} / {score, choices} as the bucket
  // key, which would otherwise stringify to "[object Object]".
  const choiceLabel = extractChoiceLabel(parsed);
  if (choiceLabel !== null) return choiceLabel;
  return String(parsed ?? value);
};

// Map an outputType string (with all its casing/spelling variants) to a canonical
// kind. Returns null when no type was given or it isn't recognized.
const canonicalKindFromOutputType = (/** @type {any} */ outputType) => {
  const t = String(outputType || "").toLowerCase();
  if (!t) return null;
  if (t === "pass/fail" || t === "pass_fail") return "passfail";
  if (t === "choices" || t === "choice") return "choices";
  if (t === "score" || t === "percentage" || t === "numeric") return "score";
  return null;
};

// Infer the kind from the value's shape alone, used when no outputType is known.
const inferKindFromValue = (/** @type {any} */ v) => {
  if (typeof v === "number") return "score";
  if (typeof v === "string") {
    const trimmed = v.trim();
    const lowered = trimmed.toLowerCase();
    if (
      lowered === "passed" ||
      lowered === "failed" ||
      lowered === "pass" ||
      lowered === "fail"
    ) {
      return "passfail";
    }
    // numeric-looking string → score
    if (trimmed !== "" && !Number.isNaN(parseFloat(trimmed))) return "score";
    // any other string is treated as a single choice label
    return "choices";
  }
  if (Array.isArray(v)) return "choices";
  if (v && typeof v === "object") {
    if (extractChoiceArray(v) || extractChoiceLabel(v)) return "choices";
    if (typeof v.score === "number") return "score";
  }
  return null;
};

/**
 * @param {any} value
 * @param {string} [outputType] - optional; when omitted, the kind is inferred from the value shape
 */
export const normalizeEvalResult = (value, outputType) => {
  const v = parsePythonReprIfNeeded(value);

  if (
    v === null ||
    v === undefined ||
    v === "" ||
    (Array.isArray(v) && v.length === 0)
  ) {
    return { kind: "empty" };
  }

  let kind = canonicalKindFromOutputType(outputType) ?? inferKindFromValue(v);

  // If the value clearly carries choice information (e.g. {score, choice: "x"}
  // or {score, choices: [...]}), prefer rendering as choices even when the
  // declared output_type was "score". Backend evals with choice_scores
  // configured produce this hybrid shape while still reporting output: "score".
  const hasChoiceShape =
    v &&
    typeof v === "object" &&
    !Array.isArray(v) &&
    (extractChoiceArray(v) || extractChoiceLabel(v));
  if (hasChoiceShape) kind = "choices";

  if (kind === "passfail") {
    const items = Array.isArray(v) ? v : [v];
    const label = items.map((x) => String(x ?? "")).join(", ");
    const passed = !label.toLowerCase().includes("fail") && !!label;
    return { kind: "passfail", label, pass: passed };
  }

  if (kind === "choices") {
    let items;
    if (Array.isArray(v)) items = v;
    else if (v && typeof v === "object") {
      items = extractChoiceArray(v) ?? [extractChoiceLabel(v) ?? ""];
    } else {
      items = [v];
    }
    items = items
      .flatMap((x) => {
        if (!x || typeof x !== "object") return [x];
        return (
          extractChoiceArray(x) ?? [
            extractChoiceLabel(x) ?? x.label ?? x.value ?? "",
          ]
        );
      })
      .map((/** @type {any} */ x) => String(x ?? ""))
      .filter(Boolean);
    if (items.length === 0) return { kind: "empty" };
    const score =
      v &&
      typeof v === "object" &&
      !Array.isArray(v) &&
      typeof v.score === "number"
        ? v.score
        : null;
    return { kind: "choices", items, score };
  }

  if (kind === "score") {
    const num =
      typeof v === "number"
        ? v
        : v && typeof v === "object" && typeof v.score === "number"
          ? v.score
          : parseFloat(v);
    if (Number.isNaN(num)) return { kind: "empty" };
    return { kind: "score", score: num };
  }

  // Couldn't classify — fall back to a displayable label.
  if (typeof v === "string" || typeof v === "number") {
    return { kind: "passfail", label: String(v), pass: null };
  }
  return { kind: "empty" };
};

export const getLabel = (value, output) => {
  const v = parsePythonReprIfNeeded(value);
  if (Array.isArray(v) && v[0]) return v[0];
  // Only a score is a percentage: a choice named "3" stays 3.
  if (typeof v === "string" && ["choices", "numeric"].includes(output)) {
    return v;
  }

  if (v && typeof v === "object") {
    const arr = extractChoiceArray(v);
    if (arr && arr[0]) return arr[0];
    const choiceStr = extractChoiceLabel(v);
    if (choiceStr) return choiceStr;
    if (typeof v.score === "number") {
      return `${(v.score * 100).toFixed(0)}%`;
    }
    return "";
  }
  const numericValue = parseFloat(v);
  if (!isNaN(numericValue)) {
    return `${(numericValue * 100).toFixed(0)}%`;
  }
  return v;
};

export const DATASET_TYPES = {
  SYNTHETIC_DATASET: "synthetic_dataset",
};

export const enhanceCol = (col, averageMetaData) => {
  const columnConfig = averageMetaData?.find((d) => d.id === col.id);
  if (!columnConfig) return col;
  return {
    ...col,
    metadata: columnConfig?.metadata,
    data_type: col?.data_type,
    dataType: col?.data_type,
    origin_type: col?.origin_type,
    originType: col?.origin_type,
    is_frozen: col?.is_frozen,
    isFrozen: col?.is_frozen,
    is_visible: col?.is_visible,
    isVisible: col?.is_visible,
    source_id: col?.source_id,
    sourceId: col?.source_id,
  };
};

export const DUMMY_ROWS = [
  {
    rowId: 1,
    1: { status: StatusTypes.RUNNING },
    2: { status: StatusTypes.RUNNING },
    3: { status: StatusTypes.RUNNING },
    4: { status: StatusTypes.RUNNING },
  },
  {
    rowId: 2,
    1: { status: StatusTypes.RUNNING },
    2: { status: StatusTypes.RUNNING },
    3: { status: StatusTypes.RUNNING },
    4: { status: StatusTypes.RUNNING },
  },
  {
    rowId: 3,
    1: { status: StatusTypes.RUNNING },
    2: { status: StatusTypes.RUNNING },
    3: { status: StatusTypes.RUNNING },
    4: { status: StatusTypes.RUNNING },
  },
  {
    rowId: 4,
    1: { status: StatusTypes.RUNNING },
    2: { status: StatusTypes.RUNNING },
    3: { status: StatusTypes.RUNNING },
    4: { status: StatusTypes.RUNNING },
  },
  {
    rowId: 5,
    1: { status: StatusTypes.RUNNING },
    2: { status: StatusTypes.RUNNING },
    3: { status: StatusTypes.RUNNING },
    4: { status: StatusTypes.RUNNING },
  },
  {
    rowId: 6,
    1: { status: StatusTypes.RUNNING },
    2: { status: StatusTypes.RUNNING },
    3: { status: StatusTypes.RUNNING },
    4: { status: StatusTypes.RUNNING },
  },
  {
    rowId: 7,
    1: { status: StatusTypes.RUNNING },
    2: { status: StatusTypes.RUNNING },
    3: { status: StatusTypes.RUNNING },
    4: { status: StatusTypes.RUNNING },
  },
  {
    rowId: 8,
    1: { status: StatusTypes.RUNNING },
    2: { status: StatusTypes.RUNNING },
    3: { status: StatusTypes.RUNNING },
    4: { status: StatusTypes.RUNNING },
  },
  {
    rowId: 9,
    1: { status: StatusTypes.RUNNING },
    2: { status: StatusTypes.RUNNING },
    3: { status: StatusTypes.RUNNING },
    4: { status: StatusTypes.RUNNING },
  },
  {
    rowId: 10,
    1: { status: StatusTypes.RUNNING },
    2: { status: StatusTypes.RUNNING },
    3: { status: StatusTypes.RUNNING },
    4: { status: StatusTypes.RUNNING },
  },
];
export const getDatasetViewOptions = (viewOptions) => {
  return {
    showCheckbox:
      viewOptions?.showCheckbox !== undefined
        ? viewOptions?.showCheckbox
        : true,
    showDrawer:
      viewOptions?.showDrawer !== undefined ? viewOptions?.showDrawer : true,
    bottomRow:
      viewOptions?.bottomRow !== undefined ? viewOptions?.bottomRow : true,
    showEvals:
      viewOptions?.showEvals !== undefined ? viewOptions?.showEvals : true,
  };
};

export const postProcessPopup = (params) => {
  if (params.type !== "columnMenu") {
    return;
  }

  const ePopup = params.ePopup;
  completeAgMenuCheckedState(ePopup);
  ePopup.style.backgroundColor = "var(--bg-paper, #fff)";
  ePopup.style.borderRadius = "12px";
  ePopup.style.border = "1px solid var(--border-default, #e5e7eb)";
  ePopup.style.padding = "16px";
  ePopup.style.margin = "0px";
  ePopup.style.boxShadow = "0px 4px 10px rgba(0, 0, 0, 0.1)";
  ePopup.style.fontFamily = "Inter, sans-serif";
  ePopup.style.fontWeight = 400;
  ePopup.style.color = "var(--text-primary)";

  const menuItemsList = ePopup.querySelectorAll(".ag-menu-list");
  menuItemsList.forEach((item) => {
    item.style.padding = "0px";
  });

  const menuItems = ePopup.querySelectorAll(".ag-menu-option");
  menuItems.forEach((item) => {
    item.style.height = "30px";
    item.style.minHeight = "30px";
    item.style.padding = "0px";
    item.style.borderRadius = "4px";
    item.style.transition = "background-color 0.15s";
    item.addEventListener("mouseenter", () => {
      item.style.backgroundColor = "var(--surface-row-hover, rgba(0,0,0,0.04))";
    });
    item.addEventListener("mouseleave", () => {
      item.style.backgroundColor = "transparent";
    });
  });

  const menuParts = ePopup.querySelectorAll(".ag-menu-option-part");
  menuParts.forEach((part) => {
    part.style.padding = "0px 12px";
    part.style.margin = "0";
    part.style.lineHeight = "normal";
  });

  const elements = ePopup.querySelectorAll('span[data-ref="eName"]');
  elements.forEach((element) => {
    if (
      element.textContent.trim() === "Show Reasoning" ||
      element.textContent.trim() === "Hide Reasoning"
    ) {
      element.style.color = "var(--primary-main)";
    }
    if (element.textContent.trim() === "Delete Column") {
      element.style.color = "var(--ds-status-danger-fg)";
    }
    element.style.fontWeight = 400;
    element.style.fontSize = "12px";
  });

  const separatorLines = ePopup.querySelectorAll(".ag-menu-separator-part");
  separatorLines.forEach((line) => {
    line.style.height = "1px";
  });

  const icons = ePopup.querySelectorAll(".ag-menu-option-icon");
  icons.forEach((icon) => {
    icon.style.padding = "0";
  });
};
