import PropTypes from "prop-types";
import {
  Box,
  Button,
  CircularProgress,
  IconButton,
  LinearProgress,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import {
  RUN_COST_STATE,
  useRunCost,
} from "src/api/simulate-environments/runCost";
import EmptyState from "../../../../components/EmptyState";
import SideDrawer from "../../../../components/SideDrawer";
import {
  RUN_COST_COPY,
  RUN_COST_DRAWER_WIDTH,
  RUN_COST_STATE_META,
  formatActionLabel,
  formatActionQuantity,
  formatActionRate,
  formatCostTimestamp,
  formatCreditsNumber,
  formatCreditsWithUnit,
  formatNotInTotalAmount,
  formatNotInTotalStatus,
  formatSharePercent,
} from "./runCost.constants";

const NUMERIC_CELL_SX = {
  textAlign: "right",
  fontVariantNumeric: "tabular-nums",
  whiteSpace: "nowrap",
};

const ROW_LABEL_CELL_SX = {
  color: "text.primary",
  fontWeight: 500,
};

const COST_TABLE_SX = {
  "& thead th": { whiteSpace: "nowrap" },
};

function SectionHeading({ title, note }) {
  return (
    <Stack direction="row" alignItems="baseline" spacing={1} sx={{ mb: 1 }}>
      <Typography
        sx={{ typography: "s1", fontWeight: 600, color: "text.primary" }}
      >
        {title}
      </Typography>
      {note && (
        <Typography noWrap sx={{ typography: "s3", color: "text.subtitle" }}>
          {note}
        </Typography>
      )}
    </Stack>
  );
}

SectionHeading.propTypes = {
  title: PropTypes.string.isRequired,
  note: PropTypes.string,
};

function ShareBar({ value }) {
  const clamped = Math.max(
    0,
    Math.min(
      1,
      typeof value === "number" && Number.isFinite(value) ? value : 0,
    ),
  );
  return (
    <Stack direction="row" alignItems="center" spacing={1} sx={{ minWidth: 0 }}>
      <LinearProgress
        variant="determinate"
        value={clamped * 100}
        aria-label={formatSharePercent(clamped)}
        sx={{
          flex: 1,
          bgcolor: "action.selected",
          "& .MuiLinearProgress-bar": {
            bgcolor: "text.secondary",
          },
        }}
      />
      <Typography
        component="span"
        sx={{
          typography: "s3",
          color: "text.secondary",
          minWidth: (theme) => theme.spacing(4.5),
          textAlign: "right",
          fontVariantNumeric: "tabular-nums",
          flexShrink: 0,
        }}
      >
        {formatSharePercent(clamped)}
      </Typography>
    </Stack>
  );
}

ShareBar.propTypes = {
  value: PropTypes.number,
};

/**
 * Actuals-only run cost breakdown drawer (D5): total credits + provisional/final
 * state, By action table, Not in the total items, and Cost history.
 */
export default function RunCostDrawer({
  open,
  onClose,
  executionId = null,
  runLabel = RUN_COST_COPY.header.defaultRunLabel,
  cost: costProp,
  isLoading: isLoadingProp,
  isError: isErrorProp,
  onRetry: onRetryProp,
  onRefresh: onRefreshProp,
}) {
  const shouldFetch = Boolean(open && executionId && costProp === undefined);
  const costQuery = useRunCost(executionId, {
    enabled: shouldFetch,
    pollWhileProvisional: false,
  });

  const cost = costProp !== undefined ? costProp : costQuery.cost;
  const isLoading =
    isLoadingProp !== undefined
      ? isLoadingProp
      : shouldFetch && costQuery.isLoading;
  const isError =
    isErrorProp !== undefined
      ? isErrorProp
      : shouldFetch && costQuery.isError && !cost;
  const handleRetry = onRetryProp ?? (() => costQuery.refetch());
  const handleRefresh =
    onRefreshProp ?? (shouldFetch ? () => costQuery.refetch() : null);

  const stateMeta =
    RUN_COST_STATE_META[cost?.state] ??
    RUN_COST_STATE_META[RUN_COST_STATE.PROVISIONAL];
  const isFinal = cost?.state === RUN_COST_STATE.FINAL;
  const finalReasonText =
    cost?.final_reason ||
    (isFinal
      ? RUN_COST_COPY.drawer.finalFallbackReason
      : RUN_COST_COPY.drawer.provisionalFallbackReason);

  const byAction = Array.isArray(cost?.by_action) ? cost.by_action : [];
  const notInTotal = Array.isArray(cost?.not_in_total) ? cost.not_in_total : [];
  const history = Array.isArray(cost?.history) ? cost.history : [];

  return (
    <SideDrawer
      open={Boolean(open)}
      onClose={onClose}
      width={RUN_COST_DRAWER_WIDTH}
      hideClose
    >
      <Box
        sx={{ height: "100%", display: "flex", flexDirection: "column" }}
        data-testid="run-cost-drawer"
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.75,
            borderBottom: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Typography
            noWrap
            sx={{ typography: "m2", fontWeight: 600, flex: 1, minWidth: 0 }}
          >
            {`${RUN_COST_COPY.drawer.titlePrefix} · ${runLabel}`}
          </Typography>
          <IconButton
            size="small"
            onClick={onClose}
            aria-label={RUN_COST_COPY.drawer.closeAriaLabel}
          >
            <Iconify icon="solar:close-linear" width={18} />
          </IconButton>
        </Stack>

        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", px: 2.5, py: 2.5 }}>
          {isLoading ? (
            <Stack
              alignItems="center"
              justifyContent="center"
              sx={{ py: 6 }}
              data-testid="run-cost-drawer-loading"
            >
              <CircularProgress size={20} />
            </Stack>
          ) : isError ? (
            <EmptyState
              title={RUN_COST_COPY.drawer.errorTitle}
              body={RUN_COST_COPY.drawer.errorBody}
              action={
                <Button variant="outlined" size="small" onClick={handleRetry}>
                  {RUN_COST_COPY.drawer.retryLabel}
                </Button>
              }
            />
          ) : !cost ? (
            <EmptyState
              title={RUN_COST_COPY.drawer.emptyTitle}
              body={RUN_COST_COPY.drawer.emptyBody}
            />
          ) : (
            <Stack spacing={3}>
              <Box data-testid="run-cost-drawer-summary">
                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={1.25}
                  flexWrap="wrap"
                >
                  <Typography
                    sx={{
                      typography: "l2",
                      fontWeight: 600,
                      fontVariantNumeric: "tabular-nums",
                      color: "text.primary",
                    }}
                    data-testid="run-cost-drawer-total"
                  >
                    {formatCreditsWithUnit(cost.credits_total)}
                  </Typography>
                  <StatusBadge
                    status={stateMeta.status}
                    role={stateMeta.role}
                    label={stateMeta.label}
                    data-testid="run-cost-state-badge"
                  />
                  {!isFinal && handleRefresh && (
                    <Button
                      variant="text"
                      size="small"
                      onClick={handleRefresh}
                      aria-label={RUN_COST_COPY.drawer.refreshAriaLabel}
                      data-testid="run-cost-refresh-button"
                      startIcon={
                        <Iconify icon="solar:refresh-linear" width={14} />
                      }
                    >
                      {RUN_COST_COPY.drawer.refreshLabel}
                    </Button>
                  )}
                </Stack>
                <Typography
                  sx={{ typography: "s1", color: "text.secondary", mt: 0.75 }}
                  data-testid="run-cost-final-reason"
                >
                  {finalReasonText}
                </Typography>
              </Box>

              <Box data-testid="run-cost-by-action">
                <SectionHeading
                  title={RUN_COST_COPY.drawer.byActionTitle}
                  note={RUN_COST_COPY.drawer.byActionNote}
                />
                {byAction.length === 0 ? (
                  <Typography sx={{ typography: "s1", color: "text.subtitle" }}>
                    {RUN_COST_COPY.drawer.byActionEmpty}
                  </Typography>
                ) : (
                  <Table sx={COST_TABLE_SX}>
                    <TableHead>
                      <TableRow>
                        <TableCell>
                          {RUN_COST_COPY.drawer.byActionColumns.action}
                        </TableCell>
                        <TableCell sx={{ width: "36%" }}>
                          {RUN_COST_COPY.drawer.byActionColumns.share}
                        </TableCell>
                        <TableCell sx={NUMERIC_CELL_SX}>
                          {RUN_COST_COPY.drawer.byActionColumns.quantity}
                        </TableCell>
                        <TableCell sx={NUMERIC_CELL_SX}>
                          {RUN_COST_COPY.drawer.byActionColumns.rate}
                        </TableCell>
                        <TableCell sx={NUMERIC_CELL_SX}>
                          {RUN_COST_COPY.drawer.byActionColumns.credits}
                        </TableCell>
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {byAction.map((actionRow, index) => (
                        <TableRow key={`${actionRow.action}-${index}`}>
                          <TableCell sx={ROW_LABEL_CELL_SX}>
                            {formatActionLabel(actionRow.action)}
                          </TableCell>
                          <TableCell>
                            <ShareBar value={actionRow.share} />
                          </TableCell>
                          <TableCell sx={NUMERIC_CELL_SX}>
                            {formatActionQuantity(
                              actionRow.quantity,
                              actionRow.unit,
                            )}
                          </TableCell>
                          <TableCell sx={NUMERIC_CELL_SX}>
                            {formatActionRate(actionRow.rate, actionRow.unit)}
                          </TableCell>
                          <TableCell sx={NUMERIC_CELL_SX}>
                            {formatCreditsNumber(actionRow.credits)}
                          </TableCell>
                        </TableRow>
                      ))}
                      <TableRow data-testid="run-cost-by-action-total">
                        <TableCell
                          sx={{ color: "text.primary", fontWeight: 600 }}
                        >
                          {RUN_COST_COPY.drawer.totalRowLabel}
                        </TableCell>
                        <TableCell />
                        <TableCell />
                        <TableCell />
                        <TableCell
                          sx={{
                            ...NUMERIC_CELL_SX,
                            color: "text.primary",
                            fontWeight: 600,
                          }}
                        >
                          {formatCreditsNumber(cost.credits_total)}
                        </TableCell>
                      </TableRow>
                    </TableBody>
                  </Table>
                )}
              </Box>

              <Box data-testid="run-cost-not-in-total">
                <SectionHeading
                  title={RUN_COST_COPY.drawer.notInTotalTitle}
                  note={RUN_COST_COPY.drawer.notInTotalNote}
                />
                {notInTotal.length === 0 ? (
                  <Typography sx={{ typography: "s1", color: "text.subtitle" }}>
                    {RUN_COST_COPY.drawer.notInTotalEmpty}
                  </Typography>
                ) : (
                  <Table sx={COST_TABLE_SX}>
                    <TableHead>
                      <TableRow>
                        <TableCell>
                          {RUN_COST_COPY.drawer.notInTotalColumns.item}
                        </TableCell>
                        <TableCell>
                          {RUN_COST_COPY.drawer.notInTotalColumns.status}
                        </TableCell>
                        <TableCell sx={NUMERIC_CELL_SX}>
                          {RUN_COST_COPY.drawer.notInTotalColumns.amount}
                        </TableCell>
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {notInTotal.map((itemRow, index) => (
                        <TableRow key={`${itemRow.item}-${index}`}>
                          <TableCell sx={ROW_LABEL_CELL_SX}>
                            {itemRow.item}
                          </TableCell>
                          <TableCell sx={{ whiteSpace: "nowrap" }}>
                            {formatNotInTotalStatus(itemRow.status)}
                          </TableCell>
                          <TableCell sx={NUMERIC_CELL_SX}>
                            {formatNotInTotalAmount(
                              itemRow.amount,
                              itemRow.currency,
                            )}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                )}
              </Box>

              <Box data-testid="run-cost-history">
                <SectionHeading
                  title={RUN_COST_COPY.drawer.historyTitle}
                  note={RUN_COST_COPY.drawer.historyNote}
                />
                {history.length === 0 ? (
                  <Typography sx={{ typography: "s1", color: "text.subtitle" }}>
                    {RUN_COST_COPY.drawer.historyEmpty}
                  </Typography>
                ) : (
                  <Table sx={COST_TABLE_SX}>
                    <TableHead>
                      <TableRow>
                        <TableCell sx={{ width: (theme) => theme.spacing(18) }}>
                          {RUN_COST_COPY.drawer.historyColumns.when}
                        </TableCell>
                        <TableCell>
                          {RUN_COST_COPY.drawer.historyColumns.event}
                        </TableCell>
                        <TableCell sx={NUMERIC_CELL_SX}>
                          {RUN_COST_COPY.drawer.historyColumns.credits}
                        </TableCell>
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {history.map((historyRow, index) => (
                        <TableRow
                          key={`${historyRow.at}-${historyRow.event}-${index}`}
                        >
                          <TableCell sx={{ whiteSpace: "nowrap" }}>
                            {formatCostTimestamp(historyRow.at)}
                          </TableCell>
                          <TableCell sx={{ color: "text.primary" }}>
                            {historyRow.event}
                          </TableCell>
                          <TableCell sx={NUMERIC_CELL_SX}>
                            {formatCreditsNumber(historyRow.credits)}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                )}
                <Typography
                  sx={{ typography: "s3", color: "text.subtitle", mt: 1 }}
                >
                  {RUN_COST_COPY.drawer.policyFootnote}
                </Typography>
              </Box>
            </Stack>
          )}
        </Box>
      </Box>
    </SideDrawer>
  );
}

RunCostDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  executionId: PropTypes.string,
  runLabel: PropTypes.string,
  cost: PropTypes.shape({
    credits_total: PropTypes.number,
    state: PropTypes.string,
    final_reason: PropTypes.string,
    by_action: PropTypes.arrayOf(PropTypes.object),
    not_in_total: PropTypes.arrayOf(PropTypes.object),
    history: PropTypes.arrayOf(PropTypes.object),
  }),
  isLoading: PropTypes.bool,
  isError: PropTypes.bool,
  onRetry: PropTypes.func,
  onRefresh: PropTypes.func,
};
