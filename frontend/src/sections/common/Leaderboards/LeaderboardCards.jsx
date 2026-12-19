// Phone board (< 640px): one ranked card per run, no sideways table.
import React, { useState } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Box, Chip, Link, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import TagChips from "src/sections/common/Tags/TagChips";
import { BestMark, NoDataChip, RankBadge, ScoreBar } from "./BoardParts";
import LeaderboardSortSheet from "./LeaderboardSortSheet";
import { emptyBoardSentence } from "./emptyReason";
import { columnStats } from "./boardStats";
import {
  PHONE_FAB_CLEAR,
  isCustomView,
  orderRowsByView,
  orderWords,
} from "./leaderboardModel";
import { experimentHref, runLinkClick } from "./runHref";
import {
  barFraction,
  bestValue,
  columnValueFormatter,
  metricTitle,
  splitRunName,
} from "./metricDisplay";

function RunCard({
  r,
  onOpenRun,
  ordered,
  stats,
  formats,
  sortKey,
  tagsByName,
  muted,
}) {
  const { model, prompt } = splitRunName(r.name);
  return (
    <Box
      data-testid={muted ? "leaderboard-card-unranked" : "leaderboard-card"}
      data-run-id={r.run_id}
      sx={{
        border: 1,
        borderColor: "divider",
        borderRadius: 1,
        p: 1.5,
        opacity: muted ? 0.7 : 1,
      }}
    >
      <Stack direction="row" gap={1.5} alignItems="flex-start">
        <Box sx={{ minWidth: 28, pt: 0.25 }}>
          <RankBadge rank={r.rank} hash />
        </Box>
        <Box sx={{ minWidth: 0, flex: 1 }}>
          <Link
            component={RouterLink}
            to={experimentHref(r)}
            onClick={runLinkClick(onOpenRun, r)}
            underline="hover"
            typography="m1"
            sx={{
              color: "text.link",
              fontWeight: 600,
              overflowWrap: "anywhere",
            }}
          >
            {model || r.name}
          </Link>
          {prompt && (
            <Typography typography="s3" color="text.secondary" noWrap>
              {prompt}
            </Typography>
          )}
          <TagChips
            tags={(r.tags ?? []).map(
              (n) => tagsByName?.[n] ?? { id: n, name: n },
            )}
            max={3}
          />
        </Box>
      </Stack>
      <Stack gap={1} sx={{ mt: 1.25, pr: PHONE_FAB_CLEAR }}>
        {ordered.map((c) => {
          const v = r.values?.[c.key];
          const sorted = c.key === sortKey;
          const best =
            !muted &&
            Number.isFinite(v) &&
            v === bestValue(c, stats[c.key]?.values);
          return (
            <Box
              key={c.key}
              data-col={c.key}
              data-sorted={sorted ? "true" : undefined}
              sx={{
                // Every row carries the same inset, so the text lines up and
                // the ranking band bleeds evenly past it.
                mx: -0.75,
                px: 0.75,
                py: 0.5,
                borderRadius: 0.5,
                bgcolor: sorted ? "action.selected" : "transparent",
              }}
            >
              <Stack direction="row" justifyContent="space-between" gap={1}>
                <Typography
                  typography="s3"
                  color={sorted ? "text.primary" : "text.secondary"}
                >
                  {metricTitle(c)}
                </Typography>
                <Stack direction="row" alignItems="center" gap={0.75}>
                  {best && <BestMark size={14} />}
                  <Typography
                    typography="s1"
                    sx={{
                      fontVariantNumeric: "tabular-nums",
                      fontWeight: sorted || best ? 600 : 400,
                    }}
                  >
                    {Number.isFinite(v) ? (
                      formats[c.key](v)
                    ) : (
                      <NoDataChip def={c} />
                    )}
                  </Typography>
                </Stack>
              </Stack>
              <ScoreBar
                fraction={barFraction(c, v, stats[c.key]?.values)}
                strong={sorted}
                sx={{ mt: 0.5 }}
              />
            </Box>
          );
        })}
      </Stack>
    </Box>
  );
}
RunCard.propTypes = {
  onOpenRun: PropTypes.func,
  r: PropTypes.object.isRequired,
  ordered: PropTypes.array.isRequired,
  stats: PropTypes.object.isRequired,
  formats: PropTypes.object.isRequired,
  sortKey: PropTypes.string,
  tagsByName: PropTypes.object,
  muted: PropTypes.bool,
};

