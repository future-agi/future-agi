import { getDateRangeDisplayEnd } from "src/components/custom-datepicker/dateRange";
import { copyToClipboard } from "src/utils/copyToClipboard";
import { replayBlockProps } from "src/utils/replay-block";
import { statusColors } from "src/utils/runStatus";
import React, {
  useState,
  useEffect,
  useMemo,
  useCallback,
  useRef,
} from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Breadcrumbs,
  Button,
  Checkbox,
  Chip,
  ClickAwayListener,
  Divider,
  FormControl,
  IconButton,
  Link,
  List,
  ListItemButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Paper,
  Popper,
  Select,
  Stack,
  Tab,
  Tabs,
  TextField,
  Tooltip,
  Typography,
  useTheme,
  InputAdornment,
  CircularProgress,
  ButtonBase,
} from "@mui/material";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { alpha } from "@mui/material/styles";
import ReactApexChart from "react-apexcharts";
import ChartLegend from "./ChartLegend";
import WidgetPieCharts from "./WidgetPieCharts";
import WidgetGroupByControl, {
  buildWidgetGroupBy,
} from "./WidgetGroupByControl";
import WidgetScoreDistribution from "./WidgetScoreDistribution";
import DashboardSkillValuePicker, {
  FilterValuePickerFrame,
} from "./DashboardSkillValuePicker";
import {
  buildDashboardSkillFilter,
  dashboardSkillFields,
  dashboardSkillLoadResult,
  dashboardSkillOperators,
  resolveDashboardSkillProject,
  restoreDashboardSkillFilter,
  skillFilterEditorOperators,
  skillSelectionColumn,
  supportsDashboardSkillFilter,
} from "./dashboardSkillFilters";
import {
  buildTimeRangePayload,
  dashboardCustomDates,
  dashboardDisplayDates,
  dashboardTimeSearch,
  resolveInitialTimeRange,
} from "./dashboardDateRange";
import { paths } from "src/routes/paths";
import {
  useDashboardDetail,
  useDashboardQuery,
  useCreateWidget,
  useUpdateWidget,
  useDeleteWidget,
  isPropertyCatalogNotReadyError,
  useLegacyDashboardMetricsPaginated,
  usePropertyCatalog,
  useSimulationAgents,
} from "src/hooks/useDashboards";
import { useCrossWorkspaceRecovery } from "src/hooks/use_cross_workspace_recovery";
import { useDebounce } from "src/hooks/use-debounce";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import Iconify from "src/components/iconify";
import BoundedCursorPaginationControl from "src/components/BoundedCursorPaginationControl";
import FilterValueLabel, {
  useResolvedFilterOptions,
} from "src/components/filter-value-label";
import { useSnackbar } from "src/components/snackbar";
import { ConfirmDialog } from "src/components/custom-dialog";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import WidgetDescriptionPopover from "./WidgetDescriptionPopover";
import TruncatedTooltipText from "./TruncatedTooltipText";
import { format } from "date-fns";
import CustomDateRangePicker from "src/components/custom-datepicker/DatePicker";
import AttributeInventoryControls from "src/sections/projects/LLMTracing/AttributeInventoryControls";
import {
  attributeInventoryKey,
  useLegacyCursorAttributeInventory,
} from "src/sections/projects/LLMTracing/useCursorAttributeInventory";
import useCanEditDashboard from "./hooks/useCanEditDashboard";
import WIDGET_TEMPLATES from "./widgetTemplates";
import { buildSimAgentObsMap } from "./simAgentObsMap";
import useClampedChartTooltips from "./hooks/useClampedChartTooltips";
import { seriesColors } from "src/theme/data-colors";
import {
  buildChartSeriesColorMap,
  buildSeriesColorMap,
  getSeriesColor,
} from "./chartColors";
import {
  coerceFilterValue,
  FILTER_STRING_MAX_UTF8_BYTES,
  getUtf8ByteLength,
  isAllowedFilterOperator,
  normalizeColumnType,
  normalizeFilterType,
  TYPED_ATTRIBUTE_STRING_FILTER_MAX_UTF8_BYTES,
} from "src/api/contracts/filter-contract";
import {
  FILTER_VALUE_SEARCH_DEBOUNCE_MS,
  PROPERTY_CATALOG_PAGE_SIZE,
  PROPERTY_CATALOG_SEARCH_PAGE_SIZE,
} from "src/config/runtime_limits";

import {
  DEFAULT_DECIMALS,
  DISTRIBUTION_CHART_TYPE,
  buildDistributionQueryConfig,
  escapeHtml,
  formatBucketTimestamp,
  formatValueWithConfig,
  fromAxisConfigPayload,
  getAggColumnLabel,
  getBucketDateFormat,
  getAutoDecimals,
  getDistributionConfigError,
  getExactDashboardResult,
  getDashboardMetricSeriesState,
  isDistributionQuery,
  isSubDayGranularity,
  patchApexTimeScaleMidnightTick,
  getPlottedChartSeries,
  getChartTimeWindow,
  getTableBucketPlan,
  describeTableBuckets,
  isDenseChartSeries,
  getChartMarkerSizes,
  isAbsentChartPoint,
  buildHorizontalBarRows,
  getSeriesScalar,
  groupPieSeries,
  getSuggestedUnitConfig,
  getUnitRendering,
  getYAxisRangeWarning,
  getTopSeriesIndices,
  getVisibleIndices,
  getSavedSeriesAxisSide,
  setSavedSeriesAxisSide,
  resolveWidgetAxisPlan,
  resolveSavedSelection,
  toAxisConfigPayload,
} from "./widgetUtils";
import {
  AGGREGATION_PREPARING_MESSAGE,
  createAggregationPollController,
  getFilterValueReadMessage,
  getAggregationRefreshState,
  getExactAggregationReadState,
} from "src/utils/queryReadState";
import {
  AGGREGATION_OPTIONS,
  ALL_AGGREGATIONS,
  PERCENTILE_OPTIONS,
  DATE_PRESETS,
  DEFAULT_WIDGET_HEIGHT,
} from "./constants";
import {
  WidgetEditorLoadFailure,
  WidgetPreviewStatus,
} from "./widgetEditorStatus";
import {
  getWidgetEditorLoadState,
  getWidgetPreviewState,
  shouldBlockWidgetPreviewForFailure,
  WIDGET_PREVIEW_MAX_WAIT_MS,
} from "./widgetEditorState";
import { INTERACTIVE_REQUEST_TIMEOUT_MS } from "src/config/runtime_limits";
import { useSkillTracesEnabled } from "src/sections/skills/runtime/skillTracesFlag";
import { OBSERVE_SKILL_COPY } from "src/sections/projects/LLMTracing/skillFilters";
import {
  buildWidgetCopyTsv,
  buildWidgetExportCsv,
  buildWidgetTable,
} from "./widgetExportFormat";

const WIDGET_PREVIEW_REQUEST_TIMEOUT_MS = INTERACTIVE_REQUEST_TIMEOUT_MS;

const SAVED_NAV_DELAY_MS = 400;
const AXIS_LABEL_MAX_LENGTH = 50;

const GRANULARITY_OPTIONS = [
  { label: "Minute", value: "minute" },
  { label: "Hour", value: "hour" },
  { label: "Day", value: "day" },
  { label: "Week", value: "week" },
  { label: "Month", value: "month" },
];

// Default granularity per time preset
const PRESET_DEFAULT_GRANULARITY = {
  "30m": "minute",
  "6h": "minute",
  today: "hour",
  yesterday: "hour",
  "7D": "day",
  "30D": "day",
  "3M": "month",
  "6M": "month",
  "12M": "month",
};

// Returns allowed granularity options for a given preset (or custom range in days)
function getAllowedGranularities(preset, customDays) {
  // Determine approximate range in days
  let days;
  if (preset === "custom" && customDays != null) {
    days = customDays;
  } else {
    const presetDays = {
      "30m": 0.02,
      "6h": 0.25,
      today: 1,
      yesterday: 1,
      "7D": 7,
      "30D": 30,
      "3M": 90,
      "6M": 180,
      "12M": 365,
    };
    days = presetDays[preset] ?? 30;
  }

  return GRANULARITY_OPTIONS.filter((g) => {
    if (g.value === "minute" && days > 7) return false;
    if (g.value === "hour" && days > 90) return false;
    return true;
  });
}

const CHART_TYPES = [
  {
    label: "Line",
    value: "line",
    icon: "solar:graph-up-linear",
    group: "line",
  },
  {
    label: "Stacked Line",
    value: "stacked_line",
    icon: "solar:graph-up-linear",
    group: "line",
  },
  {
    label: "Column",
    value: "column",
    icon: "solar:chart-2-linear",
    group: "column",
  },
  {
    label: "Stacked Column",
    value: "stacked_column",
    icon: "solar:chart-2-linear",
    group: "column",
  },
  {
    label: "Bar",
    value: "bar",
    icon: "solar:stars-minimalistic-linear",
    group: "bar",
  },
  {
    label: "Stacked Bar",
    value: "stacked_bar",
    icon: "solar:stars-minimalistic-linear",
    group: "bar",
  },
  {
    label: "Pie",
    value: "pie",
    icon: "solar:pie-chart-2-linear",
    group: "other",
  },
  {
    label: "Table",
    value: "table",
    icon: "solar:table-linear",
    group: "other",
  },
  {
    label: "Metric",
    value: "metric",
    icon: "solar:hashtag-linear",
    group: "other",
  },
  {
    label: "Distribution",
    value: "distribution",
    icon: "solar:chart-2-linear",
    group: "other",
  },
];

// Curated list of unit presets shown in the widget editor's Unit
// dropdown. Keep in sync with ``UNIT_RENDERING`` in ``widgetUtils.js``
// (the formatter that places these as a prefix or suffix). "Custom" is
// rendered separately by the editor and maps to an empty unit value.
const UNIT_PRESETS = [
  { label: "$", value: "$" },
  { label: "%", value: "%" },
  { label: "#", value: "#" },
  { label: "ms", value: "ms" },
  { label: "s", value: "s" },
  { label: "tokens", value: "tokens" },
  { label: "cents", value: "cents" },
  { label: "wpm", value: "wpm" },
  { label: "/min", value: "/min" },
];

const METRIC_CATEGORIES = [
  { key: "all", label: "All", icon: "solar:widget-4-linear" },
  {
    key: "trace",
    label: "Traces",
    icon: "solar:chart-2-linear",
    source: "traces",
    category: "system_metric",
  },
  {
    key: "eval_metric",
    label: "Evals",
    icon: "solar:check-circle-linear",
    category: "eval_metric",
  },
  {
    key: "prompt",
    label: "Prompts",
    icon: "solar:pen-new-square-linear",
    source: "traces",
    category: "system_metric",
    nameFilter: "prompt_",
  },
  {
    key: "dataset",
    label: "Datasets",
    icon: "solar:table-linear",
    source: "datasets",
  },
  {
    key: "simulation",
    label: "Environments",
    icon: "solar:bot-linear",
    source: "simulation",
  },
  {
    key: "user",
    label: "Users",
    icon: "solar:users-group-rounded-linear",
    source: "traces",
    category: "system_metric",
    nameFilter: "user",
  },
  {
    key: "annotation",
    label: "Annotations",
    icon: "solar:quote-linear",
    category: "annotation_metric",
  },
  {
    key: "custom_attribute",
    label: "Trace Attributes",
    icon: "solar:tuning-2-linear",
    source: "traces",
    category: "custom_attribute",
  },
];

// Default aggregations by eval output type (dataset workflow)
const EVAL_DEFAULT_AGGREGATIONS = {
  SCORE: "avg",
  PASS_FAIL: "pass_rate",
  CHOICE: "count",
  CHOICES: "count",
};

export function getWidgetMetricDataType(metric) {
  const category = metric?.category;
  const outputType = String(metric?.outputType || metric?.output_type || "");
  if (category === "annotation_metric" || category === "annotationMetric") {
    return ["numeric", "star"].includes(outputType.toLowerCase())
      ? "number"
      : "string";
  }
  if (category === "eval_metric" || category === "evalMetric") {
    return outputType.toUpperCase() === "SCORE" ? "number" : "string";
  }
  return metric?.type || "number";
}

const WIDGET_OPTION_TYPE_BY_CATALOG_CATEGORY = {
  system_metric: "system",
  eval_metric: "eval_metric",
  annotation_metric: "annotation",
  custom_attribute: "custom_attribute",
  custom_column: "custom_column",
};

const toDashboardFilterType = (type) =>
  WIDGET_OPTION_TYPE_BY_CATALOG_CATEGORY[type] ||
  {
    systemMetric: "system",
    evalMetric: "eval_metric",
    annotationMetric: "annotation",
    customAttribute: "custom_attribute",
    customColumn: "custom_column",
  }[type] ||
  type ||
  "system";

// Saved query names may be display labels (annotations) or backend keys
// (legacy system/eval metrics). Keep explicit typed identities authoritative;
// never reconstruct them from a catalog label or property_id.
// eslint-disable-next-line react-refresh/only-export-components
export function restoreWidgetQueryItem(
  item,
  fallbackSource = "traces",
  fallbackDataType = "number",
) {
  const type = toDashboardFilterType(item.type);
  const identity = {
    annotation: item.label_id || item.labelId,
    custom_column: item.column_id || item.columnId,
    custom_attribute: item.attribute_key || item.attributeKey,
  }[type];
  const outputType = item.output_type || item.outputType;
  const dataType =
    type === "custom_attribute"
      ? item.attribute_type ||
        item.attributeType ||
        item.dataType ||
        item.data_type
      : outputType && ["annotation", "eval_metric"].includes(type)
        ? getWidgetMetricDataType({
            category: type === "annotation" ? "annotation_metric" : type,
            outputType,
          })
        : item.dataType || item.data_type;
  return {
    ...item,
    id: identity || item.name || item.id,
    registryId: item.property_id || item.propertyId || item.registryId,
    name: item.displayName || item.display_name || item.name || item.id,
    type,
    dataType: dataType || fallbackDataType,
    columnDataType: item.columnDataType || item.data_type || item.dataType,
    outputType,
    // Saved widgets do not carry current catalog capabilities. Preserve their
    // requested operation, but offer only supported choices when editing text.
    allowedAggregations:
      item.allowedAggregations ||
      item.allowed_aggregations ||
      (type === "annotation" && outputType?.toLowerCase() === "text"
        ? ["count", "count_distinct"]
        : undefined),
    evalKey: item.eval_key || item.evalKey,
    configId: item.config_id || item.configId,
    source: item.source || fallbackSource,
  };
}

const getEligibleWidgetAttributeTypes = (attributeTypes, pickerMode) =>
  attributeTypes.filter((dataType) =>
    pickerMode === "metric"
      ? dataType === "number"
      : pickerMode === "breakdown"
        ? ["string", "number", "boolean"].includes(dataType)
        : ["string", "number", "boolean", "array"].includes(dataType),
  );

const expandWidgetAttributeOption = ({
  option,
  attributeTypes,
  attributeTypesExact,
  pickerMode,
}) =>
  getEligibleWidgetAttributeTypes(attributeTypes, pickerMode).map(
    (dataType) => ({
      ...option,
      dataType,
      attributeTypes,
      attributeTypesExact,
    }),
  );

