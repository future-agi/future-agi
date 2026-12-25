import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Skeleton, Stack, Tooltip, Typography } from "@mui/material";
import EmptyState from "src/components/empty-state";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import {
  pinnedEdgeSx,
  pinnedLeftSx,
} from "../../runs/detail/trace/traceTable.constants";
import { RL_COMPARE_COPY, pct } from "../rl.constants";

const COPY = RL_COMPARE_COPY;
const RUN_W = 132;
const NAME_W = 240;
const PINNED_PR = 6;
const GAP = 12;
const EDGE = 16;
const bar = { bgcolor: "divider" };
const nameOf = (run) => run.name ?? run.id;
const line = { borderBottom: "1px solid", borderColor: "divider" };
// 9px around the 18px line, plus the two lines: a 38px header row, as the design.
const HEAD_PY = "9px";
const ROW_PY = "10px";
const headSx = {
  typography: "s2",
  fontWeight: "fontWeightMedium",
  color: "text.secondary",
};

const gridOf = (count) => ({
  display: "grid",
  gridTemplateColumns: `minmax(${EDGE + NAME_W + PINNED_PR}px, 1fr) repeat(${count}, ${RUN_W}px)`,
  columnGap: `${GAP}px`,
  alignItems: "center",
  pr: `${EDGE}px`,
  minWidth: "min-content",
});
const fitWidth = (count) =>
  EDGE + NAME_W + PINNED_PR + count * (GAP + RUN_W) + EDGE;

const SCROLLER_SX = {
  overflowX: "auto",
  scrollbarWidth: "auto",
  scrollbarColor: "auto",
};

const pinnedNameSx = (count, py) => ({
  ...pinnedLeftSx,
  zIndex: 1,
  alignSelf: "stretch",
  display: "flex",
  alignItems: "center",
  minWidth: 0,
  py,
  my: `calc(-1 * ${py})`,
  pl: `${EDGE}px`,
  [`@container rl-compare (max-width: ${fitWidth(count) - 1}px)`]: {
    ...pinnedEdgeSx,
    pr: `${PINNED_PR}px`,
  },
});

const Mark = ({ change, sx }) => (
  <Box
    component="span"
    sx={{
      typography: "s3",
      fontWeight: "fontWeightSemiBold",
      fontVariantNumeric: "tabular-nums",
      color: change > 0 ? "status.success.fg" : "status.danger.fg",
      ...sx,
    }}
  >
    {`${change > 0 ? "▲" : "▼"}${Math.abs(change)}`}
  </Box>
);
Mark.propTypes = { change: PropTypes.number.isRequired, sx: PropTypes.object };

function RunHead({ run, ups, downs, base }) {
  return (
    <Stack direction="row" alignItems="center" spacing={0.75} minWidth={0}>
      <OverflowTooltip title={nameOf(run)}>
        <Typography
          noWrap
          sx={{
            typography: "s2",
            fontWeight: "fontWeightMedium",
            color: "text.secondary",
            minWidth: 0,
          }}
        >
          {nameOf(run)}
        </Typography>
      </OverflowTooltip>
      {ups > 0 && (
        <Tooltip arrow title={COPY.better(ups, nameOf(base))}>
          <Box component="span" sx={{ flexShrink: 0 }}>
            <Mark change={ups} />
          </Box>
        </Tooltip>
      )}
      {downs > 0 && (
        <Tooltip arrow title={COPY.worse(downs, nameOf(base))}>
          <Box component="span" sx={{ flexShrink: 0 }}>
            <Mark change={-downs} />
          </Box>
        </Tooltip>
      )}
    </Stack>
  );
}
RunHead.propTypes = {
  run: PropTypes.object.isRequired,
  ups: PropTypes.number.isRequired,
  downs: PropTypes.number.isRequired,
  base: PropTypes.object.isRequired,
};

