import { ROW_HEIGHT } from "src/theme/sizes";
import EmptyContent from "src/components/empty-content";
/* eslint-disable react/prop-types */
import { useState, useMemo, useCallback, useRef } from "react";
import {
  Box,
  Button,
  IconButton,
  Skeleton,
  Stack,
  Switch,
  Tooltip,
  Typography,
} from "@mui/material";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import "src/utils/ag-grid-setup";
import Iconify from "src/components/iconify";
import {
  useAutomationRules,
  useUpdateAutomationRule,
  useDeleteAutomationRule,
  useEvaluateRule,
} from "src/api/annotation-queues/annotation-queues";
import { useRuleRunProblem } from "src/api/annotation-queues/rule-run-problem";
import { fDateTime } from "src/utils/format-time";
import { ConfirmDialog } from "src/components/custom-dialog";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import { AG_THEME_OVERRIDES } from "src/theme/ag-theme";
import "src/styles/clean-data-table.css";
import CreateRuleDialog from "./create-rule-dialog";
import {
  SOURCE_OPTIONS,
  TRIGGER_FREQUENCY_OPTIONS,
  isPairwiseQueue,
} from "../constants";
import EditRuleDialog from "./edit-rule-dialog";

// ---------------------------------------------------------------------------
// Skeleton placeholder
// ---------------------------------------------------------------------------
const SkeletonCell = () => (
  <Box sx={{ display: "flex", alignItems: "center", height: "100%", px: 1 }}>
    <Skeleton variant="rounded" width="100%" height={20} />
  </Box>
);

const SKELETON_ROWS = Array.from({ length: 3 }, (_, i) => ({
  id: `skeleton-${i}`,
  _skeleton: true,
}));

// With domLayout="autoHeight" AG Grid keeps the rows area at least 150px tall
// so an overlay has room, which leaves blank space under a short list. While
// rows are showing (skeleton or rules) the minimum is one row, so the grid
// ends at its last row. With no rows the default stays and the empty state
// keeps its room.
const FIT_ROWS_GRID_SX = {
  "& .ag-center-cols-viewport, & .ag-center-cols-container": {
    minHeight: `${ROW_HEIGHT.default}px !important`,
  },
};

// ---------------------------------------------------------------------------
// Cell renderers
// ---------------------------------------------------------------------------
function NameCellRenderer({ data }) {
  if (!data) return null;
  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      <Typography variant="body2" fontWeight={600} noWrap>
        {data.name}
      </Typography>
    </Box>
  );
}

function SourceCellRenderer({ data }) {
  if (!data) return null;
  // Same labels as the Source type options in the Add Rule dialog; a stored
  // value with no label shows as stored.
  const sourceOption = SOURCE_OPTIONS.find(
    (option) => option.value === data.source_type,
  );
  const label = sourceOption?.label ?? data.source_type;
  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      <Typography variant="body2" color="text.secondary">
        {label}
      </Typography>
    </Box>
  );
}

function EnabledCellRenderer({ data, context }) {
  if (!data) return null;
  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      <Switch
        checked={data.enabled}
        onChange={() => context?.onToggleEnabled(data)}
        size="small"
      />
    </Box>
  );
}

function TriggerFrequencyCellRenderer({ data }) {
  if (!data) return null;
  const label =
    TRIGGER_FREQUENCY_OPTIONS.find(
      (option) => option.value === (data.trigger_frequency || "manual"),
    )?.label || "Manually";
  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      <Typography variant="body2" color="text.secondary">
        {label}
      </Typography>
    </Box>
  );
}

function TriggersCellRenderer({ data }) {
  if (!data) return null;
  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      <Typography variant="body2">{data.trigger_count || 0}</Typography>
    </Box>
  );
}

function RoutedCountCellRenderer({ data }) {
  if (!data) return null;
  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      <Typography variant="body2">{data.routed_count ?? 0}</Typography>
    </Box>
  );
}

function LastTriggeredCellRenderer({ data }) {
  const problem = useRuleRunProblem(data?.id);
  if (!data) return null;
  // The server dates completed runs only: a failed one leaves no trace here.
  const date = data.last_triggered_at;
  return (
    <Box
      sx={{ display: "flex", alignItems: "center", height: "100%", gap: 0.5 }}
    >
      <Typography variant="body2" color="text.secondary">
        {date ? fDateTime(date) : "No completed run yet"}
      </Typography>
      {problem && (
        <Tooltip title={`Run Now: ${problem.short}`} placement="top">
          <Box
            component="span"
            role="img"
            aria-label={`Run Now: ${problem.short}`}
            sx={{
              display: "inline-flex",
              color:
                problem.variant === "warning"
                  ? "status.warning.fg"
                  : "text.secondary",
            }}
          >
            <Iconify icon="solar:danger-triangle-linear" width={14} />
          </Box>
        </Tooltip>
      )}
    </Box>
  );
}

