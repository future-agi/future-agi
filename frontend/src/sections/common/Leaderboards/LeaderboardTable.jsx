// W5-5 (W5-SCOPE §7 C2): one leaderboard's ranked rows. Every number is the
// server's (R1 aggregates through the leaderboard rule); this only formats.
import React, { useState } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink, useSearchParams } from "react-router-dom";
import { visuallyHidden } from "@mui/utils";
import {
  Box,
  Button,
  Checkbox,
  Link,
  Menu,
  MenuItem,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TableSortLabel,
  Tooltip,
  Typography,
} from "@mui/material";
import { BestMark, NoDataChip, RankBadge, ScoreBar } from "./BoardParts";
import { columnStats } from "./boardStats";
import {
  barFraction,
  bestDir,
  bestValue,
  columnCaption,
  columnValueFormatter,
  metricTitle,
  splitRunName,
} from "./metricDisplay";
import TagChips from "src/sections/common/Tags/TagChips";
import LeaderboardCards from "./LeaderboardCards";
import useIsPhone from "./useIsPhone";
import { emptyBoardSentence } from "./emptyReason";
import {
  canCompareRuns,
  compareRunsHref,
  experimentHref,
  runLinkClick,
  runTip,
} from "./runHref";
import {
  isCustomView,
  orderRowsByView,
  orderWords,
  VIEW_DIR_PARAM,
  VIEW_SORT_PARAM,
  viewFromParams,
} from "./leaderboardModel";

/** One score: formatted by its column, a thin bar, the best one bold. */
function MetricCell({ def, value, n, stats, format, ranked }) {
  const best =
    ranked && value != null && value === bestValue(def, stats.values);
  const oddN = n != null && stats.commonN != null && n !== stats.commonN;
  return (
    <TableCell
      align="right"
      data-col={def.key}
      data-best={best ? "true" : undefined}
    >
      {Number.isFinite(value) ? (
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="flex-end"
          gap={0.75}
        >
          {best && <BestMark />}
          <Typography
            variant="body2"
            sx={{
              fontVariantNumeric: "tabular-nums",
              fontWeight: best ? 700 : 400,
            }}
          >
            {format(value)}
          </Typography>
        </Stack>
      ) : (
        <NoDataChip def={def} />
      )}
      <ScoreBar
        fraction={barFraction(def, value, stats.values)}
        sx={{ mt: 0.25, ml: "auto", width: 56 }}
      />
      {oddN && (
        <Typography
          typography="s3"
          display="block"
          data-testid="leaderboard-cell-n"
          sx={{ color: "warning.main" }}
        >
          {`n = ${n}`}
        </Typography>
      )}
    </TableCell>
  );
}
MetricCell.propTypes = {
  def: PropTypes.object.isRequired,
  value: PropTypes.number,
  n: PropTypes.number,
  stats: PropTypes.object.isRequired,
  format: PropTypes.func.isRequired,
  ranked: PropTypes.bool,
};