// Search, then a row per scenario with a cell per run. compare/ counts better and worse
// for the latest run against the baseline only, so only that column carries ▲/▼.
export default function RlCompareTable({
  runs,
  counts,
  comparable = true,
  scenarios,
}) {
  const [query, setQuery] = useState("");
  const base = runs[0];
  const latest = runs.length - 1;
  const grid = gridOf(runs.length);
  const needle = query.trim().toLowerCase();
  const shown = needle
    ? scenarios.filter((row) => row.name.toLowerCase().includes(needle))
    : scenarios;
  const changed = counts.better + counts.worse;
  const changedLine = [
    comparable && COPY.changedVs(changed, nameOf(base)),
    shown.length !== scenarios.length && COPY.showing(shown.length),
  ]
    .filter(Boolean)
    .join(" · ");

  return (
    <Box>
      <Stack
        direction="row"
        alignItems="center"
        spacing={2}
        sx={{ px: 2.5, py: 1.25 }}
      >
        <FormSearchField
          searchQuery={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder={COPY.search}
          inputProps={{ "aria-label": COPY.search }}
          sx={{ width: 280, flexShrink: 0 }}
        />
        <OverflowTooltip title={changedLine}>
          <Typography
            noWrap
            sx={{
              flex: 1,
              minWidth: 0,
              textAlign: "right",
              typography: "s2",
              color: "text.secondary",
            }}
          >
            {changedLine}
          </Typography>
        </OverflowTooltip>
      </Stack>

      {/* Its own scroll frame, so many runs beside the chat never scroll the page. */}
      <Box sx={SCROLLER_SX}>
        <Box
          sx={{
            ...grid,
            ...line,
            borderTop: "1px solid",
            borderTopColor: "divider",
            py: HEAD_PY,
          }}
        >
          <Box sx={pinnedNameSx(runs.length, HEAD_PY)}>
            <Typography sx={headSx}>{COPY.scenario}</Typography>
          </Box>
          {runs.map((run, at) => (
            <RunHead
              key={run.id}
              run={run}
              base={base}
              ups={at === latest ? counts.better : 0}
              downs={at === latest ? counts.worse : 0}
            />
          ))}
        </Box>
        {shown.length === 0 && scenarios.length > 0 && (
          <EmptyState
            variant="no-results"
            icon="solar:filter-linear"
            title={COPY.noMatch}
            description={COPY.noMatchBody}
          />
        )}
        {scenarios.length === 0 ? (
          <Typography
            sx={{
              typography: "s2",
              color: "text.tertiary",
              textAlign: "center",
              py: 3,
            }}
          >
            {COPY.empty}
          </Typography>
        ) : (
          shown.map((row) => (
            <Box
              key={row.scenarioKey}
              data-testid="rl-compare-row"
              sx={{
                ...grid,
                ...line,
                py: ROW_PY,
                "&:last-of-type": { borderBottom: 0 },
              }}
            >
              <Box sx={pinnedNameSx(runs.length, ROW_PY)}>
                <OverflowTooltip title={row.name}>
                  <Typography
                    noWrap
                    sx={{ typography: "s2", fontWeight: "fontWeightSemiBold" }}
                  >
                    {row.name}
                  </Typography>
                </OverflowTooltip>
              </Box>
              {runs.map((run, at) => (
                <Typography
                  key={run.id}
                  noWrap
                  sx={{
                    typography: "s2",
                    fontVariantNumeric: "tabular-nums",
                    color:
                      row.rates[at] == null ? "text.tertiary" : "text.primary",
                  }}
                >
                  {pct(row.rates[at])}
                </Typography>
              ))}
            </Box>
          ))
        )}
      </Box>
    </Box>
  );
}

RlCompareTable.propTypes = {
  runs: PropTypes.array.isRequired,
  // Scenarios better and worse in the latest run than in the baseline.
  counts: PropTypes.shape({
    better: PropTypes.number.isRequired,
    worse: PropTypes.number.isRequired,
  }).isRequired,
  comparable: PropTypes.bool,
  scenarios: PropTypes.arrayOf(
    PropTypes.shape({
      scenarioKey: PropTypes.string.isRequired,
      name: PropTypes.string.isRequired,
      rates: PropTypes.array.isRequired,
    }),
  ).isRequired,
};

export function RlCompareTableSkeleton({ runs = 2, rows = 6 }) {
  const grid = gridOf(runs);
  const cells = Array.from({ length: runs }, (_, at) => at);
  return (
    <Box data-testid="rl-compare-table-skeleton">
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        spacing={2}
        sx={{ px: 2.5, py: 1.25 }}
      >
        <Skeleton variant="rounded" width={280} height={28} sx={bar} />
        <Typography sx={{ typography: "s2" }}>
          <Skeleton variant="text" width={160} sx={bar} />
        </Typography>
      </Stack>
      <Box sx={SCROLLER_SX}>
        <Box
          sx={{
            ...grid,
            ...line,
            borderTop: "1px solid",
            borderTopColor: "divider",
            py: HEAD_PY,
          }}
        >
          <Box sx={pinnedNameSx(runs, HEAD_PY)}>
            <Typography sx={headSx}>{COPY.scenario}</Typography>
          </Box>
          {cells.map((at) => (
            <Typography key={at} sx={headSx}>
              <Skeleton variant="text" width={72} sx={bar} />
            </Typography>
          ))}
        </Box>
        {Array.from({ length: rows }, (_, index) => (
          <Box
            key={index}
            sx={{
              ...grid,
              ...line,
              py: ROW_PY,
              "&:last-of-type": { borderBottom: 0 },
            }}
          >
            <Box sx={pinnedNameSx(runs, ROW_PY)}>
              <Typography sx={{ typography: "s2" }}>
                <Skeleton variant="text" width={220} sx={bar} />
              </Typography>
            </Box>
            {cells.map((at) => (
              <Typography key={at} sx={{ typography: "s2" }}>
                <Skeleton variant="text" width={40} sx={bar} />
              </Typography>
            ))}
          </Box>
        ))}
      </Box>
    </Box>
  );
}
RlCompareTableSkeleton.propTypes = {
  runs: PropTypes.number,
  rows: PropTypes.number,
};
