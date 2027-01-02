import ErrorState from "src/components/error-state";
import {
  Box,
  Divider,
  Typography,
  Switch,
  FormControlLabel,
  CircularProgress,
  Skeleton,
} from "@mui/material";
import PropTypes from "prop-types";
import React, {
  useMemo,
  useState,
  useCallback,
  useEffect,
  useRef,
} from "react";
import { useQueryClient } from "@tanstack/react-query";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import "src/utils/ag-grid-setup";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import { useGetNodeExecutionDetail } from "src/api/agent-playground/agent-playground";
import CustomJsonViewer from "src/components/custom-json-viewer/CustomJsonViewer";
import { formatDuration } from "src/utils/format-time";
import { IMAGE_URL_RE } from "../../utils/constants";
import SvgColor from "src/components/svg-color";
import {
  EXECUTION_STATUS,
  isNotRefusedQuery,
  isRefusedRead,
} from "../../utils/workflowExecution";
import useRunOutputSpec from "../../nodeKit/useRunOutputSpec";
import {
  portRendererName,
  resolvePortRenderer,
  resolveSummaryRenderer,
} from "../../nodeKit/renderers";
import NodeErrorAlert from "./NodeErrorAlert";

const tryParseJson = (str) => {
  if (typeof str !== "string") return null;
  const trimmed = str.trim();
  if (
    (trimmed.startsWith("{") && trimmed.endsWith("}")) ||
    (trimmed.startsWith("[") && trimmed.endsWith("]"))
  ) {
    try {
      const parsed = JSON.parse(trimmed);
      if (typeof parsed === "object" && parsed !== null) return parsed;
    } catch {
      // not valid JSON
    }
  }
  return null;
};

const PayloadContent = ({ value }) => {
  if (!value) {
    return (
      <Box
        sx={{
          height: "100%",
          display: "flex",
          alignItems: "center",
          px: 1,
          overflowY: "auto",
        }}
      >
        <Typography typography="s2" color="text.secondary">
          NA
        </Typography>
      </Box>
    );
  }

  if (typeof value === "object" && value !== null) {
    return (
      <Box
        sx={{
          height: "100%",
          padding: "4px 8px",
          overflowY: "auto",
          wordBreak: "break-word",
          "& *": { whiteSpace: "pre-wrap !important" },
        }}
      >
        <CustomJsonViewer
          object={value}
          defaultInspectDepth={2}
          collapseStringsAfterLength={false}
        />
      </Box>
    );
  }

  // Render image URLs inline with click-to-expand, under the link itself
  if (typeof value === "string" && IMAGE_URL_RE.test(value.trim())) {
    return (
      <Box
        sx={{
          height: "100%",
          padding: "4px 8px",
          display: "flex",
          flexDirection: "column",
          alignItems: "flex-start",
          gap: 0.5,
          overflowY: "auto",
        }}
      >
        <Typography typography="s2" sx={{ wordBreak: "break-all" }}>
          {value}
        </Typography>
        <Box
          component="img"
          src={value.trim()}
          alt="node output"
          sx={{
            maxWidth: "100%",
            maxHeight: 480,
            objectFit: "contain",
            borderRadius: 1,
            cursor: "pointer",
          }}
          onClick={() =>
            window.open(value.trim(), "_blank", "noopener,noreferrer")
          }
        />
      </Box>
    );
  }

  const parsedJson = tryParseJson(value);
  if (parsedJson) {
    return (
      <Box
        sx={{
          height: "100%",
          padding: "4px 8px",
          overflowY: "auto",
          wordBreak: "break-word",
          "& *": { whiteSpace: "pre-wrap !important" },
        }}
      >
        <CustomJsonViewer
          object={parsedJson}
          defaultInspectDepth={2}
          collapseStringsAfterLength={false}
        />
      </Box>
    );
  }

  return (
    <Box
      sx={{
        height: "100%",
        padding: "4px 8px",
        whiteSpace: "pre-wrap",
        overflowY: "auto",
        textOverflow: "ellipsis",
        typography: "s2",
      }}
    >
      {value}
    </Box>
  );
};

PayloadContent.propTypes = {
  value: PropTypes.any,
};

// An output port through the template's run_output renderer (json default).
const RunOutputValue = ({ value, port, runOutput }) => {
  const Renderer = resolvePortRenderer(
    portRendererName(runOutput, port?.port_display_name),
  );
  return <Renderer value={value} port={port} Default={PayloadContent} />;
};