function BoardRow({
  r,
  columns,
  tagsByName,
  stats,
  formats,
  onOpenRun,
  testId,
  showDataset,
  muted = false,
  selected = false,
  selectionFull = false,
  incompatible = false,
  onToggleSelectRun,
  otherRuns,
  compareMetric,
  compareFrom,
}) {
  const { model, prompt } = splitRunName(r.name);
  const [compareAnchor, setCompareAnchor] = useState(null);
  return (
    <TableRow
      key={r.run_id}
      data-testid={testId}
      data-run-id={r.run_id}
      hover
      sx={{
        height: 40,
        "& > td": { py: 0 },
        ...(muted ? { opacity: 0.7 } : {}),
      }}
    >
      <TableCell>
        <RankBadge rank={r.rank} />
      </TableCell>
      <TableCell>
        <Stack direction="row" alignItems="center" gap={0.75} flexWrap="wrap">
          {!muted && onToggleSelectRun && (
            <Tooltip
              title={
                incompatible
                  ? "Only runs from the same dataset can be compared side-by-side"
                  : ""
              }
              disableHoverListener={!incompatible}
            >
              <span>
                <Checkbox
                  size="small"
                  checked={Boolean(selected)}
                  disabled={
                    !selected && (Boolean(selectionFull) || Boolean(incompatible))
                  }
                  onChange={() => onToggleSelectRun(r.run_id)}
                  inputProps={{
                    "aria-label": `Select ${model || r.name} for comparison`,
                  }}
                  data-testid={`leaderboard-select-${r.run_id}`}
                  data-incompatible={incompatible ? "true" : undefined}
                  sx={{ p: 0.25 }}
                />
              </span>
            </Tooltip>
          )}
          <Tooltip title={runTip(r)} describeChild>
            <Link
              component={RouterLink}
              to={experimentHref(r)}
              onClick={runLinkClick(onOpenRun, r)}
              underline="hover"
              typography="s1"
              sx={{ color: "text.link", fontWeight: 600 }}
            >
              {model || r.name}
            </Link>
          </Tooltip>
          {!muted && (otherRuns ?? []).length > 0 && (
            <>
              <Button
                size="small"
                variant="text"
                data-testid={`leaderboard-compare-row-${r.run_id}`}
                onClick={(e) => setCompareAnchor(e.currentTarget)}
                sx={{ minWidth: 0, px: 0.5, py: 0, typography: "s3" }}
              >
                Compare
              </Button>
              <Menu
                anchorEl={compareAnchor}
                open={Boolean(compareAnchor)}
                onClose={() => setCompareAnchor(null)}
              >
                {otherRuns.map((peer) => {
                  const href = compareRunsHref(r, peer, {
                    metric: compareMetric,
                    from: compareFrom,
                  });
                  return (
                    <MenuItem
                      key={peer.run_id}
                      component={RouterLink}
                      to={href || "#"}
                      onClick={() => setCompareAnchor(null)}
                      data-testid={`leaderboard-compare-target-${r.run_id}-${peer.run_id}`}
                    >
                      {`vs ${peer.name || peer.label}`}
                    </MenuItem>
                  );
                })}
              </Menu>
            </>
          )}
          <TagChips
            tags={(r.tags ?? []).map(
              (n) => tagsByName?.[n] ?? { id: n, name: n },
            )}
            max={3}
          />
        </Stack>
        {prompt && (
          <Typography typography="s3" color="text.secondary" display="block">
            {prompt}
          </Typography>
        )}
        {r.experiment_name && (
          <Typography typography="s3" color="text.secondary" display="block">
            {r.experiment_name}
          </Typography>
        )}
      </TableCell>
      {showDataset && (
        <TableCell>
          <Typography variant="body2">{r.dataset}</Typography>
        </TableCell>
      )}
      {columns.map((c) => (
        <MetricCell
          key={c.key}
          def={c}
          value={r.values?.[c.key]}
          n={r.n?.[c.key]}
          stats={stats[c.key]}
          format={formats[c.key]}
          ranked={!muted}
        />
      ))}
    </TableRow>
  );
}

BoardRow.propTypes = {
  r: PropTypes.object.isRequired,
  columns: PropTypes.array.isRequired,
  stats: PropTypes.object.isRequired,
  formats: PropTypes.object.isRequired,
  onOpenRun: PropTypes.func,
  tagsByName: PropTypes.object,
  testId: PropTypes.string.isRequired,
  showDataset: PropTypes.bool,
  muted: PropTypes.bool,
  selected: PropTypes.bool,
  selectionFull: PropTypes.bool,
  incompatible: PropTypes.bool,
  onToggleSelectRun: PropTypes.func,
  otherRuns: PropTypes.array,
  compareMetric: PropTypes.string,
  compareFrom: PropTypes.string,
};

