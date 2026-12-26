import { format } from "date-fns";
import CallDetailCellRenderer from "./CellRenderers/CallDetailCellRenderer";
import ScoreCellRenderer from "./CellRenderers/ScoreCellRenderer";
import EvalCellRenderer from "./CellRenderers/EvalCellRenderer";
import _ from "lodash";
import axios from "src/utils/axios";
import { endpoints } from "src/utils/axios";
import ScenarioCellRenderer from "./CellRenderers/ScenarioCellRenderer";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { canonicalKeys } from "src/utils/utils";
import { stripUiFilterKeys } from "src/components/ComplexFilter/common";
import { getAnnotationMetricFilterDefinition } from "src/utils/prototypeObserveUtils";
import ToolEvaluationCellRenderer from "./CellRenderers/ToolEvaluationCellRenderer";
import { getLabel } from "./PerformanceMetrics/common";
import EvalReasonCellRenderer from "./CellRenderers/EvalReasonCellRenderer";
import ToolReasonCellRenderer from "./CellRenderers/ToolReasonCellRenderer";
import { debugFailuresBlockedReason } from "./debugFailuresRule";
import {
  reorderMenuList,
  setMenuIcons,
} from "src/utils/MenuIconSet/setMeniIcons";
import { menuIcons } from "src/utils/MenuIconSet/svgIcons";
import ColumnCellRenderer from "./CellRenderers/ColumnCellRenderer";
import { useTestDetailStore, useTestExecutionStore } from "./states";
import { AGENT_TYPES } from "src/sections/agents/constants";
import useKpis, { kpisQueryOptions } from "src/hooks/useKpis";
import { LoadingHeader } from "./CellRenderers/ScenarioCellRenderer";
import { buildApiFilterFromPanelRow } from "src/api/contracts/filter-contract";

const menuOrder = [
  "Pin Column",
  "separator",
  // "Choose Columns",
  "Autosize This Column",
  "Autosize All Columns",
  "Reset Columns",
];

const getMainMenuItems = (params) => {
  const allMenuItems = setMenuIcons(params, ""); // Pass dataset name
  const menuItems = allMenuItems.slice(0);
  const newMenuOrder = [...menuOrder];
  // const menuItems = params.defaultItems.slice(0);
  const extraMenuItems = [];

  const column = params.column.colDef;

  if (
    column?.type === TestDetailColumnTypes.EVALUATION ||
    column?.type === TestDetailColumnTypes.TOOL_EVALUATION
  ) {
    const reasonColumnField = `${column.field}_reason`;
    const reasonColumn = params?.api?.getColumn(reasonColumnField);

    newMenuOrder.unshift(
      "Show Reasoning",
      "Hide Reasoning",
      "Configure Eval",
      "separator",
    );
    if (column?.type === TestDetailColumnTypes.EVALUATION) {
      extraMenuItems.push({
        name: "Configure Eval",
        action: () => {
          useTestDetailStore.getState().setConfigureEval({
            id: column?.id,
          });
        },
        icon: menuIcons["Configure Eval"],
      });
    }
    extraMenuItems.push({
      name: reasonColumn?.visible ? "Hide Reasoning" : "Show Reasoning",
      action: () => {
        params?.api?.setColumnsVisible(
          [reasonColumnField],
          !reasonColumn.visible,
        );
      },
      icon: menuIcons["Show Reasoning"],
    });
  }

  const mainMenuItems = [...extraMenuItems, ...menuItems];
  const separatorAfter = ["Configure Eval", "Delete Column", "Sort Descending"];

  const resetIndex = mainMenuItems.findIndex(
    (item) => item.name === "Reset Columns",
  );
  if (resetIndex !== -1) {
    const originalReset = mainMenuItems[resetIndex];
    mainMenuItems[resetIndex] = {
      ...originalReset,
      action: () => {
        // Reset column state
        params?.api?.resetColumnState();

        // Collapse all column groups
        params?.api?.forEachNode((node) => {
          if (node.isSelected && node.group) {
            node.setExpanded(false);
          }
        });

        // Collapse groups by setting openByDefault to false
        const columnDefs = params?.api?.getColumnDefs() || [];
        columnDefs.forEach((colDef) => {
          if (colDef.children) {
            params?.api?.setColumnGroupOpened(colDef.id, false);
          }
        });
      },
    };
  }

  return reorderMenuList(mainMenuItems, newMenuOrder, separatorAfter);
};