const normalizeWidgetCatalogSearchText = (value) =>
  String(value || "")
    .toLowerCase()
    .replace(/[_\-.]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();

const widgetOptionSources = (option) =>
  new Set(
    [option?.source, ...(option?.sources || [])].filter(Boolean).map(String),
  );

export function WidgetCatalogOption({ option, onSelect }) {
  const sourceNames = {
    all: "All sources",
    both: "Traces, Datasets",
    traces: "Traces",
    datasets: "Datasets",
    simulation: "Environments",
    users: "Users",
    sessions: "Sessions",
    prompts: "Prompts",
  };
  // `sources` also contains search/category tokens; `source` owns identity.
  const source = option.source || "all";
  const sourceLabel = sourceNames[source] || source;
  const outputLabel =
    { SCORE: "score", PASS_FAIL: "P/F", CHOICE: "choice" }[option.outputType] ||
    option.outputType;
  const typeLabel = option.type === "custom_attribute" ? option.dataType : null;
  const labels = [outputLabel, typeLabel, sourceLabel].filter(Boolean);

  return (
    <ListItemButton
      component="button"
      type="button"
      aria-label={`${option.name} (${labels.join(", ")})`}
      onClick={() => onSelect(option)}
      sx={{ width: "100%", gap: 1, px: 1.5, py: 0.75 }}
    >
      <Iconify
        icon={METRIC_TYPE_ICONS[option.type] || "solar:settings-linear"}
        width={14}
        sx={{ color: "text.disabled", flexShrink: 0 }}
      />
      <Typography
        variant="body2"
        title={option.name}
        sx={{
          fontSize: "11px",
          flex: 1,
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
          textAlign: "left",
        }}
      >
        {option.name}
      </Typography>
      {labels.map((label, index) => (
        <Chip
          key={`${index}:${label}`}
          size="small"
          variant="outlined"
          label={label}
          sx={{ flexShrink: 0 }}
        />
      ))}
    </ListItemButton>
  );
}

WidgetCatalogOption.propTypes = {
  option: PropTypes.object.isRequired,
  onSelect: PropTypes.func.isRequired,
};

// eslint-disable-next-line react-refresh/only-export-components
export function isWidgetPickerOptionInCategory(option, pickerCategory) {
  if (!option || !pickerCategory || pickerCategory === "all") return true;
  const sources = widgetOptionSources(option);
  const targetsSource = (source) =>
    sources.has(source) || sources.has("all") || sources.has("both");
  const searchableIdentity = normalizeWidgetCatalogSearchText(
    `${option.id || ""} ${option.name || ""}`,
  );

  switch (pickerCategory) {
    case "trace":
      return option.type === "system" && targetsSource("traces");
    case "eval_metric":
      return option.type === "eval_metric";
    case "prompt":
      return (
        option.type === "system" &&
        targetsSource("traces") &&
        searchableIdentity.includes("prompt")
      );
    case "dataset":
      return targetsSource("datasets");
    case "simulation":
      return targetsSource("simulation");
    case "user":
      return (
        option.type === "system" &&
        targetsSource("traces") &&
        searchableIdentity.includes("user")
      );
    case "annotation":
      return option.type === "annotation";
    case "custom_attribute":
      return option.type === "custom_attribute";
    default:
      return false;
  }
}

// eslint-disable-next-line react-refresh/only-export-components
export function resolveWidgetCatalogResultMetrics({
  baseMetrics,
  scopedMetrics,
  scopedRequestActive,
  requestSettled,
}) {
  if (!requestSettled) return [];
  return scopedRequestActive ? scopedMetrics || [] : baseMetrics || [];
}

// eslint-disable-next-line react-refresh/only-export-components
export function isWidgetCatalogInventoryLoading({
  requestSettled,
  usesLegacyCatalog,
  legacyCatalogLoading,
  propertyCatalogLoading,
  propertyCatalogSearchPending,
  propertyCatalogNotReady,
}) {
  if (!requestSettled) return true;
  if (usesLegacyCatalog) return Boolean(legacyCatalogLoading);
  return Boolean(
    propertyCatalogLoading ||
      propertyCatalogSearchPending ||
      propertyCatalogNotReady,
  );
}

// eslint-disable-next-line react-refresh/only-export-components
export function buildWidgetCatalogPickerOptions({
  metrics: catalogMetrics,
  pickerMode,
  pickerCategory = "all",
  search = "",
  requestSettled = true,
  selectedMetricSources = [],
  selectedMetrics = [],
  metricTargetIndex = null,
  selectedFilters = [],
  selectedBreakdowns = [],
  otherBreakdownCount = 0,
  targetMetricSource = null,
}) {
  if (!requestSettled) return [];

  const mappedOptions = (catalogMetrics || [])
    .filter((metric) => pickerMode !== "metric" || metric.role !== "dimension")
    .filter((metric) =>
      isWidgetCatalogOptionAllowed(metric, pickerMode, {
        selectedMetricSources,
        selectedMetrics,
        metricTargetIndex,
        selectedFilters,
        selectedBreakdowns,
        otherBreakdownCount,
        targetMetricSource,
      }),
    )
    .flatMap((metric) => {
      const option = {
        id: metric.name,
        registryId: metric.propertyId || metric.property_id,
        name: metric.displayName || metric.display_name || metric.name,
        type:
          WIDGET_OPTION_TYPE_BY_CATALOG_CATEGORY[metric.category] ||
          metric.category,
        source: metric.source,
        sources: metric.sources,
        dataType: getWidgetMetricDataType(metric),
        outputType: metric.outputType || metric.output_type,
        columnDataType: metric.dataType || metric.data_type,
        configIds: metric.configIds || metric.config_ids,
        evalKey: metric.evalKey || metric.eval_key,
        unit: metric.unit,
        choices: metric.choices,
        choiceOptions: metric.choiceOptions || metric.choice_options,
        allowedAggregations:
          metric.allowedAggregations || metric.allowed_aggregations,
      };
      const attributeTypes = [
        ...(metric.attributeTypes || metric.attribute_types || []),
      ].filter(
        (attributeType, index, values) =>
          attributeType && values.indexOf(attributeType) === index,
      );
      if (option.type !== "custom_attribute" || attributeTypes.length === 0) {
        return [option];
      }
      return expandWidgetAttributeOption({
        option,
        attributeTypes,
        attributeTypesExact:
          metric.attributeTypesExact ?? metric.attribute_types_exact ?? false,
        pickerMode,
      });
    })
    // The server category is authoritative, and this local guard prevents a
    // cached or compatibility response from leaking System rows into Trace
    // Attributes (or vice versa) after an explicit category selection.
    .filter((option) => isWidgetPickerOptionInCategory(option, pickerCategory));

  const seen = new Set();
  const uniqueOptions = mappedOptions.filter((option) => {
    const identity = `${option.registryId || `${option.source || "all"}:${option.type}:${option.id}`}:${option.dataType || ""}`;
    if (seen.has(identity)) return false;
    seen.add(identity);
    return true;
  });

  const normalizedSearch = normalizeWidgetCatalogSearchText(search);
  if (!normalizedSearch) return uniqueOptions;

  // Exact matches stay first, but never suppress fuzzy server matches from
  // other categories. `cost` under All must retain both Cost and matching
  // cost_breakdown.* custom attributes.
  const exactMatches = uniqueOptions.filter((option) =>
    [option.id, option.name].some(
      (candidate) =>
        normalizeWidgetCatalogSearchText(candidate) === normalizedSearch,
    ),
  );
  const exactSet = new Set(exactMatches);
  return [
    ...exactMatches,
    ...uniqueOptions.filter((option) => !exactSet.has(option)),
  ];
}

// eslint-disable-next-line react-refresh/only-export-components
export function getWidgetCatalogExactResultCount({
  request,
  countRequest = request,
  categoryCounts,
  categoryCountsExact,
  requestSettled,
  pickerMode = "metric",
  selectedBreakdowns = [],
}) {
  if (!requestSettled || !categoryCountsExact || !categoryCounts) return null;
  // Search-wide counts can serve a category, but not a narrower source/search.
  if (
    ["source", "search", "role"].some(
      (key) => (request?.[key] || "") !== (countRequest?.[key] || ""),
    )
  ) {
    return null;
  }
  // Inventory counts do not include local adapter/grouping capability gates.
  // A loaded-page count cannot stand in for the restricted result total.
  if (
    pickerMode !== "metric" ||
    selectedBreakdowns.some((item) => item.id || item.name)
  ) {
    return null;
  }
  const countKey = request?.category || "all";
  const count = categoryCounts[countKey];
  return Number.isSafeInteger(count) && count >= 0 ? count : null;
}

const WIDGET_SIDEBAR_COUNT_KEY = {
  all: "all",
  eval_metric: "eval_metric",
  annotation: "annotation_metric",
  custom_attribute: "custom_attribute",
};

// eslint-disable-next-line react-refresh/only-export-components
export function getWidgetCatalogSidebarCategoryCount({
  pickerCategory,
  categoryCounts,
  categoryCountsExact,
}) {
  if (!categoryCountsExact || !categoryCounts) return null;
  const countKey = WIDGET_SIDEBAR_COUNT_KEY[pickerCategory];
  if (!countKey) return null;
  const count = categoryCounts[countKey];
  return Number.isSafeInteger(count) && count >= 0 ? count : null;
}

// eslint-disable-next-line react-refresh/only-export-components
export function getWidgetCatalogCategoryCountPresentation(count) {
  if (Number.isSafeInteger(count) && count >= 0) {
    return { text: String(count), title: null, exact: true };
  }
  return {
    text: "—",
    title: "Exact count unavailable",
    exact: false,
  };
}

// eslint-disable-next-line react-refresh/only-export-components
export function resolveWidgetCatalogSidebarCounts({
  requestSettled,
  search,
  baseCategoryCounts,
  baseCategoryCountsExact,
  allSearchCategoryCounts,
  allSearchCategoryCountsExact,
}) {
  if (!requestSettled) return null;
  if (!String(search || "").trim()) {
    return baseCategoryCountsExact ? baseCategoryCounts || null : null;
  }
  return allSearchCategoryCountsExact ? allSearchCategoryCounts || null : null;
}

export function buildWidgetCursorAttributeOptions(
  cursorAttributes,
  pickerMode,
  context = {},
) {
  return (cursorAttributes || [])
    .flatMap((attribute) => {
      const key = attributeInventoryKey(attribute);
      if (!key) return [];
      const attributeTypes = [
        ...(typeof attribute === "string" ? ["string"] : [attribute.type]),
        ...(Array.isArray(attribute?.types) ? attribute.types : []),
      ].filter(
        (attributeType, index, values) =>
          attributeType && values.indexOf(attributeType) === index,
      );
      // Map/object values require a structured object editor that this Widget
      // picker does not have. JSON-only eval-mapping fields are likewise not a
      // Widget filter contract. Keep both out instead of coercing them to text.
      return expandWidgetAttributeOption({
        option: {
          id: key,
          registryId: `custom_attribute:${key}`,
          name: key,
          type: "custom_attribute",
          source: "traces",
        },
        attributeTypes,
        attributeTypesExact: attribute?.types_exact === true,
        pickerMode,
      });
    })
    .filter(
      (option) =>
        isWidgetCatalogOptionAllowed(option, pickerMode, {
          selectedMetricSources: ["traces"],
          ...context,
        }) && isWidgetPickerOptionInCategory(option, context.pickerCategory),
    );
}

// Skill-trace breakdowns (SKILL-TRACES §6.6 Dashboards, lane ST9): system
// dimensions resolved on the server from skill load rows, so a widget can
// split requests by skill, skill version, the agent that loaded it, or a
// file from a published version that an agent read (each series is named
// by the server from the stored version). Cohorts overlap, so these series
// are never stacked into a total.
// The breakdowns share their ids and names with the skill filter fields.
// Skill file read is a breakdown only, not a dashboard skill filter field.
export const SKILL_BREAKDOWN_OPTIONS = [
  ...dashboardSkillFields,
  { id: "skill_file", name: OBSERVE_SKILL_COPY.widget.skillFile },
].map((field) =>
  Object.freeze({
    id: field.id,
    name: field.name,
    type: "system",
    category: "system_metric",
    dataType: "string",
    source: "traces",
  }),
);
export const SKILL_BREAKDOWN_IDS = new Set(
  SKILL_BREAKDOWN_OPTIONS.map((option) => option.id),
);

const isSkillType = (item) => item?.type === "skill";

// Whether a skill filter would apply to `metric`, or to a new metric when it
// is undefined: every global filter does, and so do the metric's own.
function keepsSkillFilters(filters, metric) {
  return filters.some(isSkillType) || (metric?.filters ?? []).some(isSkillType);
}

// Filter pickers: the skill fields become SKILL predicates. The catalog may
// still carry a legacy system breakdown alias with the same id; that is not
// a predicate and is left out, while a same-named custom attribute stays.
function withSkillFilterFields(
  options,
  {
    perMetric,
    enabled,
    pickerCategory,
    search,
    metrics,
    metricIndex,
    filters,
    targetIndex,
  },
) {
  const catalogOptions = options.filter(
    (option) => option.type !== "system" || !SKILL_BREAKDOWN_IDS.has(option.id),
  );
  const targets = perMetric ? [metrics[metricIndex]] : metrics;
  const offered =
    enabled &&
    (pickerCategory === "all" || pickerCategory === "trace") &&
    targets.length > 0 &&
    targets.every(supportsDashboardSkillFilter);
  if (!offered) return catalogOptions;

  // A replaced filter does not count towards the load result it is read under.
  const siblings = perMetric ? metrics[metricIndex]?.filters : filters;
  const replaced = siblings?.[targetIndex];
  const loadResult = dashboardSkillLoadResult(
    filters,
    metrics,
    perMetric ? metricIndex : null,
    replaced?.group,
    replaced,
  );
  const wanted = normalizeWidgetCatalogSearchText(search);
  const skillFields = [];
  dashboardSkillFields.forEach(({ id, name }) => {
    const column = skillSelectionColumn(id, loadResult);
    const matches = normalizeWidgetCatalogSearchText(`${id} ${name}`).includes(
      wanted,
    );
    if (!column || !matches) return;
    skillFields.push({
      id,
      name,
      column,
      type: "skill",
      source: "traces",
      dataType: "string",
    });
  });
  return [...catalogOptions, ...skillFields];
}

/**
 * Adds the dashboard skill fields to the field picker while skill traces are
 * on: system dimensions for breakdowns and SKILL predicates for filters. The
 * metric picker offers only metrics that keep every retained skill filter
 * valid. Breakdowns and filters share display names, not identities.
 */
export function withDashboardSkillOptions(
  options,
  {
    pickerMode,
    pickerCategory = "all",
    search = "",
    enabled = false,
    metrics = [],
    metricIndex,
    filters = [],
    targetIndex,
  } = {},
) {
  switch (pickerMode) {
    case "metric": {
      const retained = keepsSkillFilters(filters, metrics[targetIndex]);
      return retained ? options.filter(supportsDashboardSkillFilter) : options;
    }
    case "filter":
    case "metric_filter":
      return withSkillFilterFields(options, {
        perMetric: pickerMode === "metric_filter",
        enabled,
        pickerCategory,
        search,
        metrics,
        metricIndex,
        filters,
        targetIndex,
      });
    default:
      break;
  }
  if (!enabled || pickerMode !== "breakdown") return options;
  if (!["all", "trace", undefined, null].includes(pickerCategory)) {
    return options;
  }
  const query = normalizeWidgetCatalogSearchText(search);
  const present = new Set(
    (options || [])
      .filter((option) => option?.type === "system")
      .map((option) => option.id),
  );
  const additions = SKILL_BREAKDOWN_OPTIONS.filter(
    (option) =>
      !present.has(option.id) &&
      (!query ||
        normalizeWidgetCatalogSearchText(`${option.id} ${option.name}`).includes(
          query,
        )),
  );
  return additions.length ? [...(options || []), ...additions] : options;
}

/**
 * The scalar `fi.skill.version_id` attribute exists only on `skill.load`
 * spans, so a breakdown on it counts those spans, not whole requests.
 */
export const isSkillLoadAttributeBreakdown = (breakdown) =>
  breakdown?.id === "fi.skill.version_id" &&
  ["custom_attribute", "attribute"].includes(breakdown?.type);

export function mergeWidgetCursorAttributeOptions(
  catalogOptions,
  cursorOptions,
  cursorActive,
) {
  if (!cursorActive) return catalogOptions;
  const options = [
    ...catalogOptions.filter((option) => option.type !== "custom_attribute"),
    ...cursorOptions,
  ];
  const seen = new Set();
  return options.filter((option) => {
    const identity = `${option.registryId || `${option.source || "all"}:${option.type}:${option.id}`}:${option.dataType || ""}`;
    if (seen.has(identity)) return false;
    seen.add(identity);
    return true;
  });
}

export function getWidgetMetricCatalogRequest({
  pickerCategory,
  search,
  pickerOpen,
  pickerMode = "metric",
}) {
  const activeCategory = METRIC_CATEGORIES.find(
    (category) => category.key === pickerCategory,
  );
  return {
    category: activeCategory?.category || "",
    source: activeCategory?.source || "",
    search: activeCategory?.nameFilter
      ? search || activeCategory.nameFilter
      : search,
    // Metric selection must page and count only aggregatable properties.
    // Without this server-side scope, a broad dimension-only search can say
    // "302 results" while rendering none and offer an effectively endless
    // Load more cursor through rows the picker intentionally hides.
    role: pickerMode === "metric" ? "metric" : "",
    // Same reason: page and count only sources the dashboard query accepts.
    dashboardQuery: pickerMode === "metric",
    pageSize: PROPERTY_CATALOG_SEARCH_PAGE_SIZE,
    // Only the legacy fallback reads this flag. The activated catalog always
    // includes custom attributes; the fallback must never rescan the large
    // source attribute maps while the catalog is unavailable.
    excludeCustomAttributes: true,
    enabled: pickerOpen,
  };
}

export function WidgetCatalogPaginationControl({
  pickerCategory,
  hasNextPage,
  continuationKey,
  isFetchingNextPage,
  isFetchNextPageError = false,
  onLoadMore,
  attributeHasNextPage = false,
  attributeContinuationKey,
  isFetchingAttributeNextPage = false,
  isFetchNextAttributePageError = false,
  onLoadMoreAttributes,
}) {
  const attributePageAvailable =
    (pickerCategory === "all" || pickerCategory === "custom_attribute") &&
    Boolean(attributeHasNextPage);
  return (
    <BoundedCursorPaginationControl
      channels={[
        {
          channelKey: "catalog",
          hasNextPage: Boolean(hasNextPage),
          continuationKey,
          isFetching: isFetchingNextPage,
          error: isFetchNextPageError,
          loadNextPage: onLoadMore,
        },
        {
          channelKey: "attributes",
          hasNextPage: attributePageAvailable,
          continuationKey: attributeContinuationKey,
          isFetching: isFetchingAttributeNextPage,
          error:
            (pickerCategory === "all" ||
              pickerCategory === "custom_attribute") &&
            isFetchNextAttributePageError,
          loadNextPage: onLoadMoreAttributes,
        },
      ]}
      testId="widget-catalog-pagination-sentinel"
      errorMessage="The next page failed. Loaded attributes remain available."
      retryLabel="Retry"
    />
  );
}

WidgetCatalogPaginationControl.propTypes = {
  pickerCategory: PropTypes.string.isRequired,
  hasNextPage: PropTypes.bool,
  continuationKey: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  isFetchingNextPage: PropTypes.bool,
  isFetchNextPageError: PropTypes.bool,
  onLoadMore: PropTypes.func.isRequired,
  attributeHasNextPage: PropTypes.bool,
  attributeContinuationKey: PropTypes.oneOfType([
    PropTypes.string,
    PropTypes.number,
  ]),
  isFetchingAttributeNextPage: PropTypes.bool,
  isFetchNextAttributePageError: PropTypes.bool,
  onLoadMoreAttributes: PropTypes.func,
};

const DATASET_WIDGET_DIMENSIONS = new Set([
  "dataset",
  "eval_template",
  "column_name",
  "column_source",
  "cell_status",
]);

const SIMULATION_FILTER_DIMENSIONS = new Set([
  "agent_definition",
  "agent_latency",
  "agent_version",
  "ai_interruption_rate",
  "ai_interruptions",
  "bot_wpm",
  "call_type",
  "customer_cost",
  "duration",
  "ended_reason",
  "llm_cost",
  "llm_latency",
  "message_count",
  "overall_score",
  "persona",
  "persona_accent",
  "persona_age_group",
  "persona_communication_style",
  "persona_conversation_speed",
  "persona_gender",
  "persona_language",
  "persona_location",
  "persona_personality",
  "persona_profession",
  "response_time",
  "run_test",
  "scenario",
  "scenario_type",
  "simulation",
  "status",
  "stop_time_after_interruption",
  "stt_cost",
  "stt_latency",
  "talk_ratio",
  "test_execution",
  "total_cost",
  "tts_cost",
  "tts_latency",
  "user_interruption_rate",
  "user_interruptions",
  "user_wpm",
]);

const SIMULATION_BREAKDOWN_DIMENSIONS = new Set([
  "agent_definition",
  "agent_version",
  "call_type",
  "ended_reason",
  "persona",
  "persona_accent",
  "persona_age_group",
  "persona_communication_style",
  "persona_conversation_speed",
  "persona_gender",
  "persona_language",
  "persona_location",
  "persona_personality",
  "persona_profession",
  "run_test",
  "scenario",
  "scenario_type",
  "simulation",
  "status",
  "test_execution",
]);

function isTraceAnnotationMetric(metric) {
  return (
    ["annotation", "annotation_metric"].includes(
      metric.category || metric.type,
    ) && !["datasets", "simulation"].includes(metric.source)
  );
}

function isOwnAnnotationBreakdown(breakdown, metric) {
  const label = metric.label_id || metric.id || metric.name;
  const breakdownLabel = breakdown.label_id || breakdown.id || breakdown.name;
  return Boolean(
    label &&
      isTraceAnnotationMetric(breakdown) &&
      String(breakdownLabel).toLowerCase() === String(label).toLowerCase(),
  );
}

export function isWidgetCatalogOptionAllowed(
  metric,
  pickerMode,
  {
    selectedMetricSources = [],
    selectedMetrics = [],
    metricTargetIndex = null,
    selectedFilters = [],
    selectedBreakdowns = [],
    otherBreakdownCount = 0,
    targetMetricSource = null,
  } = {},
) {
  if (pickerMode === "metric") {
    const dimensions = selectedBreakdowns.filter(
      (item) => item.id || item.name,
    );
    const activeFilters = selectedFilters.filter(
      (item) => item.id || item.name,
    );
    const prospectiveMetrics = [
      ...selectedMetrics.filter((_, index) => index !== metricTargetIndex),
      metric,
    ];
    const prospectiveSources = prospectiveMetrics.map(
      getWidgetMetricAdapterSource,
    );
    // Reuse the breakdown and filter guards for both selection orders so
    // choosing a metric never silently drops existing global filters or breakdowns.
    const filtersOk = activeFilters.every((filter) =>
      isWidgetCatalogOptionAllowed(filter, "filter", {
        selectedMetrics: prospectiveMetrics,
        selectedMetricSources: prospectiveSources,
      }),
    );
    if (!filtersOk) return false;
    return dimensions.every((breakdown) =>
      isWidgetCatalogOptionAllowed(breakdown, "breakdown", {
        selectedMetrics: prospectiveMetrics,
        selectedMetricSources: prospectiveSources,
        otherBreakdownCount: dimensions.length - 1,
      }),
    );
  }
  if (!["filter", "metric_filter", "breakdown"].includes(pickerMode)) {
    return true;
  }
  if (pickerMode === "breakdown") {
    // _build_custom_attr_query cannot consume annotation/eval joined dimensions.
    if (
      ["annotation", "annotation_metric", "eval_metric"].includes(
        metric.category || metric.type,
      ) &&
      selectedMetrics.some(
        (item) =>
          (item.category || item.type) === "custom_attribute" &&
          getWidgetMetricAdapterSource(item) === "traces",
      )
    ) {
      return false;
    }
    const annotations = selectedMetrics.filter(isTraceAnnotationMetric);
    if (
      annotations.length &&
      (otherBreakdownCount > 0 ||
        !annotations.every((item) => isOwnAnnotationBreakdown(metric, item)))
    ) {
      return false;
    }
  }
  const declaredSources = [
    ...(metric.source ? [metric.source] : []),
    ...(metric.sources || []),
  ];
  const optionSources = new Set(
    declaredSources.length > 0 ? declaredSources : ["traces"],
  );
  const targetsTrace = ["traces", "all", "both"].some((source) =>
    optionSources.has(source),
  );
  const targetsDataset = ["datasets", "all", "both"].some((source) =>
    optionSources.has(source),
  );
  const targetsSimulation = optionSources.has("simulation");
  const isSystem = ["system", "system_metric"].includes(
    metric.category || metric.type,
  );
  const dimensionName = metric.id || metric.name;
  const isSupportedDatasetDimension =
    isSystem && DATASET_WIDGET_DIMENSIONS.has(dimensionName);
  const isSupportedSimulationDimension =
    isSystem &&
    (pickerMode === "breakdown"
      ? SIMULATION_BREAKDOWN_DIMENSIONS
      : SIMULATION_FILTER_DIMENSIONS
    ).has(dimensionName);

  if (pickerMode === "metric_filter") {
    if (targetMetricSource === "datasets") {
      return isSupportedDatasetDimension;
    }
    return targetMetricSource === "simulation"
      ? targetsSimulation && isSupportedSimulationDimension
      : targetsTrace;
  }

  const effectiveSources =
    pickerMode === "filter" && selectedMetricSources.length === 0
      ? ["traces"]
      : selectedMetricSources;
  const selectedSources = new Set(effectiveSources);
  if (
    selectedSources.has("datasets") &&
    targetsDataset &&
    !isSupportedDatasetDimension
  ) {
    return false;
  }
  if (
    selectedSources.has("simulation") &&
    targetsSimulation &&
    !isSupportedSimulationDimension
  ) {
    return false;
  }
  return (
    (selectedSources.has("traces") && targetsTrace) ||
    (selectedSources.has("datasets") && targetsDataset) ||
    (selectedSources.has("simulation") && targetsSimulation)
  );
}

function getWidgetMetricAdapterSource(metric) {
  if (metric.source === "datasets") return "datasets";
  if (
    metric.source === "simulation" &&
    (metric.category || metric.type) !== "custom_attribute"
  ) {
    return "simulation";
  }
  return "traces";
}

// Additional aggregation options for dataset-specific types
const DATASET_EXTRA_AGGREGATIONS = [
  { label: "Pass Rate", value: "pass_rate" },
  { label: "Fail Rate", value: "fail_rate" },
  { label: "Pass Count", value: "pass_count" },
  { label: "Fail Count", value: "fail_count" },
  { label: "True Rate", value: "true_rate" },
];

const PRESENCE_FILTER_OPERATORS = [
  { label: "Is set", value: "is_set", noValue: true },
  { label: "Is not set", value: "is_not_set", noValue: true },
];

const STRING_FILTER_OPERATORS = [
  { label: "Is", value: "contains", multi: true },
  { label: "Is not", value: "not_contains", multi: true },
  { label: "Contains", value: "str_contains" },
  { label: "Does not contain", value: "str_not_contains" },
  ...PRESENCE_FILTER_OPERATORS,
];

const COMPARABLE_FILTER_OPERATORS = [
  { label: "Equals", value: "equal_to" },
  { label: "Not equal", value: "not_equal_to" },
  { label: "Greater than", value: "greater_than" },
  { label: "Greater than or equal to", value: "greater_than_or_equal" },
  { label: "Less than", value: "less_than" },
  { label: "Less than or equal to", value: "less_than_or_equal" },
  { label: "Between", value: "between", range: true },
  { label: "Not between", value: "not_between", range: true },
  ...PRESENCE_FILTER_OPERATORS,
];

const BOOLEAN_FILTER_OPERATORS = [
  { label: "Equals", value: "equal_to" },
  { label: "Not equal", value: "not_equal_to" },
  ...PRESENCE_FILTER_OPERATORS,
];

const ARRAY_FILTER_OPERATORS = [
  { label: "Contains", value: "str_contains", multi: true },
  { label: "Does not contain", value: "str_not_contains", multi: true },
  ...PRESENCE_FILTER_OPERATORS,
];

export const getWidgetFilterOperators = (dataType) => {
  const filterType = normalizeFilterType(dataType || "string");
  if (filterType === "number" || filterType === "datetime") {
    return COMPARABLE_FILTER_OPERATORS;
  }
  if (filterType === "boolean") return BOOLEAN_FILTER_OPERATORS;
  if (filterType === "array") return ARRAY_FILTER_OPERATORS;
  return STRING_FILTER_OPERATORS;
};

export function getWidgetFilterDefaults(dataType) {
  const filterType = normalizeFilterType(dataType || "string");
  if (["number", "datetime", "boolean"].includes(filterType)) {
    return { operator: "equal_to", value: "", opensValuePicker: false };
  }
  if (filterType === "array") {
    return { operator: "str_contains", value: [], opensValuePicker: true };
  }
  return { operator: "contains", value: [], opensValuePicker: true };
}

const NO_VALUE_OPERATORS = new Set(["is_set", "is_not_set"]);

const DASHBOARD_FILTER_OP_TO_API = {
  equal_to: "equals",
  not_equal_to: "not_equals",
  contains: "in",
  not_contains: "not_in",
  str_contains: "contains",
  str_not_contains: "not_contains",
  is_set: "is_not_null",
  is_not_set: "is_null",
};

export function buildWidgetFilterConfig(filter) {
  const filterType = normalizeFilterType(
    filter?.dataType || "string",
    filter?.value,
  );
  const filterOp =
    DASHBOARD_FILTER_OP_TO_API[filter?.operator] || filter?.operator;
  if (!isAllowedFilterOperator(filterType, filterOp)) return null;

  const filterValue = coerceFilterValue(filter?.value, filterOp, filterType);
  const colType = normalizeColumnType(DASHBOARD_TYPE_TO_COL_TYPE[filter?.type]);
  const attributeValueTypes = (() => {
    if (
      colType !== "SPAN_ATTRIBUTE" ||
      !["in", "not_in"].includes(filterOp) ||
      !Array.isArray(filterValue) ||
      !Array.isArray(filter?.valueTypes) ||
      filter.valueTypes.length !== filterValue.length
    ) {
      return undefined;
    }
    const valueTypes = filter.valueTypes.map((valueType) =>
      ["string", "number", "boolean"].includes(valueType) ? valueType : null,
    );
    return valueTypes.some(Boolean) ? valueTypes : undefined;
  })();
  return {
    filter_type: filterType,
    filter_op: filterOp,
    filter_value: filterValue,
    ...(colType && { col_type: colType }),
    ...(attributeValueTypes && {
      attribute_value_types: attributeValueTypes,
    }),
  };
}

export function hasWidgetFilterValue(filter) {
  if (!filter?.id) return false;
  if (NO_VALUE_OPERATORS.has(filter.operator)) return true;
  if (Array.isArray(filter.value)) return filter.value.length > 0;
  return (
    filter.value !== "" && filter.value !== null && filter.value !== undefined
  );
}

export function buildLinkedProjectFilter(projectIds) {
  return {
    id: "project",
    registryId: "system_attribute:traces:project",
    name: "Project",
    type: "system",
    dataType: "string",
    source: "traces",
    operator: "contains",
    value: projectIds,
  };
}

const DASHBOARD_TYPE_TO_COL_TYPE = {
  system: "SYSTEM_METRIC",
  eval_metric: "EVAL_METRIC",
  annotation: "ANNOTATION",
  custom_attribute: "SPAN_ATTRIBUTE",
  custom_column: "CUSTOM_COLUMN",
};

const COL_TYPE_TO_DASHBOARD_TYPE = {
  SYSTEM_METRIC: "system",
  EVAL_METRIC: "eval_metric",
  ANNOTATION: "annotation",
  SPAN_ATTRIBUTE: "custom_attribute",
  CUSTOM_COLUMN: "custom_column",
};

export function normalizeWidgetDashboardDataType(dataType) {
  const filterType = normalizeFilterType(dataType || "string");
  if (filterType === "text") return "string";
  if (filterType === "datetime") return "date";
  if (filterType === "categorical") return "string";
  return filterType;
}

export function toWidgetDashboardFilterOperator(operator, filterType) {
  if (operator === "in") return "contains";
  if (operator === "not_in") return "not_contains";
  if (operator === "contains") return "str_contains";
  if (operator === "not_contains") return "str_not_contains";
  if (operator === "is_not_null") return "is_set";
  if (operator === "is_null") return "is_not_set";
  if (operator === "equals") {
    return ["number", "datetime", "boolean"].includes(filterType)
      ? "equal_to"
      : "contains";
  }
  if (operator === "not_equals") {
    return ["number", "datetime", "boolean"].includes(filterType)
      ? "not_equal_to"
      : "not_contains";
  }
  return operator;
}

export function restoreWidgetFilterConfig(config) {
  const filterType = normalizeFilterType(config?.filter_type || "string");
  const operator = toWidgetDashboardFilterOperator(
    config?.filter_op,
    filterType,
  );
  const isMulti = operator === "contains" || operator === "not_contains";
  const value = NO_VALUE_OPERATORS.has(operator)
    ? ""
    : isMulti
      ? Array.isArray(config?.filter_value)
        ? config.filter_value
        : [config?.filter_value].filter(
            (candidate) => candidate !== null && candidate !== undefined,
          )
      : config?.filter_value ?? (filterType === "number" ? "" : []);
  const valueTypes = Array.isArray(config?.attribute_value_types)
    ? config.attribute_value_types
    : undefined;
  const attributeTypes = valueTypes
    ? [
        ...new Set(
          [normalizeWidgetDashboardDataType(filterType), ...valueTypes].filter(
            Boolean,
          ),
        ),
      ]
    : undefined;
  return {
    dataType: normalizeWidgetDashboardDataType(filterType),
    operator,
    value,
    ...(valueTypes && { valueTypes }),
    ...(attributeTypes && { attributeTypes }),
  };
}

const COMPARISON_FILTER_OPS = new Set([
  "greater_than",
  "greater_than_or_equal",
  "less_than",
  "less_than_or_equal",
  "between",
  "not_between",
]);

/**
 * The canonical SYSTEM_METRIC item for a legacy skill alias saved as a flat
 * query-builder row (metric_name, operator, value), keeping its predicate as
 * it was. The filter type comes from the row when it names one, otherwise
 * from the operand and operator; the numeric presence checks keep the wire
 * form they were always sent in.
 */
function legacySkillAliasItem(row, column) {
  const apiOp = DASHBOARD_FILTER_OP_TO_API[row.operator] || row.operator;
  const declaredType =
    row.attribute_type || row.data_type || row.dataType || row.filter_type;
  let operandType = "text";
  if (typeof row.value === "boolean") operandType = "boolean";
  else if (COMPARISON_FILTER_OPS.has(apiOp)) operandType = "number";

  let filterType = normalizeFilterType(declaredType || operandType, row.value);
  let filterOp = apiOp;
  let filterValue =
    (apiOp === "in" || apiOp === "not_in") && !Array.isArray(row.value)
      ? [row.value]
      : (row.value ?? null);
  if (row.operator === "is_numeric" || row.operator === "is_not_numeric") {
    filterType = "number";
    filterOp = row.operator === "is_numeric" ? "not_equals" : "equals";
    filterValue = 0;
  }
  return {
    column_id: column,
    ...(row.source != null && { source: row.source }),
    ...(row.property_id && { property_id: row.property_id }),
    ...(row.output_type && { output_type: row.output_type }),
    ...(row.display_name && { display_name: row.display_name }),
    ...(row.group != null && { group: row.group }),
    filter_config: {
      col_type: "SYSTEM_METRIC",
      filter_type: filterType,
      filter_op: filterOp,
      filter_value: filterValue,
    },
  };
}

const METRIC_TYPE_ICONS = {
  system: "solar:settings-linear",
  eval_metric: "solar:check-circle-linear",
  annotation: "solar:quote-linear",
  custom_attribute: "solar:tuning-2-linear",
  custom_column: "solar:columns-3-linear",
};

const LETTER_LABELS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ";

function ToggleButtons({ options, value, onChange, theme }) {
  return (
    <Box
      sx={{
        display: "inline-flex",
        border: `1px solid ${theme.palette.divider}`,
        borderRadius: 1,
        overflow: "hidden",
      }}
    >
      {options.map((opt, i) => (
        <Box
          key={opt.value}
          onClick={() => onChange(opt.value)}
          sx={{
            px: 1.5,
            py: 0.5,
            cursor: "pointer",
            fontSize: "11px",
            fontWeight: value === opt.value ? 600 : 400,
            color:
              value === opt.value
                ? theme.palette.text.primary
                : theme.palette.text.secondary,
            bgcolor: value === opt.value ? "action.selected" : "transparent",
            borderRight:
              i < options.length - 1
                ? `1px solid ${theme.palette.divider}`
                : "none",
            whiteSpace: "nowrap",
            userSelect: "none",
            transition: "all 0.15s",
            "&:hover": {
              bgcolor: "action.hover",
            },
          }}
        >
          {opt.label}
        </Box>
      ))}
    </Box>
  );
}

ToggleButtons.propTypes = {
  options: PropTypes.arrayOf(
    PropTypes.shape({
      label: PropTypes.node.isRequired,
      value: PropTypes.any,
    }),
  ).isRequired,
  value: PropTypes.any,
  onChange: PropTypes.func.isRequired,
  theme: PropTypes.object.isRequired,
};

function AxisSection({ title, config, onChange, theme, showReset, onReset }) {
  return (
    <Box sx={{ mb: 3 }}>
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        sx={{ mb: 1.5 }}
      >
        <Typography variant="subtitle2" fontWeight={600}>
          {title}
        </Typography>
        {showReset && (
          <Typography
            variant="caption"
            sx={{
              cursor: "pointer",
              color: "text.secondary",
              "&:hover": { color: "text.primary" },
            }}
            onClick={onReset}
          >
            Reset
          </Typography>
        )}
      </Stack>

      {/* Axis Visible/Hidden */}
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        sx={{ mb: 1.5 }}
      >
        <Typography variant="body2" color="text.secondary">
          Axis
        </Typography>
        <ToggleButtons
          options={[
            { label: "Visible", value: true },
            { label: "Hidden", value: false },
          ]}
          value={config.visible}
          onChange={(v) => onChange("visible", v)}
          theme={theme}
        />
      </Stack>

      {/* Label */}
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        sx={{ mb: 1.5 }}
      >
        <Typography variant="body2" color="text.secondary">
          Label
        </Typography>
        <TextField
          size="small"
          value={config.label}
          onChange={(e) => onChange("label", e.target.value)}
          placeholder="e.g. Cost ($)"
          inputProps={{ maxLength: AXIS_LABEL_MAX_LENGTH }}
          sx={{ width: 180, "& .MuiOutlinedInput-root": { fontSize: "11px" } }}
        />
      </Stack>

      {/* Unit */}
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        sx={{ mb: 1.5 }}
      >
        <Typography variant="body2" color="text.secondary">
          Unit
        </Typography>
        <TextField
          select
          size="small"
          value={
            UNIT_PRESETS.some((u) => u.value === config.unit)
              ? config.unit
              : "custom"
          }
          onChange={(e) =>
            onChange("unit", e.target.value === "custom" ? "" : e.target.value)
          }
          sx={{ width: 180, "& .MuiOutlinedInput-root": { fontSize: "11px" } }}
        >
          {UNIT_PRESETS.map((opt) => (
            <MenuItem key={opt.value} value={opt.value}>
              {opt.label}
            </MenuItem>
          ))}
          <MenuItem value="custom">Custom</MenuItem>
        </TextField>
      </Stack>

      {/* Prefix / Suffix */}
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        sx={{ mb: 1.5 }}
      >
        <Typography variant="body2" color="text.secondary">
          Prefix / Suffix
        </Typography>
        <ToggleButtons
          options={[
            { label: "Prefix", value: "prefix" },
            { label: "Suffix", value: "suffix" },
          ]}
          value={config.prefixSuffix}
          onChange={(v) => onChange("prefixSuffix", v)}
          theme={theme}
        />
      </Stack>

      {/* Abbreviation */}
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        sx={{ mb: 1.5 }}
      >
        <Typography variant="body2" color="text.secondary">
          Abbreviation
        </Typography>
        <ToggleButtons
          options={[
            { label: "Yes", value: true },
            { label: "No", value: false },
          ]}
          value={config.abbreviation}
          onChange={(v) => onChange("abbreviation", v)}
          theme={theme}
        />
      </Stack>

      {/* Decimals */}
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        sx={{ mb: 1.5 }}
      >
        <Typography variant="body2" color="text.secondary">
          Decimals
        </Typography>
        <ToggleButtons
          options={[
            {
              label: "\u2190 .0",
              value: Math.max(0, (config.decimals ?? DEFAULT_DECIMALS) - 1),
            },
            {
              label: ".00 \u2192",
              value: (config.decimals ?? DEFAULT_DECIMALS) + 1,
            },
          ]}
          value={null}
          onChange={(v) => onChange("decimals", Math.max(0, Math.min(6, v)))}
          theme={theme}
        />
      </Stack>

      {/* Preview */}
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        sx={{ mb: 1.5 }}
      >
        <Typography variant="body2" color="text.secondary">
          Preview
        </Typography>
        <Typography variant="body2" fontWeight={500}>
          {(() => {
            const sample = 1250000;
            return formatValueWithConfig(sample, config, {
              fallbackDecimals: DEFAULT_DECIMALS,
            });
          })()}
        </Typography>
      </Stack>

      {/* Threshold Bounds */}
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        sx={{ mb: 1.5 }}
      >
        <Typography variant="body2" color="text.secondary">
          Threshold Bounds
        </Typography>
        <Stack direction="row" gap={0.5}>
          <TextField
            size="small"
            value={config.min}
            onChange={(e) => onChange("min", e.target.value)}
            placeholder="Min"
            sx={{ width: 80, "& .MuiOutlinedInput-root": { fontSize: "11px" } }}
          />
          <TextField
            size="small"
            value={config.max}
            onChange={(e) => onChange("max", e.target.value)}
            placeholder="Max"
            sx={{ width: 80, "& .MuiOutlinedInput-root": { fontSize: "11px" } }}
          />
        </Stack>
      </Stack>

      {/* Out of Bounds */}
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        sx={{ mb: 1.5 }}
      >
        <Typography variant="body2" color="text.secondary">
          Out of Bounds
        </Typography>
        <ToggleButtons
          options={[
            { label: "Visible", value: "visible" },
            { label: "Hidden", value: "hidden" },
          ]}
          value={config.outOfBounds}
          onChange={(v) => onChange("outOfBounds", v)}
          theme={theme}
        />
      </Stack>

      {/* Scale */}
      <Stack direction="row" justifyContent="space-between" alignItems="center">
        <Typography variant="body2" color="text.secondary">
          Scale
        </Typography>
        <ToggleButtons
          options={[
            { label: "Linear", value: "linear" },
            { label: "Logarithmic", value: "logarithmic" },
          ]}
          value={config.scale}
          onChange={(v) => onChange("scale", v)}
          theme={theme}
        />
      </Stack>
    </Box>
  );
}

AxisSection.propTypes = {
  title: PropTypes.string.isRequired,
  config: PropTypes.object.isRequired,
  onChange: PropTypes.func.isRequired,
  theme: PropTypes.object.isRequired,
  showReset: PropTypes.bool,
  onReset: PropTypes.func,
};

function AggregationPicker({
  value,
  onChange,
  extraOptions,
  allowedAggregations,
  disabled = false,
}) {
  const [anchorEl, setAnchorEl] = useState(null);
  const [showPercentiles, setShowPercentiles] = useState(false);

  const handleOpen = (e) => {
    if (disabled) return;
    setAnchorEl(e.currentTarget);
    setShowPercentiles(false);
  };

  const handleClose = () => {
    setAnchorEl(null);
    setShowPercentiles(false);
  };

  const handleSelect = (val) => {
    onChange(val);
    handleClose();
  };

  const allAggs = extraOptions
    ? [...ALL_AGGREGATIONS, ...extraOptions]
    : ALL_AGGREGATIONS;
  const allowedSet = allowedAggregations?.length
    ? new Set(allowedAggregations)
    : null;
  const primaryAggs = allowedSet
    ? AGGREGATION_OPTIONS.filter((opt) => allowedSet.has(opt.value))
    : AGGREGATION_OPTIONS;
  const allowedExtraOptions = allowedSet
    ? (extraOptions || []).filter((opt) => allowedSet.has(opt.value))
    : extraOptions;
  const percentileAggs = allowedSet
    ? PERCENTILE_OPTIONS.filter((opt) => allowedSet.has(opt.value))
    : PERCENTILE_OPTIONS;
  const visibleAggs = allowedSet
    ? [...primaryAggs, ...(allowedExtraOptions || []), ...percentileAggs]
    : allAggs;
  const current = visibleAggs.find((a) => a.value === value);
  const open = Boolean(anchorEl);

  return (
    <>
      <Chip
        label={current?.label || value}
        size="small"
        variant="outlined"
        disabled={disabled}
        onClick={disabled ? undefined : handleOpen}
        deleteIcon={
          disabled ? undefined : (
            <Iconify icon="solar:alt-arrow-down-linear" width={13} />
          )
        }
        onDelete={disabled ? undefined : handleOpen}
        sx={{ mt: 1, cursor: disabled ? "default" : "pointer" }}
      />
      <Popper
        open={open}
        anchorEl={anchorEl}
        placement="bottom-start"
        sx={{ zIndex: 1400 }}
      >
        <ClickAwayListener onClickAway={handleClose}>
          <Paper elevation={8} sx={{ minWidth: 180, overflow: "hidden" }}>
            {!showPercentiles ? (
              <List dense disablePadding>
                {primaryAggs.map((opt) => (
                  <ListItemButton
                    key={opt.value}
                    selected={value === opt.value}
                    onClick={() => handleSelect(opt.value)}
                    sx={{ py: 0.75 }}
                  >
                    <ListItemText
                      primary={opt.label}
                      primaryTypographyProps={{
                        variant: "body2",
                        fontSize: "11px",
                      }}
                    />
                  </ListItemButton>
                ))}
                {allowedExtraOptions && allowedExtraOptions.length > 0 && (
                  <>
                    <Divider />
                    {allowedExtraOptions.map((opt) => (
                      <ListItemButton
                        key={opt.value}
                        selected={value === opt.value}
                        onClick={() => handleSelect(opt.value)}
                        sx={{ py: 0.75 }}
                      >
                        <ListItemText
                          primary={opt.label}
                          primaryTypographyProps={{
                            variant: "body2",
                            fontSize: "11px",
                          }}
                        />
                      </ListItemButton>
                    ))}
                  </>
                )}
                {percentileAggs.length > 0 && (
                  <>
                    <Divider />
                    <ListItemButton
                      onClick={() => setShowPercentiles(true)}
                      sx={{ py: 0.75 }}
                    >
                      <ListItemText
                        primary="Percentile"
                        primaryTypographyProps={{
                          variant: "body2",
                          fontSize: "11px",
                          fontWeight: percentileAggs.some(
                            (p) => p.value === value,
                          )
                            ? 600
                            : 400,
                        }}
                      />
                      <Iconify
                        icon="solar:alt-arrow-right-linear"
                        width={14}
                        sx={{ color: "text.secondary" }}
                      />
                    </ListItemButton>
                  </>
                )}
              </List>
            ) : (
              <List dense disablePadding>
                <ListItemButton
                  onClick={() => setShowPercentiles(false)}
                  sx={{ py: 0.75 }}
                >
                  <Iconify
                    icon="solar:alt-arrow-left-linear"
                    width={14}
                    sx={{ color: "text.secondary", mr: 0.5 }}
                  />
                  <ListItemText
                    primary="Percentile"
                    primaryTypographyProps={{
                      variant: "body2",
                      fontSize: "11px",
                      fontWeight: 600,
                    }}
                  />
                </ListItemButton>
                <Divider />
                {percentileAggs.map((opt) => (
                  <ListItemButton
                    key={opt.value}
                    selected={value === opt.value}
                    onClick={() => handleSelect(opt.value)}
                    sx={{ py: 0.75 }}
                  >
                    <ListItemText
                      primary={opt.label}
                      primaryTypographyProps={{
                        variant: "body2",
                        fontSize: "11px",
                      }}
                    />
                  </ListItemButton>
                ))}
              </List>
            )}
          </Paper>
        </ClickAwayListener>
      </Popper>
    </>
  );
}

AggregationPicker.propTypes = {
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  extraOptions: PropTypes.arrayOf(
    PropTypes.shape({
      label: PropTypes.string.isRequired,
      value: PropTypes.string.isRequired,
    }),
  ),
  allowedAggregations: PropTypes.arrayOf(PropTypes.string),
  disabled: PropTypes.bool,
};

const inferFilterValueStorageType = (value, configuredType) => {
  if (["string", "number", "boolean", "array"].includes(configuredType)) {
    return configuredType;
  }
  if (typeof value === "number") return "number";
  if (typeof value === "boolean") return "boolean";
  return "string";
};

const selectedEntriesFromFilter = (filter) => {
  const values = Array.isArray(filter?.value) ? filter.value : [];
  const valueTypes = Array.isArray(filter?.valueTypes) ? filter.valueTypes : [];
  return values.map((value, index) => ({
    value,
    // Array membership keeps its scalar member values, but option identity
    // carries the array storage family, not persisted scalar type tags.
    type: inferFilterValueStorageType(
      value,
      filter?.dataType === "array" ? "array" : valueTypes[index],
    ),
  }));
};

const filterValuePickerScopeKey = (filter, source) =>
  JSON.stringify([
    source,
    filter?.property_id || filter?.propertyId || filter?.registryId || null,
    filter?.metric_name ||
      filter?.metricName ||
      filter?.field ||
      filter?.name ||
      filter?.id ||
      null,
    filter?.metric_type || filter?.metricType || filter?.type || null,
    filter?.dataType || null,
    filter?.value || [],
    filter?.valueTypes || [],
  ]);

// Filter value picker popup — fetches distinct values for a given attribute
export function FilterValuePickerPopup({
  anchorEl,
  filter,
  onClose,
  onApply,
  source,
}) {
  const theme = useTheme();
  const [search, setSearch] = useState("");
  const [selectedEntries, setSelectedEntries] = useState(() =>
    selectedEntriesFromFilter(filter),
  );
  const valueOptionsListRef = useRef(null);
  const selectionScopeKey = filterValuePickerScopeKey(filter, source);
  const filterRef = useRef(filter);
  filterRef.current = filter;
  useEffect(() => {
    setSearch("");
    setSelectedEntries(selectedEntriesFromFilter(filterRef.current));
  }, [selectionScopeKey]);
  const optionStorageType = (option) => {
    return inferFilterValueStorageType(
      option?.value,
      option?.type || filter?.dataType,
    );
  };
  const selectedIdentity = (value, valueType) =>
    `${valueType}:${typeof value}:${JSON.stringify(value)}`;
  const isSelected = (value, valueType) => {
    const identity = selectedIdentity(value, valueType);
    return selectedEntries.some(
      (entry) => selectedIdentity(entry.value, entry.type) === identity,
    );
  };

  // Backend search (custom attributes) reaches values outside the fetched
  // page and the default lookback; the client-side filter below stays as the
  // instant layer on top of whatever is already loaded.
  const exactValueMaxUtf8Bytes =
    filter?.type === "custom_attribute"
      ? TYPED_ATTRIBUTE_STRING_FILTER_MAX_UTF8_BYTES
      : FILTER_STRING_MAX_UTF8_BYTES;
  const exactSearchValue = search.trim();
  const exactSearchValueTooLong =
    getUtf8ByteLength(exactSearchValue) > exactValueMaxUtf8Bytes;
  const debouncedSearch = useDebounce(search, FILTER_VALUE_SEARCH_DEBOUNCE_MS);
  const {
    options,
    isLoading,
    isError,
    fetchNextPage,
    hasNextPage,
    continuationKey,
    isFetchingNextPage,
    isFetchNextPageError,
    queryReadState,
    cursorChainStopped,
    retryFreshPage,
    isRetryingFreshPage,
    refetch,
  } = useResolvedFilterOptions(
    filter,
    source,
    !exactSearchValueTooLong,
    exactSearchValueTooLong ? "" : debouncedSearch,
    exactSearchValueTooLong ? "" : search,
  );
  const retryValues = retryFreshPage || refetch;
  const readMessage = exactSearchValueTooLong
    ? `Enter a value no longer than ${exactValueMaxUtf8Bytes.toLocaleString(
        "en-US",
      )} UTF-8 bytes.`
    : getFilterValueReadMessage(isError ? "error" : queryReadState);

  const filteredOptions = useMemo(() => {
    if (exactSearchValueTooLong) return [];
    if (!search) return options;
    const q = search.toLowerCase();
    return options.filter((option) =>
      [option?.label, option?.value, option?.description].some((candidate) =>
        String(candidate ?? "")
          .toLowerCase()
          .includes(q),
      ),
    );
  }, [exactSearchValueTooLong, options, search]);
  const searchMatchesLoadedOption = options.some((option) =>
    [option?.value, option?.label].some(
      (candidate) =>
        String(candidate ?? "")
          .trim()
          .toLocaleLowerCase() === exactSearchValue.toLocaleLowerCase(),
    ),
  );
  const canSpecifyExactValue = Boolean(
    exactSearchValue && !exactSearchValueTooLong && !searchMatchesLoadedOption,
  );

  const toggleValue = (value, valueType) => {
    const identity = selectedIdentity(value, valueType);
    setSelectedEntries((previous) =>
      previous.some(
        (entry) => selectedIdentity(entry.value, entry.type) === identity,
      )
        ? previous.filter(
            (entry) => selectedIdentity(entry.value, entry.type) !== identity,
          )
        : [...previous, { value, type: valueType }],
    );
  };

  const toggleAll = () => {
    const entries = filteredOptions.map((option) => ({
      value: option.value,
      type: optionStorageType(option),
    }));
    const visibleIdentities = new Set(
      entries.map((entry) => selectedIdentity(entry.value, entry.type)),
    );
    setSelectedEntries((previous) => {
      const selectedIdentities = new Set(
        previous.map((entry) => selectedIdentity(entry.value, entry.type)),
      );
      const allVisibleSelected =
        entries.length > 0 &&
        entries.every((entry) =>
          selectedIdentities.has(selectedIdentity(entry.value, entry.type)),
        );
      if (allVisibleSelected) {
        return previous.filter(
          (entry) =>
            !visibleIdentities.has(selectedIdentity(entry.value, entry.type)),
        );
      }
      return [
        ...previous,
        ...entries.filter(
          (entry) =>
            !selectedIdentities.has(selectedIdentity(entry.value, entry.type)),
        ),
      ];
    });
  };

  const exactValueType = ["string", "number", "boolean", "array"].includes(
    filter?.dataType,
  )
    ? filter.dataType
    : "string";
  const allFilteredSelected =
    filteredOptions.length > 0 &&
    filteredOptions.every((option) =>
      isSelected(option.value, optionStorageType(option)),
    );
  const someFilteredSelected = filteredOptions.some((option) =>
    isSelected(option.value, optionStorageType(option)),
  );

  return (
    // The shared shell owns positioning, click-away and Escape handling.
    <FilterValuePickerFrame onClose={onClose} anchorEl={anchorEl}>
      {/* Search */}
      <Box sx={{ p: 1.5 }}>
        <TextField
          size="small"
          fullWidth
          placeholder="Search..."
          value={search}
          onChange={(e) =>
            setSearch(
              String(e.target.value ?? "").slice(0, exactValueMaxUtf8Bytes + 1),
            )
          }
          autoFocus
          InputProps={{
            startAdornment: (
              <InputAdornment position="start">
                <Iconify
                  icon="solar:magnifier-linear"
                  width={14}
                  sx={{ color: "text.disabled" }}
                />
              </InputAdornment>
            ),
          }}
        />
      </Box>
      <Divider />

      {readMessage && (
        <Stack
          role="status"
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1}
          sx={{ px: 1.5, py: 1 }}
        >
          <Typography variant="caption" color="warning.main">
            {readMessage}
          </Typography>
          {cursorChainStopped && (
            <Button
              size="small"
              disabled={isRetryingFreshPage}
              onClick={() =>
                void Promise.resolve(retryValues?.()).catch(() => {})
              }
            >
              {isRetryingFreshPage ? "Retrying…" : "Retry"}
            </Button>
          )}
        </Stack>
      )}

      {/* Select all */}
      <ButtonBase
        component="div"
        onClick={toggleAll}
        sx={{
          justifyContent: "flex-start",
          textAlign: "left",
          display: "flex",
          alignItems: "center",
          gap: 1,
          px: 2,
          py: 1,
          cursor: "pointer",
          bgcolor: someFilteredSelected ? "action.selected" : "transparent",
          "&:hover": { bgcolor: "action.hover" },
        }}
      >
        <Checkbox
          size="small"
          checked={allFilteredSelected}
          indeterminate={someFilteredSelected && !allFilteredSelected}
          sx={{ p: 0 }}
        />
        <Typography variant="body2" fontWeight={600} color="primary.main">
          Select all in list ({filteredOptions.length})
        </Typography>
      </ButtonBase>
      <Divider />

      {/* Options list */}
      <Box
        ref={valueOptionsListRef}
        sx={{ flex: 1, overflow: "auto", maxHeight: 240 }}
      >
        {canSpecifyExactValue && (
          <ButtonBase
            component="div"
            {...replayBlockProps()}
            data-widget-filter-exact-value={exactSearchValue}
            onClick={() => toggleValue(exactSearchValue, exactValueType)}
            sx={{
              justifyContent: "flex-start",
              textAlign: "left",
              display: "flex",
              alignItems: "center",
              gap: 1,
              px: 2,
              py: 0.75,
              cursor: "pointer",
              bgcolor: isSelected(exactSearchValue, exactValueType)
                ? "action.selected"
                : "transparent",
              "&:hover": { bgcolor: "action.hover" },
            }}
          >
            <Checkbox
              size="small"
              checked={isSelected(exactSearchValue, exactValueType)}
              sx={{ p: 0 }}
            />
            <Typography
              variant="body2"
              noWrap
              title={`Specify: ${exactSearchValue}`}
              sx={{ minWidth: 0, fontSize: "11px" }}
            >
              Specify: <strong>{exactSearchValue}</strong>
            </Typography>
          </ButtonBase>
        )}
        {isLoading ? (
          <Box sx={{ p: 2, textAlign: "center" }}>
            <CircularProgress size={20} />
          </Box>
        ) : isError && options.length === 0 ? (
          <Stack sx={{ p: 2 }} spacing={1} alignItems="center">
            <Typography variant="body2" color="warning.main">
              Values could not be loaded. Retry this exact page.
            </Typography>
            <Button
              size="small"
              disabled={isRetryingFreshPage}
              onClick={() =>
                void Promise.resolve(retryValues?.()).catch(() => {})
              }
            >
              {isRetryingFreshPage ? "Retrying…" : "Retry"}
            </Button>
          </Stack>
        ) : filteredOptions.length === 0 && !canSpecifyExactValue ? (
          <Box sx={{ p: 2, textAlign: "center" }}>
            <Typography variant="body2" color="text.disabled">
              No values found
            </Typography>
          </Box>
        ) : (
          filteredOptions.map((opt) => (
            <ButtonBase
              component="div"
              key={`${opt.type || ""}:${typeof opt.value}:${JSON.stringify(opt.value)}`}
              onClick={() => toggleValue(opt.value, optionStorageType(opt))}
              sx={{
                justifyContent: "flex-start",
                textAlign: "left",
                display: "flex",
                alignItems: "center",
                gap: 1,
                px: 2,
                py: 0.75,
                cursor: "pointer",
                "&:hover": { bgcolor: "action.hover" },
                bgcolor: isSelected(opt.value, optionStorageType(opt))
                  ? "action.selected"
                  : "transparent",
              }}
            >
              <Checkbox
                size="small"
                checked={isSelected(opt.value, optionStorageType(opt))}
                sx={{ p: 0 }}
              />
              <Typography
                variant="body2"
                noWrap
                title={String(opt.label ?? opt.value ?? "")}
                sx={{ minWidth: 0, fontSize: "11px" }}
              >
                {opt.label || opt.value}
              </Typography>
            </ButtonBase>
          ))
        )}
        <BoundedCursorPaginationControl
          key={`${filterValuePickerScopeKey(filter, source)}:${debouncedSearch}`}
          rootRef={valueOptionsListRef}
          testId="widget-filter-value-pagination-sentinel"
          loadingLabel="Loading more values…"
          retryLabel="Retry next page"
          errorMessage="The next page failed. Loaded values remain available."
          channels={[
            {
              channelKey: "widget-filter-values",
              hasNextPage: Boolean(hasNextPage),
              continuationKey,
              isFetching: isFetchingNextPage,
              error: isFetchNextPageError,
              loadNextPage: fetchNextPage,
            },
          ]}
        />
      </Box>

      {/* Add button */}
      <Box sx={{ p: 1.5, borderTop: `1px solid ${theme.palette.divider}` }}>
        <Button
          fullWidth
          variant="contained"
          onClick={() =>
            onApply(
              selectedEntries.map(({ value }) => value),
              selectedEntries.map(({ type }) => type),
            )
          }
          disabled={selectedEntries.length === 0}
        >
          Add
        </Button>
      </Box>
    </FilterValuePickerFrame>
  );
}

