import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { paths } from "src/routes/paths";
import {
  Box,
  Link,
  Stack,
  Typography,
  Checkbox,
  Table,
  TableHead,
  TableBody,
  TableRow,
  TableCell,
} from "@mui/material";
import { fDateTime, formatDuration } from "src/utils/format-time";
import CustomTooltip from "src/components/tooltip";
import Iconify from "src/components/iconify";
import { ROW_HEIGHT } from "src/theme/sizes";
import { STATUS_META, runColor, waitingCapacityLabel } from "../runs.constants";
import StatusChip from "../StatusChip";
import CancelBuildControl from "../../../buildEnvironment/building/CancelBuildControl";
import UnfinishedCallsFlag from "../UnfinishedCallsFlag";
import { stopTipOf } from "../runStop";
import StopRunControl from "../StopRunControl";
import AgentDiffersTag from "../../run/AgentDiffersTag";
import LockedVersionSplitTag from "../../run/LockedVersionSplitTag";
import { VersionBadge } from "../../versions/VersionBadge";
import { neutralCheckboxSx } from "../detail/trace/traceTable.constants";
import { COMPARE_COPY } from "../../workspace.constants";
import {
  formatRunCreditsWithUnit,
  parseCredits,
} from "src/api/simulate-environments/runCost";
import { formatAgentVersionLabel } from "../agentVersionLabel";
import { format } from "../detail/analytics/DashboardCharts";
import { baselineForRow, baselineRowIds } from "./summaryData";

// The dashed cell a run with no value for a column shows.
const DASH = "-";

const TOKENS_FORMATTER = new Intl.NumberFormat("en-US", {
  maximumFractionDigits: 0,
});

function formatTokensCell(tokens) {
  if (typeof tokens !== "number" || !Number.isFinite(tokens)) return null;
  return TOKENS_FORMATTER.format(Math.round(tokens));
}

function costCreditsOf(cost) {
  if (cost == null) return null;
  if (typeof cost === "object") {
    if (cost.reason === "billing_off") return null;
    return parseCredits(cost.credits);
  }
  return parseCredits(cost);
}

function costTipOf(cost) {
  if (!cost || typeof cost !== "object") return undefined;
  if (cost.state === "final") return "Final · standard rates";
  if (cost.state === "running") return "Running · provisional · standard rates";
  if (cost.state === "provisional") return "Provisional · standard rates";
  return undefined;
}

// A value's change from the baseline run: an arrow for the direction, green
// when it got better and red when worse. Nothing when it didn't move.
function Change({ delta, unit = "", higherIsBetter = true, vs }) {
  const rounded = Math.round(delta ?? 0);
  if (!rounded) return null;
  const up = rounded > 0;
  const color =
    up === higherIsBetter ? "status.success.fg" : "status.danger.fg";
  const text = `${up ? "+" : "−"}${Math.abs(rounded)}${unit}`;
  return (
    <CustomTooltip show title={`${text} vs ${vs}`} placement="top" arrow>
      <Box
        component="span"
        tabIndex={0}
        aria-label={`${text} vs ${vs}`}
        sx={{
          // On the number's baseline, as the counts beside it sit.
          display: "inline-flex",
          alignItems: "baseline",
          gap: 0.25,
          ml: 0.75,
          color,
        }}
      >
        <Iconify
          icon={up ? "solar:arrow-up-linear" : "solar:arrow-down-linear"}
          width={11}
          sx={{ alignSelf: "center" }}
        />
        <Typography
          component="span"
          sx={{
            typography: "s3",
            fontWeight: "fontWeightSemiBold",
            color: "inherit",
          }}
        >
          {text}
        </Typography>
      </Box>
    </CustomTooltip>
  );
}

Change.propTypes = {
  delta: PropTypes.number,
  unit: PropTypes.string,
  higherIsBetter: PropTypes.bool,
  vs: PropTypes.string,
};