const TestDetailColumnTypes = {
  EVALUATION: "evaluation",
  SCENARIO_DATASET_COLUMN: "scenario_dataset_column",
  TOOL_EVALUATION: "tool_evaluation",
};

const TestDetailGroupingColumns = [
  TestDetailColumnTypes.SCENARIO_DATASET_COLUMN,
  TestDetailColumnTypes.EVALUATION,
  TestDetailColumnTypes.TOOL_EVALUATION,
];

const formatValues = (id) => {
  if (id === "timestamp") {
    return ({ value }) =>
      value ? format(new Date(value), "yyyy-MM-dd HH:mm:ss") : "-";
  } else if (id === "response_time") {
    return ({ value }) => {
      return value ? `${value}s` : "-";
    };
  } else if (id === "latency") {
    return ({ value }) => {
      return value ? `${value}ms` : "-";
    };
  } else if (id === "agent_talk_percentage") {
    return ({ value }) => {
      const num = value !== "" && value != null ? Number(value) : NaN;
      return Number.isFinite(num) ? `${Math.round(num)}%` : "-";
    };
  } else {
    return null;
  }
};

const getCellRenderer = (col) => {
  if (col.id === "call_details") {
    return CallDetailCellRenderer;
  } else if (col.id === "overall_score") {
    return ScoreCellRenderer;
  }
  // else if (col.id === "endedReason") {
  //   return EndedReasonCellRenderer;   //removed as per  the  discussion with team
  // }
  else if (col.type === TestDetailColumnTypes.EVALUATION) {
    return EvalCellRenderer;
  } else if (col.type === TestDetailColumnTypes.SCENARIO_DATASET_COLUMN) {
    return ScenarioCellRenderer;
  } else if (col.type === TestDetailColumnTypes.TOOL_EVALUATION) {
    return ToolEvaluationCellRenderer;
  } else {
    return null;
  }
};

const getCellStyle = (col) => {
  if (TestDetailGroupingColumns.includes(col.type)) {
    return {
      padding: "0px",
    };
  }
};

const getValueSelector = (col) => {
  if (col.id === "service_provider_call_id") {
    return (params) => params.data?.service_provider_call_id;
  } else if (col.id === "customer_call_id") {
    return (params) => params.data?.customer_call_id;
  } else if (col.type === TestDetailColumnTypes.EVALUATION) {
    return (params) => {
      const evalData = params.data?.eval_metrics?.[col.id] || {};
      return {
        ...evalData,
        overall_status: params.data?.overall_status,
        call_status: params.data?.status,
      };
    };
  } else if (col.type === TestDetailColumnTypes.SCENARIO_DATASET_COLUMN) {
    return (params) => params.data?.scenario_columns?.[col.id];
  } else if (col.type === TestDetailColumnTypes.TOOL_EVALUATION) {
    return (params) => params.data?.tool_outputs?.[col.column_name];
  } else if (col.id === "call_details") {
    return (params) => {
      return {
        transcript: params.data?.transcript,
        type: params.data?.type,
        customer_name: params?.data?.customer_name,
        status: params?.data?.status,
        ended_reason: params?.data?.ended_reason,
        scenario: params?.data?.scenario,
        duration: params?.data?.duration,
        agent_definition_used_name: params?.data?.agent_definition_used_name,
        simulator_agent_name: params?.data?.simulator_agent_name,
        call_type: params?.data?.call_type,
        turn_count: params?.data?.turn_count,
        simulation_call_type: params?.data?.simulation_call_type,
        start_time: params?.data?.timestamp,
        call_id: params?.data?.id,
        phone_number: params?.data?.phone_number,
        provider: params?.data?.provider,
      };
    };
  } else if (col.id === "latency") {
    return (params) => params.data?.avg_agent_latency;
  }
  //  else if (col.id === "endedReason") {
  //   return (params) => params.data?.endedReason || "-";
  // }
};

const mapFieldToName = (field) => {
  if (field === "overall_score") {
    return "CSAT";
  }
  if (field === "latency") {
    return "Agent Latency (ms)";
  }
  return null;
};