FilterValuePickerPopup.propTypes = {
  anchorEl: PropTypes.object,
  filter: PropTypes.object,
  onClose: PropTypes.func.isRequired,
  onApply: PropTypes.func.isRequired,
  source: PropTypes.string.isRequired,
};

export default function WidgetEditorView() {
  const routeParams = useParams();
  const workspace = useWorkspace();
  // Each workspace and widget route gets its own editor instance, so no
  // draft, filter or value lookup carries over from the previous one.
  const editorKey = JSON.stringify([
    workspace.currentWorkspaceId,
    routeParams.dashboardId,
    routeParams.widgetId,
  ]);
  return <WidgetEditorBody key={editorKey} />;
}

function WidgetEditorBody() {
  const theme = useTheme();
  const navigate = useNavigate();
  const { dashboardId, widgetId } = useParams();
  const { currentWorkspaceId } = useWorkspace();
  const [searchParams] = useSearchParams();
  const { enqueueSnackbar } = useSnackbar();
  const [createdWidgetId, setCreatedWidgetId] = useState(null);
  const effectiveWidgetId = createdWidgetId || widgetId;
  const isEditing = effectiveWidgetId && effectiveWidgetId !== "new";
  const isRouteEditing = Boolean(widgetId && widgetId !== "new");

  const { canDelete, isReadOnly } = useCanEditDashboard();

  const {
    data: dashboard,
    isLoading: isDashboardLoading,
    isError: isDashboardError,
    error: dashboardError,
    refetch: refetchDashboard,
  } = useDashboardDetail(dashboardId);

  // Auto-resolve and switch workspace when a dashboard 404s because it
  // belongs to a different workspace than the one the user is currently in.
  const {
    isResolving: isResolvingWorkspace,
    isSwitching: isSwitchingWorkspace,
    resolveAttempted: resolveAttemptedWorkspace,
    resolveError: resolveWorkspaceError,
    switchError: switchWorkspaceError,
    retryResolve: retryResolveWorkspace,
  } = useCrossWorkspaceRecovery({
    dashboardId,
    isError: isDashboardError,
    error: dashboardError,
    isLoading: isDashboardLoading,
  });
  // A transient resolve failure (network / 5xx) must not render as
  // "not found" — it falls through to the editorLoadState error branch
  // with the retry UI. A failed workspace switch is the same: the dashboard
  // exists, the user just could not be moved to it.
  const resolveWorkspaceFailedTransiently =
    (Boolean(resolveWorkspaceError) &&
      resolveWorkspaceError?.statusCode !== 404) ||
    Boolean(switchWorkspaceError);
  const createMutation = useCreateWidget();
  const updateMutation = useUpdateWidget();
  const deleteMutation = useDeleteWidget();
  const queryMutation = useDashboardQuery();
  const mutateDashboardQuery = queryMutation.mutate;
  const resetDashboardQuery = queryMutation.reset;
  const { data: simulationAgents = [] } = useSimulationAgents();
  const [lastExactPreview, setLastExactPreview] = useState(null);
  const currentPreviewSignatureRef = useRef("");
  const previewPollTimerRef = useRef(null);
  const previewRequestControllerRef = useRef(null);
  const previewRequestTimerRef = useRef(null);
  const previewGenerationRef = useRef(0);
  const [isPreviewRefreshing, setIsPreviewRefreshing] = useState(false);
  const [previewFailed, setPreviewFailed] = useState(false);

  // Build a map: agent_definition_id → observability project for cross-source correlation
  const simAgentObsMap = useMemo(
    () => buildSimAgentObsMap(simulationAgents),
    [simulationAgents],
  );

  // Form state
  const [chartName, setChartName] = useState("");
  const [chartDescription, setChartDescription] = useState("");
  const [editingName, setEditingName] = useState(false);
  const [descOpen, setDescOpen] = useState(false);
  const descSlotRef = useRef(null);
  const trimmedDescription = (chartDescription || "").trim();
  const [moreMenuAnchor, setMoreMenuAnchor] = useState(null);
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);

  const incomingTimePreset = searchParams.get("timePreset");
  // Exact custom bounds the dashboard linked here with. The return link
  // carries them back unchanged, so the dashboard reopens on the same range.
  const linkedCustomRange = useMemo(
    () => dashboardCustomDates(searchParams),
    [searchParams],
  );
  const returnSearch = dashboardTimeSearch(
    incomingTimePreset,
    linkedCustomRange,
  );
  const dashboardDetailUrl = `${paths.dashboard.dashboards.detail(dashboardId)}${returnSearch}`;

  const confirmDeleteWidget = () => {
    if (!isEditing) {
      setConfirmDeleteOpen(false);
      return;
    }
    deleteMutation.mutate(
      { dashboardId, widgetId: effectiveWidgetId },
      {
        onSuccess: () => {
          enqueueSnackbar("Widget deleted", { variant: "success" });
          navigate(dashboardDetailUrl);
        },
        // Close once the request settles, not before it starts.
        onSettled: () => setConfirmDeleteOpen(false),
      },
    );
  };

  const [timePreset, setTimePreset] = useState(incomingTimePreset || "30D");
  const [granularity, setGranularity] = useState(
    () => PRESET_DEFAULT_GRANULARITY[incomingTimePreset || "30D"] || "day",
  );
  const [chartType, setChartType] = useState("line");
  const [metrics, setMetrics] = useState([]);
  const [filters, setFilters] = useState([]);
  // The widget's saved project bounds (query_config.project_ids).
  const [widgetProjectIds, setWidgetProjectIds] = useState([]);
  const [breakdowns, setBreakdowns] = useState([]);
  const [groupByLimit, setGroupByLimit] = useState(null);
  const supportsTopValues =
    chartType !== DISTRIBUTION_CHART_TYPE &&
    metrics.length > 0 &&
    metrics.every(
      (metric) =>
        ["system", "system_metric", "custom_attribute"].includes(metric.type) &&
        (!metric.source || metric.source === "traces"),
    );
  const [rightTab, setRightTab] = useState(0);
  // Shared picker state: used for metric, filter, and breakdown pickers
  const [pickerOpen, setPickerOpen] = useState(false);
  const [pickerCatalogSession, setPickerCatalogSession] = useState(0);
  const [pickerAnchor, setPickerAnchor] = useState(null);
  const [pickerCategory, setPickerCategory] = useState("all");
  const [pickerSearch, setPickerSearch] = useState("");
  const [debouncedPickerSearch, setDebouncedPickerSearch] = useState("");
  // pickerMode: "metric" | "filter" | "breakdown" | "metric_filter"
  const [pickerMode, setPickerMode] = useState("metric");
  // For filter/breakdown: which index we're editing (null = adding new)
  const [pickerTargetIndex, setPickerTargetIndex] = useState(null);
  // For metric_filter picker: which metric index we're adding a filter to
  const [pickerMetricIndex, setPickerMetricIndex] = useState(null);
  // A skill field picked for an existing filter: the value picker edits this
  // draft, and the filter is replaced only once new values are added.
  const [skillFieldDraft, setSkillFieldDraft] = useState(null);
  // Per-metric filter value picker state
  const [mfValueAnchor, setMfValueAnchor] = useState(null);
  const [mfValueTarget, setMfValueTarget] = useState(null); // { metricIdx, filterIdx }
  const mfValueRefs = useRef({});
  const [initialized, setInitialized] = useState(false);
  const [templateMenuAnchor, setTemplateMenuAnchor] = useState(null);

  const applyWidgetTemplate = useCallback((template) => {
    const qc = template.queryConfig || {};
    const cc = template.chartConfig || {};
    setChartName(template.name || "");
    setChartDescription(template.description || "");
    setTimePreset(qc.timeRange?.preset || "7D");
    setCustomDateRange(null);
    setGranularity(qc.granularity || "day");
    setChartType(cc.chartType || "line");
    setMetrics(
      (qc.metrics || []).map((m) => ({
        ...restoreWidgetQueryItem(m, m.source || "traces", "number"),
        filters: [],
      })),
    );
    setFilters([]);
    setBreakdowns(
      (qc.breakdowns || []).map((b) =>
        restoreWidgetQueryItem(b, b.source || "traces", "string"),
      ),
    );
    setTemplateMenuAnchor(null);
    setInitialized(true);
  }, []);
  // "chart" = chart only, "split-chart" = chart bigger, "split-table" = table bigger, "table" = table only
  const [viewMode, setViewMode] = useState("split-chart");
  const [chartHeight, setChartHeight] = useState(300);
  const [isDragging, setIsDragging] = useState(false);
  const [tableSearch, setTableSearch] = useState("");
  const [visibleSeries, setVisibleSeries] = useState(null); // null = all visible, Set = selected indices
  // Saved selection keys, applied once previewSeries loads.
  const pendingVisibleSeriesRef = useRef(undefined);
  const [isDatePickerOpen, setIsDatePickerOpen] = useState(false);
  // The custom range as exact [start, end] wire bounds. They are sent and
  // saved as they are until the user picks new dates.
  const [customDateRange, setCustomDateRange] = useState(linkedCustomRange);
  // Millisecond Dates derived from those bounds, used only by the calendar,
  // the range label and granularity.
  const calendarDates = useMemo(
    () => dashboardDisplayDates(customDateRange),
    [customDateRange],
  );
  const customDateAnchorRef = useRef(null);
  const lineChartRef = useRef(null);
  // Stable ancestor for the tooltip-clamp observer: lineChartRef only mounts
  // once the preview query resolves, but this container is present from the
  // first render.
  const chartAncestorRef = useRef(null);
  const saveNavTimerRef = useRef(null);
  useEffect(() => () => clearTimeout(saveNavTimerRef.current), []);

  // Auto-set granularity when time preset changes
  const customDays = calendarDates
    ? Math.ceil((calendarDates[1] - calendarDates[0]) / (1000 * 60 * 60 * 24))
    : null;
  const allowedGranularities = useMemo(
    () => getAllowedGranularities(timePreset, customDays),
    [timePreset, customDays],
  );

  useEffect(() => {
    if (timePreset === "custom") {
      // For custom, pick a sensible default based on range
      if (customDays != null) {
        const def =
          customDays <= 1
            ? "hour"
            : customDays <= 7
              ? "day"
              : customDays <= 90
                ? "day"
                : "month";
        setGranularity((prev) => {
          const allowed = getAllowedGranularities("custom", customDays);
          if (allowed.some((g) => g.value === prev)) return prev;
          return def;
        });
      }
    }
  }, [timePreset, customDays]);

  // Filter value picker state
  const [filterValueAnchor, setFilterValueAnchor] = useState(null);
  const [filterValueIndex, setFilterValueIndex] = useState(null); // which filter is open
  const [_filterValueSearch, setFilterValueSearch] = useState("");
  const [pendingFilterOpen, setPendingFilterOpen] = useState(null); // index of filter to auto-open value picker
  const filterValueRefs = useRef({}); // refs to "Select value..." elements

  // Auto-open value picker for newly added filter
  useEffect(() => {
    if (pendingFilterOpen == null) return;
    const timer = setTimeout(() => {
      const el = filterValueRefs.current[pendingFilterOpen];
      if (el) {
        setFilterValueAnchor(el);
        setFilterValueIndex(pendingFilterOpen);
        setFilterValueSearch("");
      }
      setPendingFilterOpen(null);
    }, 150);
    return () => clearTimeout(timer);
  }, [pendingFilterOpen]);

  // Debounce picker search for server-side filtering
  useEffect(() => {
    const timer = setTimeout(() => {
      setDebouncedPickerSearch(pickerSearch);
    }, 300);
    return () => clearTimeout(timer);
  }, [pickerSearch]);

  const preservedDashboardAttributeKeys = useMemo(() => {
    const keys = new Set();
    const append = (option) => {
      if (option?.type === "custom_attribute" && option.id) {
        keys.add(option.id);
      }
    };
    metrics.forEach((metric) => {
      append(metric);
      (metric.filters || []).forEach(append);
    });
    filters.forEach(append);
    breakdowns.forEach(append);
    return [...keys];
  }, [breakdowns, filters, metrics]);

  const trimmedPickerSearch = pickerSearch.trim();
  const trimmedDebouncedPickerSearch = debouncedPickerSearch.trim();
  const pickerSearchSettled =
    trimmedPickerSearch === trimmedDebouncedPickerSearch;
  const baseWidgetCatalogRequest = useMemo(
    () =>
      getWidgetMetricCatalogRequest({
        pickerCategory: "all",
        search: "",
        pickerOpen,
        pickerMode,
      }),
    [pickerOpen, pickerMode],
  );
  const scopedWidgetCatalogRequest = useMemo(
    () =>
      getWidgetMetricCatalogRequest({
        pickerCategory,
        search: trimmedDebouncedPickerSearch,
        pickerOpen,
        pickerMode,
      }),
    [pickerCategory, trimmedDebouncedPickerSearch, pickerOpen, pickerMode],
  );
  const allSearchWidgetCatalogRequest = useMemo(
    () =>
      getWidgetMetricCatalogRequest({
        pickerCategory: "all",
        search: trimmedDebouncedPickerSearch,
        pickerOpen,
        pickerMode,
      }),
    [trimmedDebouncedPickerSearch, pickerOpen, pickerMode],
  );
  const scopedWidgetCatalogActive = Boolean(
    pickerCategory !== "all" || trimmedDebouncedPickerSearch,
  );

  // Keep the unsearched All lane mounted as the stable exact-count baseline.
  // Search/category requests use an independent cache lane; once settled,
  // only that lane may own rows and cursor state.
  const basePropertyCatalog = usePropertyCatalog({
    category: baseWidgetCatalogRequest.category,
    source: baseWidgetCatalogRequest.source,
    search: baseWidgetCatalogRequest.search,
    role: baseWidgetCatalogRequest.role,
    dashboardQuery: baseWidgetCatalogRequest.dashboardQuery,
    pageSize: baseWidgetCatalogRequest.pageSize,
    enabled: baseWidgetCatalogRequest.enabled,
    allowLegacyNotReadyFallback: true,
    fallbackScopeKey: `widget-property-catalog:${currentWorkspaceId || ""}:base`,
    cacheScopeKey: `widget-picker:${pickerCatalogSession}:base`,
  });
  const scopedPropertyCatalog = usePropertyCatalog({
    category: scopedWidgetCatalogRequest.category,
    source: scopedWidgetCatalogRequest.source,
    search: scopedWidgetCatalogRequest.search,
    role: scopedWidgetCatalogRequest.role,
    dashboardQuery: scopedWidgetCatalogRequest.dashboardQuery,
    pageSize: scopedWidgetCatalogRequest.pageSize,
    enabled: scopedWidgetCatalogRequest.enabled && scopedWidgetCatalogActive,
    allowLegacyNotReadyFallback: true,
    fallbackScopeKey: `widget-property-catalog:${currentWorkspaceId || ""}:scoped`,
    cacheScopeKey: `widget-picker:${pickerCatalogSession}:scoped`,
  });
  // Keep search-wide counts mounted independently from the selected category.
  // While All is selected this shares the scoped query key and is deduplicated;
  // after a category click it prevents scoped counts from replacing the All
  // breakdown shown in the sidebar.
  const allSearchPropertyCatalog = usePropertyCatalog({
    category: allSearchWidgetCatalogRequest.category,
    source: allSearchWidgetCatalogRequest.source,
    search: allSearchWidgetCatalogRequest.search,
    role: allSearchWidgetCatalogRequest.role,
    dashboardQuery: allSearchWidgetCatalogRequest.dashboardQuery,
    pageSize: allSearchWidgetCatalogRequest.pageSize,
    enabled: Boolean(
      allSearchWidgetCatalogRequest.enabled && trimmedDebouncedPickerSearch,
    ),
    allowLegacyNotReadyFallback: true,
    fallbackScopeKey: `widget-property-catalog:${currentWorkspaceId || ""}:all-search`,
    cacheScopeKey: `widget-picker:${pickerCatalogSession}:scoped`,
  });
  const baseLegacyMetricCatalog = useLegacyDashboardMetricsPaginated({
    ...baseWidgetCatalogRequest,
    enabled:
      baseWidgetCatalogRequest.enabled &&
      basePropertyCatalog.legacyFallbackRequired,
  });
  const scopedLegacyMetricCatalog = useLegacyDashboardMetricsPaginated({
    ...scopedWidgetCatalogRequest,
    enabled:
      scopedWidgetCatalogRequest.enabled &&
      scopedWidgetCatalogActive &&
      scopedPropertyCatalog.legacyFallbackRequired,
  });
  const baseUsesLegacyCatalog = basePropertyCatalog.legacyFallbackRequired;
  const scopedUsesLegacyCatalog = scopedPropertyCatalog.legacyFallbackRequired;
  const scopedRequestOwnsResults = Boolean(
    scopedWidgetCatalogActive && pickerSearchSettled,
  );
  const activeCatalogRequest = scopedRequestOwnsResults
    ? scopedWidgetCatalogRequest
    : baseWidgetCatalogRequest;
  const activePropertyCatalog = scopedRequestOwnsResults
    ? scopedPropertyCatalog
    : basePropertyCatalog;
  const activeLegacyMetricCatalog = scopedRequestOwnsResults
    ? scopedLegacyMetricCatalog
    : baseLegacyMetricCatalog;
  const activeUsesLegacyCatalog = scopedRequestOwnsResults
    ? scopedUsesLegacyCatalog
    : baseUsesLegacyCatalog;
  // A typed catalog-not-ready response is the only compatibility signal that
  // activates the retained workspace attribute endpoint. Its query remains
  // cursor-bounded and is disabled for ordinary catalog/network failures.
  const cursorAttributePickerActive = Boolean(
    pickerOpen && activeUsesLegacyCatalog,
  );
  const {
    filteredAttributes: cursorAttributes,
    inventoryControlProps: cursorAttributeControlProps,
  } = useLegacyCursorAttributeInventory({
    workspaceScope: true,
    workspaceScopeKey: currentWorkspaceId,
    rowType: "spans",
    discoveryMode: "filter",
    search: pickerSearch,
    preservedKeys: preservedDashboardAttributeKeys,
    enabled: cursorAttributePickerActive,
    pageSize: PROPERTY_CATALOG_PAGE_SIZE,
  });
  const activeRequestSettled = Boolean(
    pickerSearchSettled &&
      !activePropertyCatalog.isPlaceholderData &&
      (!activeUsesLegacyCatalog ||
        !activeLegacyMetricCatalog.isPlaceholderData),
  );
  const baseMetrics = baseUsesLegacyCatalog
    ? baseLegacyMetricCatalog.metrics
    : basePropertyCatalog.metrics;
  const scopedMetrics = scopedUsesLegacyCatalog
    ? scopedLegacyMetricCatalog.metrics
    : scopedPropertyCatalog.metrics;
  const paginatedMetrics = resolveWidgetCatalogResultMetrics({
    baseMetrics,
    scopedMetrics,
    scopedRequestActive: scopedRequestOwnsResults,
    requestSettled: activeRequestSettled,
  });
  const activeCategoryCounts = activeUsesLegacyCatalog
    ? null
    : activePropertyCatalog.categoryCounts;
  const activeCategoryCountsExact = Boolean(
    !activeUsesLegacyCatalog && activePropertyCatalog.categoryCountsExact,
  );
  const pickerSidebarCategoryCounts = resolveWidgetCatalogSidebarCounts({
    requestSettled: activeRequestSettled,
    search: trimmedDebouncedPickerSearch,
    baseCategoryCounts: basePropertyCatalog.categoryCounts,
    baseCategoryCountsExact: basePropertyCatalog.categoryCountsExact,
    allSearchCategoryCounts: allSearchPropertyCatalog.categoryCounts,
    allSearchCategoryCountsExact: allSearchPropertyCatalog.categoryCountsExact,
  });
  const pickerSidebarCategoryCountsExact = Boolean(pickerSidebarCategoryCounts);
  const activeCatalogLoading = isWidgetCatalogInventoryLoading({
    requestSettled: activeRequestSettled,
    usesLegacyCatalog: activeUsesLegacyCatalog,
    legacyCatalogLoading: activeLegacyMetricCatalog.isLoading,
    propertyCatalogLoading: activePropertyCatalog.isLoading,
    propertyCatalogSearchPending:
      activePropertyCatalog.isRemoteCatalogSearchPending,
    propertyCatalogNotReady: isPropertyCatalogNotReadyError(
      activePropertyCatalog.error,
    ),
  });
  // Retained skill filters narrow the metric choices here in the client, so
  // the server's count would overstate what the picker lists.
  const metricChoicesNarrowed =
    pickerMode === "metric" &&
    keepsSkillFilters(filters, metrics[pickerTargetIndex]);
  const paginatedTotal =
    !activeRequestSettled || activeCatalogLoading || metricChoicesNarrowed
      ? null
      : activeUsesLegacyCatalog
        ? activeLegacyMetricCatalog.total
        : getWidgetCatalogExactResultCount({
            request: activeCatalogRequest,
            countRequest: activeCategoryCountsExact
              ? activeCatalogRequest
              : trimmedDebouncedPickerSearch
                ? allSearchWidgetCatalogRequest
                : baseWidgetCatalogRequest,
            categoryCounts: activeCategoryCountsExact
              ? activeCategoryCounts
              : pickerSidebarCategoryCounts,
            categoryCountsExact:
              activeCategoryCountsExact || pickerSidebarCategoryCountsExact,
            requestSettled: activeRequestSettled,
            pickerMode,
            selectedBreakdowns: breakdowns,
          });
  const fetchNextPage = activeUsesLegacyCatalog
    ? activeLegacyMetricCatalog.fetchNextPage
    : activePropertyCatalog.fetchNextPage;
  const hasNextPage = activeRequestSettled
    ? activeUsesLegacyCatalog
      ? activeLegacyMetricCatalog.hasNextPage
      : Boolean(activePropertyCatalog.hasNextPage)
    : false;
  const catalogContinuationKey = activeRequestSettled
    ? activeUsesLegacyCatalog
      ? activeLegacyMetricCatalog.continuationKey
      : activePropertyCatalog.continuationKey
    : null;
  const isFetchingNextPage = Boolean(
    activeRequestSettled &&
      (activeUsesLegacyCatalog
        ? activeLegacyMetricCatalog.isFetchingNextPage
        : activePropertyCatalog.isFetchingNextPage),
  );
  const isFetchNextPageError = Boolean(
    activeRequestSettled &&
      (activeUsesLegacyCatalog
        ? activeLegacyMetricCatalog.isFetchNextPageError
        : activePropertyCatalog.isFetchNextPageError),
  );
  const isPaginatedLoading = Boolean(
    !activeRequestSettled || activeCatalogLoading,
  );

  const selectedMetricSources = useMemo(
    () => metrics.map(getWidgetMetricAdapterSource),
    [metrics],
  );
  const targetMetricSource =
    pickerMetricIndex == null
      ? null
      : getWidgetMetricAdapterSource(metrics[pickerMetricIndex] || {});
  const pickerCapabilityContext = useMemo(
    () => ({
      selectedMetricSources,
      selectedMetrics: metrics,
      selectedFilters: filters,
      selectedBreakdowns: breakdowns,
      metricTargetIndex: pickerMode === "metric" ? pickerTargetIndex : null,
      otherBreakdownCount: breakdowns.filter(
        (item, index) => item.id && index !== pickerTargetIndex,
      ).length,
      targetMetricSource,
    }),
    [
      metrics,
      filters,
      breakdowns,
      pickerMode,
      pickerTargetIndex,
      selectedMetricSources,
      targetMetricSource,
    ],
  );
  const catalogMetricOptions = useMemo(
    () =>
      buildWidgetCatalogPickerOptions({
        metrics: paginatedMetrics,
        pickerMode,
        pickerCategory,
        search: trimmedDebouncedPickerSearch,
        requestSettled: activeRequestSettled,
        ...pickerCapabilityContext,
      }),
    [
      activeRequestSettled,
      paginatedMetrics,
      pickerCategory,
      pickerMode,
      pickerCapabilityContext,
      trimmedDebouncedPickerSearch,
    ],
  );

  const cursorAttributeOptions = useMemo(
    () =>
      buildWidgetCursorAttributeOptions(cursorAttributes, pickerMode, {
        ...pickerCapabilityContext,
        pickerCategory,
      }),
    [cursorAttributes, pickerMode, pickerCategory, pickerCapabilityContext],
  );

  const skillTracesEnabled = useSkillTracesEnabled();
  const pickerMetricOptions = useMemo(
    () =>
      withDashboardSkillOptions(
        mergeWidgetCursorAttributeOptions(
          catalogMetricOptions,
          cursorAttributeOptions,
          cursorAttributePickerActive,
        ),
        {
          pickerMode,
          pickerCategory,
          search: trimmedDebouncedPickerSearch,
          enabled: skillTracesEnabled,
          filters,
          metrics,
          metricIndex: pickerMetricIndex,
          targetIndex: pickerTargetIndex,
        },
      ),
    [
      catalogMetricOptions,
      cursorAttributeOptions,
      cursorAttributePickerActive,
      pickerMode,
      pickerCategory,
      trimmedDebouncedPickerSearch,
      skillTracesEnabled,
      filters,
      metrics,
      pickerMetricIndex,
      pickerTargetIndex,
    ],
  );

  const isPickerInventoryLoading = isPaginatedLoading;

  // Chart tab — axis config
  const [axisConfig, setAxisConfig] = useState({
    leftY: {
      visible: true,
      label: "",
      unit: "",
      prefixSuffix: "prefix",
      abbreviation: true,
      decimals: DEFAULT_DECIMALS,
      min: "",
      max: "",
      outOfBounds: "visible",
      scale: "linear",
    },
    rightY: {
      visible: false,
      label: "",
      unit: "",
      prefixSuffix: "prefix",
      abbreviation: true,
      decimals: DEFAULT_DECIMALS,
      min: "",
      max: "",
      outOfBounds: "hidden",
      scale: "linear",
    },
    xAxis: { visible: true, label: "" },
    seriesAxis: {}, // { [series key]: "left" | "right" }; see getSeriesAxisKey
  });
  // Tracks the unit value we last auto-applied to ``axisConfig.leftY``.
  // Stored (rather than a single boolean) so we can tell the difference
  // between "user picked this manually" and "we set it on their behalf
  // when the metric set last changed". When the suggested unit changes
  // — e.g. swapping a ``duration`` (s) metric for an annotation (no
  // unit) — we reconcile the axis only if the current axis unit is the
  // one we last auto-applied; user-chosen units are never overwritten.
  const [autoAppliedLeftAxisUnit, setAutoAppliedLeftAxisUnit] = useState(null);
  const updateAxis = (axis, key, val) =>
    setAxisConfig((prev) => ({
      ...prev,
      [axis]: { ...prev[axis], [key]: val },
    }));
  // Saves the side under the series' stable key. `allSeries` is the unfiltered
  // preview list, which maps any index-keyed entries onto stable keys.
  const setSeriesAxis = (series, side, allSeries) =>
    setAxisConfig((prev) => {
      const newSeriesAxis = setSavedSeriesAxisSide(
        prev.seriesAxis,
        allSeries,
        series,
        side,
      );
      const hasAnyRight = Object.values(newSeriesAxis).some(
        (s) => s === "right",
      );
      return {
        ...prev,
        seriesAxis: newSeriesAxis,
        rightY: { ...prev.rightY, visible: hasAnyRight },
      };
    });

  // Initialize from existing widget when editing
  useEffect(() => {
    if (initialized) return;
    // A cached dashboard from another workspace or route must never seed
    // this editor.
    const otherWorkspace =
      Boolean(dashboard?.workspace) &&
      dashboard.workspace !== currentWorkspaceId;
    const otherRoute = Boolean(dashboard?.id) && dashboard.id !== dashboardId;
    if (otherWorkspace || otherRoute) return;
    if (isEditing && dashboard?.widgets) {
      const widget = dashboard.widgets.find((w) => w.id === widgetId);
      if (widget) {
        setChartName(widget.name || "");
        setChartDescription(widget.description || "");
        const qc = widget.queryConfig || widget.query_config || {};
        // The saved project bounds scope both the query and the skill value
        // lookup, under whichever key the saved config uses.
        const projectKey = ["project_ids", "projectIds"].find((key) =>
          Object.hasOwn(qc, key),
        );
        setWidgetProjectIds(projectKey ? qc[projectKey] : []);
        const cc = widget.chartConfig || widget.chart_config || {};
        // undefined = nothing to restore; null = all visible; array = saved keys.
        pendingVisibleSeriesRef.current = cc.visible_series;
        const initialTime = resolveInitialTimeRange(
          qc.timeRange || qc.time_range,
          incomingTimePreset,
          linkedCustomRange,
        );
        setTimePreset(initialTime.timePreset);
        setCustomDateRange(initialTime.customDateRange);
        setGranularity(qc.granularity || "day");
        // A distribution query only charts as a distribution, whatever chart
        // type was saved beside it.
        setChartType(
          isDistributionQuery(qc)
            ? DISTRIBUTION_CHART_TYPE
            : cc.chartType || cc.chart_type || "line",
        );
        // Restore axis config if saved
        const savedAxis = cc.axis_config;
        if (savedAxis) {
          const restoredAxis = fromAxisConfigPayload(savedAxis);
          setAxisConfig((prev) => ({
            leftY: { ...prev.leftY, ...restoredAxis.leftY },
            rightY: { ...prev.rightY, ...restoredAxis.rightY },
            xAxis: { ...prev.xAxis, ...restoredAxis.xAxis },
            seriesAxis: restoredAxis.seriesAxis,
          }));
        }
        // Restore metrics with frontend type keys + source
        const fallbackSource =
          qc.workflow === "simulation"
            ? "simulation"
            : qc.workflow === "dataset"
              ? "datasets"
              : "traces";
        // A saved filter without a source takes the workflow's source, for
        // global and per-metric filters alike.
        const restoreSavedFilters = (items) =>
          (items || []).map((item) =>
            restoreFilterPayload(item, fallbackSource),
          );
        const savedMetrics = (qc.metrics || []).map((m) => {
          const restored = restoreWidgetQueryItem(m, fallbackSource, "number");
          // Restore per-metric filters from saved backend format
          const restoredFilters = restoreSavedFilters(m.filters);
          return {
            ...restored,
            filters: restoredFilters,
          };
        });
        setMetrics(savedMetrics);
        setFilters(restoreSavedFilters(qc.filters));
        // Restore breakdowns — saved format uses "name" as the key,
        // but the frontend picker/filter logic expects "id".
        const rawBreakdowns = qc.breakdowns?.length
          ? qc.breakdowns
          : qc.group_by
            ? [
                {
                  name: qc.group_by.key,
                  type:
                    qc.group_by.type === "attribute"
                      ? "custom_attribute"
                      : "system_metric",
                  source: "traces",
                },
              ]
            : [];
        const savedBreakdowns = rawBreakdowns.map((b) =>
          restoreWidgetQueryItem(b, fallbackSource, "string"),
        );
        setBreakdowns(savedBreakdowns);
        setGroupByLimit(qc.group_by ? (qc.group_by.limit ?? 5) : null);
        setInitialized(true);
      }
    }
  }, [
    isEditing,
    dashboard,
    dashboardId,
    currentWorkspaceId,
    widgetId,
    initialized,
    incomingTimePreset,
    linkedCustomRange,
  ]);

  // Map frontend type keys to backend metric_type values
  const toBackendType = (type) => {
    const map = {
      system: "system_metric",
      eval_metric: "eval_metric",
      annotation: "annotation_metric",
      custom_attribute: "custom_attribute",
      custom_column: "custom_column",
    };
    return map[type] || type;
  };

  const buildFilterPayload = (f) => {
    // A skill filter is a SKILL predicate with a wire form of its own.
    if (isSkillType(f)) return buildDashboardSkillFilter(f);
    // A saved filter the user has not touched is written back exactly as it
    // was read, whatever shape it was saved in.
    const untouched =
      f.savedItem != null &&
      f.value === f.savedValue &&
      f.operator === f.savedOperator;
    if (untouched) return f.savedItem;
    const filterConfig = buildWidgetFilterConfig(f);
    if (!filterConfig) return null;

    return {
      column_id: f.id,
      ...(f.registryId && { property_id: f.registryId }),
      ...(f.name && { display_name: f.name }),
      ...(f.source && { source: f.source }),
      ...(f.outputType && { output_type: f.outputType }),
      filter_config: filterConfig,
    };
  };

  const restoreFilterPayload = (savedFilter, fallbackSource = "traces") => {
    // A flattened query-builder row may carry its authoritative wire identity
    // in canonical_filter. Its outer operand is never hydrated as free text.
    const useCanonical =
      !savedFilter.filter_config &&
      Boolean(savedFilter.canonical_filter?.filter_config);
    const f = useCanonical ? savedFilter.canonical_filter : savedFilter;
    const config = f?.filter_config;
    const skillPredicate = config?.col_type === "SKILL";
    if (skillPredicate) return restoreDashboardSkillFilter(f);

    const filterSource = f.source ?? fallbackSource;
    const savedKind = f.metric_type || f.metricType || f.type;
    const filterKind = config
      ? COL_TYPE_TO_DASHBOARD_TYPE[normalizeColumnType(config.col_type)] ||
        "system"
      : toDashboardFilterType(savedKind);
    const columnId = config
      ? f.column_id
      : f.metric_name || f.metricName || f.id;

    // A legacy skill alias (a system `skill`, `skill_version` or
    // `skill_agent` dimension) is a trace dimension whatever the widget's
    // workflow. Its saved predicate is held, in the canonical wire form a
    // write needs, until scoped new values are picked for it.
    const aliasSource = f.source ?? "traces";
    const legacySkillField =
      filterKind === "system" &&
      (aliasSource === "traces" || aliasSource === "")
        ? dashboardSkillFields.find((entry) => entry.id === columnId)
        : undefined;
    if (legacySkillField) {
      const heldItem = config ? f : legacySkillAliasItem(f, columnId);
      return restoreDashboardSkillFilter(heldItem, legacySkillField);
    }

    if (!config) {
      return {
        id: columnId,
        registryId: f.property_id || f.propertyId,
        name: f.metric_name || f.metricName || f.name || f.id || "",
        type: filterKind,
        dataType: normalizeWidgetDashboardDataType(
          f.dataType || f.data_type || "string",
        ),
        source: filterSource,
        outputType: f.output_type || f.outputType,
        operator:
          f.operator === "is_numeric"
            ? "is_set"
            : f.operator === "is_not_numeric"
              ? "is_not_set"
              : f.operator || "contains",
        value: f.value ?? [],
      };
    }

    const editable = restoreWidgetFilterConfig(config);
    // The outgoing query carries no workflow, and a filter without a source
    // reads as a trace filter. The untouched item keeps the source restored
    // here, so writing it back keeps its meaning.
    const savedItem =
      f.source == null && filterSource !== "traces"
        ? { ...f, source: filterSource }
        : f;
    return {
      id: f.column_id,
      registryId: f.property_id || f.propertyId,
      name: f.display_name || f.column_id,
      type: filterKind,
      source: filterSource,
      outputType: f.output_type,
      ...editable,
      savedItem,
      savedValue: editable.value,
      savedOperator: editable.operator,
    };
  };

  const buildMetricPayload = (m, i) => {
    const backendType = toBackendType(m.type);
    // Choose a supported default only when adding a metric. A saved operation
    // must reach validation unchanged, not silently turn Average into Count.
    const aggregation = m.aggregation || "avg";
    const base = {
      id: m.id || `m${i}`,
      name: m.id,
      ...(m.registryId && { property_id: m.registryId }),
      ...(m.configId && { config_id: m.configId }),
      display_name: m.name || m.id,
      type: backendType,
      source: m.source || "traces",
      aggregation,
    };
    if (backendType === "eval_metric") {
      // m.id is eval_template_id from the metrics endpoint
      if (m.outputType) base.output_type = m.outputType;
      if (m.evalKey) base.eval_key = m.evalKey;
    } else if (backendType === "annotation_metric") {
      base.name = m.name || m.id; // Use display name for annotations (label_id is the identifier)
      base.label_id = m.id;
      if (m.outputType) base.output_type = m.outputType;
    } else if (backendType === "custom_attribute") {
      base.attribute_key = m.id;
      // Preserve the typed-Map family returned by the metric catalog. Omitting
      // this field made the API default numeric attributes (for example
      // call.total_turns) to string and reject avg/percentile queries before
      // ClickHouse was reached.
      base.attribute_type = normalizeWidgetDashboardDataType(
        m.dataType || m.data_type || "string",
      );
    } else if (backendType === "custom_column") {
      base.column_id = m.id;
      if (m.columnDataType) base.data_type = m.columnDataType;
    }
    // Per-metric filters
    if (m.filters && m.filters.length > 0) {
      base.filters = m.filters
        .filter(hasWidgetFilterValue)
        .map((f) => buildFilterPayload(f))
        .filter(Boolean);
    }
    return base;
  };

  const buildBreakdownPayload = (b) => {
    const backendType = toBackendType(b.type);
    // b.id = backend key
    const base = {
      name: b.id,
      ...(b.registryId && { property_id: b.registryId }),
      ...(b.configId && { config_id: b.configId }),
      display_name: b.name || b.id,
      type: backendType,
      source: b.source || "traces",
    };
    if (backendType === "custom_attribute") {
      if (b.attribute_key || b.attributeKey) base.attribute_key = b.id;
      base.attribute_type = normalizeWidgetDashboardDataType(
        b.dataType || b.data_type || "string",
      );
    }
    if (backendType === "annotation_metric") {
      base.label_id = b.id;
      if (b.outputType) base.output_type = b.outputType;
    }
    if (backendType === "eval_metric") {
      // b.id is eval_template_id
      if (b.outputType) base.output_type = b.outputType;
      if (b.evalKey) base.eval_key = b.evalKey;
    }
    if (backendType === "custom_column") {
      if (b.column_id || b.columnId) base.column_id = b.id;
      if (b.columnDataType) base.data_type = b.columnDataType;
    }
    return base;
  };

  // Other chart types send no query_mode at all, so their queries (and cached
  // results) are unchanged.
  const isDistributionChart = chartType === DISTRIBUTION_CHART_TYPE;
  const distributionConfigError = isDistributionChart
    ? getDistributionConfigError(metrics, breakdowns)
    : null;

  const buildQueryConfig = useCallback(() => {
    const timeRange = buildTimeRangePayload(timePreset, customDateRange);
    const groupBy = supportsTopValues
      ? buildWidgetGroupBy(breakdowns, groupByLimit)
      : undefined;
    const queryConfig = {
      ...(groupBy && { group_by: groupBy }),
      project_ids: widgetProjectIds,
      time_range: timeRange,
      granularity,
      metrics: metrics.map((m, i) => buildMetricPayload(m, i)),
      filters: filters
        .filter(hasWidgetFilterValue)
        .map((f) => buildFilterPayload(f))
        .filter(Boolean),
      breakdowns: breakdowns
        .filter((b) => b.id)
        .map((b) => buildBreakdownPayload(b)),
    };
    return isDistributionChart
      ? buildDistributionQueryConfig(queryConfig)
      : queryConfig;
  }, [
    widgetProjectIds,
    timePreset,
    customDateRange,
    granularity,
    metrics,
    filters,
    breakdowns,
    groupByLimit,
    supportsTopValues,
    isDistributionChart,
  ]);

  const previewQueryConfig = buildQueryConfig();
  // A query the editor must not preview or save: skill filters apply only to
  // trace metrics, an incomplete custom range sends no time_range, and a
  // distribution the backend would refuse is explained instead of sent.
  const skillFilterOnUnsupportedMetric = metrics.some(
    (m) =>
      !supportsDashboardSkillFilter(m) &&
      filters
        .concat(m.filters || [])
        .some((f) => isSkillType(f) && hasWidgetFilterValue(f)),
  );
  let previewBlocker = null;
  if (skillFilterOnUnsupportedMetric) {
    previewBlocker =
      "Choose a metric that supports the skill filter, or remove the filter.";
  } else if (metrics.length > 0 && !previewQueryConfig.time_range) {
    previewBlocker = "Select a valid custom date range.";
  } else if (distributionConfigError) {
    previewBlocker = distributionConfigError;
  }
  const canPreview = metrics.length > 0 && previewBlocker == null;
  const previewQuerySignature = JSON.stringify(previewQueryConfig);
  currentPreviewSignatureRef.current = previewQuerySignature;

  useEffect(() => {
    previewGenerationRef.current += 1;
    previewRequestControllerRef.current?.abort();
    previewRequestControllerRef.current = null;
    clearTimeout(previewRequestTimerRef.current);
    previewRequestTimerRef.current = null;
    clearTimeout(previewPollTimerRef.current);
    previewPollTimerRef.current = null;
    setIsPreviewRefreshing(false);
    setPreviewFailed(false);
  }, [previewQuerySignature]);

  useEffect(
    () => () => {
      previewGenerationRef.current += 1;
      previewRequestControllerRef.current?.abort();
      previewRequestControllerRef.current = null;
      clearTimeout(previewRequestTimerRef.current);
      clearTimeout(previewPollTimerRef.current);
    },
    [],
  );

  const runPreviewQuery = useCallback(
    (queryConfig, { refresh = false } = {}) => {
      const signature = JSON.stringify(queryConfig);
      const generation = previewGenerationRef.current + 1;
      previewGenerationRef.current = generation;
      clearTimeout(previewPollTimerRef.current);
      previewPollTimerRef.current = null;
      const pollingController = createAggregationPollController();
      // Include the first preview request in the same sub-ten-second action
      // budget as any pending-response polls. Retry creates a fresh controller.
      pollingController.start();
      pollingController.recordAttempt();
      let refreshWasQueued = false;
      setPreviewFailed(false);

      const isCurrent = () =>
        previewGenerationRef.current === generation &&
        currentPreviewSignatureRef.current === signature;

      const schedulePoll = () => {
        if (!isCurrent() || previewPollTimerRef.current !== null) return;
        pollingController.start();
        const delay = pollingController.nextDelay();
        if (delay === false) {
          setIsPreviewRefreshing(false);
          setPreviewFailed(true);
          return;
        }
        previewPollTimerRef.current = window.setTimeout(() => {
          previewPollTimerRef.current = null;
          pollingController.recordAttempt();
          execute(false);
        }, delay);
      };

      const execute = (forceRefresh) => {
        previewRequestControllerRef.current?.abort();
        clearTimeout(previewRequestTimerRef.current);
        const requestController = new AbortController();
        previewRequestControllerRef.current = requestController;
        const finishAttempt = () => {
          clearTimeout(previewRequestTimerRef.current);
          previewRequestTimerRef.current = null;
          if (previewRequestControllerRef.current === requestController) {
            previewRequestControllerRef.current = null;
          }
        };
        const requestTimeoutMs = pollingController.remainingMs(
          WIDGET_PREVIEW_REQUEST_TIMEOUT_MS,
        );
        previewRequestTimerRef.current = window.setTimeout(() => {
          if (
            !isCurrent() ||
            previewRequestControllerRef.current !== requestController
          ) {
            return;
          }
          finishAttempt();
          previewGenerationRef.current = generation + 1;
          requestController.abort();
          setIsPreviewRefreshing(false);
          setPreviewFailed(true);
        }, requestTimeoutMs);
        mutateDashboardQuery(
          {
            queryConfig,
            refresh: forceRefresh,
            signal: requestController.signal,
          },
          {
            onSuccess: (response) => {
              finishAttempt();
              if (!isCurrent()) return;

              const exactResult = getExactDashboardResult(response);
              const { isRefreshing, refreshFailed } =
                getAggregationRefreshState(response);
              const readState = getExactAggregationReadState(response);
              const responsePreviewState = getWidgetPreviewState(
                response?.data?.result,
                { isSuccess: true },
              );
              pollingController.recordSuccess();
              if (exactResult) {
                setLastExactPreview({ signature, result: exactResult });
                setPreviewFailed(false);
              }
              if (
                isRefreshing &&
                !refreshFailed &&
                (exactResult || readState === "pending")
              ) {
                refreshWasQueued = true;
                setIsPreviewRefreshing(true);
                schedulePoll();
                return;
              }
              if (
                !refreshFailed &&
                !exactResult &&
                responsePreviewState === "preparing"
              ) {
                refreshWasQueued = true;
                setIsPreviewRefreshing(true);
                schedulePoll();
                return;
              }
              setIsPreviewRefreshing(false);
              if (
                !exactResult &&
                (refreshFailed ||
                  responsePreviewState === "failed" ||
                  readState !== "complete")
              ) {
                setPreviewFailed(true);
              }
            },
            onError: () => {
              finishAttempt();
              if (!isCurrent()) return;
              if (refreshWasQueued && pollingController.recordFailure()) {
                schedulePoll();
                return;
              }
              setIsPreviewRefreshing(false);
              setPreviewFailed(true);
            },
          },
        );
      };

      execute(refresh);
    },
    [mutateDashboardQuery],
  );

  // Debounced auto-preview, keyed on the serialized request: it runs again
  // only when what would be sent changes, and it sends exactly that.
  const previewTimerRef = useRef(null);
  useEffect(() => {
    // A blocked or metric-less query clears the last result instead.
    const request = canPreview ? JSON.parse(previewQuerySignature) : null;
    if (request === null) {
      resetDashboardQuery();
      return undefined;
    }
    previewTimerRef.current = setTimeout(() => runPreviewQuery(request), 400);
    return () => clearTimeout(previewTimerRef.current);
  }, [canPreview, previewQuerySignature, runPreviewQuery, resetDashboardQuery]);

  const openPicker = (e, mode, targetIndex = null, metricIndex = null) => {
    // Opening the field picker abandons any pending skill field draft.
    setSkillFieldDraft(null);
    setPickerCatalogSession((session) => session + 1);
    setPickerAnchor(e.currentTarget);
    setPickerOpen(true);
    setPickerCategory("all");
    setPickerSearch("");
    setDebouncedPickerSearch("");
    setPickerMode(mode);
    setPickerTargetIndex(targetIndex);
    setPickerMetricIndex(metricIndex);
  };

  // A skill field chosen for an existing filter opens the scoped value picker
  // on a draft. The filter, and the preview built from it, stay as they are
  // until new values are added.
  const startSkillFieldDraft = (option) => {
    const ownerIndex =
      pickerMode === "metric_filter" ? pickerMetricIndex : null;
    const siblings =
      ownerIndex == null ? filters : metrics[ownerIndex]?.filters;
    const current = siblings?.[pickerTargetIndex];
    if (!current) return;
    // Re-picking the same skill field keeps an operator it still offers.
    const keepOperator =
      isSkillType(current) &&
      current.id === option.id &&
      dashboardSkillOperators(option.id, option.column).some(
        (op) => op.value === current.operator,
      );
    setSkillFieldDraft({
      metricIndex: ownerIndex,
      filterIndex: pickerTargetIndex,
      original: current,
      anchor: pickerAnchor,
      draft: {
        ...option,
        group: current.group,
        operator: keepOperator ? current.operator : "contains",
        value: [],
      },
    });
  };

  const handlePickerSelect = (option) => {
    const replacingFilterField =
      isSkillType(option) &&
      pickerTargetIndex != null &&
      (pickerMode === "filter" || pickerMode === "metric_filter");
    // option: { id: "latency", name: "Latency", type: "system" }
    // id = backend key, name = display name, type = frontend category key
    if (replacingFilterField) {
      startSkillFieldDraft(option);
    } else if (pickerMode === "metric") {
      // Every retained skill filter has to stay valid for the new metric.
      const breaksSkillFilter =
        keepsSkillFilters(filters, metrics[pickerTargetIndex]) &&
        !supportsDashboardSkillFilter(option);
      if (breaksSkillFilter) return;
      // Determine default aggregation based on output type (dataset evals)
      let defaultAgg = "avg";
      if (option.outputType && EVAL_DEFAULT_AGGREGATIONS[option.outputType]) {
        defaultAgg = EVAL_DEFAULT_AGGREGATIONS[option.outputType];
      } else if (option.columnDataType === "boolean") {
        defaultAgg = "true_rate";
      } else if (option.type === "system" && option.id === "row_count") {
        defaultAgg = "count";
      } else if (option.source === "simulation" && option.id === "call_count") {
        defaultAgg = "count";
      }
      if (
        option.allowedAggregations?.length &&
        !option.allowedAggregations.includes(defaultAgg)
      ) {
        [defaultAgg] = option.allowedAggregations;
      }
      const newMetric = {
        ...option,
        aggregation: defaultAgg,
        source: option.source || "traces",
      };

      // Cross-source correlation: when adding a trace metric alongside
      // simulation metrics, auto-link to the simulation agent's observability project
      if (
        newMetric.source === "traces" &&
        metrics.some((m) => m.source === "simulation") &&
        Object.keys(simAgentObsMap).length > 0
      ) {
        const obsProjects = Object.values(simAgentObsMap);
        if (obsProjects.length > 0) {
          const projectIds = [...new Set(obsProjects.map((p) => p.projectId))];
          newMetric.filters = [
            ...(newMetric.filters || []),
            buildLinkedProjectFilter(projectIds),
          ];
          newMetric._linkedAgents = obsProjects
            .map((p) => p.agentName)
            .join(", ");
        }
      }

      let nextMetrics;
      if (pickerTargetIndex != null) {
        // Replace existing metric, preserving filters
        const updated = [...metrics];
        newMetric.filters = updated[pickerTargetIndex].filters;
        updated[pickerTargetIndex] = newMetric;
        nextMetrics = updated;
      } else {
        if (metrics.length >= 5) return;
        nextMetrics = [...metrics, newMetric];
      }
      setMetrics(nextMetrics);
    } else if (pickerMode === "filter") {
      // For eval metrics with Pass/Fail or Choices, treat as string (selectable options)
      const evalOt = (option.outputType || "").toUpperCase();
      const isEvalCategorical =
        option.type === "eval_metric" &&
        ["PASS_FAIL", "CHOICE", "CHOICES"].includes(evalOt);
      const dataType = isEvalCategorical
        ? "string"
        : option.dataType || "string";
      const defaults = getWidgetFilterDefaults(dataType);
      const entry = {
        id: option.id,
        registryId: option.registryId,
        name: option.name,
        type: option.type,
        dataType,
        attributeTypes: option.attributeTypes,
        attributeTypesExact: option.attributeTypesExact,
        source: option.source || "traces",
        outputType: option.outputType,
        choices: option.choiceOptions || option.choices,
        // The SKILL column a value picked for a skill field is saved under.
        ...(isSkillType(option) && { column: option.column }),
      };
      if (pickerTargetIndex != null) {
        // A new field starts a new filter: nothing of the replaced one, its
        // saved wire item included, carries over.
        const updated = [...filters];
        updated[pickerTargetIndex] = {
          ...entry,
          operator: defaults.operator,
          value: defaults.value,
        };
        setFilters(updated);
        if (defaults.opensValuePicker) setPendingFilterOpen(pickerTargetIndex);
      } else {
        const newIndex = filters.length;
        setFilters([
          ...filters,
          {
            ...entry,
            operator: defaults.operator,
            value: defaults.value,
          },
        ]);
        if (defaults.opensValuePicker) setPendingFilterOpen(newIndex);
      }
    } else if (pickerMode === "breakdown") {
      const entry = {
        id: option.id,
        registryId: option.registryId,
        name: option.name,
        type: option.type,
        dataType: option.dataType || "string",
        attributeTypes: option.attributeTypes,
        attributeTypesExact: option.attributeTypesExact,
        source: option.source || "traces",
        outputType: option.outputType,
      };
      if (pickerTargetIndex != null) {
        const updated = [...breakdowns];
        updated[pickerTargetIndex] = entry;
        setBreakdowns(updated);
      } else {
        setBreakdowns([...breakdowns, entry]);
      }
    } else if (pickerMode === "metric_filter" && pickerMetricIndex != null) {
      // Add or replace a per-metric filter
      const mfEvalOt = (option.outputType || "").toUpperCase();
      const mfIsEvalCategorical =
        option.type === "eval_metric" &&
        ["PASS_FAIL", "CHOICE", "CHOICES"].includes(mfEvalOt);
      const dataType = mfIsEvalCategorical
        ? "string"
        : option.dataType || "string";
      const defaults = getWidgetFilterDefaults(dataType);
      const newFilter = {
        id: option.id,
        registryId: option.registryId,
        name: option.name,
        type: option.type,
        dataType,
        attributeTypes: option.attributeTypes,
        attributeTypesExact: option.attributeTypesExact,
        source: option.source || "traces",
        outputType: option.outputType,
        choices: option.choiceOptions || option.choices,
        ...(isSkillType(option) && { column: option.column }),
        operator: defaults.operator,
        value: defaults.value,
      };
      const updated = [...metrics];
      const currentFilters = [...(updated[pickerMetricIndex].filters || [])];
      let fIdx;
      if (pickerTargetIndex != null) {
        // Replace existing filter attribute
        currentFilters[pickerTargetIndex] = newFilter;
        fIdx = pickerTargetIndex;
      } else {
        // Add new filter
        fIdx = currentFilters.length;
        currentFilters.push(newFilter);
      }
      updated[pickerMetricIndex] = {
        ...updated[pickerMetricIndex],
        filters: currentFilters,
      };
      setMetrics(updated);
      // Auto-open the retained-value picker for multi-value filters.
      if (defaults.opensValuePicker) {
        setTimeout(() => {
          const refKey = `${pickerMetricIndex}_${fIdx}`;
          const el = mfValueRefs.current[refKey];
          if (el) {
            setMfValueAnchor(el);
            setMfValueTarget({ metricIdx: pickerMetricIndex, filterIdx: fIdx });
          }
        }, 150);
      }
    }
    setPickerOpen(false);
  };

  const handleRemoveMetric = (index) => {
    setMetrics(metrics.filter((_, i) => i !== index));
  };

  const handleUpdateMetricAggregation = (index, agg) => {
    const updated = [...metrics];
    updated[index] = { ...updated[index], aggregation: agg };
    setMetrics(updated);
  };

  const handleRemoveMetricFilter = (metricIdx, filterIdx) => {
    const updated = [...metrics];
    const mf = [...(updated[metricIdx].filters || [])];
    mf.splice(filterIdx, 1);
    updated[metricIdx] = { ...updated[metricIdx], filters: mf };
    setMetrics(updated);
  };

  const handleUpdateMetricFilter = (metricIdx, filterIdx, patch) => {
    const updated = [...metrics];
    const mf = [...(updated[metricIdx].filters || [])];
    mf[filterIdx] = { ...mf[filterIdx], ...patch };
    updated[metricIdx] = { ...updated[metricIdx], filters: mf };
    setMetrics(updated);
  };

  // Props for DashboardSkillValuePicker on a global skill filter (metricIndex
  // null) or a per-metric one. With a field draft, the picker edits the draft
  // and the draft replaces the filter only when values are added.
  const skillValuePickerProps = (
    filterIndex,
    metricIndex = null,
    fieldDraft = null,
  ) => {
    const isGlobal = metricIndex == null;
    const ownerMetric = isGlobal ? undefined : metrics[metricIndex];
    const targets = isGlobal ? metrics : [ownerMetric];
    const current = (isGlobal ? filters : ownerMetric?.filters)?.[filterIndex];
    // A draft belongs to the exact filter it was opened for.
    if (!current || (fieldDraft && fieldDraft.original !== current)) {
      return null;
    }
    const edited = fieldDraft ? fieldDraft.draft : current;
    const loadResult = dashboardSkillLoadResult(
      filters,
      metrics,
      metricIndex,
      edited.group,
      fieldDraft?.original,
    );
    const column = skillSelectionColumn(edited.id, loadResult);
    // Values must be picked afresh for a new field, a held saved predicate,
    // or a column the targets' load result no longer backs.
    const reselect =
      Boolean(fieldDraft) ||
      Boolean(edited.requiresReselection) ||
      (edited.column != null && edited.column !== column);
    const keepsOperator = dashboardSkillOperators(edited.id, column).some(
      (op) => op.value === edited.operator,
    );

    // Only the dashboard that is actually loaded for this route may scope
    // the lookup.
    const dashboardReady =
      !isDashboardError &&
      !isDashboardLoading &&
      (!isRouteEditing || initialized);
    const projectScope = {
      dashboard: dashboardReady ? dashboard : null,
      dashboardId,
      workspaceId: currentWorkspaceId,
      projectIds: widgetProjectIds,
      filters,
      metricFilters: ownerMetric?.filters,
    };
    let projectId = resolveDashboardSkillProject(projectScope);
    if (fieldDraft) {
      // The filter being replaced must not be what narrows the lookup to a
      // single project.
      const withoutReplaced = resolveDashboardSkillProject({
        ...projectScope,
        filters: filters.filter((f) => f !== current),
        metricFilters: ownerMetric?.filters?.filter((f) => f !== current),
      });
      if (withoutReplaced !== projectId) projectId = null;
    }

    // Closing a draft discards it; closing a chip's picker just closes it.
    const dismiss = () => {
      if (fieldDraft) {
        setSkillFieldDraft(null);
      } else if (isGlobal) {
        setFilterValueAnchor(null);
      } else {
        setMfValueAnchor(null);
      }
    };
    const chipOpen = isGlobal
      ? Boolean(filterValueAnchor) && filterValueIndex === filterIndex
      : Boolean(mfValueAnchor) &&
        mfValueTarget?.metricIdx === metricIndex &&
        mfValueTarget?.filterIdx === filterIndex;
    const enabled = Boolean(
      column &&
        skillTracesEnabled &&
        targets.length > 0 &&
        targets.every(supportsDashboardSkillFilter),
    );

    const applyValues = (chosen) => {
      const next = reselect
        ? {
            ...edited,
            value: chosen,
            column,
            operator: keepsOperator ? edited.operator : "contains",
            requiresReselection: false,
            savedSkillItem: undefined,
            savedSkillValue: undefined,
          }
        : { ...edited, value: chosen };
      // Replace only the filter this picker was opened for, if it is still
      // in its place.
      const replaceIn = (list) =>
        list.map((f, i) => (i === filterIndex && f === current ? next : f));
      if (isGlobal) {
        setFilters(replaceIn);
      } else {
        setMetrics((previous) =>
          previous.map((m, i) =>
            i === metricIndex
              ? { ...m, filters: replaceIn(m.filters || []) }
              : m,
          ),
        );
      }
      dismiss();
    };

    return {
      filter: edited,
      enabled,
      projectId,
      loadResult,
      reselect,
      timePreset,
      customDateRange,
      // The key changes while a field draft is open for this filter, so its
      // chip drops resolved labels while access is checked again.
      ownerKey: [
        dashboardId,
        widgetId,
        metricIndex,
        ownerMetric?.id,
        filterIndex,
        skillFieldDraft?.original === current,
      ],
      open: Boolean(fieldDraft) || chipOpen,
      anchorEl: fieldDraft?.anchor,
      onClose: dismiss,
      onApply: applyValues,
    };
  };
  const fieldDraftPickerProps = skillFieldDraft
    ? skillValuePickerProps(
        skillFieldDraft.filterIndex,
        skillFieldDraft.metricIndex,
        skillFieldDraft,
      )
    : null;

  const handleRemoveFilter = (index) => {
    setFilters(filters.filter((_, i) => i !== index));
  };

  const handleRemoveBreakdown = (index) => {
    const next = breakdowns.filter((_, i) => i !== index);
    setBreakdowns(next);
    // Pie needs something to slice by. Fall back here rather than in an effect,
    // so loading a legacy breakdown-less pie widget for editing doesn't get
    // silently rewritten before the user touches anything.
    if (chartType === "pie" && !next.some((b) => b.id)) setChartType("column");
  };

  const [saveStatus, setSaveStatus] = useState("idle"); // "idle" | "saving" | "saved"

  const handleSave = async () => {
    if (metrics.length === 0) {
      enqueueSnackbar("Add at least one metric", { variant: "warning" });
      return;
    }
    // Never save a query the preview refuses to run.
    if (previewBlocker) {
      enqueueSnackbar(previewBlocker, { variant: "warning" });
      return;
    }

    // visible_series lives in chart_config since query_config's serializer
    // rejects unknown fields.
    const data = {
      name: chartName.trim() || "Untitled widget",
      description: chartDescription.trim(),
      query_config: buildQueryConfig(),
      chart_config: {
        chart_type: chartType,
        axis_config: toAxisConfigPayload(axisConfig),
        visible_series: currentVisibleSeriesKeys(),
      },
    };

    setSaveStatus("saving");
    try {
      if (isEditing) {
        // Only send name + config fields — preserve width/height/position from layout
        await updateMutation.mutateAsync({
          dashboardId,
          widgetId: effectiveWidgetId,
          data,
        });
      } else {
        const result = await createMutation.mutateAsync({
          dashboardId,
          data: { ...data, width: 12, height: 320, position: 999 },
        });
        // Track created ID so subsequent saves update instead of creating again
        const newWidgetId = result?.data?.result?.id || result?.data?.id;
        if (newWidgetId) {
          setCreatedWidgetId(newWidgetId);
        }
      }
      setSaveStatus("saved");
      clearTimeout(saveNavTimerRef.current);
      saveNavTimerRef.current = setTimeout(() => {
        navigate(dashboardDetailUrl);
        setSaveStatus("idle");
      }, SAVED_NAV_DELAY_MS);
    } catch {
      setSaveStatus("idle");
      enqueueSnackbar(`Failed to ${isEditing ? "update" : "create"} widget`, {
        variant: "error",
      });
    }
  };

  // Chart preview
  // Backend returns: { metrics: [{ name, aggregation, unit, series: [{ name, data: [{ timestamp, value }] }] }] }
  const activeExactPreview =
    lastExactPreview?.signature === previewQuerySignature
      ? lastExactPreview
      : null;
  const previewResult = activeExactPreview?.result;
  const { renderableMetrics: previewRenderableMetrics, series: previewSeries } =
    useMemo(
      () =>
        getDashboardMetricSeriesState(previewResult?.metrics, {
          distribution: isDistributionChart,
        }),
      [previewResult?.metrics, isDistributionChart],
    );

  // Current selection as stable keys for persistence; null = all visible.
  const currentVisibleSeriesKeys = useCallback(
    () =>
      visibleSeries === null
        ? null
        : [...visibleSeries].map((i) => previewSeries[i]?.key).filter(Boolean),
    [visibleSeries, previewSeries],
  );

  // Auto-select top 10 series when there are more than 10 breakdown series
  const MAX_CHART_SERIES = 10;
  useEffect(() => {
    if (previewSeries.length === 0) return;

    // Restore a saved selection once, on the first non-empty previewSeries;
    // consuming the ref lets later re-queries fall through to the default below.
    if (pendingVisibleSeriesRef.current !== undefined) {
      const saved = pendingVisibleSeriesRef.current;
      pendingVisibleSeriesRef.current = undefined;
      const decision = resolveSavedSelection(saved, previewSeries);
      // undefined = the saved selection is stale → fall through to the default.
      if (decision !== undefined) {
        setVisibleSeries(decision);
        return;
      }
    }

    if (previewSeries.length <= MAX_CHART_SERIES) {
      // Show all if within limit
      if (visibleSeries !== null) setVisibleSeries(null);
      return;
    }
    setVisibleSeries(getTopSeriesIndices(previewSeries, MAX_CHART_SERIES));
  }, [previewSeries]); // eslint-disable-line react-hooks/exhaustive-deps

  // Derive ApexCharts type and stacking from our chartType
  const apexType = useMemo(() => {
    const map = {
      line: "line",
      stacked_line: "area",
      column: "bar",
      stacked_column: "bar",
      bar: "bar",
      stacked_bar: "bar",
      pie: "pie",
      table: "line",
      metric: "line",
    };
    return map[chartType] || "line";
  }, [chartType]);
  const isStacked = chartType.startsWith("stacked_");
  const isHorizontal = chartType === "bar" || chartType === "stacked_bar";
  const isPie = chartType === "pie";
  const isTable = chartType === "table";
  const isMetricCard = chartType === "metric";
  const isLineChart = apexType === "line";

  // A distribution always counts (see buildDistributionQueryConfig), whatever
  // aggregation the metric keeps for other chart types.
  const aggColumnLabel = useMemo(
    () =>
      getAggColumnLabel(
        isDistributionChart ? [{ aggregation: "count" }] : metrics,
        ALL_AGGREGATIONS,
      ),
    [metrics, isDistributionChart],
  );

  // Filtered series for chart — respects checkbox visibility, preserving original colors
  const chartSeries = useMemo(() => {
    if (visibleSeries === null) return previewSeries;
    return previewSeries.filter((_, i) => visibleSeries.has(i));
  }, [previewSeries, visibleSeries]);

  // Unfiltered indices of the visible series. resolveWidgetAxisPlan reads a
  // series_axis map that has only numeric keys through them.
  const chartSeriesIndices = useMemo(
    () => getVisibleIndices(previewSeries, visibleSeries),
    [previewSeries, visibleSeries],
  );

  // Match the saved-dashboard renderer: null means an absent aggregate
  // bucket, not zero (see getPlottedChartSeries). Memoized so the big
  // chartOptions memo below (which depends on this object) doesn't recompute
  // on every render from a fresh {min,max}.
  const chartTimeWindow = useMemo(
    () => getChartTimeWindow(previewResult),
    [previewResult],
  );

  const plottedChartSeries = useMemo(
    () => getPlottedChartSeries(chartSeries, { stacked: isStacked }),
    [chartSeries, isStacked],
  );

  const outOfRangeWarning = useMemo(
    () =>
      getYAxisRangeWarning(chartSeries, chartSeriesIndices, axisConfig, {
        stacked: isStacked,
        chartType,
      }),
    [chartSeries, chartSeriesIndices, axisConfig, isStacked, chartType],
  );

  const autoDecimals = useMemo(
    () => getAutoDecimals(chartSeries),
    [chartSeries],
  );
  const suggestedLeftAxisUnit = useMemo(
    () => getSuggestedUnitConfig(metrics),
    [metrics],
  );
  const leftAxisFormatConfig = useMemo(() => {
    const leftAxis = axisConfig.leftY || {};
    const metricUnits = previewRenderableMetrics.map(
      ({ metric }) => metric?.unit ?? "",
    );
    const isMixedUnits = new Set(metricUnits).size > 1;
    const effectiveUnit = isMixedUnits
      ? ""
      : leftAxis.unit || suggestedLeftAxisUnit.unit;
    return {
      ...leftAxis,
      unit: effectiveUnit,
      prefixSuffix: effectiveUnit
        ? leftAxis.prefixSuffix ||
          suggestedLeftAxisUnit.prefixSuffix ||
          "prefix"
        : suggestedLeftAxisUnit.prefixSuffix,
    };
  }, [axisConfig.leftY, suggestedLeftAxisUnit, previewRenderableMetrics]);

  useEffect(() => {
    const currentUnit = axisConfig.leftY.unit;
    const suggested = suggestedLeftAxisUnit.unit;
    // Skip if the user picked something different from what we
    // auto-applied — that's their choice and we leave it alone.
    if (currentUnit && currentUnit !== autoAppliedLeftAxisUnit) {
      return;
    }
    if (suggested === currentUnit) return;
    setAxisConfig((prev) => ({
      ...prev,
      leftY: {
        ...prev.leftY,
        unit: suggested,
        prefixSuffix: suggested
          ? suggestedLeftAxisUnit.prefixSuffix
          : prev.leftY.prefixSuffix || "prefix",
      },
    }));
    setAutoAppliedLeftAxisUnit(suggested || null);
  }, [axisConfig.leftY.unit, autoAppliedLeftAxisUnit, suggestedLeftAxisUnit]);

  // Hash-derived colors give cross-reload stability; the map walker
  // advances to the next free slot on collision so series never share a
  // color inside one widget until the palette runs out. Built from
  // previewSeries so hidden series keep their color when re-checked.
  const palette = seriesColors(theme);
  const seriesColorMap = useMemo(
    () =>
      buildChartSeriesColorMap(
        previewSeries,
        palette,
        theme.palette.mode,
        chartType,
      ),
    [previewSeries, palette, theme.palette.mode, chartType],
  );
  const chartColors = useMemo(
    () =>
      chartSeries.map((s) => getSeriesColor(s.name, seriesColorMap, palette)),
    [chartSeries, seriesColorMap, palette],
  );

  // Pie slices are breakdown values, which repeat across metrics — key their
  // colours by the raw breakdown name so a project stays one colour in every pie.
  const pieColorMap = useMemo(
    () =>
      buildSeriesColorMap(
        [...new Set(previewSeries.map((s) => s.breakdownName))],
        palette,
      ),
    [previewSeries, palette],
  );
  const pieColorFor = useCallback(
    (name) => getSeriesColor(name, pieColorMap, palette),
    [pieColorMap, palette],
  );

  // A pie needs a category to slice by. `hasBreakdown` mirrors the filter in
  // buildQueryConfig so the gate matches what is actually queried;
  // `pieHasBreakdown` is response-driven so legacy saved pies render correctly.
  const hasBreakdown = breakdowns.some((b) => b.id);
  const pieHasBreakdown = useMemo(
    () => previewSeries.some((s) => s.breakdownName !== "total"),
    [previewSeries],
  );
  const hasCombinedTotalSeriesData = useMemo(
    () =>
      previewSeries.some(
        (s) =>
          s.breakdownName === "total" &&
          Array.isArray(s.data) &&
          s.data.some((pt) => pt?.y !== null && pt?.y !== undefined),
      ),
    [previewSeries],
  );
  // From previewSeries, not the top-10-filtered chartSeries: a global cap can
  // starve one metric of every slice, and groupPieSeries caps per metric.
  const pieGroups = useMemo(
    () => (isPie && pieHasBreakdown ? groupPieSeries(previewSeries) : []),
    [isPie, pieHasBreakdown, previewSeries],
  );

  useClampedChartTooltips(lineChartRef, chartAncestorRef);

  // Legend hover → highlight series by dimming others via SVG opacity
  const handleLegendHover = useCallback((seriesIndex) => {
    const el = lineChartRef.current;
    if (!el) return;
    const paths = el.querySelectorAll(".apexcharts-series");
    paths.forEach((p, i) => {
      p.style.opacity = i === seriesIndex ? "1" : "0.15";
      p.style.transition = "opacity 0.15s";
    });
  }, []);

  const handleLegendLeave = useCallback(() => {
    const el = lineChartRef.current;
    if (!el) return;
    const paths = el.querySelectorAll(".apexcharts-series");
    paths.forEach((p) => {
      p.style.opacity = "1";
    });
  }, []);

  const isDark = theme.palette.mode === "dark";

  const markerSizes = useMemo(
    () =>
      getChartMarkerSizes(
        plottedChartSeries,
        isLineChart ? 5 : apexType === "area" ? 4 : 0,
      ),
    [plottedChartSeries, isLineChart, apexType],
  );

  const formatValFn = useCallback(
    (val) =>
      formatValueWithConfig(val, leftAxisFormatConfig, {
        fallbackDecimals: autoDecimals,
      }),
    [autoDecimals, leftAxisFormatConfig],
  );

  const chartOptions = useMemo(() => {
    const makeFormatter =
      (cfg, fallbackDecimals = autoDecimals, includeUnit = true) =>
      (val) =>
        formatValueWithConfig(val, cfg, { fallbackDecimals, includeUnit });
    const formatVal = makeFormatter(leftAxisFormatConfig);
    const isDenseSeries = isDenseChartSeries(plottedChartSeries);
    const effectiveGranularity = previewResult?.granularity || granularity;
    const useLocalTime = isSubDayGranularity(effectiveGranularity, chartSeries);
    const tooltipDateFmt = getBucketDateFormat(effectiveGranularity, {
      series: chartSeries,
    });
    return {
      chart: {
        type: apexType,
        toolbar: { show: false },
        zoom: { enabled: true },
        stacked: isStacked,
        animations: {
          enabled: !isDenseSeries,
          easing: "easeinout",
          speed: 400,
        },
        events: {
          beforeMount: patchApexTimeScaleMidnightTick,
          mouseMove: (event, chartContext, config) => {
            const el = chartContext?.el;
            if (!el || !config) return;
            // Don't override legend hover highlight
            if (el.getAttribute("data-legend-highlight")) return;
            const paths = el.querySelectorAll(".apexcharts-series");
            let si = config.seriesIndex;
            const dpi = config.dataPointIndex;

            // For stacked charts, seriesIndex is always the topmost area.
            // Compute which stacked band the mouse Y falls in.
            if (isStacked && dpi >= 0) {
              const w = chartContext.w;
              const gridRect = w?.globals?.gridRect;
              if (!gridRect) return;
              const chartRect = el.getBoundingClientRect();
              const mouseY = event.clientY - chartRect.top - gridRect.y;
              const plotH = gridRect.height;
              const minY = w.globals.minY;
              const maxY = w.globals.maxY;
              const mouseVal = maxY - (mouseY / plotH) * (maxY - minY);

              let cumSum = 0;
              si = w.globals.series.length - 1;
              for (let i = 0; i < w.globals.series.length; i++) {
                cumSum += w.globals.series[i]?.[dpi] || 0;
                if (mouseVal <= cumSum) {
                  si = i;
                  break;
                }
              }
            }

            if (si >= 0 && paths.length > 1) {
              el.setAttribute("data-custom-highlight", "1");
              paths.forEach((p, i) => {
                p.style.transition = "opacity 0.15s ease";
                p.style.opacity = i === si ? "1" : "0.15";
              });
            } else if (el.getAttribute("data-custom-highlight")) {
              el.removeAttribute("data-custom-highlight");
              paths.forEach((p) => {
                p.style.opacity = "1";
              });
            }
          },
          mouseLeave: (event, chartContext) => {
            const el = chartContext?.el;
            if (!el) return;
            if (el.getAttribute("data-custom-highlight")) {
              el.removeAttribute("data-custom-highlight");
              el.querySelectorAll(".apexcharts-series").forEach((p) => {
                p.style.transition = "opacity 0.2s ease";
                p.style.opacity = "1";
              });
            }
          },
          mounted: (chartContext) => {
            const el = chartContext?.el;
            if (!el) return;
            const bindLegend = () => {
              const items = el.querySelectorAll(".apexcharts-legend-series");
              items.forEach((item, idx) => {
                if (item.getAttribute("data-hover-bound")) return;
                item.setAttribute("data-hover-bound", "1");
                item.addEventListener("mouseenter", () => {
                  el.setAttribute("data-legend-highlight", "1");
                  el.querySelectorAll(".apexcharts-series").forEach((p, i) => {
                    p.style.transition = "opacity 0.15s ease";
                    p.style.opacity = i === idx ? "1" : "0.15";
                  });
                });
                item.addEventListener("mouseleave", () => {
                  el.removeAttribute("data-legend-highlight");
                  el.querySelectorAll(".apexcharts-series").forEach((p) => {
                    p.style.transition = "opacity 0.2s ease";
                    p.style.opacity = "1";
                  });
                });
              });
            };
            bindLegend();
          },
          updated: (chartContext) => {
            const el = chartContext?.el;
            if (!el) return;
            const items = el.querySelectorAll(".apexcharts-legend-series");
            items.forEach((item, idx) => {
              if (item.getAttribute("data-hover-bound")) return;
              item.setAttribute("data-hover-bound", "1");
              item.addEventListener("mouseenter", () => {
                el.setAttribute("data-legend-highlight", "1");
                el.querySelectorAll(".apexcharts-series").forEach((p, i) => {
                  p.style.transition = "opacity 0.15s ease";
                  p.style.opacity = i === idx ? "1" : "0.15";
                });
              });
              item.addEventListener("mouseleave", () => {
                el.removeAttribute("data-legend-highlight");
                el.querySelectorAll(".apexcharts-series").forEach((p) => {
                  p.style.transition = "opacity 0.2s ease";
                  p.style.opacity = "1";
                });
              });
            });
          },
        },
      },
      dataLabels: isHorizontal
        ? {
            enabled: true,
            style: { fontSize: "11px", fontWeight: 500 },
            formatter: formatVal,
            offsetX: 6,
          }
        : { enabled: false },
      plotOptions: {
        bar: {
          horizontal: isHorizontal,
          barHeight: isHorizontal ? "50%" : undefined,
          columnWidth: !isHorizontal ? "60%" : undefined,
          borderRadius: 4,
          distributed: isHorizontal,
        },
      },
      xaxis: isHorizontal
        ? {
            labels: {
              show: false,
              style: { colors: theme.palette.text.secondary, fontSize: "11px" },
            },
            axisBorder: { show: false },
            axisTicks: { show: false },
          }
        : {
            type: "datetime",
            // Span the window that was queried, not just the buckets that
            // reported.
            ...(chartTimeWindow || {}),
            labels: {
              show: axisConfig.xAxis.visible,
              style: { colors: theme.palette.text.secondary, fontSize: "11px" },
              datetimeUTC: !useLocalTime,
              datetimeFormatter: {
                year: "MMMM",
                month: "MMMM",
                day: "MMM dd",
                hour: "HH:mm",
              },
            },
            axisBorder: { show: false },
            axisTicks: { show: false },
            ...(axisConfig.xAxis.label && {
              title: {
                text: axisConfig.xAxis.label,
                style: {
                  fontSize: "11px",
                  color: theme.palette.text.secondary,
                },
              },
            }),
            crosshairs: {
              show: true,
              width: 1,
              position: "back",
              stroke: {
                color: theme.palette.text.disabled,
                width: 1,
                dashArray: 3,
              },
            },
          },
      yaxis: (() => {
        // Shared with WidgetChart.jsx so the preview matches the saved widget.
        const { hasRightAxis, sideOf, bounds } = resolveWidgetAxisPlan(
          chartSeries,
          chartSeriesIndices,
          axisConfig,
          { stacked: isStacked, chartType },
        );
        if (!hasRightAxis) {
          const { min, max } = bounds.left;
          return {
            show: axisConfig.leftY.visible,
            tickAmount: 5,
            forceNiceScale: axisConfig.leftY.outOfBounds !== "hidden",
            logarithmic: axisConfig.leftY.scale === "logarithmic",
            // Never emit null — see the note in WidgetChart.jsx.
            ...(min != null && { min }),
            ...(max != null && { max }),
            ...(axisConfig.leftY.label && {
              title: {
                text: axisConfig.leftY.label,
                style: {
                  fontSize: "11px",
                  color: theme.palette.text.secondary,
                },
              },
            }),
            labels: {
              style: { colors: theme.palette.text.secondary, fontSize: "11px" },
              formatter: formatVal,
            },
          };
        }
        // Dual axis: one shared {min,max} per side — see WidgetChart.jsx.
        return chartSeries.map((_, i) => {
          const side = sideOf(i);
          const cfg = side === "right" ? axisConfig.rightY : axisConfig.leftY;
          const { min, max } = bounds[side];
          return {
            show:
              i === 0 ||
              (side === "right" &&
                !chartSeries
                  .slice(0, i)
                  .some((__, j) => sideOf(j) === "right")),
            opposite: side === "right",
            tickAmount: 5,
            forceNiceScale: cfg.outOfBounds !== "hidden",
            logarithmic: cfg.scale === "logarithmic",
            ...(min != null && { min }),
            ...(max != null && { max }),
            ...(cfg.label && {
              title: {
                text: cfg.label,
                style: {
                  fontSize: "11px",
                  color: theme.palette.text.secondary,
                },
              },
            }),
            labels: {
              style: { colors: theme.palette.text.secondary, fontSize: "11px" },
              formatter: makeFormatter(cfg),
            },
          };
        });
      })(),
      stroke: {
        // Not monotoneCubic: it derives each control handle from the
        // neighbouring gap widths, so a tight cluster beside a long empty
        // stretch gets a handle hundreds of px past its own segment and the
        // line visibly runs forward then doubles back. "smooth" does not, and
        // is what every other chart in the app already uses.
        curve: "smooth",
        width: apexType === "area" ? 2 : apexType === "line" ? 2.5 : 0,
      },
      fill: (() => {
        if (apexType !== "area") return { type: "solid", opacity: 1 };
        if (isStacked) return { type: "solid", opacity: 0.7 };
        return {
          type: "gradient",
          opacity: 1,
          gradient: {
            shadeIntensity: 1,
            opacityFrom: 0.35,
            opacityTo: 0.05,
            stops: [0, 90, 100],
          },
        };
      })(),
      markers: {
        size: markerSizes,
        strokeWidth: 2,
        strokeColors: theme.palette.background.paper,
        hover: isLineChart
          ? { size: 8, sizeOffset: 2 }
          : { size: 6, sizeOffset: 3 },
      },
      states: {
        hover: {
          filter: { type: "none" },
        },
        active: {
          allowMultipleDataPointsSelection: false,
          filter: { type: "none" },
        },
      },
      grid: {
        borderColor: theme.palette.divider,
        strokeDashArray: 3,
        xaxis: { lines: { show: false } },
        padding: { left: 8, right: 8 },
      },
      colors: chartColors,
      legend: { show: false, height: 0 },
      tooltip: isStacked
        ? {
            enabled: true,
            shared: true,
            intersect: false,
            theme: theme.palette.mode,
            style: { fontSize: "11px" },
            x: {
              formatter: (val) =>
                formatBucketTimestamp(
                  val,
                  tooltipDateFmt,
                  effectiveGranularity,
                  chartSeries,
                ),
            },
            y: {
              formatter: (val, { seriesIndex, dataPointIndex, w } = {}) =>
                isAbsentChartPoint(w, seriesIndex, dataPointIndex)
                  ? "-"
                  : escapeHtml(String(formatVal(val) ?? "")),
              title: {
                formatter: (seriesName) =>
                  seriesName != null && String(seriesName) !== ""
                    ? `${escapeHtml(String(seriesName))}: `
                    : "",
              },
            },
          }
        : {
            enabled: true,
            shared: false,
            // A series without markers has nothing to intersect, so a dense chart
            // finds the hovered point by position instead.
            intersect: isLineChart && !isDenseSeries,
            custom: ({ series, seriesIndex, dataPointIndex, w }) => {
              const sName = w.globals.seriesNames[seriesIndex] || "";
              const color =
                w.globals.colors[seriesIndex] || seriesColors(theme)[0];
              const val = series[seriesIndex]?.[dataPointIndex];
              const prevVal =
                dataPointIndex > 0
                  ? series[seriesIndex]?.[dataPointIndex - 1]
                  : null;
              const ts = w.globals.seriesX[seriesIndex]?.[dataPointIndex];
              const dateStr = ts
                ? formatBucketTimestamp(
                    ts,
                    tooltipDateFmt,
                    effectiveGranularity,
                    chartSeries,
                  )
                : "";
              const fmtVal = formatVal(val);
              const bg = theme.palette.background.paper;
              const border = theme.palette.divider;
              const textPrimary = theme.palette.text.primary;
              const textSecondary = theme.palette.text.secondary;
              let changeHtml = "";
              if (prevVal != null && prevVal !== 0 && val != null) {
                const pct = ((val - prevVal) / Math.abs(prevVal)) * 100;
                const sign = pct >= 0 ? "+" : "";
                const changeColor = statusColors(
                  theme,
                  pct >= 0 ? "success" : "danger",
                ).fg;
                changeHtml = `<div style="display:flex;align-items:center;gap:6px;margin-top:6px"><span style="color:${changeColor};font-weight:600;font-size:13px">${sign}${pct.toFixed(2)}%</span><span style="color:${textSecondary};font-size:11px">from previous</span></div>`;
              }
              return `<div style="display:flex;background:${bg};border:1px solid ${border};border-radius:12px;box-shadow:0 8px 24px ${isDark ? "rgba(0,0,0,0.5)" : "rgba(0,0,0,0.08)"};overflow:hidden;min-width:200px">
                                <div style="padding:14px 16px;flex:1">
                  <div style="display:flex;align-items:center;gap:6px;font-weight:600;font-size:13px;color:${textPrimary};line-height:1.3"><span style="width:8px;height:8px;border-radius:50%;flex-shrink:0;background:${color}"></span>${escapeHtml(sName)}</div>
                  <div style="font-size:11px;color:${textSecondary};margin-top:3px">${escapeHtml(dateStr)}</div>
                  <div style="display:flex;align-items:baseline;gap:8px;margin-top:8px">
                    <span style="font-weight:600;font-size:18px;color:${textPrimary}">${escapeHtml(fmtVal)}</span>
                  </div>
                  ${changeHtml}
                </div>
              </div>`;
            },
          },
    };
  }, [
    apexType,
    isLineChart,
    isStacked,
    isHorizontal,
    chartType,
    chartSeries,
    plottedChartSeries,
    chartTimeWindow,
    chartSeriesIndices,
    chartColors,
    markerSizes,
    theme,
    axisConfig,
    autoDecimals,
    isDark,
    leftAxisFormatConfig,
    previewResult?.granularity,
    granularity,
  ]);

  // Horizontal bar / stacked bar: shared row builder
  const barData = useMemo(() => {
    if (!isHorizontal) return null;
    const { rows, maxVal } = buildHorizontalBarRows(chartSeries, {
      stacked: isStacked,
    });
    const categories = rows.map((r) => {
      const name = r.label || "";
      return name.length > 25 ? name.slice(0, 22) + "..." : name;
    });
    return {
      categories,
      series: [{ name: "Value", data: rows.map((r) => r.numericTotal) }],
      rows,
      maxVal,
    };
  }, [isHorizontal, isStacked, chartSeries]);

  const showChart = viewMode !== "table" && chartHeight > 0;
  const _showTable = true;

  const serverPreviewState = getWidgetPreviewState(
    queryMutation.data?.data?.result,
    queryMutation,
  );
  const previewPreparing =
    !previewFailed &&
    canPreview &&
    !activeExactPreview &&
    (queryMutation.isPending ||
      isPreviewRefreshing ||
      serverPreviewState === "preparing");
  const previewActivity = previewPreparing && !activeExactPreview;
  const previewFailureBlocksRendering = shouldBlockWidgetPreviewForFailure({
    previewFailed,
    hasExactPreview: Boolean(activeExactPreview),
  });

  useEffect(() => {
    if (!previewActivity) return undefined;
    const timer = setTimeout(() => {
      previewGenerationRef.current += 1;
      clearTimeout(previewPollTimerRef.current);
      previewPollTimerRef.current = null;
      setIsPreviewRefreshing(false);
      setPreviewFailed(true);
    }, WIDGET_PREVIEW_MAX_WAIT_MS);
    return () => clearTimeout(timer);
  }, [previewActivity]);

  const retryPreview = useCallback(() => {
    // Not even an explicit refresh sends a query that cannot be previewed.
    if (metrics.length === 0 || previewBlocker) return;
    setPreviewFailed(false);
    runPreviewQuery(buildQueryConfig(), { refresh: true });
  }, [metrics.length, previewBlocker, buildQueryConfig, runPreviewQuery]);
  // Refresh Data in the widget menu: the preview Retry's guard and reset.
  const refreshFromMenu = () => {
    setMoreMenuAnchor(null);
    retryPreview();
  };

  const previewLoading =
    !previewFailed &&
    ((queryMutation.isPending && !activeExactPreview) ||
      (isEditing && isDashboardLoading) ||
      (canPreview && queryMutation.isIdle && !activeExactPreview));

  const emptyPreviewMessage = canPreview
    ? activeExactPreview
      ? "No data for this selection"
      : previewPreparing
        ? AGGREGATION_PREPARING_MESSAGE
        : "No data for this selection"
    : previewBlocker || "Fill in the required fields to see preview";

  const cleanupDragRef = useRef(null);
  const handleDragStart = useCallback(
    (e) => {
      e.preventDefault();
      setIsDragging(true);
      const startY = e.clientY;
      const startHeight = chartHeight;
      let rafId = null;
      const onMouseMove = (ev) => {
        if (rafId) cancelAnimationFrame(rafId);
        rafId = requestAnimationFrame(() => {
          const delta = ev.clientY - startY;
          const newH = Math.max(60, Math.min(600, startHeight + delta));
          setChartHeight(newH);
          if (newH <= 120) setViewMode("table");
          else if (newH <= 250) setViewMode("split-table");
          else if (newH <= 450) setViewMode("split-chart");
          else setViewMode("chart");
        });
      };
      const onMouseUp = () => {
        setIsDragging(false);
        if (rafId) cancelAnimationFrame(rafId);
        window.removeEventListener("mousemove", onMouseMove);
        window.removeEventListener("mouseup", onMouseUp);
        cleanupDragRef.current = null;
      };
      window.addEventListener("mousemove", onMouseMove);
      window.addEventListener("mouseup", onMouseUp);
      cleanupDragRef.current = () => {
        window.removeEventListener("mousemove", onMouseMove);
        window.removeEventListener("mouseup", onMouseUp);
      };
    },
    [chartHeight],
  );

  useEffect(() => {
    return () => {
      if (cleanupDragRef.current) cleanupDragRef.current();
    };
  }, []);

  // Show a loading indicator only while the dashboard is resolving or
  // switching across workspaces; normal dashboard loading keeps the editor's
  // inline loading state.
  if (isResolvingWorkspace || isSwitchingWorkspace) {
    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          justifyContent: "center",
          alignItems: "center",
          height: "60vh",
          gap: 2,
        }}
      >
        <CircularProgress />
        {isResolvingWorkspace && (
          <Typography color="text.secondary">
            Looking for this dashboard…
          </Typography>
        )}
      </Box>
    );
  }

  // A definite 404 (after the cross-workspace resolve has run) is the only
  // case rendered as "not found" here. Transient failures (network / 5xx) —
  // of the dashboard fetch or of the resolve call itself — must fall
  // through to the editorLoadState error branch below, which shows the
  // retry UI instead of claiming the dashboard is missing.
  const dashboardIsNotFound = isDashboardError
    ? dashboardError?.statusCode === 404
    : resolveAttemptedWorkspace;
  if (!dashboard && dashboardIsNotFound && !resolveWorkspaceFailedTransiently) {
    return (
      <Box
        sx={{
          display: "flex",
          justifyContent: "center",
          alignItems: "center",
          height: "60vh",
        }}
      >
        <Typography color="text.secondary">
          {resolveAttemptedWorkspace
            ? "Dashboard not found or you may not have access to this workspace."
            : "Dashboard not found"}
        </Typography>
      </Box>
    );
  }

  const editorLoadState = getWidgetEditorLoadState({
    isEditing: isRouteEditing,
    isLoading: isDashboardLoading,
    isError: isDashboardError,
    dashboard,
    widgetId,
  });
  if (editorLoadState === "error") {
    return (
      <WidgetEditorLoadFailure
        kind="error"
        onRetry={() => {
          refetchDashboard();
          retryResolveWorkspace();
        }}
        onBack={() => navigate(dashboardDetailUrl)}
      />
    );
  }
  if (editorLoadState === "missing") {
    return (
      <WidgetEditorLoadFailure
        kind="missing"
        onBack={() => navigate(dashboardDetailUrl)}
      />
    );
  }

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        bgcolor: "background.paper",
      }}
    >
      {/* Top bar */}
      <Stack
        direction="row"
        alignItems="center"
        sx={{
          px: 2,
          py: 1,
          borderBottom: `1px solid ${theme.palette.divider}`,
          gap: 1,
          minHeight: 48,
        }}
      >
        {/* Breadcrumb links */}
        <Breadcrumbs
          separator={<Iconify icon="solar:alt-arrow-right-linear" width={13} />}
          sx={{ flexShrink: 0 }}
        >
          <Link
            underline="hover"
            color="text.secondary"
            sx={{ cursor: "pointer", fontSize: "11px" }}
            onClick={() => navigate(paths.dashboard.dashboards.root)}
          >
            Dashboards
          </Link>
          <Link
            underline="hover"
            color="text.secondary"
            sx={{
              cursor: "pointer",
              fontSize: "11px",
              maxWidth: 140,
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
              display: "block",
            }}
            onClick={() => navigate(dashboardDetailUrl)}
          >
            {dashboard?.name || "Dashboard"}
          </Link>
        </Breadcrumbs>
        <Iconify
          icon="solar:alt-arrow-right-linear"
          width={13}
          sx={{ color: "text.disabled", flexShrink: 0 }}
        />

        {/* Starter template picker for new widgets */}
        {!isEditing && !isReadOnly && (
          <>
            <Button
              size="small"
              variant="outlined"
              startIcon={<Iconify icon="solar:widget-add-linear" width={15} />}
              onClick={(e) => setTemplateMenuAnchor(e.currentTarget)}
              sx={{ flexShrink: 0 }}
            >
              Start from template
            </Button>
            <Menu
              anchorEl={templateMenuAnchor}
              open={Boolean(templateMenuAnchor)}
              onClose={() => setTemplateMenuAnchor(null)}
              slotProps={{ paper: { sx: { width: 280, maxHeight: 360 } } }}
            >
              {WIDGET_TEMPLATES.map((tpl) => (
                <MenuItem
                  key={tpl.id}
                  onClick={() => applyWidgetTemplate(tpl)}
                  sx={{ py: 1, alignItems: "flex-start" }}
                >
                  <ListItemIcon sx={{ minWidth: 32, mt: 0.25 }}>
                    <Iconify icon={tpl.icon} width={18} />
                  </ListItemIcon>
                  <ListItemText
                    primary={tpl.name}
                    secondary={tpl.description}
                    primaryTypographyProps={{
                      variant: "body2",
                      fontWeight: "fontWeightMedium",
                    }}
                    secondaryTypographyProps={{
                      variant: "caption",
                      color: "text.secondary",
                    }}
                  />
                </MenuItem>
              ))}
            </Menu>
          </>
        )}

        {/* Inline editable name */}
        {editingName ? (
          <TextField
            value={chartName}
            onChange={(e) => setChartName(e.target.value)}
            onBlur={() => setEditingName(false)}
            onKeyDown={(e) => {
              if (e.key === "Enter") setEditingName(false);
            }}
            autoFocus
            size="small"
            variant="outlined"
            placeholder="Untitled widget"
            inputProps={{ maxLength: 255 }}
            sx={{
              minWidth: 200,
              maxWidth: 350,
              "& .MuiOutlinedInput-input": {
                py: 0.5,
                fontSize: "11px",
                fontWeight: 500,
              },
            }}
          />
        ) : (
          <Typography
            onClick={() => !isReadOnly && setEditingName(true)}
            sx={{
              fontSize: "11px",
              fontWeight: 500,
              cursor: isReadOnly ? "default" : "pointer",
              maxWidth: 300,
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
              "&:hover": isReadOnly ? undefined : { color: "primary.main" },
            }}
          >
            {chartName || "Untitled widget"}
          </Typography>
        )}

        {/* Description — a capped preview in the bar; the full text is read
            and edited in a popover, so the bar can't be blown out by length. */}
        <Box ref={descSlotRef} sx={{ display: "flex", minWidth: 0 }}>
          {trimmedDescription ? (
            <TruncatedTooltipText text={trimmedDescription}>
              {(measureRef) => (
                <Stack
                  direction="row"
                  alignItems="center"
                  gap={0.5}
                  role={isReadOnly ? undefined : "button"}
                  tabIndex={isReadOnly ? undefined : 0}
                  aria-label={
                    isReadOnly
                      ? undefined
                      : `Edit description: ${trimmedDescription}`
                  }
                  onClick={() => !isReadOnly && setDescOpen(true)}
                  onKeyDown={(e) => {
                    if (isReadOnly) return;
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      setDescOpen(true);
                    }
                  }}
                  sx={{
                    minWidth: 0,
                    maxWidth: 260,
                    px: 0.75,
                    py: 0.25,
                    borderRadius: 1,
                    color: "text.secondary",
                    cursor: isReadOnly ? "default" : "pointer",
                    transition: "background-color 0.15s, color 0.15s",
                    "&:hover": isReadOnly
                      ? undefined
                      : { bgcolor: "action.hover", color: "text.primary" },
                    "&:focus-visible": {
                      outline: "2px solid",
                      outlineColor: "primary.main",
                      outlineOffset: 2,
                    },
                  }}
                >
                  <Iconify
                    icon="solar:notes-linear"
                    width={13}
                    sx={{ flexShrink: 0 }}
                  />
                  <Typography
                    ref={measureRef}
                    noWrap
                    sx={{ fontSize: "11px", minWidth: 0 }}
                  >
                    {trimmedDescription}
                  </Typography>
                </Stack>
              )}
            </TruncatedTooltipText>
          ) : (
            !isReadOnly && (
              <Button
                size="small"
                startIcon={<Iconify icon="solar:add-linear" width={13} />}
                onClick={() => setDescOpen(true)}
                sx={{
                  flexShrink: 0,
                  color: "text.disabled",
                  "&:hover": { color: "text.secondary" },
                }}
              >
                Add description
              </Button>
            )
          )}
        </Box>

        <WidgetDescriptionPopover
          open={descOpen}
          anchorEl={descSlotRef.current}
          value={chartDescription}
          onChange={setChartDescription}
          onClose={() => setDescOpen(false)}
        />

        {/* Spacer */}
        <Box sx={{ flex: 1 }} />

        {/* Icon buttons */}
        <IconButton
          size="small"
          aria-label="Widget actions"
          onClick={(e) => setMoreMenuAnchor(e.currentTarget)}
          sx={{ color: "text.secondary" }}
        >
          <Iconify icon="solar:menu-dots-linear" width={18} />
        </IconButton>

        {/* More menu */}
        <Menu
          anchorEl={moreMenuAnchor}
          open={Boolean(moreMenuAnchor)}
          onClose={() => setMoreMenuAnchor(null)}
          anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
          transformOrigin={{ vertical: "top", horizontal: "right" }}
          slotProps={{ paper: { sx: { minWidth: 200 } } }}
        >
          {isEditing && canDelete && (
            <MenuItem
              onClick={() => {
                setMoreMenuAnchor(null);
                setConfirmDeleteOpen(true);
              }}
            >
              <ListItemIcon>
                <Iconify icon="solar:trash-bin-trash-linear" width={14} />
              </ListItemIcon>
              <ListItemText>Delete</ListItemText>
            </MenuItem>
          )}
          {!isReadOnly && (
            <MenuItem
              onClick={() => {
                setMoreMenuAnchor(null);
                // Delay to let MUI Menu close and release focus trap
                setTimeout(() => setEditingName(true), 150);
              }}
            >
              <ListItemIcon>
                <Iconify icon="solar:pen-linear" width={14} />
              </ListItemIcon>
              <ListItemText>Rename</ListItemText>
            </MenuItem>
          )}
          {!isReadOnly && (
            <MenuItem
              // Duplicating saves the query too, so the same block applies.
              disabled={previewBlocker != null}
              onClick={() => {
                setMoreMenuAnchor(null);
                // As with Save, a distribution the backend would refuse is
                // explained instead of sent.
                if (distributionConfigError) {
                  enqueueSnackbar(distributionConfigError, {
                    variant: "warning",
                  });
                  return;
                }
                const source = dashboard?.widgets?.find(
                  (w) => w.id === widgetId,
                );
                const dupData = {
                  name: `${(chartName || "Untitled widget").slice(0, 255 - " (copy)".length)} (copy)`,
                  description: trimmedDescription,
                  // Carry the source widget's own layout and sit the copy next
                  // to it, as the backend's duplicate endpoint does. The
                  // hardcoded height of 1 fell under the card's >50 guard, so
                  // it silently rendered at the default height instead.
                  width: source?.width || 12,
                  height: source?.height || DEFAULT_WIDGET_HEIGHT,
                  position: (source?.position ?? 0) + 1,
                  query_config: buildQueryConfig(),
                  chart_config: {
                    chart_type: chartType,
                    axis_config: toAxisConfigPayload(axisConfig),
                    visible_series: currentVisibleSeriesKeys(),
                  },
                };
                createMutation
                  .mutateAsync({ dashboardId, data: dupData })
                  .then(() => {
                    enqueueSnackbar("Widget duplicated", {
                      variant: "success",
                    });
                  })
                  .catch(() => {
                    enqueueSnackbar("Failed to duplicate widget", {
                      variant: "error",
                    });
                  });
              }}
            >
              <ListItemIcon>
                <Iconify icon="solar:copy-linear" width={14} />
              </ListItemIcon>
              <ListItemText>Duplicate</ListItemText>
            </MenuItem>
          )}
          <Divider />
          <MenuItem
            onClick={() => {
              setMoreMenuAnchor(null);
              if (!previewSeries.length) return;
              const { header, rows } = buildWidgetTable({
                previewSeries,
                aggColumnLabel,
                isDistributionChart,
                formatBucket: (x) => {
                  const exportGranularity =
                    previewResult?.granularity || granularity;
                  return formatBucketTimestamp(
                    x,
                    getBucketDateFormat(exportGranularity, {
                      variant: "export",
                      series: previewSeries,
                    }),
                    exportGranularity,
                    previewSeries,
                  );
                },
                getSeriesScalar,
              });
              const csv = buildWidgetExportCsv(header, rows);
              const blob = new Blob([csv], { type: "text/csv" });
              const url = URL.createObjectURL(blob);
              const a = document.createElement("a");
              a.href = url;
              a.download = `${chartName || "widget"}.csv`;
              a.click();
              URL.revokeObjectURL(url);
            }}
          >
            <ListItemIcon>
              <Iconify icon="solar:download-minimalistic-linear" width={14} />
            </ListItemIcon>
            <ListItemText>Export CSV</ListItemText>
          </MenuItem>
          <MenuItem
            onClick={async () => {
              setMoreMenuAnchor(null);
              if (!previewSeries.length) return;
              const { header, rows } = buildWidgetTable({
                previewSeries,
                aggColumnLabel,
                isDistributionChart,
                formatBucket: (x) => {
                  const exportGranularity =
                    previewResult?.granularity || granularity;
                  return formatBucketTimestamp(
                    x,
                    getBucketDateFormat(exportGranularity, {
                      variant: "export",
                      series: previewSeries,
                    }),
                    exportGranularity,
                    previewSeries,
                  );
                },
                getSeriesScalar,
              });
              const csv = buildWidgetCopyTsv(header, rows);
              const ok = await copyToClipboard(csv);
              enqueueSnackbar(
                ok ? "Copied to clipboard" : "Couldn't copy to clipboard",
                { variant: ok ? "success" : "error" },
              );
            }}
          >
            <ListItemIcon>
              <Iconify icon="solar:clipboard-linear" width={14} />
            </ListItemIcon>
            <ListItemText>Copy CSV</ListItemText>
          </MenuItem>
          <Divider />
          <MenuItem
            disabled={isPreviewRefreshing || !canPreview}
            onClick={refreshFromMenu}
          >
            <ListItemIcon>
              {isPreviewRefreshing ? (
                <CircularProgress size={16} />
              ) : (
                <Iconify icon="solar:refresh-linear" width={14} />
              )}
            </ListItemIcon>
            <ListItemText>
              {isPreviewRefreshing ? "Refreshing Data" : "Refresh Data"}
            </ListItemText>
          </MenuItem>
        </Menu>

        <ConfirmDialog
          open={confirmDeleteOpen}
          onClose={() => setConfirmDeleteOpen(false)}
          title="Delete Widget"
          content={`Are you sure you want to delete "${chartName || "this widget"}"? This action cannot be undone.`}
          action={
            <Button
              variant="contained"
              color="error"
              size="small"
              onClick={confirmDeleteWidget}
              disabled={deleteMutation.isPending}
            >
              Delete
            </Button>
          }
        />

        <Button
          onClick={() => navigate(dashboardDetailUrl)}
          sx={{ color: "text.primary" }}
        >
          Close
        </Button>
        <CustomTooltip
          show={isReadOnly}
          type=""
          title="You don't have permission to edit widgets."
          size="small"
          arrow
        >
          <span>
            <Button
              variant="contained"
              onClick={handleSave}
              disabled={isReadOnly || saveStatus !== "idle"}
              color={saveStatus === "saved" ? "success" : "primary"}
              startIcon={
                saveStatus === "saved" ? (
                  <Iconify icon="solar:check-linear" width={18} />
                ) : undefined
              }
            >
              {saveStatus === "saving"
                ? "Saving..."
                : saveStatus === "saved"
                  ? "Saved"
                  : "Save"}
            </Button>
          </span>
        </CustomTooltip>
      </Stack>

      {/* Main content area */}
      <Box sx={{ display: "flex", flex: 1, overflow: "hidden" }}>
        {/* Left: Chart area */}
        <Box
          sx={{
            flex: 1,
            p: 2,
            display: "flex",
            flexDirection: "column",
            gap: 2,
            overflow: "auto",
          }}
        >
          {/* Time range + granularity + chart type — single row */}
          <Stack direction="row" alignItems="center" gap={1.5} flexWrap="wrap">
            {/* Time preset pill group */}
            <Box
              sx={{
                display: "inline-flex",
                border: `1px solid ${theme.palette.divider}`,
                borderRadius: 1,
                overflow: "hidden",
                flexShrink: 0,
              }}
            >
              {DATE_PRESETS.map((p, i) => (
                <Box
                  key={p.value}
                  ref={p.value === "custom" ? customDateAnchorRef : undefined}
                  onClick={() => {
                    if (p.value === "custom") {
                      setTimePreset("custom");
                      setIsDatePickerOpen(true);
                    } else {
                      setTimePreset(p.value);
                      setGranularity(
                        PRESET_DEFAULT_GRANULARITY[p.value] || "day",
                      );
                    }
                  }}
                  sx={{
                    px: 1.5,
                    py: 0.6,
                    cursor: "pointer",
                    fontSize: "11px",
                    fontWeight: timePreset === p.value ? 600 : 400,
                    color:
                      timePreset === p.value
                        ? theme.palette.text.primary
                        : theme.palette.text.secondary,
                    bgcolor:
                      timePreset === p.value
                        ? "action.selected"
                        : "transparent",
                    borderRight:
                      i < DATE_PRESETS.length - 1
                        ? `1px solid ${theme.palette.divider}`
                        : "none",
                    whiteSpace: "nowrap",
                    userSelect: "none",
                    transition: "all 0.15s",
                    display: "inline-flex",
                    alignItems: "center",
                    gap: 0.5,
                    "&:hover": {
                      bgcolor: "action.hover",
                    },
                  }}
                >
                  {p.value === "custom" && (
                    <Iconify icon="solar:calendar-linear" width={14} />
                  )}
                  {p.value === "custom" && calendarDates
                    ? `${format(calendarDates[0], "MMM dd")} - ${format(getDateRangeDisplayEnd(calendarDates), "MMM dd")}`
                    : p.label}
                </Box>
              ))}
            </Box>

            <CustomDateRangePicker
              open={isDatePickerOpen}
              onClose={() => setIsDatePickerOpen(false)}
              anchorEl={customDateAnchorRef.current}
              value={customDateRange}
              displayValue={calendarDates}
              setDateFilter={(range) => {
                // Kept exactly as the calendar returns them: unchanged saved
                // bounds come back as they were passed in.
                if (range?.[0] && range[1]) {
                  setCustomDateRange([range[0], range[1]]);
                }
              }}
              setDateOption={() => setTimePreset("custom")}
            />

            <Box sx={{ flex: 1, minWidth: 0 }} />

            {/* Granularity dropdown. A distribution is one histogram over the
                whole range, so it has no granularity to pick. */}
            <CustomTooltip
              show={isDistributionChart}
              size="small"
              title="A score distribution covers the whole time range, so it has no granularity"
              placement="bottom"
            >
              {/* The tooltip listens on a wrapper, not on the disabled select
                  itself. Inline-flex keeps the wrapper the select's own size,
                  so the row is unchanged when no tooltip is shown. */}
              <Box component="span" sx={{ display: "inline-flex" }}>
                <FormControl
                  size="small"
                  sx={{ minWidth: 80 }}
                  disabled={isDistributionChart}
                >
                  <Select
                    value={granularity}
                    onChange={(e) => setGranularity(e.target.value)}
                    sx={{
                      fontSize: "11px",
                      "& .MuiSelect-select": { py: 0.7 },
                    }}
                  >
                    {allowedGranularities.map((g) => (
                      <MenuItem key={g.value} value={g.value}>
                        {g.label}
                      </MenuItem>
                    ))}
                  </Select>
                </FormControl>
              </Box>
            </CustomTooltip>

            {/* Chart type dropdown */}
            <FormControl size="small" sx={{ minWidth: 120 }}>
              <Select
                value={chartType}
                onChange={(e) => setChartType(e.target.value)}
                sx={{ fontSize: "11px", "& .MuiSelect-select": { py: 0.7 } }}
                renderValue={(val) => {
                  const ct = CHART_TYPES.find((t) => t.value === val);
                  return (
                    <Stack direction="row" alignItems="center" gap={0.5}>
                      <Iconify
                        icon={ct?.icon || "solar:graph-up-linear"}
                        width={14}
                      />
                      {ct?.label || val}
                    </Stack>
                  );
                }}
              >
                {CHART_TYPES.map((ct, i) => {
                  const prev = i > 0 ? CHART_TYPES[i - 1] : null;
                  const showDivider = prev && prev.group !== ct.group;
                  // A pie shows parts of one whole, so it needs a breakdown to
                  // slice by — without one every metric is a single value and
                  // would render as a meaningless 100% circle (TH-6530).
                  const pieDisabled = ct.value === "pie" && !hasBreakdown;
                  const label = (
                    <Stack direction="row" alignItems="center" gap={0.5}>
                      <Iconify icon={ct.icon} width={14} />
                      {ct.label}
                    </Stack>
                  );
                  return [
                    showDivider && <Divider key={`div-${i}`} />,
                    // The tooltip goes inside the MenuItem, never around it:
                    // Select matches its current value against `props.value` on
                    // its direct children, and a wrapper has none. A legacy
                    // breakdown-less pie widget is exactly the case where the
                    // disabled item is also the selected one, so wrapping it
                    // made MUI log an out-of-range value and forward option
                    // props onto the wrapper.
                    <MenuItem
                      key={ct.value}
                      value={ct.value}
                      disabled={pieDisabled}
                    >
                      {pieDisabled ? (
                        <CustomTooltip
                          show
                          size="small"
                          title="Add a breakdown to slice the pie by"
                          placement="right"
                        >
                          {/* A disabled MenuItem sets pointer-events: none, so
                              the trigger has to opt back in to receive hover —
                              and span the whole row, or the dead area beside
                              the label swallows the pointer. */}
                          <Stack sx={{ pointerEvents: "auto", width: "100%" }}>
                            {label}
                          </Stack>
                        </CustomTooltip>
                      ) : (
                        label
                      )}
                    </MenuItem>,
                  ];
                })}
              </Select>
            </FormControl>
          </Stack>

          {/* Chart + View toggles + Data table */}
          <Box
            ref={chartAncestorRef}
            sx={{
              flex: 1,
              border: `1px solid ${theme.palette.divider}`,
              borderRadius: 1,
              display: "flex",
              flexDirection: "column",
              overflow: "hidden",
            }}
          >
            {/* Bar chart — horizontal bars (left) + search/checkboxes (right) */}
            {isHorizontal && (previewLoading || previewPreparing) && (
              <Box
                sx={{
                  flex: 1,
                  display: "flex",
                  justifyContent: "center",
                  alignItems: "center",
                }}
              >
                <WidgetPreviewStatus
                  state={previewPreparing ? "preparing" : "loading"}
                />
              </Box>
            )}
            {isHorizontal && previewFailureBlocksRendering && (
              <Box sx={{ p: 2 }}>
                <WidgetPreviewStatus state="failed" onRetry={retryPreview} />
              </Box>
            )}
            {isHorizontal &&
              !previewLoading &&
              !previewPreparing &&
              !previewFailureBlocksRendering &&
              previewSeries.length === 0 && (
                <Box
                  sx={{
                    flex: 1,
                    display: "flex",
                    justifyContent: "center",
                    alignItems: "center",
                  }}
                >
                  <Typography variant="body2" color="text.secondary">
                    {emptyPreviewMessage}
                  </Typography>
                </Box>
              )}
            {isHorizontal &&
            previewSeries.length > 0 &&
            !previewLoading &&
            !previewPreparing &&
            !previewFailureBlocksRendering
              ? (() => {
                  const maxVal = barData.maxVal || 1;
                  const allIndicesBar = previewSeries.map((_, idx) => idx);
                  const toggleBarSeries = (si) => {
                    const current = visibleSeries || new Set(allIndicesBar);
                    const next = new Set(current);
                    if (next.has(si)) next.delete(si);
                    else next.add(si);
                    setVisibleSeries(
                      next.size === previewSeries.length ? null : next,
                    );
                  };
                  const allBarChecked =
                    visibleSeries === null ||
                    visibleSeries?.size === previewSeries.length;
                  const someBarChecked =
                    visibleSeries !== null &&
                    visibleSeries.size > 0 &&
                    visibleSeries.size < previewSeries.length;
                  return (
                    <Box
                      sx={{
                        flex: 1,
                        display: "flex",
                        flexDirection: "column",
                        overflow: "hidden",
                      }}
                    >
                      {/* Legend */}
                      <Stack
                        direction="row"
                        gap={2}
                        flexWrap="wrap"
                        justifyContent="center"
                        sx={{ px: 2, pt: 2, pb: 1 }}
                      >
                        {chartSeries.map((s, i) => {
                          const color = getSeriesColor(
                            s.name,
                            seriesColorMap,
                            palette,
                          );
                          return (
                            <Stack
                              key={i}
                              direction="row"
                              alignItems="center"
                              gap={0.5}
                            >
                              <Box
                                sx={{
                                  width: 10,
                                  height: 10,
                                  borderRadius: "4px",
                                  bgcolor: color,
                                  flexShrink: 0,
                                }}
                              />
                              <Typography
                                variant="caption"
                                sx={{
                                  color: "text.secondary",
                                  fontWeight: 500,
                                  fontSize: "11px",
                                }}
                              >
                                {s.name}
                              </Typography>
                            </Stack>
                          );
                        })}
                      </Stack>
                      {/* Main row: bars left, checkboxes right */}
                      <Box
                        sx={{ flex: 1, display: "flex", overflow: "hidden" }}
                      >
                        {/* Bar table */}
                        <Box
                          sx={{
                            flex: 1,
                            display: "flex",
                            flexDirection: "column",
                            overflow: "hidden",
                          }}
                        >
                          {/* Column headers */}
                          <Box
                            sx={{
                              display: "flex",
                              alignItems: "center",
                              px: 2,
                              py: 1,
                              borderBottom: `1px solid ${theme.palette.divider}`,
                            }}
                          >
                            <Typography
                              variant="caption"
                              sx={{
                                width: 160,
                                minWidth: 160,
                                flexShrink: 0,
                                fontWeight: 600,
                                color: "text.secondary",
                                fontSize: "11px",
                              }}
                            >
                              Metric
                            </Typography>
                            <Typography
                              variant="caption"
                              sx={{
                                flex: 1,
                                fontWeight: 600,
                                color: "text.secondary",
                                fontSize: "11px",
                              }}
                            >
                              Value
                            </Typography>
                          </Box>
                          {/* Bar rows */}
                          <Box
                            data-testid="horizontal-bar-chart"
                            data-stacked={String(isStacked)}
                            sx={{ flex: 1, overflow: "auto", px: 2 }}
                          >
                            {barData.rows.map((row, i) => {
                              const fmtVal =
                                row.total == null
                                  ? "—"
                                  : formatValFn(row.total);
                              return (
                                <Box
                                  key={row.key}
                                  data-testid="horizontal-bar-row"
                                  sx={{
                                    display: "flex",
                                    alignItems: "center",
                                    py: 1.2,
                                    borderBottom: `1px solid ${theme.palette.divider}`,
                                    "&:last-child": { borderBottom: "none" },
                                  }}
                                >
                                  <Typography
                                    variant="body2"
                                    sx={{
                                      width: 160,
                                      minWidth: 160,
                                      flexShrink: 0,
                                      fontWeight: 500,
                                      fontSize: "11px",
                                      color: "text.primary",
                                      overflow: "hidden",
                                      textOverflow: "ellipsis",
                                      whiteSpace: "nowrap",
                                      pr: 1.5,
                                    }}
                                    title={row.label || barData.categories[i]}
                                  >
                                    {barData.categories[i]}
                                  </Typography>
                                  <Box
                                    sx={{
                                      flex: 1,
                                      display: "flex",
                                      alignItems: "center",
                                      gap: 1.5,
                                    }}
                                  >
                                    <Box
                                      sx={{
                                        flex: 1,
                                        height: 22,
                                        bgcolor: "action.hover",
                                        borderRadius: "4px",
                                        overflow: "hidden",
                                        display: "flex",
                                      }}
                                    >
                                      {row.segments.map((seg, segIdx) => {
                                        const color = getSeriesColor(
                                          seg.colorKey,
                                          seriesColorMap,
                                          palette,
                                        );
                                        const pct =
                                          maxVal > 0
                                            ? (Math.abs(seg.numericValue) /
                                                maxVal) *
                                              100
                                            : 0;
                                        const segWidth = isStacked
                                          ? pct
                                          : Math.max(pct, 1);
                                        return (
                                          <Box
                                            key={seg.key}
                                            data-testid="horizontal-bar-segment"
                                            title={
                                              isStacked
                                                ? `${seg.name}: ${seg.value == null ? "—" : formatValFn(seg.value)}`
                                                : undefined
                                            }
                                            sx={{
                                              height: "100%",
                                              width: `${segWidth}%`,
                                              bgcolor: color,
                                              borderRadius: isStacked
                                                ? segIdx === 0 &&
                                                  row.segments.length === 1
                                                  ? "4px"
                                                  : 0
                                                : "4px",
                                              transition: "width 0.4s ease",
                                              flexShrink: 0,
                                            }}
                                          />
                                        );
                                      })}
                                    </Box>
                                    <Typography
                                      variant="body2"
                                      sx={{
                                        minWidth: 70,
                                        textAlign: "right",
                                        fontWeight: 600,
                                        fontSize: "11px",
                                        color: "text.primary",
                                        fontVariantNumeric: "tabular-nums",
                                        flexShrink: 0,
                                      }}
                                    >
                                      {fmtVal}
                                    </Typography>
                                  </Box>
                                </Box>
                              );
                            })}
                          </Box>
                        </Box>
                        {/* Right sidebar: search + checkboxes */}
                        <Box
                          sx={{
                            width: 200,
                            minWidth: 200,
                            borderLeft: `1px solid ${theme.palette.divider}`,
                            display: "flex",
                            flexDirection: "column",
                            overflow: "hidden",
                          }}
                        >
                          {/* Search */}
                          <Box sx={{ px: 1.5, pt: 1.5, pb: 1 }}>
                            <TextField
                              size="small"
                              fullWidth
                              placeholder="Search"
                              value={tableSearch}
                              onChange={(e) => setTableSearch(e.target.value)}
                              InputProps={{
                                startAdornment: (
                                  <InputAdornment position="start">
                                    <Iconify
                                      icon="solar:magnifier-linear"
                                      width={14}
                                      sx={{ color: "text.disabled" }}
                                    />
                                  </InputAdornment>
                                ),
                              }}
                              sx={{
                                "& .MuiOutlinedInput-root": {
                                  fontSize: "11px",
                                },
                              }}
                            />
                          </Box>
                          {/* Metric count */}
                          <Box sx={{ px: 1.5, pb: 0.5 }}>
                            <Typography
                              variant="caption"
                              color="text.secondary"
                              sx={{ fontSize: "11px" }}
                            >
                              Metric {chartSeries.length} of{" "}
                              {previewSeries.length}
                            </Typography>
                          </Box>
                          {/* Select all */}
                          <ButtonBase
                            component="div"
                            sx={{
                              justifyContent: "flex-start",
                              textAlign: "left",
                              px: 1.5,
                              pb: 0.5,
                              display: "flex",
                              alignItems: "center",
                              gap: 0.5,
                              cursor: "pointer",
                            }}
                            onClick={() => {
                              if (allBarChecked) setVisibleSeries(new Set());
                              else setVisibleSeries(null);
                            }}
                          >
                            <Checkbox
                              size="small"
                              checked={allBarChecked}
                              indeterminate={someBarChecked}
                              sx={{ p: 0 }}
                            />
                            <Typography
                              variant="body2"
                              sx={{ fontWeight: 600, fontSize: "11px" }}
                            >
                              Select all
                            </Typography>
                          </ButtonBase>
                          {/* Individual checkboxes */}
                          <Box sx={{ flex: 1, overflow: "auto", px: 0.5 }}>
                            {previewSeries.map((s, si) => {
                              if (
                                tableSearch.trim() &&
                                !s.name
                                  .toLowerCase()
                                  .includes(tableSearch.toLowerCase())
                              )
                                return null;
                              const checked =
                                visibleSeries === null ||
                                visibleSeries?.has(si);
                              const color = getSeriesColor(
                                s.name,
                                seriesColorMap,
                                palette,
                              );
                              return (
                                <ButtonBase
                                  component="div"
                                  key={si}
                                  sx={{
                                    justifyContent: "flex-start",
                                    textAlign: "left",
                                    display: "flex",
                                    alignItems: "center",
                                    gap: 0.5,
                                    px: 1,
                                    py: 0.6,
                                    borderRadius: "4px",
                                    cursor: "pointer",
                                    "&:hover": { bgcolor: "action.hover" },
                                  }}
                                  onClick={() => toggleBarSeries(si)}
                                >
                                  <Checkbox
                                    size="small"
                                    checked={checked}
                                    tabIndex={-1}
                                    sx={{
                                      p: 0,
                                      color,
                                      "&.Mui-checked": { color },
                                    }}
                                  />
                                  <Typography
                                    variant="body2"
                                    sx={{
                                      fontSize: "11px",
                                      fontWeight: 500,
                                      overflow: "hidden",
                                      textOverflow: "ellipsis",
                                      whiteSpace: "nowrap",
                                    }}
                                  >
                                    {s.name}
                                  </Typography>
                                </ButtonBase>
                              );
                            })}
                          </Box>
                        </Box>
                      </Box>
                    </Box>
                  );
                })()
              : null}

            {/* Chart area (non-bar) */}
            {!isHorizontal && showChart && (
              <Box
                sx={{
                  height:
                    viewMode === "chart" ? "calc(100% - 40px)" : chartHeight,
                  minHeight: viewMode === "table" ? 0 : 150,
                  flexShrink: 0,
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  p: 2,
                  overflow: "hidden",
                }}
              >
                {previewLoading || previewPreparing ? (
                  <WidgetPreviewStatus
                    state={previewPreparing ? "preparing" : "loading"}
                  />
                ) : previewFailureBlocksRendering ? (
                  <WidgetPreviewStatus state="failed" onRetry={retryPreview} />
                ) : previewSeries.length > 0 ? (
                  <Box sx={{ width: "100%", height: "100%" }}>
                    {isMetricCard || (isPie && !pieHasBreakdown) ? (
                      <Stack
                        direction="row"
                        gap={3}
                        justifyContent="center"
                        alignItems="center"
                        sx={{ height: "100%" }}
                      >
                        {chartSeries.map((s, i) => {
                          // Honour the metric's own aggregation and unit, so
                          // this matches the saved widget exactly.
                          const value = getSeriesScalar(
                            s.data,
                            s.aggregation,
                            s.aggregateValue,
                          );
                          const cellConfig = s.unit
                            ? {
                                ...leftAxisFormatConfig,
                                ...getUnitRendering(s.unit),
                              }
                            : leftAxisFormatConfig;
                          return (
                            <Box key={i} sx={{ textAlign: "center" }}>
                              <Typography
                                variant="h2"
                                sx={{
                                  color: chartColors[i % chartColors.length],
                                }}
                              >
                                {value == null
                                  ? "—"
                                  : formatValueWithConfig(value, cellConfig, {
                                      fallbackDecimals: autoDecimals,
                                    })}
                              </Typography>
                              <Typography
                                variant="body2"
                                color="text.secondary"
                              >
                                {s.name}
                              </Typography>
                            </Box>
                          );
                        })}
                      </Stack>
                    ) : isTable ? (
                      /* Data table — Time as rows, Segments as columns */
                      (() => {
                        // One row per bucket becomes thousands of rows at
                        // minute granularity, so empty buckets are dropped and
                        // the remainder capped (TH-7757).
                        const bucketPlan = getTableBucketPlan(chartSeries);
                        const tableGranularity =
                          previewResult?.granularity || granularity;
                        const dateFmt = getBucketDateFormat(tableGranularity, {
                          variant: "compact",
                          series: chartSeries,
                        });
                        return (
                          <Box
                            sx={{
                              overflow: "auto",
                              width: "100%",
                              flex: 1,
                              minHeight: 0,
                            }}
                          >
                            <table
                              style={{
                                width: "100%",
                                borderCollapse: "collapse",
                                fontSize: "11px",
                              }}
                            >
                              <thead>
                                <tr>
                                  <th
                                    style={{
                                      textAlign: "left",
                                      padding: "8px 12px",
                                      fontWeight: 600,
                                      fontSize: "11px",
                                      color: theme.palette.text.secondary,
                                      borderBottom: `2px solid ${theme.palette.divider}`,
                                      position: "sticky",
                                      top: 0,
                                      left: 0,
                                      background:
                                        theme.palette.background.paper,
                                      zIndex: 3,
                                      minWidth: 120,
                                    }}
                                  >
                                    Time
                                    {describeTableBuckets(bucketPlan) && (
                                      <Box
                                        component="span"
                                        sx={{
                                          display: "block",
                                          fontWeight: 400,
                                          fontSize: "10px",
                                          color: "text.disabled",
                                          whiteSpace: "nowrap",
                                        }}
                                      >
                                        {describeTableBuckets(bucketPlan)}
                                      </Box>
                                    )}
                                  </th>
                                  {chartSeries.map((s, i) => (
                                    <th
                                      key={i}
                                      style={{
                                        textAlign: "right",
                                        padding: "8px 12px",
                                        fontWeight: 500,
                                        fontSize: "11px",
                                        color: theme.palette.text.secondary,
                                        borderBottom: `2px solid ${theme.palette.divider}`,
                                        position: "sticky",
                                        top: 0,
                                        background:
                                          theme.palette.background.paper,
                                        zIndex: 2,
                                        whiteSpace: "nowrap",
                                      }}
                                    >
                                      <span
                                        style={{
                                          display: "inline-flex",
                                          alignItems: "center",
                                          gap: 4,
                                        }}
                                      >
                                        <Box
                                          component="span"
                                          sx={{
                                            width: 8,
                                            height: 8,
                                            borderRadius: "4px",
                                            bgcolor: getSeriesColor(
                                              s.name,
                                              seriesColorMap,
                                              palette,
                                            ),
                                            display: "inline-block",
                                          }}
                                        />
                                        {s.name}
                                      </span>
                                    </th>
                                  ))}
                                </tr>
                              </thead>
                              <tbody>
                                {bucketPlan.indices.map((ri) => {
                                  // The plan is sized by the widest series, so
                                  // a shorter chartSeries[0] must not drop a
                                  // row another series still reports
                                  // (TH-7757 review).
                                  const pt = chartSeries.find(
                                    (s) => s?.data?.[ri],
                                  )?.data?.[ri];
                                  if (!pt) return null;
                                  const hasData = chartSeries.some(
                                    (s) =>
                                      s.data[ri]?.y != null &&
                                      s.data[ri].y !== 0,
                                  );
                                  return (
                                    <tr
                                      key={ri}
                                      style={{
                                        borderBottom: `1px solid ${theme.palette.divider}`,
                                        opacity: hasData ? 1 : 0.5,
                                      }}
                                    >
                                      <td
                                        style={{
                                          padding: "6px 12px",
                                          fontWeight: 500,
                                          color: theme.palette.text.primary,
                                          position: "sticky",
                                          left: 0,
                                          background:
                                            theme.palette.background.paper,
                                          zIndex: 1,
                                          whiteSpace: "nowrap",
                                        }}
                                      >
                                        {formatBucketTimestamp(
                                          pt.x,
                                          dateFmt,
                                          tableGranularity,
                                          chartSeries,
                                        )}
                                      </td>
                                      {chartSeries.map((s, si) => {
                                        const val = s.data[ri]?.y;
                                        return (
                                          <td
                                            key={si}
                                            style={{
                                              textAlign: "right",
                                              padding: "6px 12px",
                                              fontVariantNumeric:
                                                "tabular-nums",
                                              color:
                                                val && val !== 0
                                                  ? theme.palette.text.primary
                                                  : theme.palette.text.disabled,
                                            }}
                                          >
                                            {val != null
                                              ? val >= 1000
                                                ? val.toLocaleString(
                                                    undefined,
                                                    {
                                                      maximumFractionDigits: 0,
                                                    },
                                                  )
                                                : val % 1 === 0
                                                  ? val
                                                  : val.toFixed(2)
                                              : "-"}
                                          </td>
                                        );
                                      })}
                                    </tr>
                                  );
                                })}
                              </tbody>
                            </table>
                          </Box>
                        );
                      })()
                    ) : isPie ? (
                      <WidgetPieCharts
                        groups={pieGroups}
                        colorFor={pieColorFor}
                        baseFormatConfig={leftAxisFormatConfig}
                        fallbackDecimals={autoDecimals}
                      />
                    ) : isDistributionChart ? (
                      <WidgetScoreDistribution
                        series={previewSeries[0]}
                        unscoredCount={
                          previewRenderableMetrics[0]?.metric?.unscored_count
                        }
                        color={getSeriesColor(
                          previewSeries[0]?.name,
                          seriesColorMap,
                          palette,
                        )}
                      />
                    ) : outOfRangeWarning ? (
                      <Box
                        sx={{
                          display: "flex",
                          alignItems: "center",
                          width: "100%",
                          height: "100%",
                          px: 2,
                        }}
                      >
                        <Alert severity="warning" sx={{ width: "100%" }}>
                          {outOfRangeWarning}
                        </Alert>
                      </Box>
                    ) : (
                      <Box
                        ref={lineChartRef}
                        sx={{
                          display: "flex",
                          flexDirection: "column",
                          width: "100%",
                          height: "100%",
                        }}
                      >
                        {chartSeries.length > 1 && (
                          <ChartLegend
                            items={chartSeries.map((s) => s.name)}
                            colors={chartColors}
                            onHoverSeries={handleLegendHover}
                            onLeaveSeries={handleLegendLeave}
                          />
                        )}
                        <Box sx={{ flex: 1, minHeight: 0 }}>
                          <ReactApexChart
                            key={`${axisConfig.leftY.unit}-${axisConfig.leftY.prefixSuffix}-${axisConfig.leftY.abbreviation}-${axisConfig.leftY.decimals}-${axisConfig.leftY.outOfBounds}-${axisConfig.rightY.unit}-${axisConfig.rightY.prefixSuffix}-${axisConfig.rightY.abbreviation}-${axisConfig.rightY.decimals}-${axisConfig.rightY.outOfBounds}-${JSON.stringify(axisConfig.seriesAxis)}-${axisConfig.rightY.visible}`}
                            options={chartOptions}
                            series={plottedChartSeries}
                            type={apexType}
                            height="100%"
                          />
                        </Box>
                      </Box>
                    )}
                  </Box>
                ) : (
                  <Typography variant="body2" color="text.secondary">
                    {emptyPreviewMessage}
                  </Typography>
                )}
              </Box>
            )}

            {/* Divider bar with toggle buttons + drag handle */}
            {previewSeries.length > 0 &&
              !isMetricCard &&
              !isHorizontal &&
              !isTable && (
                <Box
                  onMouseDown={handleDragStart}
                  sx={{
                    position: "relative",
                    flexShrink: 0,
                    cursor: "row-resize",
                    py: 0.5,
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    "&:hover .divider-line": {
                      bgcolor: "primary.main",
                      opacity: 1,
                    },
                  }}
                >
                  {/* Divider line — subtle by default, colored on hover */}
                  <Box
                    className="divider-line"
                    sx={{
                      position: "absolute",
                      left: 0,
                      right: 0,
                      top: "50%",
                      transform: "translateY(-50%)",
                      height: 3,
                      bgcolor: "divider",
                      opacity: 1,
                      transition: "background-color 0.15s, opacity 0.15s",
                      ...(isDragging && {
                        bgcolor: "primary.main",
                        opacity: 1,
                      }),
                    }}
                  />
                  {/* Toggle buttons on top of the line */}
                  <Stack
                    direction="row"
                    sx={{
                      position: "relative",
                      zIndex: 1,
                      border: `1px solid ${theme.palette.divider}`,
                      borderRadius: "8px",
                      overflow: "hidden",
                      bgcolor: "background.paper",
                    }}
                  >
                    {[
                      {
                        mode: "table",
                        icon: "solar:table-linear",
                        height: 0,
                        tip: "Table",
                      },
                      {
                        mode: "split-table",
                        icon: "solar:panel-top-linear",
                        height: 180,
                        tip: "Chart + Table",
                      },
                      {
                        mode: "split-chart",
                        icon: "mdi:page-layout-body",
                        height: 350,
                        tip: "Chart (expanded)",
                      },
                      {
                        mode: "chart",
                        icon: "solar:graph-up-linear",
                        height: 600,
                        tip: "Chart only",
                      },
                    ].map(({ mode, icon, height, tip }) => (
                      <Tooltip key={mode} title={tip} placement="top">
                        <IconButton
                          size="small"
                          onClick={(e) => {
                            e.stopPropagation();
                            setViewMode(mode);
                            setChartHeight(height);
                          }}
                          onMouseDown={(e) => e.stopPropagation()}
                          sx={{
                            bgcolor:
                              viewMode === mode
                                ? "action.selected"
                                : "transparent",
                            "&:hover": {
                              bgcolor:
                                viewMode === mode
                                  ? "action.selected"
                                  : "action.hover",
                            },
                          }}
                        >
                          <Iconify
                            icon={icon}
                            width={18}
                            sx={{
                              color:
                                viewMode === mode
                                  ? "text.primary"
                                  : "text.disabled",
                            }}
                          />
                        </IconButton>
                      </Tooltip>
                    ))}
                  </Stack>
                </Box>
              )}

            {/* Pie chart: summary columns below the chart */}
            {/* Pie chart: one summary column per metric */}
            {isPie && pieGroups.length > 0 && (
              <Box
                sx={{
                  flex: 1,
                  display: "flex",
                  alignItems: "flex-start",
                  justifyContent: "center",
                  borderTop: `1px solid ${theme.palette.divider}`,
                  overflow: "auto",
                }}
              >
                {pieGroups.map((g, i) => (
                  <Box
                    key={g.metricIndex}
                    sx={{
                      flex: 1,
                      textAlign: "center",
                      py: 2,
                      px: 1.5,
                      borderRight:
                        i < pieGroups.length - 1
                          ? `1px solid ${theme.palette.divider}`
                          : "none",
                    }}
                  >
                    <Typography
                      variant="body2"
                      sx={{
                        fontWeight: 600,
                        fontSize: "11px",
                        color: "text.primary",
                      }}
                    >
                      {LETTER_LABELS[g.metricIndex]} {g.metricName}
                    </Typography>
                    <Typography
                      variant="caption"
                      sx={{
                        color: "text.secondary",
                        fontSize: "11px",
                        display: "block",
                      }}
                    >
                      {g.aggregation} · {g.slices.length}{" "}
                      {g.slices.length === 1 ? "slice" : "slices"}
                    </Typography>
                  </Box>
                ))}
              </Box>
            )}

            {/* Data table — with inline checkboxes (not for bar/table/pie charts) */}
            {previewSeries.length > 0 &&
              !isMetricCard &&
              !isHorizontal &&
              !isTable &&
              !isPie &&
              (() => {
                const allIndices = previewSeries.map((_, i) => i);
                const allChecked =
                  visibleSeries === null ||
                  visibleSeries?.size === previewSeries.length;
                const someChecked =
                  visibleSeries !== null &&
                  visibleSeries.size > 0 &&
                  visibleSeries.size < previewSeries.length;
                // Empty buckets are dropped and the remainder capped, so a
                // minute-granularity range cannot render thousands of columns.
                // The CSV export above still writes every bucket.
                const bucketPlan = getTableBucketPlan(previewSeries);
                // The plan is sized by the widest series, so a shorter
                // previewSeries[0] must not drop a row another series still
                // reports (TH-7757 review).
                const displayData = bucketPlan.indices
                  .map(
                    (i) => previewSeries.find((s) => s?.data?.[i])?.data?.[i],
                  )
                  .filter(Boolean);
                const displayIndicesSet = new Set(bucketPlan.indices);

                const toggleSeries = (si) => {
                  const current = visibleSeries || new Set(allIndices);
                  const next = new Set(current);
                  if (next.has(si)) next.delete(si);
                  else next.add(si);
                  setVisibleSeries(
                    next.size === previewSeries.length ? null : next,
                  );
                };

                // Filter table rows by search, sort by average descending
                const tableRows = allIndices
                  .filter(
                    (i) =>
                      !tableSearch.trim() ||
                      previewSeries[i].name
                        .toLowerCase()
                        .includes(tableSearch.toLowerCase()),
                  )
                  .sort((a, b) => {
                    const avgA = getSeriesScalar(
                      previewSeries[a].data,
                      previewSeries[a].aggregation,
                      previewSeries[a].aggregateValue,
                    );
                    const avgB = getSeriesScalar(
                      previewSeries[b].data,
                      previewSeries[b].aggregation,
                      previewSeries[b].aggregateValue,
                    );
                    const scoreA =
                      avgA == null ? Number.NEGATIVE_INFINITY : avgA;
                    const scoreB =
                      avgB == null ? Number.NEGATIVE_INFINITY : avgB;
                    return scoreB - scoreA;
                  });

                return (
                  <Box
                    sx={{
                      flex: 1,
                      display: "flex",
                      flexDirection: "column",
                      overflow: "hidden",
                    }}
                  >
                    {/* Search bar */}
                    <Box
                      sx={{
                        px: 2,
                        py: 1,
                        display: "flex",
                        alignItems: "center",
                        gap: 1.5,
                        borderBottom: `1px solid ${theme.palette.divider}`,
                      }}
                    >
                      <TextField
                        size="small"
                        placeholder="Search"
                        value={tableSearch}
                        onChange={(e) => setTableSearch(e.target.value)}
                        InputProps={{
                          startAdornment: (
                            <InputAdornment position="start">
                              <Iconify
                                icon="solar:magnifier-linear"
                                width={14}
                                sx={{ color: "text.disabled" }}
                              />
                            </InputAdornment>
                          ),
                        }}
                        sx={{
                          flex: 1,
                          maxWidth: 300,
                          "& .MuiOutlinedInput-root": { fontSize: "11px" },
                        }}
                      />
                    </Box>
                    {/* Table */}
                    <Box sx={{ flex: 1, overflow: "auto" }}>
                      <table
                        style={{
                          width: "100%",
                          borderCollapse: "collapse",
                          fontSize: "11px",
                          tableLayout: "auto",
                        }}
                      >
                        <thead>
                          <tr>
                            <th
                              style={{
                                textAlign: "left",
                                padding: "8px 12px",
                                color: theme.palette.text.secondary,
                                fontWeight: 500,
                                fontSize: "11px",
                                position: "sticky",
                                top: 0,
                                left: 0,
                                background: theme.palette.background.paper,
                                zIndex: 3,
                                minWidth: 220,
                                borderBottom: `1px solid ${theme.palette.divider}`,
                              }}
                            >
                              <span
                                style={{
                                  display: "inline-flex",
                                  alignItems: "center",
                                  gap: 6,
                                }}
                              >
                                <Checkbox
                                  size="small"
                                  checked={allChecked}
                                  indeterminate={someChecked}
                                  onChange={() => {
                                    if (allChecked) setVisibleSeries(new Set());
                                    else setVisibleSeries(null);
                                  }}
                                  sx={{ p: 0, mr: 0.25 }}
                                />
                                <span
                                  style={{
                                    fontWeight: 600,
                                    color: theme.palette.text.primary,
                                  }}
                                >
                                  Metric
                                </span>
                                <span
                                  style={{ color: theme.palette.text.disabled }}
                                >
                                  {previewSeries.length}
                                </span>
                              </span>
                            </th>
                            <th
                              style={{
                                textAlign: "right",
                                padding: "8px 12px",
                                color: theme.palette.text.secondary,
                                fontWeight: 500,
                                fontSize: "11px",
                                minWidth: 90,
                                borderLeft: `1px solid ${theme.palette.divider}`,
                                borderBottom: `1px solid ${theme.palette.divider}`,
                                position: "sticky",
                                top: 0,
                                background: theme.palette.background.paper,
                                zIndex: 2,
                              }}
                            >
                              {aggColumnLabel}
                              {describeTableBuckets(bucketPlan) && (
                                <Box
                                  component="span"
                                  sx={{
                                    display: "block",
                                    fontWeight: 400,
                                    fontSize: "10px",
                                    color: "text.disabled",
                                    whiteSpace: "nowrap",
                                  }}
                                >
                                  {describeTableBuckets(bucketPlan)}
                                </Box>
                              )}
                            </th>
                            {displayData.map((pt, ci) => (
                              <th
                                key={ci}
                                style={{
                                  textAlign: "right",
                                  padding: "8px 12px",
                                  color: theme.palette.text.secondary,
                                  fontWeight: 400,
                                  fontSize: "11px",
                                  whiteSpace: "nowrap",
                                  minWidth: 80,
                                  borderBottom: `1px solid ${theme.palette.divider}`,
                                  position: "sticky",
                                  top: 0,
                                  background: theme.palette.background.paper,
                                  zIndex: 2,
                                }}
                              >
                                {isDistributionChart
                                  ? pt.x
                                  : formatBucketTimestamp(
                                      pt.x,
                                      getBucketDateFormat(
                                        previewResult?.granularity ||
                                          granularity,
                                        {
                                          variant: "compact",
                                          series: previewSeries,
                                        },
                                      ),
                                      previewResult?.granularity || granularity,
                                      previewSeries,
                                    )}
                              </th>
                            ))}
                          </tr>
                        </thead>
                        <tbody>
                          {tableRows.map((si) => {
                            const s = previewSeries[si];
                            const checked =
                              visibleSeries === null || visibleSeries.has(si);
                            const avg = getSeriesScalar(
                              s.data,
                              s.aggregation,
                              s.aggregateValue,
                            );
                            const color = getSeriesColor(
                              s.name,
                              seriesColorMap,
                              palette,
                            );
                            return (
                              <tr
                                key={si}
                                style={{
                                  borderBottom: `1px solid ${theme.palette.divider}`,
                                }}
                              >
                                <td
                                  style={{
                                    padding: "8px 12px",
                                    position: "sticky",
                                    left: 0,
                                    background: theme.palette.background.paper,
                                    zIndex: 1,
                                    cursor: "pointer",
                                  }}
                                  onClick={() => toggleSeries(si)}
                                >
                                  <span
                                    style={{
                                      display: "inline-flex",
                                      alignItems: "center",
                                      gap: 6,
                                    }}
                                  >
                                    <Checkbox
                                      size="small"
                                      checked={checked}
                                      tabIndex={-1}
                                      sx={{
                                        p: 0,
                                        color: color,
                                        "&.Mui-checked": { color },
                                      }}
                                    />
                                    <span
                                      style={{
                                        color: theme.palette.text.primary,
                                        fontWeight: 500,
                                        fontSize: "11px",
                                      }}
                                    >
                                      {s.name}
                                    </span>
                                  </span>
                                </td>
                                <td
                                  style={{
                                    textAlign: "right",
                                    padding: "8px 12px",
                                    color: theme.palette.text.primary,
                                    fontWeight: 500,
                                    fontVariantNumeric: "tabular-nums",
                                    borderLeft: `1px solid ${theme.palette.divider}`,
                                  }}
                                >
                                  {avg == null
                                    ? "—"
                                    : formatValueWithConfig(
                                        avg,
                                        s.unit
                                          ? {
                                              ...leftAxisFormatConfig,
                                              ...getUnitRendering(s.unit),
                                            }
                                          : leftAxisFormatConfig,
                                        { fallbackDecimals: autoDecimals },
                                      )}
                                </td>
                                {s.data.map((pt, ci) => {
                                  if (!displayIndicesSet.has(ci)) return null;
                                  return (
                                    <td
                                      key={ci}
                                      style={{
                                        textAlign: "right",
                                        padding: "8px 12px",
                                        color: theme.palette.text.primary,
                                        fontVariantNumeric: "tabular-nums",
                                      }}
                                    >
                                      {pt.y != null
                                        ? pt.y >= 1000
                                          ? pt.y.toLocaleString(undefined, {
                                              maximumFractionDigits: 0,
                                            })
                                          : pt.y % 1 === 0
                                            ? pt.y
                                            : pt.y.toFixed(2)
                                        : "-"}
                                    </td>
                                  );
                                })}
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </Box>
                  </Box>
                );
              })()}
          </Box>
        </Box>

        {/* Right panel — config surface, hidden for read-only (viewer) users */}
        {!isReadOnly && (
          <Box
            sx={{
              width: 320,
              minWidth: 320,
              borderLeft: `1px solid ${theme.palette.divider}`,
              display: "flex",
              flexDirection: "column",
              overflow: "auto",
            }}
          >
            {/* Tabs */}
            <Box sx={{ px: 2 }}>
              <Tabs
                value={rightTab}
                onChange={(_, v) => setRightTab(v)}
                sx={{ boxShadow: "none" }}
              >
                <Tab label="Query" />
                <Tab label="Chart" />
              </Tabs>
            </Box>
            <Divider />

            {rightTab === 0 && (
              <Box
                sx={{ p: 2, display: "flex", flexDirection: "column", gap: 2 }}
              >
                {/* Filter section */}
                <Box>
                  <Tooltip
                    classes={{ tooltip: "ds-hovercard" }}
                    placement="left"
                    // An illustration only: it opens over the property picker,
                    // so let clicks through and close as soon as you move on.
                    disableInteractive
                    arrow
                    componentsProps={{
                      tooltip: {
                        sx: {
                          maxWidth: 180,
                        },
                      },
                      arrow: {
                        sx: {
                          "&::before": {},
                        },
                      },
                    }}
                    title={
                      <Box sx={{ textAlign: "center" }}>
                        <svg
                          width="120"
                          height="90"
                          viewBox="0 0 120 90"
                          fill="none"
                          xmlns="http://www.w3.org/2000/svg"
                        >
                          {/* Funnel shape */}
                          <rect
                            x="10"
                            y="10"
                            width="100"
                            height="16"
                            rx="3"
                            fill={
                              isDark
                                ? "rgba(145,107,255,0.25)"
                                : "rgba(105,65,198,0.1)"
                            }
                            stroke={palette[0]}
                            strokeWidth="1.5"
                          />
                          <rect
                            x="25"
                            y="34"
                            width="70"
                            height="16"
                            rx="3"
                            fill={
                              isDark
                                ? "rgba(145,107,255,0.4)"
                                : "rgba(105,65,198,0.18)"
                            }
                            stroke={palette[0]}
                            strokeWidth="1.5"
                          />
                          <rect
                            x="40"
                            y="58"
                            width="40"
                            height="16"
                            rx="3"
                            fill={
                              isDark
                                ? "rgba(145,107,255,0.6)"
                                : "rgba(105,65,198,0.28)"
                            }
                            stroke={palette[0]}
                            strokeWidth="1.5"
                          />
                          {/* Connecting lines */}
                          <line
                            x1="25"
                            y1="26"
                            x2="25"
                            y2="34"
                            stroke={palette[0]}
                            strokeWidth="1"
                            strokeDasharray="2 2"
                          />
                          <line
                            x1="95"
                            y1="26"
                            x2="95"
                            y2="34"
                            stroke={palette[0]}
                            strokeWidth="1"
                            strokeDasharray="2 2"
                          />
                          <line
                            x1="40"
                            y1="50"
                            x2="40"
                            y2="58"
                            stroke={palette[0]}
                            strokeWidth="1"
                            strokeDasharray="2 2"
                          />
                          <line
                            x1="80"
                            y1="50"
                            x2="80"
                            y2="58"
                            stroke={palette[0]}
                            strokeWidth="1"
                            strokeDasharray="2 2"
                          />
                          {/* Data dots */}
                          <circle
                            cx="30"
                            cy="18"
                            r="2"
                            fill={theme.palette.status.success.solid}
                          />
                          <circle
                            cx="50"
                            cy="18"
                            r="2"
                            fill={theme.palette.status.success.solid}
                          />
                          <circle
                            cx="70"
                            cy="18"
                            r="2"
                            fill={theme.palette.status.danger.solid}
                          />
                          <circle
                            cx="90"
                            cy="18"
                            r="2"
                            fill={theme.palette.status.success.solid}
                          />
                          <circle
                            cx="40"
                            cy="42"
                            r="2"
                            fill={theme.palette.status.success.solid}
                          />
                          <circle
                            cx="60"
                            cy="42"
                            r="2"
                            fill={theme.palette.status.success.solid}
                          />
                          <circle
                            cx="80"
                            cy="42"
                            r="2"
                            fill={theme.palette.status.danger.solid}
                          />
                          <circle
                            cx="52"
                            cy="66"
                            r="2"
                            fill={theme.palette.status.success.solid}
                          />
                          <circle
                            cx="68"
                            cy="66"
                            r="2"
                            fill={theme.palette.status.success.solid}
                          />
                        </svg>
                        <Typography
                          variant="caption"
                          sx={{
                            color: "text.secondary",
                            mt: 0.5,
                            display: "block",
                            lineHeight: 1.3,
                          }}
                        >
                          Filter to include or exclude specific data.
                        </Typography>
                      </Box>
                    }
                  >
                    <Stack
                      direction="row"
                      justifyContent="space-between"
                      alignItems="center"
                      onClick={(e) => openPicker(e, "filter")}
                      sx={{
                        cursor: "pointer",
                        borderRadius: 1,
                        px: 1,
                        py: 0.5,
                        mx: -1,
                        transition: "background-color 0.15s",
                        "&:hover": {
                          bgcolor: "action.hover",
                          "& .filter-section-title": {
                            color: "primary.main",
                          },
                        },
                      }}
                    >
                      <Typography
                        className="filter-section-title"
                        variant="body2"
                        fontWeight="fontWeightSemiBold"
                        sx={{ transition: "color 0.15s" }}
                      >
                        Filter
                      </Typography>
                      <Iconify
                        icon="solar:add-linear"
                        width={18}
                        sx={{ color: "text.secondary" }}
                      />
                    </Stack>
                  </Tooltip>
                  {filters.map((f, i) => (
                    <Box
                      key={i}
                      sx={{
                        mt: 1,
                        p: 1.5,
                        border: `1px solid ${theme.palette.divider}`,
                        borderRadius: 1,
                        "&:hover .filter-hover-action": {
                          opacity: 1,
                        },
                      }}
                    >
                      <Stack direction="row" alignItems="center" gap={1}>
                        <Iconify
                          icon={
                            METRIC_TYPE_ICONS[f.type] || "solar:filter-linear"
                          }
                          width={14}
                          sx={{ color: "text.secondary" }}
                        />
                        <Typography
                          variant="body2"
                          sx={{
                            flex: 1,
                            cursor: "pointer",
                            "&:hover": { color: "primary.main" },
                          }}
                          onClick={(e) => openPicker(e, "filter", i)}
                        >
                          {f.name || "Select attribute"}
                        </Typography>
                        <IconButton
                          className="filter-hover-action"
                          size="small"
                          onClick={() => handleRemoveFilter(i)}
                          sx={{
                            opacity: 0,
                            transition: "opacity 0.15s",
                          }}
                        >
                          <Iconify icon="solar:close-linear" width={13} />
                        </IconButton>
                      </Stack>
                      {f.name &&
                        (() => {
                          // A skill filter takes its operators and its value
                          // control from the scoped skill value picker.
                          const skillRow = isSkillType(f);
                          const RowValueControl = skillRow
                            ? DashboardSkillValuePicker
                            : FilterValueLabel;
                          const ops = skillRow
                            ? skillFilterEditorOperators(f, filters)
                            : getWidgetFilterOperators(f.dataType);
                          const currentOp = ops.find(
                            (o) => o.value === f.operator,
                          );
                          return (
                            <Stack
                              direction="row"
                              alignItems="center"
                              gap={1}
                              sx={{ mt: 1 }}
                            >
                              <FormControl size="small" sx={{ minWidth: 80 }}>
                                <Select
                                  disabled={Boolean(f.requiresReselection)}
                                  value={f.operator}
                                  onChange={(e) => {
                                    const updated = [...filters];
                                    const newOp = e.target.value;
                                    const newDef = ops.find(
                                      (o) => o.value === newOp,
                                    );
                                    // Ignore an operator the filter no
                                    // longer offers.
                                    if (newDef === undefined) return;
                                    let newVal = f.value;
                                    if (newDef?.noValue) newVal = "";
                                    else if (newDef?.multi && !currentOp?.multi)
                                      newVal = [];
                                    else if (newDef?.range && !currentOp?.range)
                                      newVal = ["", ""];
                                    else if (!newDef?.multi && currentOp?.multi)
                                      newVal = "";
                                    else if (!newDef?.range && currentOp?.range)
                                      newVal = "";
                                    updated[i] = {
                                      ...updated[i],
                                      operator: newOp,
                                      value: newVal,
                                    };
                                    setFilters(updated);
                                  }}
                                  variant="standard"
                                  sx={{ fontSize: "11px" }}
                                >
                                  {ops.map((op) => (
                                    <MenuItem key={op.value} value={op.value}>
                                      {op.label}
                                    </MenuItem>
                                  ))}
                                </Select>
                              </FormControl>
                              {currentOp?.noValue ? null : skillRow ||
                                currentOp?.multi ? (
                                <RowValueControl
                                  {...(skillRow
                                    ? skillValuePickerProps(i)
                                    : null)}
                                  filter={f}
                                  source={f.source || "traces"}
                                  disableTooltip={Boolean(
                                    filterValueAnchor || mfValueAnchor,
                                  )}
                                  variant="body2"
                                  innerRef={(el) => {
                                    filterValueRefs.current[i] = el;
                                  }}
                                  onClick={(e) => {
                                    setFilterValueAnchor(e.currentTarget);
                                    setFilterValueIndex(i);
                                    setFilterValueSearch("");
                                  }}
                                />
                              ) : currentOp?.range ? (
                                <Stack
                                  direction="row"
                                  alignItems="center"
                                  gap={0.5}
                                  sx={{ flex: 1 }}
                                >
                                  <TextField
                                    size="small"
                                    variant="standard"
                                    placeholder="Min"
                                    type="number"
                                    value={
                                      Array.isArray(f.value)
                                        ? f.value[0] ?? ""
                                        : ""
                                    }
                                    onChange={(e) => {
                                      const updated = [...filters];
                                      const cur = Array.isArray(f.value)
                                        ? [...f.value]
                                        : ["", ""];
                                      cur[0] = e.target.value;
                                      updated[i] = {
                                        ...updated[i],
                                        value: cur,
                                      };
                                      setFilters(updated);
                                    }}
                                    sx={{ flex: 1, fontSize: "11px" }}
                                  />
                                  <Typography
                                    variant="caption"
                                    color="text.secondary"
                                  >
                                    and
                                  </Typography>
                                  <TextField
                                    size="small"
                                    variant="standard"
                                    placeholder="Max"
                                    type="number"
                                    value={
                                      Array.isArray(f.value)
                                        ? f.value[1] ?? ""
                                        : ""
                                    }
                                    onChange={(e) => {
                                      const updated = [...filters];
                                      const cur = Array.isArray(f.value)
                                        ? [...f.value]
                                        : ["", ""];
                                      cur[1] = e.target.value;
                                      updated[i] = {
                                        ...updated[i],
                                        value: cur,
                                      };
                                      setFilters(updated);
                                    }}
                                    sx={{ flex: 1, fontSize: "11px" }}
                                  />
                                </Stack>
                              ) : f.dataType === "boolean" ? (
                                <FormControl size="small" sx={{ flex: 1 }}>
                                  <Select
                                    displayEmpty
                                    value={
                                      f.value === true
                                        ? "true"
                                        : f.value === false
                                          ? "false"
                                          : f.value ?? ""
                                    }
                                    onChange={(e) => {
                                      const updated = [...filters];
                                      updated[i] = {
                                        ...updated[i],
                                        value: e.target.value,
                                      };
                                      setFilters(updated);
                                    }}
                                    variant="standard"
                                    renderValue={(value) => value || "Value"}
                                    sx={{ fontSize: "11px" }}
                                  >
                                    <MenuItem disabled value="">
                                      Value
                                    </MenuItem>
                                    <MenuItem value="true">true</MenuItem>
                                    <MenuItem value="false">false</MenuItem>
                                  </Select>
                                </FormControl>
                              ) : (
                                <TextField
                                  size="small"
                                  variant="standard"
                                  placeholder="Value"
                                  type={
                                    f.dataType === "number" ? "number" : "text"
                                  }
                                  value={f.value ?? ""}
                                  onChange={(e) => {
                                    const updated = [...filters];
                                    updated[i] = {
                                      ...updated[i],
                                      value: e.target.value,
                                    };
                                    setFilters(updated);
                                  }}
                                  sx={{ flex: 1, fontSize: "11px" }}
                                />
                              )}
                            </Stack>
                          );
                        })()}
                    </Box>
                  ))}
                </Box>

                <Divider />

                {/* Metric section */}
                <Box>
                  <Tooltip
                    classes={{ tooltip: "ds-hovercard" }}
                    placement="left"
                    // An illustration only: it opens over the property picker,
                    // so let clicks through and close as soon as you move on.
                    disableInteractive
                    arrow
                    componentsProps={{
                      tooltip: {
                        sx: {
                          maxWidth: 180,
                        },
                      },
                      arrow: {
                        sx: {
                          "&::before": {},
                        },
                      },
                    }}
                    title={
                      <Box sx={{ textAlign: "center" }}>
                        <svg
                          width="120"
                          height="90"
                          viewBox="0 0 120 90"
                          fill="none"
                          xmlns="http://www.w3.org/2000/svg"
                        >
                          {/* Line chart */}
                          <line
                            x1="15"
                            y1="75"
                            x2="15"
                            y2="10"
                            stroke={theme.palette.border.default}
                            strokeWidth="1"
                          />
                          <line
                            x1="15"
                            y1="75"
                            x2="110"
                            y2="75"
                            stroke={theme.palette.border.default}
                            strokeWidth="1"
                          />
                          {/* Grid lines */}
                          <line
                            x1="15"
                            y1="55"
                            x2="110"
                            y2="55"
                            stroke={theme.palette.divider}
                            strokeWidth="1"
                            strokeDasharray="3 3"
                          />
                          <line
                            x1="15"
                            y1="35"
                            x2="110"
                            y2="35"
                            stroke={theme.palette.divider}
                            strokeWidth="1"
                            strokeDasharray="3 3"
                          />
                          {/* Line 1 - purple */}
                          <polyline
                            points="20,60 35,45 50,50 65,28 80,32 95,18 105,22"
                            fill="none"
                            stroke={palette[0]}
                            strokeWidth="2"
                            strokeLinecap="round"
                            strokeLinejoin="round"
                          />
                          {/* Line 2 - teal */}
                          <polyline
                            points="20,68 35,62 50,58 65,48 80,52 95,42 105,45"
                            fill="none"
                            stroke={palette[2]}
                            strokeWidth="2"
                            strokeLinecap="round"
                            strokeLinejoin="round"
                          />
                          {/* Data points - purple */}
                          <circle cx="20" cy="60" r="2.5" fill={palette[0]} />
                          <circle cx="50" cy="50" r="2.5" fill={palette[0]} />
                          <circle cx="65" cy="28" r="2.5" fill={palette[0]} />
                          <circle cx="95" cy="18" r="2.5" fill={palette[0]} />
                          {/* Data points - teal */}
                          <circle cx="20" cy="68" r="2.5" fill={palette[2]} />
                          <circle cx="50" cy="58" r="2.5" fill={palette[2]} />
                          <circle cx="65" cy="48" r="2.5" fill={palette[2]} />
                          <circle cx="95" cy="42" r="2.5" fill={palette[2]} />
                        </svg>
                        <Typography
                          variant="caption"
                          sx={{
                            color: "text.secondary",
                            mt: 0.5,
                            display: "block",
                            lineHeight: 1.3,
                          }}
                        >
                          Choose what to measure and track.
                        </Typography>
                      </Box>
                    }
                  >
                    <Stack
                      direction="row"
                      justifyContent="space-between"
                      alignItems="center"
                      onClick={(e) => {
                        if (metrics.length < 5) openPicker(e, "metric");
                      }}
                      sx={{
                        cursor: metrics.length >= 5 ? "default" : "pointer",
                        borderRadius: 1,
                        px: 1,
                        py: 0.5,
                        mx: -1,
                        transition: "background-color 0.15s",
                        "&:hover":
                          metrics.length < 5
                            ? {
                                bgcolor: "action.hover",
                                "& .metric-section-title": {
                                  color: "primary.main",
                                },
                              }
                            : {},
                      }}
                    >
                      <Typography
                        className="metric-section-title"
                        variant="body2"
                        fontWeight="fontWeightSemiBold"
                        sx={{ transition: "color 0.15s" }}
                      >
                        Metric
                        <Typography component="span" color="error.main">
                          *
                        </Typography>
                      </Typography>
                      <Iconify
                        icon="solar:add-linear"
                        width={18}
                        sx={{
                          color:
                            metrics.length >= 5
                              ? "text.disabled"
                              : "text.secondary",
                        }}
                      />
                    </Stack>
                  </Tooltip>

                  {/* Added metrics */}
                  {metrics.map((m, i) => (
                    <Box
                      key={i}
                      sx={{
                        mt: 1,
                        p: 1.5,
                        border: `1px solid ${theme.palette.divider}`,
                        borderRadius: 1,
                        "&:hover .metric-hover-action": {
                          opacity: 1,
                        },
                      }}
                    >
                      <Stack direction="row" alignItems="center" gap={1}>
                        <Chip
                          label={LETTER_LABELS[i]}
                          size="small"
                          variant="outlined"
                          sx={{
                            minWidth: 24,
                            "& .MuiChip-label": {
                              paddingLeft: "0px !important",
                              paddingRight: "0px !important",
                              overflow: "visible !important",
                              textOverflow: "clip !important",
                            },
                          }}
                        />
                        <Iconify
                          icon={
                            METRIC_TYPE_ICONS[m.type] || "solar:settings-linear"
                          }
                          width={14}
                          sx={{ color: "text.secondary" }}
                        />
                        <Typography
                          variant="body2"
                          noWrap
                          title={m.name}
                          sx={{
                            flex: 1,
                            cursor: "pointer",
                            overflow: "hidden",
                            textOverflow: "ellipsis",
                            maxWidth: 160,
                            "&:hover": { color: "primary.main" },
                          }}
                          onClick={(e) => openPicker(e, "metric", i)}
                        >
                          {m.name}
                        </Typography>
                        {m._linkedAgents && (
                          <Tooltip
                            title={`Linked to observability: ${m._linkedAgents}`}
                          >
                            <Chip
                              label="Linked"
                              size="small"
                              color="info"
                              variant="outlined"
                            />
                          </Tooltip>
                        )}
                        <Tooltip title="Add filter to this metric">
                          <IconButton
                            className="metric-hover-action"
                            size="small"
                            onClick={(e) =>
                              openPicker(e, "metric_filter", null, i)
                            }
                            sx={{
                              opacity: m.filters?.length > 0 ? 1 : 0,
                              transition: "opacity 0.15s",
                              color:
                                m.filters?.length > 0
                                  ? "primary.main"
                                  : "text.secondary",
                            }}
                          >
                            <Iconify icon="solar:filter-linear" width={14} />
                          </IconButton>
                        </Tooltip>
                        <IconButton
                          className="metric-hover-action"
                          size="small"
                          onClick={() => handleRemoveMetric(i)}
                          sx={{
                            opacity: 0,
                            transition: "opacity 0.15s",
                          }}
                        >
                          <Iconify icon="solar:close-linear" width={13} />
                        </IconButton>
                      </Stack>
                      <AggregationPicker
                        value={isDistributionChart ? "count" : m.aggregation}
                        onChange={(val) =>
                          handleUpdateMetricAggregation(i, val)
                        }
                        disabled={isDistributionChart}
                        allowedAggregations={m.allowedAggregations}
                        extraOptions={
                          m.source === "datasets" ||
                          m.source === "simulation" ||
                          m.source === "all"
                            ? DATASET_EXTRA_AGGREGATIONS
                            : undefined
                        }
                      />

                      {/* Per-metric inline filters */}
                      {(m.filters || []).map((mf, fi) => {
                        // A skill filter takes its operators and its value
                        // control from the scoped skill value picker.
                        const mfSkill = isSkillType(mf);
                        const MfValueControl = mfSkill
                          ? DashboardSkillValuePicker
                          : FilterValueLabel;
                        const mfOps = mfSkill
                          ? skillFilterEditorOperators(mf, m.filters)
                          : getWidgetFilterOperators(mf.dataType);
                        const curMfOp = mfOps.find(
                          (o) => o.value === mf.operator,
                        );
                        return (
                          <Box
                            key={fi}
                            sx={{
                              mt: 1,
                              pl: 1,
                              borderLeft: `2px solid ${theme.palette.primary.main}`,
                            }}
                          >
                            <Stack
                              direction="row"
                              alignItems="center"
                              gap={0.5}
                            >
                              <Iconify
                                icon={
                                  METRIC_TYPE_ICONS[mf.type] ||
                                  "solar:filter-linear"
                                }
                                width={13}
                                sx={{ color: "primary.main" }}
                              />
                              <Typography
                                variant="caption"
                                sx={{
                                  flex: 1,
                                  fontWeight: 500,
                                  cursor: "pointer",
                                  "&:hover": { color: "primary.main" },
                                }}
                                onClick={(e) =>
                                  openPicker(e, "metric_filter", fi, i)
                                }
                              >
                                {mf.name}
                              </Typography>
                              <IconButton
                                size="small"
                                onClick={() => handleRemoveMetricFilter(i, fi)}
                              >
                                <Iconify icon="solar:close-linear" width={11} />
                              </IconButton>
                            </Stack>
                            <Stack
                              direction="row"
                              alignItems="center"
                              gap={0.5}
                              sx={{ mt: 0.5 }}
                            >
                              <FormControl size="small" sx={{ minWidth: 70 }}>
                                <Select
                                  disabled={Boolean(mf.requiresReselection)}
                                  value={mf.operator}
                                  onChange={(e) => {
                                    const newOp = e.target.value;
                                    const newDef = mfOps.find(
                                      (o) => o.value === newOp,
                                    );
                                    // Ignore an operator the filter no
                                    // longer offers.
                                    if (newDef === undefined) return;
                                    let newVal = mf.value;
                                    if (newDef?.noValue) newVal = "";
                                    else if (newDef?.multi && !curMfOp?.multi)
                                      newVal = [];
                                    else if (newDef?.range && !curMfOp?.range)
                                      newVal = ["", ""];
                                    else if (!newDef?.multi && curMfOp?.multi)
                                      newVal = "";
                                    else if (!newDef?.range && curMfOp?.range)
                                      newVal = "";
                                    handleUpdateMetricFilter(i, fi, {
                                      operator: newOp,
                                      value: newVal,
                                    });
                                  }}
                                  variant="standard"
                                  sx={{ fontSize: "11px" }}
                                >
                                  {mfOps.map((op) => (
                                    <MenuItem key={op.value} value={op.value}>
                                      {op.label}
                                    </MenuItem>
                                  ))}
                                </Select>
                              </FormControl>
                              {curMfOp?.noValue ? null : mfSkill ||
                                curMfOp?.multi ? (
                                <MfValueControl
                                  {...(mfSkill
                                    ? skillValuePickerProps(fi, i)
                                    : null)}
                                  filter={mf}
                                  source={mf.source || "traces"}
                                  disableTooltip={Boolean(
                                    filterValueAnchor || mfValueAnchor,
                                  )}
                                  variant="caption"
                                  innerRef={(el) => {
                                    mfValueRefs.current[`${i}_${fi}`] = el;
                                  }}
                                  onClick={(e) => {
                                    setMfValueAnchor(e.currentTarget);
                                    setMfValueTarget({
                                      metricIdx: i,
                                      filterIdx: fi,
                                    });
                                  }}
                                />
                              ) : curMfOp?.range ? (
                                <Stack
                                  direction="row"
                                  alignItems="center"
                                  gap={0.5}
                                  sx={{ flex: 1 }}
                                >
                                  <TextField
                                    size="small"
                                    variant="standard"
                                    placeholder="Min"
                                    type="number"
                                    value={
                                      Array.isArray(mf.value)
                                        ? mf.value[0] ?? ""
                                        : ""
                                    }
                                    onChange={(e) => {
                                      const cur = Array.isArray(mf.value)
                                        ? [...mf.value]
                                        : ["", ""];
                                      cur[0] = e.target.value;
                                      handleUpdateMetricFilter(i, fi, {
                                        value: cur,
                                      });
                                    }}
                                    sx={{ flex: 1, fontSize: "11px" }}
                                  />
                                  <Typography
                                    variant="caption"
                                    color="text.secondary"
                                  >
                                    –
                                  </Typography>
                                  <TextField
                                    size="small"
                                    variant="standard"
                                    placeholder="Max"
                                    type="number"
                                    value={
                                      Array.isArray(mf.value)
                                        ? mf.value[1] ?? ""
                                        : ""
                                    }
                                    onChange={(e) => {
                                      const cur = Array.isArray(mf.value)
                                        ? [...mf.value]
                                        : ["", ""];
                                      cur[1] = e.target.value;
                                      handleUpdateMetricFilter(i, fi, {
                                        value: cur,
                                      });
                                    }}
                                    sx={{ flex: 1, fontSize: "11px" }}
                                  />
                                </Stack>
                              ) : mf.dataType === "boolean" ? (
                                <FormControl size="small" sx={{ flex: 1 }}>
                                  <Select
                                    displayEmpty
                                    value={
                                      mf.value === true
                                        ? "true"
                                        : mf.value === false
                                          ? "false"
                                          : mf.value ?? ""
                                    }
                                    onChange={(e) =>
                                      handleUpdateMetricFilter(i, fi, {
                                        value: e.target.value,
                                      })
                                    }
                                    variant="standard"
                                    renderValue={(value) => value || "Value"}
                                    sx={{ fontSize: "11px" }}
                                  >
                                    <MenuItem disabled value="">
                                      Value
                                    </MenuItem>
                                    <MenuItem value="true">true</MenuItem>
                                    <MenuItem value="false">false</MenuItem>
                                  </Select>
                                </FormControl>
                              ) : (
                                <TextField
                                  size="small"
                                  variant="standard"
                                  placeholder="Value"
                                  type={
                                    mf.dataType === "number" ? "number" : "text"
                                  }
                                  value={mf.value ?? ""}
                                  onChange={(e) =>
                                    handleUpdateMetricFilter(i, fi, {
                                      value: e.target.value,
                                    })
                                  }
                                  sx={{ flex: 1, fontSize: "11px" }}
                                />
                              )}
                            </Stack>
                            {fi < (m.filters || []).length - 1 && (
                              <Typography
                                variant="caption"
                                color="text.secondary"
                                sx={{
                                  display: "inline-block",
                                  mt: 0.5,
                                  px: 1,
                                  py: 0.25,
                                  borderRadius: "4px",
                                  bgcolor: "action.hover",
                                  fontSize: "11px",
                                }}
                              >
                                And
                              </Typography>
                            )}
                          </Box>
                        );
                      })}
                    </Box>
                  ))}

                  {/* Empty metric slot */}
                  {metrics.length === 0 && (
                    <Box
                      sx={{
                        mt: 1,
                        p: 1.5,
                        border: `1px solid ${theme.palette.divider}`,
                        borderRadius: 1,
                        cursor: "pointer",
                        "&:hover": { borderColor: "primary.main" },
                      }}
                      onClick={(e) => openPicker(e, "metric")}
                    >
                      <Stack direction="row" alignItems="center" gap={0.75}>
                        <Iconify
                          icon="solar:add-circle-linear"
                          width={18}
                          sx={{ color: "primary.main" }}
                        />
                        <Typography variant="body2" color="primary.main">
                          Select Metric
                        </Typography>
                      </Stack>
                    </Box>
                  )}
                </Box>

                <Divider />

                {/* Breakdown section */}
                <Box>
                  <Tooltip
                    classes={{ tooltip: "ds-hovercard" }}
                    placement="left"
                    // An illustration only: it opens over the property picker,
                    // so let clicks through and close as soon as you move on.
                    disableInteractive
                    arrow
                    componentsProps={{
                      tooltip: {
                        sx: {
                          maxWidth: 180,
                        },
                      },
                      arrow: {
                        sx: {
                          "&::before": {},
                        },
                      },
                    }}
                    title={
                      <Box sx={{ textAlign: "center" }}>
                        {(() => {
                          const teal = palette[2];
                          const tealFill1 = alpha(teal, isDark ? 0.2 : 0.12);
                          const tealFill2 = alpha(teal, isDark ? 0.3 : 0.2);
                          const tealFill3 = alpha(teal, isDark ? 0.15 : 0.08);
                          const tealFill4 = alpha(teal, isDark ? 0.25 : 0.15);
                          const purple = palette[0];
                          const purpleFill1 = alpha(
                            purple,
                            isDark ? 0.2 : 0.12,
                          );
                          const purpleFill2 = alpha(purple, isDark ? 0.3 : 0.2);
                          const purpleFill3 = alpha(
                            purple,
                            isDark ? 0.15 : 0.08,
                          );
                          const purpleFill4 = alpha(
                            purple,
                            isDark ? 0.25 : 0.15,
                          );
                          const coral = palette[4];
                          const coralFill1 = alpha(coral, isDark ? 0.2 : 0.12);
                          const coralFill2 = alpha(coral, isDark ? 0.3 : 0.2);
                          const coralFill3 = alpha(coral, isDark ? 0.15 : 0.08);
                          const coralFill4 = alpha(coral, isDark ? 0.25 : 0.15);
                          return (
                            <svg
                              width="120"
                              height="90"
                              viewBox="0 0 120 90"
                              fill="none"
                              xmlns="http://www.w3.org/2000/svg"
                            >
                              {/* Cube group 1 - teal */}
                              <g transform="translate(8, 40)">
                                <path
                                  d="M15 0 L30 8 L30 24 L15 32 L0 24 L0 8 Z"
                                  fill={tealFill1}
                                  stroke={teal}
                                  strokeWidth="1.2"
                                />
                                <path
                                  d="M15 0 L30 8 L15 16 L0 8 Z"
                                  fill={tealFill2}
                                  stroke={teal}
                                  strokeWidth="1.2"
                                />
                                <line
                                  x1="15"
                                  y1="16"
                                  x2="15"
                                  y2="32"
                                  stroke={teal}
                                  strokeWidth="1.2"
                                />
                              </g>
                              <g transform="translate(8, 22)">
                                <path
                                  d="M15 0 L30 8 L30 24 L15 32 L0 24 L0 8 Z"
                                  fill={tealFill3}
                                  stroke={teal}
                                  strokeWidth="1.2"
                                />
                                <path
                                  d="M15 0 L30 8 L15 16 L0 8 Z"
                                  fill={tealFill4}
                                  stroke={teal}
                                  strokeWidth="1.2"
                                />
                                <line
                                  x1="15"
                                  y1="16"
                                  x2="15"
                                  y2="32"
                                  stroke={teal}
                                  strokeWidth="1.2"
                                />
                              </g>
                              {/* Cube group 2 - purple */}
                              <g transform="translate(44, 30)">
                                <path
                                  d="M15 0 L30 8 L30 24 L15 32 L0 24 L0 8 Z"
                                  fill={purpleFill1}
                                  stroke={purple}
                                  strokeWidth="1.2"
                                />
                                <path
                                  d="M15 0 L30 8 L15 16 L0 8 Z"
                                  fill={purpleFill2}
                                  stroke={purple}
                                  strokeWidth="1.2"
                                />
                                <line
                                  x1="15"
                                  y1="16"
                                  x2="15"
                                  y2="32"
                                  stroke={purple}
                                  strokeWidth="1.2"
                                />
                              </g>
                              <g transform="translate(44, 12)">
                                <path
                                  d="M15 0 L30 8 L30 24 L15 32 L0 24 L0 8 Z"
                                  fill={purpleFill3}
                                  stroke={purple}
                                  strokeWidth="1.2"
                                />
                                <path
                                  d="M15 0 L30 8 L15 16 L0 8 Z"
                                  fill={purpleFill4}
                                  stroke={purple}
                                  strokeWidth="1.2"
                                />
                                <line
                                  x1="15"
                                  y1="16"
                                  x2="15"
                                  y2="32"
                                  stroke={purple}
                                  strokeWidth="1.2"
                                />
                              </g>
                              {/* Cube group 3 - coral */}
                              <g transform="translate(80, 38)">
                                <path
                                  d="M15 0 L30 8 L30 24 L15 32 L0 24 L0 8 Z"
                                  fill={coralFill1}
                                  stroke={coral}
                                  strokeWidth="1.2"
                                />
                                <path
                                  d="M15 0 L30 8 L15 16 L0 8 Z"
                                  fill={coralFill2}
                                  stroke={coral}
                                  strokeWidth="1.2"
                                />
                                <line
                                  x1="15"
                                  y1="16"
                                  x2="15"
                                  y2="32"
                                  stroke={coral}
                                  strokeWidth="1.2"
                                />
                              </g>
                              <g transform="translate(80, 20)">
                                <path
                                  d="M15 0 L30 8 L30 24 L15 32 L0 24 L0 8 Z"
                                  fill={coralFill3}
                                  stroke={coral}
                                  strokeWidth="1.2"
                                />
                                <path
                                  d="M15 0 L30 8 L15 16 L0 8 Z"
                                  fill={coralFill4}
                                  stroke={coral}
                                  strokeWidth="1.2"
                                />
                                <line
                                  x1="15"
                                  y1="16"
                                  x2="15"
                                  y2="32"
                                  stroke={coral}
                                  strokeWidth="1.2"
                                />
                              </g>
                            </svg>
                          );
                        })()}
                        <Typography
                          variant="caption"
                          sx={{
                            color: "text.secondary",
                            mt: 0.5,
                            display: "block",
                            lineHeight: 1.3,
                          }}
                        >
                          Segment your data into different categories.
                        </Typography>
                      </Box>
                    }
                  >
                    <Stack
                      direction="row"
                      justifyContent="space-between"
                      alignItems="center"
                      onClick={(e) => openPicker(e, "breakdown")}
                      sx={{
                        cursor: "pointer",
                        borderRadius: 1,
                        px: 1,
                        py: 0.5,
                        mx: -1,
                        transition: "background-color 0.15s",
                        "&:hover": {
                          bgcolor: "action.hover",
                          "& .breakdown-section-title": {
                            color: "primary.main",
                          },
                        },
                      }}
                    >
                      <Typography
                        className="breakdown-section-title"
                        variant="body2"
                        fontWeight="fontWeightSemiBold"
                        sx={{ transition: "color 0.15s" }}
                      >
                        Breakdown
                      </Typography>
                      <Iconify
                        icon="solar:add-linear"
                        width={18}
                        sx={{ color: "text.secondary" }}
                      />
                    </Stack>
                  </Tooltip>
                  {breakdowns.map((b, i) => (
                    <Box
                      key={i}
                      sx={{
                        mt: 1,
                        p: 1.5,
                        border: `1px solid ${theme.palette.divider}`,
                        borderRadius: 1,
                        "&:hover .breakdown-hover-action": {
                          opacity: 1,
                        },
                      }}
                    >
                      <Stack direction="row" alignItems="center" gap={1}>
                        <Iconify
                          icon={
                            METRIC_TYPE_ICONS[b.type] || "solar:chart-2-linear"
                          }
                          width={14}
                          sx={{ color: "text.secondary" }}
                        />
                        <Typography
                          variant="body2"
                          sx={{
                            flex: 1,
                            cursor: "pointer",
                            "&:hover": { color: "primary.main" },
                          }}
                          onClick={(e) => openPicker(e, "breakdown", i)}
                        >
                          {b.name || "Select attribute"}
                        </Typography>
                        <IconButton
                          className="breakdown-hover-action"
                          size="small"
                          onClick={() => handleRemoveBreakdown(i)}
                          sx={{
                            opacity: 0,
                            transition: "opacity 0.15s",
                          }}
                        >
                          <Iconify icon="solar:close-linear" width={13} />
                        </IconButton>
                      </Stack>
                      {skillTracesEnabled &&
                        isSkillLoadAttributeBreakdown(b) && (
                          <Typography
                            variant="caption"
                            color="warning.dark"
                            role="note"
                            sx={{ display: "block", mt: 0.75 }}
                          >
                            {OBSERVE_SKILL_COPY.widget.versionAttributeWarning}
                          </Typography>
                        )}
                    </Box>
                  ))}
                  <Box sx={{ mt: 1 }}>
                    <WidgetGroupByControl
                      breakdowns={breakdowns}
                      limit={groupByLimit}
                      supported={supportsTopValues}
                      selectAriaLabel="Add breakdown"
                      onSelect={(event) => openPicker(event, "breakdown")}
                      onChange={setGroupByLimit}
                    />
                  </Box>
                  {hasBreakdown &&
                    !queryMutation.isPending &&
                    hasCombinedTotalSeriesData &&
                    !pieHasBreakdown && (
                      <Alert
                        severity="info"
                        variant="outlined"
                        role="note"
                        aria-live="polite"
                        sx={{
                          mt: 1,
                          py: 0.5,
                          px: 1.25,
                          "& .MuiAlert-message": { py: 0.25 },
                        }}
                      >
                        <Typography
                          variant="caption"
                          color="text.secondary"
                          sx={{ display: "block", lineHeight: 1.4 }}
                        >
                          No distinct breakdown values found for the current
                          query; the chart shows a single combined series.
                        </Typography>
                      </Alert>
                    )}
                </Box>
              </Box>
            )}

            {rightTab === 1 && (
              <Box sx={{ p: 2, overflow: "auto" }}>
                {isPie || isTable || isMetricCard || isDistributionChart ? (
                  <Typography
                    variant="body2"
                    color="text.secondary"
                    sx={{ fontStyle: "italic", textAlign: "center", mt: 4 }}
                  >
                    {isPie
                      ? "Pie charts do not have axis settings"
                      : isTable
                        ? "Table view does not have axis settings"
                        : isDistributionChart
                          ? "Distribution charts do not have axis settings"
                          : "Metric cards do not have axis settings"}
                  </Typography>
                ) : (
                  <>
                    {/* AXIS collapsible section */}
                    <Typography
                      variant="overline"
                      fontWeight={600}
                      sx={{ mb: 2, display: "block", letterSpacing: 1.5 }}
                    >
                      AXIS
                    </Typography>

                    {/* Axis Assignment */}
                    <Box>
                      <Typography
                        variant="subtitle2"
                        fontWeight={600}
                        sx={{ mb: 1.5 }}
                      >
                        Axis Assignment
                      </Typography>
                      {previewSeries.map((s, si) => {
                        const seriesColor = getSeriesColor(
                          s.name,
                          seriesColorMap,
                          palette,
                        );
                        return (
                          <Stack
                            key={si}
                            direction="row"
                            alignItems="center"
                            justifyContent="space-between"
                            sx={{ mb: 1 }}
                          >
                            <Stack
                              direction="row"
                              alignItems="center"
                              gap={1}
                              sx={{ flex: 1, minWidth: 0 }}
                            >
                              <Box
                                sx={{
                                  width: 22,
                                  height: 22,
                                  borderRadius: "4px",
                                  display: "flex",
                                  alignItems: "center",
                                  justifyContent: "center",
                                  bgcolor: seriesColor + "22",
                                  color: seriesColor,
                                  fontSize: "11px",
                                  fontWeight: 600,
                                }}
                              >
                                {LETTER_LABELS[si] || si}
                              </Box>
                              <Iconify
                                icon="solar:graph-up-linear"
                                width={14}
                                sx={{
                                  color: seriesColor,
                                  flexShrink: 0,
                                }}
                              />
                              <Typography
                                variant="body2"
                                noWrap
                                sx={{ fontWeight: 500 }}
                              >
                                {s.name?.split(" (")[0] || s.name}
                              </Typography>
                            </Stack>
                            <ToggleButtons
                              options={[
                                { label: "L", value: "left" },
                                { label: "R", value: "right" },
                              ]}
                              value={getSavedSeriesAxisSide(
                                axisConfig.seriesAxis,
                                s,
                                si,
                              )}
                              onChange={(v) =>
                                setSeriesAxis(s, v, previewSeries)
                              }
                              theme={theme}
                            />
                          </Stack>
                        );
                      })}
                      {previewSeries.length === 0 && (
                        <Typography
                          variant="body2"
                          color="text.secondary"
                          sx={{ fontStyle: "italic" }}
                        >
                          Add metrics to see axis assignments
                        </Typography>
                      )}
                    </Box>

                    <Divider sx={{ my: 2 }} />

                    {/* Left Y-Axis */}
                    <AxisSection
                      title="Left Y-Axis"
                      config={axisConfig.leftY}
                      onChange={(key, val) => updateAxis("leftY", key, val)}
                      theme={theme}
                      showReset
                      onReset={() =>
                        setAxisConfig((prev) => ({
                          ...prev,
                          leftY: {
                            visible: true,
                            label: "",
                            unit: "",
                            prefixSuffix: "prefix",
                            abbreviation: true,
                            decimals: DEFAULT_DECIMALS,
                            min: "",
                            max: "",
                            outOfBounds: "visible",
                            scale: "linear",
                          },
                        }))
                      }
                    />

                    <Divider sx={{ my: 2 }} />

                    {/* Right Y-Axis */}
                    <AxisSection
                      title="Right Y-Axis"
                      config={axisConfig.rightY}
                      onChange={(key, val) => updateAxis("rightY", key, val)}
                      theme={theme}
                      showReset
                      onReset={() =>
                        setAxisConfig((prev) => ({
                          ...prev,
                          rightY: {
                            visible: false,
                            label: "",
                            unit: "",
                            prefixSuffix: "prefix",
                            abbreviation: true,
                            decimals: DEFAULT_DECIMALS,
                            min: "",
                            max: "",
                            outOfBounds: "hidden",
                            scale: "linear",
                          },
                        }))
                      }
                    />

                    <Divider sx={{ my: 2 }} />

                    {/* X-Axis */}
                    <Box sx={{ mb: 3 }}>
                      <Typography
                        variant="subtitle2"
                        fontWeight={600}
                        sx={{ mb: 1.5 }}
                      >
                        X-Axis
                      </Typography>
                      <Stack
                        direction="row"
                        justifyContent="space-between"
                        alignItems="center"
                        sx={{ mb: 1.5 }}
                      >
                        <Typography variant="body2" color="text.secondary">
                          Axis
                        </Typography>
                        <ToggleButtons
                          options={[
                            { label: "Visible", value: true },
                            { label: "Hidden", value: false },
                          ]}
                          value={axisConfig.xAxis.visible}
                          onChange={(v) => updateAxis("xAxis", "visible", v)}
                          theme={theme}
                        />
                      </Stack>
                      <Stack
                        direction="row"
                        justifyContent="space-between"
                        alignItems="center"
                      >
                        <Typography variant="body2" color="text.secondary">
                          Label
                        </Typography>
                        <TextField
                          size="small"
                          value={axisConfig.xAxis.label}
                          onChange={(e) =>
                            updateAxis("xAxis", "label", e.target.value)
                          }
                          placeholder="e.g. Time (s)"
                          inputProps={{ maxLength: AXIS_LABEL_MAX_LENGTH }}
                          sx={{
                            width: 180,
                            "& .MuiOutlinedInput-root": { fontSize: "11px" },
                          }}
                        />
                      </Stack>
                    </Box>
                  </>
                )}
              </Box>
            )}
          </Box>
        )}
      </Box>

      {/* Shared Picker Popper — used for metric, filter, and breakdown */}
      <Popper
        open={pickerOpen}
        anchorEl={pickerAnchor}
        placement="bottom-start"
        sx={{ zIndex: 1300 }}
      >
        <ClickAwayListener onClickAway={() => setPickerOpen(false)}>
          <Paper
            elevation={8}
            sx={{
              width: 600,
              maxHeight: 440,
              display: "flex",
              flexDirection: "column",
            }}
          >
            {/* Search + count */}
            <Box sx={{ p: 1.5 }}>
              <TextField
                size="small"
                fullWidth
                placeholder={`Search ${pickerMode === "metric" ? "metrics" : pickerMode === "metric_filter" ? "filter attributes" : pickerMode === "filter" ? "filter attributes" : "breakdown attributes"}...`}
                value={pickerSearch}
                onChange={(e) => setPickerSearch(e.target.value)}
                autoFocus
                InputProps={{
                  startAdornment: (
                    <InputAdornment position="start">
                      <Iconify
                        icon="solar:magnifier-linear"
                        width={14}
                        sx={{ color: "text.disabled" }}
                      />
                    </InputAdornment>
                  ),
                  endAdornment: isPickerInventoryLoading ? (
                    <InputAdornment position="end">
                      <CircularProgress
                        size={14}
                        aria-label="Searching dashboard properties"
                      />
                    </InputAdornment>
                  ) : !cursorAttributePickerActive &&
                    Number.isSafeInteger(paginatedTotal) ? (
                    <InputAdornment position="end">
                      <Typography
                        variant="caption"
                        sx={{ color: "text.disabled", fontSize: 11 }}
                      >
                        {paginatedTotal} results
                      </Typography>
                    </InputAdornment>
                  ) : null,
                }}
              />
            </Box>
            <Divider />
            {/* Two column layout */}
            <Box sx={{ display: "flex", flex: 1, overflow: "hidden" }}>
              {/* Left: categories */}
              <Box
                sx={{
                  width: 160,
                  borderRight: `1px solid ${theme.palette.divider}`,
                  overflow: "auto",
                  py: 0.5,
                }}
              >
                {METRIC_CATEGORIES.map((cat) => {
                  const categoryCount = getWidgetCatalogSidebarCategoryCount({
                    pickerCategory: cat.key,
                    categoryCounts: pickerSidebarCategoryCounts,
                    categoryCountsExact: pickerSidebarCategoryCountsExact,
                  });
                  const categoryCountPresentation =
                    getWidgetCatalogCategoryCountPresentation(categoryCount);
                  return (
                    <ButtonBase
                      component="div"
                      key={cat.key}
                      onClick={() => setPickerCategory(cat.key)}
                      sx={{
                        justifyContent: "flex-start",
                        textAlign: "left",
                        display: "flex",
                        alignItems: "center",
                        gap: 1,
                        px: 1.5,
                        py: 0.75,
                        cursor: "pointer",
                        borderRadius: 1,
                        mx: 0.5,
                        bgcolor:
                          pickerCategory === cat.key
                            ? "action.selected"
                            : "transparent",
                        "&:hover": {
                          bgcolor:
                            pickerCategory === cat.key
                              ? "action.selected"
                              : "action.hover",
                        },
                      }}
                    >
                      <Iconify
                        icon={cat.icon}
                        width={14}
                        sx={{
                          color:
                            pickerCategory === cat.key
                              ? "primary.main"
                              : "text.secondary",
                        }}
                      />
                      <Typography
                        variant="body2"
                        sx={{
                          fontSize: "11px",
                          fontWeight: pickerCategory === cat.key ? 600 : 400,
                          color:
                            pickerCategory === cat.key
                              ? "text.primary"
                              : "text.secondary",
                          flex: 1,
                        }}
                      >
                        {cat.label}
                      </Typography>
                      <Typography
                        variant="caption"
                        aria-label={`${cat.label} property count: ${
                          categoryCountPresentation.exact
                            ? categoryCountPresentation.text
                            : "exact count unavailable"
                        }`}
                        title={categoryCountPresentation.title || undefined}
                        sx={{ color: "text.disabled", fontSize: 11 }}
                      >
                        {categoryCountPresentation.text}
                      </Typography>
                    </ButtonBase>
                  );
                })}
              </Box>
              {/* Right: items — the end sentinel advances one cursor page. */}
              <Box sx={{ flex: 1, overflow: "auto", maxHeight: 340 }}>
                {isPickerInventoryLoading &&
                  pickerMetricOptions.length === 0 && (
                    <Box
                      role="status"
                      aria-live="polite"
                      sx={{
                        display: "flex",
                        alignItems: "center",
                        gap: 1,
                        px: 1.5,
                        pt: 1.25,
                        color: "text.secondary",
                      }}
                    >
                      <CircularProgress size={14} />
                      <Typography variant="caption">
                        Searching properties…
                      </Typography>
                    </Box>
                  )}
                {isPickerInventoryLoading &&
                  pickerMetricOptions.length === 0 &&
                  Array.from({ length: 8 }).map((_, i) => (
                    <Box
                      key={`skel-${i}`}
                      sx={{
                        display: "flex",
                        alignItems: "center",
                        gap: 1,
                        px: 1.5,
                        py: 0.85,
                      }}
                    >
                      <Box
                        sx={{
                          width: 15,
                          height: 15,
                          borderRadius: "4px",
                          bgcolor: "action.hover",
                          flexShrink: 0,
                        }}
                      />
                      <Box
                        sx={{
                          height: 12,
                          borderRadius: "4px",
                          bgcolor: "action.hover",
                          flex: 1,
                          maxWidth: `${55 + Math.random() * 35}%`,
                          animation: "pulse 1.5s ease-in-out infinite",
                          "@keyframes pulse": {
                            "0%, 100%": { opacity: 0.4 },
                            "50%": { opacity: 0.8 },
                          },
                        }}
                      />
                      <Box
                        sx={{
                          width: 40,
                          height: 16,
                          borderRadius: 2,
                          bgcolor: "action.hover",
                          flexShrink: 0,
                          animation: "pulse 1.5s ease-in-out infinite",
                          "@keyframes pulse": {
                            "0%, 100%": { opacity: 0.4 },
                            "50%": { opacity: 0.8 },
                          },
                        }}
                      />
                    </Box>
                  ))}
                {pickerMetricOptions.map((opt) => (
                  <WidgetCatalogOption
                    key={`${opt.registryId || `${opt.source || "all"}:${opt.type}:${opt.id}`}:${opt.dataType || ""}`}
                    option={opt}
                    onSelect={handlePickerSelect}
                  />
                ))}
                <WidgetCatalogPaginationControl
                  key={`${pickerCatalogSession}:${pickerMode}:${pickerCategory}:${debouncedPickerSearch}`}
                  pickerCategory={pickerCategory}
                  hasNextPage={hasNextPage}
                  continuationKey={catalogContinuationKey}
                  isFetchingNextPage={isFetchingNextPage}
                  isFetchNextPageError={isFetchNextPageError}
                  onLoadMore={fetchNextPage}
                  attributeHasNextPage={
                    cursorAttributePickerActive &&
                    cursorAttributeControlProps.hasNextPage
                  }
                  attributeContinuationKey={
                    cursorAttributePickerActive
                      ? cursorAttributeControlProps.continuationKey
                      : null
                  }
                  isFetchingAttributeNextPage={
                    cursorAttributePickerActive &&
                    cursorAttributeControlProps.isFetchingNextPage
                  }
                  isFetchNextAttributePageError={
                    cursorAttributePickerActive &&
                    cursorAttributeControlProps.isFetchNextPageError
                  }
                  onLoadMoreAttributes={cursorAttributeControlProps.onLoadMore}
                />
                {cursorAttributePickerActive && (
                  <Box sx={{ px: 1.5, pb: 1.5 }}>
                    <AttributeInventoryControls
                      {...cursorAttributeControlProps}
                      search={pickerSearch}
                      showSearch={false}
                      showLoadMore={false}
                    />
                  </Box>
                )}
                {pickerMetricOptions.length === 0 &&
                  !isPickerInventoryLoading && (
                    <Box sx={{ p: 3, textAlign: "center" }}>
                      <Typography variant="body2" color="text.disabled">
                        No attributes found
                      </Typography>
                    </Box>
                  )}
              </Box>
            </Box>
          </Paper>
        </ClickAwayListener>
      </Popper>

      {/* Value picker for a skill field chosen in place of a filter's field;
          it opens from the field name. */}
      {fieldDraftPickerProps && (
        <DashboardSkillValuePicker {...fieldDraftPickerProps} />
      )}

      {/* Filter value picker popup (global filters). A skill filter opens
          its own picker from its value chip instead. */}
      {filterValueIndex != null &&
        filterValueAnchor &&
        filters[filterValueIndex] &&
        !isSkillType(filters[filterValueIndex]) && (
          <FilterValuePickerPopup
            anchorEl={filterValueAnchor}
            filter={filters[filterValueIndex]}
            source={filters[filterValueIndex]?.source || "traces"}
            onClose={() => {
              setFilterValueAnchor(null);
              setFilterValueIndex(null);
            }}
            onApply={(selected, valueTypes) => {
              const updated = [...filters];
              updated[filterValueIndex] = {
                ...updated[filterValueIndex],
                value: selected,
                valueTypes,
              };
              setFilters(updated);
              setFilterValueAnchor(null);
              setFilterValueIndex(null);
            }}
          />
        )}

      {/* Per-metric filter value picker popup */}
      {mfValueTarget != null &&
        mfValueAnchor &&
        (() => {
          const mfFilter =
            metrics[mfValueTarget.metricIdx]?.filters?.[
              mfValueTarget.filterIdx
            ];
          // A skill filter opens its own picker from its value chip.
          return mfFilter && !isSkillType(mfFilter) ? (
            <FilterValuePickerPopup
              anchorEl={mfValueAnchor}
              filter={mfFilter}
              source={mfFilter.source || "traces"}
              onClose={() => {
                setMfValueAnchor(null);
                setMfValueTarget(null);
              }}
              onApply={(selected, valueTypes) => {
                handleUpdateMetricFilter(
                  mfValueTarget.metricIdx,
                  mfValueTarget.filterIdx,
                  { value: selected, valueTypes },
                );
                setMfValueAnchor(null);
                setMfValueTarget(null);
              }}
            />
          ) : null;
        })()}
    </Box>
  );
}