// The run comparison table. Real columns (pass, avg duration, tokens, cost)
// plus the derived eval columns render live values from the runs list, falling
// back to a muted dashed cell only when a field is absent/null. With
// `onToggleSelect`, each row leads with a checkbox for picking runs to compare.
export default function SummaryTable({
  rows,
  baselineRun = null,
  evals,
  onOpenRun,
  selectedIds = [],
  canSelect,
  onToggleSelect,
  liveViewEnabled = false,
}) {
  // Scenario columns show once the server counts scenarios per run.
  const scenarioCols = rows.some((r) => r.scenarioCounts);
  const baselineIds = baselineRowIds(rows, baselineRun);
  return (
    // The card no longer clips (the graph tooltip must escape it), so clip the
    // table to the card's bottom corners here; a scroll box can't clip its own
    // scrollbar, hence the wrapper.
    <Box
      sx={{
        flex: 1,
        display: "flex",
        flexDirection: "column",
        overflow: "hidden",
        borderBottomLeftRadius: 8,
        borderBottomRightRadius: 8,
      }}
    >
      {/* Takes the card's remaining height and scrolls both ways under a
        pinned header. */}
      <Box sx={{ overflow: "auto", flex: 1, minHeight: 0 }}>
        <Table stickyHeader size="small" sx={{ minWidth: 720 }}>
          <TableHead>
            <TableRow
              sx={{
                "& th": {
                  border: 0,
                  py: 1,
                  typography: "s3",
                  color: "text.subtitle",
                  whiteSpace: "nowrap",
                },
              }}
            >
              {onToggleSelect && <TableCell padding="checkbox" />}
              <TableCell>Run</TableCell>
              <TableCell>Status</TableCell>
              <TableCell align="right">Scenarios</TableCell>
              <TableCell align="right">Trials</TableCell>
              <TableCell align="right">Simulations</TableCell>
              {scenarioCols && (
                <TableCell align="right">Scenario pass</TableCell>
              )}
              <TableCell align="right">
                {scenarioCols ? "Call pass" : "Pass"}
              </TableCell>
              {scenarioCols && <TableCell align="right">Flaky</TableCell>}
              <TableCell align="right">Duration</TableCell>
              <TableCell align="right">Tokens</TableCell>
              <TableCell align="right">Cost</TableCell>
              {evals.map((e) => (
                <TableCell key={e.id} align="right">
                  {e.name}
                </TableCell>
              ))}
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.map((r) => {
              const against = baselineForRow(r, baselineRun);
              return (
                <SummaryRow
                  key={r.id}
                  row={r}
                  against={against}
                  isBaseline={baselineIds.has(r.id)}
                  evals={evals}
                  onOpenRun={onOpenRun}
                  scenarioCols={scenarioCols}
                  selected={selectedIds.includes(r.executionId)}
                  selectable={!!canSelect?.(r)}
                  onToggleSelect={onToggleSelect}
                  liveViewEnabled={liveViewEnabled}
                />
              );
            })}
          </TableBody>
        </Table>
      </Box>
    </Box>
  );
}

SummaryTable.propTypes = {
  rows: PropTypes.arrayOf(PropTypes.object).isRequired,
  baselineRun: PropTypes.object,
  evals: PropTypes.arrayOf(
    PropTypes.shape({ id: PropTypes.string, name: PropTypes.string }),
  ).isRequired,
  onOpenRun: PropTypes.func,
  selectedIds: PropTypes.arrayOf(PropTypes.string),
  canSelect: PropTypes.func,
  onToggleSelect: PropTypes.func,
  liveViewEnabled: PropTypes.bool,
};