export const getTestRunDetailGridColumnDefs = (columnOrder) => {
  if (!columnOrder) {
    return [];
  }

  const columns = columnOrder;

  // Group columns by type
  const scenarioDatasetColumns = columns.filter(
    (c) => c.type === TestDetailColumnTypes.SCENARIO_DATASET_COLUMN,
  );
  const evaluationColumns = columns.filter(
    (c) => c.type === TestDetailColumnTypes.EVALUATION,
  );
  const toolEvaluationColumns = columns.filter(
    (c) => c.type === TestDetailColumnTypes.TOOL_EVALUATION,
  );

  const otherColumns = columns.filter(
    (c) => !TestDetailGroupingColumns.includes(c.type),
  );

  // Helper function to create column definition
  const createColumnDef = (c) => ({
    headerName: mapFieldToName(c.id) || c.column_name,
    field: c.id,
    valueFormatter: formatValues(c.id),
    cellRenderer: getCellRenderer(c),
    cellStyle: getCellStyle(c),
    valueGetter: getValueSelector(c),
    isVisible: true,
    id: c.id,
    mainMenuItems: getMainMenuItems,
    type: c.type,
    width: c?.id === "call_details" ? 300 : undefined,
    headerComponent: ColumnCellRenderer,
  });

  const createReasonColumnDef = (c) => {
    return {
      headerName: `${c?.column_name}_reason`,
      field: `${c?.id}_reason`,
      cellRenderer: EvalReasonCellRenderer,
      valueGetter: (params) => {
        const evalData = params.data?.eval_metrics?.[c.id] || {};
        return {
          ...evalData,
          overall_status: params.data?.overall_status,
          call_status: params.data?.status,
        };
      },
      cellStyle: { display: "block" },
      isVisible: false,
      hide: true,
      id: `${c?.id}_reason`,
      colId: `${c?.id}_reason`,
      width: 400,
      headerComponent: ColumnCellRenderer,
    };
  };

  const createToolReasonColumnDef = (c) => {
    return {
      headerName: `${c?.column_name}_reason`,
      field: `${c?.column_name}_reason`,
      cellRenderer: ToolReasonCellRenderer,
      valueGetter: (params) => params.data?.tool_outputs?.[c.column_name],
      cellStyle: { display: "block" },
      isVisible: false,
      hide: true,
      id: `${c?.column_name}_reason`,
      colId: `${c?.column_name}_reason`,
      width: 400,
      headerComponent: ColumnCellRenderer,
    };
  };

  const createToolColumnDef = (c) => ({
    headerName: mapFieldToName(c.id) || c.column_name,
    field: c.column_name,
    valueFormatter: formatValues(c.id),
    cellRenderer: getCellRenderer(c),
    cellStyle: getCellStyle(c),
    valueGetter: getValueSelector(c),
    isVisible: true,
    id: c.column_name,
    mainMenuItems: getMainMenuItems,
    type: c.type,
    headerComponent: ColumnCellRenderer,
  });
  const config = [];

  // Add other columns (ungrouped)
  config.push(...otherColumns.map(createColumnDef));

  // Add scenario dataset columns group (deduplicated by column name across scenarios)
  if (scenarioDatasetColumns.length > 0) {
    // Group columns by name to merge duplicates from different scenarios
    const columnsByName = new Map();
    scenarioDatasetColumns.forEach((col) => {
      const name = col.column_name;
      if (!columnsByName.has(name)) {
        columnsByName.set(name, []);
      }
      columnsByName.get(name).push(col);
    });

    const deduplicatedColumns = Array.from(columnsByName.values()).map(
      (cols) => {
        const primary = cols[0];
        if (cols.length === 1) {
          return createColumnDef(primary);
        }
        // Merge: use primary column def but override valueGetter to check all UUIDs
        const colIds = cols.map((c) => c.id);
        const def = createColumnDef(primary);
        def.valueGetter = (params) => {
          for (const id of colIds) {
            const val = params.data?.scenario_columns?.[id];
            if (val !== undefined && val !== null && val !== "") return val;
          }
          return null;
        };
        return def;
      },
    );

    config.push({
      headerName: "Scenario Information",
      isVisible: true,
      id: TestDetailColumnTypes.SCENARIO_DATASET_COLUMN,
      children: deduplicatedColumns,
    });
  }

  // Add evaluation columns group
  if (evaluationColumns.length > 0) {
    config.push({
      headerName: "Evaluation Metrics",
      isVisible: true,
      id: TestDetailColumnTypes.EVALUATION,
      children: evaluationColumns.reduce((acc, curr) => {
        acc.push(createColumnDef(curr));
        acc.push(createReasonColumnDef(curr));
        return acc;
      }, []),
    });
  }

  if (toolEvaluationColumns.length > 0) {
    config.push({
      headerName: "Tool Evaluation",
      isVisible: true,
      id: TestDetailColumnTypes.TOOL_EVALUATION,
      children: toolEvaluationColumns.reduce((acc, curr) => {
        acc.push(createToolColumnDef(curr));
        acc.push(createToolReasonColumnDef(curr));
        return acc;
      }, []),
    });
  }

  return config;
};