function ActionsCellRenderer({ data, context }) {
  const { mutate: evaluateRule, isPending: isRunning } = useEvaluateRule();
  if (!data) return null;
  const runDisabled = isRunning || !data.enabled;
  const tooltip = data.enabled
    ? "Run this rule now"
    : "Enable this rule before running it";

  return (
    <Box
      sx={{ display: "flex", alignItems: "center", height: "100%", gap: 0.5 }}
    >
      <Tooltip title={tooltip} placement="top">
        <span>
          <Button
            className="row-hover-action"
            size="small"
            variant="outlined"
            startIcon={
              <Iconify
                icon={isRunning ? "svg-spinners:180-ring" : "solar:play-linear"}
                width={14}
              />
            }
            onClick={(e) => {
              if (isRunning) return;
              e.stopPropagation();
              evaluateRule({
                queueId: context?.queueId,
                ruleId: data?.id,
                rule: {
                  destination: data?.destination,
                  dataset: data?.dataset,
                  queue: data?.queue ?? context?.queueId,
                  action_config: data?.action_config,
                },
              });
            }}
            disabled={runDisabled}
            sx={{
              minWidth: 108,
              justifyContent: "center",
              borderColor: "primary.main",
              "&.Mui-disabled": {
                borderColor: "action.disabledBackground",
              },
            }}
          >
            {isRunning ? "Running..." : "Run Now"}
          </Button>
        </span>
      </Tooltip>
      <IconButton
        className="row-hover-action"
        size="small"
        color="error"
        aria-label="Delete rule"
        onClick={(e) => {
          e.stopPropagation();
          context?.onDeleteConfirm(data);
        }}
      >
        <Iconify icon="solar:close-linear" width={14} />
      </IconButton>
    </Box>
  );
}