RunOutputValue.propTypes = {
  value: PropTypes.any,
  port: PropTypes.object,
  runOutput: PropTypes.object.isRequired,
};

// Used in paired mode (equal input/output counts) — renders a single payload string
const TextCellRendererWrapper = ({ value, data, runOutput }) =>
  runOutput && data?.outputPort ? (
    <RunOutputValue
      value={value}
      port={data.outputPort}
      runOutput={runOutput}
    />
  ) : (
    <PayloadContent value={value} />
  );

TextCellRendererWrapper.propTypes = {
  value: PropTypes.string,
  data: PropTypes.object,
  runOutput: PropTypes.object,
};

// Used in stacked mode (unequal counts) — renders array of ports vertically
const PortListCellRenderer = ({ value, runOutput }) => {
  const ports = value || [];

  if (ports.length === 0) {
    return (
      <Box
        sx={{
          height: "100%",
          display: "flex",
          alignItems: "center",
          px: 1,
        }}
      >
        <Typography typography="s2" color="text.secondary">
          NA
        </Typography>
      </Box>
    );
  }

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        overflowY: "auto",
      }}
    >
      {ports.map((port, i) => (
        <Box key={port.portId || i}>
          {i > 0 && <Divider />}
          <Box sx={{ p: "4px 8px" }}>
            {runOutput ? (
              <RunOutputValue
                value={port.payload ?? ""}
                port={port}
                runOutput={runOutput}
              />
            ) : (
              <PayloadContent value={port.payload ?? ""} />
            )}
          </Box>
        </Box>
      ))}
    </Box>
  );
};

PortListCellRenderer.propTypes = {
  value: PropTypes.array,
  runOutput: PropTypes.object,
};

// Columns layout: one port per column, through its run_output renderer.
const PortCellRenderer = ({ value, port, runOutput }) => (
  <RunOutputValue value={value ?? ""} port={port} runOutput={runOutput} />
);

PortCellRenderer.propTypes = {
  value: PropTypes.any,
  port: PropTypes.object.isRequired,
  runOutput: PropTypes.object.isRequired,
};

// A port the "columns" layout leaves out (e.g. one that repeats the inputs).
const HIDDEN_PORT = "hidden";

const SkeletonCellRenderer = () => (
  <Box
    sx={{
      width: "100%",
      height: "100%",
      p: 1,
      display: "flex",
      flexDirection: "column",
      gap: 1,
    }}
  >
    <Skeleton variant="rectangular" animation="wave" height={10} />
    <Skeleton variant="rectangular" animation="wave" height={10} width="80%" />
    <Skeleton variant="rectangular" animation="wave" height={10} width="60%" />
  </Box>
);

const ErrorCellRenderer = ({ data }) => (
  <Box
    sx={{
      height: "100%",
      overflowY: "auto",
      padding: "4px 8px",
      wordBreak: "break-word",
    }}
  >
    <Typography
      typography="s2"
      color="error.main"
      sx={{ whiteSpace: "pre-wrap" }}
    >
      {data.output}
    </Typography>
  </Box>
);

ErrorCellRenderer.propTypes = {
  data: PropTypes.object,
};

const NODE_OUTPUT_THEME_PARAMS = {
  columnBorder: false,
  headerColumnBorder: { width: 0 },
};

// Only these statuses count as "still in progress", for the run and the step.
// Anything else (terminal, unknown or missing) is treated as settled.
const IN_PROGRESS_STATUSES = ["pending", "running"];
const STEP_POLL_INTERVAL_MS = 2000;

const isInProgress = (status) =>
  IN_PROGRESS_STATUSES.includes(
    typeof status === "string" ? status.toLowerCase() : status,
  );

// Query data is the raw axios response (before `select`). A refused read
// (access denied, step gone) keeps the last data but stops the polling.
const pollWhileStepInProgress = (query) =>
  !isRefusedRead(query?.state?.error) &&
  isInProgress(query?.state?.data?.data?.result?.status)
    ? STEP_POLL_INTERVAL_MS
    : false;

// A transient failure gets one automatic retry. A refused read is final: it
// is not retried, and the error view below offers no Retry for it either.
const MAX_AUTO_RETRIES = 1;
const retryUnlessRefused = (failureCount, readError) =>
  !isRefusedRead(readError) && failureCount < MAX_AUTO_RETRIES;