export const getColumnDefsSignature = (colDefs = []) =>
  colDefs
    .map((colDef) =>
      colDef?.children
        ? `${colDef.id}:[${getColumnDefsSignature(colDef.children)}]`
        : String(colDef?.id ?? colDef?.field ?? ""),
    )
    .join(",");

export const getTestRunDetailColumnQuery = (
  executionId,
  pageNumber,
  debouncedSearchQuery,
  validatedFilters,
  pageSize,
) => {
  return {
    queryKey: [
      "test-execution-detail-list",
      executionId,
      debouncedSearchQuery,
      validatedFilters,
      pageNumber + 1,
    ],
    queryFn: () =>
      axios.get(endpoints.testExecutions.list(executionId), {
        params: {
          page: pageNumber + 1,
          limit: 30,
          search: debouncedSearchQuery,
          filters: JSON.stringify(stripUiFilterKeys(validatedFilters)),
          ...(pageSize && { limit: pageSize }),
        },
      }),
  };
};

export const useGetTestRunDetailGridColumns = (executionId) => {
  const { data: testExecutions } = useQuery({
    ...getTestRunDetailColumnQuery(executionId, 0, "", []),
    enabled: false,
    select: (data) => data.data,
  });
  return testExecutions?.column_order ?? [];
};

const ExcludeColumnsDatatypes = [
  "json",
  "image",
  "document",
  "audio",
  "boolean",
  "float",
  "integer",
  "datetime",
  "array",
];

export const getTestRunDetailFilterDefinition = (columns) => {
  const evalColumns = [];
  const scenarioColumns = [];

  columns.forEach((col) => {
    if (col.type === "evaluation") {
      evalColumns.push(col);
    } else if (col.type === "scenario_dataset_column") {
      scenarioColumns.push(col);
    }
  });

  const existingFilters = [
    {
      propertyName: "Call Type",
      propertyId: "call_type",
      filterType: {
        type: "option",
        options: [
          {
            label: "Outbound",
            value: "Outbound",
          },
          {
            label: "Inbound",
            value: "Inbound",
          },
        ],
      },
    },
    {
      propertyName: "Status",
      propertyId: "status",
      filterType: {
        type: "option",
        options: [
          { label: "Completed", value: "completed" },
          { label: "Failed", value: "failed" },
          { label: "Pending", value: "pending" },
          { label: "Registered", value: "registered" },
          { label: "Ongoing", value: "ongoing" },
          { label: "Cancelled", value: "cancelled" },
          { label: "Analyzing", value: "analyzing" },
        ],
      },
    },
    {
      propertyName: "Timestamp",
      propertyId: "timestamp",
      filterType: {
        type: "date",
      },
    },
    {
      propertyId: "overall_score",
      propertyName: "Overall Score",
      filterType: {
        type: "number",
      },
    },
  ];

  const evalFilters = [];
  const scenarioFilters = [];

  evalColumns.forEach((col) => {
    let filterType = {};
    let extra = {};
    if (col.eval_config?.output === "Pass/Fail") {
      filterType = {
        type: "option",
        options: [
          { label: "Passed", value: "Passed" },
          { label: "Failed", value: "Failed" },
        ],
      };
    } else if (col.eval_config?.output === "score") {
      filterType = {
        type: "number",
      };
    } else if (col.eval_config?.output === "choices") {
      filterType = {
        type: "text",
      };
      extra = { defaultFilter: "contains" };
    }

    evalFilters.push({
      propertyId: col.id,
      propertyName: col.column_name,
      filterType: filterType,
      ...extra,
    });
  });

  scenarioColumns.forEach((col) => {
    if (ExcludeColumnsDatatypes.includes(col.data_type)) return;

    let filterType = {
      type: "text",
    };
    let extra = {};
    if (col.data_type === "text") {
      filterType = {
        type: "text",
      };
      extra = { defaultFilter: "contains" };
    } else if (col.data_type === "integer" || col.data_type === "float") {
      filterType = {
        type: "number",
      };
    } else if (col.data_type === "boolean") {
      filterType = {
        type: "boolean",
      };
    } else if (col.data_type === "datetime") {
      filterType = {
        type: "date",
      };
    }
    scenarioFilters.push({
      propertyId: col.id,
      propertyName: col.column_name,
      filterType: filterType,
      ...extra,
    });
  });

  if (evalFilters.length > 0) {
    existingFilters.push({
      propertyName: "Evaluation Metrics",
      stringConnector: "is",
      dependents: evalFilters,
    });
  }

  if (scenarioFilters.length > 0) {
    existingFilters.push({
      propertyName: "Scenario Information",
      stringConnector: "is",
      dependents: scenarioFilters,
    });
  }

  const annotationMetricDef = getAnnotationMetricFilterDefinition(columns);
  existingFilters.push(...annotationMetricDef);

  return existingFilters;
};
// Status constants
export const TestRunExecutionStatus = {
  PENDING: "pending",
  RUNNING: "running",
  COMPLETED: "completed",
  FAILED: "failed",
  CANCELLED: "cancelled",
  EVALUATING: "evaluating",
  CANCELLING: "cancelling",
  QUEUED: "queued",
  ONGOING: "ongoing",
  ANALYZING: "analyzing",
};