export default function LeaderboardTable({
  board,
  tagsByName,
  onOpenRun,
  selectedRunIds = [],
  onToggleSelectRun,
  compareFrom,
}) {
  const { columns = [], rows = [], unranked = [], definition } = board;
  const phone = useIsPhone();
  // A column sort only reorders the rows on screen. Ranks, the medal and the
  // leader come from the board's ranking metric (`definition.sort`, changed
  // only by Edit), so sorting never re-ranks the board. The display sort
  // lives in the URL (`?sort=<column>&dir=<asc|desc>`), so a reload or a
  // shared link keeps it.
  const ranking = definition?.sort ?? {};
  const [params, setParams] = useSearchParams();
  const view = viewFromParams(columns, params);
  const urlCol = view ? columns.find((c) => c.key === view.column) : null;
  const setView = (next) =>
    setParams(
      (prev) => {
        const q = new URLSearchParams(prev);
        if (
          !next ||
          (next.column === ranking.column && next.dir === ranking.dir)
        ) {
          q.delete(VIEW_SORT_PARAM);
          q.delete(VIEW_DIR_PARAM);
        } else {
          q.set(VIEW_SORT_PARAM, next.column);
          q.set(VIEW_DIR_PARAM, next.dir);
        }
        return q;
      },
      { replace: true },
    );
  if (phone)
    return (
      <LeaderboardCards
        board={board}
        tagsByName={tagsByName}
        view={view}
        onView={setView}
        onOpenRun={onOpenRun}
        selectedRunIds={selectedRunIds}
        onToggleSelectRun={onToggleSelectRun}
        compareFrom={compareFrom}
      />
    );
  const sort = view ?? ranking;
  const shownRows = orderRowsByView(rows, view);
  const showDataset = (board.datasets?.length ?? 0) > 1;
  const span = 2 + (showDataset ? 1 : 0) + columns.length;
  const stats = columnStats(columns, rows);
  // One unit per column, over every row it shows (ranked and unranked).
  const formats = Object.fromEntries(
    columns.map((c) => [
      c.key,
      columnValueFormatter(
        c,
        [...rows, ...unranked].map((r) => r.values?.[c.key]),
      ),
    ]),
  );
  const sortCol = columns.find((c) => c.key === ranking.column);
  // Sorted by another order than the ranking: say so, say what # still
  // means, and offer the way back.
  const sortLine = isCustomView(view, ranking) && urlCol && (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      gap={0.5}
      data-testid="leaderboard-sort-line"
      sx={{ mb: -1 }}
    >
      <Typography typography="s3" color="text.secondary">
        {[
          `Sorted by ${metricTitle(urlCol)}, ${orderWords(urlCol, view.dir)}`,
          sortCol ? `# is rank by ${metricTitle(sortCol)}` : null,
        ]
          .filter(Boolean)
          .join(" · ")}
        {" · "}
      </Typography>
      <Button
        size="small"
        variant="text"
        onClick={() => setView(null)}
        data-testid="leaderboard-sort-reset"
        sx={{ minWidth: 0, p: 0, typography: "s3" }}
      >
        Reset sort
      </Button>
    </Stack>
  );
  return (
    <>
      {sortLine}
      <Box
        data-testid="leaderboard-table-frame"
        sx={{
          overflowX: "auto",
          // The board page is capped and centred, so the table fills it; a wide
          // one scrolls inside the frame.
          width: 1,
          maxWidth: 1,
          minWidth: { md: 640 },
          border: 1,
          borderColor: "divider",
          borderRadius: 1,
        }}
      >
        <Table
          size="small"
          data-testid="leaderboard-table"
          sx={{ width: "auto", minWidth: "100%" }}
        >
          <TableHead>
            <TableRow>
              <TableCell sx={{ width: 48 }}>#</TableCell>
              <TableCell>Run</TableCell>
              {showDataset && <TableCell>Dataset</TableCell>}
              {columns.map((c) => (
                <TableCell
                  key={c.key}
                  align="right"
                  sortDirection={sort.column === c.key ? sort.dir : false}
                >
                  <TableSortLabel
                    active={sort.column === c.key}
                    direction={sort.column === c.key ? sort.dir : bestDir(c)}
                    data-testid="leaderboard-sort-header"
                    data-column={c.key}
                    sx={{ flexDirection: "row" }}
                    onClick={() =>
                      setView({
                        column: c.key,
                        dir:
                          sort.column === c.key
                            ? sort.dir === "desc"
                              ? "asc"
                              : "desc"
                            : bestDir(c),
                      })
                    }
                  >
                    {metricTitle(c)}
                    {sort.column === c.key && (
                      <Box component="span" sx={visuallyHidden}>
                        {`, ${orderWords(c, sort.dir)}`}
                      </Box>
                    )}
                  </TableSortLabel>
                  {stats[c.key].sameN && (
                    <Typography
                      typography="s3"
                      color="text.tertiary"
                      display="block"
                      data-testid="leaderboard-header-n"
                    >
                      {`n = ${stats[c.key].commonN}`}
                    </Typography>
                  )}
                  {columnCaption(c) && (
                    <Typography
                      typography="s3"
                      color="text.tertiary"
                      display="block"
                      data-testid="leaderboard-direction-hint"
                    >
                      {columnCaption(c)}
                    </Typography>
                  )}
                </TableCell>
              ))}
            </TableRow>
          </TableHead>
          <TableBody>
            {shownRows.map((r) => (
              <BoardRow
                key={r.run_id}
                r={r}
                columns={columns}
                stats={stats}
                formats={formats}
                onOpenRun={onOpenRun}
                tagsByName={tagsByName}
                testId="leaderboard-row"
                showDataset={showDataset}
                selected={selectedRunIds.includes(r.run_id)}
                selectionFull={selectedRunIds.length >= 2}
                incompatible={
                  selectedRunIds.length === 1 &&
                  !selectedRunIds.includes(r.run_id) &&
                  !canCompareRuns(
                    shownRows.find((o) => o.run_id === selectedRunIds[0]),
                    r,
                  )
                }
                onToggleSelectRun={onToggleSelectRun}
                otherRuns={shownRows.filter((o) => canCompareRuns(r, o))}
                compareMetric={sort?.column}
                compareFrom={compareFrom}
              />
            ))}
            {unranked.length > 0 && (
              <TableRow>
                <TableCell
                  colSpan={span}
                  sx={{ bgcolor: "action.hover", py: 0.75 }}
                >
                  <Typography variant="caption" color="text.secondary">
                    {`Not ranked · no ${sortCol ? metricTitle(sortCol) : "value"} data (${unranked.length})`}
                  </Typography>
                </TableCell>
              </TableRow>
            )}
            {unranked.map((r) => (
              <BoardRow
                key={r.run_id}
                r={r}
                columns={columns}
                stats={stats}
                formats={formats}
                onOpenRun={onOpenRun}
                tagsByName={tagsByName}
                testId="leaderboard-row-unranked"
                showDataset={showDataset}
                muted
              />
            ))}
            {!rows.length && !unranked.length && (
              <TableRow>
                <TableCell colSpan={span}>
                  <Typography
                    variant="body2"
                    color="text.secondary"
                    sx={{ py: 2 }}
                    data-testid="leaderboard-empty"
                  >
                    {emptyBoardSentence(board.empty_reason)}
                  </Typography>
                </TableCell>
              </TableRow>
            )}
          </TableBody>
        </Table>
      </Box>
    </>
  );
}

LeaderboardTable.propTypes = {
  board: PropTypes.object.isRequired,
  tagsByName: PropTypes.object,
  onOpenRun: PropTypes.func,
  selectedRunIds: PropTypes.arrayOf(PropTypes.string),
  onToggleSelectRun: PropTypes.func,
  compareFrom: PropTypes.string,
};