export default function NodeOutputDetail({
  executionId,
  nodeExecutionId,
  runStatus,
}) {
  const agTheme = useAgThemeWith(NODE_OUTPUT_THEME_PARAMS);
  const gridApiRef = useRef(null);
  const [showInputs, setShowInputs] = useState(false);

  // Poll the selected step only while the run itself is live; a finished run
  // never polls, even if its step row was left pending/running.
  const isRunLive = isInProgress(runStatus);

  const {
    data: nodeDetail,
    isLoading,
    isError,
    isFetching,
    error,
    refetch,
  } = useGetNodeExecutionDetail(executionId, nodeExecutionId, {
    retry: retryUnlessRefused,
    refetchInterval: isRunLive ? pollWhileStepInProgress : false,
  });
  const nodeStatus = nodeDetail?.status?.toLowerCase();

  // When the run finishes, mark every cached step detail stale (sub-agent
  // steps included) and refetch the shown one, so no step keeps a mid-run
  // snapshot after the run is over. A finished run's step can still show
  // one: cached before this view mounted, or answered by a request sent
  // before the run ended. Such a step is read once more when no request for
  // it is in flight; once per step, so a row the run left in progress is
  // not polled. A step whose read was refused is never read again here.
  const queryClient = useQueryClient();
  const wasRunLiveRef = useRef(isRunLive);
  const rereadStepsRef = useRef(new Set());
  useEffect(() => {
    const runJustFinished = wasRunLiveRef.current && !isRunLive;
    wasRunLiveRef.current = isRunLive;
    if (runJustFinished) {
      queryClient.invalidateQueries({
        queryKey: ["agent-playground", "node-execution-detail"],
        predicate: isNotRefusedQuery,
      });
      return;
    }
    if (isRunLive || isFetching || isError || !isInProgress(nodeStatus)) {
      return;
    }
    const stepKey = `${executionId}/${nodeExecutionId}`;
    if (rereadStepsRef.current.has(stepKey)) return;
    rereadStepsRef.current.add(stepKey);
    queryClient.invalidateQueries({
      queryKey: [
        "agent-playground",
        "node-execution-detail",
        executionId,
        nodeExecutionId,
      ],
      exact: true,
    });
  }, [
    isRunLive,
    isFetching,
    isError,
    nodeStatus,
    executionId,
    nodeExecutionId,
    queryClient,
  ]);

  const handleToggleInputs = useCallback((event) => {
    setShowInputs(event.target.checked);
  }, []);

  const isNodeRunning = isRunLive && isInProgress(nodeStatus);
  const isNodeSuccess =
    nodeStatus === EXECUTION_STATUS.SUCCESS || nodeStatus === "completed";
  const isNodeSkipped = nodeStatus === EXECUTION_STATUS.SKIPPED;
  const nodeExecutionIdentifier =
    nodeDetail?.nodeExecutionId ||
    nodeDetail?.node_execution_id ||
    nodeExecutionId;
  const errorMessage =
    nodeDetail?.errorMessage ??
    nodeDetail?.error_message ??
    nodeDetail?.error ??
    null;

  const inputs = useMemo(() => nodeDetail?.inputs || [], [nodeDetail?.inputs]);
  const outputs = useMemo(
    () => nodeDetail?.outputs || [],
    [nodeDetail?.outputs],
  );
  const hasOutputs = outputs.length > 0;
  const hasErrorMessage =
    Boolean(errorMessage) && !isNodeRunning && !isNodeSuccess;
  const shouldShowErrorRow = hasErrorMessage && !hasOutputs;
  const isPairedMode = inputs.length > 0 && inputs.length === outputs.length;

  // Template-driven nodes may name a renderer per output port.
  const runOutput = useRunOutputSpec(nodeDetail?.node_template_name);
  const SummaryRenderer = resolveSummaryRenderer(runOutput);
  // One row with a column per input value and per shown output port.
  const columnsLayout =
    runOutput?.layout === "columns" &&
    !isNodeRunning &&
    !shouldShowErrorRow &&
    hasOutputs;
  const outputCellParams = useMemo(
    () => (runOutput ? { runOutput } : undefined),
    [runOutput],
  );

  const seconds = nodeDetail?.duration_seconds;
  let formattedDuration = null;
  if (
    (nodeStatus === "success" || nodeStatus === "failed") &&
    Number.isFinite(seconds) &&
    seconds >= 0
  ) {
    formattedDuration =
      seconds > 0 && seconds < 0.1
        ? "<0.1s"
        : formatDuration(
            seconds < 1 ? Math.round(seconds * 10) / 10 : Math.round(seconds),
          );
  }

  // Map API response to AG Grid row data
  const rowData = useMemo(() => {
    if (!nodeDetail) return [];

    if (isNodeRunning) {
      if (inputs.length > 0) {
        return inputs.map((inp, i) => ({
          id: `${nodeExecutionIdentifier}-${i}`,
          input: inp?.payload ?? "",
          _running: true,
        }));
      }
      return [{ id: nodeExecutionIdentifier, _running: true }];
    }

    if (shouldShowErrorRow) {
      if (inputs.length > 0) {
        // Has inputs but output errored — one row per input
        return inputs.map((inp, i) => ({
          id: `${nodeExecutionIdentifier}-${i}`,
          input: inp?.payload ?? "",
          output: errorMessage,
        }));
      }
      // No inputs and no outputs
      return [
        {
          id: nodeExecutionIdentifier,
          inputs: [],
          outputs: [],
          output: errorMessage,
        },
      ];
    }

    if (columnsLayout) {
      const row = { id: nodeExecutionIdentifier };
      inputs.forEach((inp, i) => {
        row[`input_${i}`] = inp?.payload ?? "";
      });
      outputs.forEach((out, i) => {
        row[`output_${i}`] = out?.payload ?? "";
      });
      return [row];
    }

    if (isPairedMode) {
      // Equal counts — one row per input/output pair
      return inputs.map((inp, i) => ({
        id: `${nodeExecutionIdentifier}-${i}`,
        input: inp?.payload ?? "",
        output: outputs[i]?.payload ?? "",
        ...(runOutput && { outputPort: outputs[i] }),
      }));
    }

    // Unequal counts — single row, each cell gets full port array
    return [
      {
        id: nodeExecutionIdentifier,
        inputs,
        outputs,
      },
    ];
  }, [
    nodeDetail,
    nodeExecutionIdentifier,
    errorMessage,
    shouldShowErrorRow,
    isPairedMode,
    isNodeRunning,
    inputs,
    outputs,
    runOutput,
    columnsLayout,
  ]);

  // Column definitions
  const columnDefs = useMemo(() => {
    if (isNodeRunning) {
      const cols = [];
      if (showInputs) {
        cols.push({
          field: "input",
          headerName: "Input",
          minWidth: 300,
          flex: 1,
          cellRendererSelector: (params) => {
            if (params.value) return { component: TextCellRendererWrapper };
            return { component: SkeletonCellRenderer };
          },
        });
      }
      cols.push({
        field: "output",
        headerName: "Output",
        minWidth: showInputs ? 400 : undefined,
        flex: showInputs ? 2 : 1,
        cellRenderer: SkeletonCellRenderer,
      });
      return cols;
    }

    if (columnsLayout) {
      const inputCols = inputs.map((inp, i) => ({
        field: `input_${i}`,
        headerName: inp?.port_display_name || "Input",
        minWidth: 300,
        flex: 2,
        autoHeight: true,
        cellRenderer: TextCellRendererWrapper,
      }));
      const outputCols = outputs.flatMap((out, i) =>
        portRendererName(runOutput, out?.port_display_name) === HIDDEN_PORT
          ? []
          : [
              {
                field: `output_${i}`,
                headerName: out?.port_display_name || "Output",
                minWidth: 140,
                flex: 1,
                autoHeight: true,
                cellRenderer: PortCellRenderer,
                cellRendererParams: { port: out, runOutput },
              },
            ],
      );
      return [...inputCols, ...outputCols];
    }

    const usePairedInput =
      isPairedMode || (shouldShowErrorRow && inputs.length > 0);
    const cols = [];

    if (showInputs) {
      cols.push(
        usePairedInput
          ? {
              field: "input",
              headerName: "Input",
              minWidth: 300,
              flex: 1,
              cellRenderer: TextCellRendererWrapper,
            }
          : {
              field: "inputs",
              headerName: "Input",
              minWidth: 300,
              flex: 1,
              cellRenderer: PortListCellRenderer,
            },
      );
    }

    if (shouldShowErrorRow) {
      cols.push({
        field: "output",
        headerName: "Output",
        minWidth: 400,
        flex: 2,
        cellRenderer: ErrorCellRenderer,
      });
    } else {
      cols.push(
        isPairedMode
          ? {
              field: "output",
              headerName: "Output",
              minWidth: 400,
              flex: 2,
              cellRenderer: TextCellRendererWrapper,
              ...(outputCellParams && { cellRendererParams: outputCellParams }),
            }
          : {
              field: "outputs",
              headerName: "Output",
              minWidth: 400,
              flex: 2,
              cellRenderer: PortListCellRenderer,
              ...(outputCellParams && { cellRendererParams: outputCellParams }),
            },
      );
    }

    return cols;
  }, [
    showInputs,
    shouldShowErrorRow,
    isPairedMode,
    isNodeRunning,
    inputs,
    outputs,
    runOutput,
    columnsLayout,
    outputCellParams,
  ]);

  const PORT_ROW_HEIGHT = 120;

  const getRowHeight = useCallback(
    (params) => {
      if (columnsLayout) return undefined;
      if (isPairedMode) return 500;
      const maxPorts = Math.max(
        params.data.inputs?.length || 0,
        params.data.outputs?.length || 0,
      );
      return Math.max(500, maxPorts * PORT_ROW_HEIGHT);
    },
    [isPairedMode, columnsLayout],
  );

  const defaultColDef = useMemo(
    () => ({
      suppressHeaderMenuButton: true,
      suppressHeaderContextMenu: true,
      filter: false,
      resizable: true,
      lockVisible: true,
      cellStyle: {
        padding: 0,
        display: "flex",
        flexDirection: "column",
        alignItems: "stretch",
        height: "100%",
      },
    }),
    [],
  );

  if (!nodeExecutionId) {
    return (
      <Box
        sx={{
          flex: 1,
          height: "100%",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          bgcolor: "background.paper",
        }}
      >
        <Typography typography="s2" color="text.secondary">
          Select a node to view details
        </Typography>
      </Box>
    );
  }

  if (isLoading) {
    return (
      <Box
        sx={{
          flex: 1,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          flexDirection: "column",
          gap: 1,
          height: "100%",
        }}
      >
        <CircularProgress size={24} />
        <Typography typography="s2" color="text.secondary">
          Loading node details...
        </Typography>
      </Box>
    );
  }

  if (isError) {
    // A refused read (access denied, step gone) is not offered again.
    return (
      <ErrorState
        title="Failed to load node details"
        onRetry={isRefusedRead(error) ? undefined : () => refetch()}
        sx={{ flex: 1 }}
      />
    );
  }

  if (!nodeDetail) {
    return (
      <Box
        sx={{
          flex: 1,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        <Typography typography="s2" color="text.disabled">
          No data available for this node
        </Typography>
      </Box>
    );
  }

  return (
    <Box
      sx={{
        flex: 1,
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
        p: 2,
        overflowY: "auto",
        backgroundColor: "background.paper",
      }}
    >
      {/* Header */}
      <Box
        sx={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          mb: 2,
        }}
      >
        <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
          <Typography
            typography="m3"
            fontWeight="fontWeightMedium"
            color="text.primary"
          >
            Agent flow results
          </Typography>
          {formattedDuration && (
            <Box
              data-testid="node-execution-duration"
              sx={{
                display: "inline-flex",
                alignItems: "center",
                gap: 0.5,
              }}
            >
              <SvgColor
                src="/assets/icons/navbar/ic_new_clock.svg"
                sx={{ width: 13, height: 13, bgcolor: "text.disabled" }}
              />
              <Typography
                typography="s2"
                color="text.secondary"
                fontWeight="fontWeightRegular"
              >
                {formattedDuration}
              </Typography>
            </Box>
          )}
        </Box>

        {!columnsLayout && (
          <FormControlLabel
            control={
              <Switch
                checked={showInputs}
                onChange={handleToggleInputs}
                size="small"
              />
            }
            label={
              <Typography typography="s2" color="text.secondary">
                Show inputs
              </Typography>
            }
          />
        )}
      </Box>

      {SummaryRenderer && !isNodeRunning && (
        <Box sx={{ px: 1.5, py: 1 }} data-testid="run-output-summary">
          <SummaryRenderer
            outputs={outputs}
            inputs={inputs}
            detail={nodeDetail}
          />
        </Box>
      )}

      {hasErrorMessage && hasOutputs && (
        <NodeErrorAlert errorMessage={errorMessage} isSkipped={isNodeSkipped} />
      )}

      {/* AG Grid Table */}
      <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
        <AgGridReact
          ref={gridApiRef}
          rowData={rowData}
          getRowHeight={getRowHeight}
          theme={agTheme}
          domLayout="autoHeight"
          columnDefs={columnDefs}
          defaultColDef={defaultColDef}
          getRowId={(params) => params.data.id}
        />
      </Box>
    </Box>
  );
}

NodeOutputDetail.propTypes = {
  executionId: PropTypes.string,
  nodeExecutionId: PropTypes.string,
  runStatus: PropTypes.string,
};