export const TestRunLoadingStatus = [
  TestRunExecutionStatus.PENDING,
  TestRunExecutionStatus.RUNNING,
  TestRunExecutionStatus.EVALUATING,
  TestRunExecutionStatus.CANCELLING,
];

// A run that will make no more calls: Debug failures checks its connected calls.
export const FINISHED_RUN_STATUSES = [
  TestRunExecutionStatus.COMPLETED,
  TestRunExecutionStatus.CANCELLED,
  TestRunExecutionStatus.FAILED,
];

// Per-call statuses for which eval data may still arrive. Used by cell
// renderers to show a skeleton loader instead of a "-" dash while a call is
// still in flight.
export const CallExecutionLoadingStatus = [
  TestRunExecutionStatus.PENDING,
  TestRunExecutionStatus.RUNNING,
  TestRunExecutionStatus.QUEUED,
  TestRunExecutionStatus.ONGOING,
  TestRunExecutionStatus.EVALUATING,
  TestRunExecutionStatus.ANALYZING,
  "registered",
];

export const TestRunErrorStatus = [
  TestRunExecutionStatus.FAILED,
  TestRunExecutionStatus.CANCELLED,
];

// Agent-specific metric keys - consistent naming structure
const AGENT_METRICS = {
  VOICE: [
    "avg_score",
    "avg_agent_latency",
    "avg_bot_wpm",
    "avg_stop_time_after_interruption",
    "avg_turn_count",
    "agent_talk_percentage",
    "customer_talk_percentage",
  ],
  CHAT: [
    "avg_total_tokens",
    "avg_input_tokens",
    "avg_output_tokens",
    "avg_chat_latency_ms",
    "avg_turn_count",
    "avg_csat_score",
  ],
};

const DETAILS_KEYS = {
  VOICE: ["total_calls", "connected_calls", "calls_connected_percentage"],
  CHAT: ["total_calls", "connected_calls", "calls_connected_percentage"],
};

// Keys to exclude from processing
const IGNORED_KEYS = [
  "scenario_graphs",
  "calls_attempted",
  "failed_calls",
  // Left out of all three buckets, next to its sibling `failed_calls`. It has
  // no label, icon or filter mapping, so routing it into `callDetails` would
  // paint an iconless card on the product's run-detail page that looks
  // clickable and filters nothing; letting it fall through to `evalMetrics`
  // would paint a phantom eval. The simulate harness reads
  // `kpis.completed_calls` directly and never comes through here.
  "completed_calls",
  // Debug failures' counts and flag, read by useFixMyAgentBlocked; no card shows them.
  "debug_failures_connected_calls",
  "failing_calls",
  "has_debug_failures_analysis",
  // Read by the run header's "Scenarios:" count; no card shows it.
  "scenario_count",
  // Read by the run header's "Run Start:"; no card shows it.
  "started_at",
  "avg_response",
  "avg_user_interruption_count",
  "avg_ai_interruption_rate",
  "avg_user_wpm",
  "avg_talk_ratio",
  "avg_user_interruption_rate",
  "avg_ai_interruption_count",
  "agent_type",
  "total_duration",
  "is_inbound",
  // Saved dataset rows a run skipped; the message at run start tells it, no card shows it.
  "skipped_dataset_row_count",
];

