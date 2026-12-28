import React from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, Link, Typography } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { useUrlState } from "src/routes/hooks/use-url-state";
import { dsRadius } from "src/theme/ds-tokens";
import { TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import { AGREEMENT_ID } from "./Agreement";
import {
  FOCUS_SX,
  MiniSpread,
  ScoreTypeIcon,
  TEXT_LINK_SX,
} from "./scoreParts";
import { CountedSince, text12 } from "./ScorePart";
import {
  SOURCE_LABELS,
  agoText,
  beforeText,
  changeCell,
  giversText,
  headline,
  itemsText,
  list,
  nobodyGave,
  plural,
  sortRows,
} from "./scoreText";

// Every score of the project, a row each: what it says, how the answers
// spread, what changed, who gave it and on how many they differ. A row opens
// its score, so to a screen reader this is a list of links and each says its
// row. The columns follow the width of the table, not of the window: beside an
// open menu a small laptop leaves too little for all of them, and when the last
// answer was given then stands under who gave it; narrower still, each row
// stacks. A table is no narrower than its columns, gaps and edges at their
// least.

const COMPACT = "@container scores (min-width: 760px)";
const FULL = "@container scores (min-width: 1000px)";
const COLUMNS = {
  compact:
    "minmax(110px, 1.1fr) minmax(120px, 1.3fr) 80px 96px 56px minmax(100px, 0.9fr) 112px",
  full: "minmax(140px, 1.1fr) minmax(150px, 1.3fr) 100px 112px 68px minmax(104px, 1fr) 98px 84px",
};
const TONES = {
  good: { color: "status.success.fg", fontWeight: 500 },
  bad: { color: "status.danger.fg", fontWeight: 500 },
  known: { color: "text.primary", fontWeight: 500 },
  quiet: { color: "text.tertiary" },
};
/** The columns of the table; what lies in it lines up with them. */
const GRID_SX = {
  [COMPACT]: {
    display: "grid",
    gridTemplateColumns: COLUMNS.compact,
    columnGap: 1.5,
  },
  [FULL]: { gridTemplateColumns: COLUMNS.full, columnGap: 2 },
};
const ROW_SX = {
  display: "grid",
  alignItems: "center",
  gridTemplateColumns: "minmax(0, 1fr) auto",
  columnGap: 1.5,
  rowGap: 0.25,
  px: 1.5,
  [COMPACT]: {
    gridColumn: "1 / -1",
    gridRow: 1,
    gridTemplateColumns: "subgrid",
    // The gap of the table.
    columnGap: "normal",
    rowGap: 0,
  },
  [FULL]: { px: 2 },
};
/** A cell: its place where the row stacks, and none where there are columns. */
const cell = (gridColumn, gridRow, sx, columns) => ({
  minWidth: 0,
  gridColumn,
  gridRow,
  ...sx,
  [COMPACT]: { gridColumn: "auto", gridRow: "auto", ...columns },
});
const DIFFER_COLUMN = 7;
const NOT_FULL = { [FULL]: { display: "none" } };
const NOT_STACKED = { display: "none", [COMPACT]: { display: "block" } };
const ONLY_STACKED = { [COMPACT]: { display: "none" } };

/** A column's name, and with `sort` a button that puts the rows in its order;
 * pressed again, they are as they were. */
function HeadCell({ children, sort, sorting, title, isNumber, sx }) {
  const isOn = Boolean(sort) && sorting.by === sort;
  const text = (
    <Typography
      variant="caption"
      component="span"
      sx={{
        color: isOn ? "text.primary" : "text.tertiary",
        whiteSpace: "nowrap",
      }}
    >
      {children}
    </Typography>
  );
  const head = sort ? (
    <ButtonBase
      aria-pressed={isOn}
      onClick={() => sorting.set(isOn ? "" : sort)}
      sx={{
        gap: 0.25,
        // The words end where the numbers below them do.
        ...(isNumber && { flexDirection: "row-reverse" }),
        mx: -0.5,
        px: 0.5,
        height: 24,
        borderRadius: `${dsRadius.sm}px`,
        "&:hover": { bgcolor: "action.hover" },
        ...FOCUS_SX,
      }}
    >
      {text}
      <Iconify
        icon="solar:arrow-down-linear"
        width={11}
        sx={{ visibility: isOn ? "visible" : "hidden" }}
      />
    </ButtonBase>
  ) : (
    text
  );
  return (
    <Box sx={{ minWidth: 0, ...(isNumber && { textAlign: "right" }), ...sx }}>
      {title ? (
        <CustomTooltip show describeChild title={title}>
          <span>{head}</span>
        </CustomTooltip>
      ) : (
        head
      )}
    </Box>
  );
}
HeadCell.propTypes = {
  children: PropTypes.node,
  sort: PropTypes.string,
  sorting: PropTypes.object,
  title: PropTypes.string,
  isNumber: PropTypes.bool,
  sx: PropTypes.object,
};

function Says({ row }) {
  const { figure, rest } = headline(row);
  return (
    <OverflowTooltip title={`${figure} ${rest}`.trim()}>
      <Typography noWrap sx={{ ...text12, color: "text.secondary" }}>
        {figure && (
          <Typography
            component="span"
            variant="title_sm"
            sx={{ color: "text.primary", fontVariantNumeric: "tabular-nums" }}
          >
            {figure}{" "}
          </Typography>
        )}
        {rest}
      </Typography>
    </OverflowTooltip>
  );
}
Says.propTypes = { row: PropTypes.object.isRequired };

function ScoreRow({ row, href, comparison, now }) {
  const change = changeCell(row, comparison);
  const givers = giversText(row);
  const isText = row.kind === "text";
  const { figure, rest } = headline(row);
  const last = agoText(row.last_at, now);
  const differ = row.differ
    ? `reviewers differ on ${row.differ.toLocaleString()}`
    : "";
  return (
    <Box
      component={RouterLink}
      to={href}
      aria-label={[
        `${row.label.name}: ${`${figure} ${rest}`.trim()}`,
        plural(row.n, "answer"),
        [change.text, change.was].filter(Boolean).join(", "),
        `given by ${givers.join(", ")}`,
        differ,
        `last ${last}`,
      ]
        .filter(Boolean)
        .join(". ")}
      data-testid="score-row"
      sx={{
        ...ROW_SX,
        py: 1.25,
        color: "inherit",
        textDecoration: "none",
        "&:hover": { bgcolor: "action.hover" },
        ...FOCUS_SX,
        [COMPACT]: { ...ROW_SX[COMPACT], minHeight: 44, py: 0.5 },
      }}
    >
      <Box sx={cell(1, 1, { display: "flex", alignItems: "center", gap: 1 })}>
        <ScoreTypeIcon type={row.label.type} />
        <OverflowTooltip title={row.label.name}>
          <Typography noWrap sx={{ ...text12, fontWeight: 500 }}>
            {row.label.name}
          </Typography>
        </OverflowTooltip>
      </Box>
      <Box
        sx={cell("1 / 3", 2, {}, isText ? { gridColumn: "2 / 4" } : undefined)}
      >
        <Says row={row} />
      </Box>
      {!isText && (
        <Box sx={cell("1 / 3", 3, { my: 0.5 }, { my: 0 })}>
          <MiniSpread row={row} />
        </Box>
      )}
      <Box sx={cell(1, 4)}>
        <CustomTooltip show describeChild title={change.hint}>
          <Typography component="span" sx={text12}>
            {change.text && (
              <Box component="span" sx={TONES[change.tone]}>
                {change.text}{" "}
              </Box>
            )}
            {change.was && (
              <Box
                component="span"
                sx={{
                  color: "text.tertiary",
                  fontVariantNumeric: "tabular-nums",
                  [COMPACT]: { display: "block" },
                }}
              >
                {change.was}
              </Box>
            )}
          </Typography>
        </CustomTooltip>
      </Box>
      <Typography
        sx={cell(
          2,
          1,
          {
            ...text12,
            textAlign: "right",
            fontVariantNumeric: "tabular-nums",
          },
          // Apart from the names that start right after the numbers.
          { pr: 1 },
        )}
      >
        {row.n.toLocaleString()}
        <Box component="span" sx={{ ...ONLY_STACKED, color: "text.tertiary" }}>
          {row.n === 1 ? " answer" : " answers"}
        </Box>
      </Typography>
      <Box sx={{ minWidth: 0, ...NOT_STACKED }}>
        <CustomTooltip
          show
          describeChild
          title={list(
            row.sources.map(
              (entry) =>
                `${SOURCE_LABELS[entry.score_source] ?? entry.score_source} ${entry.n.toLocaleString()}`,
            ),
          )}
        >
          <Typography
            noWrap
            component="span"
            sx={{ ...text12, display: "block", color: "text.secondary" }}
          >
            {givers.join(", ")}
          </Typography>
        </CustomTooltip>
        <Typography
          noWrap
          component="span"
          sx={{
            ...text12,
            display: "block",
            color: "text.tertiary",
            ...NOT_FULL,
          }}
        >
          {last}
        </Typography>
      </Box>
      <Typography
        noWrap
        sx={{
          ...text12,
          color: "text.tertiary",
          textAlign: "right",
          gridColumn: 2,
          gridRow: 4,
          [COMPACT]: { display: "none" },
          [FULL]: {
            display: "block",
            textAlign: "left",
            gridColumn: DIFFER_COLUMN + 1,
            gridRow: "auto",
          },
        }}
      >
        <Box component="span" sx={ONLY_STACKED}>
          {row.differ > 0 && `${row.differ.toLocaleString()} differ, `}
        </Box>
        {last}
      </Typography>
    </Box>
  );
}
ScoreRow.propTypes = {
  row: PropTypes.object.isRequired,
  href: PropTypes.string.isRequired,
  comparison: PropTypes.object.isRequired,
  now: PropTypes.number,
};

/** On how many the reviewers of a score differ, leading to them. A link of its
 * own beside that of the row, in the column of the table. */
function DifferLink({ row, href }) {
  const open = `, ${row.tied ? row.tied.toLocaleString() : "none"} of them open`;
  return (
    <CustomTooltip
      show
      title={`Reviewers gave different answers on ${row.differ.toLocaleString()}${open}: no answer has more than half`}
    >
      <Link
        component={RouterLink}
        to={`${href}#${AGREEMENT_ID}`}
        aria-label={`${row.label.name}: reviewers differ on ${row.differ.toLocaleString()}${open}. Show them`}
        data-testid="score-differs"
        sx={{
          ...TEXT_LINK_SX,
          ...text12,
          display: "none",
          fontVariantNumeric: "tabular-nums",
          [COMPACT]: {
            display: "block",
            gridColumn: DIFFER_COLUMN,
            gridRow: 1,
            alignSelf: "center",
            justifySelf: "end",
            zIndex: 1,
            // The last column here: as far from the edge as the row is.
            mr: 1.5,
          },
          [FULL]: { mr: 0 },
        }}
      >
        {row.differ.toLocaleString()}
      </Link>
    </CustomTooltip>
  );
}
DifferLink.propTypes = {
  row: PropTypes.object.isRequired,
  href: PropTypes.string.isRequired,
};

/** What this page is, and what it is not. */
export function OverviewTitle() {
  return (
    <>
      <Typography component="h1" variant="title_md">
        Annotation scores
      </Typography>
      <Typography
        component="p"
        sx={{
          fontSize: 13,
          lineHeight: "20px",
          mt: 0.5,
          maxWidth: "84ch",
          textWrap: "pretty",
          color: "text.secondary",
        }}
      >
        What people, end users and your own code say about the traces, spans and
        sessions of this project. Evals are not among them: they run by
        themselves and are shown with each trace.
      </Typography>
    </>
  );
}

/** What is on the page, in a sentence. */
export function OverviewLead({ overview }) {
  return (
    <Typography
      component="p"
      sx={{
        ...text12,
        maxWidth: "110ch",
        textWrap: "pretty",
        color: "text.secondary",
        mb: 1.5,
      }}
    >
      <Box component="span" sx={{ color: "text.primary", fontWeight: 600 }}>
        {plural(overview.scores.length, "score")},{" "}
        {plural(overview.n, "answer")}
      </Box>{" "}
      on {itemsText(overview.items)}, given by{" "}
      {list(giversText(overview, true))}.
    </Typography>
  );
}
OverviewLead.propTypes = { overview: PropTypes.object.isRequired };

/** The frame of the table with its header; it is there before its rows. */
function Frame({ against, sorting, children }) {
  const by = (sort) => sorting && { sort, sorting };
  return (
    <Box
      sx={{
        containerType: "inline-size",
        containerName: "scores",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: `${dsRadius.lg}px`,
        overflow: "hidden",
        bgcolor: "background.paper",
      }}
    >
      <Box
        sx={{
          display: "none",
          borderBottom: "1px solid",
          borderColor: "divider",
          ...GRID_SX,
        }}
      >
        <Box
          sx={{ ...ROW_SX, minHeight: TABLE_HEADER_HEIGHT.default }}
          role="group"
          aria-label="Order of the scores"
        >
          <HeadCell {...by("name")}>Score</HeadCell>
          <HeadCell>Result</HeadCell>
          <HeadCell>Spread</HeadCell>
          <HeadCell
            title={
              against &&
              `What it was in ${against}. A change is written out only where it is more than chance explains, in red or green where the score says which way is better.`
            }
          >
            Change
          </HeadCell>
          <HeadCell {...by("answers")} isNumber sx={{ pr: 1 }}>
            Answers
          </HeadCell>
          <HeadCell>
            Given by
            <Box component="span" sx={NOT_FULL}>
              , last
            </Box>
          </HeadCell>
          <HeadCell
            {...by("differ")}
            title="On how many traces, spans or sessions the reviewers gave different answers"
            isNumber
          >
            Reviewers differ
          </HeadCell>
          <HeadCell
            {...by("last")}
            sx={{ display: "none", [FULL]: { display: "block" } }}
          >
            Last
          </HeadCell>
        </Box>
      </Box>
      {children}
    </Box>
  );
}
Frame.propTypes = {
  against: PropTypes.string,
  sorting: PropTypes.object,
  children: PropTypes.node,
};

export function OverviewLoading() {
  return (
    <Frame>
      <ContentSkeleton
        variant="rows"
        rows={6}
        label="Loading annotation scores"
        sx={{ px: 2 }}
      />
    </Frame>
  );
}

/** `givenBy` is whose scores alone these are ({ source, person }), if one is
 * picked. */
export default function ScoresOverview({ overview, scoreHref, givenBy, now }) {
  const [sort, setSort, clearSort] = useUrlState("sort", "");
  const sorting = {
    by: sort,
    set: (next) => (next ? setSort(next) : clearSort()),
  };
  const comparison = {
    beforeWindow: overview.before_window,
    beforeCounted: overview.before_counted,
    givenBy,
  };
  return (
    <>
      <CountedSince at={overview.counted_from} />
      <Frame against={beforeText(comparison.beforeWindow)} sorting={sorting}>
        <Box
          component="ul"
          aria-label="Scores of this project"
          sx={{
            m: 0,
            p: 0,
            listStyle: "none",
            "& > li + li": {
              borderTop: "1px solid",
              borderColor: "border.subtle",
            },
          }}
        >
          {sortRows(overview.scores, sort).map((row) => {
            const href = scoreHref(row.label.id);
            return (
              <Box component="li" key={row.label.id} sx={GRID_SX}>
                <ScoreRow
                  row={row}
                  href={href}
                  comparison={comparison}
                  now={now}
                />
                {row.differ > 0 && <DifferLink row={row} href={href} />}
              </Box>
            );
          })}
        </Box>
      </Frame>
      {overview.unscored.length > 0 && (
        <Typography
          sx={{ ...text12, color: "text.tertiary", mt: 1.5, maxWidth: "90ch" }}
        >
          {nobodyGave(givenBy)} these{" "}
          {overview.counted_from ? "since then" : "in this range"}:{" "}
          {overview.unscored.map((label, index) => (
            <React.Fragment key={label.id}>
              {index > 0 && ", "}
              <Link
                component={RouterLink}
                to={scoreHref(label.id)}
                sx={{ ...TEXT_LINK_SX, color: "text.secondary" }}
              >
                {label.name}
              </Link>
            </React.Fragment>
          ))}
          .
        </Typography>
      )}
      {overview.labels_truncated && (
        <Typography sx={{ ...text12, color: "text.tertiary", mt: 1 }}>
          This project has more scores than are listed: the first{" "}
          {(overview.scores.length + overview.unscored.length).toLocaleString()}{" "}
          by name are.
        </Typography>
      )}
    </>
  );
}
ScoresOverview.propTypes = {
  overview: PropTypes.object.isRequired,
  scoreHref: PropTypes.func.isRequired,
  givenBy: PropTypes.object,
  now: PropTypes.number,
};
