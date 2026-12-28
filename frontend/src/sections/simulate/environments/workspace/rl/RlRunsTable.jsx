import PropTypes from "prop-types";
import { format } from "date-fns";
import { useTheme } from "@mui/material/styles";
import {
  Box,
  Checkbox,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import StatusBadge from "src/components/status-badge";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { fDateTime } from "src/utils/format-time";
import { neutralCheckboxSx } from "../runs/detail/trace/traceTable.constants";
import RlHeldOutCell from "./RlHeldOutCell";
import {
  LAST_ROW_OPEN,
  NUM_SX,
  RL_COMPARE_MAX,
  RL_HEADERS,
  RL_MIN_PAGE_SIZE,
  RL_RUNS_COPY,
  RL_RUNS_FRAME_SX,
  RL_TABLE_SX,
  RUN_NAME_CELL_SX,
  pct,
  rlCapSx,
  runTitle,
} from "./rl.constants";

const DASH = (
  <Box component="span" sx={{ color: "text.tertiary" }}>
    —
  </Box>
);

export function RlRunsHead() {
  return (
    <TableHead>
      <TableRow>
        <TableCell padding="checkbox" sx={{ width: 36 }} />
        {RL_HEADERS.map(({ label, tip, sx }) => (
          <TableCell key={label} sx={sx}>
            {tip ? (
              <Tooltip arrow title={tip}>
                <Box component="span">{label}</Box>
              </Tooltip>
            ) : (
              label
            )}
          </TableCell>
        ))}
      </TableRow>
    </TableHead>
  );
}

function Sparkline({ series, width = 64, height = 16 }) {
  const theme = useTheme();
  if (series.length < 2) return DASH;
  const step = (width - 2) / (series.length - 1);
  const d = series
    .map(
      (rate, index) =>
        `${index ? "L" : "M"}${(1 + index * step).toFixed(1)},${(1 + (1 - rate) * (height - 2)).toFixed(1)}`,
    )
    .join(" ");
  return (
    <svg
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label="Pass rate trend"
      style={{ display: "block" }}
    >
      <path
        d={d}
        fill="none"
        stroke={theme.palette.text.secondary}
        strokeWidth="1.4"
        strokeLinejoin="round"
        strokeLinecap="round"
      />
    </svg>
  );
}
Sparkline.propTypes = {
  series: PropTypes.arrayOf(PropTypes.number).isRequired,
  width: PropTypes.number,
  height: PropTypes.number,
};

// A run's name, then what it trains (or the untagged hint) on a line below in small type;
// also in Earlier locks. Two lines, so neither cuts the other short; each still ends in "…" alone.
export function RlRunName({ name, detail }) {
  return (
    <Stack sx={{ minWidth: 0 }}>
      <OverflowTooltip title={name}>
        <Typography
          noWrap
          sx={{
            typography: "s2",
            color: "text.primary",
            fontWeight: "fontWeightSemiBold",
          }}
        >
          {name}
        </Typography>
      </OverflowTooltip>
      {detail && (
        <OverflowTooltip title={detail}>
          <Typography noWrap sx={{ typography: "s3", color: "text.tertiary" }}>
            {detail}
          </Typography>
        </OverflowTooltip>
      )}
    </Stack>
  );
}
RlRunName.propTypes = {
  name: PropTypes.string.isRequired,
  detail: PropTypes.string,
};

const count = (value) => (value == null ? DASH : value.toLocaleString());

// No price on this stack: said so, never 0.
const credits = (value) =>
  value == null ? (
    <Box component="span" sx={{ color: "text.tertiary" }}>
      {RL_RUNS_COPY.notPriced}
    </Box>
  ) : (
    value.toLocaleString()
  );

// The passed/scored fraction is capped like the held-out cell's longest value, so big
// counts don't push Status past the frame beside the chat.
function Score({ score }) {
  if (!score || score.rate == null) return DASH;
  const fraction = `${score.passed.toLocaleString()}/${score.scored.toLocaleString()}`;
  return (
    <Box
      component="span"
      sx={{ display: "inline-flex", alignItems: "baseline", maxWidth: "100%" }}
    >
      <Box component="span" sx={{ color: "text.primary" }}>
        {pct(score.rate)}
      </Box>
      <OverflowTooltip title={fraction}>
        <Box
          component="span"
          sx={{
            ...rlCapSx(56),
            typography: "s3",
            color: "text.tertiary",
            ml: 0.75,
          }}
        >
          {fraction}
        </Box>
      </OverflowTooltip>
    </Box>
  );
}
Score.propTypes = { score: PropTypes.object };

// A run's state as a badge, here and on the RL training page.
export function RlRunStatus({ state }) {
  if (!state) return DASH;
  return <StatusBadge status={state} label={RL_RUNS_COPY.status[state]} />;
}
RlRunStatus.propTypes = { state: PropTypes.string };

export function RlPickCell({ name, checked, why, onToggle }) {
  return (
    <TableCell
      padding="checkbox"
      onClick={(event) => event.stopPropagation()}
      onKeyDown={(event) => event.stopPropagation()}
    >
      <Tooltip arrow title={why}>
        <span>
          <Checkbox
            size="small"
            checked={checked}
            disabled={Boolean(why)}
            onChange={onToggle}
            inputProps={{ "aria-label": RL_RUNS_COPY.selectRun(name) }}
            sx={{ p: 0.5, ...neutralCheckboxSx, opacity: why ? 0.35 : 1 }}
          />
        </span>
      </Tooltip>
    </TableCell>
  );
}
RlPickCell.propTypes = {
  name: PropTypes.string.isRequired,
  checked: PropTypes.bool.isRequired,
  why: PropTypes.string.isRequired,
  onToggle: PropTypes.func.isRequired,
};

// Beside a credits total some of whose attempts have no price yet; "Not priced" says enough alone.
export function RlCreditsPartial({ run, sx }) {
  if (!run.creditsPartial || run.credits == null) return null;
  return (
    <Tooltip arrow title={RL_RUNS_COPY.partialTip}>
      <Box
        component="span"
        sx={{
          typography: "s3",
          fontWeight: "fontWeightRegular",
          color: "text.secondary",
          ...sx,
        }}
      >
        {RL_RUNS_COPY.partial}
      </Box>
    </Tooltip>
  );
}
RlCreditsPartial.propTypes = {
  run: PropTypes.object.isRequired,
  sx: PropTypes.object,
};

// Training runs, newest first, as the runs read orders them; the untagged attempts are
// a row of their own, which the read puts first on page 1.
export default function RlRunsTable({
  data,
  page,
  pageSize,
  onPageChange,
  onPageSizeChange,
  pageBusy = false,
  selected,
  onToggle,
  onOpenRun,
}) {
  const { count: total, results } = data;
  const pickedKind = selected[0]?.trains;
  const paged = total > RL_MIN_PAGE_SIZE;

  const pickCell = (run) => {
    if (!run) return <TableCell padding="checkbox" />;
    const isPicked = selected.some((one) => one.id === run.id);
    let why = "";
    if (!isPicked && selected.length >= RL_COMPARE_MAX)
      why = RL_RUNS_COPY.compareMax;
    else if (!isPicked && Boolean(pickedKind) && run.trains !== pickedKind)
      why = RL_RUNS_COPY.otherKind;
    return (
      <RlPickCell
        name={run.name ?? run.id}
        checked={isPicked}
        why={why}
        onToggle={() => onToggle(run)}
      />
    );
  };

  const row = (run, { name, detail, pickable = true }) => {
    const open = onOpenRun ? () => onOpenRun(run.id) : undefined;
    return (
      <TableRow
        key={run.id}
        hover={Boolean(open)}
        onClick={open}
        onKeyDown={
          open
            ? (event) => {
                if (event.key === "Enter") open();
              }
            : undefined
        }
        tabIndex={open ? 0 : undefined}
        aria-label={open ? RL_RUNS_COPY.openRun(name) : undefined}
        sx={{ cursor: open ? "pointer" : "default" }}
      >
        {pickCell(pickable ? run : null)}
        <TableCell sx={RUN_NAME_CELL_SX}>
          <RlRunName name={name} detail={detail} />
        </TableCell>
        <TableCell>
          {run.startedAt ? (
            <Tooltip arrow title={fDateTime(run.startedAt)}>
              <Box component="span">
                {format(new Date(run.startedAt), "MMM d")}
              </Box>
            </Tooltip>
          ) : (
            DASH
          )}
        </TableCell>
        <TableCell sx={NUM_SX}>{count(run.attempts)}</TableCell>
        <TableCell sx={NUM_SX}>
          <Score score={run.trainingScore} />
        </TableCell>
        <TableCell>
          <RlHeldOutCell run={run} />
        </TableCell>
        <TableCell>
          <Sparkline series={run.trend} />
        </TableCell>
        <TableCell sx={NUM_SX}>{count(run.unscored)}</TableCell>
        <TableCell sx={NUM_SX}>
          {/* Before the total, so every total keeps the column's right edge. */}
          <RlCreditsPartial run={run} sx={{ mr: 0.75 }} />
          {credits(run.credits)}
        </TableCell>
        <TableCell>
          <RlRunStatus state={run.state} />
        </TableCell>
      </TableRow>
    );
  };

  const kindOf = (run) => RL_RUNS_COPY.kinds[run.trains];

  return (
    <Box>
      {/* Its own scroll frame, so a very narrow pane never scrolls the page sideways. */}
      <Box sx={RL_RUNS_FRAME_SX}>
        <Table
          size="small"
          sx={{ ...RL_TABLE_SX, ...(paged && LAST_ROW_OPEN) }}
        >
          <RlRunsHead />
          <TableBody>
            {results.map((run) =>
              run.kind === "untagged"
                ? row(run, {
                    name: runTitle(run),
                    detail: RL_RUNS_COPY.untaggedDetail,
                    pickable: false,
                  })
                : row(run, { name: runTitle(run), detail: kindOf(run) }),
            )}
          </TableBody>
        </Table>
      </Box>
      {paged && (
        <DataTablePagination
          page={page - 1}
          pageSize={pageSize}
          total={total}
          disabled={pageBusy}
          onPageChange={(next) => onPageChange(next + 1)}
          onPageSizeChange={onPageSizeChange}
        />
      )}
    </Box>
  );
}

RlRunsTable.propTypes = {
  data: PropTypes.shape({
    count: PropTypes.number.isRequired,
    results: PropTypes.arrayOf(
      PropTypes.shape({
        id: PropTypes.string.isRequired,
        kind: PropTypes.string,
        name: PropTypes.string,
        trains: PropTypes.string,
        startedAt: PropTypes.string,
      }),
    ).isRequired,
  }).isRequired,
  page: PropTypes.number.isRequired,
  pageSize: PropTypes.number.isRequired,
  onPageChange: PropTypes.func.isRequired,
  // Picks rows per page; the list goes back to page 1.
  onPageSizeChange: PropTypes.func.isRequired,
  pageBusy: PropTypes.bool,
  // Runs picked to compare, as {id, trains, startedAt}; one kind at a time.
  selected: PropTypes.arrayOf(
    PropTypes.shape({ id: PropTypes.string, trains: PropTypes.string }),
  ).isRequired,
  onToggle: PropTypes.func.isRequired,
  // Opens a run in place (the run view); rows aren't clickable without it.
  onOpenRun: PropTypes.func,
};