function calculatePercentage(value, obj) {
  const total = Object.entries(obj)
    .filter(([k]) => k !== "choices")
    .reduce((sum, [, v]) => sum + (typeof v === "number" ? v : 0), 0);

  return total === 0 ? 0 : Math.round((value / total) * 100);
}

export const extractKpis = (data, agentType) => {
  const systemMetrics = {};
  const evalMetrics = {};
  const callDetails = {};
  const deterministicEvals = [];

  const isVoice = agentType === AGENT_TYPES.VOICE;

  const relevantMetrics = isVoice ? AGENT_METRICS.VOICE : AGENT_METRICS.CHAT;
  // Ignore keys conditionally based on agentType
  const newIgnored = isVoice
    ? [...IGNORED_KEYS, ...AGENT_METRICS.CHAT, ...DETAILS_KEYS.CHAT]
    : [...IGNORED_KEYS, ...AGENT_METRICS.VOICE, ...DETAILS_KEYS.VOICE];
  const detailsKeys = isVoice ? DETAILS_KEYS.VOICE : DETAILS_KEYS.CHAT;

  // Process data keys. Iterate canonical snake_case keys only so legacy
  // objects carrying both snake_case and camelCase keys do not double-count
  // metrics or slip alias keys past the snake_case filter lists.
  canonicalKeys(data || {}).forEach((key) => {
    // Categorize by key type
    if (relevantMetrics.includes(key)) {
      systemMetrics[key] = data[key];
    } else if (detailsKeys.includes(key)) {
      callDetails[key] = data[key];
    } else if (newIgnored.includes(key)) {
      return;
    } else if (data[key] === null || typeof data[key] !== "object") {
      evalMetrics[key] = data[key];
    } else {
      deterministicEvals.push({
        id: key,
        title: getLabel(key),
        data: (data[key]?.choices || [])
          .map((choice) => {
            const value = data[key][choice] ?? 0;
            return value === 0
              ? null
              : {
                  name: choice,
                  value: calculatePercentage(value, data[key]),
                };
          })
          .filter(Boolean),
      });
    }
  });

  if (
    systemMetrics?.agent_talk_percentage !== undefined &&
    systemMetrics?.customer_talk_percentage !== undefined
  ) {
    systemMetrics["talk_ratio"] =
      `${Math.round(systemMetrics?.agent_talk_percentage)}/${Math.round(systemMetrics?.customer_talk_percentage)}`;
    delete systemMetrics?.agent_talk_percentage;
    delete systemMetrics?.customer_talk_percentage;
  }

  return {
    systemMetrics,
    evalMetrics,
    callDetails,
    deterministicEvals,
  };
};

export const RerunTestOptions = {
  EVAL_ONLY: "eval_only",
  CALL_AND_EVAL: "call_and_eval",
};

export const ToolEvalStatus = {
  RUNNING: "running",
  FAILED: "failed",
  COMPLETED: "completed",
  SKIPPED: "skipped",
};

export function replaceToolOutputIdsWithNames(data) {
  return data.map((call) => {
    if (call.tool_outputs && typeof call.tool_outputs === "object") {
      const newToolOutputs = {};

      Object.entries(call.tool_outputs).forEach(([id, details]) => {
        const name = details?.name || id;
        newToolOutputs[name] = details;
      });

      call.tool_outputs = newToolOutputs;
    }
    return call;
  });
}

export const getScenarioColumnIds = (columnOrder) => {
  const scenarioColumns = columnOrder.reduce((acc, curr) => {
    if (curr.type === TestDetailColumnTypes.SCENARIO_DATASET_COLUMN) {
      acc.push(curr.scenario_id);
    }
    return acc;
  }, []);
  return Array.from(new Set(scenarioColumns));
};