// ---------------------------------------------------------------------------
// Main component
// ---------------------------------------------------------------------------
export default function AutomationRulesTab({ queueId, queue }) {
  const agTheme = useAgThemeWith(AG_THEME_OVERRIDES.noHeaderBorder);
  const gridRef = useRef(null);
  const isPairwise = isPairwiseQueue(queue);
  const [createOpen, setCreateOpen] = useState(false);
  const [editTarget, setEditTarget] = useState(null);
  const [deleteTarget, setDeleteTarget] = useState(null);
  const {
    data: rulesPage,
    isLoading,
    hasNextPage,
    fetchNextPage,
    isFetchingNextPage,
    isError,
    isFetchNextPageError,
    refetch,
  } = useAutomationRules(queueId);
  const { mutate: updateRule } = useUpdateAutomationRule();
  const { mutate: deleteRule } = useDeleteAutomationRule();

  const rulesList = Array.isArray(rulesPage?.results) ? rulesPage.results : [];
  const rowData = isLoading ? SKELETON_ROWS : rulesList;

  const columnDefs = useMemo(
    () => [
      {
        field: "name",
        headerName: "Name",
        flex: 2,
        minWidth: 200,
        cellRenderer: isLoading ? SkeletonCell : NameCellRenderer,
      },
      {
        field: "source_type",
        headerName: "Source",
        flex: 1,
        minWidth: 120,
        cellRenderer: isLoading ? SkeletonCell : SourceCellRenderer,
      },
      {
        field: "enabled",
        headerName: "Enabled",
        flex: 0.8,
        minWidth: 100,
        cellRenderer: isLoading ? SkeletonCell : EnabledCellRenderer,
      },
      {
        field: "trigger_frequency",
        headerName: "Trigger",
        flex: 1,
        minWidth: 130,
        cellRenderer: isLoading ? SkeletonCell : TriggerFrequencyCellRenderer,
      },
      {
        field: "routed_count",
        headerName: "Items routed",
        cellStyle: { fontVariantNumeric: "tabular-nums" },
        flex: 0.8,
        minWidth: 120,
        cellRenderer: isLoading ? SkeletonCell : RoutedCountCellRenderer,
      },
      {
        field: "trigger_count",
        cellStyle: { fontVariantNumeric: "tabular-nums" },
        headerName: "Triggers",
        flex: 0.8,
        minWidth: 100,
        cellRenderer: isLoading ? SkeletonCell : TriggersCellRenderer,
      },
      {
        field: "last_triggered_at",
        headerName: "Last Triggered",
        flex: 1.5,
        minWidth: 180,
        cellRenderer: isLoading ? SkeletonCell : LastTriggeredCellRenderer,
      },
      {
        field: "actions",
        // Rows update in place (getRowId), and the grid only redraws a cell
        // whose value changed. Run Now depends on `enabled`, so this cell's
        // value is `enabled`, and switching a rule redraws its Run Now.
        valueGetter: (params) => params.data?.enabled,
        headerName: "",
        flex: 1.2,
        minWidth: 160,
        cellRenderer: isLoading ? SkeletonCell : ActionsCellRenderer,
        sortable: false,
        resizable: false,
      },
    ],
    [isLoading],
  );

  const defaultColDef = useMemo(
    () => ({
      lockVisible: true,
      filter: false,
      sortable: false,
      resizable: false,
      suppressHeaderMenuButton: true,
      suppressHeaderContextMenu: true,
    }),
    [],
  );

  const gridContext = useMemo(
    () => ({
      queueId,
      onToggleEnabled: (rule) =>
        updateRule({ queueId, ruleId: rule.id, enabled: !rule.enabled }),
      onDeleteConfirm: (rule) => setDeleteTarget(rule),
    }),
    [queueId, updateRule],
  );

  const onCellClicked = useCallback((event) => {
    if (!event?.data) return;
    const colId = event.column?.getColId();
    if (colId === "actions" || colId === "enabled") return;
    setEditTarget(event.data);
  }, []);

  const getRowId = useCallback((params) => params.data?.id, []);

  const CustomNoRowsOverlay = useCallback(
    () => (
      <EmptyContent
        title="No automation rules configured."
        description={
          isPairwise
            ? "Create a rule to copy matches to a dataset, tag them or call a webhook."
            : "Create a rule to automatically add items to this queue."
        }
      />
    ),
    [isPairwise],
  );

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        flex: 1,
        overflow: "hidden",
      }}
    >
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        sx={{ py: 1, flexShrink: 0 }}
      >
        <Typography variant="subtitle1">Automation Rules</Typography>
        <Button
          variant="contained"
          color="primary"
          startIcon={<Iconify icon="solar:add-linear" width={14} />}
          onClick={() => setCreateOpen(true)}
        >
          Add Rule
        </Button>
      </Stack>

      {isError && (
        <Box
          role="alert"
          sx={{
            px: 1.5,
            py: 1,
            mb: 1,
            color: "warning.main",
            bgcolor: "warning.lighter",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
          }}
        >
          We couldn&apos;t load automation rules. Existing rows were kept.
          <Button
            size="small"
            onClick={() =>
              isFetchNextPageError && rulesList.length > 0
                ? fetchNextPage()
                : refetch()
            }
          >
            Retry
          </Button>
        </Box>
      )}

      {(!isError || rulesList.length > 0) && (
        <Box sx={rowData.length > 0 ? FIT_ROWS_GRID_SX : undefined}>
          <AgGridReact
            ref={gridRef}
            theme={agTheme}
            domLayout="autoHeight"
            rowData={rowData}
            columnDefs={columnDefs}
            defaultColDef={defaultColDef}
            context={gridContext}
            rowHeight={ROW_HEIGHT.default}
            headerHeight={32}
            pagination={false}
            animateRows={false}
            suppressRowClickSelection
            rowStyle={{ cursor: isLoading ? "default" : "pointer" }}
            onCellClicked={isLoading ? undefined : onCellClicked}
            getRowId={getRowId}
            noRowsOverlayComponent={CustomNoRowsOverlay}
          />
        </Box>
      )}

      {hasNextPage && !isError && (
        <Box sx={{ display: "flex", justifyContent: "center", py: 1.5 }}>
          <Button
            variant="outlined"
            onClick={() => fetchNextPage()}
            disabled={isFetchingNextPage}
          >
            {isFetchingNextPage ? "Loading..." : "Load more"}
          </Button>
        </Box>
      )}

      <CreateRuleDialog
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        queueId={queueId}
        queue={queue}
      />

      <EditRuleDialog
        open={!!editTarget}
        onClose={() => setEditTarget(null)}
        queueId={queueId}
        rule={editTarget}
        queue={queue}
      />

      <ConfirmDialog
        open={!!deleteTarget}
        onClose={() => setDeleteTarget(null)}
        title="Delete Automation Rule"
        content={`Are you sure you want to delete the rule "${deleteTarget?.name || ""}"? This action cannot be undone.`}
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            onClick={() => {
              deleteRule(
                { queueId, ruleId: deleteTarget.id },
                {
                  onSettled: () => setDeleteTarget(null),
                },
              );
            }}
          >
            Delete
          </Button>
        }
      />
    </Box>
  );
}