function SummaryRow({
  row,
  against,
  isBaseline = false,
  evals,
  onOpenRun,
  scenarioCols = false,
  selected,
  selectable,
  onToggleSelect,
  liveViewEnabled = false,
}) {
  const clickable = !!(row.executionId || row.adaptationJobId);
  const open = () => clickable && onOpenRun?.(row);
  const againstLabel =
    against?.label ??
    (against?.ordinal != null ? `Run ${against.ordinal}` : null);
  const scenarioPassDelta =
    against && row.scenarioPassRate != null && against.scenarioPassRate != null
      ? row.scenarioPassRate - against.scenarioPassRate
      : null;
  const callPassDelta =
    against && row.passRate != null && against.passRate != null
      ? row.passRate - against.passRate
      : null;
  const flakyDelta =
    against &&
    row.scenarioPassRate != null &&
    against.scenarioPassRate != null &&
    row.scenarioCounts &&
    against.scenarioCounts
      ? (row.scenarioCounts.flaky ?? 0) - (against.scenarioCounts.flaky ?? 0)
      : null;

  // The run's own agent version (with GitHub branch @ sha when present), then the
  // environment and scenario versions it was pinned to. A run pinned to an
  // environment version whose agent differs is tagged.
  const agentDisplay = formatAgentVersionLabel(
    row.pinnedAgentVersion,
    row.agentVersion,
  );
  const pairing = [
    agentDisplay && `agent ${agentDisplay}`,
    row.environmentVersion?.label &&
      `environment ${row.environmentVersion.label}`,
  ]
    .filter(Boolean)
    .join(" × ");
  const sub = [
    pairing,
    row.suiteVersion?.label && `scenarios ${row.suiteVersion.label}`,
  ]
    .filter(Boolean)
    .join(" · ");

  const formattedTokens = formatTokensCell(row.tokens);
  const costCredits = costCreditsOf(row.cost);
  const costTip = costCredits != null ? costTipOf(row.cost) : undefined;

  return (
    <TableRow
      hover={clickable}
      onClick={open}
      sx={{
        cursor: clickable ? "pointer" : "default",
        "& td": {
          border: 0,
          borderTop: "1px solid",
          borderColor: "divider",
          py: 0.5,
          height: ROW_HEIGHT.twoLine,
          whiteSpace: "nowrap",
        },
      }}
    >
      {onToggleSelect && (
        <TableCell padding="checkbox" onClick={(e) => e.stopPropagation()}>
          {/* A disabled box says why: the run isn't finished, or two are picked. */}
          <CustomTooltip
            show={!selected && !selectable}
            arrow
            size="small"
            title={
              row.executionId && row.runState === "finished"
                ? COMPARE_COPY.atCap
                : COMPARE_COPY.onlyFinished
            }
          >
            <span>
              <Checkbox
                size="small"
                checked={selected}
                disabled={!selected && !selectable}
                onChange={() => onToggleSelect(row)}
                inputProps={{ "aria-label": COMPARE_COPY.selectRun(row.label) }}
                sx={{ p: 0.5, ...neutralCheckboxSx }}
              />
            </span>
          </CustomTooltip>
        </TableCell>
      )}
      <TableCell>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.25}
          sx={{ minWidth: 0 }}
        >
          {row.ordinal != null && (
            <Box
              sx={{
                width: 22,
                height: 22,
                borderRadius: "4px",
                flexShrink: 0,
                display: "grid",
                placeItems: "center",
                bgcolor: "action.selected",
                color: runColor(row.ordinal),
                typography: "s3",
                fontWeight: 500,
              }}
            >
              {row.ordinal}
            </Box>
          )}
          <Box minWidth={0}>
            <Stack
              direction="row"
              alignItems="center"
              spacing={0.75}
              sx={{ minWidth: 0 }}
            >
              <Typography
                noWrap
                sx={{ typography: "s2", fontWeight: "fontWeightSemiBold" }}
              >
                {row.label}
                {sub ? ` · ${sub}` : ""}
              </Typography>
              {isBaseline && <VersionBadge label="Baseline" role="discovery" />}
              <LockedVersionSplitTag
                lockedVersion={row.lockedVersion}
                split={row.split}
              />
              {row.agentDiffers && (
                <AgentDiffersTag
                  agentVersion={row.pinnedAgentVersion}
                  environmentVersion={row.environmentVersion}
                />
              )}
            </Stack>
            <Typography
              noWrap
              sx={{ typography: "s3", color: "text.subtitle" }}
            >
              {row.at ? fDateTime(row.at) : DASH}
            </Typography>
          </Box>
        </Stack>
      </TableCell>
      <TableCell>
        {/* Same shape as the product's "Run status" cell: the status, then Stop. */}
        <Stack direction="row" alignItems="center" spacing={1}>
          {row.runState ? (
            <StatusChip
              status={row.runState}
              label={
                waitingCapacityLabel(row.runState, row.capacityQueue) ??
                row.statusLabel
              }
              tip={
                row.adaptationJobId && row.runState === "failed"
                  ? undefined
                  : row.statusReason || stopTipOf(row.stop)
              }
              attention={(row.unfinished?.count ?? 0) > 0}
            />
          ) : (
            DASH
          )}
          {row.adaptationJobId && (
            <Link
              component={RouterLink}
              underline="always"
              typography="s2"
              to={paths.dashboard.simulate.environments.adaptation(
                row.adaptationJobId,
              )}
              onClick={(event) => event.stopPropagation()}
            >
              View adaptation
            </Link>
          )}
          {row.adaptationJobId && row.runState === "failed" && (
            <Typography sx={{ typography: "s2", color: "error.main" }}>
              {row.statusReason}
            </Typography>
          )}
          {row.adaptationJobId &&
            row.compositionId &&
            row.runState === "failed" && (
              <Link
                component={RouterLink}
                underline="always"
                typography="s2"
                to={paths.dashboard.simulate.environments.workspaceTab(
                  row.compositionId,
                  "runs",
                )}
                onClick={(event) => event.stopPropagation()}
              >
                Open environment runs
              </Link>
            )}
          <UnfinishedCallsFlag unfinished={row.unfinished} onOpen={open} />
          {row.adaptationJobId ? (
            <Box onClick={(event) => event.stopPropagation()}>
              <CancelBuildControl
                envId={row.adaptationJobId}
                preparingRun
                building={row.canCancel}
              />
            </Box>
          ) : (
            <StopRunControl
              executionId={row.executionId}
              stoppable={row.stoppable}
              liveViewEnabled={liveViewEnabled}
            />
          )}
        </Stack>
      </TableCell>
      <NumCell value={row.scenarioCount ?? DASH} />
      <NumCell value={row.adaptationJobId ? DASH : row.trials ?? 1} />
      <NumCell value={row.tasks ?? DASH} />
      {scenarioCols && (
        <NumCell
          value={
            row.scenarioPassRate != null ? (
              <>
                {`${Math.round(row.scenarioPassRate)}%`}
                {row.scenarioCounts?.scored ? (
                  <Typography
                    component="span"
                    sx={{ typography: "s3", color: "text.secondary", ml: 0.5 }}
                  >
                    {`${row.scenarioCounts.passed ?? 0}/${row.scenarioCounts.scored}`}
                  </Typography>
                ) : null}
                <Change
                  delta={scenarioPassDelta}
                  unit=" pts"
                  vs={againstLabel}
                />
              </>
            ) : (
              DASH
            )
          }
          bold
        />
      )}

      <NumCell
        value={
          row.passRate != null ? (
            <>
              <span>{format(row.passRate, "percent")}</span>
              {row.passMeasured > 0 ? (
                <Typography
                  component="span"
                  sx={{ typography: "s3", color: "text.secondary", ml: 0.5 }}
                >
                  {`${row.passPassed ?? 0}/${row.passMeasured}`}
                </Typography>
              ) : null}
              <Change delta={callPassDelta} unit=" pts" vs={againstLabel} />
            </>
          ) : row.status === "no_score" ? (
            STATUS_META.no_score.label
          ) : (
            DASH
          )
        }
        bold
      />
      {scenarioCols && (
        <NumCell
          value={
            row.scenarioCounts ? (
              <>
                {row.scenarioCounts.flaky ?? 0}
                <Change
                  // A run that scored nothing has no flaky count to compare.
                  delta={flakyDelta}
                  higherIsBetter={false}
                  vs={againstLabel}
                />
              </>
            ) : (
              DASH
            )
          }
          muted={!row.scenarioCounts?.flaky}
        />
      )}
      <NumCell
        value={row.durationS != null ? formatDuration(row.durationS) : DASH}
      />
      <NumCell
        value={formattedTokens ?? DASH}
        muted={formattedTokens == null}
      />
      <NumCell
        value={
          costCredits != null ? (
            costTip ? (
              <CustomTooltip show title={costTip} placement="top" arrow>
                <Box component="span" sx={{ cursor: "default" }}>
                  {formatRunCreditsWithUnit(costCredits)}
                </Box>
              </CustomTooltip>
            ) : (
              formatRunCreditsWithUnit(costCredits)
            )
          ) : (
            DASH
          )
        }
        muted={costCredits == null}
      />
      {evals.map((e) => {
        const v = row.scores?.[e.id];
        return (
          <NumCell
            key={e.id}
            value={v == null ? DASH : `${Math.round(v)}%`}
            muted={v == null}
          />
        );
      })}
    </TableRow>
  );
}

SummaryRow.propTypes = {
  row: PropTypes.object.isRequired,
  against: PropTypes.object,
  isBaseline: PropTypes.bool,
  evals: PropTypes.array.isRequired,
  onOpenRun: PropTypes.func,
  scenarioCols: PropTypes.bool,
  selected: PropTypes.bool,
  selectable: PropTypes.bool,
  onToggleSelect: PropTypes.func,
  liveViewEnabled: PropTypes.bool,
};

function NumCell({ value, bold, muted }) {
  return (
    <TableCell
      align="right"
      sx={{
        typography: "s2",
        fontWeight: bold ? "fontWeightSemiBold" : "fontWeightMedium",
        color: muted ? "text.subtitle" : "text.primary",
        fontVariantNumeric: "tabular-nums",
      }}
    >
      {value}
    </TableCell>
  );
}

NumCell.propTypes = {
  value: PropTypes.node,
  bold: PropTypes.bool,
  muted: PropTypes.bool,
};