export const getSelectedCallExecutionIds = () => {
  const selectedFixableRecommendations =
    useTestDetailStore.getState().selectedFixableRecommendations;
  const selectedNonFixableRecommendations =
    useTestDetailStore.getState().selectedNonFixableRecommendations;

  const selectedCallExecutionIdsSet = new Set();

  selectedFixableRecommendations.forEach((recommendation) => {
    recommendation.callExecutionIds.forEach((callExecutionId) => {
      selectedCallExecutionIdsSet.add(callExecutionId);
    });
  });
  selectedNonFixableRecommendations.forEach((recommendation) => {
    recommendation.callExecutionIds.forEach((callExecutionId) => {
      selectedCallExecutionIdsSet.add(callExecutionId);
    });
  });

  return Array.from(selectedCallExecutionIdsSet);
};

export const getSelectedCallExecutionIdsFilter = () => {
  const selectedCallExecutionIds = getSelectedCallExecutionIds();

  if (selectedCallExecutionIds.length > 0) {
    // if we have any selected call execution ids from fix my agent we need to add it to filter
    return [
      buildApiFilterFromPanelRow({
        field: "call_execution_id",
        fieldType: "categorical",
        operator: "in",
        value: selectedCallExecutionIds,
      }),
    ];
  }

  return [];
};
export const getLoadingStateWithRespectiveStatus = (
  status,
  simulationCallType,
) => {
  const normalizedStatus = status?.toLowerCase();
  const callLabel = simulationCallType === AGENT_TYPES.CHAT ? "Chat" : "Call";

  const pendingStatuses = [
    TestRunExecutionStatus.PENDING,
    TestRunExecutionStatus.QUEUED,
  ];

  if (pendingStatuses.includes(normalizedStatus)) {
    return {
      isCallInProgress: true,
      message: `${callLabel} has not been picked up yet`,
    };
  }

  if (normalizedStatus === TestRunExecutionStatus.ONGOING) {
    return {
      isCallInProgress: true,
      message: `${callLabel} is in progress`,
    };
  }

  return {
    isCallInProgress: false,
    message: null,
  };
};

export const columnOptions = [
  { key: "latency", label: "Latency", visible: true },
  { key: "tokens", label: "Tokens", visible: true },
  { key: "cost", label: "Cost", visible: true },
  { key: "evals", label: "Evals", visible: true },
  { key: "annotations", label: "Annotations", visible: true },
  { key: "events", label: "Events", visible: true },
];

// tabs.ts

export const getTabsBasedOnAgentType = ({
  agentType,
  testId,
  executionId,
  basePath,
}) => {
  // Default keeps the legacy absolute prefix so the standalone
  // `/simulate/test/**` route is byte-for-byte unchanged; when the execution
  // detail is mounted elsewhere (the environment workspace) the caller passes
  // its own base so the tab links stay inside that shell.
  const base = basePath ?? `/dashboard/simulate/test/${testId}/${executionId}`;
  const tabs = [
    {
      id: "runs",
      title: agentType === AGENT_TYPES.CHAT ? "Chat Details" : "Call Details",
      path: `${base}/call-details`,
      icon:
        agentType === AGENT_TYPES.CHAT
          ? "/assets/icons/ic_chat_single.svg"
          : "/assets/icons/usage-summary/ic_phone.svg",
    },
    {
      id: "analytics",
      title: "Analytics",
      path: `${base}/analytics`,
      icon: "/assets/icons/usage-summary/ic_bar_signal.svg",
    },
    {
      id: "optimization_runs",
      title: "Optimization Runs",
      path: `${base}/optimization_runs`,
      icon: "/assets/icons/navbar/ic_optimize.svg",
    },
  ];

  return tabs;
};

export const getCompareBaselineTooltipTitle = (status) => {
  if (status === TestRunExecutionStatus.ONGOING) {
    return "This chat is in progress. Please wait for it to complete before comparing with baseline chat.";
  }
  if (status === TestRunExecutionStatus.PENDING) {
    return "This chat has not been picked up yet. Please wait for it to be picked up before comparing with baseline chat.";
  }
  if (status === TestRunExecutionStatus.FAILED) {
    return "This chat has failed. Please try again.";
  }
  if (status === TestRunExecutionStatus.CANCELLED) {
    return "This chat has been cancelled. Please try again.";
  }
  return "";
};