export default function LeaderboardCards({
  board,
  tagsByName,
  view,
  onView,
  onOpenRun,
}) {
  const { columns = [], rows = [], unranked = [], definition } = board;
  // `view` is the display sort; the ranking metric is the definition's.
  const ranking = definition?.sort ?? {};
  const sort = view ?? ranking;
  // Sorted by another order than the ranking: the card numbers still rank by
  // the ranking metric, so the key says so and Reset sort brings it back.
  const custom = isCustomView(view, ranking);
  const [sheet, setSheet] = useState(false);
  const sortCol = columns.find((c) => c.key === sort.column);
  const rankCol = columns.find((c) => c.key === ranking.column);
  const ordered = sortCol
    ? [sortCol, ...columns.filter((c) => c.key !== sortCol.key)]
    : columns;
  const stats = columnStats(columns, rows);
  // One unit per column, over every card it shows (ranked and unranked).
  const formats = Object.fromEntries(
    columns.map((c) => [
      c.key,
      columnValueFormatter(
        c,
        [...rows, ...unranked].map((r) => r.values?.[c.key]),
      ),
    ]),
  );
  const shownRows = orderRowsByView(rows, sort);
  return (
    <Stack gap={1.5} data-testid="leaderboard-cards">
      {sortCol && (
        <Box
          // Not pinned: a pinned bar covered the second card's title.
          sx={{ py: 0.75 }}
        >
          <Stack direction="row" alignItems="center" gap={1} flexWrap="wrap">
            <Chip
              clickable
              data-testid="leaderboard-sort-chip"
              label={`Sorted by ${metricTitle(sortCol)}, ${orderWords(sortCol, sort.dir)}`}
              onClick={() => setSheet(true)}
              onDelete={() => setSheet(true)}
              deleteIcon={
                <Iconify icon="solar:alt-arrow-down-linear" width={16} />
              }
              sx={{ maxWidth: 1 }}
            />
            {custom && (
              <Chip
                clickable
                variant="outlined"
                label="Reset sort"
                data-testid="leaderboard-sort-reset"
                onClick={() => onView?.(null)}
              />
            )}
          </Stack>
          {rankCol && (
            <Typography
              typography="s3"
              color="text.secondary"
              display="block"
              data-testid="leaderboard-rank-key"
              sx={{ mt: 0.75 }}
            >
              {`# is rank by ${metricTitle(rankCol)}`}
            </Typography>
          )}
        </Box>
      )}
      {shownRows.map((r) => (
        <RunCard
          onOpenRun={onOpenRun}
          key={r.run_id}
          r={r}
          ordered={ordered}
          stats={stats}
          formats={formats}
          sortKey={sort.column}
          tagsByName={tagsByName}
        />
      ))}
      {unranked.length > 0 && (
        <Typography
          typography="s3"
          color="text.secondary"
          data-testid="leaderboard-unranked-divider"
          sx={{
            py: 0.75,
            borderTop: 1,
            borderBottom: 1,
            borderColor: "divider",
            textAlign: "center",
          }}
        >
          {`No ${rankCol ? metricTitle(rankCol) : "value"} data (${unranked.length})`}
        </Typography>
      )}
      {unranked.map((r) => (
        <RunCard
          onOpenRun={onOpenRun}
          key={r.run_id}
          r={r}
          ordered={ordered}
          stats={stats}
          formats={formats}
          sortKey={sort.column}
          tagsByName={tagsByName}
          muted
        />
      ))}
      {!rows.length && !unranked.length && (
        <Typography
          typography="s1"
          color="text.secondary"
          sx={{ py: 2 }}
          data-testid="leaderboard-empty"
        >
          {emptyBoardSentence(board.empty_reason)}
        </Typography>
      )}
      <LeaderboardSortSheet
        open={sheet}
        onClose={() => setSheet(false)}
        columns={columns}
        sort={sort}
        onSort={onView}
      />
    </Stack>
  );
}

LeaderboardCards.propTypes = {
  board: PropTypes.object.isRequired,
  tagsByName: PropTypes.object,
  view: PropTypes.object,
  onView: PropTypes.func,
  onOpenRun: PropTypes.func,
};