/**
 * Reads the run's KPIs once more after the grid sees the run finish, so Debug
 * failures judges a finished run by its final connected count, not by a
 * snapshot taken while the run was still making calls.
 *
 * It records how many KPI reads had landed at the finish: any read that lands
 * later, this one or a refetch, holds the final count. A KPI read still in
 * flight may have been sampled before the run finished, and React Query would
 * hand a new read that answer, so it is cancelled first. The new read retries
 * once; the promise rejects when it still fails or something cancels it.
 *
 * The `["test-execution-detail", executionId]` prefix invalidation is the
 * refresh the grid made before Debug failures read KPIs, kept as it was. It
 * matches no query on the run page: the grid's pages are under
 * `"test-execution-detail-list"`, the KPIs key puts `"KPIS"` second, and only
 * the dataset summary's CriticalIssues reads that exact key.
 */
export const readFinalRunKpis = async (queryClient, executionId) => {
  const kpis = kpisQueryOptions(executionId);
  useTestExecutionStore
    .getState()
    .setKpisUpdateCountAtFinish(
      executionId,
      queryClient.getQueryState(kpis.queryKey)?.dataUpdateCount ?? 0,
    );
  queryClient.invalidateQueries({
    queryKey: ["test-execution-detail", executionId],
  });
  await queryClient.cancelQueries({ queryKey: kpis.queryKey });
  await queryClient.fetchQuery({ ...kpis, staleTime: 0, retry: 1 });
};

const CHECKING = { disabled: true, reason: "", checking: true };

export const useFixMyAgentBlocked = (executionId) => {
  const queryClient = useQueryClient();
  const { data: kpis, isPending } = useKpis(executionId);
  const {
    status,
    statusExecutionId,
    kpisUpdateCountAtFinish,
    finalKpisFailed,
  } = useTestExecutionStore();

  // Checking until the grid has read this execution's status.
  if (isPending || status === null || statusExecutionId !== executionId) {
    return CHECKING;
  }

  // the test run is still running and we should ke the fix my agent blocked
  if (TestRunLoadingStatus.includes(status)) {
    return {
      disabled: true,
      reason:
        "The test run is still running. You can debug its failures once it finishes.",
      checking: false,
    };
  } else if (FINISHED_RUN_STATUSES.includes(status)) {
    // Only a KPI read that landed after the grid saw the run finish holds its
    // final count.
    const kpisUpdateCount =
      queryClient.getQueryState(kpisQueryOptions(executionId).queryKey)
        ?.dataUpdateCount ?? 0;
    if (
      kpisUpdateCountAtFinish === null ||
      kpisUpdateCount <= kpisUpdateCountAtFinish
    ) {
      return finalKpisFailed
        ? {
            disabled: true,
            reason: "Couldn't load the call count. Refresh to try again.",
            checking: false,
          }
        : CHECKING;
    }
    // The rule stops a new analysis, not the one the run already has.
    if (kpis?.has_debug_failures_analysis === true) {
      return { disabled: false, reason: "", checking: false };
    }
    // An older backend sends no count, and a count it did not send blocks nothing.
    const blockedReason = debugFailuresBlockedReason({
      // The rule's own count, not the Connected card's.
      connectedCalls: kpis?.debug_failures_connected_calls,
      failingCalls: kpis?.failing_calls,
    });
    if (blockedReason) {
      return { disabled: true, reason: blockedReason, checking: false };
    }
  }

  return {
    disabled: false,
    reason: "",
    checking: false,
  };
};

export const TEST_RUN_DETAIL_DEFAULT_PLACEHOLDER_COLUMNS = [
  {
    headerComponent: LoadingHeader,
    field: "loading1",
    flex: 1,
    minWidth: 150,
  },
  {
    headerComponent: LoadingHeader,
    field: "loading2",
    flex: 1,
    minWidth: 150,
  },
  {
    headerComponent: LoadingHeader,
    field: "loading3",
    flex: 1,
    minWidth: 150,
  },
  {
    headerComponent: LoadingHeader,
    field: "loading4",
    flex: 1,
    minWidth: 150,
  },
  {
    headerComponent: LoadingHeader,
    field: "loading5",
    flex: 1,
    minWidth: 150,
  },
];
